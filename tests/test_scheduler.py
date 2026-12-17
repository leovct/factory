"""Scheduler engine tests: the cron matcher, check files, the probe contract, ticket dedup and the noise repeat rule.
GitHub is a fake tracker in memory; probes are real shell commands in a temporary project."""
import contextlib
import datetime
import importlib.util
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "skill/scripts/scheduler.py"
spec = importlib.util.spec_from_file_location("scheduler", SCRIPT)
scheduler = importlib.util.module_from_spec(spec)
sys.modules["scheduler"] = scheduler    # dataclasses resolve their module by name
spec.loader.exec_module(scheduler)

UTC = datetime.timezone.utc
PARIS = ZoneInfo("Europe/Paris")


def utc(*args):
    return datetime.datetime(*args, tzinfo=UTC)


def paris(*args):
    return datetime.datetime(*args, tzinfo=PARIS).astimezone(UTC)


class CronTests(unittest.TestCase):
    def slots(self, text):
        return scheduler.parse_cron(text)

    def test_lists_ranges_and_steps(self):
        c = self.slots("5,35 9-11 * * 1-5")
        self.assertEqual(c.minutes, {5, 35})
        self.assertEqual(c.hours, {9, 10, 11})
        self.assertEqual(c.weekdays, {1, 2, 3, 4, 5})
        self.assertEqual(self.slots("*/20 */6 * * *").minutes, {0, 20, 40})
        self.assertEqual(self.slots("*/20 */6 * * *").hours, {0, 6, 12, 18})
        self.assertEqual(self.slots("10-50/20 3 * * *").minutes, {10, 30, 50})
        self.assertEqual(self.slots("0 3/8 * * *").hours, {3, 11, 19})
        self.assertEqual(self.slots("0 0 * * 0,7").weekdays, {0}, "7 is Sunday too")
        self.assertEqual(self.slots("0 0 1,15 1-3,12 *").days, {1, 15})

    def test_invalid_expressions(self):
        for text in ("* * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * * 13 *", "* * * * 8",
                     "5-1 * * * *", "*/0 * * * *", "0 9 * * mon", "a b c d e"):
            with self.subTest(text=text), self.assertRaises(scheduler.Error):
                scheduler.parse_cron(text)

    def test_day_fields(self):
        weekdays = self.slots("0 9 * * 1-5")
        self.assertTrue(weekdays.matches(datetime.datetime(2026, 12, 7, 9, 0)))     # Monday
        self.assertFalse(weekdays.matches(datetime.datetime(2026, 12, 6, 9, 0)))    # Sunday
        either = self.slots("0 9 1 * 1")    # like cron: the 1st or any Monday
        self.assertTrue(either.matches(datetime.datetime(2026, 12, 1, 9, 0)))       # Tuesday the 1st
        self.assertTrue(either.matches(datetime.datetime(2026, 12, 7, 9, 0)))       # Monday the 7th
        self.assertFalse(either.matches(datetime.datetime(2026, 12, 8, 9, 0)))
        both = self.slots("0 9 1-7 * *")
        self.assertFalse(both.matches(datetime.datetime(2026, 12, 8, 9, 0)))

    def test_latest_slot_is_local_time(self):
        cron = self.slots("47 8 * * 1-5")
        now = paris(2026, 12, 9, 12, 0)    # Wednesday, CET (UTC+1)
        self.assertEqual(scheduler.latest_slot(cron, now, PARIS), utc(2026, 12, 9, 7, 47))
        self.assertEqual(scheduler.latest_slot(cron, paris(2026, 12, 9, 8, 47), PARIS), utc(2026, 12, 9, 7, 47),
                         "a slot at the current minute counts")
        self.assertEqual(scheduler.latest_slot(cron, paris(2026, 12, 9, 8, 46), PARIS), utc(2026, 12, 8, 7, 47))
        monday = paris(2026, 12, 7, 8, 0)
        self.assertEqual(scheduler.latest_slot(cron, monday, PARIS), utc(2026, 12, 4, 7, 47), "Friday's slot")

    def test_dst_spring_forward(self):
        cron = self.slots("47 8 * * *")
        # 2026-03-29: Paris goes from UTC+1 to UTC+2 at 02:00.
        self.assertEqual(scheduler.latest_slot(cron, paris(2026, 3, 29, 12, 0), PARIS), utc(2026, 3, 29, 6, 47))
        self.assertEqual(scheduler.latest_slot(cron, paris(2026, 3, 28, 12, 0), PARIS), utc(2026, 3, 28, 7, 47))
        skipped = self.slots("30 2 * * *")    # 02:30 does not exist that day
        self.assertEqual(scheduler.latest_slot(skipped, paris(2026, 3, 29, 12, 0), PARIS), utc(2026, 3, 28, 1, 30))

    def test_dst_fall_back_runs_once(self):
        # 2026-10-25: Paris goes from UTC+2 to UTC+1 at 03:00, so 02:30 happens twice.
        cron = self.slots("30 2 * * *")
        first = utc(2026, 10, 25, 0, 30)
        self.assertEqual(scheduler.latest_slot(cron, utc(2026, 10, 25, 2, 0), PARIS), first)
        self.assertFalse(scheduler.is_due(cron, first + datetime.timedelta(minutes=1), utc(2026, 10, 25, 2, 0), PARIS),
                         "the repeated 02:30 is not a second slot")
        self.assertEqual(scheduler.latest_slot(self.slots("47 8 * * *"), paris(2026, 10, 26, 12, 0), PARIS),
                         utc(2026, 10, 26, 7, 47))

    def test_missed_slots_run_once(self):
        cron = self.slots("47 8,14 * * *")
        last = utc(2026, 12, 6, 8, 0)
        now = utc(2026, 12, 9, 10, 0)    # six slots missed
        self.assertTrue(scheduler.is_due(cron, last, now, PARIS))
        self.assertFalse(scheduler.is_due(cron, now, now + datetime.timedelta(minutes=5), PARIS), "one run covers them")
        self.assertTrue(scheduler.is_due(cron, now, paris(2026, 12, 9, 14, 47), PARIS), "until the next slot")

    def test_lookback_is_seven_days(self):
        monthly = self.slots("47 8 1 * *")
        self.assertTrue(scheduler.is_due(monthly, None, paris(2026, 12, 7, 12, 0), PARIS))
        self.assertFalse(scheduler.is_due(monthly, None, paris(2026, 12, 9, 12, 0), PARIS), "the 1st is 8 days back")
        self.assertTrue(scheduler.is_due(self.slots("47 8 * * *"), None, paris(2026, 12, 9, 12, 0), PARIS),
                        "a check that never ran is due on its latest slot")

    def test_machine_zone_by_default(self):
        cron = self.slots("47 8 * * *")
        with patch.dict(os.environ, {"TZ": "Europe/Paris"}):
            time.tzset()
            try:
                self.assertEqual(scheduler.latest_slot(cron, utc(2026, 7, 1, 12, 0)), utc(2026, 7, 1, 6, 47))
                self.assertEqual(scheduler.latest_slot(self.slots("30 2 * * *"), utc(2026, 10, 25, 2, 0)),
                                 utc(2026, 10, 25, 0, 30))
            finally:
                os.environ.pop("TZ")
                time.tzset()


CHECK = """\
---
title: nightly deploy
schedule: 47 8 * * 1-5
repo: owner/app
probe: sh probe.sh
labels: [polygon, ci]
---

The nightly deploys a fresh environment.

## Triage

Standard CI triage.

## Notes

A failure usually means a broken image.
"""


class CheckFileTests(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)

    def load(self, text, name="deploy.md"):
        path = self.dir / name
        path.write_text(text)
        return scheduler.load_check(path)

    def test_example(self):
        c = self.load(CHECK)
        self.assertEqual((c.id, c.title, c.repo, c.probe, c.dispatch), ("deploy", "nightly deploy", "owner/app",
                                                                        "sh probe.sh", "auto"))
        self.assertEqual(c.schedule.text, "47 8 * * 1-5")
        self.assertEqual(c.labels, ["polygon", "ci"])
        self.assertEqual(scheduler.guidance(c.body), "The nightly deploys a fresh environment.\n\n## Notes\n\n"
                                                     "A failure usually means a broken image.")

    def test_block_list_quotes_and_comments(self):
        c = self.load('---\n# a comment\ntitle: "a: b"\nschedule: \'7 10 * * 1-5\'\nrepo: o/r\nprobe: true\n'
                      'dispatch: owner\nlabels:\n  - polygon\n  - "x y"\n---\nBody\n')
        self.assertEqual((c.title, c.dispatch, c.labels), ("a: b", "owner", ["polygon", "x y"]))

    def test_invalid_files(self):
        cases = {
            "no front matter": "title: x\n",
            "not closed": "---\ntitle: x\n",
            "is required": "---\ntitle: x\nschedule: 1 2 * * *\nrepo: o/r\n---\n",
            "unknown field": "---\ntitle: x\nschedule: 1 2 * * *\nrepo: o/r\nprobe: true\nmodel: haiku\n---\n",
            "dispatch must be": "---\ntitle: x\nschedule: 1 2 * * *\nrepo: o/r\nprobe: true\ndispatch: now\n---\n",
            "5 cron fields": "---\ntitle: x\nschedule: daily\nrepo: o/r\nprobe: true\n---\n",
            "set twice": "---\ntitle: x\ntitle: y\nschedule: 1 2 * * *\nrepo: o/r\nprobe: true\n---\n",
        }
        for message, text in cases.items():
            with self.subTest(message=message), self.assertRaisesRegex(scheduler.Error, message):
                self.load(text)

    def test_config(self):
        (self.dir / "config.toml").write_text('tracker = "o/r"\nproject = "o/8"\nassignee = "ada"\n')
        self.assertEqual(scheduler.load_config(self.dir), scheduler.Config("o/r", "o/8", "ada"))
        self.assertEqual(scheduler.load_config(self.dir).state_key, "o/r")
        (self.dir / "config.toml").write_text('drafts = "o/8"\nassignee = "ada"\n')
        config = scheduler.load_config(self.dir)
        self.assertEqual(config, scheduler.Config(None, None, "ada", "o/8"))
        self.assertEqual(config.state_key, "o/projects/8")
        for text, message in (('project = "o/8"\n', "tracker must be"), ('tracker = "o/r"\nproject = "8"\n',
                              "project must be"), ('tracker = "o/r"\nboard = 8\n', "unknown key"),
                              ('drafts = "o/r"\n', "drafts must be"), ('drafts = "o/8"\ntracker = "o/r"\n',
                              "drafts replaces"), ('drafts = "o/8"\nproject = "o/8"\n', "drafts replaces")):
            (self.dir / "config.toml").write_text(text)
            with self.subTest(text=text), self.assertRaisesRegex(scheduler.Error, message):
                scheduler.load_config(self.dir)

    def test_writer_is_pm_or_absent_and_needs_drafts(self):
        (self.dir / "config.toml").write_text('drafts = "o/10"\nwriter = "pm"\n')
        self.assertEqual(scheduler.load_config(self.dir).writer, "pm")
        (self.dir / "config.toml").write_text('drafts = "o/8"\n')
        self.assertIsNone(scheduler.load_config(self.dir).writer)
        for text in ('drafts = "o/10"\nwriter = "me"\n', 'tracker = "o/r"\nwriter = "pm"\n'):
            (self.dir / "config.toml").write_text(text)
            with self.subTest(text=text), self.assertRaisesRegex(scheduler.Error, "writer must be"):
                scheduler.load_config(self.dir)

    def test_operator_name_comes_from_factory_toml(self):
        self.assertEqual(scheduler.operator_name(self.dir), "operator")
        (self.dir / "factory.toml").write_text('[operator]\nname = "lead"\n')
        self.assertEqual(scheduler.operator_name(self.dir), "lead")


class ProbeTests(unittest.TestCase):
    def test_contract(self):
        F = scheduler.Finding
        self.assertEqual(scheduler.parse_probe(0, "anything\n"), ([], {}, None))
        self.assertEqual(scheduler.parse_probe(1, "deploy\tdeploy failed\thttps://x/1\nweb/ci\tred\t\n"),
                         ([F("deploy", "deploy failed", "https://x/1"), F("web/ci", "red", "")], {}, None))
        for out, reason in (("", "without findings"), ("deploy failed\n", "not <key>"),
                            ("a b\ts\tu\n", "not <key>"), ("a\ts\tu\na\tt\tv\n", "twice")):
            with self.subTest(out=out):
                findings, _, broken = scheduler.parse_probe(1, out)
                self.assertEqual(findings, [])
                self.assertIn(reason, broken)
        self.assertEqual(scheduler.parse_probe(2, "", "one\nauth required\n"), ([], {}, "exit 2: auth required"))
        self.assertEqual(scheduler.parse_probe(127, "", ""), ([], {}, "exit 127"))

    def test_unreadable_sources(self):
        F = scheduler.Finding
        line = "!unreadable\tweb\tno token\n"
        self.assertEqual(scheduler.parse_probe(0, line), ([], {"web": "no token"}, None))
        self.assertEqual(scheduler.parse_probe(1, line + "api/ci\tred\t\n"),
                         ([F("api/ci", "red", "")], {"web": "no token"}, None))
        self.assertEqual(scheduler.parse_probe(1, line), ([], {"web": "no token"}, None))
        for out in ("!unreadable\tweb\n", "!unreadable\ta b\tr\n"):
            with self.subTest(out=out):
                self.assertIn("not !unreadable", scheduler.parse_probe(0, out)[2])
        self.assertTrue(scheduler.is_unreadable("web", {"web": ""}))
        self.assertTrue(scheduler.is_unreadable("web/ci", {"web": ""}))
        self.assertFalse(scheduler.is_unreadable("website/ci", {"web": ""}))

    def test_runs_from_the_project_root(self):
        with tempfile.TemporaryDirectory() as root:
            pathlib.Path(root, "out").write_text("k\tsummary\thttps://x\n")
            self.assertEqual(scheduler.run_probe("cat out; exit 1", root),
                             ([scheduler.Finding("k", "summary", "https://x")], {}, None))

    def test_timeout_kills_the_probe_and_its_children(self):
        start = time.monotonic()
        findings, _, broken = scheduler.run_probe("sleep 30 & sleep 30", "/", timeout=0.5)
        self.assertEqual((findings, broken), ([], "timed out after 0.5 s"))
        self.assertLess(time.monotonic() - start, 10)


