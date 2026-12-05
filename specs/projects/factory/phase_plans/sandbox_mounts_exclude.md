# Hide Claude Code's sandbox mount points from `git status` (#306)

Found in qa3. The issue's "Done when" list is the acceptance criteria. Scope from @operator: unit tests and the fake QA gate, no real-agent or e2e run.

Base: master `0d4eca9`. Branch: `peter/306-sandbox-exclude`.

Revised three times after plan checks (@reviewer, @lead-dev) and @operator's decisions on them. What changed is under "Changes from e18cfbd", "Changes from b99c69f" and "Changes from 839df7b". This is the last plan round: @reviewer checks the rest on the exact head.

## Decision

`up` appends one marked block to the repository's shared `info/exclude`, found with `git rev-parse --git-common-dir`. Every worktree reads that file, so one write covers the main checkout and every member worktree. Nothing is committed and `.gitignore` is not touched.

- **One list.** `SANDBOX_MOUNTS` in `skill/scripts/factory.py` holds the 24 names: the issue's 16 plus the eight `.claude` entries @lead-dev-2 found.
- **Where a name is written.** As `/name`, at the top of a checkout, because a worktree member starts at the top of its worktree. When the team's directory is below the top of its repository (`git rev-parse --show-prefix` is not empty), each name is also written as `/<prefix>name`, because the other members start in the team's directory. `sub/.bashrc` stays visible when the team is not in `sub`.
- **An entry is one unit.** An entry is the line `/name`, and for a file's name a second line `!/name/` right after it. The second line keeps a real directory of that name visible: without it, `/.vscode` would hide every new untracked file inside a project's tracked `.vscode/`. (`.claude/.cc-writes/` is a directory and has the one line.) An entry whose first line is in the file is done, and Factory never adds to it again.
- **Factory never undoes a rule the owner wrote.**
  - If the file already has `/name`, `name`, `!/name` or `!name`, the owner has settled that name and Factory writes neither line.
  - Factory writes `!/name/` only when Git does not already ignore a directory of that name. It asks Git, with `git check-ignore --no-index` on a path inside such a directory. The question is asked in an empty work tree, so the answer comes from `info/exclude` and the owner's global ignore file and never depends on what the checkout holds (a symlink or a submodule at that path makes Git refuse the question there). A `.gitignore` outranks `info/exclude`, so our line cannot undo a rule in one.
  - The lines are always appended in the order `/name`, `!/name/`. An owner's earlier `!/name/` therefore still holds after the append.
- **Append only.** Factory adds what is missing and never changes or removes a byte already in the file. A rerun finds nothing missing, only reads the file and writes nothing. A longer list in a later Factory version is appended with no second marker.
- **The project's own files are left alone.** If any worktree of the repository (`git worktree list`) has a symlink or a file with content at one of these paths, it is not a mount point, and Factory writes no line for that name. The exclude file is shared, so one worktree is enough. The cost: that name's mount point still shows in the other worktrees. A mount point is an empty file outside the sandbox and a character device inside it. A directory does not make Factory skip the name: see "Why a directory is not skipped".
- **A symlinked `info/exclude` is refused.** It may point at a tracked file such as `.gitignore`. The check comes before anything is read, so Factory warns on every `up`, also when the link's target already has every line, and leaves the link and its target alone.
- **Never stops `up`.** No Git, a checkout in no repository, or a bare repository: nothing happens and nothing is printed. A file that cannot be written: one warning on stderr, and `up` carries on.
- **Two `up` runs at once** (two `hc` cores, or two checkouts of one repository): the write holds an exclusive `flock` on the exclude file and reads it again under the lock, so the second run finds the block and writes nothing.
- **Always, not only with Claude members.** The operator's own Claude Code session makes the same files.

### Why Factory asks Git, and how this differs from @operator's rule 3

@operator's rule: if a line outside our block already names an entry, positive or negated, skip both lines for it. This plan keeps the aim, "Factory never undoes a rule the owner wrote", and differs in two ways. Both need @operator's word; the fallback is at the end of this section.

