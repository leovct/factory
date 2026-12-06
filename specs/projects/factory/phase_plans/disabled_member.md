---
status: draft
---

# `disabled = true` for a member in factory.toml (#265)

Base `cb1faf8` (v2.0.2). Changes `skill/scripts/factory.py` (about 50 lines), `tests/test_factory.py`, and the docs listed below. No change to the message log, the keeper's decision table or `harnesses.toml`.

Round 2. The operator accepted the three choices marked below (message 272). architect-2's round 1 found two places where the split took away something a disabled member must keep (message 273); both are folded in: `up` when every member is disabled, and the worktree a disabled member reserves.

## Decision

`Config` splits the `[members.*]` tables in two: `cfg.members` holds the members that are on the team, and a new `cfg.disabled` holds the ones with `disabled = true`. Everything that walks `cfg.members` then leaves a disabled member out without being touched: `up`, `check`, `harnesses`, the brief and roster, `say all`, the status table, the layout, and the keeper's notes and quiet check. Twelve places name a disabled member on purpose: to refuse it clearly, to report it, to let `down` stop it, and to keep its worktree reserved.

A disabled member is treated as Factory already treats a member whose table was deleted while it runs, with three differences: the refusals name the flag, `down NAME` can stop it, and `status` lists it.

## Behaviour

| Command | With `disabled = true` on `[members.NAME]` |
|---|---|
| `up` | Does not start NAME. If NAME still runs, prints `@NAME is disabled in factory.toml but still running: stop it with <down NAME>` and leaves it running. Exit code unchanged. |
| `up`, when every member is disabled | Reads the team's terminals and starts nothing, not even the keeper. Prints the line above for each disabled member that still runs, then refuses with `every member in factory.toml is disabled; nothing was started`, exit 2. A formation with no member table at all keeps today's "no members in factory.toml; add one". |
| `check` or `up` of another member with a worktree | NAME's worktree and branch stay reserved. A member whose checkout or branch collides with a disabled member's is refused as today: "conflicts with @NAME's reserved worktree". Two members that pin the same branch by name may still share it. NAME itself is not checked, probed or launched. |
| `up NAME`, `check NAME`, `brief NAME`, `brief --send NAME` | Refused, exit 1, nothing changed: `@NAME is disabled in factory.toml (\`disabled = true\`): it is not on the team until that line is removed.` |
| `check`, `harnesses`, `brief`, `brief --send` | NAME is not checked, probed, listed in the roster or briefed. |
| `say NAME` (alone or among others) | Refused, exit 2: `nothing sent: @NAME is disabled in factory.toml (...)`. Nothing is stored. |
| `say all` | NAME is not a recipient. |
| NAME's own `say`, while it still runs | Refused the same way, exit 2. Today a member whose table was deleted gets "is no longer in factory.toml". (Accepted choice 1.) |
| `cancel NAME` | Refused, exit 2, with the same sentence. |
| `down NAME` | Works: saves its conversation, stops it, drops its queued messages, as for any member. |
| `down` (no names) | (Accepted choice 2.) Stops the team's members. If NAME still runs afterwards: `@NAME (tN) is disabled in factory.toml but still running. Run <down NAME> to stop it.` and exit 1. Today a deleted member gets the same report with `hc kill`. |
| `status` | No table row for NAME. One line under the operator's line: `disabled in factory.toml: @a, @b`, and when some still run: `. Still running: @a; stop with <down a>`. |
| Removing the flag, then `up NAME` | Starts NAME and resumes its saved conversation, as after any `down`. |

Unchanged on purpose:

- **Its name stays reserved.** The table is still in the file, so TOML refuses a second table with that name, and the operator cannot take the name. A disabled table is validated like any other (name, role, harness).
- **Messages already queued for NAME.** While it runs they are still delivered, as for a deleted member today (`decide` goes by the terminal). `down NAME` drops the waiting ones, and keeps them when NAME is held after a cancel.
- **`inbox`, `drop`, `release` and `waive-reply`** take any name the log knows, so they still work for NAME.
- **The keeper** sends no blocked, error or exit note about a disabled member, and does not count it in the quiet check.

## Rejected