class FakeTracker:
    """Issues in memory, numbered from 1, with the reads and writes the engine makes."""

    def __init__(self):
        self.issues, self.labels, self.writes, self.project = {}, set(), [], []

    def _tickets(self, check_id, state):
        tickets = []
        for n, i in sorted(self.issues.items(), reverse=True):
            key = scheduler.ticket_key(check_id, i["body"])
            if key and i["state"] == state and f"watch:{check_id}" in i["labels"]:
                tickets.append(scheduler.Ticket(n, i["url"], key, "\n".join([i["body"], *i["comments"]]),
                                                bool(i["assignee"]) or (i["status"] or "").lower() in scheduler.HELD_STATUSES))
        return tickets

    def open_tickets(self, check_id):
        return {t.key: t for t in self._tickets(check_id, "open")}

    def last_closed(self, check_id, key):
        return next((t for t in self._tickets(check_id, "closed") if t.key == key), None)

    def ensure_labels(self, names):
        for name in names:
            if name not in self.labels:
                self.labels.add(name)
                self.writes.append(("label", name))

    def create(self, title, body, labels, assignee, repo=None):
        n = len(self.issues) + 1
        url = f"https://github.com/o/r/issues/{n}"
        self.issues[n] = {"title": title, "body": body, "labels": labels, "assignee": assignee, "url": url,
                          "state": "open", "comments": [], "status": None}
        self.writes.append(("create", n))
        return url

    def comment(self, ticket, body):
        self.issues[ticket.number]["comments"].append(body)
        self.writes.append(("comment", ticket.number))

    def close(self, ticket):
        self.issues[ticket.number]["state"] = "closed"
        self.writes.append(("close", ticket.number))

    def resolve(self, ticket, note):
        self.comment(ticket, note)
        self.close(ticket)

    def add_to_project(self, url):
        self.project.append(url)