1. **The owner's rule is often not in `info/exclude`.** Many people ignore `.idea/` and `.vscode/` in their global ignore file. I reproduced it: with `.idea/` in the global file, the pair `/.idea`, `!/.idea/` in `info/exclude` makes an ignored `.idea/workspace.xml` show as untracked, because `info/exclude` outranks the global file. A check of the lines in `info/exclude` cannot see this. Asking Git covers every source and every pattern shape (`.vscode/*`, `*`).
2. **Skipping both lines leaves the mount point visible.** An owner's `/.vscode/` or `!/.vscode/` matches directories only, so the empty file `.vscode` still shows as untracked in those repositories, and the issue's first criterion is not met there. This plan still writes `/.vscode` in both cases. With an existing `/.vscode/` it writes no `!/.vscode/`, so the directory stays ignored. With an existing `!/.vscode/` it writes the pair after it, so the directory stays visible.

@operator accepted this version of rule 3.

### Why a directory is not skipped

@operator's rule for the third round: if an entry's path already exists in the checkout as a symlink, or anything other than a placeholder, skip the entry. The plan follows it for a symlink and for a file with content, and for anything else that is not a file or a directory. It does not skip a real directory, and this needs @operator's word.

The reason is a common setup. The owner works in the main checkout with an editor, so the main checkout has a real `.vscode/` or `.idea/` that is untracked and ignored by the owner's global file. A worktree member's checkout has no such directory, so the sandbox makes the empty file `.vscode` there. If the name were skipped because the main checkout has the directory, that file would show as untracked in every member worktree. The directory needs no skip to stay as it is: `/name` is followed by `!/name/` when the directory is visible today, and is left alone when the owner already ignores it.

Fallback, if @operator prefers the literal rule: add `stat.S_ISDIR(info.st_mode)` to what `own` treats as the project's own. The editor case above then stays open.

## The change

### 1. `skill/scripts/factory.py`: `repo_git` gains `stdin`

```python
def repo_git(root, *args, timeout=PROBE_TIMEOUT, check=False, stdin=None):
    """Run Git in the named repository without inherited Git overrides or lazy fetching. stdin: bytes for Git to read."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_NO_LAZY_FETCH"] = "1"
    return subprocess.run(["git", "-C", str(root), *args], check=check, capture_output=True,
                          timeout=timeout, env=env, input=stdin)
```

Only the `stdin` parameter, its sentence in the docstring and `input=stdin` are new. Every existing caller is unchanged.

### 2. `skill/scripts/factory.py`, in the worktrees section, just above `ensure_worktree`

