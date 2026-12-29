# How stepwright works

The internals behind the [README](../README.md): what runs where, every command in detail, how a step runs and how
to recover. What to do when a step stops: [Troubleshooting](troubleshooting.md).

## How it works

Sandbox facts: [sandbox/README.md](../sandbox/README.md). What every sbx VM on the box reserves: `sbx-host status`.
It also shows each VM kind's sampled memory peaks and disk writes over 30 days, and warns when VMs run but no VM
process is found to sample.

```
you: /pipeline-feature <name>     → <repo>/.claude/plans/<name>/ with 00-overview.md + NN-slug/brief.md per PR
you: pipeline <name> [--detach]   (or wait: the tick timer starts it within 5 min, in queue order)
you: pipeline status [--watch]    (what needs you, runs, queues; `pipeline help` lists every command)

each step (one PR, one sandbox pl-<repo>-<name>-NN):
  admit       not held, sbx.service up, a free stage slot (`pipeline parallel`, ≤2 by default), room for its VM (`sbx-host
              fits pl`), weekly <80 % and 5-hour <70 % (when Claude reports one) usage (defaults), then its VM's
              reserve claimed until the run ends — else queued
  provision   template built if missing, sandbox cloned from the runner's clean clone, kit copied, branch from
              origin/<base>, repo setup (a fetch that cannot reach GitHub is tried 3× at once; an sbx/VM-git/fetch/
              setup failure retries 3× 15 min apart, then pauses)
  plan        Claude writes plan.md            → waits if it has questions for you (autonomy auto: takes its
                                                 recommendations, each a ⚑ in the PR)
  implement   Claude codes + commits           → gates (checkFast in the VM, git gates on the host); red → fix ≤2×
  rebase      onto origin/<base> if it moved
  review      Claude reviews → review-1.md
  respond     Claude fixes findings, writes pr.md (source changed → one scoped review round more)
  publish     runner pushes the gate-green commit, opens a draft PR, posts the evidence comment
  CI          red on a moved base → rebase + push first; a step failed → the fixer session gets its log (2×, then
              ≤5× while the failure moves); no step failed (timeout, runner, cancel) or the failed step shows a
              network failure (a failed DNS lookup, or apt or an image pull getting a 5xx) → GitHub reruns the failed
              jobs (≤2×; only with Actions write, else pause for your re-run), no fix; Actions billing → pause;
              green → ready for review + your review requested
you: review; comments → `pipeline respond <name>`; merge → next step starts (tick)
```

## What runs where

- runner (`pipeline` CLI): `core.py` (state machine, stages, gates, publish, PR loops, admission), `backend.py`
  (sbx), `adapter.py` (repos, `pipeline.json`); `pipeline` → `~/.local/bin/pipeline`.
- config (no secrets): `~/.config/pipeline/config.json`:
  - App id/slug/key path/reviewer;
  - repo registry `{"<owner>/<repo>": "<checkout>"}`;
  - admission limits;
  - sandbox template policy `"template": {"claude": "host" | "<x.y.z>", "build": "auto" | "manual"}`;
  - stage VM size `"vm": {"cpus": 6, "memoryGb": 8}` (the defaults; whole numbers ≥ 1; applies to VMs created after
    the edit, a running VM keeps its size; sbx-host counts a stage VM at `reserve.pl` MiB, default 8192 + 512
    overhead: when you change `vm.memoryGb`, set `"reserve": {"pl": <memoryGb × 1024 + 512>}` in
    `~/.config/sbx-host/config.json`).
- sandbox templates: `pipeline template` (target, loaded ones, which sandbox uses which);
  `~/.local/state/pipeline/template-failed.json` marks a failed or missing one.
- App key: `~/.config/pipeline/app.pem` (mode 600, never in a dotfiles repo, never in a VM).
- per-repo recipe: `<repo>/.claude/pipeline.json` on its base branch (setup, setup egress, checkFast, protected
  paths, migrations, required CI checks).
- clean clones: `~/.local/share/pipeline/repos/<owner>/<repo>` (never checked out; holds
  `refs/pipeline/<feature>/<NN>`).