- **Keep `cfg.members` whole and filter at each use.** About 25 places read it. Each would need the filter, and one missed place puts a disabled member back on the team.
- **Treat it exactly like a deleted table.** Then `say` answers "not on the team", `down NAME` answers "not a member", and `status` shows nothing: the owner cannot tell off from gone. The issue asks for a refusal that names the flag and for a status line.
- **`up` stops a running disabled member.** The issue says it must not be stopped silently.
- **Plain `down` also stops disabled members.** (Accepted choice 2.) It needs a second look at the terminals before the hold and the stop, for a case `down NAME` already covers. The report with the command is what the issue asks of `up`, and what `down` does today for a deleted member.
- **Let a running disabled member keep sending.** A third state, "off the team but may talk", for the short time until `down NAME`. Its refusal says why.
- **A top-level list, `disabled = ["name"]`.** The issue proposes the key on the member's own table, where its other settings are.

## Changes to `skill/scripts/factory.py`

The whole change, as applied to a scratch export of `cb1faf8`:

```diff
@@ -506,6 +506,11 @@
                                  f" @{role}; more of that role are @{role}-2, @{role}-3, ... (32 characters at most)")
             if m.get("harness") not in TABLE:
                 raise SystemExit(f"{self.conf_file}: member {name!r} needs `harness`, one of: {', '.join(TABLE)}")
+            if type(m.get("disabled", False)) is not bool:
+                raise SystemExit(f"{self.conf_file}: member {name!r}: `disabled` must be true or false")
+        # A disabled member keeps its table, its name and its saved conversation, and is not on the team (#265).
+        self.disabled = {name: m for name, m in self.members.items() if m.get("disabled")}
+        self.members = {name: m for name, m in self.members.items() if name not in self.disabled}


     @property
@@ -527,7 +532,7 @@
 def plan(cfg, name, state=None):
     """A member's settings from factory.toml, before availability checks. state: the team's state directory, when
     known; without it the paths are None and previews show placeholders."""
-    m = cfg.members[name]
+    m = cfg.members.get(name) or cfg.disabled[name]     # a disabled member's settings still reserve its worktree
     role = m.get("role", name)
     meta, _ = cfg.roles[role]
     permissions = m.get("permissions") or cfg.team.get("permissions") or "full"
@@ -4045,7 +4050,7 @@
         refuse("run up first")
     operator = cfg.operator["name"]
     if kind == "member" and sender not in cfg.members:
-        refuse(f"@{sender} is no longer in factory.toml")
+        refuse(disabled_note(sender) if sender in cfg.disabled else f"@{sender} is no longer in factory.toml")
     if kind == "member":   # before anything else can refuse: a refused say still saves the session (§3)
         warning = record_session(cfg, state, sender, me["address"], model=labels.get("factory.model"))
         if warning:
@@ -4062,6 +4067,8 @@
     if not names:
         refuse("give a recipient")
     for name in names:
+        if name in cfg.disabled:
+            refuse(disabled_note(name))
         if name != operator and name not in cfg.members:
             refuse(f"@{name} is not on the team (members: {', '.join(cfg.members)})")
         if name == sender:
@@ -4344,7 +4351,7 @@
                           f"Inspect it with the owner, or set `worktree_dir` in {CONF}.")

         pin = self.cfg.members[p["name"]].get("worktree")
-        for name, settings in self.cfg.members.items():
+        for name, settings in (*self.cfg.members.items(), *self.cfg.disabled.items()):   # disabled: still reserved
             if name == p["name"] or not settings.get("worktree"):
                 continue
             if isinstance(pin, str) and settings["worktree"] == pin:
@@ -5288,10 +5295,16 @@
     return Config(pathlib.Path(args.cwd or os.getcwd()), require)


-def selected_names(cfg, names):
-    """The named members, or every member in factory.toml."""
+def disabled_note(name):
+    return f"@{name} is disabled in {CONF} (`disabled = true`): it is not on the team until that line is removed"
+
+
+def selected_names(cfg, names, off=False):
+    """The named members, or every member of the team. off: a disabled member may be named too (down)."""
     names = [n.lstrip("@") for n in names] or list(cfg.members)
-    strangers = [n for n in names if n not in cfg.members]
+    if not off and (disabled := [n for n in names if n in cfg.disabled]):
+        raise SystemExit(". ".join(disabled_note(n) for n in disabled) + ".")
+    strangers = [n for n in names if n not in cfg.members and n not in cfg.disabled]
     if strangers:
         raise SystemExit(f"{', '.join(strangers)}: not a member in {CONF} (members: {', '.join(cfg.members)})."
                          f" To add a member, add its table to {CONF}.")
@@ -5514,6 +5527,8 @@
     """Stop a member's turn, hold its queue and tell it to report and wait (#244, plan B §5.3)."""
     hc, cfg, state, team = _team_command(args, "cancel")
     name = args.name.lstrip("@")
+    if name in cfg.disabled:
+        stop_with(disabled_note(name))
     if name not in cfg.members:
         stop_with(f"@{name} is not on the team (members: {', '.join(cfg.members)})")
     lock = lifecycle_lock(state)
@@ -5838,7 +5853,7 @@
     """Save the launch facts owed by live or finished members. Return unsaved members and warning lines."""
     failed, warnings = {}, []
     briefed = box.briefed()
-    for name in cfg.members:
+    for name in (*cfg.members, *cfg.disabled):       # a disabled member's conversation is kept too (#265)
         record = view.terminal(name) or view.finished(name)
         raw = record["labels"].get("factory.launch") if record else None
         if not raw:
@@ -5968,10 +5983,17 @@
             print(f"warning: could not remove {record['address']}: {error}", file=sys.stderr)


+def report_disabled_running(cfg, view):
+    """up never stops a disabled member silently: it names each one that still runs, and the command (#265)."""
+    for name in cfg.disabled:
+        if view.terminal(name) is not None:
+            print(f"@{name} is disabled in {CONF} but still running: stop it with {factory_command('down', name)}")
+
+
 def cmd_up(args):
     cfg = cfg_of(args)
     names = selected_names(cfg, args.names)
-    if not names:
+    if not names and not cfg.disabled:
         raise SystemExit(f"no members in {CONF}; add one, then run `{factory_command('up')}`")
     if args.timeout <= 0:
         stop_with("--timeout must be a positive number of seconds")
@@ -5979,6 +6001,12 @@
     if not me_id:
         stop_with("run the operator inside an hc terminal, such as a rodeo pane")
     hc, team, operator = Hc(), team_key(cfg.root), cfg.operator["name"]
+    if not names:                                    # every member is disabled: look, and start nothing (#265)
+        try:
+            report_disabled_running(cfg, team_view(hc, team))
+        except (HcDown, HcError) as error:
+            stop_with(f"hc is not reachable: {error}")
+        stop_with(f"every member in {CONF} is disabled; nothing was started")
     try:
         state = state_for(cfg, hc)
     except HcDown as error:
@@ -6027,6 +6055,7 @@
     if running:
         print("already running: " + ", ".join("@" + n for n in running)
               + (" (--fresh starts only members that are not running)" if args.fresh else ""))
+    report_disabled_running(cfg, view)
     plans = checked(cfg, [plan(cfg, n, state) for n in targets]) if targets else []
     # Preflight passed: from here on up changes things.
     mark_operator(cfg, hc, team, me, view, state)
@@ -6244,7 +6273,7 @@

 def cmd_down(args):
     hc, cfg, state, team = _team_command(args, "down")
-    names = selected_names(cfg, args.names)
+    names = selected_names(cfg, args.names, off=True)
     lock = lifecycle_lock(state)
     try:
         if getattr(args, "cancel", False):           # #244: hold first, so nothing ordinary reaches them later
@@ -6384,8 +6413,12 @@
         for record in members:
             if record["state"] == "live":
                 name, address = record["labels"].get("factory.member"), record["address"]
-                print(f"@{name} ({address}) is still running outside factory.toml. Run hc kill {address} to stop it.",
-                      file=sys.stderr)
+                if name in cfg.disabled:
+                    print(f"@{name} ({address}) is disabled in {CONF} but still running. Run"
+                          f" {factory_command('down', name)} to stop it.", file=sys.stderr)
+                else:
+                    print(f"@{name} ({address}) is still running outside factory.toml. Run hc kill {address} to stop"
+                          " it.", file=sys.stderr)
                 code = 1
         try:
             update_team(state, up=False)
@@ -6447,6 +6480,11 @@
                      str(live["turn"]) if live else "", (live or finished or {}).get("address", "")))
     print_table(rows)
     print(f"@{operator}'s row is from factory.toml; Factory cannot see what its pane runs.")   # #277
+    if cfg.disabled:                                 # they exist, and are off (#265)
+        running = [n for n in cfg.disabled if view.terminal(n) is not None]
+        print(f"disabled in {CONF}: " + ", ".join("@" + n for n in cfg.disabled)
+              + (f". Still running: {', '.join('@' + n for n in running)}; stop with {factory_command('down', *running)}"
+                 if running else ""))
     for name in cfg.members:
         if view.state(name) == "gone":
             print(interrupted_line(name, view.terminal(name) or view.finished(name), box))
```