```python
SANDBOX_MOUNTS = (  # paths Claude Code's Linux sandbox mounts over in a working directory, creating the missing ones (#306).
    ".bash_profile", ".bashrc", ".gitconfig", ".gitmodules", ".idea", ".mcp.json", ".profile", ".ripgreprc", ".vscode",
    ".zprofile", ".zshrc", ".claude/.cc-writes/", ".claude/agents", ".claude/commands", ".claude/hooks",
    ".claude/launch.json", ".claude/loop.md", ".claude/output-styles", ".claude/routines", ".claude/scheduled_tasks.json",
    ".claude/settings.json", ".claude/settings.local.json", ".claude/skills", ".claude/workflows",
)                   # a name ending in "/" is a directory; every other one is an empty file
EXCLUDE_MARK = "# factory: Claude Code sandbox mount points"


def exclude_sandbox_mounts(root):
    """Hide Claude Code's sandbox mount points from git status: append what is missing to the repository's shared
    info/exclude, which every worktree reads, under one marker line. Each name gets "/name", at the top of a checkout
    and in the team's directory when that is below the top. A file's name also gets "!/name/", which keeps a real
    directory of that name visible, unless info/exclude or the owner's global ignore file already hides such a
    directory. A name is left out when any worktree has a symlink or a file with content there, or when the owner's
    own line already settles it. Nothing in the file is changed or repeated. -> the file when this call wrote to it,
    None when nothing was missing or root is in no work tree. Raises OSError when the file cannot be used."""
    try:
        found = repo_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir", "--show-toplevel",
                         "--show-prefix")
    except FileNotFoundError:
        return None                                  # no git on PATH
    if found.returncode:
        return None                                  # no Git repository, or no work tree
    parts = os.fsdecode(found.stdout).split("\n")
    if len(parts) != 4:
        raise OSError(f"Git's paths for {root} could not be read")
    common, prefix = parts[0], parts[2]             # --show-toplevel is there to fail outside a work tree
    path = pathlib.Path(common, "info", "exclude")
    if path.is_symlink():                            # it may point at a tracked file, such as .gitignore
        raise OSError(f"{path} is a symbolic link, and Factory does not write through one")
    listed = repo_git(root, "worktree", "list", "--porcelain", "-z")
    if listed.returncode:
        raise OSError(os.fsdecode(listed.stderr).strip() or f"git worktree list exit {listed.returncode}")
    tops = [os.fsdecode(entry.split(b"\0")[0].removeprefix(b"worktree "))
            for entry in listed.stdout.split(b"\0\0") if entry.startswith(b"worktree ")]

    def own(name):
        """Whether a worktree has something of the project's own there: the file is shared, so one is enough. An empty
        file or a device is a mount point, and a directory is kept visible by the second line."""
        for top in tops:
            try:
                info = os.lstat(os.path.join(top, name))
            except OSError:
                continue
            if not (stat.S_ISDIR(info.st_mode) or stat.S_ISCHR(info.st_mode)
                    or stat.S_ISREG(info.st_mode) and not info.st_size):
                return True
        return False

    entries = []                                     # (the line, a path inside a directory of that name)
    for base in dict.fromkeys(("", prefix)):         # worktree members start at the top, the others in the team's directory
        for name in SANDBOX_MOUNTS:
            if not own(base + name):
                line = os.fsencode("/" + re.sub(r"([\\*?\[])", r"\\\1", base) + name)
                entries.append((line, None if name.endswith("/") else base + name + "/factory-probe"))

    def missing(text):
        have = set(text.splitlines())                # an entry is settled by its own line or the owner's "!" of it
        return have, [(line, probe) for line, probe in entries
                      if not have & {line, line[1:], b"!" + line, b"!" + line[1:]}]

    try:
        todo = missing(path.read_bytes())[1]
    except FileNotFoundError:
        todo = entries
        path.parent.mkdir(exist_ok=True)
    if not todo:
        return None                                  # the usual rerun: read only, so a read-only .git is fine
    with tempfile.TemporaryDirectory() as empty:     # an empty work tree: the answer never depends on the checkout's files
        asked = repo_git(empty, "--git-dir", common, "--work-tree", empty, "check-ignore", "--no-index", "-z", "--stdin",
                         stdin=b"".join(os.fsencode(probe) + b"\0" for _, probe in todo if probe))
    if asked.returncode not in (0, 1):
        raise OSError(os.fsdecode(asked.stderr).strip() or f"git check-ignore exit {asked.returncode}")
    ignored = set(os.fsdecode(asked.stdout).split("\0"))  # directories info/exclude or the global ignore file hides
    with open(path, "a+b") as file:
        fcntl.flock(file, fcntl.LOCK_EX)             # two ups at once, in two hc cores, still write one block
        file.seek(0)
        old = file.read()
        have, todo = missing(old)
        add = [] if not todo or EXCLUDE_MARK.encode() in have else [EXCLUDE_MARK.encode()]
        for line, probe in todo:
            add += [line] if probe is None or probe in ignored else [line, b"!" + line + b"/"]
        if not add:
            return None
        file.write((b"" if not old or old.endswith(b"\n") else b"\n") + b"".join(line + b"\n" for line in add))
    return path
```

`fcntl`, `os`, `pathlib`, `re`, `stat` and `tempfile` are already imported.

### 3. `_up`, just before `unsaved = _settle_current_launches(cfg, state, hc, team, log)`