- sandboxes: `sbx ls`: `pl-<repo>-<feature>-<NN>`, stopped between stages, removed on merge.
- stage rules: `system.md` (appended to every stage's system prompt), `result.schema.json`.
- kit copied into each VM:
  - kit skills and agents from the kit dir (minus `pipeline-feature` and `deferred-sweep`);
  - your `~/.claude/CLAUDE.md`, your `~/.claude/rules/` and other skills and agents (your own convention entries
    win: INSTALL step 2);
  - the repo's memory (`~/.claude/projects/<checkout>/memory`);
  - `heavy`, `kill-own.sh`, `drizzle-generate.py`, `transcripts.py`;
  - a stage `settings.json` (no hooks, attribution off).
- sbx daemon (owns every VM): `systemctl --user status sbx.service`:
  - a user unit that caps the VMs (MemoryHigh, MemoryMax, swap, CPUQuota, a low CPUWeight) so manual work wins
    every contention;
  - stopping, restarting or a crash of the daemon ends every VM (a new daemon never re-adopts them), so restart it
    only when no stage runs.
- tick: `systemctl --user list-timers pipeline-tick.timer` (every 5 min; runs are transient units
  `pipeline-run-*`).
- upkeep (opt-in): `systemctl --user list-timers pipeline-upkeep.timer` (nightly at 04:42; its log:
  `journalctl --user -u pipeline-upkeep`; [Upkeep](#upkeep)).

## Setup notes

Step by step: [INSTALL.md](../INSTALL.md). Notes for later:

- **Template**: with the default policy (`"claude": "host", "build": "auto"`) the runner builds the template for a new
  host `claude` itself before the next sandbox create; see [Update](../README.md#update).
- **A daemon started by hand** (`sbx daemon start`, or one any `sbx` command autostarted while `sbx.service` was down)
  sits outside the caps and dies with its terminal; while it holds `sandboxd.lock` the unit refuses to start (retries
  every 15 s) and stages queue. To hand the VMs back to the unit, when no stage runs: `pipeline stop --all`,
  `sbx daemon stop`, `systemctl --user start sbx.service`, `sandbox/gate.py --repo <checkout>`,
  `pipeline stop --clear`. Check: `pipeline status -v` shows `shims n/n` (every VM in the unit's cgroup).

## New repo

- install the App on it;
- rulesets: base branch requires a PR with 1 code-owner approval and the CI checks, non-admins may push only
  `agent/**`;
- `CODEOWNERS`;
- CI running on `pull_request` (drafts included);
- commit `.claude/pipeline.json` (template: `examples/pipeline.node-pnpm.json`);
- add `"<owner>/<repo>": "<checkout>"` to `~/.config/pipeline/config.json`;
- `pipeline prove-app --repo …`, `pipeline prove-gate --repo …`.

## `pipeline.json` keys

- `base`
- `setup`: commands, run in the VM with only `setupEgress` reachable, then egress is sealed and checked. When the
  box keeps a [download cache](#download-cache) for the repo and the repo has no `cache` key, they see its copy
  in `$PIPELINE_CACHE`.
- `checkFast` (`{name, run, flakeReruns?}`): the gate commands; a flaky one reruns whole.
- `protected`: gitignore-style globs the agent may not change.
- `ci.requiredChecks`

Optional:

- `gateConfig` (flagged ⚑)
- `dependencyFields` (package.json fields ⇒ fail)
- `migrations {dir, journal, generate}` (append-only + data-loss ⚑)
- `github.protected` (branches prove-gate checks for an update restriction)
- `cache {"<file name>": "<command>"}` (hands a file of the box's [download cache](#download-cache) to its
  command's stdin once, when the sandbox is created)

Unknown keys are an error.

## Download cache

A new sandbox has an empty disk, so its setup downloads the repo's packages and images again. When the box keeps a
download cache for the repo, each new sandbox gets it before setup. Nothing changes without one.

- The folder: `~/.cache/pipeline/repos/<owner>/<repo>/current/`, usually a link to a dated folder beside it. It holds
  plain files, for example a tar of the package manager's store and a `docker save` of the images. Links inside the
  folder are never handed over.
- With the repo's `cache` key, each file it names goes to its command's stdin, through `sbx exec -i`, once, when the
  sandbox is created. Nothing is copied onto the sandbox's disk, and setup gets no `PIPELINE_CACHE`.
- Without the key, every file is copied into the sandbox for setup. See "Without the `cache` key" below.
- A setup retry and a setup after a rebase never hand the cache over again.
- A refused folder, a failed copy or a failed command leaves a note on the step, and setup downloads as before:
  `the download cache was not handed to <vm>, setup downloads instead: …`. For a failed command the note ends with
  `the command for <file> exited <code>:` and the tail of its output. Exit 125 can also come from `sbx exec` itself.

Who may fill it: only you, from the host, from content no sandbox and no pull request can change, such as the base
branch's lockfile. What setup unpacks is what every later stage of the repo works with. pnpm's rule for CI caches
applies: "Do not let untrusted CI jobs write to a store or metadata cache that trusted jobs later restore"
(<https://pnpm.io/continuous-integration>). The pipeline refuses a folder that is not yours, one that your group or
others can write, and a `current` that points outside `repos/<owner>/<repo>/`.

### The `cache` key

For a pnpm project, [INSTALL step 8.3](../INSTALL.md#83-reuse-downloads-in-new-sandboxes-optional) fills the folder
with `deps.tar`: pnpm's store, and its record that the lockfile passed the supply-chain policies, so an unchanged
lockfile is not verified against the registry again. For Docker images, save them on the host with
`docker save <image>... -o <folder>/images.tar`. Add this to `.claude/pipeline.json`:

```json
"cache": {
  "deps.tar": "mkdir -p node_modules ~/.cache/pnpm && tar -xf - -P --transform=\"s,^store\\(/\\|$\\),node_modules/.pnpm-store/,\" --transform=\"s,^cache\\(/\\|$\\),$HOME/.cache/pnpm/,\" || { rm -rf node_modules/.pnpm-store; false; }",
  "images.tar": "docker load -q"
}
```

The `deps.tar` command expects an archive that holds `store/` and `cache/` only, as INSTALL step 8.3 makes it. If
your archive carries more, add `--anchored --exclude=<name>` to the tar command for each extra top-level name. In a
sandbox pnpm keeps its store in the clone, `node_modules/.pnpm-store` (`pnpm store path` prints it). With the store
and the record in place, `pnpm install --frozen-lockfile` prints `downloaded 0`.

How the commands run:

- In the clone, in the key's order, right after the sandbox's egress is locked. That is before the step's branch,
  the stage kit and the git identity exist.
- A name the folder does not hold does nothing. A file the key does not name is not handed over.
- Each command is in the step's setup log as `cache <file>: <command> → exit N`, with its output.
- A failed command leaves the note, and the next file still goes.
- Each file has the time limit `CACHE_COPY_TIMEOUT_SECONDS`. A command that runs longer fails.

Rules for a command:

- Write only paths git ignores, such as `node_modules/` or a folder under `~`. A tracked path makes the branch
  checkout fail.
- No setup host is reachable yet: only the agent's hosts are.
- On failure, exit non-zero and remove what you half wrote, as the `deps.tar` command does.
- Reading all of stdin is not required: the pipeline reads what is left after the command ends.

### Without the `cache` key

Every regular file in the folder is copied to `/home/agent/.cache/pipeline/` in the new sandbox, once. Setup commands
get that path in `PIPELINE_CACHE`. Write them so that a missing file changes nothing, and delete the copies when
setup has used them. For `deps.tar`, these `setup` commands use it, the first before your `pnpm install` and the
second after it:

```json
"if [ -e \"${PIPELINE_CACHE:-}/deps.tar\" ] && [ ! -e node_modules/.pnpm-store ]; then mkdir -p node_modules/.pnpm-store ~/.cache/pnpm && tar -xf \"$PIPELINE_CACHE/deps.tar\" -C node_modules/.pnpm-store --strip-components=1 store || rm -rf node_modules/.pnpm-store; tar -xf \"$PIPELINE_CACHE/deps.tar\" -C ~/.cache/pnpm --strip-components=1 cache 2>/dev/null || true; fi",
"rm -f \"${PIPELINE_CACHE:-/nonexistent}/deps.tar\""
```

For `images.tar`, load it in setup before the first pull:

```json
"[ ! -e \"${PIPELINE_CACHE:-}/images.tar\" ] || docker load -q -i \"$PIPELINE_CACHE/images.tar\" || true"
```

## Everyday use

`pipeline help` groups every command; `pipeline <command> -h` shows one; a mistyped one gets a suggestion.

- Create a feature: `/pipeline-feature <name>` in a Claude session (interview → overview + briefs).
- Start or continue: `pipeline <name>` (from inside the repo; `--repo <o>/<r>` if the name exists twice).
- …in the background: `pipeline <name> --detach` (the run tick would start, now; a closed terminal doesn't stop it;
  log `~/.local/state/pipeline/<repo>-<name>.out`).
- See what needs you: `pipeline status`:
  - header (claude usage, `stages n running of p`, badges only when abnormal, each with its fix);
  - a `memory` line, `VMs used/soft cap · reserved total/budget · host free N GiB`: the VMs' use against
    sbx.service's soft cap MemoryHigh (`/N hard` when only MemoryMax is set); `reserved` = what every VM not stopped
    may grow to (`sbx-host status`); the host's free memory. Over the budget it reads `reserved 31.2 > 26.5`, below
    the stage floor `host free 9.9 < 10 GiB`, each in yellow;
  - a `CI` line under it: each optional companion CI runner slot, when there is one;
  - then one section per kind of row, each after a blank line: NEEDS YOU (a plan's questions, a review's call, a
    paused stage or PR, something unreadable) · REVIEW & MERGE (`PR #N green`) · RUNNING (stage, time, last tool
    call) · QUEUED (start order) · WAITING (CI, a limit, a retry; a held feature whose PR waits stays here with
    `· held`) · HELD (`after X` or `by you → pipeline start <name>`, in merge order) · DEFERRED;
  - each row is a mark (`!`, `✓`, `▶`, the queue number or `·`), the name, the step as `n/m` (plus `auto`), the
    text, then the command or the PR link. A row too wide for the window drops the URL (`PR #N` stays a link), then
    puts the command on its own line under the text, then cuts the text;
  - `--watch [-n s]` redraws in place on the normal screen, so the mouse selects text (also in tmux with
    `mouse on`); `p` pauses and resumes; `q` quits and leaves the last frame;
  - `--all` adds merged features that are not archived;
  - `-v` the full per-step view (the reservations by owner, stages + CI, and each VM; `host free N GiB (floor F)`;
    every sandbox, PR/CI, fix, hold, autonomy, next command).
- The Claude login: `pipeline login [<vm>]` in a terminal, when stages pause as "Claude login ended". It probes the
  login in one VM (the named one, else a paused step's, else any `pl-*` VM, else a throwaway `pl-login-<epoch>` it
  removes). A refused login opens `claude` there for `/login`. It stores the end date, copies the placeholder
  credentials file into the other paused steps' VMs, and requeues those steps. A working login opens no session.
- One feature in full: `pipeline show <name>` (autonomy and hold, every step, the full reason, the next command,
  files, PR/CI, logs, last 5 history entries).
- Sweep deferred items: `pipeline deferred [<name>] [--json [--evidence]] [--repo <o>/<r>]`:
  - lists each open item of a merged step as `<name> NN.K  PR #n  <owner>  <item>`, then its evidence; the owner
    reads `step NN` for a handoff and `no owner` for a gap;
  - covers live and `_backlog/` features (a name narrows the list), and ends with one metrics line over every
    feature of the repos in scope, `_archive/` included: handoffs and gaps per merged PR, the share of finished
    features' items with a verdict (`re-read`), the share of verdicts that are `owned` (`survive`), the verdict
    counts and the old free-text items (`legacy`);
  - `--json` prints `{"items": [...], "metrics": {...}}` with the raw text; the text view turns control characters
    into spaces;
  - `--json --evidence` first refreshes the runner's clean clone of each repo with listed items, then gives each
    item an `evidence_check`: its evidence split into a path and a quoted literal, and the `show`, `grep`, `pickaxe`
    (`log -S`) and `log` reads of them on `origin/<base>`, each `{exit, output}` cut at 2,000 characters, or `null`
    when not run. A path that is not a plain relative path is never handed to git. A handoff also gets its owner
    step's merged PR, that PR's merge commit (from GitHub, kept only when it is on the base) and the files the PR
    changed. A repo that cannot be read is named on stderr, its items are left out, and the exit is 1. Without
    `--evidence` nothing is fetched;
  - `pipeline deferred close <name> <NN.K> done|moot|wontdo "<why>"` or `… <NN.K> owned <feature> ["<note>"]`
    records one verdict per item (another live or parked feature takes an owned item), under the feature's run lock. A
    second close replaces the verdict and prints the old one. Usage mistakes exit 2, a refused item exits 1;
  - `pipeline deferred file <name> <NN.K> <target> --brief <file> --areas <areas> --migration yes|no` files one open
    item as the next step of `<target>` (a live or parked feature, or `follow-ups`), numbered after its highest
    step, with a slug from the item. `<file>` holds the brief's sections without a title. The runner adds the
    title, the first Pointers line `- deferred from <name> <NN.K> (PR #n)` and the item as a fenced data block,
    updates the target's row of the queue table in `.claude/plans/README.md`, and records the item owned with the
    note `filed as <path>`. `follow-ups` is used where it is, moved from `_archive/` to `_backlog/`, or created
    parked. Every check runs before anything is written. A brief an earlier filing wrote is found by its Pointers
    line, and the item is closed instead of filed twice (done, when that brief is archived);
  - a fully merged feature with open items shows under DEFERRED in `status` and `queue` as
    `n open item(s) → /deferred-sweep <name>`; `status -v` and `show` say
    `next: /deferred-sweep <name> (n deferred to sweep)`; the last merge's ping says
    `n deferred to sweep → /deferred-sweep <name>`;
  - `/deferred-sweep [<name>] [--repo <o>/<r>]` in a Claude session on the host judges each open item of a fully
    merged feature on `pipeline deferred --json --evidence`, by the verdicts in its `rubric.md`, and records a
    verdict for each. It runs no git. An item still worth a PR becomes a step brief through `pipeline deferred file`,
    in a matching feature, else in `follow-ups`. A won't do, or a brief for a live feature (the next tick starts
    it), waits for your answer to one question.
  - `pipeline deferred sweep` settles the open items of every fully merged live feature with nobody present, under
    its own lock and each feature's run lock. One Claude call per feature, on the review stage's model with no tools,
    no MCP server, no hook and no session kept, judges the items with their evidence (`--evidence`) by `rubric.md`;
    it has $5 and 10 minutes, and an `init` event that lists any tool but the answer's kills it. The runner then
    checks each answer on its own reads: `done` needs a commit from the pickaxe search that is not an ancestor of the
    item's own step merge, or the handoff's merge commit; `moot` needs a path with history, or a literal the pickaxe
    search found, that is gone from the base. A proven `done` or `moot` is closed with the proof first in the note. A
    survivor is filed as a step brief the runner writes from the answer's fields into a parked `follow-ups` (marked
    written unattended: check it before `pipeline start follow-ups`). The rest stay open for `/deferred-sweep`: a
    live `follow-ups`, a won't do or any doubt, a missing or repeated answer, or proof the runner cannot confirm. Each
    item left open gets a note and is not judged again; so does each item of a call that timed out, spent its budget,
    never fit the answer schema or gave no verdicts list. A transient failure (an API error, a bad `init`) records nothing and the next sweep
    tries again. The kill switch, a usage limit, a held run lock or a GitHub outage skips the feature with no call.
    It prints a line per item and per skipped or failed feature, then the counts and the cost. It exits 1 only when
    a feature failed, and 130 when interrupted (the call is killed);
- What a stage is doing: `pipeline log <name>` (`HH:MM tool target` lines of the newest stage log; `-f` follows).
- Answer a plan's questions: `pipeline answer <name>`:
  - `plan.md` opens in `$VISUAL`/`$EDITOR`; answer under `## Unresolved questions`, save: a changed file approves;
  - or edit it yourself and `pipeline approve <name>`;
  - the PR's Decisions list "Owner answered: <questions> — <the lines you added or changed there>" (none: "the
    recommendation stands").
- Send a plan back: write `## Feedback` in `plan.md`, `pipeline revise <name>`.
- Let it decide: `pipeline autonomy <name> auto` (default `ask`):
  - plan questions are answered by the plan's own recommendations and a last review round's blocking findings go
    to respond;
  - each is a `⚑ auto-decided` in the PR's Decisions (never also under Questions) and the ping;
  - blocked/failed stages still stop.
- Act on your PR comments: `pipeline respond <name>` (your review, inline and conversation comments since the last
  round).
- See and steer the queue: `pipeline queue` (running, queued in start order, waiting, held, needs you, review &
  merge, deferred, backlog);
  `pipeline order <a> <b>` (start these first).
- Hold a feature: `pipeline pause <name>` (its running stage finishes, no new one starts; `--now` interrupts it,
  resumable); `pipeline start <name>` lifts it.
- Hold everything: `pipeline pause` (drain: running stages finish, nothing new starts; `--now` interrupts them);
  `pipeline start` ends it.
- Start a parked feature: `pipeline start <name>` (moves it out of `_backlog/`); `--after <other>[:NN]` starts it
  once that feature (or its step NN) merged.
- Fewer or more at once: `pipeline parallel [N]` (shows / sets 1..`admission.slots`; lowering lets running stages
  finish).
- Stop everything now: `pipeline stop --all` (runs stopped resumable, VMs stopped); `pipeline stop --clear` → tick
  resumes.
- Start what has work: `pipeline tick` (the timer does it every 5 min; a run that frees a slot starts it at once).
- Set up an install: `pipeline init` (links, config skeletons and user units with caps sized from `/proc`; never
  overwrites a file or link, never starts a unit; `pipeline update` runs it).
- Check the install: `pipeline doctor` (a PASS/FAIL line per check, a fix under each FAIL; exits 1 on any FAIL).
  Its `usage probe` line makes the usage gate's Haiku call (under $0.01; its one network call; a SKIP while the
  kill switch is on). Its `claude login` line reads the stored end date: a PASS while it is ahead, a SKIP when it
  is unknown or passed.
- Update the runner: `pipeline update [<tag>]` (fetches the tags, refuses while a stage runs or starts, verifies the
  tag against the installed checkout's `.github/allowed_signers`, checks out the newest release tag or `<tag>` and
  says it verified it, runs init and doctor, and prints the Rerun the gate line of each release it adds or undoes; a
  bare update never moves the runner back).
- Clean up: `pipeline gc` (orphan sandboxes and refs of merged steps, snapshot refs > 14 days, then
  `template prune`).
  - It compresses the stage, gate and setup logs of merged steps, live and archived, older than 14 days to
    the log's name plus `.xz` (`NN-<stage>.log.xz`, `NN-gates.log.xz`, `NN-setup.log.xz`), with token-shaped
    strings replaced by `…`. A log holding a private key stays raw, and the summary line names it.
  - It never deletes plan copies (`NN-*.md`) or state and result files (`.json`).
  - It keeps the sandboxes of parked and reserved-name features.
  - It keeps every sandbox it cannot account for, and exits 1 for each case: all of a repo's sandboxes when its
    plans folder is missing, and every sandbox of a parked or reserved-name feature it cannot read.
- Put merged features away: `pipeline archive` (moves every feature whose steps are all merged into `_archive/`;
  [Archive](#archive)).
- All three in one go: `pipeline upkeep` (`deferred sweep`, `archive`, then `gc`; its opt-in timer runs it nightly;
  [Upkeep](#upkeep)).
- Sandbox templates:
  - `pipeline template` (show);
  - `pipeline template build [<x.y.z>]` (now, foreground);
  - `pipeline template prune` (all but the target and the ones a sandbox uses, from sbx and docker, plus leftover
    tars).

**Re-running is always safe.**

- State lives in `.pipeline/NN.json`; a re-run resumes the same Claude session, and a finished stage never reruns,
  and a step paused on its open PR asks GitHub again.
- approve/revise/respond refuse while a run holds the feature.
- Ctrl+C, SIGTERM and `stop --all` stop the stage inside the VM, fetch its commits to the host and mark it
  resumable.

## How a step runs

- **Your controls** (`pipeline pause/start/order/parallel/autonomy`, written by the CLI only; missing file = the
  defaults):
  - per feature `<name>/.pipeline/feature.json` `{hold, after, autonomy}` (synced with the state files), global
    `~/.local/state/pipeline/control.json` `{parallel, drain, order}`.
  - A hold or an unmerged `--after` stops the next stage (also the next step after a merge; a PR poll still runs),
    and an explicit `pipeline <name>`, `--detach` or `respond` refuses.
  - Tick starts PR polls always, stage work only into free slots (`parallel` − max(slots held, runs holding a
    feature lock)) and the stage VMs sbx-host has room for (`sbx_host.room`, less the runs about to claim), in
    `order` then oldest-queued order, and none while the host would refuse it (kill switch, sbx, memory, usage).
- **Admission** before every stage:
  - not held or drained, `sbx.service` active (the capped daemon; never an uncapped one);
  - a slot (`~/.local/state/pipeline/slot-<n>.lock`, at most `pipeline parallel` held (ceiling `admission.slots`,
    default 2), held until the run exits);
  - room for the stage's VM (`sbx-host fits pl <vm>`: every reserve within the budget, the host's `floorGib` free;
    `~/.config/sbx-host/config.json`);
  - weekly <`weeklyMax` (80 %) and 5-hour <`fiveHourMax` (70 %) (from `~/.local/state/pipeline/usage.json`,
    written from every stage's `rate_limit_event`; a window an event omits is kept, with its own reading time,
    until it resets; older than 30 min ⇒ a one-token Haiku probe refreshes it, so your manual use counts). Status
    shows only the windows Claude reports.
    - The probe loads nothing of the host: no MCP server, tool, hook, plugin or `CLAUDE.md`.
    - A probe that gives no reading queues the step with its cause, "queued: usage probe failed: <cause>", and the
      next tick probes again. The file keeps the cause (`probe_problem`) until a reading arrives, so the status can
      show it without a probe of its own.
  - Then the run claims the VM's reserve (`sbx_host.claim`): kept while its VM is stopped between stages, moved to
    the next step's VM, given back when the run ends, so a CI VM never takes a stage's memory between its stages.
  - Failing ⇒ step `ready`, "queued: <why>" (pinged once per reason, low priority; never for busy stage slots), the
    run ends, tick retries oldest first. Never waits in-process.
- **Template**: the target is `pipeline-sandbox:claude-<v>-node-<host node>`, `<v>` the host's `claude --version`
  (`"claude": "host"`) or the pin.
  - Missing before a create: `auto` builds it (`build-template.sh`, ~1 min, one build at a time across runs; it
    notes it, no ping); a failed build makes every step needing it wait `ready` (never paused): one build try per
    15 min, pings on the 1st and 3rd failure, heals on its own.
  - `manual` never builds: the steps wait with one ping until `pipeline template build`.
  - A sandbox keeps the template it was made from (its session's CLI version never changes under it).
- **Sandbox**: `sbx create --clone` of the clean clone (6 CPU, 8 GiB by default: config `vm`), the claude kit's
  extra egress denied, kit copied:
  - the VM's `origin` rewritten to the clean clone (`url.…insteadOf`: sbx resets `origin` to GitHub on every
    start); the clean clone mirrors GitHub's branches and tags, so `origin` lists the repo's tags;
  - a repo-local git identity of the App's bot (`<slug>[bot]`, `<id>+<slug>[bot]@users.noreply.github.com`; sbx
    copies yours into the VM's `~/.gitconfig`, and a squash credits every commit author other than the PR author
    as a co-author);
  - branch `agent/<feature>-NN-<slug>` from `origin/<base>` (never from a stale one), setup with only
    `setupEgress`, then an egress canary (example.com and a setup host must be unreachable). A new VM first gets
    the box's [download cache](#download-cache) for the repo, handed over or copied, when there is one.
  - A lost VM is recreated from the host ref; a lost session restarts fresh with the branch's commits and `pr.md`
    as context.
  - A failed `sbx create`, VM git config, base fetch (also before a rebase), setup command or `sbx policy allow` is
    an environment failure: `ready` + `not_before` 15 min, retried 3× (queue waits between don't count), pinged on
    the 1st retry, then `paused`.
  - A clone refresh or push that git could not get through to GitHub (a reset, an RPC failure, a 5xx) is first tried
    3× within the run, 2 s and 8 s apart, one log line per retry (`git_with_retries` in `core.py`, the classifier
    `unreachable` in `adapter.py`). What still fails, or a git command that reaches GitHub and is killed by its
    timeout, counts as GitHub not answering. A 4xx, a missing repo or a hook's refusal is not retried.
  - A failed `sbx policy rm` or a reachable canary pauses at once (the agent phase would not be sealed).
- **Stages**: `claude -p` inside the VM, Opus 5.6 pinned (plan and review `high`, implement and respond `medium`),
  subagents Sonnet 5.6, fallback Sonnet on overload, `--max-budget-usd` and hours per stage, auto mode, no
  permission prompts, the result schema.
  - The init event must show `claude-opus-5-6` and `auto`, else the stage stops.
  - Before each stage the feature folder is copied in (mtimes kept); after it (also on timeout, limit, crash or
    stop) the VM is stopped, the branch fetched to `refs/pipeline/<feature>/<NN>` in the clean clone (fsck, 200 MB
    cap) and only the stage's own files copied out (`plan.md`; `review-K.md`; `pr.md` + `plan.md`) as regular
    files.
- **Gates**:
  - in the VM, branch + clean tree + `checkFast` (log: `.pipeline/NN-gates.log`), then the VM stops and the fetched
    SHA must be the tip the checks ran on.
  - On the host, on the fetched ref: commits over base, no AI trailer or personal text (home path, non-noreply
    email, `MEMORY.md`, `~/.claude`) in commit messages, protected/dependency/gate-config, migrations append-only +
    data loss ⚑, and the **tamper gate** (a new `.only` fails; a deleted test file or a new skip/todo/fixme fails
    unless the approved plan's `## Test changes` names its exact path; either way it is flagged; the plan gate
    refuses a pattern there), and the **secret gate** (an env file, or an added line with a token-shaped string,
    named by `path:line` and never quoted).
  - Each deferred object: its owner is a later step of the feature, else its evidence starts with a repo-relative
    `path[:line]` that exists on the fetched ref; no token-shaped string. A review's items are not checked.
  - Red ⇒ the same session resumes with the failures, at most twice.
- **Limits**: a usage limit sets `not_before` = reset + 2 min, marks the step `ready`, pings once and ends the run;
  tick resumes the same session after the reset.
- **Login**: a stage whose Claude login was refused (the CLI's `authentication_failed` error, or a login wording in
  an errored result that is not a usage limit) is not retried. The step pauses as "Claude login ended" with one
  ping, and its reason has the line `fix: pipeline login`. That command signs in again, repairs each VM the refusal
  cleared, and marks each such step `ready`, so tick resumes the same session.
  - Each stage start also reads the login's end date (`claude auth status`, only `loginExpiresAt`) in the step's
    VM and stores it when it is later than the stored one. `pipeline status -v` and doctor show it, and tick pings
    once, high, when 5 days or fewer remain ([Claude login](troubleshooting.md#claude-login)).
- **Rebase** when the base moved (before a re-run plan, so a step blocked on another PR re-checks with it merged
  and its resumed session is told; before review and before the final gates; and for an open PR that turns
  conflicting or turns red after its base moved):
  - a pre-rebase host ref `refs/pipeline/<feature>/<NN>-pre-rebase-<MMDD>` first;
  - conflicts go to the fixer session;
  - setup reruns after any rebase.

## Publishing and the PR loop

Before any push:

- the secret scan again, as a backstop (env files, token-shaped strings on added lines);
- `pr.md` read safely (a symlink or a token-shaped string stops it; home paths become `~`, personal emails
  `[email]`, an AI attribution line is dropped);
- the PR comment text (a token-shaped string in a flag, question, owed or deferred item stops it);
- the base branch must still require a code-owner-approved PR (read with the App token);
- and the host ref must be the gate-green commit.

Then:

- The runner pushes exactly that commit from the clean clone with `--force-with-lease` (a branch someone else moved
  is never overwritten), opens a **draft** PR with `pr.md` (or re-syncs title and body of the open one) and upserts
  one evidence comment (`<!-- pipeline-evidence -->`: summary, decisions (incl. your answers to the plan's questions
  and review-round approvals), questions still open, owed, deferred (each only when it has items), tests, CI state,
  the permission-denial count when above 0; redacted like `pr.md`).
- Each stage sees the items earlier stages recorded and adds only new ones. A deferred item handed to a later step of
  the feature shows in that step's stages.
- Learnings, runner notes, MEMORY.md size, usage and the denials themselves stay in the local `done.md`: PR text is
  the team's, project facts only.
- Tokens: one per repo per hour, scoped to that repo, kept in memory, passed to git via its environment only.

Tick then polls each done step's PR:

- merged ⇒ sandbox removed, host refs deleted, step closed, next step starts (a failed `sbx rm` is noted; every
  tick removes a closed step's leftover sandbox while `sbx.service` is active);
- closed unmerged ⇒ `paused` (reopen and re-run, or delete the feature);
- the PR's head is not the runner's commit (someone pushed) ⇒ `paused`, nothing trusted or overwritten;
- conflicting ⇒ rebase + push;
- required checks on the published commit red while origin/<base> moved past it ⇒ rebase + push first (CI tested a
  merge with the newer base; not a fix, so not counted).
- Otherwise each red workflow run is judged by its red job that ended first (a fail-fast sibling or a `needs:` gate
  is red because of it):
  - a step failed ⇒ code: the fixer (last respond session, else implement) gets the end of the failed step's log
    (cut at `##[error]Process completed…`, timestamps and colours stripped), 2 times, then more only while the
    failure moves, ≤5 in all, then pause (the failure is its failing source lines, the code-frame lines above a
    `^`; it moved when no pushed fix was made for the same set, so a shifted line number or other tests passing
    around it is not a move, and a log without a frame, as from tsc or lint, never moves);
  - the run (or a rerun of it) still runs, or a newer run of its workflow runs on the commit ⇒ wait;
  - it ended without a failed step (timeout, runner not acquired or lost, a cancel; also a failed step whose log is
    gone, or whose own output shows a network failure: a failed DNS lookup, or apt or an image pull getting a 5xx
    from a proxy or registry; `CI_NETWORK`, read from the failed step's `##[group]Run` line, the last one before the
    first `##[error]` line, or the whole log when it has none; that check only) ⇒ GitHub reruns the run's failed jobs (App with Actions write; with read it pauses for
    your re-run on GitHub), ≤2 per published commit (status, show and the PR comment count them), no fix, then pause
    (a network failure goes to the fixer instead);
  - Actions billing ⇒ pause at once (code goes before waiting, waiting before a rerun; a check outside Actions is
    code).
- A re-run after the fixer reported `blocked` asks CI again first (rerun the job on GitHub, then re-run).
- all green ⇒ ready for review, your review requested (a 422 while CODEOWNERS already requested you is fine;
  another failure is a runner note), 📱 "✅ PR #n · CI green · confidence X · +Y weekly pts" (once per commit).
- No required check 30 min after a push, or one still queued while no `ci-runner@` unit is active (an optional companion
  self-hosted PR runner; a busy runner never pings) ⇒ one ping; it names `ci-runner status` only when a ci-runner
  unit exists.
- GitHub not answering (a 5xx, the network, a body that is not JSON, git unable to reach GitHub) spends no fix or
  rerun and loses no ping: the step stays `done`, unpinged, and tick asks again every 5 min; 45 min after the first
  failure it pauses.

## Where things are

- briefs, plans, reviews, PR text, done notice: `<repo>/.claude/plans/<name>/NN-<slug>/` (gitignored: back it up
  yourself).
- archived features: `<repo>/.claude/plans/_archive/<name>/` ([Archive](#archive)).
- parked features, queue: `<repo>/.claude/plans/_backlog/<name>/`, `<repo>/.claude/plans/README.md`
  ([Backlog](#backlog)), `pipeline queue`.
- your controls: `<name>/.pipeline/feature.json` (hold, after, autonomy), `~/.local/state/pipeline/control.json`
  (parallel, drain, order).
- step state (read, don't edit): `<name>/.pipeline/NN.json`.
- deferred item verdicts: `<name>/.pipeline/deferred.json` (written only by `pipeline deferred close`,
  `pipeline deferred file` and `pipeline deferred sweep`).
- items the unattended sweep left open: `<name>/.pipeline/sweep.json` (`{"NN.K": {verdict, note, reason, at}}`).
  Delete it to let the next `pipeline deferred sweep` judge them again. Its last call's stream:
  `<name>/.pipeline/sweep.log`.
- deferred items filed by `pipeline deferred file`: a step of a matching feature, else of `follow-ups` (live, or
  `<repo>/.claude/plans/_backlog/follow-ups/`).
- stage logs (stream-json): `<name>/.pipeline/NN-<stage>.log`; the final answer:
  `tail -n 1 <log> | jq .structured_output`.
- gate and setup output: `<name>/.pipeline/NN-gates.log`, `NN-setup.log`.
- what a setup downloaded: one line per setup in the run's output (`~/.local/state/pipeline/<repo>-<name>.out` for a
  run started by tick), `traffic <vm> setup: <n> MB down, <n> MB up`. It is the VM's own network counter, read
  before and after the setup commands; `not read` when the VM did not answer.
- what a VM run wrote to disk: one line after each stage, gate run, clean rebase and setup, in the same output,
  `disk <vm> <label>: <n> MB written`. The label is the stage key (such as `plan` or `review-1`), `gates`, `rebase`
  or `setup`. The figure is the VM process's `write_bytes` since the VM started. The VM stops after each stage, gate
  run and clean rebase, and the line is read in the peak sample just before that stop, so each line covers one VM
  run. The `setup` line is a sample taken right after the setup commands, in the middle of a VM run. That run's next
  line holds the setup too: subtract the `setup` line from that one line only. Every other line is its run's own
  writes. On a step's first run the `setup` line also holds the sandbox create and the cache hand-over or copy. `not read` when
  the sample failed or had no disk figure for this VM.
- old logs: after `pipeline gc` an old stage, gate or setup log of a merged step is the log's name plus `.xz`, with
  tokens shown as `…`. Read it with `xzcat`, e.g. `xzcat <log>.xz | tail -n 1 | jq .structured_output` for a stage log.
  `pipeline log` and `show` read raw logs only.
- approved plan (tamper gate baseline): `<name>/.pipeline/NN-plan.approved.md`. `pipeline gc` keeps it.
- the step's branch on the host: `git -C ~/.local/share/pipeline/repos/<o>/<r> log refs/pipeline/<name>/<NN>`.
- inside the VM: `sbx exec -it pl-<repo>-<name>-<NN> bash` (workspace = the clean clone's path, plans under
  `/home/agent/plans`; a run that finds the VM running stops it first, ending this shell).
- runs started by tick: `~/.local/state/pipeline/<repo>-<name>.out`, `journalctl --user -u 'pipeline-run-*'`.
- usage, slots, kill switch: `usage.json`, `slot-*.lock`, `STOP` in `~/.local/state/pipeline/`.
- the Claude login's end date: `~/.local/state/pipeline/claude-login.json` (`{ends, at, estimate, warned_ends}`,
  epoch seconds; `warned_ends` is the date tick last pinged for).
- the last finished upkeep run: `~/.local/state/pipeline/upkeep.json` (`{at, stages: {sweep, archive, gc}}`, each
  `ok`, `skipped` or `failed`). Deleting it only drops the status badge until the next run.

## Backlog

- Features not to start yet sit in `<repo>/.claude/plans/_backlog/<name>/`: the `_` prefix fails the feature-name
  rule, so tick and `status` ignore them (`pipeline queue` lists them).
- Start one with `pipeline start <name>` (moves it out; `--after <other>[:NN]` waits for that merge).
- A feature folder named like a command (`status`, `start`, …) is skipped too; `status` and tick name it so you
  rename it.
- `<repo>/.claude/plans/README.md` holds the queue `| feature | steps | migration | areas | after |` and the run
  order; `/pipeline-feature` reads it for the overlap check. Sequencing lives in the runner (`--after`), the table
  only records it.
- Rule: never two features that add migrations at once (each PR may hold one migration, and parallel ones collide
  on the journal).
- Plan-mode files go to `.claude/plans/_plan-mode/` (`plansDirectory`).

## Upkeep

- `pipeline upkeep` runs `pipeline deferred sweep`, then `pipeline archive`, then `pipeline gc`. It prints each
  stage's own lines, then `upkeep: sweep ok · archive skipped · gc ok`. It exits 1 when a stage failed.
- Each stage ends `ok`, `skipped` or `failed`, and none stops the next. A skip is not a failure:
  - sweep: another sweep runs, or nothing could be judged (the kill switch, usage at its limit, GitHub not
    answering, a run holds the feature, or every open item waits for `/deferred-sweep`);
  - archive: a tick still runs after 10 minutes, since archive runs under tick's lock;
  - gc: `sbx.service` is not active.
- The kill switch stops only the sweep's Claude call. Archive and gc touch only merged steps, so they still run.
- Under upkeep, archive leaves a feature whose newest deferred verdict is under a day old, so you can still reopen
  an item the sweep closed. `pipeline archive` by hand moves it now.
- The timer (`pipeline-upkeep.timer`, [INSTALL step 8](../INSTALL.md#82-turn-on-nightly-upkeep-optional)) is
  off until you enable it. It runs at 04:42, catches up after a night the box was off (`Persistent=true`), starts
  after `sbx.service`, and stops a run after 1 hour.
- What it costs: at most one judging call per finished feature with items not judged before, $5 and 10 minutes
  each. A night with nothing new makes no Claude call.
- One phone ping per run, titled `pipeline upkeep`:
  - high when a stage failed or the sweep left items open (each with `/deferred-sweep <name>`);
  - default when the sweep only closed or filed items;
  - none otherwise. An item left open is pinged once: the sweep notes it and never judges it again.
  - An interrupted run (Ctrl+C, or the 1 hour cap) pings high with what it already did, and records no result.
- `pipeline status` shows `upkeep failed (<stages>): pipeline upkeep` after a run with a failed stage, or
  `upkeep Nd old: pipeline doctor` once the last finished run is over 3 days old. `pipeline doctor` then says
  whether the timer is on.

## Archive

- `pipeline archive` moves every feature whose steps are all merged into `<repo>/.claude/plans/_archive/<name>/`,
  in every registered repo. Its `.pipeline/` folder goes with it. It runs under tick's lock.
- It prints a line per moved feature, a line per skipped feature with its fix, an error line per failed feature, and
  a count. It exits 1 when any feature failed.
- It leaves unfinished features where they are. A step with no state file yet counts as unfinished, and so does a
  PR closed without merging.
- It skips a feature that a run holds. Run it again once the run ends.
- It skips a feature with open deferred items. Run `pipeline deferred sweep` or `/deferred-sweep <name>` (or
  `pipeline deferred close` each item), then run it again. An unreadable `deferred.json` counts as failed.
- It skips a feature whose name already exists in `_archive/`, even as an empty folder. Rename the live folder,
  then run it again.
- The `_` keeps archived features out of tick, `status` (`--all` too) and `queue`.
- A command that takes an archived name says `<name> is archived: <path>` and exits 1. `start`, `pause`,
  `autonomy` and `order` with `--repo` do not check yet: they write the feature's control file first.
- `--after <name>[:NN]` reads the archive when no live folder has the name, so a wait on an archived merged
  feature stays met. A live folder of the same name wins.
- `pipeline gc` compresses the old logs of archived merged steps. It never touches refs or sandboxes by an archived
  feature's name, since a live feature of that name may own them.
- To extend an archived feature, move its folder back to `<repo>/.claude/plans/<name>/` and add steps.

## New machine

- Carry over the config, the App key, each checkout and its `.claude/plans/` (state files included): a step whose
  PR exists resumes, since tick re-polls GitHub.
- Not carried: raw stage logs and unpublished WIP (`refs/pipeline/…` in the clean clone; GitHub only sees a step
  at publish). The compressed `.log.xz` logs sit in `.claude/plans/` and travel with it.
- So one box runs the pipeline at a time; move boxes between steps, not mid-step.

## Host DNS

- Every lookup on the box, sbx VMs' and a self-hosted CI runner's included (sbx is Go and asks `127.0.0.53`), goes
  through the host's resolver.
- A stalling upstream shows as `getaddrinfo ENOTFOUND` in CI logs: the runner reruns such a job when the failed step
  shows it (`CI_NETWORK`), and its GitHub calls retry a failed connect, a broken GET answer or a GET's 5xx twice
  (`GITHUB_RETRY_SECONDS`). A POST or PATCH that may have landed is sent once, except the installation-token POST,
  retried like a GET: a second mint only leaves an unused token that expires within the hour. The clone refresh and
  the push are tried again the same way when git cannot reach GitHub (a push that landed before the reset repeats as
  a no-op). What still fails heals at the step's level ([Troubleshooting](troubleshooting.md)).
- If it happens often, give systemd-resolved public fallback resolvers and serve stale answers
  (`StaleRetentionSec`).

## Recovery

- **A step's work**: the host ref `refs/pipeline/<name>/<NN>` in the clean clone is the truth (and its
  `-pre-rebase-<MMDD>` siblings until the step closes). A VM can always be removed (`sbx rm --force pl-…`); the next
  run recreates it from the ref.

## Tests

```bash
python3 -m unittest discover tests            # runner (fake sbx/claude/pnpm/curl/GitHub), CLI views, adapter, sbx-host, leak check
sandbox/gate.py --repo <checkout>             # live: sbx boundary + the real stage argv (5 tiny Opus calls)
```

Rerun the gate after a `claude` or sbx upgrade or a `STAGES` change.