class EngineTests(unittest.TestCase):
    """One project with a check whose probe prints the file `out` and exits with the code in `code`."""

    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.folder = self.root / "watch"
        self.folder.mkdir()
        (self.folder / "config.toml").write_text('tracker = "o/r"\nproject = "o/8"\nassignee = "ada"\n')
        (self.folder / "deploy.md").write_text(CHECK.replace("sh probe.sh", "cat out; exit $(cat code)"))
        self.tracker = FakeTracker()
        self.state = scheduler.State(self.root / "state.json")
        self.now = paris(2026, 12, 9, 9, 17, 30)    # just after the 08:17 UTC slot, as when `due` fires

    def engine(self, dry_run=False):
        self.out = io.StringIO()
        return scheduler.Engine(self.folder, self.root, scheduler.load_config(self.folder),
                                scheduler.load_checks(self.folder), self.state, self.tracker, self.now, self.out,
                                PARIS, dry_run)

    def probe(self, *findings, code=None):
        (self.root / "out").write_text("".join("\t".join(f) + "\n" for f in findings))
        (self.root / "code").write_text(str(code if code is not None else (1 if findings else 0)))

    def run_check(self, *findings, code=None, advance=True):
        if advance:
            self.now += datetime.timedelta(days=1)
        self.probe(*findings, code=code)
        e = self.engine()
        e.check("deploy")
        return self.out.getvalue().splitlines()

    def test_due_records_the_run(self):
        e = self.engine()
        e.due()
        self.assertEqual(self.out.getvalue(), "deploy\n")
        self.run_check(advance=False)
        e = self.engine()
        e.due()
        self.assertEqual(self.out.getvalue(), "")
        self.assertEqual(scheduler.State(self.root / "state.json").last_run("deploy"), self.now, "saved")

    def test_crons(self):
        (self.folder / "other.md").write_text(CHECK)
        (self.folder / "third.md").write_text(CHECK.replace("47 8 * * 1-5", "3 9,14 * * 1-5"))
        e = self.engine()
        e.crons()
        self.assertEqual(self.out.getvalue(), "47 8 * * 1-5\n3 9,14 * * 1-5\n")

    def test_new_finding_then_file(self):
        out = self.run_check(("deploy", "deploy failed", "https://ci/1"))
        self.assertEqual(out, ["new\tdeploy\tdeploy failed\thttps://ci/1\tnoise 0 in 7d"])
        self.assertEqual(self.tracker.writes, [], "triage comes before any ticket")
        e = self.engine()
        e.file("deploy", "deploy", "deploy / start: panic in main.go")
        url = self.out.getvalue().strip()
        issue = self.tracker.issues[1]
        self.assertEqual(url, issue["url"])
        self.assertEqual(issue["title"], "fix: nightly deploy: deploy failed")
        self.assertEqual(issue["labels"], ["watch", "watch:deploy", "polygon", "ci"])
        self.assertIsNone(issue["assignee"])
        self.assertEqual(issue["body"], textwrap.dedent("""\
            <!-- watch-key: deploy/deploy -->

            - Check: `deploy`, nightly deploy
            - Repo: owner/app
            - First seen: 2026-12-10
            - Link: https://ci/1
            - Triage: real: deploy / start: panic in main.go

            The nightly deploys a fresh environment.

            ## Notes

            A failure usually means a broken image.
            """))
        self.assertEqual(self.tracker.project, [url])
        with self.assertRaisesRegex(scheduler.Error, "not a new finding"):
            self.engine().file("deploy", "deploy", "again")

    def test_unsure_and_owner_dispatch(self):
        (self.folder / "deploy.md").write_text(CHECK.replace("sh probe.sh", "cat out; exit $(cat code)")
                                               .replace("labels: [polygon, ci]", "dispatch: owner"))
        self.run_check(("deploy", "deploy failed", "https://ci/1"))
        self.engine().file("deploy", "deploy", "timeout in the test step", unsure=True)
        issue = self.tracker.issues[1]
        self.assertEqual(issue["labels"], ["watch", "watch:deploy", "to-triage"])
        self.assertEqual(issue["assignee"], "ada")
        self.assertIn("- Triage: unsure: timeout in the test step", issue["body"])

    def test_owner_dispatch_needs_an_assignee(self):
        (self.folder / "config.toml").write_text('tracker = "o/r"\n')
        (self.folder / "deploy.md").write_text(CHECK.replace("sh probe.sh", "cat out; exit $(cat code)")
                                               .replace("labels: [polygon, ci]", "dispatch: owner"))
        self.run_check(("deploy", "deploy failed", "https://ci/1"))
        with self.assertRaisesRegex(scheduler.Error, "no assignee"):
            self.engine().file("deploy", "deploy", "real")

    def file_one(self):
        self.run_check(("deploy", "deploy failed", "https://ci/1"))
        self.engine().file("deploy", "deploy", "real")
        self.tracker.writes.clear()

    def test_same_link_is_silent_new_link_comments(self):
        self.file_one()
        self.assertEqual(self.run_check(("deploy", "deploy failed", "https://ci/1")), [])
        self.assertEqual(self.tracker.writes, [])
        out = self.run_check(("deploy", "deploy failed again", "https://ci/2"))
        self.assertEqual(out, ["updated\tdeploy\thttps://github.com/o/r/issues/1"])
        self.assertEqual(self.tracker.issues[1]["comments"], ["Still failing: deploy failed again\n\nhttps://ci/2"])
        self.assertEqual(self.run_check(("deploy", "deploy failed", "https://ci/2")), [], "already posted")

    def test_recovery_closes_unless_held(self):
        self.file_one()
        out = self.run_check()
        self.assertEqual(out, ["recovered\tdeploy\thttps://github.com/o/r/issues/1\tclosed"])
        self.assertEqual(self.tracker.writes, [("comment", 1), ("close", 1)])
        self.assertIn("no longer reports `deploy`", self.tracker.issues[1]["comments"][0])
        for hold in ({"assignee": "bob"}, {"status": "In Progress"}, {"status": "In review"}, {"status": "Waiting"}):
            with self.subTest(hold=hold):
                self.run_check(("deploy", "deploy failed", "https://ci/9"))
                self.engine().file("deploy", "deploy", "real")
                n = max(self.tracker.issues)
                self.tracker.issues[n].update(hold)
                self.tracker.writes.clear()
                out = self.run_check()
                self.assertEqual(out, [f"recovered\tdeploy\thttps://github.com/o/r/issues/{n}\theld, left open"])
                self.assertEqual(self.tracker.writes, [("comment", n)])
                self.assertEqual(self.run_check(), [], "one recovery note, not one per green run")
                self.assertEqual(self.tracker.writes, [("comment", n)])
                self.tracker.issues[n]["state"] = "closed"

    def drafts(self, *items, statuses=("Idea", "Pile", "In Progress", "Monitoring", "Team review", "Waiting", "Done",
                                       "Reference")):
        """A draft-backed engine: the tracker reads this project and its requests go to a mock instead of `say`."""
        (self.folder / "config.toml").write_text('drafts = "o/10"\nwriter = "pm"\n')
        self.project = FakeProject(statuses=statuses)
        for body, status in items:
            self.project.add(body, status)
        self.tracker = scheduler.DraftTracker(scheduler.Config(None, None, None, "o/10", writer="pm"), self.now, PARIS, False,
                                              io.StringIO())
        self.tracker.say = Mock()
        return patch.object(scheduler.subprocess, "run", side_effect=self.project.run)

    def test_an_assignee_holds_a_waiting_draft_but_not_a_todo_one(self):
        with patch.object(scheduler.subprocess, "run") as run:
            project = FakeProject(statuses=("Todo", "Waiting"))
            project.add("<!-- watch-key: deploy/a -->", "Todo", assignees=1)
            project.add("<!-- watch-key: deploy/b -->", "Waiting", assignees=1)
            run.side_effect = project.run
            tracker = scheduler.DraftTracker(scheduler.Config(None, None, None, "o/10"), self.now, PARIS, False,
                                             io.StringIO())
            held = {key: ticket.held for key, ticket in tracker.open_tickets("deploy").items()}
        self.assertEqual(held, {"a": False, "b": True})

    def run_draft_check(self, *findings, advance=True):
        """run_check, five minutes later and with the board read again, as a new run does."""
        if advance:
            self.now += datetime.timedelta(minutes=5)
        self.tracker.now, self.tracker._project = self.now, None
        return self.run_check(*findings, advance=False)

    def test_recovery_of_a_team_review_draft_asks_for_a_note_and_leaves_it_open(self):
        # A Work project draft whose PR waits for the team's review stays open until that PR merges.
        with self.drafts(("<!-- watch-key: deploy/deploy -->\n\n- Link: https://ci/1", "Team review")):
            self.assertEqual(self.run_draft_check(("deploy", "deploy failed", "https://ci/1")), [])
            out = self.run_draft_check()
        self.assertEqual(out, ["recovered\tdeploy\thttps://github.com/users/o/projects/8?pane=issue&itemId=101"
                               "\theld, left open"])
        self.assertEqual(self.project.items[0]["status"], "Team review", "the scheduler never moves the card")
        text = self.tracker.say.call_args.args[0]
        self.assertTrue(text.startswith("board-request: update deploy/deploy\n"), text)
        self.assertIn("Left open: someone is working on it.", text)
        ledger = scheduler.State(self.root / "state.json").data["requests"]
        self.assertIn("Left open: someone is working on it.", ledger["update/deploy/deploy"]["needle"])

    def test_a_request_is_in_the_saved_ledger_when_a_later_send_fails(self):
        first = "<!-- watch-key: deploy/a -->\n\n- Link: https://ci/1"
        with self.drafts((first, "Pile"), (first.replace("/a", "/b"), "Pile")):
            self.run_draft_check(("a", "a failed", "https://ci/1"), ("b", "b failed", "https://ci/1"))
            self.tracker.say = Mock(side_effect=[None, scheduler.Error("factory.py say failed")])
            with self.assertRaisesRegex(scheduler.Error, "say failed"):
                self.run_draft_check(("a", "a failed", "https://ci/2"), ("b", "b failed", "https://ci/2"))
        self.assertEqual(list(scheduler.State(self.root / "state.json").data["requests"]), ["update/deploy/a"])

    def test_update_request_is_done_when_its_text_is_in_the_body(self):
        # The held recovery note carries no link, so its own text is the test.
        body = "<!-- watch-key: deploy/deploy -->\n\n- Link: https://ci/1"
        with self.drafts((body, "Team review")):
            self.run_draft_check(("deploy", "deploy failed", "https://ci/1"))
            self.run_draft_check()
            self.assertIn("update/deploy/deploy", scheduler.State(self.root / "state.json").data["requests"])
            note = scheduler.State(self.root / "state.json").data["requests"]["update/deploy/deploy"]["needle"]
            self.project.items[0]["content"]["body"] = f"> pm, now\n{note}\n\n---\n\n{body}"
            self.run_draft_check()
        self.assertEqual(scheduler.State(self.root / "state.json").data["requests"], {})

    def test_an_open_file_request_covers_the_finding_and_is_resent_once_after_30_minutes(self):
        with self.drafts():
            out = self.run_draft_check(("deploy", "deploy failed", "https://ci/1"))
            self.assertEqual(out[0].split("\t")[0], "new")
            self.engine().file("deploy", "deploy", "real")
            self.assertEqual(self.tracker.say.call_count, 1)
            self.assertEqual(self.run_draft_check(("deploy", "deploy failed", "https://ci/1")), [],
                             "not new again, not resent yet")
            self.now += datetime.timedelta(minutes=25)
            out = self.run_draft_check(("deploy", "deploy failed", "https://ci/1"), advance=False)
            self.assertEqual(out, ["resent\tfile/deploy/deploy"])
            resend = self.tracker.say.call_args
            self.assertEqual(resend.kwargs["to"], ("pm", "operator"))
            self.assertIn("board-request: file deploy/deploy", resend.args[0])
            self.now += datetime.timedelta(hours=2)
            out = self.run_draft_check(("deploy", "deploy failed", "https://ci/1"), advance=False)
            self.assertEqual(out, ["stalled\tfile/deploy/deploy"])
            self.assertEqual(self.tracker.say.call_count, 2, "resent once, then the operator acts")

    def test_a_file_request_is_done_by_the_draft_and_dropped_by_a_recovery(self):
        with self.drafts():
            self.run_draft_check(("deploy", "deploy failed", "https://ci/1"))
            self.engine().file("deploy", "deploy", "real")
            self.run_draft_check()    # recovered before pm filed it
            self.assertEqual(scheduler.State(self.root / "state.json").data["requests"], {})
            self.run_draft_check(("deploy", "deploy failed", "https://ci/2"))
            self.engine().file("deploy", "deploy", "real")
            self.project.add("<!-- watch-key: deploy/deploy -->\n", "Pile")
            self.run_draft_check(("deploy", "deploy failed", "https://ci/2"))
        self.assertNotIn("file/deploy/deploy", scheduler.State(self.root / "state.json").data["requests"])

    def test_dispatch_pm_sends_a_fix_request_without_a_draft_and_is_done_when_the_finding_goes(self):
        (self.folder / "deploy.md").write_text(
            CHECK.replace("sh probe.sh", "cat out; exit $(cat code)").replace("dispatch: auto\n", "")
            .replace("---\n", "---\ndispatch: pm\n", 1))
        with self.drafts():
            self.run_draft_check(("deploy", "card drifted", "https://board/1"))
            self.engine().file("deploy", "deploy", "real")
            text = self.tracker.say.call_args.args[0]
            self.assertTrue(text.startswith("board-request: fix deploy/deploy\n"), text)
            self.assertIn("Finding: card drifted", text)
            self.assertEqual(self.project.items, [], "a fix request opens no draft")
            out = self.run_draft_check(("deploy", "card drifted", "https://board/1"))
            self.assertEqual(out, [], "the finding is covered, not new again")
            self.assertIn("fix/deploy/deploy", scheduler.State(self.root / "state.json").data["requests"])
            self.run_draft_check()    # the finding no longer appears
        self.assertEqual(scheduler.State(self.root / "state.json").data["requests"], {})

    def test_dispatch_pm_needs_a_drafts_project(self):
        (self.folder / "deploy.md").write_text(
            CHECK.replace("sh probe.sh", "cat out; exit $(cat code)").replace("---\n", "---\ndispatch: pm\n", 1))
        self.run_check(("deploy", "card drifted", "https://board/1"))
        with self.assertRaisesRegex(scheduler.Error, "dispatch: pm but .*no `writer = \"pm\"`"):
            self.engine().file("deploy", "deploy", "real")

    def test_held_ticket_failing_again_then_recovering_gets_a_new_note(self):
        self.file_one()
        self.tracker.issues[1]["assignee"] = "bob"
        self.run_check()
        self.run_check(("deploy", "deploy failed", "https://ci/2"))
        self.run_check()
        self.assertEqual([c.split(":")[0] for c in self.tracker.issues[1]["comments"]],
                         ["Recovered", "Still failing", "Recovered"])

    def test_project_failure_keeps_the_ticket(self):
        self.run_check(("deploy", "deploy failed", "https://ci/1"))

        def fail(url):
            raise scheduler.Error("gh project item-add failed: missing scope")
        self.tracker.add_to_project = fail
        with self.assertRaisesRegex(scheduler.Error, "opened https://github.com/o/r/issues/1 but did not add it"
                                                     " to project o/8: gh project item-add failed"):
            self.engine().file("deploy", "deploy", "real")
        self.assertEqual(scheduler.State(self.root / "state.json").check("deploy")["pending"], {}, "saved")

    def test_closed_ticket_is_never_reopened(self):
        self.file_one()
        self.run_check()
        out = self.run_check(("deploy", "deploy failed", "https://ci/3"))
        self.assertEqual(out[0].split("\t")[0], "new")
        self.engine().file("deploy", "deploy", "real")
        self.assertEqual(self.tracker.issues[1]["state"], "closed")
        self.assertIn("- Previous ticket: https://github.com/o/r/issues/1", self.tracker.issues[2]["body"])

    def test_other_keys_keep_their_tickets(self):
        self.run_check(("a", "a failed", "https://ci/a"), ("b", "b failed", "https://ci/b"))
        self.engine().file("deploy", "a", "real")
        self.engine().file("deploy", "b", "real")
        self.tracker.writes.clear()
        out = self.run_check(("b", "b failed", "https://ci/b"))
        self.assertEqual(out, ["recovered\ta\thttps://github.com/o/r/issues/1\tclosed"])
        self.assertEqual(self.tracker.issues[2]["state"], "open")

    def test_broken_probe_touches_no_ticket(self):
        self.file_one()
        out = self.run_check(code=3)
        self.assertEqual(out, ["broken\tprobe\texit 3"])
        self.assertEqual(self.tracker.writes, [])
        self.assertEqual(self.tracker.issues[1]["state"], "open")
        self.assertEqual(self.state.last_run("deploy"), self.now, "the slot is recorded")

    def test_unreadable_source_keeps_its_open_findings(self):
        self.run_check(("web/ci", "red", "https://ci/1"), ("api/ci", "red", "https://ci/2"))
        e = self.engine()
        e.file("deploy", "web/ci", "real")
        e.file("deploy", "api/ci", "real")
        self.tracker.writes.clear()
        # web cannot be read: its ticket stays open, no comment, no new draft; api recovers as usual.
        out = self.run_check(("!unreadable", "web", "no token"), code=0)
        self.assertEqual(out, ["unreadable\tweb\tno token",
                               "recovered\tapi/ci\thttps://github.com/o/r/issues/2\tclosed"])
        self.assertEqual(self.tracker.writes, [("comment", 2), ("close", 2)])
        self.assertEqual(self.tracker.issues[1]["state"], "open")
        self.assertIn("web/ci", self.state.check("deploy")["findings"], "state keeps the unread source")
        # Readable again and still failing: the same ticket, nothing new.
        self.tracker.writes.clear()
        out = self.run_check(("web/ci", "red", "https://ci/1"))
        self.assertEqual(out, [])
        self.assertEqual(self.tracker.writes, [])
        self.assertEqual(len(self.tracker.issues), 2)
        # Readable again and green: the recovery is reported then.
        out = self.run_check()
        self.assertEqual(out, ["recovered\tweb/ci\thttps://github.com/o/r/issues/1\tclosed"])

    def test_an_unreadable_run_keeps_the_noise_streak(self):
        self.run_check(("web/ci", "red", "https://ci/1"))
        self.engine().noise("deploy", "web/ci", "flake")
        self.run_check(("!unreadable", "web", "no token"), code=0)
        out = self.run_check(("web/ci", "red", "https://ci/1"))
        self.assertIn("noise on the previous run too: file it", out[0])
        with self.assertRaisesRegex(scheduler.Error, "noise twice in a row"):
            self.engine().noise("deploy", "web/ci", "flake")

    def test_file_is_idempotent(self):
        self.run_check(("deploy", "deploy failed", "https://ci/1"))
        self.engine().file("deploy", "deploy", "real")
        self.state.check("deploy")["pending"]["deploy"] = self.state.check("deploy")["findings"]["deploy"]
        e = self.engine()
        e.file("deploy", "deploy", "real")
        self.assertEqual(self.out.getvalue(), "https://github.com/o/r/issues/1\n")
        self.assertEqual(len(self.tracker.issues), 1)

    def test_noise_twice_in_a_row_is_real(self):
        self.run_check(("deploy", "deploy failed", "https://ci/1"))
        self.engine().noise("deploy", "deploy", "checkout: connection reset")
        self.assertEqual(self.tracker.writes, [])
        out = self.run_check(("deploy", "deploy failed", "https://ci/2"))
        self.assertEqual(out, ["new\tdeploy\tdeploy failed\thttps://ci/2\tnoise 1 in 7d, last 2026-12-10:"
                               " checkout: connection reset; noise on the previous run too: file it"])
        with self.assertRaisesRegex(scheduler.Error, "noise twice in a row is real"):
            self.engine().noise("deploy", "deploy", "runner lost")
        self.engine().file("deploy", "deploy", "noise twice in a row")
        self.assertEqual(len(self.tracker.issues), 1)

    def test_noise_after_a_green_run_is_allowed(self):
        self.run_check(("deploy", "deploy failed", "https://ci/1"))
        self.engine().noise("deploy", "deploy", "runner lost")
        self.run_check()
        self.run_check(("deploy", "deploy failed", "https://ci/2"))
        self.engine().noise("deploy", "deploy", "image pull 503")
        self.assertEqual(len(self.state.noise("deploy", "deploy")), 2)

    def test_a_broken_run_does_not_break_the_row(self):
        self.run_check(("deploy", "deploy failed", "https://ci/1"))
        self.engine().noise("deploy", "deploy", "runner lost")
        self.run_check(code=2)
        self.run_check(("deploy", "deploy failed", "https://ci/2"))
        with self.assertRaisesRegex(scheduler.Error, "twice in a row"):
            self.engine().noise("deploy", "deploy", "runner lost")

    def test_noise_history_keeps_twenty_and_lists(self):
        for i in range(25):
            self.run_check(("deploy", "deploy failed", f"https://ci/{i}"))
            self.engine().noise("deploy", "deploy", f"reason {i}")
            self.run_check()
        entries = self.state.noise("deploy", "deploy")
        self.assertEqual([e["reason"] for e in entries], [f"reason {i}" for i in range(5, 25)])
        e = self.engine()
        e.noise_list(datetime.timedelta(days=7))
        lines = self.out.getvalue().splitlines()
        self.assertEqual(len(lines), 4, "one every two days")
        self.assertEqual(lines[-1].split("\t")[1:], ["deploy/deploy", "reason 24", "https://ci/24"])

    def test_dry_run_writes_nothing(self):
        self.file_one()
        before = json.dumps(self.state.data, sort_keys=True)
        self.now += datetime.timedelta(days=1)
        self.probe()
        e = self.engine(dry_run=True)
        e.tracker = scheduler.GhTracker(e.config, dry_run=True, out=self.out)
        e.tracker.tickets = lambda check_id, state: list(self.tracker.open_tickets(check_id).values())
        with patch.object(scheduler.subprocess, "run", side_effect=AssertionError("gh write in a dry run")):
            e.check("deploy")
        self.assertEqual(self.out.getvalue().splitlines(), [
            'would run: gh issue comment 1 -R o/r --body "Recovered: the `deploy` check no longer reports `deploy`'
            ' (2026-12-11)."',
            "would run: gh issue close 1 -R o/r",
            "recovered\tdeploy\thttps://github.com/o/r/issues/1\tclosed",
            f"would save {self.root / 'state.json'}"])
        self.assertEqual(self.tracker.issues[1]["state"], "open")

    def test_dry_run_noise(self):
        self.run_check(("deploy", "deploy failed", "https://ci/1"))
        e = self.engine(dry_run=True)
        e.noise("deploy", "deploy", "runner lost")
        self.assertEqual(self.out.getvalue().splitlines(), ["would record deploy/deploy as noise: runner lost",
                                                            f"would save {self.root / 'state.json'}"])
        self.assertEqual(scheduler.State(self.root / "state.json").noise("deploy", "deploy"), [])


