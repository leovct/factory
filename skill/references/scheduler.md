# Scheduler

A `scheduler` member runs a project's scheduled checks from its own harness session, triages what they find and files one ticket per real problem. The operator dispatches those tickets like any other. Nothing runs outside the team: no service, no CI job. Checks run while the team is up, and the first run after `up` catches up on what was missed.

The role is in [`roles/scheduler.md`](../roles/scheduler.md). This file is the mechanism the role relies on: the check files, the engine, the timers and the triage. The project supplies the checks and names them in its brief.

## Overview

```
factory.py up scheduler (fresh or resumed)
  └─ brief → scheduler creates one recurring prompt per line of `crons`, then catches up

a recurring prompt fires (only while scheduler is idle), or the keeper pings it (any harness but Claude Code)
  └─ "[scheduler] ping"
       └─ scheduler.py due                     → nothing due: end the turn
            ├─ scheduler.py status --items      → `status` was due: the items worked on, as JSON, or `unchanged`
            │    └─ the model writes one sentence per item → scheduler.py status --sentences FILE   (update posted)
            └─ scheduler.py check <id>          → probe (shell); known findings: ticket updated or closed
                 └─ each new finding → triage (the model reads the failure)
                      ├─ noise  → scheduler.py noise <id> <key> "<reason>"           (state file, no ticket)
                      ├─ real   → scheduler.py file <id> <key> "<reason>"            (ticket opened)
                      └─ unsure → scheduler.py file <id> <key> "<reason>" --unsure   (ticket opened, label to-triage)
                           └─ new ticket → factory.py say operator <link>
```

The mechanical part (schedule, probe, dedup, tickets, noise history) is a stdlib Python script, `skill/scripts/scheduler.py`, so the member runs commands rather than reasoning about state. It writes to GitHub through `gh`, with the login the member runs with. Its one judgement is the triage of a new finding. A small, cheap model at low thinking fits.

## Project setup

- A checks folder, `watch/` by default, with one `<id>.md` per check and a `config.toml`:

  ```toml
  tracker = "owner/repo"   # GitHub repo where tickets open
  project = "owner/8"      # optional: GitHub project the tickets join, Status set to Todo
  assignee = "login"       # optional: who a `dispatch: owner` ticket is assigned to
  ```

  Or, for findings with no repo to open an issue in, tickets as draft issues on a GitHub project:

  ```toml
  drafts = "owner/10"      # GitHub project that holds the tickets as drafts; replaces tracker and project
  assignee = "login"       # optional
  ```

