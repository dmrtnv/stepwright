# Pipeline sandbox

Each pipeline step runs in a Docker Sandboxes (`sbx`) microVM: own kernel, own Docker, no secrets, egress
deny-by-default. This folder holds the template and the gate that proves it; the runner's sbx code is `../backend.py`.

- `Dockerfile` + `build-template.sh`:
  - template = `docker/sandbox-templates:claude-code-docker` (pinned digest) + host Node + host Claude Code or the
    given version (`build-template.sh [<x.y.z>]`);
  - `docker image save` → `sbx template load`.
  - The runner calls it (`config.json` `"template"`, `pipeline template build`); `pipeline template prune` removes
    old ones.
- `gate.py`: tests 1–9 (9: the runner's real stage argv + `--resume`); imports `../backend.py`.

## Run order
```
# root: docker-sbx from Docker's apt repo (docs.docker.com/ai/sandboxes/install), you in the kvm group (log out/in)
../sbx-host/install-sbx.sh                     # sbx policy init deny-all, telemetry and SSH agent forwarding off, sbx.service
sbx login                                      # Docker account (browser)
pipeline template build                        # the target template (config.json "template"); auto mode rebuilds on host upgrades itself
./gate.py --repo <checkout>                    # from a terminal; asks for one in-sandbox /login if needed
./gate.py --repo <checkout> --full             # + a real /plan-harden run (≤ $5)
```

## Egress model
- Global policy `deny-all`. The claude kit adds its own per-sandbox allows; everything outside
  `anthropic.com`/`claude.ai`/`claude.com` is denied per sandbox right after `sbx create`.
- Setup phase (runner's commands): per-sandbox allow of `setupEgress` from `pipeline.json`, removed before any
  agent stage (`sbx policy rm network --sandbox <name> --resource <host>`; takes effect live).
- Download cache: a new sandbox gets the box's cache for its repo once, right after its egress is locked
  (docs/how-it-works.md "Download cache"): by `sbx cp`, or on the stdin of `sbx exec -i` with the repo's `cache`
  key. Never a mount: no host folder stays visible in the VM and no new network path opens. `sbx cp` moved 790 MB
  in 3 s (sbx 0.55.0).

## Known sbx facts

From the docs and issues (2026-09-29, sbx 0.46.0):

- `sbx exec` passes the exit code; a missing sandbox also exits 1 ⇒ check `sbx ls` first. No detached exec.
- `sbx cp` needs absolute sandbox paths. `sbx rm` needs `--force` non-interactively.
- `--clone` exposes the source repo read-only at `/run/sandbox/source` ⇒ clone from the runner's clean clone only.
- Claude subscription: `/login` inside the sandbox, token held host-side (docs); in-sandbox OAuth flaky (sbx #626).
  The login lasts about four weeks (at most 30 days from the sign-in) ⇒ `pipeline login` signs in again through one
  VM.
- sbx's daemon auto-stops a VM 30 s after its last exec session disconnects (`daemon.log` "auto-stopped runtime
  after last session disconnected", 0.46.0, 2026-09-30).
- Killing `sbx exec` does not kill the VM process (until that auto-stop) ⇒ the runner `sbx stop`s its VMs after each stage and at exit, and a
  run that finds a VM running which it did not start (a dead run's: OOM, `kill -9`) stops it before resuming.
- Verified by gate 2026-09-30 (sbx 0.46.0): base must be `claude-code-docker` (label `start-docker=true`), else no
  dockerd; `sbx policy rm` needs `--force` without a TTY; rule changes apply live; a per-sandbox deny beats a kit allow.
- The proxy accepts every TCP connect and then drops denied ones ⇒ test reachability by protocol reply, not connect.
- sbx 0.51.0 (`sbx create --help` and a failed run, 2026-11-04): `create` mounts a shared skills store read-only over
  the agent's `~/.claude/skills` by default (`--skills readonly`, or the `skills.defaultMode` setting), so removing
  that dir fails with "Device or resource busy". The runner passes `--skills off` because it builds that dir itself.
- sbx 0.56.0: a VM refuses to start when a host folder mounted into it is gone.
- sbx 0.56.0: an `sbx exec -i` command that stops reading stdin early makes `sbx exec` exit 125 ("connection reset
  by peer") ⇒ the runner drains what a cache command leaves unread.
- sbx 0.57.0 retired the `SBX_NO_TELEMETRY` variable: a client that sees it exits 1 ("no longer supported") until
  the setting is saved ⇒ `install-sbx.sh` runs `sbx settings set telemetry.disabled true` and nothing sets the
  variable. The daemon reads the setting when it starts.
- sbx 0.57.0: a network pattern takes only `*` and `**` as wildcards. `sbx policy allow network` rejects the whole
  host list when one pattern holds `?` ("invalid network pattern") ⇒ name each host in `setupEgress`.
- After a docker-sbx upgrade the old daemon keeps running. A client without a terminal does not replace it
  ("cannot prompt for restart: stdin is not a terminal") and exits 1 ⇒ the runner and `sbx-host` name
  `systemctl --user restart sbx.service` in place of sbx's own advice, `sbx daemon restart`, which starts a daemon
  outside the unit's caps. A call with `--force` printed "restarting (--force)" in the daemon's journal and replaced
  it (seen with 0.56.0, not reproduced).
- Claude login is a global host-side sbx secret; the VM only holds `…proxy-managed` placeholders, and the proxy swaps
  any Anthropic key for yours. A refused login clears that VM's `~/.claude/.credentials.json` ⇒ `pipeline login`
  copies a placeholder-only file back from the VM it signed in through. Kit writes `settings.json` with
  `bypassPermissions` ⇒ the runner replaces it.
- Docker Hub layers come from `production.cloudfront.docker.com`; the auto-start banner goes to stderr.

Verified by probes (2026-09-30, sbx 0.46.0; the runner relies on each):

- `--clone`: the VM's workspace is its own clone at the source's host path, with the source's git config copied,
  so `origin` is the source's origin (GitHub for the runner's clean clone: unreachable), and every VM start resets
  `remote.origin.url` to it (a `set-url` does not survive a stop; 2026-09-30). The runner adds
  `url./run/sandbox/source.insteadOf <that URL>` to the workspace's `.git/config`, which survives: origin is then the
  clean clone (mounted read-only and live), a host commit is one `git fetch origin` away, and repo tools that ask
  origin (such as `git ls-remote origin`) see the clean clone. The runner's clean clone mirrors GitHub's branches
  and tags, so `origin` in a VM lists the repo's tags. The VM's `~/.gitconfig` carries `safe.directory` and your git
  `user.name`/`user.email`; a repo-local `user.*` in the workspace overrides it for author and committer and
  survives a stop/start (2026-10-01): the runner sets the App's bot there.
- `--clone` also adds the host remote `sandbox-<name>`. Up to sbx 0.51.0 its URL was `git://127.0.0.1:<port>/…`, a
  git-daemon in the VM. sbx 0.54.0 (2026-11-17) writes the URL `/sandbox/<name>`, which names nothing on the host,
  and a `remote.sandbox-<name>.uploadpack` command (`sbx upload-pack <name>`) that serves the VM's clone over the
  daemon socket: a fetch of the bare URL fails with "does not appear to be a git repository". The remote's own
  refspecs fetch every branch into `refs/remotes/` and `refs/sandboxes/` ⇒ the runner fetches the remote by name,
  with one explicit refspec and an empty `--refmap`, which works for both shapes. `sbx stop` removes that remote
  and the next start restores it ⇒ fetch after the VM runs. Git has no fetch-side object size limit
  (`transfer.maxObjectSize` does not exist): the runner caps new objects with `rev-list --disk-usage` after the
  fetch.
- `sbx stop` takes ~0.4 s, an exec auto-starts the VM in ~1.6 s, and `claude -p` works after it (init shows the
  stage model and `auto`, `unifiedWindows` present). No process survives a stop; the disk and dockerd's images do.
- `sbx exec` forwards neither SIGINT nor SIGTERM. `sbx exec <name> -- pkill -INT -x claude` ends a turn in < 1 s
  (result `error_during_execution`).
- `sbx cp` out of a VM copies a symlink as a symlink and a fifo as a fifo; a missing path exits 1 ("not found in
  container") ⇒ copy-out goes to a fresh temp dir and reads regular files only (O_NOFOLLOW, size cap).
- A host Haiku call (`--safe-mode --tools '' --strict-mcp-config --disallowedTools 'mcp__*' --no-session-persistence`,
  ~$0.01, 2 s) emits `rate_limit_event.unifiedWindows`. `--tools ''` alone is not enough (2026-12-22, claude
  2.1.355): it removes the built-in tools only, `ToolSearch` among them, so every MCP tool's definition loads
  upfront. On a host with 6 MCP servers and 187 tools the request passed 200,000 tokens: the call failed with
  `prompt_too_long`, exit 1 and an empty stderr, and gave no `rate_limit_event`.
- The App token (repo-scoped) reads rules, PRs (`mergeable`), reviews and comments, GraphQL, check runs and job
  logs (a redirect fetched without the token): `pipeline prove-app`. The writes (draft PR, comment, ready flip,
  review request) are exercised by `pipeline prove-gate`.