Notes on it:

- **`Config`.** The operator-name check at the top of `__init__` still runs against every table, because the split comes after the validation loop.
- **`selected_names(cfg, names, off=False)`.** Its callers are `cmd_check` (through `selected`), `cmd_up`, `cmd_brief`, `_brief_send_locked` and `cmd_down`. Only `cmd_down` passes `off=True`.
- **`settle_launches`** also walks the disabled names, so `down NAME` (and any `up`) saves the conversation of a disabled member whose launch fact is still owed. It reads only the terminal's own label, never `cfg.members[name]`.
- **Review correction:** a disabled sender's `say` records its session before giving the refusal. Otherwise a member that has yet to report can lose its conversation on the disable, down and re-enable cycle. `record_session` uses the retained table. This supersedes the sender hunk above. No message is stored.
- **`plan(cfg, name)`** now also answers for a disabled name. Its only caller with one is `Checker.check_worktree`, which needs the disabled member's branch and directory. Every other caller takes its names from `cfg.members` or from `selected_names`.
- **`Checker.check_worktree`** walks the disabled tables too when it looks for another member's reservation. It only compares paths and branch names. The shared-pin exception two lines above is unchanged.
- **`cmd_up` with every member disabled** returns before `state_for`, the lifecycle lock and the keeper: it only lists the team's terminals. `report_disabled_running` is shared with `_up`.