class GhTrackerTests(unittest.TestCase):
    def gh(self, outputs):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv[1:])
            return subprocess.CompletedProcess(argv, 0, outputs.pop(0), "")
        return calls, patch.object(scheduler.subprocess, "run", side_effect=run)

    def test_open_tickets(self):
        issues = [
            {"number": 3, "url": "u3", "body": "<!-- watch-key: deploy/a -->\nx", "comments": [{"body": "https://ci/2"}],
             "assignees": [], "projectItems": [{"status": {"name": "In Progress"}}]},
            {"number": 2, "url": "u2", "body": "<!-- watch-key: deploy/b -->", "comments": [],
             "assignees": [{"login": "ada"}], "projectItems": []},
            {"number": 1, "url": "u1", "body": "<!-- watch-key: deploy/c -->", "comments": [], "assignees": [],
             "projectItems": [{"status": {"name": "Todo"}}]},
            {"number": 5, "url": "u5", "body": "<!-- watch-key: deploy/d -->", "comments": [], "assignees": [],
             "projectItems": [{"status": {"name": "In review"}}]},
            {"number": 4, "url": "u4", "body": "no marker", "comments": [], "assignees": [], "projectItems": []},
        ]
        calls, run = self.gh([json.dumps(issues)])
        with run:
            tickets = scheduler.GhTracker(scheduler.Config("o/r", None, None)).open_tickets("deploy")
        self.assertEqual(calls, [["issue", "list", "-R", "o/r", "--label", "watch:deploy", "--state", "open",
                                  "--limit", "200", "--json", "number,url,body,comments,assignees,projectItems"]])
        self.assertEqual(sorted(tickets), ["a", "b", "c", "d"])
        self.assertEqual([tickets[k].held for k in "abcd"], [True, True, False, True])
        self.assertIn("https://ci/2", tickets["a"].text)

    def test_create_with_labels_and_project(self):
        outputs = [json.dumps([{"name": "watch"}]), "", "", "https://github.com/o/r/issues/7\n",
                   json.dumps({"id": "ITEM"}),
                   json.dumps({"data": {"repositoryOwner": {"projectV2": {
                       "id": "PROJ", "field": {"id": "F", "options": [{"id": "I", "name": "Idea"},
                                                                     {"id": "T", "name": "Todo"}]}}}}}),
                   ""]
        calls, run = self.gh(outputs)
        t = scheduler.GhTracker(scheduler.Config("o/r", "o/8", "ada"))
        with run:
            t.ensure_labels(["watch", "watch:deploy", "to-triage"])
            url = t.create("fix: x", "body", ["watch", "watch:deploy"], "ada")
            t.add_to_project(url)
        self.assertEqual(url, "https://github.com/o/r/issues/7")
        self.assertEqual(calls[1:4], [
            ["label", "create", "watch:deploy", "-R", "o/r"], ["label", "create", "to-triage", "-R", "o/r"],
            ["issue", "create", "-R", "o/r", "--title", "fix: x", "--body", "body", "--label", "watch", "--label",
             "watch:deploy", "--assignee", "ada"]])
        self.assertEqual(calls[-3:], [
            ["project", "item-add", "8", "--owner", "o", "--url", url, "--format", "json"],
            ["api", "graphql", "-f", f"query={scheduler.PROJECT_STATUS_QUERY}", "-f", "owner=o", "-F", "number=8"],
            ["project", "item-edit", "--id", "ITEM", "--project-id", "PROJ", "--field-id", "F",
             "--single-select-option-id", "T"]])
        self.assertFalse([c for c in calls if c[:2] in (["project", "view"], ["project", "field-list"])])

    def test_project_without_todo_is_an_error(self):
        for project in ({"id": "PROJ", "field": None}, {"id": "PROJ", "field": {"id": "F", "options": []}}, None):
            outputs = [json.dumps({"id": "ITEM"}), json.dumps({"data": {"repositoryOwner": {"projectV2": project}}})]
            calls, run = self.gh(outputs)
            with run, self.assertRaisesRegex(scheduler.Error, "no Status field with a Todo option; u7 was added"):
                scheduler.GhTracker(scheduler.Config("o/r", "o/8", "ada")).add_to_project("u7")
            self.assertEqual(len(calls), 2)

    def test_gh_failure_is_an_error(self):
        with patch.object(scheduler.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 1, "", "HTTP 401: Bad credentials")):
            with self.assertRaisesRegex(scheduler.Error, "gh issue list failed: HTTP 401"):
                scheduler.GhTracker(scheduler.Config("o/r", None, None)).open_tickets("deploy")


class FakeProject:
    """A GitHub project behind `gh api graphql`, holding draft items: answers the draft tracker's queries."""

    def __init__(self, statuses=("Idea", "Todo", "In Progress", "In review", "Waiting", "Done"), targets=None,
                 page=100, field="Target repository"):
        self.page, self.items, self.calls = page, [], []
        self.fields = [{"id": "S", "name": "Status", "options": [{"id": f"s-{n}", "name": n} for n in statuses]},
                       {}]    # a field of another type: the query's fragment leaves it empty
        if targets:
            self.fields.append({"id": "R", "name": field,
                                "options": [{"id": f"r-{n}", "name": n} for n in targets]})

    def add(self, body, status=None, assignees=0, created="2026-12-01T00:00:00Z"):
        n = len(self.items) + 1
        self.items.append({"id": f"I{n}", "databaseId": 100 + n, "status": status, "target": None,
                           "content": {"id": f"D{n}", "body": body, "createdAt": created,
                                       "assignees": {"totalCount": assignees}}})
        return self.items[-1]

    def option(self, field, option):
        field = next(f for f in self.fields if f.get("id") == field)
        return next(o["name"] for o in field["options"] if o["id"] == option)

    def run(self, argv, **kwargs):
        args = argv[1:]
        self.calls.append(args)
        assert args[:2] == ["api", "graphql"], args
        query, values = args[3].removeprefix("query="), {}
        for flag, pair in zip(args[4::2], args[5::2]):
            name, value = pair.split("=", 1)
            if name.endswith("[]"):
                values.setdefault(name[:-2], []).append(value)
            else:
                values[name] = int(value) if flag == "-F" else value
        out = self.answer(query, values)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"data": out}), "")

    def answer(self, query, v):
        if query == scheduler.DRAFT_ITEMS_QUERY:
            start = int(v.get("after", 0))
            nodes = [{"id": i["id"], "databaseId": i["databaseId"], "content": i["content"],
                      "status": i["status"] and {"name": i["status"]}} for i in self.items[start:start + self.page]]
            more = start + self.page < len(self.items)
            return {"repositoryOwner": {"projectV2": {
                "id": "P", "url": "https://github.com/users/o/projects/8", "fields": {"nodes": self.fields},
                "items": {"pageInfo": {"hasNextPage": more, "endCursor": str(start + self.page) if more else None},
                          "nodes": nodes}}}}
        if query == scheduler.USER_ID_QUERY:
            return {"user": {"id": f"U-{v['login']}"}}
        if query == scheduler.ADD_DRAFT:
            item = self.add(v["body"], assignees=len(v.get("assignees", [])), created="2026-12-09T08:00:00Z")
            item["content"]["title"] = v["title"]
            return {"addProjectV2DraftIssue": {"projectItem": {"id": item["id"], "databaseId": item["databaseId"],
                                                                "content": {"id": item["content"]["id"]}}}}
        if query == scheduler.SET_OPTION:
            item = next(i for i in self.items if i["id"] == v["item"])
            item["status" if v["field"] == "S" else "target"] = self.option(v["field"], v["option"])
            return {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": item["id"]}}}
        if query == scheduler.DRAFT_BODY_QUERY:
            return {"node": {"body": next(i["content"]["body"] for i in self.items if i["content"]["id"] == v["draft"])}}
        if query == scheduler.SET_BODY:
            draft = next(i["content"] for i in self.items if i["content"]["id"] == v["draft"])
            draft["body"] = v["body"]
            return {"updateProjectV2DraftIssue": {"draftIssue": {"id": draft["id"]}}}
        raise AssertionError(query)

    def writes(self):
        return [c for c in self.calls if c[3].startswith("query=mutation")]


class DraftTrackerTests(unittest.TestCase):
    def tracker(self, project, dry_run=False, drafts="o/8", writer="pm"):
        out = io.StringIO()
        t = scheduler.DraftTracker(scheduler.Config(None, None, None, drafts, writer=writer), paris(2026, 12, 9, 17, 5), PARIS,
                                   dry_run, out)
        t.sent = []
        t.on_sent = t.sent.append
        return t, out, patch.object(scheduler.subprocess, "run", side_effect=project.run)

    def test_finds_drafts_by_marker_across_pages(self):
        project = FakeProject(page=2)
        project.add("<!-- watch-key: deploy/a -->\nx", "Todo")
        project.add("<!-- watch-key: deploy/b -->", "In Progress")
        project.add("<!-- watch-key: deploy/c -->", None, assignees=1)
        project.add("<!-- watch-key: other/a -->", "Todo")
        project.items.append({"id": "I9", "databaseId": 9, "status": "Todo", "content": {}})    # an issue or PR
        project.add("<!-- watch-key: deploy/a -->", "Done", created="2026-11-01T00:00:00Z")
        project.add("<!-- watch-key: deploy/a -->", "Done", created="2026-11-20T00:00:00Z")
        project.add("<!-- watch-key: deploy/d -->", "Reference")
        project.add("<!-- watch-key: deploy/e -->", "Done")
        t, _, run = self.tracker(project)
        with run:
            tickets = t.open_tickets("deploy")
            closed = t.last_closed("deploy", "a")
        self.assertEqual(sorted(tickets), ["a", "b", "c", "d"])
        self.assertEqual([tickets[k].held for k in "abcd"], [False, True, True, True])
        self.assertEqual(tickets["a"].url, "https://github.com/users/o/projects/8?pane=issue&itemId=101")
        self.assertEqual(closed.number, 107)
        self.assertIsNone(t.last_closed("deploy", "b"))
        # Read once, in pages of the 1-point query; never `gh project item-list` or `field-list`.
        self.assertEqual([c[4:] for c in project.calls], [
            ["-f", "owner=o", "-F", "number=8"], ["-f", "owner=o", "-F", "number=8", "-f", "after=2"],
            ["-f", "owner=o", "-F", "number=8", "-f", "after=4"], ["-f", "owner=o", "-F", "number=8", "-f", "after=6"],
            ["-f", "owner=o", "-F", "number=8", "-f", "after=8"]])

    def test_create_sends_a_request_with_the_fields_of_each_board(self):
        for statuses, targets, status, target in (
                (("Idea", "Todo", "In Progress", "In review", "Waiting", "Done"), None, "Todo", None),
                (("Idea", "Pile", "In Progress", "Monitoring", "Waiting", "Done", "Reference"), ["app", "infra"],
                 "Pile", "app"),
                (("Todo", "Done"), ["infra"], "Todo", None)):
            with self.subTest(status=status, target=target):
                project = FakeProject(statuses, targets)
                t, _, run = self.tracker(project)
                t.say = Mock()
                with run:
                    url = t.create("fix: x", "<!-- watch-key: deploy/a -->\n- Link: l\n", ["watch"], "ada", "owner/App")
                self.assertEqual(url, "(request sent to pm)")
                text = t.say.call_args.args[0]
                self.assertTrue(text.startswith("board-request: file deploy/a\n"), text)
                self.assertIn(f"Title: fix: x\nStatus: {status}\n", text)
                self.assertEqual("Target repository: app" in text, target is not None)
                self.assertIn("Assignee: ada", text)
                self.assertIn("Body:\n<<<\n<!-- watch-key: deploy/a -->\n- Link: l\n>>>", text)
                self.assertEqual(project.writes(), [], "the tracker never writes the board")
                self.assertEqual([(r["kind"], r["check"], r["key"]) for r in t.sent], [("file", "deploy", "a")])

    def test_board_without_a_filing_status_is_an_error(self):
        project = FakeProject(("Idea", "Done"))
        t, _, run = self.tracker(project)
        t.say = Mock()
        with run, self.assertRaisesRegex(scheduler.Error, "no Status field with a Todo or Pile option"):
            t.create("fix: x", "<!-- watch-key: deploy/a -->", [], None)
        t.say.assert_not_called()

    def test_follow_up_and_resolve_are_requests(self):
        project = FakeProject()
        project.add("<!-- watch-key: deploy/a -->\n\n- Link: https://ci/1", "Todo")
        t, _, run = self.tracker(project)
        t.say = Mock()
        with run:
            ticket = t.open_tickets("deploy")["a"]
            t.comment(ticket, "Still failing: red\n\nhttps://ci/2")
            t.resolve(ticket, "Recovered.")
        update, close = (c.args[0] for c in t.say.call_args_list)
        self.assertTrue(update.startswith("board-request: update deploy/a\n"), update)
        self.assertIn("> scheduler, 2026-12-09 17:05\nStill failing: red\n\nhttps://ci/2", update)
        self.assertTrue(close.startswith("board-request: close deploy/a\n"), close)
        self.assertIn("Then set the draft's Status to Done.", close)
        self.assertEqual([(r["kind"], r["needle"]) for r in t.sent],
                         [("update", "https://ci/2"), ("close", "Recovered.")])
        self.assertEqual(project.writes(), [])
        self.assertEqual(project.items[0]["status"], "Todo", "only pm moves the card")

    def test_the_board_field_is_found_under_either_name(self):
        for field in ("Target repository", "Target repo"):
            with self.subTest(field=field):
                project = FakeProject(("Idea", "Pile", "Done"), ["app"], field=field)
                t, _, run = self.tracker(project, writer=None)
                t.say = Mock()
                with run:
                    t.create("fix: x", "<!-- watch-key: deploy/a -->", [], None, "o/app")
                self.assertEqual(project.items[0]["target"], "app")

    def test_dry_run_prints_the_requests(self):
        project = FakeProject(("Idea", "Pile", "Done"), ["app"])
        project.add("<!-- watch-key: deploy/a -->", "Pile")
        t, out, run = self.tracker(project, dry_run=True)
        with run:
            ticket = t.open_tickets("deploy")["a"]
            t.create("fix: x", "<!-- watch-key: deploy/b -->", [], None, "o/app")
            t.resolve(ticket, "Recovered.")
        self.assertEqual(project.writes(), [])
        printed = out.getvalue()
        self.assertIn("would send to pm:\nboard-request: file deploy/b", printed)
        self.assertIn("Target repository: app", printed)
        self.assertIn("would send to pm:\nboard-request: close deploy/a", printed)

    def test_create_writes_the_board_directly_without_a_writer(self):
        for statuses, targets, status, target in (
                (("Idea", "Todo", "In Progress", "In review", "Waiting", "Done"), None, "Todo", None),
                (("Idea", "Pile", "In Progress", "Monitoring", "Waiting", "Done", "Reference"), ["app", "infra"],
                 "Pile", "app")):
            with self.subTest(status=status, target=target):
                project = FakeProject(statuses, targets)
                t, _, run = self.tracker(project, writer=None)
                t.say = Mock()
                with run:
                    url = t.create("fix: x", "<!-- watch-key: deploy/a -->", ["watch"], "ada", "owner/App")
                    ticket = t.open_tickets("deploy")["a"]
                item = project.items[0]
                self.assertEqual(url, ticket.url)
                self.assertEqual((item["status"], item["target"], item["content"]["title"]), (status, target, "fix: x"))
                self.assertEqual(item["content"]["assignees"]["totalCount"], 1)
                self.assertFalse(ticket.held)    # assigned to the owner, but still in Todo
                t.say.assert_not_called()

    def test_follow_up_and_resolve_write_the_board_directly_without_a_writer(self):
        project = FakeProject()
        project.add("<!-- watch-key: deploy/a -->\n\n- Link: https://ci/1", "Todo")
        t, _, run = self.tracker(project, writer=None)
        with run:
            ticket = t.open_tickets("deploy")["a"]
            project.items[0]["content"]["body"] += "\n\nEdited by hand."    # after the run's first read
            t.comment(ticket, "Still failing: red\n\nhttps://ci/2")
            t.resolve(ticket, "Recovered.")
        self.assertEqual(project.items[0]["content"]["body"],
                         "> scheduler, 2026-12-09 17:05\nRecovered.\n\n---\n\n"
                         "> scheduler, 2026-12-09 17:05\nStill failing: red\n\nhttps://ci/2\n\n---\n\n"
                         "<!-- watch-key: deploy/a -->\n\n- Link: https://ci/1\n\nEdited by hand.")
        self.assertEqual(project.items[0]["status"], "Done")

    def test_dry_run_prints_the_direct_writes_without_a_writer(self):
        project = FakeProject(("Idea", "Pile", "Done"), ["app"])
        project.add("<!-- watch-key: deploy/a -->", "Pile")
        t, out, run = self.tracker(project, dry_run=True, writer=None)
        with run:
            ticket = t.open_tickets("deploy")["a"]
            self.assertEqual(t.create("fix: x", "body", [], None, "o/app"), "(new draft)")
            t.comment(ticket, "Still failing")
            t.close(ticket)
        self.assertEqual(project.writes(), [])
        self.assertEqual(out.getvalue().splitlines(), [
            "would add a draft to project o/8: fix: x",
            "would set its Status to Pile and its Target repository to app",
            f"would add to the top of {ticket.url}: \"Still failing\"",
            f"would set Status of {ticket.url} to Done"])

    def test_a_recovery_note_without_a_link_is_matched_on_its_first_line(self):
        project = FakeProject()
        project.add("<!-- watch-key: deploy/a -->", "Todo")
        t, _, run = self.tracker(project)
        t.say = Mock()
        with run:
            t.comment(t.open_tickets("deploy")["a"], "Recovered: the check is green.\n\nSomeone is working on it.")
        self.assertEqual(t.sent[0]["needle"], "Recovered: the check is green.")


    def test_send_runs_say_from_a_file_and_reports_a_refusal(self):
        project = FakeProject()
        t, _, _ = self.tracker(project)
        t.request_dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, t.request_dir)
        done = subprocess.CompletedProcess([], 0, "message 7\n@pm: delivered\n", "")
        with patch.object(scheduler.subprocess, "run", return_value=done) as run:
            t.send("board-request: close deploy/a\n", to=("pm", "operator"))
        argv = run.call_args.args[0]
        self.assertEqual(argv[2:5], ["say", "pm", "operator"])
        self.assertEqual(pathlib.Path(argv[-1]).read_text(), "board-request: close deploy/a\n")
        refused = subprocess.CompletedProcess([], 2, "", "nothing sent: @pm is not running")
        with patch.object(scheduler.subprocess, "run", return_value=refused), \
                self.assertRaisesRegex(scheduler.Error, "nothing sent: @pm is not running"):
            t.send("x")


