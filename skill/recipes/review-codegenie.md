# Review: codegenie

Choose codegenie for an additional review of committed changes. Fast remains the reviewer's full own review; another review CLI can fill the same optional section.

## Needs

The person installs the public [codegenie CLI](https://github.com/0xPolygon/codegenie), connects a supported model provider and chooses its model using that project's setup instructions. It needs Git and committed work. Nothing installs or upgrades itself.

## Check

`codegenie --help`

**Network in a sandbox**

Confirm the owner allows the selected provider, network access and cost. Start the review inside the sandbox. If it reports `ENETUNREACH`, check the error and the runtime used by codegenie. When the sandbox supplies an authorized proxy and that Node version supports it, prefix the same review command with `NODE_USE_ENV_PROXY=1` to use the existing proxy. Node added the variable in 22.21.0 and 24.0.0. [Node CLI reference](https://nodejs.org/api/cli.html#node_use_env_proxy1)

Check what the first run completed before retrying. Keep the review limits, network policy and login details intact, and leave proxy addresses and credentials out of reports. If the retry fails, report the provider, versions and error. Request a one-command sandbox exception only when the owner and harness allow it.

## FACTORY.md section

```markdown
## Review

Reviews start in the fast lane. Deep lane: @reviewer runs codegenie at pull-request readiness on the committed head against its base.
Learn it with `codegenie review --help`; check it with `codegenie --help`.
Run `codegenie review --no-progress --base <base sha> --head <head sha>`.
Its report is input, not the verdict: verify findings, cover anything skipped, and name the lane and tool coverage in the verdict. A run can take up to 30 minutes. Never pass `--post-github-comments` or anything else that publishes.
In a shared checkout, review uncommitted work in the fast lane first; the operator commits before deep review. Do not make a developer commit just to satisfy the tool.
```

## Tested with

2026-11-18: codegenie v0.7.0 (`6210282503f36faef3a9fecd28f88b38d6d33d25`); committed PR readiness reviews in this repository. The help check does not verify provider access.

In the Linux qa1 run, Claude Code 2.1.332 ran codegenie 0.9.8. A sandboxed run hit `ENETUNREACH`, and a sandboxed run using `NODE_USE_ENV_PROXY=1` completed with the configured Codex provider. The Node version for those runs is unknown. A sandboxed worktree commit also failed on read-only Git metadata. [qa1 report](https://github.com/pkieltyka/factory/issues/254)

The local reproduction on Linux 7.3.5 used a disposable worktree with read-only sandbox mounts and Node 26.13.1 with a loopback proxy. The worktree commit failed and kept the change staged. Node reached the fixture only with the flag. This check covered Git and Node. Other platforms and a fresh authenticated codegenie run remain untested. Upstream reports are pending.