- Optional, a status update of the team on a GitHub project, from the same file (see [Status updates](#status-updates)):

  ```toml
  [status]
  project = "owner/8"              # the project the updates are posted on
  schedule = "17,47 * * * *"       # when one is due, a cron like a check's
  names = { owner = "Ada" }        # optional: the name an update gives a login, before its GitHub profile name
  emojis = { app = "🛒" }          # optional: the emoji before a project's section name; without one, the bare name
  language = "en"                  # optional: fr (the default) or en, the language of every line of the update
  ```

- Optional, the daily cost of the team, from the same file (see [Daily cost](#daily-cost)):

  ```toml
  [cost]
  warn = 200                                       # dollars a day past which `cost --probe` reports a finding
  config_dirs = ["~/.claude", "~/.claude-perso"]   # optional: the Claude Code config dirs to read; default $CLAUDE_CONFIG_DIR or ~/.claude
  ```

- A `[members.scheduler]` table in `factory.toml`. On Claude Code its timers are session crons; on any other harness Factory's keeper pings it (see [Timers](#timers)).
- A "Scheduler" section in the brief: the path of this file, the folder, the command, the tracker, the GitHub login the probes run with, and any project rule (labels, what never goes in a ticket).
- The operator sends `resync` to `scheduler` after merging a change to the checks folder.

## Check file

`<dir>/<id>.md`: YAML front matter, then a Markdown body. The file name is the check's ID; it names the label `watch:<id>`. Every `.md` file directly in the folder is a check, and one invalid file fails every command. The front matter is a YAML subset: `key: value`, quoted values, `[a, b]` and `- item` lists, `#` comments; an unknown field is an error.

| Field | Required | Meaning |
|---|---|---|
| `title` | yes | Short name, used in ticket titles. |
| `schedule` | yes | 5-field cron in the machine's local time, e.g. `47 8 * * 1-5`: numbers, `*`, ranges, lists and `/step`, no names; `0` and `7` are Sunday. The same expression feeds the scheduling tool, or the keeper's pings. |
| `repo` | yes | The repo a fix lands in. The ticket still opens in the tracker. |
| `probe` | yes | A command, run from the project root. See the contract below. |
| `dispatch` | no | `auto` (default): the operator may dispatch the ticket at once. `owner`: assigned to `assignee`, it waits for that person. |
| `labels` | no | Extra ticket labels. |

The body has two parts. `## Triage` says how to tell a real problem from noise for this check: `Standard CI triage` (below), its own rules, or `None: every finding is real`. Everything else is copied into the ticket as guidance for the developer who takes it.

Example:

```markdown
---
title: nightly deploy
schedule: 47 8 * * 1-5
repo: owner/app
probe: watch/probes/scheduled-runs.sh owner/app deploy
---

## Triage

Standard CI triage.

The nightly deploys a fresh environment; a failure usually means a broken image or config on main.
```

### Probe contract

- Exit 0: healthy. Stdout ignored, except `!unreadable` lines (below).
- Exit 1: problems. One finding per stdout line: `<key>\t<summary>\t<url>`. The key is stable across runs (`deploy`, `web/ci`), has no spaces and is the dedup key. The summary is required, the URL may be empty.
- `!unreadable\t<source>\t<reason>`, on exit 0 or 1: the probe could not read that source (no token, a 401). The source is the key itself or the prefix before `/` (`web` covers `web` and `web/ci`). `check` prints `unreadable <source> <reason>` and leaves the open tickets of that source and its state untouched for the run: no recovery comment, no close, no new draft. Without the line, a source that vanishes counts as recovered and its ticket reopens on the next readable run. A malformed `!unreadable` line breaks the probe.
- Any other exit, a timeout (60 s, the probe's children killed too), or an exit 1 with no finding, a malformed line or a key twice: the probe is broken. `check` prints `broken probe <reason>` and records the run, but opens, comments on and closes nothing, and the member tells the operator without triage.

## The engine

`python3 skill/scripts/scheduler.py [--dir watch] <command>`, standard library only:

- `crons`: the distinct `schedule` values, the status update's included.
- `due`: the IDs whose latest slot at or before now is after their last run, and `status` when a status update is due. No check may be named `status` when `[status]` is set. It looks back at most seven days, and a missed slot runs once, however many were missed. It matches the 5-field cron itself, in local time: a time skipped when clocks go forward has no slot, and a time repeated when they go back is a slot once. When both day fields are restricted, either may match, as in cron.
- `check <id>`: runs the probe, records the slot, updates and closes the tickets of known findings, and prints one tab-separated line per event, nothing when nothing changed:
  - `new <key> <summary> <url> <noise history>`: a finding with no open ticket, to triage. The history counts the noise verdicts of the last seven days and ends with `noise on the previous run too: file it` when the repeat rule applies.
  - `updated <key> <ticket>`: a new link was commented on the open ticket.
  - `recovered <key> <ticket> closed|held, left open|owner's status, left as is`.
  - `held <key> <ticket> owner's status, left as is`: still failing on a draft the owner set aside in `Idea` or `Reference`; printed on every run, nothing to triage.
  - `unreadable <source> <reason>`: the probe could not read that source; its open tickets were left as they are.
  - `broken probe <reason>`.
- `file <id> <key> "<reason>" [--unsure]`: opens the ticket for a `new` finding of the last `check`, with the triage reason, and `to-triage` when unsure. Prints its link; if a ticket is already open for the key, prints that one. If adding it to `project` fails, the ticket stays open and the error names it, to add by hand.
- `noise <id> <key> "<reason>"`: records a `new` finding of the last `check` as noise. If the key was also noise on the check's previous completed run, it refuses (exit 1) and says to file it. A broken run in between does not count as a run.
- `noise --list [--since 7d]`: the noise history.
- `status [--since T] [--until T] [--items | --sentences FILE]`: posts a status update on the `[status]` project and prints `posted <status>`, or prints `unchanged since <time>` and posts nothing. `--items` posts nothing and prints the items the update would list as a JSON array (`key`, `url`, `project`, `category`, `state`, `title`), or `unchanged` as above; it saves the run only then, since the post that follows saves it. `--sentences` reads a JSON object of item `key` to sentence and shows each sentence in place of its item's title; a real post refuses to go out unless every item has one. `--since` and `--until` (ISO 8601) replay a past window, taken as given, e.g. with `--dry-run` to preview the updates a schedule would have posted.
- `cost [--date YYYY-MM-DD] [--probe]`: the day's API-equivalent cost of the team, total and by member, dearest first, then the config dirs read. `--probe` speaks the probe contract instead, for a check: under the `[cost]` warning it prints nothing and exits 0; over it, one finding keyed `cost/<date>` with the total and the split by member, and exit 1. See [Daily cost](#daily-cost).
- `--dry-run` on `check`, `file`, `noise` and `status`: prints the writes (GitHub and the state file) instead of doing them. The probe and the GitHub reads still run. A dry run keeps its state in `<name>.dry-run.json` next to the real one: a dry `check` starts from the real state, and a dry `file` or `noise` continues from the last dry run, so it finds the dry `check`'s `new` findings, unless a real run saved the state since.

Errors and refusals print `scheduler: <message>` on stderr and exit 1.

State lives outside the repo, in `${XDG_CACHE_HOME:-~/.cache}/factory-scheduler/<owner>/<repo>.json` for the tracker `<owner>/<repo>`, or `<owner>/projects/<number>.json` for drafts on `<owner>/<number>`, so two trackers never share a file: last run and completed runs per check, current findings with their first-seen time, the findings awaiting triage, and the last 20 noise verdicts per key. Losing it costs one catch-up run and the noise history; tickets are found on GitHub, not in the state.

## Tickets and dedup

One open ticket per (check, key), found by label `watch:<id>` and a body marker `<!-- watch-key: <id>/<key> -->`.

- New finding, no open ticket: triage first. Noise: no ticket. Real or unsure: open it. Title `fix: <title>: <summary>`. Labels `watch`, `watch:<id>`, the check's `labels`, and `to-triage` when unsure, created on first use. Body: the marker, the repo, the first-seen date, the link, the verdict and reason, and the check's body without `## Triage`. Add it to `project` with Status `Todo` when set; with `dispatch: owner`, assign `assignee`.
- Open ticket, same finding, new link: comment with the link. A link already in the ticket's body or comments: nothing, so no daily "still red".
- Open ticket, finding gone: comment "recovered" and close it, unless someone holds it (an assignee, or project Status `In Progress`, `In review` or `Waiting`): then comment only, once, on the run that recovered. A `Todo` (or `Pile`) draft is the exception: an assignee alone does not hold it (see [Drafts](#drafts)).
- A closed ticket is never reopened: the same key failing again opens a new one that links the old one.

### Drafts

With `drafts`, a ticket is a draft issue on the project. Every write goes through `scripts/board.py` (ADR 0008 of the hub), the board's only writer, run from the factory folder with the factory's `board.toml`: the scheduler never edits a card itself, and the board is journalled. The single exception is the project's status feed (see [Status updates](#status-updates)), which writes no card. Drafts have no labels and no comments, so the rules above change in these places:

- Find: every draft of the project whose body holds the marker. Done means closed; any other Status, or none, means open. All reads use one GraphQL query that pages the items by 100 and costs 1 point a page; never `gh project item-list` or `field-list`, which cost about 100.
- File: `file` runs `board.py draft --title <title> --file <body> --status todo`, with `--target <repo>` (the check's repo name, when the project has that field and that option) and `--assignee <login>` (a `dispatch: owner` draft). `board.py` creates the draft, sets its Status (`Todo`, or `Pile` on a project without `Todo`) and its Target repository, and prints its link, which `file` prints too.
- Follow-up: `board.py body <draft-link> --file <entry>`, the entry for the top of the body: a quote line `> scheduler, YYYY-MM-DD HH:MM` (the scheduler's local time) and the text on the next lines. `board.py` inserts it below the `TL;DR:` block, above the older entries, and rereads the body just before writing.
- Resolve: `board.py body <draft-link> --file <recovery note>` then `board.py done <draft-link>`, the recovery entry and Status `Done`. A `Todo` (or `Pile`) draft closes even with an assignee, since a `dispatch: owner` draft is born assigned. Held, so left open, also covers `Monitoring` and `Team review` (a PR waiting for the team's review): then the note is added only, once.
- Owner's drafts: a draft in `Idea` or `Reference`, which only the owner moves an item out of, is never written, since `board.py` refuses it. Its recovery is only reported (`recovered <key> <link> owner's status, left as is`), once, on the run that recovered. A finding still failing on it is only reported (`held`), since filing it again would undo the owner's triage. A finding back after a recovery counts as new: once filed, the new draft takes the follow-ups. A card the owner moves out of `Idea` or `Reference` is an ordinary draft again.

## Triage

Every new finding gets one triage before it becomes a ticket. A finding with an open ticket does not.

### Standard CI triage

For a failed GitHub Actions run, the member reads:

1. The failed jobs and steps: `gh run view <run> -R <repo> --json jobs`.
2. The failed steps' log, last 200 lines per step: `gh run view <run> -R <repo> --log-failed`.
3. The previous runs of the same workflow on the same branch: `gh run list -R <repo> --workflow <file> -L 5 --json conclusion,headSha,url`.
4. The files changed since the last green run: `gh api repos/<repo>/compare/<green>...<red> --jq '.files[].filename'`.
5. Its noise history for the key, printed by `check`.

It decides:

- Noise, when the failure is outside the repo's code and nothing points back to it: the runner was lost or shut down; the job was cancelled, or failed or timed out in a setup step (checkout, cache, image pull, package install); a registry or API answered 429 or 5xx; a network error (connection reset, i/o timeout, TLS handshake); a known provider outage. Same for a scheduled run missing once.
- Real, when the failure is in the repo's own build, test, lint or deploy step with an error the code produced; or the same step failed in the previous run too; or the files changed since the last green run touch what failed.
- Unsure, when the signals conflict (an infrastructure error inside a test step, a timeout in the repo's own step), the log is missing or truncated, the error matches neither list, or there is no green run to compare with. Unsure is never noise.

Noise twice in a row on the same key is real, whatever the second log says; the engine enforces it. The reason is one line naming the failed step and the signal (`deploy / start: image pull 503 from ghcr.io`). Log lines stay out of tickets unless the brief allows them.

### Unsure and `to-triage`

An unsure finding opens its ticket with the label `to-triage` and the reason. The operator sends it to a developer on a stronger model, who removes the label and keeps it as real or closes it as noise, with one line saying why. A signal that keeps coming back as noise belongs in the check's `## Triage` rules.

### Noise history

A key often judged noise is a flaky test or job, a problem worth its own ticket. The pm, or the operator without one, reads `noise --list --since 7d` weekly and files one.

## Status updates

With a `[status]` table, the scheduler also posts the team's state on a GitHub project, as a project status update (the project's « Add a status update »), on its own schedule. `status` builds it; the model writes only one sentence per item (see the role):

- Window: from slot to slot of the schedule. It ends at the latest slot, and starts where the project's latest status update ended: the end its header names (`> De … à HH:MM.` or `> From … to HH:MM.`, or unquoted in older updates), never its post time, which can fall in the next slot; the slot of its post for an update without that header, whoever posted it; the previous slot on a project without one. Consecutive updates thus chain without gap or overlap, a late catch-up post included; a second run for a slot already posted has an empty window and posts nothing.
- Items worked on: those closed in the window (a draft: moved to `Done` in it), and the open ones outside `Idea`, `Todo`, `Pile` and `Reference` held by an `Agent` or updated in the window.
- Silence: nothing is posted when none of those items was updated or closed in the window: a card moved to `Idea`, `Todo`, `Pile` or `Reference` alone stays silent.
- Body, in the `language` of `[status]` (French by default; the English wording follows each French one below), in Markdown:
  - `> De HH:MM à HH:MM.` (`> From HH:MM to HH:MM.`), the window, as a quote, then one section per project (the item's `Target repository` field when the project has one, else its repo, else `Hors dépôt`, `No repo`), in alphabetical order of that name, its name after its emoji in `emojis` when it has one (`### 🍅 cocina`). A `---` rule, with a blank line on each side, comes before each section and before the closing lines. In each, the items under `Fonctionnalités` (title label `feat`), `Correctifs` (`fix`) or `Améliorations` (any other label, or none), `Features`, `Fixes` or `Improvements` in English, each category a plain line such as `Correctifs :` (`Fixes:`) after a blank line, its items as top-level bullets below it: a dot for its state, then its sentence, linked to the item: 🟢 closed (a draft: `Done`), 🔵 `In review`, 🟠 `In Progress` or `Monitoring`, 🟣 `Waiting`, followed by `en attente de <name>` (`waiting on <name>`). `Team review` shows no dot and reads `en revue par l'équipe` (`in team review`). Any other Status shows no dot and follows the item as is. No member name. No commit, branch, pull request state or ticket number; comments stay out.
  - `⏳ Attend <name>` (`⏳ Waiting on <name>`), one per person: open items in `Waiting`, or assigned to `assignee` outside `Idea` and `Reference`, under each of their assignees (a `Waiting` item without one under `assignee`). The name is the login's entry in `names`, else its GitHub profile name, else the login.
  - `🚨 Checks rouges` (`🚨 Red checks`): open items labelled `watch`, and open drafts whose body holds a `watch-key` marker.
  - Members never show: a blocked one only counts in the `À risque` (`At risk`) line, as `1 agent bloqué` (`1 agent blocked`).
  - Then a rule, the `Usage Claude` line: the spend cap `/usage` shows, e.g. `Usage Claude : 62 % du mois (1 551 $ / 2 500 $), remise à zéro le 1er janvier` (`Claude usage: 62% of the month ($1,551 / $2,500), resets on 1 January`). It is read from `GET https://api.anthropic.com/api/oauth/usage`, the endpoint `/usage` uses, which is undocumented, with the access token of the Claude Code login (`$CLAUDE_CONFIG_DIR` or `~/.claude`, `.credentials.json`). The token is read at each run and never kept or logged; only `extra_usage` and `limits` are kept. A missing file, an expired token, a timeout (10 s) or an odd answer shows `inconnu` (`unknown`), and never stops the update.
  - With a `[cost]` table, the `Coût du jour` line before the usage one: the team's total for the day so far against the warning, e.g. `Coût du jour : 142 $ sur l'alerte à 200 $` (`Today's cost: $142 of the $200 warning`). No member shows.
  - Last, the legend: `🟢 mergé · 🔵 en revue · 🟠 en cours d'implémentation · 🟣 en attente` (`🟢 merged · 🔵 in review · 🟠 in progress · 🟣 waiting`).
- Sentences: a real post needs one for every item it lists. With one missing or empty, `status` exits 1 with `no sentence for <keys>`, posts nothing and leaves the run unsaved, so the next `due` lists the update again; a dry run shows the item's title in its place. A title is the ticket's wording, labelled and technical, so it never reaches the update's readers.
- Status: `AT_RISK` when a member is blocked, an item waits on someone or a check is red, with a first line naming why; `ON_TRACK` otherwise.

Cost: one project query per 100 items (about 3 GraphQL points) per run, so two for an update with sentences. Only the configured project is read: what no item of it links stays out of the update.

### Writing the sentences

The update is read by a CEO as well as a CTO. Each sentence says what changed for the people who use the project, or for the project itself, in plain words, in the update's `language`. No file, function, tool or library name, and no jargon unless the change is about it. No member name: the update shows none. Examples from the updates posted on 2026-12-10, on board 8:

| Bad | Why | Good |
|---|---|---|
| count red checks filed as drafts in the factory status update | The English title, with no sentence. | Les alertes de surveillance non résolues apparaissent de nouveau dans ce point d'avancement. |
| Les contrôles en échec enregistrés en brouillon sont désormais comptés dans la mise à jour de statut. | « Brouillon » is a tracker detail. | Les alertes de surveillance non résolues apparaissent de nouveau dans ce point d'avancement. |
| Le factory est séparé en deux dossiers, professionnel et personnel. | Folders are how, not what; « le factory » means nothing outside the team. | L'équipe d'agents travaille séparément sur les projets professionnels et personnels. |
| Les contrôles de surveillance sont séparés par factory pour les suivis en brouillon. | Two jargon terms and no visible change. | Chaque équipe d'agents ne surveille plus que ses propres projets. |
| Les tests démarrent plus vite grâce à un chargement allégé des imports et de jsdom. | « Imports » and « jsdom » are tool names. | Les tests de cocina tournent plus vite, ce qui raccourcit chaque livraison. |
| Les tests de mutation s'étendent au reste du code de cocina. | « Tests de mutation » is jargon to a manager. | Les tests de cocina s'étendent à tout le code, pas seulement à sa partie centrale. |

Kept as they were: « La mise à jour de statut affiche désormais le quota Claude restant. » and « Les tests de base de données qui échouaient sous charge sont stabilisés. »: each names one visible change in plain words.

## Daily cost

`cost` reads the Claude Code transcripts of the team's own sessions: `<config dir>/projects/<project root, every non-alphanumeric character as ->/`, the session files and their `subagents/` files, in each `config_dirs` folder. Listing both accounts' dirs covers a day on which the team moved to the other account; a folder without that project is skipped, and the output names the dirs read.

- Day: local time, midnight to midnight; only files written since midnight are read.
- Calls: every assistant message dated that day, counted once per message and request id, since a resumed or compacted session repeats earlier ones.
- Prices: API-equivalent dollars per million tokens, `PRICES` in the engine (Opus input $4, output $20, 5 min cache write $5, cache read $0.20; Sonnet half; Haiku a fifth; a 1 h write is 1.6× a 5 min one). A model it does not know is priced as the dearest. These are not an invoice: on a seat plan the binding cost is the usage limit.
- Member: the session's `agent-name`; an unnamed session that ran `/factory` is `operator`, any other unnamed one (a one-shot `claude -p`, an ad hoc session) is `other`. A subagent counts for its parent session.
- Read-only: it never stops a member; the account's usage limit is `usage_stop`'s job.

A check runs it as its probe, e.g. `probe: python3 ../../skills/factory/scripts/scheduler.py cost --probe`, hourly. Its draft carries figures only, never transcript content. The key changes each day, so a new day over the warning opens a new ticket, and the previous day's closes as recovered at the first run after midnight unless someone holds it.

## Timers

On Claude Code, the member's timers are session crons (`CronCreate`), created by the member itself; on any other harness, the keeper's pings (below):

1. At every `up scheduler`, fresh or resumed, the brief's first action is the setup, before `ready` or the pickup report: delete every job it holds (`CronList`, `CronDelete`), then one recurring job per line of `crons`, prompt `[scheduler] ping`, then runs the ping procedure once. The status update's schedule is one of those lines. The report lists the jobs `CronList` shows after it, ID and schedule. The role's `on_start` front matter puts this step in the brief's last line, ahead of the ready or pickup line, which would otherwise win. A job still listed from before is deleted and created again: whether session crons survive depends on whether the harness process did.
2. The same setup, and the same report, runs on `resync` from the operator, and on the note of a recurring job's 30-day expiry.
3. A recurring job can fire up to half its period late (at most 30 minutes) and only while the session is idle, so `due` decides what runs, never the timer's exact minute. Schedules avoid minutes :00 and :30.

### Keeper pings (any harness but Claude Code)

A harness without a scheduling tool (OpenCode, Codex, pi, omp, agy) gets its pings from Factory's keeper instead (agents hub ADR 0011, `specs/projects/factory/components/keeper.md` §11):

1. Once a minute the keeper matches the lines of `scheduler.py crons`, run from the factory root on the default `watch/` folder, against the local wall time, with the engine's own cron parser. It reads them again when a file in `watch/` changes, so a `resync` after a checks change needs no restart.
2. On a match it appends a note to the scheduler, `[scheduler] ping`, unless an earlier ping is still undelivered: a long or held turn gets one ping, not several. On a harness that takes messages mid-turn, a ping can arrive during a turn; `due` is idempotent.
3. The member holds no timer. Its setup at `up` and on `resync` is the catch-up run, and the report lists the schedules `crons` prints. Nothing is installed: the keeper lives with `up` and leaves with `down`.

### Keeping idle pings cheap

- One timer per distinct schedule, not a fixed beat: a `*/5` beat costs about 120 turns a day to learn that nothing is due.
- A ping is one shell command, `due`; an empty answer ends the turn.
- If tokens per ping creep up over a week, the operator restarts the member each morning with `down scheduler` and `up scheduler --fresh`; the setup recreates the timers.

### The no-wait rule

Factory forbids waits, watchers and background tasks so no member blocks a turn or polls for messages. A scheduler's timers do neither: they fire only between turns, while the session is idle, the same condition the keeper needs to type a message. A message for `scheduler` waits at most one ping turn. `SKILL.md` names them as the one exception. `factory.py cancel scheduler` stops a turn but leaves the timers; `down scheduler` stops them.