STATUS_CONFIG = ('tracker = "o/r"\nassignee = "ada"\n[status]\nproject = "o/8"\nschedule = "17,47 * * * *"\n'
                 'names = { ada = "Ada" }\nemojis = { app = "🛒" }\n')


def item(ref, status, agent=None, review=None, closed_at=None, updated="2026-12-09T07:00:00Z", labels=(),
         assignees=(), title=None):
    number = ref.split("#")[1]
    return scheduler.Item(ref, f"https://github.com/o/{ref.split('#')[0]}/issues/{number}", title or f"title {ref}",
                          f"o/{ref.split('#')[0]}", status, agent, review, closed_at is not None,
                          scheduler.parse_gh_time(closed_at), scheduler.parse_gh_time(updated), list(labels),
                          list(assignees))


class FakeStatus:
    """The status source in memory: a board, members, and the posts it gets."""

    def __init__(self, items=(), last_update=None, members=(), usage=None, last_body=None):
        self.items, self.last_update, self.member_rows, self.usage_data = list(items), last_update, list(members), usage
        self.last_body = last_body
        self.posts = []

    def board(self):
        return scheduler.Board("P1", "https://github.com/users/o/projects/8", self.last_update, self.items,
                               last_body=self.last_body)

    def members(self):
        return self.member_rows

    def usage(self):
        return self.usage_data

    def post(self, board, status, body):
        self.posts.append((status, body))

    def sentences(self):
        """A sentence for every item, its title, as the scheduler writes before a real post."""
        return {i.url or i.ref: i.title for i in self.items}


