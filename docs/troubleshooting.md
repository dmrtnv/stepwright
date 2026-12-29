# Troubleshooting

What each status and message means, and what you do. How the runner works: [How stepwright works](how-it-works.md).

- `paused` means it needs you (a decision, or a fix to the repo, branch, brief or GitHub).
- `ready` waits for something that heals (a slot, usage, a retry, the template) and tick resumes it.
- `pipeline status -v` shows the template, then per step the reason's first line (with the cause appended when that
  line ends in `:`), the `fix:` hint when there is one, and the next command (`status -v`).
- The full reason: `pipeline show <name>`.
- `pipeline tick` lists the steps waiting on you.
- ntfy pings carry the error line, a plan's or a blocked stage's questions (→ the command), and open the PR when
  tapped (CI green, merged).
  - Priority high: it needs you (paused, questions, a review's call, a Claude login that ends within 5 days);
  - default: news (CI green, merged);
  - low: it heals itself (a retry, a usage or memory queue).
  - All stage slots busy is never pinged (status shows the queue).
  - `pipeline upkeep` sends one ping per run: high when a stage failed or the sweep left items open, default when it
    only closed or filed items.

## Status and messages

Each item is the status or message, then what you do.

- `awaiting-approval`, "The plan asks you": `pipeline answer <name>` (or answer under `## Unresolved questions` in
  `plan.md`, `pipeline approve <name>`); your answer goes under the PR's Decisions.
- `awaiting-approval`, "Review round 2 still reports … blocking": read `review-2.md`; `approve` lets respond fix
  them without a third review; the PR's Decisions say "Owner approved: …".
- `paused`, "… blocked: …": fix the cause, write answers under `## Unresolved questions`,
  `pipeline <name> --detach`; a skip or a deleted test file approved after the plan also goes into
  `.pipeline/NN-plan.approved.md`.
- `paused`, "gates red after 2 fix attempts": read the failures (`NN-gates.log`), fix the cause, re-run (2 more
  tries).
- `ready`, "queued: …": nothing: tick retries when a slot, memory or usage frees up.
- `ready`, "queued: usage probe failed: …", or the badge `[stages queue: usage probe failed: …]`: the host's
  `claude` gave no usage reading, so no stage starts. The text names the cause; `pipeline status -v` shows all of it
  in its `usage probe:` line.
  - Run `pipeline doctor` and read its `usage probe` line. It makes the same call.
  - "cannot run claude" or a sign-in message: run `claude -p hi` on the host and fix what it reports.
  - "usage probe gave no usage (exit 1: )": an older runner, whose probe loaded the host's MCP servers:
    `pipeline update`.
  - Tick probes again every 5 minutes, and stages start once a probe gives a reading.
- `ready`, "queued: held (pipeline start <name>)" / "after <other> …" / "drained"; `held: by you` /
  `held: after <other>` in `-v`: yours: `pipeline start <name>` (or `pipeline start` for a drain); an `--after`
  releases itself when the other merges (`next:` says which).
- `held: …` / `after …` refusing a run: the feature is held: `pipeline start <name>` first.
- `ready`, "queued: sbx.service not active": `systemctl --user start sbx.service` (if another daemon holds
  `sandboxd.lock`: the hand-started daemon fix in [Setup notes](how-it-works.md#setup-notes)); tick resumes.
  - Never run `sbx …` by hand while it is down: that autostarts the daemon which blocks the unit.
  - After a docker-sbx upgrade (`/var/log/apt/history.log`) the old daemon keeps running. sbx calls then fail with
    "docker-sbx was upgraded and the daemon is older than the client", until an sbx call with `--force` (the runner
    removes VMs with one) or you replace the daemon. When no VM runs: `systemctl --user restart sbx.service`. Then
    rerun `sandbox/gate.py`.
  - Never run `sbx daemon restart`, which sbx's own errors suggest: it starts a daemon outside the unit's caps.
  - "SBX_NO_TELEMETRY is no longer supported" (sbx 0.57.0 and newer): the unit or your shell still sets the
    variable. Follow the numbered steps in [CHANGELOG.md](../CHANGELOG.md): search it for the variable's name.
- "CI … not a code failure (network: …): rerun n/2": nothing: the failed step shows a failed DNS lookup (CI VMs
  resolve through the host, see [Host DNS](how-it-works.md#host-dns)), or a proxy or registry answering apt or an
  image pull with a 5xx; GitHub reruns it.
- `paused`, "respond-N blocked: … `getaddrinfo ENOTFOUND` …", a fetch's 5xx or a network timeout in a CI job: the
  reruns were spent, an earlier step printed it (only the failed step's output counts), or a timeout left no network
  words in the log: check [Host DNS](how-it-works.md#host-dns), rerun the failed jobs on GitHub, then
  `pipeline <name> --detach`.
- `ready`, "… limit until <time>": nothing: tick resumes after the reset.
- `paused`, "Claude login ended": the Claude login that sbx holds for every VM has ended. It ends about every four
  weeks. The step is not retried.
  1. Run `pipeline login` in a terminal. It opens a Claude session in a sandbox: type `/login`, sign in in the
     browser, then `/exit`. It then repairs every VM the refusal cleared and requeues each paused step.
  2. Check: it prints `claude login: works in <vm>`, a `requeued` line per step, and the new end date. Tick resumes
     each step in the same session.
  - It says "The login still does not work": signing in inside a sandbox is sometimes flaky. Run the
    `pipeline login <vm>` it names, to sign in through another VM.
  - It names a step it left paused: a run held that feature, or the copy failed. Run the `pipeline login <vm>` it
    names. It signs in through the VM that works and copies again.
- If `pipeline login` cannot sign in, do it by hand:
  1. Log in inside the step's VM: `sbx exec -it <vm> -- claude`, then `/login` in the browser, then `/exit`.
  2. Resume the step: `pipeline <name> --detach`. It resumes the same session.
  - Another step paused on it too: the refusal cleared the saved credentials in its VM. Copy the file from the VM
    you logged in through, probe, then resume:
    ```bash
    GOOD=<the VM you logged in through>
    CLEARED=<the other step's VM>
    COPY=$(mktemp -d)
    sbx cp "$GOOD:/home/agent/.claude/.credentials.json" "$COPY/"
    sbx cp "$COPY/.credentials.json" "$CLEARED:/home/agent/.claude/"
    rm -r "$COPY"
    sbx exec "$CLEARED" -- claude -p "reply ok" --max-turns 1 </dev/null
    ```
    Check: the probe prints `ok`. Then run `pipeline <name> --detach` for that feature.
  - Before it ends: [Claude login](#claude-login) shows the date and pings 5 days ahead.
- `ready`, "stopped by the kill switch": `pipeline stop --clear`.
- `ready`, "retrying (n/3) after: …": nothing: tick retries 15 min later; after the 3rd retry it pauses with the
  cause.
- A run log line "git could not reach GitHub (attempt n/3), trying again in …": nothing, the run retries by itself.
  After the 3rd attempt the step takes the "GitHub not answering" path below, or "retrying (n/3) after: asking GitHub
  failed: …" in a stage.
- `done`, "GitHub not answering, tick asks again: …" (`pipeline show`); `paused`,
  "GitHub has not answered for 45 min": nothing while `done`; once paused it does not resume by itself: check
  githubstatus.com, then `pipeline <name> --detach`.
- `ready`, "waiting for template …: build failed (n): …": nothing (tick retries the build every 15 min), or fix the
  cause (`fix:` line) and `pipeline template build`.
- `ready`, "template … missing" (`build: manual`): `pipeline template build` (tick resumes the steps within 5 min).
- "budget" / "timeout": read the stage log; usually the step is too big: split the brief.
- `paused`, "setup in the sandbox … failed …" (after 3 retries): read `NN-setup.log`; check `pipeline.json` setup;
  then `pipeline <name> --detach`.
- `paused`, "setup failed … egress canary" / "sbx policy rm": `sbx policy ls` and the global deny-all policy; then
  `pipeline <name> --detach`.
- `paused`, "sbx create … failed" (after 3 retries): `sbx ls`, `sbx diagnose`, `pipeline template`; then
  `pipeline <name> --detach`.
- "sandbox gone" in status: the VM was removed; the next run recreates it from the host ref.
- "moved after the gates" / "not at the gate-green": re-run: the gates run on what is there now.
- "PR text unsafe" / "secret in …": fix the file or the branch, re-run.
- "CI is red … after N fixes" (": the failure did not move"): read the CI log; fix on the branch yourself, or
  re-run: it fixes again only for a failure no pushed fix was made for, below 5 fixes (no code frame: below 2).
- "CI … ended without a code failure 3 times (…)": a slow or hung test or the runner: check the job's
  `timeout-minutes` (or the runner), re-run it on GitHub, then `pipeline <name>`.
- "CI … auto-rerun is off (the App has Actions: read)": open the PR's run, "Re-run failed jobs", then
  `pipeline <name>`.
- "CI … did not run: GitHub Actions billing": fix the org's Actions billing or spending limit, re-run on GitHub,
  then `pipeline <name>`.
- "CI … GitHub refused the rerun (…)": re-run the job on GitHub, then `pipeline <name>`.
- "respond-K blocked: … not caused by this branch": a network failure in the failed step is rerun by itself (≤2×);
  this one wasn't (no DNS words or fetch 5xx in the failed step), or the reruns were spent: rerun the failed job on
  GitHub, then `pipeline <name>` (asks CI again).
- "PR #n now points at …: someone else pushed": review and merge it yourself (tick sees the merge and starts the
  next step), or push the named commit back and re-run.
- "PR #n was closed unmerged": reopen it and re-run, or delete the feature folder (a note "sbx rm … failed": remove
  the sandbox first).
- `[running?]`: the run died; tick or `pipeline <name> --detach` resumes it (a VM it left running is stopped first;
  sbx itself stops a VM 30 s after its last session).
- `paused`, "interrupted (Ctrl+C, SIGTERM or a closed terminal)": `pipeline <name> --detach` (a background run no
  closed terminal stops).
- "the GitHub App key … missing / mode": `pipeline doctor` (its `app key` line) or `pipeline prove-app`
  diagnoses it.

## Claude login

`pipeline status -v` prints a `claude login:` line, and `pipeline doctor` a `claude login` line, with when the Claude
login ends. Each stage start reads the date in the step's VM. Claude gives the end as a 3-day range, and the line
shows its first day.

- `ends <date> (N days)`: nothing to do yet. Doctor shows it as PASS, even in the last 5 days.
- The ping "Claude login ends <date> (N days): sign in again before then" arrives once, high priority, when 5 days or
  fewer remain. A ping ntfy lost is not sent again: `status -v` and doctor still show the date. Sign in again before
  the date (`pipeline login` opens no session while the login works):
  1. Pick a step VM with stages left: `sbx ls` lists them.
  2. Run `sbx exec -it <vm> -- claude`, then `/login` in the browser, then `/exit`.
  3. Run `pipeline login <vm>` with that VM. It reads and stores the new date.
  4. Check: the `claude login` line it prints shows a later date.
- `ends about <date> (N days)`: `pipeline login` signed you in, but the date could not be read. It stored 27 days
  from the sign-in as an estimate. The next stage start that reads a date replaces it.
- `<date> has passed (renewed since, or ended)`: while stages still run, the login was renewed and no stage has read
  the new date yet. A stage that pauses as "Claude login ended" means it did end: follow that entry under
  [Status and messages](#status-and-messages).
- `end date unknown (read at a stage start in the VM the login ran in)`: no stage start has read a date yet. The
  date shows after the next stage start. Doctor shows these last two as SKIP, not counted.
- The date is kept in `~/.local/state/pipeline/claude-login.json` and only moves forward: a VM where an older login
  ran never moves it back. If it shows a date you know is wrong, delete that file: the next stage start in the VM the
  login ran in reads the date again.