```python
    try:
        if excluded := exclude_sandbox_mounts(cfg.root):
            print(f"excluded Claude Code's sandbox mount points from git status in {excluded}")
    except (OSError, subprocess.SubprocessError) as error:
        print(f"warning: could not exclude Claude Code's sandbox mount points from git status ({error}); they may"
              " show as untracked files: never stage or delete them", file=sys.stderr)
```

This is after the preflight (`checked`) and after `update_team`, so a refused `up` leaves Git's files alone. It is before the `if not plans: return`, so it also runs when every member is already running.

### 4. `skill/references/leading.md` line 95

After "…do not delete one while a sandboxed command may be running." and before "While the lock exists…", add this sentence on the same line:

> `up` lists them in the repository's `.git/info/exclude`, which every worktree reads, so `git status` leaves them out and `git status --ignored` shows them. A name is left off that list when any worktree has a real file or symlink there, so its mount point still shows in the other worktrees. A real file created with one of these names after `up` is hidden until `git add -f`.

The rest of the line stays, "never stage them, and do not delete one" included. The members' briefs stay as they are.

### 5. `specs/projects/factory/functional_spec.md`, the `up` row (line 82)

After the sentence that ends "…and sends its brief once it is ready (§6)." add: "In a Git work tree it also lists Claude Code's sandbox mount points once in the shared `info/exclude` (#306); if that fails it warns and carries on."

### 6. Tests, in `tests/test_factory.py`

All need Git: `@unittest.skipUnless(GIT, "git is not installed")`. Use `e2e.git` as `WorktreeTests` does.

**Every one of these tests must hide the developer's own Git settings**, or a global ignore file on the machine changes which `!/name/` lines are written. `repo_git` drops `GIT_*` variables, so set the home instead: `patch.dict(os.environ, {"HOME": str(env.home), "XDG_CONFIG_HOME": str(env.home / ".config")})`.

In `TeamCommandTests` (it runs `up` in-process with `self.cmd(self.operator, "up", "lead-dev")`; `self.root` is not a repository until the test runs `git init` there):

- `test_up_excludes_sandbox_mount_points_once` (the QA row). `git init` in `self.root`; write `.git/info/exclude` as `b"cache.txt"` with no final newline; make an empty file for every name in `SANDBOX_MOUNTS` that does not end in `/`. Run `up lead-dev`: exit 0; stdout has "excluded Claude Code's sandbox mount points" once; the file is exactly `b"cache.txt\n"`, the marker line, then for each name `/name` and, for a file's name, `!/name/` (47 lines); `git status --porcelain=v1 --untracked-files=all` names none of the mount points. Run `up lead-dev` again: exit 0, the file's bytes and `st_mtime_ns` are unchanged, and the output does not mention the mount points.
- `test_up_warns_when_the_exclude_cannot_be_written`. `git init`; replace `.git/info/exclude` with a directory. `up lead-dev` exits 0, starts the member, and stderr has "warning: could not exclude Claude Code's sandbox mount points". A directory is used because a `chmod` does not stop root.

In a new class `SandboxExcludeTests`, after `WorktreeTests`, calling `factory.exclude_sandbox_mounts` directly on `Env(git=True)`, with the home patched in `setUp`:

- `test_one_block_covers_a_worktree_and_keeps_real_paths`. Commit a tracked `.vscode/settings.json`. Add a linked worktree. Make the empty files in both checkouts, except `.vscode`, which is tracked there. One call on the main checkout. Then: both checkouts hide the mount points; a change to `.vscode/settings.json` shows as modified; a new `.vscode/new.json` shows as untracked; in the worktree, a real directory `.claude/commands/` with a file shows; `sub/.bashrc` shows.
- `test_a_team_below_the_top_is_covered_in_a_linked_worktree`. Call with `e.repo / "sub"` as the root (the fixture has `sub`; commit a file in it first so the worktree has it). Make the empty files in `sub/` of the main checkout, and at the top and in `sub/` of a linked worktree. After the call both checkouts show none of them, the file has both `/.bashrc` and `/sub/.bashrc`, and `sub/deeper/.bashrc` still shows.
- `test_owner_rules_are_not_undone`, one sub-test each, with a fresh repository:
  - the file has `/.vscode/` and the checkout an untracked `.vscode/private.json`: after the call the file has `/.vscode` and no `!/.vscode/`, and `git status` still shows nothing under `.vscode`;
  - the file has `!/.vscode/` and the checkout an untracked `.vscode/x.json`: after the call `.vscode/x.json` still shows, `/.vscode` comes before the last `!/.vscode/`, and an empty file `.vscode` in place of the directory is hidden;
  - the home's `.config/git/ignore` has `.idea/` and the checkout an untracked `.idea/workspace.xml`: after the call it is still hidden, and the file has `/.idea` and no `!/.idea/`;
  - the file has `!/.mcp.json` and `.bashrc`: after the call it has no `/.mcp.json`, no `/.bashrc` and no `!/.bashrc/`.