## Docs, in the same change

| File | Edit |
|---|---|
| `skill/templates/factory.toml` | In the "Optional per member" comment, add: `disabled (true: the member stays in this file and is off the team)`. |
| `skill/SKILL.md` | `down` row: "If it reports a removed or disabled member still running, …"; for a disabled one the fix is `down NAME`. After "Keep member names stable.": "To take a member off the team and keep its entry, set `disabled = true` in its table and run `down NAME`; remove the line and run `up NAME` to bring it back with its conversation." |
| `skill/references/leading.md` | In "Keep the team small…", after "Leave those members stopped until asked to bring them back.": "A member the owner wants off for longer gets `disabled = true` in `factory.toml`: `up` then skips it, and `say` to it is refused. Send the others the new roster with `brief --send`." |
| `specs/projects/factory/functional_spec.md` | §4: one bullet for the key. §5.2: the `up`, `down`, `status` and `say` rows get the behaviour in the table above, one sentence each; the `up` row also says a disabled member's worktree stays reserved. |
| `specs/projects/factory/components/cli_skill.md` | `down` exit 1 also covers a disabled member still running. The `say` refusal table gets two rows: the caller is a disabled member; a name is a disabled member. |

## Tests

All on the fake `hc`, so they run in both CI jobs.

1. **`ConfigTests.test_a_disabled_member_keeps_its_table_and_name`.** With `lead-dev` and a disabled `lead-dev-2`:
   - `cfg.members` is `["lead-dev"]` and `cfg.disabled` is `["lead-dev-2"]`; with `disabled = false` both are members and `cfg.disabled` is empty.
   - `disabled = "true"` and `disabled = 1` are refused: "member 'lead-dev-2': `disabled` must be true or false".
   - `[operator] name = "lead-dev-2"` is refused ("not a member's name").
   - A disabled table without `harness` is refused ("needs `harness`").
