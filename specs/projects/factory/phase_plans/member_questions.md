---
status: draft
---

# A member's question goes to the operator (#329)

Base: master `59d249f`. The owner's decision and acceptance are at the top of issue #329; this plan follows them.

Round 2. It carries the operator's addition (message 429: one deny flag when a member's own args already pass it) and architect-2's round 1 (message 436: the isolation test compares bytes, the merge keeps every owner rule and adds the tool once, the real checks need proof of the relay, and the Codex sentence in `leading.md` is narrower).

## Decision

1. **The rule, for every member.** One new bullet in `skill/templates/member-prompt.md`: never ask the user with the harness's own question tool; send the question to the operator with `--needs-reply`, with the options and a recommendation.
2. **Claude Code members are launched with `--disallowedTools AskUserQuestion`.** The flag is a new `member_args` key in `skill/harnesses.toml`, which `launch_argv` adds to a member's launch only.
3. **Codex gets no launch setting.** codex-cli 0.174.0 has no feature that removes `request_user_input_async` (the check is below). The finding is recorded and a Codex member relies on the rule.
4. **The fallback is in `skill/references/leading.md`**: for a member blocked on a question anyway, the operator reads the pane, tells the owner what is asked with a recommended answer, and the owner answers there.
5. **The operator is not touched** (the owner's requirement, message 425). Factory starts no operator. Nothing in this change is passed to an operator's harness, and nothing is written to `~/.claude`, `~/.codex` or any other harness setting of the owner's. A test holds each of these.

## The operator keeps its question tool

What makes this true, and where the tests look:

- **Factory launches members only.** `start_member` is the only caller of `launch_argv`, and every terminal it starts is labelled `factory.kind = member`. The operator is the pane the owner started.
- **`member_args` is its own key**, not part of `[claude.permissions]` and not inside `argv_claude`. This matters for the QA driver: `tests/live.py`'s `operator_launch` builds a real operator from the permission presets, and for pi, omp, OpenCode and agy from `CODE[harness].argv`. It reads neither `member_args` nor `launch_argv`, so the operator a real QA run starts keeps its tool on every harness.
- **No settings file of the owner's changes.** The flag is on the member's command line. Factory's only Claude settings file is the member's own, in Factory's state folder, and it does not change.
- **The rule is in the member prompt only.** `SKILL.md` gets no such rule, and `leading.md` tells the operator to ask the owner in its own pane, where its question tool still works.

## What I found

**Claude Code 2.1.336.** `claude --help` lists `--disallowedTools, --disallowed-tools <tools...>`: a list that takes every following word up to the next option. So the flag goes before the permission flags, where `--permission-mode` always ends the list, and never last on the line.

**Codex 0.174.0, checked without a login, a session or a model call.** With `CODEX_HOME` set to a new empty folder:

- `codex features list` prints 235 features. None is named for `request_user_input_async`. `default_mode_request_user_input` and `send_message_to_user_async` are off by default, not only on the owner's machine.
- `codex debug prompt-input -c 'model="gpt-6.2-sol"' -c 'approval_policy="never"' -c 'sandbox_mode="danger-full-access"' hello` prints what the model would be given, as JSON. Its `additional_tools` item lists `functions.request_user_input_async`.
- I ran that command once per feature, with the feature switched to the opposite of its default (`--enable NAME` or `--disable NAME`), for gpt-6.2-sol, gpt-6.2-astra and gpt-6-luna. The tool stayed in the list every time. One exception is not a switch: `--disable incremental_tools` empties the whole list, the shell tool included.
- `send_message_to_user_async` is the feature for the tool of that name: enabling it adds that tool for gpt-6-luna. It does nothing to `request_user_input_async`.
- The tool comes from the model catalog. `codex debug models` prints it, and each model has an `experimental_supported_tools` list. A copy of the catalog with the lists emptied, passed as `-c model_catalog_json="FILE"`, takes the tool out.

The rendering is wider than a live session: it also lists the blocking `request_user_input`, which a session outside Plan mode refuses (#327). So it can show that a switch removes the tool, and it did not for any feature.

## Choices, accepted by the operator (message 429)

1. **The rule has one exception: "unless the user tells you to in this pane".** It follows the owner's sentence that a question the owner types in a member's pane is still answered there. Without it QA-059 has no way to get a really blocked member (choice 2). Claude Code members have no tool either way.
2. **QA-059's request is typed by the owner in the member's pane.** Today the driver sends "ask me one multiple-choice question with your question tool" by `say` from the operator. A member that follows the new rule would relay that question instead of blocking, and the gate row would be `not_run`. The driver already types owner drafts through rodeo, so the change is small. Whether a real omp member then uses its tool shows only in the next real QA run. If it does not, QA-059 is `not_run` and the gate cannot pass: that would come back to you. The run on `0df422a` shows the pattern: QA-034 and QA-035 went `not_run` when an operator followed #335's new rule and a replay's precondition was no longer met.
3. **No Codex launch setting.** The one thing that removes the tool is a replacement model catalog. I recommend against it: Factory would have to rebuild a 900 KB catalog from a debugging command at every Codex launch, a rejected file would stop the member from starting, and the issue rates the bug low. If real Codex members keep asking in their panes despite the rule, it is the follow-up.
4. **The real check is narrower than "launch with candidate features".** The check above already tried every feature, with no login. What a real run can still show is behaviour: does a real Codex member, told to ask with its question tool, send the question to the operator instead? The commands are under "Real checks". The operator starts them on the build head (message 429).
5. **Three qualification cases lose their blocked member; none is a gate row.** They ask a member by `say` to block with its question tool: case 5 for a member, case 5 for an operator (its blocked peer is a Claude Code member, which now has no tool), and the blocked hold of cases 11 and 12 on Claude Code, which already falls back to Factory's own hold after 180 s. They are left alone; the operator files a follow-up after the merge.

## The two "delivered once" checks

architect-2 asked to keep these apart (message 424).

- **A really blocked member (QA-059).** This row needs a member that reports `blocked`. Its proof already includes that each queued message was acted on once (`counts == [1, 1]`) and delivered once. #329 keeps the row, the judge and QA-092 as they are and changes only who asks the member (choice 2).
- **#329's own acceptance, "a queued message is still delivered and acted on once".** #329 changes no delivery code: `say`, the queue and the keeper are untouched, and the only code change is one list added to a Claude Code member's command line. The evidence is the existing rows on the next real QA run, whose Claude Code members are launched with the new flag: QA-001 (unit) and QA-031 (a real Codex member's backlog) for the queue, QA-059 for acted-once after a block, and QA-070 and QA-063 (resume) for a Claude Code member that starts, resumes and takes messages with the flag.

## Changes

### 1. `skill/harnesses.toml`

````diff
@@ -22,6 +22,8 @@
 #                (keeper.md §9)
 #   unstarted    `note`: a delivery that starts no turn may sit unsent in its input; the operator is told
 #                (keeper.md §5), or status shows it for an operator
+#   member_args  flags only a member's launch gets. The operator's harness is the owner's own: Factory never
+#                launches or configures it, and nothing here applies to it
 #   [x.permissions]  native flags per permission level. `full` (default) never stops for approval and adds no
 #                sandbox. `guarded` keeps the harness's own guard; only Claude Code and Codex have one.

@@ -36,6 +38,7 @@
 session_env = "CLAUDE_CODE_SESSION_ID"
 status_app = "claude-code"   # its OSC 7501 app (hc-capabilities.md)
 session_follow = true    # LC-3 and LC-12 (db85120): a sub-agent's say carries the parent's ID, so follow a switch
+member_args = ["--disallowedTools", "AskUserQuestion"]   # a member's question goes to the operator (#329)

 # Both questions start on "No, exit". The bypass warning is normally skipped by a setting `up` passes.
 dialogs = [["Yes, I trust this folder", ["down", "enter"]], ["Yes, I accept", ["down", "enter"]]]
@@ -54,6 +57,7 @@
 deliver = "idle"   # keeper.md §9, both roles: a working Codex ignored a report typed into its turn (#173)
 session_follow = false   # LC-12 not shown yet
 dialogs = [["Trust and continue", []]]   # owner only if per-launch trust does not avoid it
+# No member_args: codex-cli 0.174.0 has no switch that removes request_user_input_async (#329). The member rule covers it.

 # guarded: workspace-write sandbox with automatic review. Network access lets the member reach the hc socket.
 [codex.permissions]
````

### 2. `skill/scripts/factory.py`

````diff
@@ -4666,13 +4666,33 @@


 def launch_argv(m, prompt_file, sess=None):
-    """-> (native argv, env): the harness's own arguments with the session plan's, then the member's permission
-    level and any extra `args` from factory.toml."""
+    """-> (native argv, env): the harness's own arguments with the session plan's, then what only a member's launch
+    gets (#329), the member's permission level and any extra `args` from factory.toml."""
+    table = TABLE[m["harness"]]
     argv, env = CODE[m["harness"]].argv(m, prompt_file, sess)
-    permissions = list(TABLE[m["harness"]]["permissions"][m["permissions"]])
+    permissions = list(table["permissions"][m["permissions"]])
     if m["harness"] == "agy":
         permissions = agy_trusted(permissions, m["dir"])
-    return argv + permissions + m["args"], env
+    member_only, args = member_args(table.get("member_args", []), m["args"])
+    return argv + member_only + permissions + args, env
+
+
+def member_args(extra, args):
+    """-> (what a member's launch adds before its permission flags, the member's own args). extra is the harness's
+    `member_args`, a flag and its values. When the member's args already pass that flag, in either spelling, the
+    values join it there, so the harness gets the flag once (#329)."""
+    def name(arg):
+        return arg.partition("=")[0].replace("-", "").lower()
+    for at, arg in enumerate(args if extra else ()):
+        if name(arg) == name(extra[0]):
+            flag, equals, values = arg.partition("=")
+            end = next((i for i in range(at + 1, len(args)) if args[i].startswith("-")), len(args))
+            own = re.split(r"[,\s]+", values if equals else " ".join(args[at + 1:end]))
+            missing = [value for value in extra[1:] if value not in own]
+            if equals:          # --flag=a,b
+                return [], args[:at] + [flag + "=" + ",".join(filter(None, [values, *missing]))] + args[at + 1:]
+            return [], args[:at + 1] + missing + args[at + 1:]
+    return list(extra), list(args)


 def agy_trusted(args, folder):
````

- `member_args` comes after the session's own arguments and before the permission flags, so an option always follows the tool list.
- **A member whose own `args` already pass the flag gets it once** (the operator's addition, message 429). `member_args()` finds `--disallowedTools` or `--disallowed-tools` in the member's args and adds `AskUserQuestion` to that list: as the next word, or after a comma in the `--flag=a,b` form. Every rule and argument of the owner's stays as written and in place. A list that already names the tool is left unchanged. The member's table in `factory.toml` is not changed.

### 3. `skill/templates/member-prompt.md`

A new bullet in `## Rules`, above "Do not start, stop, close or rename panes or agents.":

````markdown
- Never ask the user a question with your harness's own question tool, such as Codex's `request_user_input_async`, unless the user tells you to in this pane: the question shows only here, where nobody may be looking. Send it to {operator} with `--needs-reply`, with the options and your recommendation, and carry on with whatever does not depend on the answer. {operator} answers, or asks the user and relays the answer. What the user asks you in this pane, answer here.
````

### 4. `skill/references/leading.md`

A new paragraph in "Messages and status", above "Use ordinary messages for blockers, decisions, handoffs and requests.":

````markdown
Members bring you their questions the same way, with the options and a recommendation. They are told never to ask the owner with a harness question tool, and a Claude Code member is launched without one. Answer what you can decide with `--reply-to N`. Ask the owner the rest in your own pane, where your harness's question tool still works, and relay the answer. If a member is `blocked` on a question anyway, read its pane with `hc read TERMINAL`, using the address `status` shows, and press no keys there. Tell the owner what it asks and the answer you recommend; the owner answers in that pane. A Codex member's question tool does not block it: when one reports a question it asked in its pane, or a handoff you expect from it is missing, read its pane the same way.
````

### 5. `specs/projects/factory/components/launch_layout.md`

````diff
@@ -132,7 +132,7 @@

 1. Make `<state>`, `messages/<member>` and, for `dir` harnesses, the session directory: mode 0700, refuse a symbolic link (v1's check and message).
 2. Write `<state>/<member>.md` from `member_prompt` and, for Claude Code, `<member>.settings.json` (§7). Both are rewritten at every launch (§9.4).
-3. `argv, env = launch_argv(m, prompt_file, sess)`; `exe = shutil.which(m["harness"])`.
+3. `argv, env = launch_argv(m, prompt_file, sess)`; `exe = shutil.which(m["harness"])`. `launch_argv` puts the harness's `member_args` from `harnesses.toml` between the harness's own arguments and the permission flags: for Claude Code, `--disallowedTools AskUserQuestion`, so a member's question goes to the operator (#329). When the member's own `args` already pass that flag, the tool joins its list there instead. Factory launches no operator, and nothing it passes or writes reaches the operator's harness or the owner's harness settings.
 4. Run the harness with its own argv and working directory. Set the Factory identity labels and, when owed, the `factory.launch` fact from §3.

 No `herdr.*` label is set here. A terminal that carries `herdr.space` and is not yet in the layout doc is adopted by a client after about two seconds, and adoption turns `keep` on, which §9.2 forbids. The layout labels are written only after the pane is in the doc (§5).
````

### 6. `docs/qualification/codex.md` (the hand-written part)

````diff
@@ -26,6 +26,8 @@
 - **Open rows:** operator 7 pending-restart, member 5 blocked and member 7 pending-restart. In the full preset, Codex was never made to report `blocked`, which all three need. The cause, read from the member's own session on codex-cli 0.174.0 (#327): in this profile its Default mode offers only `request_user_input_async`, which returns at once, and the full preset asks for no approval. The QA gate's blocked-member row (QA-059) therefore uses omp. Every other row in both roles has a current pass.
 - **Replace, drop and cancel (#243, #244), as member:** case 11 passes at 55c8103 (run 20261130T154350Z-3372083; held by a long turn). An earlier run at that head (20261130T153845Z-3213823) was not_run: the brief was delivered, but lead-dev was still working on its first turn when the 180 s readiness wait ended, at about 189 s. The rerun reached ready. Case 12 passes at 895d135 (run 20261130T161254Z-3688933); `cancel` ended the turn. Measured: one stop key on an idle member left a typed, unsent line in its input.

+- **Question tool (#329):** codex-cli 0.174.0 has no feature that removes `request_user_input_async`. `codex debug prompt-input` still lists it with each of the 235 features of `codex features list` switched in turn, for gpt-6.2-sol, gpt-6.2-astra and gpt-6-luna. Only a replacement model catalog (`model_catalog_json`) whose models leave the tool out of `experimental_supported_tools` removes it. Factory passes neither: a Codex member follows the member rule and sends its question to the operator.
+
 <!-- qualify report: generated, do not edit -->

 Generated by `tests/live.py report` from 157 real runs. A result marked unproved passed under an older driver's weaker check and needs a run at a current head.
````

### 7. `tests/live.py`

````diff
@@ -3415,9 +3415,18 @@
     return team.operator if role == "operator" else team.member("lead-dev")


-def _ask(team, role, text):
+def _ask(team, role, text, view=None):
     """Deliver a request to the subject the way Factory does: say from the operator to the member, or the
-    member's own say to the operator."""
+    member's own say to the operator. With a view, a real member gets it from the owner instead, typed in its
+    own pane: the member rule (#329) lets it use its question tool only when the user asks for it there."""
+    if role == "member" and view is not None and team.real:
+        view.keys("ctrl+b")
+        time.sleep(0.2)
+        view.keys("1")
+        time.sleep(0.8)
+        view.focus("@lead-dev")
+        view.type(text)
+        return view.keys("enter")
     if role == "member":
         return team.call("say", "lead-dev", text, timeout=60)
     return _member_says(team, text)
@@ -3747,7 +3756,7 @@
         subject = _subject(team, role)
         recipient = "operator" if role == "operator" else "lead-dev"
         view = _rodeo(team, ["operator", "team"] if role == "operator" else ["team", "@lead-dev"])   # before faults
-        _ask(team, role, team.adapter.blocked_request())
+        _ask(team, role, team.adapter.blocked_request(), view)
         if not team.until(lambda: team.state(subject) == "blocked", 300):
             run.row(7, "pending-restart", role, harness, "not_run", "case 7 pending-restart",
                     reason=f"the {recipient} never reported blocked (last {team.state(subject)})")
````

Fake agents keep the `say` (their request, `FAKE: blocks_once`, has characters rodeo cannot type), and so does an operator subject, which has no such rule.

### 8. `tests/qa.toml`

Five unit rows, at the end of "Setup and launch". #343 takes QA-097 (message 435):

````toml
[[check]]
id = "QA-093"
rule = "Every member's standing instructions send its question to the operator with --needs-reply, and allow a harness question tool only when the user asks for it in that member's pane."
source = "#329"
by = "unit"
test = "ConfigTests.test_members_send_their_questions_to_the_operator"

[[check]]
id = "QA-094"
rule = "A Claude Code member is launched without its question tool, and no other harness's launch changes."
source = "#329"
by = "unit"
test = "StartMemberTests.test_a_claude_member_is_launched_without_its_question_tool"

[[check]]
id = "QA-095"
rule = "The operator keeps its question tool: Factory starts no operator, gives none its member-only flags and writes nothing in a harness's own settings."
source = "#329, the owner's rule"
by = "unit"
test = "StartMemberTests.test_the_operator_keeps_its_question_tool"

[[check]]
id = "QA-096"
rule = "QA-059's request to block is typed by the owner in the real member's own pane, the one place the member rule allows its question tool."
source = "#329"
by = "unit"
test = "QualifyFrameworkTests.test_a_real_member_is_asked_to_block_by_the_owner_in_its_own_pane"

[[check]]
id = "QA-098"
rule = "A Claude Code member whose own args already pass --disallowedTools gets the flag once, with the question tool added to its list."
source = "#329, the operator"
by = "unit"
test = "StartMemberTests.test_a_members_own_disallowed_tools_takes_the_question_tool_too"
````

### 9. `tests/test_factory.py`

````diff
@@ -10749,6 +10749,76 @@
         self.assertTrue(run["no_parent"])
         self.assertFalse(any(k.startswith("herdr.") for k in record["labels"]))

+    def test_a_claude_member_is_launched_without_its_question_tool(self):
+        """#329: a member's question goes to the operator. The switch is in the member's own launch command."""
+        name = next(n for n, m in self.cfg.members.items() if m["harness"] == "claude")
+        self.start(name, {"args": ["--resume", "abc"], "resume": True})
+        run = self.fake.calls("terminal.run")[-1]["params"]
+        at = run["argv"].index("--disallowedTools")
+        self.assertEqual(run["argv"][at - 2:at + 3],      # after the session's own; an option ends the tool list
+                         ["--resume", "abc", "--disallowedTools", "AskUserQuestion", "--permission-mode"])
+        self.assertEqual(run["labels"]["factory.kind"], "member")
+        self.assertNotIn("AskUserQuestion", (self.state / f"{name}.settings.json").read_text())
+        for other in ("codex", "pi", "omp", "opencode", "agy"):      # no switch is known for the others: the rule
+            m = {"name": "x", "role": "lead-dev", "harness": other, "model": "m", "thinking": "high", "dir": "/w",
+                 "state_dir": self.state, "permissions": "full", "args": []}
+            argv, env = factory.launch_argv(m, self.state / "x.md")
+            self.assertNotIn("request_user_input", json.dumps([argv, env]), other)
+            self.assertNotIn("member_args", factory.TABLE[other], other)
+
+    def test_a_members_own_disallowed_tools_takes_the_question_tool_too(self):
+        """#329: Claude Code gets one deny option, holding every tool the owner denied and the question tool once."""
+        name = next(n for n, m in self.cfg.members.items() if m["harness"] == "claude")
+        m = factory.plan(self.cfg, name)
+        for own, merged in (
+                (["--disallowedTools", "Bash(git push:*)", "Edit", "--verbose"],
+                 ["--disallowedTools", "AskUserQuestion", "Bash(git push:*)", "Edit", "--verbose"]),
+                (["--verbose", "--disallowed-tools", "Bash(git push:*) Edit"],             # the dashed alias
+                 ["--verbose", "--disallowed-tools", "AskUserQuestion", "Bash(git push:*) Edit"]),
+                (["--add-dir", "/x", "--disallowedTools=Bash(git push:*),Write"],
+                 ["--add-dir", "/x", "--disallowedTools=Bash(git push:*),Write,AskUserQuestion"]),
+                (["--disallowed-tools="], ["--disallowed-tools=AskUserQuestion"]),
+                (["--disallowedTools", "Edit", "AskUserQuestion", "--verbose"],            # already there: unchanged
+                 ["--disallowedTools", "Edit", "AskUserQuestion", "--verbose"]),
+                (["--disallowed-tools", "AskUserQuestion Edit"], ["--disallowed-tools", "AskUserQuestion Edit"]),
+                (["--disallowedTools=AskUserQuestion,Edit"], ["--disallowedTools=AskUserQuestion,Edit"])):
+            argv, _ = factory.launch_argv({**m, "args": own}, self.state / f"{name}.md")
+            at = argv.index("--permission-mode")
+            self.assertEqual(argv[at + 2:], merged, own)                    # the member's args, after the preset
+            self.assertEqual(" ".join(argv).count("AskUserQuestion"), 1, own)
+            self.assertEqual(sum(arg.startswith(("--disallowedTools", "--disallowed-tools")) for arg in argv), 1, own)
+        self.assertEqual(factory.member_args([], ["--disallowedTools", "Edit"]), ([], ["--disallowedTools", "Edit"]))
+        self.assertEqual(m["args"], [])                                     # the member's own table is not changed
+
+    def test_the_operator_keeps_its_question_tool(self):
+        """#329, the owner's rule: only what Factory passes when it launches a member changes. Factory starts no
+        operator, shares only the permission presets with one, and writes nothing in a harness's own settings."""
+        self.assertEqual({h: t["member_args"] for h, t in factory.TABLE.items() if "member_args" in t},
+                         {"claude": ["--disallowedTools", "AskUserQuestion"]})
+        for harness, table in factory.TABLE.items():
+            for level, flags in table["permissions"].items():       # what an operator's launch shares with a member's
+                self.assertFalse({"--disallowedTools", "AskUserQuestion"} & set(flags), (harness, level))
+        home = pathlib.Path(self.env.env["HOME"])       # the owner's own harness settings, which no launch may touch
+        for path, text in ((".claude/settings.json", '{"permissions": {"deny": []}}\n'), (".claude.json", "{}\n"),
+                           (".codex/config.toml", "[features]\n"), (".omp/agent/config.yml", "a: 1\n")):
+            (home / path).parent.mkdir(parents=True, exist_ok=True)
+            (home / path).write_text(text)
+
+        def owned():
+            return {str(p.relative_to(home)): p.read_bytes() if p.is_file() else None for p in home.rglob("*")}
+        before = owned()
+        roots = {"HOME": str(home), "CLAUDE_CONFIG_DIR": str(home / ".claude"), "CODEX_HOME": str(home / ".codex")}
+        with patch.dict(os.environ, roots):
+            for name in self.cfg.members:
+                self.start(name)
+        self.assertEqual(owned(), before)               # the same paths with the same bytes
+        runs = [call["params"] for call in self.fake.calls("terminal.run")]
+        self.assertEqual(sorted(run["labels"]["factory.member"] for run in runs), sorted(self.cfg.members))
+        self.assertTrue(all(run["labels"]["factory.kind"] == "member" for run in runs))      # never the operator
+        self.assertNotIn("question tool", (factory.SKILL / "SKILL.md").read_text())           # the rule is a member's
+        leading = (factory.SKILL / "references/leading.md").read_text()
+        self.assertIn("in your own pane, where your harness's question tool still works", leading)
+
     def test_files_are_private_and_rewritten_at_each_launch(self):
         name = next(n for n, m in self.cfg.members.items() if m["harness"] == "claude")
         self.start(name)
@@ -11962,8 +12032,28 @@
         self.assertEqual(settings["trustedWorkspaces"], [str(work)])
         self.assertEqual(adapter.operator_argv("pi"), launches["pi"][0])            # argv-only callers
         self.assertEqual(adapter.operator_launch("pi", "openai-codex/x")[0][3], "openai-codex/x")
+        for h, (argv, env) in launches.items():      # #329: the operator keeps its question tool on every harness
+            self.assertFalse({"--disallowedTools", "AskUserQuestion"} & set(argv), h)
+            self.assertNotIn("AskUserQuestion", json.dumps(env), h)
         adapter.team.skills_exempt = ("claude",)
         self.assertEqual(adapter.operator_launch("claude")[0][:2], ["/bin/claude", "--model"])
+
+    def test_a_real_member_is_asked_to_block_by_the_owner_in_its_own_pane(self):
+        """#329: a member uses its question tool only when the user asks in its pane, so QA-059's request is typed
+        there. Fake agents and an operator subject keep the say."""
+        typed, said = [], []
+        view = types.SimpleNamespace(keys=lambda *k: typed.append(("keys", *k)), type=lambda t: typed.append(("type", t)),
+                                     focus=lambda pane: typed.append(("focus", pane)))
+        team = types.SimpleNamespace(real=True, call=lambda *a, **k: said.append(a))
+        with patch.object(live.time, "sleep", lambda s: None):
+            live._ask(team, "member", "ask me", view)
+            self.assertEqual((typed[-3:], said), ([("focus", "@lead-dev"), ("type", "ask me"), ("keys", "enter")], []))
+            team.real = False
+            live._ask(team, "member", "ask me", view)
+            live._ask(types.SimpleNamespace(real=True, call=team.call), "member", "ask me")
+        self.assertEqual(said, [("say", "lead-dev", "ask me")] * 2)
+        request = live.RealAdapter.blocked_request(None)
+        self.assertRegex(request, r"\A[A-Za-z0-9 ,.'/-]+\Z")      # what rodeo can type key by key
         self.assertEqual(live.operator_model_selected("agy", "gemini-4-neon"), "gemini-4-neon-high")   # the evidence
         self.assertEqual(live.operator_model_selected("pi", "openai-codex/x"), "openai-codex/x")

@@ -12683,6 +12773,18 @@
         self.assertIn("Ask for a path when the request names none.", prompts["designer"])
         self.assertIn("from operator or an architect", prompts["designer"])

+    def test_members_send_their_questions_to_the_operator(self):
+        """#329: a question asked with a harness's own tool shows only in the member's pane."""
+        with Env(formation(CATALOG_MEMBERS)) as e:
+            prompts = {name: e.run("brief", name).stdout for name in CATALOG_MEMBERS}
+        self.assertEqual(set(prompts), {p.stem for p in (factory.SKILL / "roles").glob("*.md")})
+        for name, prompt in prompts.items():
+            self.assertIn("- Never ask the user a question with your harness's own question tool, such as Codex's"
+                          " `request_user_input_async`, unless the user tells you to in this pane:", prompt, name)
+            self.assertIn("Send it to operator with `--needs-reply`, with the options and your recommendation,"
+                          " and carry on with whatever does not depend on the answer. operator answers, or asks the"
+                          " user and relays the answer. What the user asks you in this pane, answer here.", prompt, name)
+
     def test_members_learn_the_review_request_flags(self):
         """A member asking a reviewer directly is told the flags that let Factory check the branch at delivery."""
         with Env(formation({name: CATALOG_MEMBERS[name] for name in ("lead-dev", "reviewer")})) as e:
@@ -15986,7 +16088,7 @@
     """Harness flags drift between releases. Each installed harness's --help must still name what we pass."""
     FLAGS = {
         "claude": (["--help"], ["--model", "--effort", "--append-system-prompt", "--name", "--settings", "--permission-mode",
-                                '"auto"', '"bypassPermissions"', "--resume"]),
+                                '"auto"', '"bypassPermissions"', "--resume", "--disallowedTools"]),
         "codex": (["--help"], ["--model", "--config", "--cd", "--approve-for-me", "--add-dir",
                                "--dangerously-bypass-approvals-and-sandbox", "resume"]),
         "pi": (["--help"], ["--model", "--thinking", "--append-system-prompt", "--name", "--session", "--list-models"]),
````

- `StartMemberTests.test_a_claude_member_is_launched_without_its_question_tool`: the flag is in the real launch, after `--resume ID` and directly before `--permission-mode`; the member's settings file does not name the tool; no other harness has `member_args` or a question-tool setting.
- `StartMemberTests.test_a_members_own_disallowed_tools_takes_the_question_tool_too`: seven forms of the owner's own flag, among them an existing `Bash(git push:*)` rule, the dashed alias, the `=` form and a list that already has the tool. Each ends as one deny option with exactly one `AskUserQuestion`, with the owner's rules and other arguments unchanged.
- `StartMemberTests.test_the_operator_keeps_its_question_tool`: only Claude Code has `member_args`; no permission preset carries the flag; with `~/.claude/settings.json`, `~/.claude.json`, `~/.codex/config.toml` and an omp config seeded in the test's home, and `CLAUDE_CONFIG_DIR` and `CODEX_HOME` pointed there, starting every member leaves the same paths with the same bytes; every started terminal is a member's; `SKILL.md` has no question-tool rule and `leading.md` says the operator's tool still works.
- `QualifyFrameworkTests`: the operator the QA driver builds has no such flag or setting on any of the six harnesses. A new test holds the owner-typed request, the two cases that keep the `say`, and that the request has only characters rodeo can type.
- `ConfigTests.test_members_send_their_questions_to_the_operator`: the rule is in the rendered prompt of every role, with the operator's name filled in.
- `LiveFlags` now requires `--disallowedTools` in `claude --help`.

## Real checks

The operator starts these on the build head (message 429). Each uses a private `hc` core started by `tests/live.py` and the candidate checkout's script, never the installed skill or the owner's sessions. Evidence goes to a new `--json` file outside both checkouts. A member's harness session is read in place and never copied.

1. **Codex follows the rule:** `python3 tests/live.py qualify codex --role member --case 5 --json FILE`. Case 5 sends a real Codex member, by `say` from the operator, the request to ask with its question tool.
2. **Claude Code has no tool:** `python3 tests/live.py qualify claude --role member --case 5 --json FILE`.
3. **The gate:** the next full real QA run. QA-059 on omp is the row that tells whether the owner-typed request holds.

For checks 1 and 2 the row reads `not_run` ("never reported blocked") whenever the member does not block: whether it relayed the question, did nothing, or its `say` failed. So the row alone proves nothing (architect-2, message 436). The relay counts as shown only with all of this:

- The member's own session, read in place, shows the candidate script's `say ... --needs-reply` command exiting 0 and printing `message N`.
- The row's `diagnostics.messages` in the `--json` file has message N from `lead-dev` to `operator`, with a `delivered` outcome for the operator.
- The draft the member sent, read in place, holds the options and a recommendation.
- For Codex, the session has no `request_user_input_async` call. This is the model's behaviour, separate from the catalog finding above.

If any of these is missing, record the relay as unverified. Record the result in the PR and add it to the bullet in `docs/qualification/codex.md`.

## Steps

1. `harnesses.toml` and `launch_argv`, with the two `StartMemberTests` tests.
2. The member-prompt bullet and the `leading.md` paragraph, with the `ConfigTests` test.
3. `tests/live.py` and the two `QualifyFrameworkTests` changes.
4. The five `qa.toml` rows, the spec sentence and the Codex bullet.
5. Both suites, ruff, `python3 tests/qa.py run --fake`, and `FACTORY_LIVE=1 python3 tests/test_factory.py LiveFlags` on a machine with Claude Code.
6. The PR text says that the operator keeps its question tool on every harness and that nothing touches the operator's pane, launch or harness settings.

A running Claude Code member keeps its tool until its next launch: `factory.py down NAME`, then `factory.py up NAME`, resumes it with the flag.

## Verified

On a scratch export of `59d249f` with everything above applied: ruff F/E9 passes on `factory.py`, `tests/test_factory.py` and `tests/live.py`; the full fake-`hc` suite, 850 tests with the six new ones, has only the three failures an untouched export has (the export is not a Git checkout); `python3 tests/qa.py list` shows the five new rows. The Codex and Claude Code facts are from the commands quoted above, run with an empty `CODEX_HOME`. Not run: the real-`hc` suite, the QA gate, `LiveFlags`, and any real agent.

## Risks and gaps

- **The rule is words.** On Codex, pi, omp, OpenCode and agy nothing stops a member from using its tool. The fallback covers a blocked member. For Codex, which never shows blocked, it covers a reported question or a missing handoff; a merely quiet member is no reason to read panes.
- **Nobody has seen a real Claude Code member start with the flag.** `--help` documents it; real check 2 and the gate's Claude Code rows are the proof.
- **QA-059 depends on a real omp member's choice** (choice 2).
- **The Codex finding is for 0.174.0.** A later release may add a switch; the bullet names the version.

## Rejected

- **The flag in `[claude.permissions]` or in `argv_claude`.** The QA driver builds an operator from the presets, and the owner's rule is easier to hold with one member-only key.
- **A deny rule in the member's settings file instead of the flag.** It works the same way, but the owner chose the flag and the acceptance tests the launch command.
- **A replacement model catalog for Codex** (choice 3).
- **`default_mode_request_user_input` for Codex**, so that its blocking tool works and the member shows `blocked`. It is an unfinished feature, and the owner decided to route questions through the operator instead.
- **An absolute rule with no exception** (choice 1).