class StatusTests(unittest.TestCase):
    """The status update: config, timer, what it says, its status and its silence."""

    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.folder = self.root / "watch"
        self.folder.mkdir()
        (self.folder / "config.toml").write_text(STATUS_CONFIG)
        (self.folder / "deploy.md").write_text(CHECK)
        self.state = scheduler.State(self.root / "state.json")
        self.now = paris(2026, 12, 9, 9, 17, 30)    # just after the 08:17 UTC slot, as when `due` fires
        self.since, self.until = utc(2026, 12, 9, 7, 47), utc(2026, 12, 9, 8, 17)

    def engine(self, source, dry_run=False):
        self.out = io.StringIO()
        return scheduler.Engine(self.folder, self.root, scheduler.load_config(self.folder),
                                scheduler.load_checks(self.folder), self.state, FakeTracker(), self.now, self.out,
                                PARIS, dry_run, source)

    def board(self, items=(), people=None):
        return scheduler.Board("P1", "https://github.com/users/o/projects/8", None, list(items), people or {})

    def compose(self, items=(), members=(), names=None, people=None, sentences=None, emojis=None):
        return scheduler.compose_status(self.board(items, people), list(members), self.since, self.until, "ada",
                                        names, PARIS, sentences, emojis=emojis)

    def test_config(self):
        status = scheduler.load_config(self.folder).status
        self.assertEqual((status.project, status.schedule.text, status.names, status.emojis, status.language),
                         ("o/8", "17,47 * * * *", {"ada": "Ada"}, {"app": "🛒"}, "fr"))
        (self.folder / "config.toml").write_text(STATUS_CONFIG + 'language = "en"\n')
        self.assertEqual(scheduler.load_config(self.folder).status.language, "en")
        self.assertIsNone(scheduler.Config("o/r", None, None).status)
        for text, message in (("[status]\nschedule = \"17 * * * *\"\n", "status.project must be"),
                              ("[status]\nproject = \"o/8\"\n", "status.schedule"),
                              ("[status]\nproject = \"o/8\"\nschedule = \"17 * * * *\"\nrepos = [\"o/r\"]\n",
                               "unknown key status.repos"),
                              ("[status]\nproject = \"o/8\"\nschedule = \"17 * * * *\"\nevery = 30\n",
                               "unknown key status.every"),
                              ("[status]\nproject = \"o/8\"\nschedule = \"17 * * * *\"\nnames = [\"ada\"]\n",
                               "status.names must be"),
                              ("[status]\nproject = \"o/8\"\nschedule = \"17 * * * *\"\nemojis = { app = \"\" }\n",
                               "status.emojis must be"),
                              ("[status]\nproject = \"o/8\"\nschedule = \"17 * * * *\"\nlanguage = \"de\"\n",
                               "status.language must be one of en, fr"),
                              ("status = \"o/8\"\n", "status must be a table")):
            (self.folder / "config.toml").write_text('tracker = "o/r"\n' + text)
            with self.subTest(text=text), self.assertRaisesRegex(scheduler.Error, message):
                scheduler.load_config(self.folder)

    def test_crons_and_due(self):
        e = self.engine(FakeStatus())
        e.crons()
        self.assertEqual(self.out.getvalue(), "47 8 * * 1-5\n17,47 * * * *\n")
        e = self.engine(FakeStatus())
        e.due()
        self.assertEqual(self.out.getvalue(), "deploy\nstatus\n")
        self.engine(FakeStatus()).status(sentences={})
        e = self.engine(FakeStatus())
        e.due()
        self.assertEqual(self.out.getvalue(), "deploy\n", "the status update ran for this slot")
        self.now += datetime.timedelta(minutes=30)
        e = self.engine(FakeStatus())
        e.due()
        self.assertEqual(self.out.getvalue(), "deploy\nstatus\n")

    def test_a_check_cannot_take_the_status_id(self):
        (self.folder / "status.md").write_text(CHECK)
        with self.assertRaisesRegex(scheduler.Error, "status names the status update"):
            self.engine(FakeStatus())

    def test_status_needs_the_table(self):
        (self.folder / "config.toml").write_text('tracker = "o/r"\n')
        with self.assertRaisesRegex(scheduler.Error, "no \\[status\\] table"):
            self.engine(None).status()

    def test_nothing_worked_on_is_silent(self):
        at = "2026-12-09T08:00:00Z"
        quiet = [item("app#1", "In Progress", agent="dev"),                  # held, but not touched in the window
                 item("app#2", "Todo", updated=at), item("app#3", "Idea", updated=at),    # triage is no work
                 item("app#5", "Pile", updated=at), item("app#6", "Reference", updated=at),    # the Work project's
                 item("app#4", "Done", closed_at="2026-12-09T07:00:00Z", updated=at)]     # closed before it
        self.assertIsNone(self.compose(quiet, [("dev", "lead-dev", "working")]))
        self.assertEqual(scheduler.worked_items(self.board(quiet), self.since, self.until), [])
        source = FakeStatus(quiet, last_update=self.since, members=[("dev", "lead-dev", "working")])
        for items in (False, True):
            with self.subTest(items=items):
                self.engine(source).status(items=items)
                self.assertEqual((source.posts, self.out.getvalue()),
                                 ([], "unchanged\tsince\t2026-12-09T07:47:00+00:00\n"))
                self.assertEqual(scheduler.State(self.root / "state.json").data["status"],
                                 {"last_run": scheduler.iso(self.now)})

    def test_each_change_posts(self):
        at = "2026-12-09T08:00:00Z"
        cases = {
            "moved": [item("app#1", "In review", updated=at)],
            "closed": [item("app#1", "Done", closed_at=at)],
            "draft done": [scheduler.Item("note", None, "note", None, "Done", None, None, False, None,
                                          scheduler.parse_gh_time(at), [], [])],
        }
        for name, items in cases.items():
            with self.subTest(name=name):
                self.assertIsNotNone(self.compose(items))

    def test_items(self):
        at = "2026-12-09T08:00:00Z"
        board = self.board([
            item("app#1", "In Progress", agent="dev-1", title="feat(ui)!: add a search bar"),
            item("app#2", "In review", agent="dev-2", updated=at, title="fix: keep the cart on reload"),
            item("app#3", "Waiting", updated=at, title="docs: explain the setup"),
            item("app#4", "Waiting", assignees=["bob"], updated=at, title="no label here"),
            item("app#5", "Monitoring", agent="dev-3", title="ci: run the tests twice"),
            item("app#6", "Done", closed_at=at, title="fix: x"),
            item("app#7", "Todo", agent="dev-4"),
            item("lib#8", "Blocked", updated=at, title="chore: y"),
            item("lib#9", "Team review", updated=at, title="fix: z"),
        ], people={"bob": "Bob B"})
        found = scheduler.worked_items(board, self.since, self.until, "ada", {"ada": "Ada"})
        self.assertEqual([(f["key"].rsplit("/", 1)[1], f["project"], f["category"], f["state"], f["title"])
                          for f in found], [
            ("1", "app", "Fonctionnalités", "en cours d'implémentation", "add a search bar"),
            ("2", "app", "Correctifs", "en revue", "keep the cart on reload"),
            ("3", "app", "Améliorations", "en attente de Ada", "explain the setup"),
            ("4", "app", "Améliorations", "en attente de Bob B", "no label here"),
            ("5", "app", "Améliorations", "en cours d'implémentation", "run the tests twice"),
            ("6", "app", "Correctifs", "mergé", "x"),
            ("8", "lib", "Améliorations", "blocked", "y"),
            ("9", "lib", "Correctifs", "en revue par l'équipe", "z"),
        ])
        self.assertEqual(found[0]["key"], found[0]["url"])
        english = scheduler.worked_items(board, self.since, self.until, lang="en")
        self.assertEqual(english[-1]["state"], "in team review")

    def test_body(self):
        at = "2026-12-09T08:00:00Z"
        items = [
            item("app#1", "In Progress", agent="dev-1", updated=at, title="feat: add a search bar"),
            item("app#2", "In review", agent="dev-2", review="rev", title="fix: keep the cart on reload"),
            item("app#3", "Done", agent="dev-3", closed_at=at, title="refactor: split the cart module"),
            item("app#4", "Done", closed_at="2026-12-09T07:00:00Z"),
            item("lib#5", "In Progress", agent="dev-2", title="chore: bump the parser"),
        ]
        members = [("operator", "operator", "done"), ("dev-1", "lead-dev", "working"),
                   ("dev-2", "lead-dev", "done"), ("dev-3", "lead-dev", "done"), ("dev-4", "lead-dev", "working"),
                   ("rev", "reviewer", "working"), ("scheduler", "scheduler", "working")]
        url = lambda repo, n: f"https://github.com/o/{repo}/issues/{n}"
        sentences = {url("app", 1): "Les clients peuvent chercher un produit par son nom."}
        status, body = self.compose(items, members, sentences=sentences, emojis={"app": "🛒"})
        self.assertEqual(status, "ON_TRACK")
        self.assertEqual(body, "\n".join([
            "> De 08:47 à 09:17.",
            "",
            "---",
            "",
            "### 🛒 app",
            "",
            "Fonctionnalités :",
            f"- 🟠 [Les clients peuvent chercher un produit par son nom.]({url('app', 1)})",
            "",
            "Correctifs :",
            f"- 🔵 [keep the cart on reload]({url('app', 2)})",
            "",
            "Améliorations :",
            f"- 🟢 [split the cart module]({url('app', 3)})",
            "",
            "---",
            "",
            "### lib",
            "",
            "Améliorations :",
            f"- 🟠 [bump the parser]({url('lib', 5)})",
            "",
            "---",
            "",
            "🟢 mergé · 🔵 en revue · 🟠 en cours d'implémentation · 🟣 en attente",
        ]) + "\n")
        # No jargon and no member name, working, idle or reviewing; the legend's « en revue » aside.
        for jargon in ("#", "feat", "fix:", "In Progress", "Poussé", "Fermé", "dev-1", "dev-2", "dev-3", "dev-4",
                       "rev"):
            self.assertNotIn(jargon, body.replace("https://github.com", "").replace("### ", "").replace(
                scheduler.LEGEND, ""), jargon)

    def test_projects(self):
        at = "2026-12-09T08:00:00Z"
        draft = scheduler.Item("note", None, "note", None, "In Progress", "dev-1", None, False, None,
                               scheduler.parse_gh_time(at), [], [])
        items = [item("app#1", "In Progress", agent="dev-1", updated=at), item("web#2", "In Progress", agent="dev-1"),
                 item("web#3", "In review", agent="dev-2"), draft]
        _, body = self.compose(items, [("dev-1", "lead-dev", "working"), ("dev-2", "lead-dev", "done")])
        sections = [line for line in body.splitlines() if line.startswith("### ")]
        self.assertEqual(sections, ["### app", "### Hors dépôt", "### web"],
                         "by name, case aside, whatever the item count: web has the most")
        self.assertIn("### Hors dépôt\n\nAméliorations :\n- 🟠 note\n", body, "a draft has no link")

    def test_english_body_by_target_repo(self):
        """A project with a Target repository field, as the Work project: its items are drafts and PRs of other owners."""
        at = "2026-12-09T08:00:00Z"
        draft = lambda title, status, target=None, **kw: scheduler.Item(
            title, None, title, None, status, kw.get("agent"), None, kw.get("closed_at") is not None,
            scheduler.parse_gh_time(kw.get("closed_at")), scheduler.parse_gh_time(kw.get("updated", at)),
            list(kw.get("labels", ())), list(kw.get("assignees", ())), target)
        pr = scheduler.Item("acme/shop#7", "https://github.com/acme/shop/pull/7", "fix: keep the cart on reload",
                            "acme/shop", "In review", "dev-2", None, False, None, scheduler.parse_gh_time(at), [], [],
                            "shop")
        items = [draft("feat: add a search bar", "In Progress", "shop", agent="dev-1"), pr,
                 draft("chore: bump the parser", "Done", "parser", closed_at=at),
                 draft("docs: explain the setup", "Waiting", "parser"),
                 draft("research: compare two queues", "In Progress", agent="dev-3"),
                 draft("fix: deploy: red", "Todo", labels=["watch"])]
        members = [("dev-1", "lead-dev", "blocked"), ("dev-2", "lead-dev", "working")]
        board = self.board(items, {"ada": "Ada L"})
        found = scheduler.worked_items(board, self.since, self.until, "ada", lang="en")
        self.assertEqual([(f["project"], f["category"], f["state"]) for f in found], [
            ("shop", "Features", "in progress"), ("shop", "Fixes", "in review"), ("parser", "Improvements", "merged"),
            ("parser", "Improvements", "waiting on Ada L"), ("No repo", "Improvements", "in progress")])
        sentences = {"feat: add a search bar": "Customers can search a product by name."}
        status, body = scheduler.compose_status(board, members, self.since, self.until, "ada", None, PARIS,
                                                sentences, lambda: "Claude usage: unknown", {"shop": "🛒"}, "en")
        self.assertEqual(status, "AT_RISK")
        self.assertEqual(body, "\n".join([
            "At risk: 1 agent blocked; 1 waits on Ada L; 1 red check.",
            "",
            "> From 08:47 to 09:17.",
            "",
            "---",
            "",
            "### No repo",
            "",
            "Improvements:",
            "- 🟠 compare two queues",
            "",
            "---",
            "",
            "### parser",
            "",
            "Improvements:",
            "- 🟢 bump the parser",
            "- 🟣 explain the setup waiting on Ada L",
            "",
            "---",
            "",
            "### 🛒 shop",
            "",
            "Features:",
            "- 🟠 Customers can search a product by name.",
            "",
            "Fixes:",
            "- 🔵 [keep the cart on reload](https://github.com/acme/shop/pull/7)",
            "",
            "---",
            "",
            "### ⏳ Waiting on Ada L",
            "- docs: explain the setup — Waiting",
            "",
            "---",
            "",
            "### 🚨 Red checks",
            "- fix: deploy: red",
            "",
            "---",
            "",
            "Claude usage: unknown",
            "",
            "🟢 merged · 🔵 in review · 🟠 in progress · 🟣 waiting",
        ]) + "\n")
        for french in ("De ", "Attend", "risque", "Correctifs", "Hors dépôt", "mergé", "rouge"):
            self.assertNotIn(french, body, french)
        self.assertEqual(scheduler.item_line("x", None, "blocked", "en"), "x — blocked", "a Status the legend lacks")
        self.assertEqual(scheduler.TEXTS["en"]["waits"](2, "Ada"), "2 wait on Ada")
        self.assertEqual(scheduler.TEXTS["en"]["blocked"](2), "2 agents blocked")
        self.assertEqual(scheduler.TEXTS["en"]["red_checks"](2), "2 red checks")

    def test_english_update_chains(self):
        """The next window starts where an English header says the last one ended, and the engine writes English."""
        (self.folder / "config.toml").write_text(STATUS_CONFIG + 'language = "en"\n')
        moved = item("app#1", "In review", updated="2026-12-09T07:30:00Z")
        source = FakeStatus([moved], last_update=utc(2026, 12, 9, 7, 47, 1), last_body="> From 07:47 to 08:17.\n")
        self.engine(source).status(sentences=source.sentences())
        self.assertTrue(source.posts[0][1].startswith("> From 08:17 to 09:17.\n"), source.posts[0][1])
        self.assertTrue(source.posts[0][1].endswith("\nClaude usage: unknown\n\n" + scheduler.legend("en") + "\n"))
        board = scheduler.Board("P1", "", utc(2026, 12, 9, 0, 5), [], last_body="At risk: x.\n\n> From 00:30 to 01:00.\n")
        self.assertEqual(scheduler.previous_end(board, PARIS), utc(2026, 12, 9, 0, 0))
        e = self.engine(FakeStatus([item("app#1", "In review", updated="2026-12-09T07:55:00Z")],
                                   last_update=self.since))
        e.status(items=True)
        self.assertEqual(json.loads(self.out.getvalue())[0]["state"], "in review")

    def test_waiting_names(self):
        moved = item("app#1", "In Progress", updated="2026-12-09T08:00:00Z")
        items = [moved, item("app#2", "Waiting", assignees=["ada"]), item("app#3", "Waiting", assignees=["bob"]),
                 item("app#4", "Waiting"), item("app#5", "Todo", assignees=["ada"])]
        status, body = self.compose(items, people={"ada": "Ada Lovelace", "bob": "Bob B"})
        self.assertTrue(body.startswith("À risque : 3 attendent Ada Lovelace ; 1 attend Bob B.\n"), body)
        self.assertIn("### ⏳ Attend Ada Lovelace\n- [app#2]", body, "the profile name")
        self.assertIn("- [app#4](https://github.com/o/app/issues/4) title app#4 — Waiting\n- [app#5]", body,
                      "a Waiting card without assignee is the owner's")
        _, body = self.compose(items, names={"ada": "Ada"}, people={"ada": "Ada Lovelace"})
        self.assertIn("### ⏳ Attend Ada\n", body, "the configured name first")
        self.assertIn("### ⏳ Attend bob\n", body, "the login without a profile name")

    def test_at_risk(self):
        moved = item("app#1", "In Progress", updated="2026-12-09T08:00:00Z")
        cases = {
            "blocked": ([moved], [("dev", "lead-dev", "blocked")], "1 agent bloqué", None),
            "waiting": ([moved, item("app#2", "Waiting")], [], "1 attend ada", "### ⏳ Attend ada"),
            "assigned": ([moved, item("app#2", "Todo", assignees=["ada"]),
                          item("app#3", "Idea", assignees=["ada"]), item("app#6", "Reference", assignees=["ada"])],
                         [], "1 attend ada", "### ⏳ Attend ada"),
            "red check": ([moved, item("agents#4", "Todo", labels=["watch"]),
                           item("agents#5", "Done", labels=["watch"], closed_at="2026-12-09T06:00:00Z")], [],
                          "1 check rouge", "### 🚨 Checks rouges"),
        }
        for name, (items, members, risk, section) in cases.items():
            with self.subTest(name=name):
                status, body = self.compose(items, members)
                self.assertEqual(status, "AT_RISK")
                self.assertTrue(body.startswith(f"À risque : {risk}.\n\n> De 08:47 à 09:17.\n"), body)
                if section:
                    self.assertIn(f"\n---\n\n{section}\n", body, "its own section, after a rule")

    def test_item_lines(self):
        url = "https://github.com/o/app/issues/1"
        for state, line in (("mergé", f"🟢 [x]({url})"), ("en revue", f"🔵 [x]({url})"),
                            ("en cours d'implémentation", f"🟠 [x]({url})"),
                            ("en attente de Ada", f"🟣 [x]({url}) en attente de Ada"),
                            ("en attente", f"🟣 [x]({url}) en attente"),
                            ("blocked", f"[x]({url}) — blocked")):    # a Status the legend does not know
            with self.subTest(state=state):
                self.assertEqual(scheduler.item_line("x", url, state), line)
        self.assertEqual(scheduler.item_line("note", None, "en revue"), "🔵 note", "a draft has no link")

    def test_window(self):
        moved = item("app#1", "In Progress", updated="2026-12-09T07:48:00Z")
        for last, since, until, header in (
                (utc(2026, 12, 9, 7, 47, 40), None, None, "> De 08:47 à 09:17."),    # the last post, on its slot
                (None, None, None, "> De 08:47 à 09:17."),                       # the previous slot without one
                (utc(2026, 12, 9, 7, 30), utc(2026, 12, 9, 7, 0), utc(2026, 12, 9, 7, 50), "> De 08:00 à 08:50.")):
            with self.subTest(header=header, since=since):
                source = FakeStatus([moved], last_update=last)
                self.engine(source).status(since=since, until=until, sentences=source.sentences())
                self.assertEqual(len(source.posts), 1)
                self.assertTrue(source.posts[0][1].startswith(header + "\n"), source.posts[0][1])
        source = FakeStatus([item("app#1", "In Progress", updated="2026-12-09T07:46:00Z")],
                            last_update=utc(2026, 12, 9, 7, 47, 40))
        self.engine(source).status(sentences=source.sentences())
        self.assertEqual(source.posts, [], "a card moved in the previous update's window")

    def test_a_post_past_the_slot_skips_none(self):
        """An update computed just before the 08:47 slot ends at 08:17 even when GitHub stamps it 08:47:01."""
        moved = item("app#1", "In review", updated="2026-12-09T07:30:00Z")    # 08:30 Paris, after 08:17
        for body in ("> De 07:47 à 08:17.\n", "À risque : 1 attend Ada.\n\n> De 07:47 à 08:17.\n",
                     # the header of an update posted before it was quoted
                     "De 07:47 à 08:17.\n", "À risque : 1 attend Ada.\n\nDe 07:47 à 08:17.\n"):
            with self.subTest(body=body):
                source = FakeStatus([moved], last_update=utc(2026, 12, 9, 7, 47, 1), last_body=body)
                self.engine(source).status(sentences=source.sentences())
                self.assertTrue(source.posts[0][1].startswith("> De 08:17 à 09:17.\n"), source.posts[0][1])
        source = FakeStatus([moved], last_update=utc(2026, 12, 9, 7, 47, 1), last_body="posted by hand")
        self.engine(source).status(sentences=source.sentences())
        self.assertEqual(source.posts, [], "without the header, the slot of its post: 08:47")
        board = scheduler.Board("P1", "", utc(2026, 12, 9, 0, 5), [], last_body="De 00:30 à 01:00.\n")
        self.assertEqual(scheduler.previous_end(board, PARIS), utc(2026, 12, 9, 0, 0), "a window ending at midnight")
        board.last_body = "> De 23:30 à 23:59.\n"
        self.assertEqual(scheduler.previous_end(board, PARIS), utc(2026, 12, 8, 22, 59), "the day before")

    def test_consecutive_updates_chain(self):
        """Each update starts at the slot the previous one ended on, a late catch-up post after a resync included."""
        a = item("app#1", "In review", updated="2026-12-09T08:00:00Z", title="a")
        b = item("app#2", "In review", updated="2026-12-09T08:17:45Z", title="b")    # after the slot, before its post
        c = item("app#3", "In review", updated="2026-12-09T09:00:00Z", title="c")    # before the catch-up's post
        source = FakeStatus([a, b, c], last_update=utc(2026, 12, 9, 7, 47, 40))
        for now, header, listed in (
                (utc(2026, 12, 9, 8, 17, 30), "> De 08:47 à 09:17.", "a"),
                (utc(2026, 12, 9, 9, 5), "> De 09:17 à 09:47.", "b"),     # catch-up: the 09:47 slot, posted at 10:05
                (utc(2026, 12, 9, 9, 6), None, None),                   # the same slot again, after a second resync
                (utc(2026, 12, 9, 9, 17, 20), "> De 09:47 à 10:17.", "c")):
            with self.subTest(now=now):
                self.now, posts = now, len(source.posts)
                self.engine(source).status(sentences=source.sentences())
                if header is None:
                    self.assertEqual(len(source.posts), posts, "an empty window posts nothing")
                    continue
                body = source.posts[-1][1]
                self.assertTrue(body.startswith(header + "\n"), body)
                self.assertEqual([t for t in "abc" if f"[{t}](" in body], [listed], "each item in one window only")
                source.last_update, source.last_body = now + datetime.timedelta(seconds=3), body

    def test_items_then_sentences(self):
        at = "2026-12-09T07:55:00Z"
        source = FakeStatus([item("app#1", "In Progress", agent="dev", updated=at, title="feat: add search")],
                            last_update=self.since)
        e = self.engine(source)
        e.status(items=True)
        found = json.loads(self.out.getvalue())
        self.assertEqual([f["title"] for f in found], ["add search"])
        self.assertEqual(source.posts, [])
        self.assertFalse((self.root / "state.json").exists(), "the post that follows saves the run")
        path = self.root / "sentences.json"
        path.write_text(json.dumps({found[0]["key"]: "On peut chercher\n un produit.", "gone": "x"}))
        e = self.engine(source)
        e.status(sentences=scheduler.load_sentences(path))
        self.assertIn("\n- 🟠 [On peut chercher un produit.](https://github.com/o/app/issues/1)\n",
                      source.posts[0][1], "one line, whatever the file's spacing")
        self.assertEqual(self.out.getvalue(), "posted\tON_TRACK\n")
        (self.root / "state.json").unlink()
        for text in ('{" ": "x"}', json.dumps({found[0]["key"]: " \n"})):    # missing, then empty
            path.write_text(text)
            with self.subTest(text=text), self.assertRaisesRegex(
                    scheduler.Error, "no sentence for https://github.com/o/app/issues/1: nothing posted"):
                self.engine(source).status(sentences=scheduler.load_sentences(path))
            self.assertEqual(len(source.posts), 1, "no English title in a posted update")
            self.assertFalse((self.root / "state.json").exists(), "the next due lists the update again")
        self.state = scheduler.dry_state(self.root / "state.json", "status")
        self.engine(source, dry_run=True).status(sentences=scheduler.load_sentences(path))
        self.assertIn("\n- 🟠 [add search](https://github.com/o/app/issues/1)\n", source.posts[1][1],
                      "a dry run previews the title in its place")
        for text in ("[]", '{"k": 1}', "{"):
            path.write_text(text)
            with self.subTest(text=text), self.assertRaisesRegex(scheduler.Error, "sentences.json"):
                scheduler.load_sentences(path)

    def test_post_and_dry_run(self):
        moved = item("app#1", "In Progress", updated="2026-12-09T07:55:00Z")
        source = FakeStatus([moved], last_update=self.since)
        e = self.engine(source)
        e.status(sentences=source.sentences())
        self.assertEqual(self.out.getvalue(), "posted\tON_TRACK\n")
        self.assertEqual(source.posts[0][0], "ON_TRACK")
        self.assertIn("\n### 🛒 app\n", source.posts[0][1], "the emoji the config gives the project")
        (self.root / "state.json").unlink()
        self.state = scheduler.dry_state(self.root / "state.json", "status")
        with patch.object(scheduler.subprocess, "run") as run:
            gh_source = scheduler.GhStatus(scheduler.load_config(self.folder).status, self.root, True, io.StringIO())
            gh_source.post(source.board(), "AT_RISK", "body\n")
            run.assert_not_called()
        self.assertEqual(gh_source.out.getvalue(), "would post this status update on project o/8, AT_RISK:\nbody\n\n")
        self.engine(source, dry_run=True).status()
        self.assertFalse((self.root / "state.json").exists(), "a dry run keeps the real state")

    def test_members(self):
        text = ("factory x\nMember       Role       Harness  Model  Thinking  State    Turn  Terminal\n"
                "-----------  ---------  -------  -----  --------  -------  ----  --------\n"
                "@operator    operator   claude   m      medium    done     839   t1\n"
                "@lead-dev    lead-dev   claude   m      medium    working  1     t2t\n"
                "@operator's row is from factory.toml\npending: none\n")
        self.assertEqual(scheduler.parse_members(text), [("operator", "operator", "done"),
                                                         ("lead-dev", "lead-dev", "working")])

    def test_usage_closes_the_body(self):
        moved = item("app#1", "In Progress", updated="2026-12-09T07:48:00Z")
        for usage, line in ((USAGE, "Usage Claude : 62 % du mois (1 551 $ / 2 500 $), remise à zéro le 1er janvier"),
                            (None, "Usage Claude : inconnu")):
            with self.subTest(line=line):
                source = FakeStatus([moved], last_update=self.since, usage=usage)
                self.engine(source).status(sentences=source.sentences())
                self.assertEqual(source.posts[0][1].splitlines()[-5:], ["---", "", line, "", scheduler.LEGEND],
                                 "a rule, the usage, then the legend last")
        source = FakeStatus([], last_update=self.since, usage=USAGE)
        source.usage = lambda: self.fail("a silent slot reads no token")
        self.engine(source).status(sentences=source.sentences())
        self.assertEqual(source.posts, [], "the usage alone is no reason to post")