2. **`TeamCommandTests.test_a_disabled_member_is_off_the_team_until_enabled_again`.** One run through the life of the flag, with `lead-dev` and `reviewer`:
   - `up`; record a session entry for `reviewer`; write the formation with `reviewer` disabled.
   - `up`: exit 0, "already running: @lead-dev", the "disabled … but still running" line, and the same terminals as before.
   - `status`: no line starting `@reviewer`; the `disabled in factory.toml: @reviewer. Still running: …` line.
   - Each of `say reviewer`, `say lead-dev reviewer`, `up reviewer`, `check reviewer`, `brief reviewer`, `brief --send reviewer`, `cancel reviewer`: non-zero exit and the sentence.
   - `say operator` run from `reviewer`'s own terminal: exit 2 and exactly `nothing sent: ` plus the sentence.
   - `say all`: exit 0 and no `@reviewer` line. `check` and `brief`: no `reviewer`.
   - `down reviewer`: exit 0, "stopped @reviewer", only `lead-dev` left. `status`: the line is exactly `disabled in factory.toml: @reviewer`.
   - `up`: exit 0, `reviewer` not started and not mentioned.
   - Write the formation with the flag removed; `up reviewer`: exit 0 and "resumed @reviewer".
3. **`TeamCommandTests.test_up_with_every_member_disabled_starts_nothing`.** With `reviewer` as the only member:
   - `up`; disable `reviewer`; `up`: exit 2, the "disabled … but still running: stop it with <down reviewer>" line on stdout, "every member in factory.toml is disabled; nothing was started" on stderr, the same terminal as before and no new `hc` change (`self.mutations()` is unchanged).
   - `down reviewer`: exit 0. `up` again: exit 2, nothing on stdout, the same refusal, no member and no new `hc` change.
   - A formation with no member table: `up` still says "no members in factory.toml; add one".
4. **`WorktreeTests.test_worktree_rejects_main_alias_and_other_members_reserved_branch`, extended.** After its last assertion, write the same formation with `backend-dev` disabled and run `check lead-dev` again: still exit 2 with "@backend-dev's reserved worktree". Without the `check_worktree` change this second check exits 0.
5. **`TeamCommandTests.test_down_reports_a_disabled_member_that_still_runs`.** `up lead-dev reviewer`; disable `reviewer`; `down`: exit 1 and the "disabled … but still running. Run <down reviewer> to stop it." line on stderr, with `reviewer` still live. Then `down reviewer`: exit 0 and no member left.

I wrote these against the diff above on a scratch export: all pass, and test 4's new check fails when the `check_worktree` line is put back. The full unit suite on that export (fake `hc`, 835 tests with the new ones) gives the same three failures as an untouched export, all from the export not being a Git checkout. Tests 2 and 5 also passed against a private real `hc` core in an `IntegratedTeamTests` form, on the round 1 diff.

## Steps

1. `Config`: the `disabled` check and the split. Test 1.
2. `disabled_note`, `selected_names`, and the `say` and `cancel` refusals.
3. `up`'s report and its all-disabled branch, `cmd_down`'s `off=True`, `_down`'s report, `settle_launches`, and the `status` line. Tests 2, 3 and 5.
4. `plan`'s lookup and `check_worktree`'s walk. Test 4.
5. The docs.
6. The full unit suite, fake and `FACTORY_TEST_HC=real`.

## Risks and gaps

- **Other members' rosters go stale** until the operator sends the brief again (`brief --send`), as after any formation change. Until then a member may `say` to the disabled name and gets the refusal.
- **A reply request already delivered to NAME stays open** until it is waived: `reply_closed` closes one only on a waiver, a replacement or a drop. The same holds for any stopped member today.
- **A running disabled member cannot report.** That lasts until the operator runs `down NAME`, which `up` and `status` both name.
- **Not covered by a test:** the keeper's silence about a running disabled member (no note, not counted as working). It follows from `cfg.members`, and is how a deleted member is handled today.
- No QA row: this is a feature, not a QA finding. (Accepted choice 3.)