- `test_missing_entries_join_the_block_and_owner_edits_stay`. After a first call, rewrite the file without `/.zshrc` and `!/.zshrc/`, without `!/.vscode/`, and with a line of the owner's at the end. The call returns the path; the marker is there once; `/.zshrc` and `!/.zshrc/` are the last two lines; `!/.vscode/` is not added again; every earlier byte is kept; a second call returns `None`.
- `test_a_symlinked_exclude_is_left_alone`, two sub-tests. (1) `.gitignore` holds `b"factory.toml\n"` and `.git/info/exclude` is a symlink to it: the call raises `OSError`, `.gitignore` has the same bytes, and the exclude path is still a symlink. (2) After a first call on a normal repository, move the exclude file aside and link to it, so the target already has every line: the call still raises `OSError` and the target's bytes are unchanged.
- `test_the_projects_own_symlinks_and_files_stay_visible`. The checkout has `.vscode` as a symlink to a directory outside the repository, `.claude` as a symlink to a directory that holds `commands/`, `.mcp.json` with content, and an empty `.bashrc`. The call returns the path, so neither link stopped it. `git status` shows `.vscode`, `.claude` and `.mcp.json` and does not show `.bashrc`. The file has `/.bashrc` and has neither `/.vscode` nor `/.mcp.json`. Remove the `.vscode` link: the next call appends `/.vscode` and `!/.vscode/` with no second marker.
- `test_a_real_file_in_any_worktree_keeps_the_name_off_the_list`, two sub-tests, each with a linked worktree. (1) The main checkout has an empty `.mcp.json`; the member worktree has `.mcp.json` with content, `.vscode` as a symlink and an empty `.bashrc`. Call on the main checkout: the file has `/.bashrc` and neither `/.mcp.json` nor `/.vscode`; the member's `git status` shows `.mcp.json` and `.vscode` and not `.bashrc`; the main checkout's empty `.mcp.json` still shows, which is the stated limit. (2) The reverse: the main checkout has `.mcp.json` with content and the member an empty one. Call on the member worktree: no `/.mcp.json` line, and both checkouts show `.mcp.json`.
- `test_no_repository_and_no_git_do_nothing`. A plain directory returns `None` and gains no file. With `PATH` patched to an empty directory the call returns `None`.

In `SkillTextTests`:

- `test_leading_names_the_sandbox_exclude`. One line of `leading.md` holds "`.git/info/exclude`", "which every worktree reads", "its mount point still shows in the other worktrees", "hidden until `git add -f`" and "never stage them, and do not delete one".

### 7. `tests/qa.toml`, right after QA-083

```toml
[[check]]
id = "QA-084"
rule = "After up, Claude Code's sandbox mount points are listed once in the repository's shared info/exclude, git status leaves them out, and a second up changes nothing."
source = "#306"
by = "unit"
test = "TeamCommandTests.test_up_excludes_sandbox_mount_points_once"
```

QA-084 is unused: the highest ID is QA-083. It is a unit row and it gates.

## Changes from e18cfbd

