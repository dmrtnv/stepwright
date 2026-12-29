# Changelog

What changed for you in each release, newest first. Each release says whether to rerun `sandbox/gate.py`
([INSTALL.md](INSTALL.md#update)). Detail lives in [README.md](README.md), [INSTALL.md](INSTALL.md) and
[docs/how-it-works.md](docs/how-it-works.md). Versions follow SemVer from v1.0.0.

## Unreleased

## v0.23 - 2026-12-29

**Rerun the gate:** yes (the stage, fallback and subagent models changed).

### Changed

- The models move up one release. Every stage and the deferred sweep run on Opus 5.6 (`claude-opus-5-6`), was
  Opus 5.5. The fallback on overload and the subagents run on Sonnet 5.6 (`claude-sonnet-5-6`), was Sonnet 5.5.
  The usage probe, doctor's `usage probe` line and the VM's Haiku run on Haiku 5.5 (`claude-haiku-5-5`), was
  Haiku 4.5. Efforts and the hour and dollar caps are unchanged.
  - This release needs Claude Code 2.1.354 or later on the host and in the VM template. With a pinned template,
    raise `template.claude` in `config.json` to 2.1.354 or later, then run `pipeline template build`, before
    the gate.

### Added

- `pipeline status -v` and `pipeline doctor` show when the Claude login ends, as `claude login: ends 2027-01-23
  (26 days)`. Each stage start reads the date in the step's VM. Tick sends one high-priority ping when 5 days or
  fewer remain, so you can sign in again before stages stop. Doctor shows the line as PASS while the date is ahead
  and as SKIP while it is unknown, so `pipeline update` still exits 0.
  [docs/troubleshooting.md](docs/troubleshooting.md#claude-login) has what each form means and how to sign in again.
- `pipeline login [<vm>]` replaces the hand steps after "Claude login ended". Run it in a terminal. It probes the
  login in a sandbox and, when refused, opens `claude` there for `/login`. It stores the end date, copies the
  placeholder credentials file into each other VM the refusal cleared, and requeues every step paused on the login.
  A held feature stays held. It exits 1 when a paused step could not be repaired, even though the login works. It
  names that step and the `pipeline login <vm>` that repairs it. A feature folder named `login` is now skipped, like
  every other command name: rename it.

### Fixed

- A stage whose Claude login had ended was retried once, then paused as `plan crash: success: Failed to
  authenticate…`. It now pauses at once as `Claude login ended`, with one ping. `pipeline status -v` shows its
  `fix:` line, `fix: pipeline login`. [docs/troubleshooting.md](docs/troubleshooting.md) also keeps the hand steps,
  and how to copy the login to another VM it cleared.

## v0.22 - 2026-12-22

**Rerun the gate:** no (only host calls changed: the usage probe and doctor).

### Added

- `pipeline doctor` has a `usage probe` line. It makes the usage gate's own Haiku call (about $0.01 and 2 seconds)
  and shows the usage it read, so a host whose `claude` cannot answer shows up here, not as a feature that never
  starts.
  - Doctor now needs the network for this one line. `pipeline update` ends with doctor, so it makes the call too,
    and offline it exits 1 at that last step.
  - A reached usage limit is a PASS: the probe works.
  - While the kill switch is on, the line is a SKIP and no call is made.

### Fixed

- No stage started on a host whose Claude Code has many MCP servers, such as claude.ai connectors or plugins. Every
  tick logged `usage probe gave no usage (exit 1: )`. The usage probe loaded every MCP tool's definition, its
  request passed the model's limit, and it gave no usage reading. The probe now loads no MCP server, tool, hook,
  plugin or `CLAUDE.md` of the host, like the deferred sweep's call.
- A usage probe that fails now names its cause in the tick line, in the step's `queued:` reason and in the sweep's
  refusal: `usage probe failed: prompt_too_long: Prompt is too long … (exit 1)`. Before, only stderr was shown, and
  it can be empty.
- `pipeline status` shows the cause as a badge, `[stages queue: usage probe failed: …]`, while a feature is queued
  and the usage reading is stale or missing. `pipeline status -v` has a `usage probe:` line with the cause and its
  age. Before, the status showed only `(stale)`.

## v0.21.2 - 2026-12-17

**Rerun the gate:** no (only a test changed).

### Fixed

- `sandbox/gate.py --repo` on a stepwright checkout no longer fails its `checkFast test` check. The gate clones the
  repo under `~/.cache/pipeline/gate/`, and one test failed in any checkout below `~/.cache/pipeline`. The runner
  itself does not change.

## v0.21.1 - 2026-12-17

**Rerun the gate:** yes (docker-sbx 0.57.0 changed how telemetry is turned off, and the runner's sbx calls with it).

### Fixed

- The pipeline works with docker-sbx 0.57.0 and newer. That release retired the `SBX_NO_TELEMETRY` variable, and an
  sbx that sees it exits 1, so every sbx call of the runner and of `sbx-host` failed: `pipeline status` showed
  `[template ?]` and no stage could start. Nothing sets the variable now. Telemetry stays off through the saved sbx
  setting `telemetry.disabled`, which `sbx-host/install-sbx.sh` sets.
- Do this once on a box you installed before this release, before or after `pipeline update`, when
  `pipeline status` shows no running stage and no other VM runs. Each restart ends every VM.
  1. Delete the line `Environment=SBX_NO_TELEMETRY=1` from `~/.config/systemd/user/sbx.service`. `pipeline init`
     keeps a unit you already have, so it does not do this for you. Remove the variable from your shell profile
     too, if you set it there.
  2. Run `systemctl --user daemon-reload`.
  3. Run these as one line, so that no sbx call runs while the daemon is down:
     `systemctl --user restart sbx.service && sbx settings set telemetry.disabled true && systemctl --user restart sbx.service`
  4. Check: `sbx settings get telemetry.disabled` prints `true`, and `pipeline template` prints a `target:` line
     without `?`.

  Do not run `sbx daemon restart`, although sbx's own messages suggest it. It starts a daemon outside `sbx.service`
  and its memory and CPU caps.
- After a docker-sbx upgrade the old daemon keeps running, and an sbx call without a terminal fails until the
  daemon is replaced. `pipeline` and `sbx-host` now say so in one line: "docker-sbx was upgraded and the daemon is
  older than the client. When no VM runs: systemctl --user restart sbx.service". Before, they showed sbx's own
  text, which suggests `sbx daemon restart`.

## v0.21 - 2026-12-16

**Rerun the gate:** no (no stage kit or `STAGES` change).

### Added

- An optional `cache` key in `.claude/pipeline.json`, `{"<file name>": "<command>"}`. Each named file of the box's
  download cache goes to its command's stdin once, when a sandbox is created, through `sbx exec -i`. Nothing is
  copied onto the sandbox's disk, and setup gets no `PIPELINE_CACHE`. Each command is in the setup log. Update
  before you add it to a repo: an older pipeline refuses the key. Without the key the cache is copied as before.

### Changed

- The note for a download cache that did not arrive now reads `the download cache was not handed to <vm>, setup
  downloads instead: …`, with or without the key.

## v0.20 - 2026-12-11

**Rerun the gate:** no (no stage kit or `STAGES` change).

### Added

- `sbx-host status` has a writes line after the peaks line: per VM kind, the VM count, p95, max and total of what
  each VM wrote to disk over 30 days, summed over its sampled runs, or `none yet`. Each `peaks.jsonl` line gains
  `written_mib` (the VM process's `write_bytes`, an upper bound) and `started` when they can be read.
- `sbx-host status` warns in yellow when `sbx ls` lists a running VM and no VM process is found:
  `blind: no VM process found, yet sbx lists N running: peaks and writes are not recorded`. The exit code is
  unchanged.
- A pipeline run prints what each VM run wrote to disk, after each stage, gate run, clean rebase and setup:
  `disk <vm> <label>: N MB written`, or `not read`. The VM stops after each of these, so each line covers one VM run.
  A setup runs inside the next VM run, so only the line right after a `setup` line holds that setup too: subtract
  the setup line from that one line. Every other line is that run's own writes.

### Fixed

- `sbx-host` finds the VM processes again under sbx's new name, `docker-docklet`, and the old one. `shims n/n` in
  `sbx-host status` and `pipeline status -v` counts them, and the peak samples fill again. A process that only
  mentions the name in its arguments, such as a shell running `grep`, no longer counts as a VM.
- One unreadable line in `peaks.jsonl` no longer wipes the whole file at the next sample,
  and a line that is not a JSON object no longer crashes `sbx-host status`. Such a line is skipped and dropped alone.

## v0.19 - 2026-12-09

**Rerun the gate:** no (no stage kit or `STAGES` change).

### Added

- The run's output has one line per setup with the bytes it moved, `traffic <vm> setup: <n> MB down, <n> MB up`,
  read from the VM's own network counter before and after the setup commands. `not read` when the VM did not answer.
- A new sandbox gets a copy of the box's download cache for its repo before setup, when the box keeps one in
  `~/.cache/pipeline/repos/<owner>/<repo>/current/`. Setup commands see the copy in `PIPELINE_CACHE`. One measured
  pnpm setup went from 617 MB to 29 MB. Nothing changes without the folder
  ([Download cache](docs/how-it-works.md#download-cache), [INSTALL step 8.3](INSTALL.md#83-reuse-downloads-in-new-sandboxes-optional)).

## v0.18 - 2026-12-05

**Rerun the gate:** no (no stage kit or `STAGES` change).

### Changed

- A clone refresh or push that git cannot get through to GitHub (a connection reset, an RPC failure, a 5xx) is
  tried again at once, 2 s and 8 s apart. If it heals, nothing is recorded and nobody is pinged; the run log gets one
  line per retry. In a stage, what still fails is `ready`, "retrying (1/3) after: asking GitHub failed: …" with a
  low ping, instead of `paused` with a high one. At run start, a step that polls its PR counts it toward its 45-minute
  GitHub clock. The nightly sweep shows it as "skipped, GitHub not answering".
- A clone, fetch or push killed by its timeout takes the same "GitHub not answering" path, instead of a traceback or
  "paused: runner error". A first clone killed this way, or interrupted (Ctrl+C, SIGTERM), leaves no partial clone
  behind, so the next run clones afresh.
- The push uses the 600-second timeout of every git command that reaches GitHub, instead of 300 seconds.
- A hook's `remote: Failed to connect to …` line on a push is a refusal ("paused: push refused"), not GitHub being
  down.
- A failed fetch's message names `git fetch`, and an unreachable push names `git push`. The retry line, the
  status line and the ping end with git's own reason ("Connection reset by peer", "timed out after 600s"); the git
  command is in the step's details.
- A CI job whose failed step shows apt's `E: Failed to fetch <url>  5xx` or an image pull's `unexpected status from
  … request to <url>: 5xx` is rerun like a failed DNS lookup ("CI … not a code failure (network: …): rerun n/2"),
  at most twice per commit, then fixed. A 4xx and a registry on the job's own localhost stay code failures.
- The network words (DNS and fetch failures) count only in the failed step's own output, from its `##[group]Run`
  line; a log without that line is read whole. A DNS word printed by an earlier step no longer turns a real failure
  in a later step into a rerun: the fixer gets it.
- The installation-token request is sent again when GitHub's answer is lost or is a 5xx, 2 s and 8 s apart, like a
  GET. If it heals, nothing is recorded and nobody is pinged. Every other POST and every PATCH is still sent once.
- A phone ping that gets no answer from ntfy (a failed lookup, a dropped connection) is sent again, 2 s and 8 s
  apart; a lost answer can make it arrive twice. An ntfy HTTP status is not retried. A ping that still fails is
  logged as `ntfy failed`, and never turns a pause into "paused: runner error".
- `pipeline prove-gate` fails a probe that GitHub should refuse when GitHub gives no answer (a 5xx, a lost
  connection): "FAIL … GitHub did not answer … run prove-gate again", exit 1. Before, it printed PASS … refused.

## v0.17 - 2026-11-23

**Rerun the gate:** no (only the status text changes).

### Added

- `p` pauses and resumes `pipeline status --watch`. A frame taller than the window ends with
  `… N more lines (make the window taller)`.

### Changed

- `pipeline status --watch` draws on the normal screen, so the mouse selects and copies its text, also in tmux with
  `mouse on`. Earlier output scrolls up first. On quit the last frame stays above the prompt. Lines stop one column
  short of the window's edge. Closing the watch's input ends it.
- An overlong line of `pipeline status` or `pipeline queue` is cut with `…` like the others, instead of wrapping.
- `pipeline status` and `pipeline queue` show every section but BACKLOG as aligned rows: mark, name, step as `n/m`
  (plus `auto`), text, then the command or the PR link. WAITING, HELD and MERGED rows gain the step and the PR link.
  One blank line comes before each section, and the `CI` line sits under `memory`.
- NEEDS YOU splits in three. A green PR shows under REVIEW & MERGE as `PR #N green`. A merged feature's open deferred
  items show under DEFERRED as `n open item(s) → /deferred-sweep <name>`. `plan asks 2` reads
  `plan asks 2 questions`.
- HELD rows read `after X` or `by you → pipeline start <name>`, in merge order, instead of `after X: a → b` chains.
- A row too wide for the window drops its URL first, then puts its command on its own line, whole, then cuts the
  text.
- The `memory` line fits 80 columns: `VMs used/soft cap · reserved total/budget · host free N GiB`. Over the budget
  it reads `reserved 31.2 > 26.5`, below the floor `host free 9.9 < 10 GiB`, in yellow. The stages + CI split and the
  floor move to `pipeline status -v`.

## v0.16 - 2026-11-17

**Rerun the gate:** no (no stage kit or `STAGES` change).

### Added

- `pipeline upkeep` runs `pipeline deferred sweep`, `pipeline archive` and `pipeline gc` in that order. Each stage
  ends ok, skipped or failed, and none stops the next. It sends one ping per run: high when a stage failed or the
  sweep left items open, default when it only closed or filed items. Under upkeep, archive leaves a feature whose
  newest deferred verdict is under a day old.
- `pipeline init` writes `pipeline-upkeep.service` and `pipeline-upkeep.timer`, which runs upkeep every night at
  04:42. It enables neither: turn the timer on with INSTALL step 8.2. On an existing install, run `pipeline update`,
  then rerun step 8.1's block so the new service gets your `PATH`.
- `pipeline doctor` checks the upkeep service like the tick service. The upkeep timer is a SKIP line naming the
  enable command until you turn it on.

### Changed

- `pipeline status` shows an upkeep badge when the last run had a failed stage, or when it is over 3 days old.
- A feature folder named `upkeep` is skipped like any command name.

## v0.15 - 2026-11-17

**Rerun the gate:** no (no stage kit or `STAGES` change).

### Added

- `pipeline deferred --json --evidence` adds an `evidence_check` to each item: what the default branch shows for its
  evidence, read in the runner's freshly fetched clean clone, and for a handoff its owner step's merge commit and
  files. A repo that cannot be read is named and left out, and the exit is 1.
- `pipeline deferred file <name> <NN.K> <target> --brief <file> --areas <areas> --migration yes|no` files one item
  as the next step brief of a feature or of `follow-ups`, updates the queue row and records the item owned. A
  re-run never files the same item twice.
- `pipeline deferred sweep` settles the open deferred items of every fully merged live feature with nobody present.
  One Claude call per feature with no tools ($5, 10 minutes) judges them, and the runner checks each answer on its
  own evidence: it closes what it can prove done or moot, files survivors as briefs into a parked `follow-ups`, and
  leaves the rest open for `/deferred-sweep`. An item it left open is noted in `.pipeline/sweep.json` and not judged
  again.

### Changed

- `/deferred-sweep` runs no git and no file moves itself: it reads the evidence from `pipeline deferred --evidence`,
  judges by the verdicts now in its `rubric.md`, and files through `pipeline deferred file`. The owned note now
  reads `filed as <path>`. A new step takes the number after the target's highest, never a gap. Its question
  about a live filing names the target and the brief's Goal.

- `pipeline gc` compresses the old logs of merged steps to `NN-<stage>.log.xz`, `NN-gates.log.xz` or
  `NN-setup.log.xz` instead of deleting them, with token-shaped strings replaced by `…`. A log holding a private key
  stays raw and is named in the summary. Plan copies and `.json` files are never deleted.
- `pipeline gc` keeps every sandbox it cannot account for: all of a repo's when its plans folder is missing, and
  those of parked and reserved-name features. It exits 1 when it cannot read one, and stops before any change when
  `sbx ls` fails.

### Fixed

- A step no longer pauses with "fetching … does not appear to be a git repository" on sbx 0.54.0, which serves a
  sandbox's clone through the remote's own command instead of a `git://` URL. The runner now fetches the sandbox
  remote by name. Re-run a step paused this way.

## v0.14 - 2026-11-12

**Rerun the gate:** yes (the stage kit, the result schema and test 9 changed).

### Added

- `pipeline deferred [<name>] [--json]` lists the open deferred items of merged steps, each with its id `NN.K`, PR,
  owner and evidence, and ends with a metrics line over every feature, archived ones included.
- `pipeline deferred close <name> <NN.K> done|moot|wontdo "<why>"` or `… owned <feature> ["<note>"]` records one
  verdict per item in `<name>/.pipeline/deferred.json`.
- `/deferred-sweep [<name>]`, a host skill, re-checks each open deferred item of a finished feature on the default
  branch, files the ones still worth a PR as step briefs (by default into `follow-ups`) and records a verdict for
  each. A won't do, or a brief for a live feature, waits for your answer.

### Changed

- A fully merged feature with open deferred items now shows under NEEDS YOU in `status` and `queue`, and in
  `status -v` and `show`, as `n deferred to sweep → /deferred-sweep <name>`. The last merge's ping says so too.
- `pipeline archive` skips a fully merged feature that still has open deferred items.
- A feature folder named `deferred` is now skipped, like every command name. Rename it before you update.
- A stage returns each deferred item as an object: `item`, `evidence` (a repo-relative `path[:line]`) and `owner` (a
  later step's two-digit id, or empty). The runner resumes the stage when an owner is not a later step of the feature,
  an unowned item has no evidence, evidence does not start with a repo-relative path to a file on the branch, an item
  has no text, or an item holds a token-shaped string.
- The PR comment shows a handed-off item as "in a later PR of this feature" with its evidence; `done.md` names the
  owner step. Items from older runs show as before.
- The stages of a step see a "Handed to this step" block with the deferred items earlier steps handed to it.
- A CI fix or a rebase fix no longer drops the stage's earlier deferred items from the PR comment. A blocked CI
  fix's own items are still dropped with its result.
- Deferred items in a review result no longer reach the PR comment or later stages.
- A token-shaped string anywhere in the PR comment now pauses the publish, not only one in `pr.md` or the diff.
- The stage rules say what a deferred item is and is not, and `owed` no longer lists a follow-up brief.

## v0.13 - 2026-11-11

**Rerun the gate:** no (no kit or `STAGES` change).

### Changed

- The secret scan is now a branch gate. A token-shaped string or an env file in the diff resumes the stage with
  its `path:line`, so the agent removes it. Before, the step paused at publish and only you could fix it.
- The scan reads only the lines the branch adds. A token-shaped string already on the base, next to a change, no
  longer stops the publish.
- A secret pause at publish now names the `path:line`.

## v0.12 - 2026-11-10

**Rerun the gate:** no (only the host-only pipeline-feature text changed, not the stage kit or STAGES).

### Added

- `pipeline archive` moves every fully merged feature into `.claude/plans/_archive/<name>/`. It leaves unfinished
  features, and skips a feature a run holds or whose name is taken there. `--after` on an archived feature stays
  met, and `pipeline gc` still ages out its logs.

### Changed

- A feature folder named `archive` is now skipped, like every command name. Rename it before you update.
- A command given an archived feature's name answers `<name> is archived: <path>` and exits 1. `start`, `pause`,
  `autonomy` and `order` with `--repo` do not check yet.
- `pipeline status --all` no longer lists archived features.

## v0.11 - 2026-11-09

**Rerun the gate:** no (no kit or `STAGES` change).

### Changed

- After `pipeline update` checks out a verified tag, it says so first:
  `Verified v0.11: signed by a key in .github/allowed_signers at v0.10.`, then `Was at v0.10, now at v0.11.`

### Fixed

- A stage VM's `origin` now lists the repo's tags, kept in step with GitHub as tags are added, moved or deleted,
  so tools that read tags from `origin` work in a stage.
- A GitHub tag named like the base branch (for example `main`) no longer keeps a stage from seeing the new base:
  the VM fetches the base by its full branch name. The hint printed after a failed base fetch names the same command.
- The commands printed by `pipeline update`, `pipeline init`, `pipeline doctor` and the respond gate's pr-text
  message now quote the runner path, so they paste cleanly when it holds a space. The go-back command after a failed init also
  quotes the branch.
- [INSTALL step 2](INSTALL.md#2-get-stepwright-and-run-init) checks out the newest release tag, the one
  `pipeline update` picks, so a `nightly` or `-rc` tag no longer wins.

## v0.10 - 2026-11-08

**Rerun the gate:** no (no kit or `STAGES` change).

### Changed

- `pipeline update` verifies the release tag before it checks it out. The tag must be signed by a key in
  `.github/allowed_signers` as committed in the checkout you have installed; otherwise the checkout is unchanged.
  When the installed checkout has no such file, it points to the manual commands in
  [INSTALL: Update](INSTALL.md#update). The move from v0.9 to this release is not verified yet: v0.9's update has no
  check.
- `pipeline doctor` checks for `ssh-keygen` (`sudo apt install openssh-client`).
- `dev/release.py` verifies the tag against the previous release's `.github/allowed_signers` before it pushes it.

### Fixed

- `pipeline update` on a branch names the branch in "Was at" and in its go-back command, so going back re-attaches
  the branch instead of detaching at the commit.
- `pipeline update` and `pipeline doctor` describe a runner ahead of a release by release tags only
  (`v0.9-2-g<sha>`), so a nearer tag such as `nightly-1` no longer names it.
- `dev/release.py` stops with one line on Ctrl+C ("release: stopped; rerun the same command to resume", exit 130)
  instead of a traceback. When GitHub still shows the release PR open after the merge, it says to rerun once
  GitHub shows it merged.

## v0.9 - 2026-11-08

**Rerun the gate:** no (no kit or `STAGES` change).

### Added

- `pipeline update [<tag>]` updates the runner in one command. It fetches the tags, refuses while a stage runs or
  starts, checks out the newest release tag (or the one you name), runs `pipeline init` and `pipeline doctor`, and
  prints the Rerun the gate line of each release it adds or undoes. A bare update never moves the runner back.
  Moving to this release still takes the manual commands in [INSTALL: Update](INSTALL.md#update).

### Changed

- `pipeline doctor`'s runner check counts only release tags (`vN.N`, `vN.N.N`), so a `v0.9-rc1` tag is never "the
  newest". A checkout ahead of the newest release passes. Its fix is `pipeline update`.
- `pipeline init` prints the setup steps only when it writes `sbx.service`, a fresh install. Otherwise it ends with
  "Next: `pipeline doctor` checks this install."

## v0.8.1 - 2026-11-07

**Rerun the gate:** no (only the `pipeline status` text changed, not the kit or `STAGES`).

### Fixed

- `pipeline status` no longer shows `5h ?` when Claude reports no five-hour window (your plan has none). It shows
  only the windows Claude reports. An unreadable or past-reset window still shows `?`.

## v0.8 - 2026-11-05

**Rerun the gate:** yes (its kit and exfil tests changed, and stage VMs now get your own convention skills).

### Added

- Your own `commit-message`, `pr-text` and `wrap-up` skills and `web-researcher` agent replace the kit's in stage
  VMs: a copy, or a link that resolves outside the kit dir (INSTALL step 2). `pipeline doctor` shows each as PASS
  "your own, stage VMs use it". A `pr-text` of your own without `check.py` is a FAIL. The four stage skills and
  `pipeline-feature` stay the kit's.

  Upgrading: a copy that doctor showed as "your own copy, not the kit's" is now what stage VMs use. To keep the
  kit's, delete it or replace it with the kit's link.
- README "Before you run it": the terms with dated quotes, the cost caps per session, what the sandbox protects and
  what it doesn't, what leaves your machine, what the GitHub App can do, and the requirements you can't change.
- SECURITY.md: how to report a vulnerability privately. CONTRIBUTING.md: the rules, tests, commits and public API.
- GitHub: a bug report form, a PR template and private vulnerability reporting. Blank issues are off; security
  reports go through the private form.

### Changed

- INSTALL is a copy-paste guide: each step or sub-step has a command block and a Check. Step 5 fills in the
  config with one command, step 6 writes the recipe, CODEOWNERS and `.gitignore` with commands that never replace
  what you have, and step 8 adds `node` and `claude` to the timer's `PATH` itself. "What you need" adds the GitHub
  CLI (`gh`), which `examples/rulesets.sh` uses.
- README "Terms of use" became "Before you run it". The Actions write note moved there from Setup.
- The respond gate runs the pr-text skill's `check.py` as a command (`python3 check.py <file>`) with a 60 s
  timeout, instead of importing it. A crash or a timeout pauses the step with the path, the cause and the fix.
- The `.claude/pipeline.json` presets moved from `sandbox/` to `examples/`.
- The pnpm preset fits any pnpm repo: it installs, then runs `pnpm lint` and `pnpm test`. It no longer copies one
  project's env files, pulls Docker images or runs that project's scripts. Drizzle users add the `migrations` line
  INSTALL shows.
- The Python preset skips the install when there is no `requirements.txt` and the tests when there is no `tests/`
  dir. An empty `tests/` dir still fails.
- The README is short. How it works, the config and `pipeline.json` keys, every command in detail and the recovery
  notes moved to [docs/how-it-works.md](docs/how-it-works.md); what to do when a step stops moved to
  [docs/troubleshooting.md](docs/troubleshooting.md). Both are lists now.

### Fixed

- The gate runs without `~/.claude/CLAUDE.md` (an INFO line) and without repo memory (an INFO line and an empty
  memory dir in the VM, as stages get).
- The gate finds a checkout's memory when its path holds a `.` or `_`, as the runner does.
- Gate test 8 checks the host checkout, `~/.ssh` and the host credentials one by one, and each needs the VM's own
  answer. Before, one missing path passed all three.

## v0.7 - 2026-11-04

**Rerun the gate:** yes (its kit test copies your ~/.claude/rules/).

### Added

- Stage VMs and the gate's sandbox get your `~/.claude/rules/`, with links followed and `__pycache__` left out. If
  you delete your rules dir, the next run removes it from a reused VM too.

### Fixed

- Stage VMs are created with `sbx create --skills off`. sbx's default mounted its shared skills store read-only over
  the VM's skills dir, so every claude stage failed with "Device or resource busy". Your sbx must list `--skills` in
  `sbx create --help`; if it does not, update the `docker-sbx` package. If a stage still fails that way, remove its
  VM with `sbx rm --force <name>` and the runner creates a new one.
- The kit's `plan-harden` standards state the values again (simplicity, DRY, YAGNI, a fully featured UX, verify
  every claim), so a stage has them without your `~/.claude/CLAUDE.md`. Your CLAUDE.md adds to them.
- INSTALL's manual setup sets `vm.cpus` on a box with fewer than 12 threads at any RAM size, as `pipeline init` does.
- This changelog's headings match the tags.

## v0.6 - 2026-11-04

**Rerun the gate:** no.

### Added

- `pipeline init` sets up an install: the `pipeline` and `sbx-host` links, a link per kit skill and agent, the three
  user units with `sbx.service`'s caps sized from `/proc/meminfo` and the CPU count, and the pipeline and sbx-host
  config skeletons with `vm`, `admission.slots` and `reserve.pl` sized to match. It never replaces an existing file
  or link and never enables or starts a unit; it prints the next commands. Under 24 GiB of RAM it gives each stage
  VM 4 GiB, and under 16 GiB or 8 threads it warns. A feature folder can no longer be named `init`.

### Changed

- INSTALL uses `pipeline init` for its setup steps, which are now 9 instead of 10; the manual commands moved to an
  appendix. Update now reruns `pipeline init` to link kit entries a new tag adds.
- `pipeline doctor`'s fixes name `pipeline init` for a missing unit or config and follow the new step numbers. Its
  `config` check fails while the config still holds the example's `app.id`, `app.slug`, `app.reviewer` or repo.

## v0.5 - 2026-11-04

**Rerun the gate:** no.

### Added

- `pipeline doctor` checks the install without the network or `sbx`: tools on PATH, the kvm group, Docker, the
  runner's tag, the kit links, `sbx.service` and linger, the App key, the config, the sbx-host reserve and the tick
  units. It prints a PASS or FAIL line per check, a fix under each FAIL, and `N checks, K FAIL`; it exits 1 on any
  FAIL. INSTALL's Check lines use it. A feature folder can no longer be named `doctor`.

### Fixed

- A `config.json` or sbx-host `config.json` that is not a JSON object, or whose `app`, `admission` or `reserve` is
  not an object, now gives a message naming the file instead of a traceback.

## v0.4 - 2026-11-03

**Rerun the gate:** yes (its kit test copies the runner's kit).

### Changed

- Stage VMs get the stage skills and agents from the runner's kit dir, so a stage runs the checked-out tag's skills.
  Your CLAUDE.md, skills and agents are still copied; one with a kit name is replaced whole. `pipeline-feature` is
  no longer copied into VMs.
- `plan-harden` runs on every plan, including one that looks trivial. `plan-implement`'s pre-review step no longer
  names a host path for the stage rules. `pipeline-feature` writes the folder from an approved plan-mode plan
  without planning again, and checks its paths and line numbers against the default branch.

## v0.3 - 2026-11-03

**Rerun the gate:** yes (its preflight now validates the recipe).

### Added

- This changelog. INSTALL's Update section points at it.

### Fixed

- `sandbox/gate.py` validates `.claude/pipeline.json` the way the runner does before it creates a sandbox: a recipe
  that is not JSON, can't be read or that the runner rejects fails preflight with the runner's message (exit 2),
  instead of a traceback or a late failure.
- A usage window a `rate_limit_event` leaves out is kept, with its own reading time, until it resets, so the 5-hour
  limit is still enforced. Status shows a carried window's age (`5h 75% (90 min old)`) and a window with no live
  reading (missing, unreadable or past its reset) as `?` instead of `0%` or a stale percentage.
- The "required checks queued" ping names `ci-runner status` only when a ci-runner unit exists.
- INSTALL's gate check now reads "`gate.py` ends with `N checks, 0 FAIL`" instead of asking for PASS lines (the
  gate also prints INFO lines).
- README quotes the Claude Code legal page as it reads now: "Pro, Max, and Ultra plans".

## v0.2 - 2026-11-03

**Rerun the gate:** yes.

### Changed

- The gate runs setup through the runner's own setup and adds a `setup egress sealed` check.

### Fixed

- The gate passes on a repo with an empty `setupEgress`.

## v0.1 - 2026-11-03

**Run the gate:** yes.

First release: the `pipeline` runner, sbx-host, the stage kit, systemd unit templates, the step-by-step
[INSTALL.md](INSTALL.md) and an MIT licence. If you ran the untagged 2026-10-20 snapshot, these changed since:

### Changed

- Config moved to `~/.config/pipeline/` and state to `~/.local/state/pipeline/`, so the runner clone stays read-only.
  There is no fallback to the old paths: move your files by hand.
- Admission reserves memory through sbx-host: a stage starts when its VM fits the budget and the host's `floorGib`,
  and keeps its reserve until the run ends; tick starts only as many stages as sbx-host has room for.
- Publishing rebases the step first when main changed a workflow file.
- The respond gate checks `pr.md` with the PR-text checker from the kit dir.

### Added

- Optional `vm` config key (`cpus`, `memoryGb`; default 6 and 8) sizes every stage VM and the gate's sandbox.
- GitHub outages heal: a 5xx, a network error or a body that is not JSON spends no fix or rerun and loses no ping;
  tick asks again every 5 min and pauses after 45 min.

### Fixed

- The gate prints its config path instead of failing on an undefined name.

### Removed

- `admission.minMemoryGb`: now a config error. Set `floorGib` in the sbx-host config instead.