USAGE = {"extra_usage": {"is_enabled": True, "monthly_limit": 250000, "used_credits": 155124, "utilization": 62,
                         "currency": "USD"},
         "limits": [{"kind": "spend", "group": "monthly", "percent": 62, "resets_at": "2026-12-31T23:00:00.000Z",
                     "severity": "normal", "is_active": True}]}


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class UsageTests(unittest.TestCase):
    """The line on the plan's spend cap, and the read behind it: the token stays in the request, never anywhere else."""

    def setUp(self):
        self.now = utc(2026, 12, 10, 21, 0)
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.write_credentials(self.now + datetime.timedelta(hours=1))
        self.requests = []

    def write_credentials(self, expires):
        (self.dir / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "sk-secret", "refreshToken": "rt-secret", "expiresAt": int(expires.timestamp() * 1000)}}))

    def opener(self, body=None, error=None):
        def open_(request, timeout):
            self.requests.append((request, timeout))
            if error:
                raise error
            return FakeResponse(body if isinstance(body, bytes) else json.dumps(body).encode())
        return open_

    def fetch(self, **kwargs):
        return scheduler.fetch_usage(self.now, self.dir, self.opener(**kwargs))

    def test_fetch(self):
        body = dict(USAGE, five_hour=None, account={"email": "x@y"})
        self.assertEqual(self.fetch(body=body), USAGE, "only extra_usage and limits are kept")
        (request, timeout), = self.requests
        self.assertEqual((request.full_url, request.get_method(), timeout),
                         ("https://api.anthropic.com/api/oauth/usage", "GET", scheduler.USAGE_TIMEOUT))
        self.assertEqual(request.get_header("Authorization"), "Bearer sk-secret")

    def test_fetch_failures(self):
        for name, kwargs in (("http error", {"error": OSError("HTTP Error 401")}),
                             ("timeout", {"error": TimeoutError()}),
                             ("not json", {"body": b"<html>"}),
                             ("not an object", {"body": [1]})):
            with self.subTest(name):
                self.assertIsNone(self.fetch(**kwargs))
        self.requests.clear()
        self.write_credentials(self.now - datetime.timedelta(seconds=1))
        self.assertIsNone(self.fetch(body=USAGE))
        self.assertEqual(self.requests, [], "an expired token is not sent")
        for text in ("{}", "not json", '{"claudeAiOauth": {"accessToken": "sk-secret"}}'):
            (self.dir / ".credentials.json").write_text(text)
            self.assertIsNone(self.fetch(body=USAGE))
        (self.dir / ".credentials.json").unlink()
        self.assertIsNone(self.fetch(body=USAGE))

    def test_line(self):
        cap = lambda **extra: {"extra_usage": dict(USAGE["extra_usage"], **extra)}
        for data, line in (
                (USAGE, "62 % du mois (1 551 $ / 2 500 $), remise à zéro le 1er janvier"),
                # Without a limits row, a monthly cap resets on the 1st of next month, in Paris.
                (cap(), "62 % du mois (1 551 $ / 2 500 $), remise à zéro le 1er janvier"),
                (dict(USAGE, limits=[dict(USAGE["limits"][0], resets_at="2027-02-14T23:00:00Z")]),
                 "62 % du mois (1 551 $ / 2 500 $), remise à zéro le 15 février"),
                (cap(used_credits=260000, currency="EUR"), "104 % du mois (2 600 € / 2 500 €), remise à zéro le 1er janvier"),
                (cap(monthly_limit=None, utilization=None), "1 551 $ dépensés ce mois, sans plafond")):
            with self.subTest(line):
                self.assertEqual(scheduler.usage_line(data, self.now, PARIS), f"Usage Claude : {line}")

    def test_english_line(self):
        cap = lambda **extra: {"extra_usage": dict(USAGE["extra_usage"], **extra)}
        for data, line in (
                (USAGE, "62% of the month ($1,551 / $2,500), resets on 1 January"),
                (dict(USAGE, limits=[dict(USAGE["limits"][0], resets_at="2027-02-14T23:00:00Z")]),
                 "62% of the month ($1,551 / $2,500), resets on 15 February"),
                (cap(currency="EUR"), "62% of the month (€1,551 / €2,500), resets on 1 January"),
                (cap(currency="GBP"), "62% of the month (1,551 GBP / 2,500 GBP), resets on 1 January"),
                (cap(monthly_limit=None), "$1,551 spent this month, no cap")):
            with self.subTest(line):
                self.assertEqual(scheduler.usage_line(data, self.now, PARIS, "en"), f"Claude usage: {line}")
        self.assertEqual(scheduler.usage_line(None, self.now, PARIS, "en"), "Claude usage: unknown")

    def test_line_unknown(self):
        for data in (None, {}, [], {"extra_usage": None}, {"extra_usage": {"used_credits": "12"}},
                     {"extra_usage": {"used_credits": 1, "monthly_limit": 0}},
                     dict(USAGE, limits=[{"is_active": True, "resets_at": "soon"}])):
            with self.subTest(data=data):
                self.assertEqual(scheduler.usage_line(data, self.now, PARIS), "Usage Claude : inconnu")


class GhStatusTests(unittest.TestCase):
    def source(self, outputs):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv[1:])
            return subprocess.CompletedProcess(argv, 0, outputs.pop(0), "")
        config = scheduler.StatusConfig("o/8", scheduler.parse_cron("17 * * * *"))
        return calls, patch.object(scheduler.subprocess, "run", side_effect=run), scheduler.GhStatus(config, "/")

    def test_board_pages_and_items(self):
        node = lambda n, **c: {"updatedAt": "2026-12-09T08:00:00Z", "content": c,
                               "status": {"name": "In Progress"}, "agent": {"name": "dev"}, "review": None,
                               "target": {"name": "shop"} if n == 3 else None,
                               "targetOld": {"name": "old"} if n == 4 else None}
        issue = dict(number=3, url="https://github.com/o/app/issues/3", title="t", closed=False, closedAt=None,
                     repository={"nameWithOwner": "o/app"}, labels={"nodes": [{"name": "watch"}]},
                     assignees={"nodes": [{"login": "ada", "name": "Ada"}, {"login": "bob", "name": None}]})
        page = lambda nodes, more, updates: json.dumps({"data": {"repositoryOwner": {"projectV2": {
            "id": "P1", "url": "https://github.com/users/o/projects/8", "statusUpdates": {"nodes": updates},
            "items": {"pageInfo": {"hasNextPage": more, "endCursor": "c1"}, "nodes": nodes}}}}})
        calls, run, source = self.source([
            page([node(1, **issue)], True, [{"createdAt": "2026-12-09T07:47:00Z", "body": "De 08:17 à 08:47.\n"}]),
            page([node(2, **dict(issue, repository={"nameWithOwner": "x/lib"}, number=4)), node(3, title="draft"),
                  node(4, title="fix: deploy: red", body="<!-- watch-key: deploy/ci -->\nfailed")], False, [])])
        with run:
            board = source.board()
        self.assertEqual(len(calls), 2)
        self.assertIn("after=c1", calls[1])
        self.assertEqual((board.last_update, board.last_body), (utc(2026, 12, 9, 7, 47), "De 08:17 à 08:47.\n"))
        self.assertEqual([i.ref for i in board.items], ["app#3", "x/lib#4", "draft", "fix: deploy: red"])
        self.assertEqual((board.items[0].labels, board.items[0].assignees, board.items[0].agent),
                         (["watch"], ["ada", "bob"], "dev"))
        self.assertEqual(board.people, {"ada": "Ada"})
        self.assertEqual((board.items[2].url, board.items[2].status), (None, "In Progress"))
        # A draft the scheduler filed counts as a red check through its marker, since drafts have no labels.
        self.assertEqual([i.labels for i in board.items[2:]], [[], ["watch"]])
        self.assertEqual([i.target for i in board.items], [None, None, "shop", "old"], "the Target repository field, else the old name")


def call(at, msg, request, model="claude-opus-5-5", usage=None):
    return json.dumps({"type": "assistant", "timestamp": at, "requestId": request,
                       "message": {"id": msg, "model": model, "usage": usage or {"output_tokens": 1_000_000}}},
                      separators=(",", ":"))    # compact, as Claude Code writes it