- **Team below the repository's top** (@reviewer 1, @operator 1): each name is also written under the prefix. The unprefixed lines stay, because worktree members start at the top of their worktree (`plan()` gives `cfg.worktree_dir / <branch>` as their directory).
- **Symlink** (@lead-dev, @reviewer 2, @operator 2): refused before the write.
- **Owner rules** (@reviewer 3, @lead-dev's reverse order, @operator 3): entries are units, the owner's exact line settles a name, and `!/name/` is written only when Git does not already ignore that directory. See "Why Factory asks Git".
- `sandbox_exclude_lines()` is gone: the lines now depend on the repository, so they are built inside `exclude_sandbox_mounts`.

## Changes from b99c69f

- **A symlinked entry or parent no longer stops the update** (@lead-dev, @reviewer, @operator 1). Git is asked in an empty work tree, so no path in the checkout can make the question fail. This replaces "probe each path on its own": one call, and nothing to skip.
- **The `info/exclude` symlink check is first** (@operator 2), before the file is read, so it always warns.
- **The project's own symlink or file is not an entry** (@reviewer, @operator 3). A directory is still an entry: see "Why a directory is not skipped".

## Changes from 839df7b

- **Every worktree is checked** (@reviewer, @operator). `own` looks at the path in each worktree that `git worktree list` names, and one real file or symlink anywhere keeps the name off the shared list. `leading.md` states the two limits.

## Rejected

- **Excluding all of `.claude/`.** It would hide a project's own untracked `.claude` files.
- **Unanchored names.** They would match in every subdirectory and hide a nested project's files.
- **`/name` alone, with no `!/name/`.** New files in a project's tracked `.vscode/` or `.claude/commands/` would be hidden and `git add` would refuse them.
- **`!/name/` always.** It shows directories the owner ignores, as above.
- **Asking Git in the checkout, one path at a time.** A symlink or a submodule at the path makes `check-ignore` exit 128 there. One call per path is up to 46 Git processes on the first `up`, and a failed one would still leave that name's second line undecided. The empty work tree needs one call and cannot fail on the checkout's files.
- **Skipping a name whose path is a real directory.** See "Why a directory is not skipped".
- **Our block first in the file, owner lines after it** (@lead-dev). It needs a rewrite of the owner's file, and it does not help with the global ignore file.
- **A begin and an end marker, with the block replaced on each run.** It rewrites the owner's file and needs a rule for a block whose end marker is gone.
- **A temp file and `os.replace`.** It needs to create files in `.git/info`, which a sandbox may forbid while it allows the append.
- **Writing only when the team has a Claude Code member.** The operator's session makes the files too.
- **Writing `.gitignore`.** The issue rules it out.

## Steps

1. Create `peter/306-sandbox-exclude` from `0d4eca9` and cherry-pick this plan's commits.
2. Add the tests from section 6. They fail: `factory` has no `exclude_sandbox_mounts`, and `up` writes nothing.
3. Add sections 1, 2 and 3. The code tests pass.
4. Make the text changes from sections 4 and 5. The `SkillTextTests` test passes.
5. Add the row from section 7.
6. Run `python3 tests/test_factory.py`, `FACTORY_TEST_HC=real python3 tests/test_factory.py` and `python3 tests/qa.py run --fake`. The fake gate passes with one more row than at the base (38 at `c215e2c`, as @reviewer reported for #295).
7. `git diff --stat 0d4eca9` names only this plan, `skill/scripts/factory.py`, `skill/references/leading.md`, `specs/projects/factory/functional_spec.md`, `tests/qa.toml` and `tests/test_factory.py`.

## What I checked

I applied sections 1, 2 and 3 to a scratch clone at `5db8dfe` (master `0d4eca9` plus my plan commits) and ran, with Git 2.56.1:

- The full fake-`hc` unit suite on the final function, with the two `TeamCommandTests` tests of section 6 added and the home patched as that section says: 805 tests pass, 29 skipped. The 803 existing tests needed no change, the new stdout line included.
- A script against real repositories, with the home pointed at an empty directory:
  - the first call writes 1 marker and 47 lines after an existing line with no final newline, and a rerun leaves bytes and mtime unchanged;
  - a linked worktree is covered by the one write; a tracked `.vscode/settings.json` shows as modified and a new file beside it as untracked; a real `.claude/commands/` stays visible;
  - an existing `/.vscode/`: no `!/.vscode/` is written and `.vscode/private.json` stays hidden;
  - an existing `!/.vscode/`: `.vscode/x.json` stays visible, and an empty file `.vscode` is hidden;
  - `.idea/` in the global ignore file: `.idea/workspace.xml` stays hidden and no `!/.idea/` is written;
  - an owner's `!/.mcp.json` and `.bashrc`: neither name gets a line;
  - a team in `app [1]/` with a linked worktree: 94 lines, the prefix written as `/app \[1]/`, the mount points hidden at the worktree's top and in `app [1]/` of both checkouts, `app [1]/deeper/.bashrc` visible;
  - removed entries are appended again with one marker, and a removed `!/.vscode/` is not;
  - a symlink to `.gitignore` is refused and `.gitignore` keeps its bytes; a link whose target has every line is refused too;
  - with `.vscode` and `.claude` as symlinks, `.mcp.json` with content and empty `.bashrc` and `.idea` files: the call writes, both links and `.mcp.json` stay in `git status`, the two empty files are hidden, and after the `.vscode` link is removed the next call appends its two lines;
  - a submodule at `.claude/skills` does not stop the call;
  - a member worktree with a real `.mcp.json` and a `.vscode` symlink, the main checkout without: neither name gets a line and both stay in the member's `git status`; the reverse order gives the same; a registered worktree whose directory is gone does not stop the call; with a team in `app/`, a real `app/.mcp.json` in a worktree keeps `/app/.mcp.json` off the list while `/.mcp.json` is still written;
  - a `.gitignore` rule `.vscode/` still hides the directory after our `!/.vscode/` is written;
  - a missing `info` directory is created; a plain directory, a bare repository and a `PATH` without `git` return `None`; an exclude path that is a directory raises `IsADirectoryError`;
  - 48 calls from 12 processes at once leave one marker and no repeated line.
- The block against the real mount points (checked on the first draft's lines, which are the same when no owner rule applies): passed as `core.excludesFile`, they take `git status --porcelain --untracked-files=all` in my worktree from 22 untracked entries to none, and the main checkout from 12 to none. Inside the sandbox these are character devices, and they are hidden too.
- `.git/info/exclude` of the main checkout is writable from my sandboxed session (`test -w`). I did not write to it.

## Risks and open points

- **@operator's word on "Why a directory is not skipped".** The plan departs from the literal third-round rule 3 for the reason given there.
- **Lines under a symlinked `.claude`** are still written. Git never looks beyond the link, so they match nothing in that checkout and are harmless.
- **A rule the owner adds later.** If the owner starts to ignore `.vscode/` globally after the block is written, our `!/.vscode/` still shows that directory. The owner deletes that one line; Factory does not add it again.
- **Owner rules with wildcards that un-ignore a file's name** (for example `!.v*` in `info/exclude`) are not detected, and `/name` is written after them. Only the four exact forms are checked.
- **A real file created after `up`.** A project that creates its first `.mcp.json` or `.claude/settings.json` after the lines are written does not see it in `git status`, and `git add` refuses it until `-f`, naming the ignore rule. Tracked files are not affected. `leading.md` says so.
- **A skipped name.** When one worktree has a real file or symlink at a name, that name's mount point still shows in the other worktrees. The shared file cannot tell the worktrees apart. `leading.md` says so.
- **A directory created later where Git ignored one at the first `up`** stays ignored, as the owner's rule says.
- **The list follows Claude Code's version.** A new mount point shows as untracked until its name is added to `SANDBOX_MOUNTS`; the next `up` then appends it.
- **An operator whose sandbox makes `.git` read-only** gets the warning on each `up` until one run can write the block. Reruns after that only read.
- **Not run:** the real-`hc` unit suite, `qa.py run --fake` (my sandbox cannot write its results folder) and any real-agent run. The first two are step 6; the third is out of scope for this ticket.