class CostTests(unittest.TestCase):
    """The daily cost: prices, who a session counts for, which calls count, the probe and the status line."""

    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.project = self.root / "team"
        self.folder = self.project / "watch"
        self.folder.mkdir(parents=True)
        self.dirs = [self.root / "claude", self.root / "claude-perso"]
        dirs = ", ".join(f'"{d}"' for d in self.dirs)
        (self.folder / "config.toml").write_text(STATUS_CONFIG + f"[cost]\nwarn = 200\nconfig_dirs = [{dirs}]\n")
        self.now = paris(2026, 12, 9, 15, 0)

    def transcript(self, name, *lines, config=0, project=None):
        path = (self.dirs[config] / "projects" / scheduler.project_folder(project or self.project) / name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(line + "\n" for line in lines))
        return path

    def engine(self, source=None):
        self.out = io.StringIO()
        return scheduler.Engine(self.folder, self.project, scheduler.load_config(self.folder),
                                scheduler.load_checks(self.folder), scheduler.State(self.root / "state.json"),
                                FakeTracker(), self.now, self.out, PARIS, False, source)

    def test_prices(self):
        opus = {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "cache_read_input_tokens": 1_000_000,
                "cache_creation_input_tokens": 2_000_000,
                "cache_creation": {"ephemeral_5m_input_tokens": 1_000_000, "ephemeral_1h_input_tokens": 1_000_000}}
        self.assertAlmostEqual(scheduler.call_cost("claude-opus-5-5", opus), 4 + 20 + 0.2 + 5 + 8)
        self.assertAlmostEqual(scheduler.call_cost("claude-haiku-5-5", {"cache_creation_input_tokens": 1_000_000}),
                               1, msg="without the split, a cache write is a 5 min one")
        self.assertAlmostEqual(scheduler.call_cost("claude-sonnet-5-5", {"output_tokens": 1_000_000}), 10)
        self.assertAlmostEqual(scheduler.call_cost("mystery-1", {"output_tokens": 1_000_000}), 40,
                               msg="an unknown model is priced as the dearest")
        self.assertEqual(scheduler.project_folder(pathlib.Path("/home/a/agents/factories/pro")),
                         "-home-a-agents-factories-pro")

    def test_members_and_days(self):
        named = '{"type":"agent-name","agentName":"lead-dev","sessionId":"s1"}'
        self.transcript("s1.jsonl", named, call("2026-12-09T08:00:00Z", "m1", "r1"),
                        call("2026-12-09T08:01:00Z", "m1", "r1"),    # the same call, logged twice
                        call("2026-12-08T22:59:00Z", "m0", "r0"),    # 23:59 the day before, in Paris
                        call("2026-12-09T23:01:00Z", "m9", "r9"))    # 00:01 the next day
        self.transcript("s1/subagents/agent-a.jsonl", call("2026-12-09T09:00:00Z", "m2", "r2", "claude-haiku-5-5"))
        self.transcript("s2.jsonl", '{"type":"user","message":{"content":"<command-name>/factory</command-name>"}}',
                        call("2026-12-09T10:00:00Z", "m3", "r3"))
        # An unnamed session that only quotes the command, in a tool result, is not the operator.
        quoted = json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "content": 'FACTORY_COMMAND = "<command-name>/factory</command-name>"'}]}})
        self.transcript("s3.jsonl", quoted, call("2026-12-09T10:00:00Z", "m4", "r4", "claude-sonnet-5-5"))
        # A resumed session that moved to the other account: it still counts, its old calls once.
        self.transcript("s4.jsonl", '{"type":"agent-name","agentName":"pm"}', call("2026-12-09T11:00:00Z", "m1", "r1"),
                        call("2026-12-09T11:00:00Z", "m5", "r5", "claude-sonnet-5-5"), config=1)
        self.transcript("x.jsonl", call("2026-12-09T10:00:00Z", "m6", "r6"), project=self.root / "elsewhere")
        members, read = scheduler.daily_cost(self.project, self.dirs, datetime.date(2026, 12, 9), PARIS)
        self.assertEqual({k: round(v, 2) for k, v in members.items()},
                         {"lead-dev": 24, "operator": 20, "other": 10, "pm": 10})
        self.assertEqual(read, self.dirs)

    def test_subagent_of_an_older_session(self):
        parent = self.transcript("s1.jsonl", '{"type":"agent-name","agentName":"reviewer"}')
        os.utime(parent, (0, 0))
        self.transcript("s1/subagents/agent-a.jsonl", call("2026-12-09T09:00:00Z", "m1", "r1"))
        members, _ = scheduler.daily_cost(self.project, self.dirs, datetime.date(2026, 12, 9), PARIS)
        self.assertEqual(members, {"reviewer": 20})

    def test_cost_command(self):
        self.transcript("s1.jsonl", '{"type":"agent-name","agentName":"dev"}', call("2026-12-09T08:00:00Z", "m1", "r1"))
        self.assertEqual(self.engine().cost(), 0)
        self.assertEqual(self.out.getvalue(), f"team 2026-12-09: $20.00, warning at $200\ndev\t$20.00\n"
                                              f"read\t{self.dirs[0]}\n")
        self.assertEqual(self.engine().cost(probe=True), 0)
        self.assertEqual(self.out.getvalue(), "", "under the warning, a probe prints nothing")

    def test_probe_over_the_warning(self):
        lines = [call(f"2026-12-09T08:00:{i:02}Z", f"m{i}", f"r{i}") for i in range(11)]
        self.transcript("s1.jsonl", '{"type":"agent-name","agentName":"dev"}', *lines[:8])
        self.transcript("s2.jsonl", '{"type":"agent-name","agentName":"pm"}', *lines[8:])
        self.assertEqual(self.engine().cost(probe=True), 1)
        finding = scheduler.parse_probe(1, self.out.getvalue())
        self.assertEqual(finding, ([scheduler.Finding("cost/2026-12-09", "$220 on 2026-12-09, over the $200 warning:"
                                                     " dev $160, pm $60", "")], {}, None))

    def test_config(self):
        self.assertEqual(scheduler.load_config(self.folder).cost,
                         scheduler.CostConfig(200.0, [str(d) for d in self.dirs]))
        for text, message in (("[cost]\n", "cost.warn must be"), ("[cost]\nwarn = -1\n", "cost.warn must be"),
                              ("[cost]\nwarn = true\n", "cost.warn must be"),
                              ("[cost]\nwarn = 200\nconfig_dirs = \"~/.claude\"\n", "cost.config_dirs must be"),
                              ("[cost]\nwarn = 200\ncap = 300\n", "unknown key cost.cap"),
                              ("cost = 200\n", "cost must be a table")):
            (self.folder / "config.toml").write_text('tracker = "o/r"\n' + text)
            with self.subTest(text=text), self.assertRaisesRegex(scheduler.Error, message):
                scheduler.load_config(self.folder)
        (self.folder / "config.toml").write_text('tracker = "o/r"\n')
        with self.assertRaisesRegex(scheduler.Error, r"no \[cost\] table"):
            self.engine().cost(probe=True)
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/c"}):
            self.assertEqual(scheduler.config_dirs(None), [pathlib.Path("/c")])

    def test_status_line(self):
        self.transcript("s1.jsonl", '{"type":"agent-name","agentName":"dev"}', call("2026-12-09T08:00:00Z", "m1", "r1"))
        moved = item("app#1", "In Progress", updated="2026-12-09T13:20:00Z")
        source = FakeStatus([moved], last_update=utc(2026, 12, 9, 12, 47), usage=USAGE)
        self.engine(source).status(sentences=source.sentences())
        tail = source.posts[0][1].splitlines()[-7:]
        self.assertEqual(tail[:4], ["---", "", "Coût du jour : 20 $ sur l'alerte à 200 $", ""],
                         "the day's total, no member, before the usage")
        self.assertNotIn("dev", source.posts[0][1])
        self.assertEqual(scheduler.cost_line(1234.4, 200, "en"), "Today's cost: $1,234 of the $200 warning")


class CommandLineTests(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / "checks").mkdir()
        (self.root / "checks/config.toml").write_text('tracker = "o/r"\n')
        (self.root / "checks/deploy.md").write_text(CHECK)
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)
        env = patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.root / "cache")})
        env.start()
        self.addCleanup(env.stop)

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err):
            code = scheduler.main(["--dir", "checks", *argv], now=paris(2026, 12, 9, 9, 0), tz=PARIS, out=out)
        return code, out.getvalue(), err.getvalue()

    def test_commands(self):
        self.assertEqual(self.main("crons"), (0, "47 8 * * 1-5\n", ""))
        self.assertEqual(self.main("due"), (0, "deploy\n", ""))
        self.assertEqual(self.main("noise", "--list"), (0, "", ""))
        self.assertEqual(scheduler.state_path("o/r"), self.root / "cache/factory-scheduler/o/r.json")

    def test_errors(self):
        self.assertEqual(self.main("check", "nope"), (1, "", "scheduler: no check nope in "
                                                            f"{self.root / 'checks'}\n"))
        code, _, err = self.main("noise", "deploy", "deploy", "reason")
        self.assertEqual((code, err), (1, "scheduler: deploy/deploy is not a new finding of the last"
                                          " `check deploy`\n"))
        (self.root / "checks/bad.md").write_text("---\ntitle: x\n---\n")
        self.assertEqual(self.main("due")[0::2], (1, "scheduler: bad.md: schedule is required\n"))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.main("noise", "--list", "deploy")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            scheduler.main(["--dir", "checks", "status", "--items", "--sentences", "s.json"])
        self.assertIn("--items and --sentences do not go together", err.getvalue())

    def test_dry_run_file_follows_a_dry_run_check(self):
        # A dry `check` did not keep its `new` findings, so a dry `file` refused them (leovct/agents#11).
        (self.root / "probe.sh").write_text("printf 'deploy\\tdeploy failed\\thttps://ci/1\\n'; exit 1\n")
        gh_reads = lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, "[]", "")
        with patch.object(scheduler.subprocess, "run", side_effect=gh_reads):
            code, out, err = self.main("check", "deploy", "--dry-run")
            self.assertEqual((code, err), (0, ""))
            self.assertIn("new\tdeploy\tdeploy failed\thttps://ci/1", out)
            code, out, err = self.main("file", "deploy", "deploy", "real failure", "--dry-run")
            self.assertEqual((code, err), (0, ""))
            self.assertIn("would run: gh issue create -R o/r --title", out)
            self.assertEqual(self.main("noise", "deploy", "deploy", "x", "--dry-run")[2],
                             "scheduler: deploy/deploy is not a new finding of the last `check deploy`\n")
        real = scheduler.state_path("o/r")
        self.assertFalse(real.exists())
        self.assertTrue(real.with_name("r.dry-run.json").exists())
        code, _, err = self.main("file", "deploy", "deploy", "real failure")
        self.assertEqual((code, err), (1, "scheduler: deploy/deploy is not a new finding of the last `check deploy`\n"))

    def test_a_real_run_after_a_dry_run_makes_its_scratch_stale(self):
        probe = self.root / "probe.sh"
        probe.write_text("printf 'deploy\\tdeploy failed\\thttps://ci/1\\n'; exit 1\n")
        gh_reads = lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, "[]", "")
        with patch.object(scheduler.subprocess, "run", side_effect=gh_reads):
            self.assertEqual(self.main("check", "deploy", "--dry-run")[0], 0)
            probe.write_text("exit 0\n")
            self.assertEqual(self.main("check", "deploy")[0::2], (0, ""))
            scratch = scheduler.state_path("o/r").with_name("r.dry-run.json")
            os.utime(scratch, ns=(1, 1))    # older than the real state, whatever the clock's resolution
            code, _, err = self.main("file", "deploy", "deploy", "real failure", "--dry-run")
        self.assertEqual((code, err), (1, "scheduler: deploy/deploy is not a new finding of the last `check deploy`\n"))

    def test_drafts_file_and_resolve_by_request(self):
        (self.root / "checks/config.toml").write_text('drafts = "o/8"\nwriter = "pm"\n')
        probe = self.root / "probe.sh"
        probe.write_text("printf 'deploy\\tdeploy failed\\thttps://ci/1\\n'; exit 1\n")
        project, sent = FakeProject(), []

        def run(argv, **kwargs):
            if argv[2] == "say":    # `factory.py say pm --file <request>`
                sent.append((argv[3:argv.index("--file")], pathlib.Path(argv[-1]).read_text()))
                return subprocess.CompletedProcess(argv, 0, "message 1\n", "")
            return project.run(argv, **kwargs)

        with patch.object(scheduler.subprocess, "run", side_effect=run):
            code, out, err = self.main("check", "deploy")
            self.assertEqual((code, err), (0, ""))
            self.assertIn("new\tdeploy\tdeploy failed\thttps://ci/1", out)
            self.assertEqual(self.main("file", "deploy", "deploy", "real failure"), (0, "(request sent to pm)\n", ""))
            (names, text), = sent
            self.assertEqual(names, ["pm"])
            self.assertTrue(text.startswith("board-request: file deploy/deploy\n"), text)
            self.assertEqual(project.items, [], "the scheduler does not write the board")
            # Until pm acts, the finding is covered by its open request: it is not new again.
            self.assertNotIn("new\t", self.main("check", "deploy")[1])
            # pm files the draft with the request's body.
            body = text.split("<<<\n", 1)[1].split("\n>>>", 1)[0]
            project.add(body + "\n", "Todo")
            probe.write_text("printf 'deploy\\tdeploy failed\\thttps://ci/2\\n'; exit 1\n")
            self.assertEqual(self.main("check", "deploy")[0::2], (0, ""))
            self.assertTrue(sent[-1][1].startswith("board-request: update deploy/deploy\n"))
            probe.write_text("exit 0\n")
            self.assertEqual(self.main("check", "deploy")[0::2], (0, ""))
            self.assertTrue(sent[-1][1].startswith("board-request: close deploy/deploy\n"))
            self.assertIn("Recovered: the `deploy` check", sent[-1][1])
            self.assertEqual(len(sent), 3)
            self.main("check", "deploy")
            self.assertEqual(len(sent), 3, "an open close request is not sent again on the next run")
        self.assertEqual(project.writes(), [])
        self.assertTrue(scheduler.state_path("o/projects/8").exists())
        self.assertEqual(scheduler.state_path("o/projects/8"), self.root / "cache/factory-scheduler/o/projects/8.json")

    def test_script_runs(self):
        p = subprocess.run([sys.executable, str(SCRIPT), "--dir", "checks", "crons"], capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "47 8 * * 1-5\n", ""))


if __name__ == "__main__":
    unittest.main()
