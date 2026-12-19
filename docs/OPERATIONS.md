# OPERATIONS — Slack Archive Toolkit

Operational procedures, failure modes, and recurring maintenance for running the
toolkit. For architecture see [DESIGN.md](DESIGN.md); for first-time setup see
[README.md](../README.md) "Getting Started"; for slackdump-specific behaviour see
[references/slackdump-cli-notes.md](references/slackdump-cli-notes.md).

---

## Authorization / Session Lifecycle

This is the operation that needs the most recurring attention, because Slack sessions
**expire** and every backup depends on them.

### Auth model

The toolkit authenticates to Slack as **you**, using a browser session (`xoxc-` client
token + `xoxd-` `d` cookie) — **not** a bot or app token. Consequences:

- **No Slack admin rights and no app install are required** — you only need to be a
  logged-in member of each workspace.
- **Sessions expire** (Slack's schedule, or on password change / sign-out). When they
  do, `slackdump` calls fail with `authentication details expired, relogin is
  necessary`. This is expected and periodic, not a bug.
- **Re-auth is inherently interactive.** slackdump's automated re-login (*EZ-Login
  3000*) is **not supported on this OS** (headless Linux/WSL2) — and even where it runs,
  Slack login requires a human (password / SSO / 2FA). A machine cannot silently
  re-authenticate; a person must complete the login once per expiry. (A durable bot/app
  token would avoid this but requires per-workspace app install/admin approval — a
  deliberate tradeoff not taken; see the decision discussion in bd `SlackBackup-fac`.)

### Where the secrets live

| Secret | Location | Persisted? |
|--------|----------|-----------|
| `xoxc-` tokens (per workspace) | `~/.slackdump-tokens.json` (`{workspace: token}`) | Yes (on disk, in `$HOME`) |
| slackdump session (`.bin`) | `~/.cache/slackdump/<workspace>.bin` | Yes (slackdump's own store) |
| `xoxd-` `d` cookie | passed inline to slackdump at register time | **No** — never written by this project (it's sensitive and short-lived) |

None of these ever belong in the repo — see `.gitignore`'s "Secrets" section.

### 1. Initial registration

First-time setup for a workspace is documented in [README.md](../README.md) "Getting
Started" §1–2: capture token + cookie from the browser, merge tokens into
`~/.slackdump-tokens.json`, then:

```bash
./slackbackup workspace register <workspace> <xoxd-cookie>
./slackbackup workspace list          # known vs. registered status
```

### 2. Detecting expiry

- **Automatically, on each scheduled run (Wed and Sat via the NUUTS rotation):** `scripts/nightly-backup-digest.sh` runs a pre-flight
  (`scripts/preflight-auth.sh`) *before* the backup and lists any stale workspaces at
  the **top** of `~/slack-backups/nightly.log`, so expiries are announced up front
  rather than discovered channel-by-channel mid-run.
- **On demand:**

  ```bash
  ./scripts/preflight-auth.sh channels.json
  ```

  Probes every workspace the backup targets (`slackdump list channels -member-only
  -workspace <ws>`) and prints which need re-auth. Always exits 0 — it never blocks a
  run.

### 3. Re-authenticating an expired workspace

Two supported methods — both need you to log in through a browser (no admin required):

**A. Streamlined helper (recommended) — `scripts/auth-refresh/`**

Reads both the `xoxc` token (localStorage) and the HttpOnly `xoxd` cookie (cookie jar,
which a bookmarklet cannot reach) from a persistent Chromium profile, prompting login
**only** for the workspaces that actually expired, then re-registers each in one pass.

```bash
cd scripts/auth-refresh
npm install            # one-time; reuses the cached ms-playwright Chromium, no download
npm run refresh        # browser opens only for stale workspaces; log in, press ENTER
npm run refresh:dry    # print the slackdump commands instead of running them
```

Set the persistent-profile path once in `.envrc`:
`export SLACKDUMP_AUTH_PROFILE="$HOME/.cache/slackdump-auth-profile"`. See
[scripts/auth-refresh/README.md](../scripts/auth-refresh/README.md) for details.

**B. Manual (always available)**

Repeat the browser capture from README §1 (a fresh cookie, and a fresh token if it
rotated), then re-run `./slackbackup workspace register <workspace> <xoxd-cookie>`. Use
this if Node/Playwright isn't set up.

### 4. Preventing expiry (headless keep-alive)

Slack invalidates a session by **rotating** the shared cookie forward, not by hitting
its expiry timestamp (the cookie's own `expires` attribute is ~13 months out, yet
slackdump sessions die in ~2–3 weeks). A browser follows the rotation automatically;
slackdump keeps a static snapshot and falls behind. `scripts/auth-refresh/keepalive.sh`
(`refresh-auth.mjs --keepalive`) closes that gap: headlessly, on a schedule, it loads
Slack on the persistent profile — keeping the session active and picking up any
rotation — then re-captures the current cookie + tokens and re-registers every
workspace present in the profile. No prompts.

It is wired into `nightly-backup-digest.sh` (before the pre-flight and backup), so a
running nightly job keeps credentials fresh with no human involvement. Requirements: the
persistent profile must still be logged in (a hard logout — password change / forced
sign-out — drops back to interactive §3), and the cadence must beat Slack's inactivity
window (a twice-weekly run, Wed and Sat, is comfortably inside the observed ~2–3 week expiry).

### Failure modes

| Symptom | Cause | Recovery |
|---------|-------|----------|
| `authentication details expired, relogin is necessary` | Session (cookie/token) expired | Re-auth (§3) |
| `EZ-Login 3000 is not supported on this OS` | slackdump's automated login is unavailable on headless Linux/WSL2 | Expected — re-auth interactively (§3), do not rely on auto-login |
| `004 (Authentication Error)` during `backup run` | One workspace's session died; run continues for the rest (see commit `7834c07`) | Check the pre-flight banner; re-auth the named workspace |
| `flag provided but not defined: -w` | Wrong flag — the workspace flag is `-workspace`, not `-w` | Use `-workspace <name>` (see slackdump-cli-notes) |
| Pre-flight reports a workspace as "error" (not "stale") | Probe failed for a non-auth reason (network, slackdump missing) | Check connectivity / `slackdump` on PATH |

---

## Nightly Backup

`scripts/nightly-backup-digest.sh` is invoked by the NUUTS-Shell rotation (single Windows Scheduled Task
"NUUTS Rotation", 00:05 daily; the Wednesday and Saturday slices run this script unchanged under a 3 h timeout —
see NUUTS-Shell `scripts/nightly/README-weekly.md`). The former `SlackArchiveToolkit-Nightly` 2am task is disabled.
The rotation parses this run's section of `~/slack-backups/nightly.log` and shows failures (non-zero step exit,
missing finish marker, expired or probe-failed workspaces) in its login notice. The script itself still appends
everything to `~/slack-backups/nightly.log` and can still be run by hand. In order, each run:

| # | Step | Notes |
|---|------|-------|
| 0 | Copy the canonical LLM context pack into `~/slack-exports/llm-context/` | Individually uploadable Project-knowledge files live under `docs/llm-context/uploads/`; `project-instructions.md` and `session-preamble.md` are pasted, while `prompts/*.md` are selected by an operator. [docs/llm-context/README.md](llm-context/README.md) is the upload and validation guide for both one-off sessions and ChatGPT Projects. The legacy per-file prompt/context docs were retired in `sat-ejk.5` per [ADR-0008](adr/0008-llm-context-pack-decomposition.md). Local edits made under `~/slack-exports/` **are overwritten every night** — edit the copy in `docs/` |
| 1 | `scripts/auth-refresh/keepalive.sh` — headless credential keep-alive (§4) | Non-fatal; a hard logout still needs interactive `npm run refresh` |
| 2 | `scripts/preflight-auth.sh channels.json` — stale-session banner (§2) | Informational, always exits 0 |
| 3 | `./slackbackup channel register <one workspace> '*'` — pick up newly-created public channels | **One workspace per night**, rotating — see below |
| 4 | `./slackbackup backup run channels.json ~/slack-backups` | Subject to the tiered cadence filter, below |
| 5 | `./slackbackup private register-matching '*' --private-file private.json` — discover/prune tracked `kind=dm` conversations (never touches opted-in private channels) | Cheap member-only tier only; see `docs/DESIGN-dms.md` |
| 5a | `./slackbackup private report-untracked '*'` — a shell script: per private channel the account belongs to that is in neither `private.json` nor `channels.json`, a comment (with recent activity on Wednesday) and the exact `private add` command | Informational; see §Private channels |
| 6 | `./slackbackup backup run private.json ~/slack-backups` | Same `backup_logic.run()` as step 4, pointed at `private.json` |
| 7 | `./slackbackup export digest --jobs jobs/*.json` — one digest (plus optional user roster and `files_out` sidecar) per report job, including `jobs/f3-private-digest.json` | Job files are gitignored; see `docs/DESIGN-export.md` §Report jobs and `docs/DESIGN-dms.md` |
| 7a | `./slackbackup export prune --apply` — thin `~/slack-exports` to the newest digest per report month (older ones from the last 14 days go to `previous/`) | Non-fatal; exit code logged as `export prune exited N`; never touches `~/slack-backups`; see §Pruning old export snapshots |

There is deliberately **no blanket `export digest` / `export users` step** any more: every real
recipient is described by a job file in `jobs/`, and the blanket run duplicated that work at full
cost. Both remain available as manual commands when needed.

The script deliberately does **not** `set -e`: a single workspace or channel failure — or the
keep-alive itself — must not stop the rest of the run. Each step's exit code is echoed into the
log (`----- <step> exited N -----`) rather than acted on.

### Thread re-scan schedule and one-time backfill (sat-ax0)

`resume` also re-reads threads so late replies to old threads are captured (see
`docs/DESIGN.md` §Thread re-scan on resume). `backup run --thread-scan recent` (default) re-reads
threads with a reply in the last 90 days (`slackdump.STALE_THREAD_WINDOW`); `--thread-scan full`
re-reads every known thread. `scripts/nightly-backup-digest.sh` picks `full` when
`~/slack-backups/.last-full-thread-sweep` (the date of the last successful full sweep) is missing
or 30+ days old, `recent` otherwise, for both the channels.json and private.json runs (helper:
`scripts/lib/thread_scan_helpers.sh`). The file is written only when the channels.json backup run
exits 0, so a failed or missed sweep retries on the next scheduled run, and a manual run never
triggers one by accident. **To force a sweep:** delete the file, or run
`./slackbackup backup run channels.json ~/slack-backups --thread-scan full` by hand (a manual run
does not update the file). A post-resume `tools dedupe` failure is non-fatal but logged as
`WARNING dedupe failed` and counted as `N dedupe failure(s)` in the end-of-run summary. A full sweep
of a channel with ~80 threads takes ~70s; `RESUME_TIMEOUT_SECONDS`
(1 hour) is ample.

**One-time backfill (operator-run)** for archives created before this change, which are missing
~9% of replies on busy channels:

```bash
./slackbackup backup run channels.json ~/slack-backups --thread-scan full
./slackbackup backup run private.json ~/slack-backups --thread-scan full
./slackbackup export digest --archive-root ~/slack-backups --jobs "jobs/*.json"   # regenerate digests
```

`--thread-scan full` bypasses the tiered cadence filter (below), so every tracked channel is
resumed in that run, including dormant ones.

### Nightly channel registration (all workspaces, every night)

Step 3 exists because a newly-created public channel is otherwise invisible to the backup until a
human notices and registers it by hand (the motivating case: `disc-it` went un-backed-up for weeks
in `f3pugetsound`). `channel_logic.register_matching` skips private, archived,
`shuttered*`-named, and already-registered channels when deciding what to *add*. It also *prunes*
`channels.json` (sat-21k): an already-tracked channel that's now archived, or missing entirely
from that workspace's full-tier scan (only when the scan came back complete, not truncated), is
removed and reported as `channel register: removed ... — archived|missing`. `shuttered*`-named
channels are exempt from pruning (deliberate manual retention). Pruning never deletes or touches
the channel's local archive on disk — only its `channels.json` entry, so it stops being backed up
nightly but its history stays put.

The cost is the **full** (non-`-member-only`) catalog listing it must do per workspace to know
what exists — flagged in `docs/references/slackdump-cli-notes.md` as potentially minutes per
workspace and rate-limit-prone, with no cheaper "just the new ones" API. This originally motivated
scanning only one workspace per night (`day-of-year mod <workspace count>`), re-scanning each
roughly weekly. Measured in practice it's actually ~1.5–2 minutes per workspace, not "several" —
cheap enough across all 9 registered workspaces that the script now scans every workspace every
night (`./slackbackup channel register '*' '*'`), so a newly-created channel shows up in the very
next run instead of waiting up to a week for its rotation slot. Already-registered lines are
filtered out of the log to keep it readable.

To force a scan of a specific workspace immediately:

```bash
./slackbackup channel register <workspace> '*' --channels-file channels.json
```

### Private channels, DMs and the private register (sat-060)

`private.json` (gitignored) holds DMs/group DMs (`kind: dm`, added and pruned by the nightly
`private register-matching`) and private channels the operator opted in to (`kind:
private_channel`). Public channel registration still skips private channels. Each night
`private report-untracked` prints a shell script in `nightly.log`: a comment per private channel
the account belongs to that is in neither file, then its opt-in command. On Wednesday's run it adds
recent activity (90 days; one small slackdump call per channel, nothing kept):

```
# f3kirkland / some-channel (C0123ABC) - 4 messages in 90d, last 2026-11-29
./slackbackup private add f3kirkland C0123ABC --private-file private.json
```

Copy the lines you want into a file (or all of them) and run it with `sh`, or run
`./slackbackup private report-untracked '*' --activity | sh` to opt in every channel; the channel is then backed up by the nightly `backup run private.json`
step and appears in `f3-private-digest`, never in a public digest. `private add` refuses a public
channel, a channel the account is not a member of, and one already tracked. To stop tracking,
remove the entry from `private.json` by hand (the archive on disk is kept). `dm` is a deprecated
alias of `private`.

**One-time migration** (from `dms.json`/`jobs/f3-dm-digest.json`; run once, after review):

```bash
python3 scripts/migrate-to-private.py --dry-run     # preview
python3 scripts/migrate-to-private.py               # apply
```

It converts `dms.json` to `private.json` with `kind`, moves `admin-itqs` (f3pugetsound) from
`channels.json` into `private.json`, and renames the job file and its output names to
`f3-private-*`. Archive directories are not moved. Existing `f3-dm-*` files in `~/slack-exports`
stay as history; past public digests keep `admin-itqs`. Do not run it while the nightly job runs.
The first `f3-private-digest` run starts a fresh `f3-private-files.json` sidecar; the old
`f3-dm-files.json` is not carried over.

### Repairing catalog membership flags (sat-55f)

The fast tier only ever promotes a channel to `member`; nothing demotes it. If member flags are
wrong (sat-55f (truncated full listing): slackdump's shared channel cache served full listings to
`-member-only` calls, marking every channel a member), recompute them from one fresh member-only
listing per workspace:

```bash
./slackbackup catalog rebuild-membership <workspace> [<workspace> ...]
```

Cheap (two member-only API calls each); prints `members <before> -> <after>`. It refuses, leaving
the catalog unchanged, if the workspace has no catalog yet or the two listings are empty or
disagree (a truncated read would otherwise demote real members). It takes no lock: don't run it
while a nightly backup is running.

### Stopping an in-progress run

`scripts/stop-nightly-backup.sh` (bd `sat-b9b`) stops a running
`nightly-backup-digest.sh` and verifies the stop, instead of hand-walking `ps`/`kill`
across the wrapper, whichever `slackbackup` stage is active (`backup run` or
`export digest`), and any orphaned `slackdump` child (archive/resume/dedupe/convert) —
the wrapper doesn't propagate `SIGTERM` to that child itself.

```bash
./scripts/stop-nightly-backup.sh                 # defaults: wrapper at
                                                   # scripts/nightly-backup-digest.sh,
                                                   # archive root ~/slack-backups
./scripts/stop-nightly-backup.sh --grace-seconds 10   # tune the SIGTERM grace window
./scripts/stop-nightly-backup.sh --wrapper-script <path> --archive-root <dir>  # non-default paths
```

What it does, in order:

1. Finds the running wrapper by its exact script path (not a name substring, which could
   catch an unrelated process) — reports cleanly and exits 0 if none is running.
2. Walks the full process tree under it by parentage (`pgrep -P`, recursively — not
   `pgrep -f slackdump`, which risks matching an unrelated concurrent process),
   captured *before* any signal is sent, since a dead parent's children are reparented
   and no longer discoverable via their original parent.
3. Sends `SIGTERM` to the wrapper, then to anything in the tree still alive after a
   bounded poll (not a blind `sleep N`).
4. Sends `SIGKILL` to anything still alive after a further bounded grace period
   (`--grace-seconds`, default 5s per phase — ~15s worst case end to end).
5. Verifies via `kill -0` that nothing in the tree remains, then scans every
   `<workspace>/.<channel>.lock` file under the archive root
   (`src/slackbackup/channel_lock.py`): a lock whose pid is still alive is flagged as a
   live holder needing manual attention (should not normally happen right after this
   script's own kill pass); a lock whose pid is dead is reported informationally and
   left in place — reclaim-by-liveness (`channel_lock()`) handles it automatically on
   the next use, so this script never deletes lock files.

Prints one final `STATUS:` line: stopped cleanly (nothing was running, or `SIGTERM`
alone was enough), force-killed (some process needed `SIGKILL`, but the run is
confirmed fully stopped), or a live lock holder / a process that survived `SIGKILL` —
either of which needs manual attention (exit codes 1 and 2 respectively; see the
script's own `--help` for details).

### Tiered cadence (why most channels are "skipped" nightly)

`backup run` no longer opens slackdump for every tracked channel each night. A cadence
filter (`backup_logic.should_check_tonight`, table `BACKUP_CADENCE_TIERS` in
`backup_logic.py`) skips dormant and empty channels on nights they are not due: active
channels (last post < 8 wk) stay nightly, 8–12 wk go every other day, and > 12 wk / empty
channels every 10 days, deterministically staggered so a tier never all runs on one night.
The run summary line reports the not-due skip count. This is safe — the max 10-day cadence
is far inside Slack's ~90-day retention, so a skipped channel that suddenly gets traffic is
still re-checked while every post is live. To force a full sweep regardless of cadence, run
`backup run` with `-f/--full`. To retune, edit the single `BACKUP_CADENCE_TIERS` constant.
Deleting a workspace's catalog resets `last_checked`, so the next run checks everything once.

### Recovering catalog recency after an interrupted run

`backup run` stamps `last_posted`/`registered_at`/`last_checked` per channel as it goes, so an
interrupted run leaves the catalog partially stale. `backup sync-catalog` rebuilds those recency
fields from **local archives only** — no Slack API calls, safe to run any time:

```bash
./slackbackup backup sync-catalog channels.json ~/slack-backups
```

### The `files_out` sidecar is not disposable output

Everything under `~/slack-exports/` is regenerable from the archive **except** a job's `files_out`
sidecar. It is cumulative across runs: each run merges into the existing document and carries
forward files whose source has since aged out of Slack's ~90-day retention or whose channel fell
outside that run's selectors. Deleting it discards records the archive can no longer reproduce.
A corrupt/unreadable sidecar is logged and treated as absent (the job still completes), which
means a truncated file silently restarts the history — back it up with the digests, and check the
`N files -> <path>` log line for an unexpected drop. See `docs/DESIGN-export.md` §`files_out`
sidecar.

### Pruning old export snapshots

`~/slack-exports` is the upload set for an LLM, so it should hold about one digest per report month per job.
The nightly script runs `./slackbackup export prune --apply` right after the digest step (non-fatal). By hand,
`./slackbackup export prune` is a dry run that lists what would be deleted or moved; add `--apply` to act.
Retention: per (prefix, report month) the newest valid digest stays at the top level (the upload set; when it is
partial, the newest complete one stays too). Any other snapshot from the last 14 days is moved to
`~/slack-exports/previous/` (rollback only, never upload it); older ones are deleted, in `previous/` too. A newer
file found in `previous/` is moved back up, and re-running changes nothing. Same for the dated `f3-private-digest-{as_of}`. Old `f3-dm-*` files are history and are left alone. Dated
users snapshots go once the fixed `{prefix}-users.json` exists. The fixed `{prefix}-files.json` sidecar and its
`.prev.json` are never deleted. Old dated `-files-{as_of}` snapshots are removed only by an explicit
`export prune --apply --include-files` (not part of the nightly run), and only when the fixed sidecar parses.
It exits 1 and deletes nothing in a group that has no valid snapshot. Details: docs/DESIGN-export.md §Snapshot Retention.

### Job output naming and the one-time migration (sat-3to)

Jobs (gitignored `jobs/*.json`) write `out` as `{prefix}-digest-{month}.{as_of}.json`, `users_out` as the fixed
`{prefix}-users.json` and `files_out` as the fixed `{prefix}-files.json` (the previous sidecar is kept as
`{prefix}-files.prev.json`). Split jobs set `"months": N` (and `"days": null`) for a whole-month window; assume
free-plan workspaces (~90 days of history), so older months are final. `export digest --all-months` rebuilds every
month once (paid-workspace exception, or after a schema change). `load_job` rejects `{month}` or any other
placeholder in `users_out`/`files_out`.

**Cutover (ordered; sat-3to).** The new `load_job` rejects `{month}` in `users_out`/`files_out`, and the live
`jobs/f3-pugetsound.json` has exactly that. **Pulling this code without swapping the job files makes the
f3-pugetsound job fail** (it is skipped with a "unsupported placeholder" error; the other jobs would still run but
write the old names). So do these in order:

1. Make sure no nightly run is in flight (and none is due until step 4 finishes).
2. Merge/pull the code.
3. Swap the job files in `jobs/*.json` for the new ones (fixed `users_out`/`files_out`, `{month}.{as_of}` digest
   `out`, `"months": N`; see the table above and docs/DESIGN-export.md §Report jobs). `jobs/` is gitignored, so this is a
   manual edit.
4. `uv run python scripts/migrate-export-names.py` (dry run: review the renames, `STRAY` and `LEFTOVER` lines), then
   `uv run python scripts/migrate-export-names.py --apply`. It renames the old `{as_of}-{month}` digests and the
   newest users/files snapshot per prefix (for `f3-pugetsound`, the literal `...-users-{month}.json` /
   `...-files-{month}.json`) to the fixed names. It never overwrites an existing target and never deletes. Strays
   (e.g. `f3-dm-digest-f3nation-2026-09-05.json`, the old month-named `f3-pugetsound-{users,files}-2026-08.json`)
   are only reported; remove by hand if unwanted.
5. `./slackbackup export prune` (dry run: lists deletes and moves), then `./slackbackup export prune --apply`. Afterwards the
   top level of `~/slack-exports` holds one digest per month per job (select-all upload); `previous/` holds rollback copies. Add `--include-files` once to
   clear old dated `-files-{as_of}` snapshots after confirming each fixed sidecar exists.

## Regional newsletter (sat-ju3)

Generates one Markdown newsletter for a chosen region from the monthly digests in
`~/slack-exports` (read-only). Manual command only, not part of the nightly job. Design:
docs/DESIGN-newsletter.md (§3.6: model registry, keys, call report). `scripts/newsletter.py ...` and
`./slackbackup newsletter build ...` take the same flags.

### Run

```bash
scripts/newsletter.py --region kirkland --dry-run     # free, offline: package size, prompt, report
scripts/newsletter.py --region kirkland               # one paid call, default model
scripts/newsletter.py --region kirkland --llm sonnet5.5    # cheaper model (registry alias)
scripts/newsletter.py --region kirkland --llm fake:echo    # no-cost wiring test
scripts/newsletter.py --list-models                        # registry: prices, flags, key set/missing
```

Regions: pugetsound, kirkland, redmond, cascades, seattle, northsea, tundra (keys of
`config/newsletter-regions.json`). Always dry-run first: it prints the estimated input tokens and
writes the package for inspection. Every run (dry or not) prints the estimate line to stderr before
any call, and a real run prints the summary line after it:

```
llm estimate: anthropic:claude-opus-5-5 | in ~148,710 tok, out <= 32,000 tok | input $0.59, worst case $1.23 (prices as of 2026-09-30)
llm: anthropic:claude-opus-5-5 | in 151,234 (est ~148,710, +1.7%), out 9,876 | cost $0.80 | 120.3s | retries 0 | stop end_turn
```

The estimate uses the provider's calibrated `chars_per_token` from `config/llm-models.json`
(2.0; the budget bounds actual tokens). A model whose context window is smaller than the budget
gets it capped (printed note; e.g. haiku → 160,000); if primary/core still does not fit the run
stops before any call. Worst case = estimated input plus all `max_output_tokens` (32000).

Personal details: real names in display-name parentheses, emails, phone numbers and street
addresses outside event/calendar channels are removed from the package; a reply containing an
email, phone number or any removed string is rejected (exit 2, `.rejected.md`, masked findings).
Review the `.rejected.md`; rerun or edit by hand. Details: docs/DESIGN-newsletter.md §2.10. Actual tokens come from the
provider's usage; cost is computed from `config/llm-models.json`. Unpriced models and `fake:` show
`n/a`. Both records are in `.report.json` (`estimate`, `call`); the summary is also appended to
`llm-calls.jsonl` as `{"record": "summary", ...}`.

### Comparing models (quality vs cost)

Each run with `--tag model` writes `newsletter-{region}-{to}.{model}.md` (+ `.report.json`), so
runs do not overwrite each other. One paid call per model; check `--list-models` for key status
first (rows with `key ...=missing` will fail with an auth error naming the variable).

```bash
for m in $(scripts/newsletter.py --list-models | awk 'NR>1 && $NF ~ /=set$/ {print $1}'); do
  scripts/newsletter.py --region kirkland --llm "$m" --tag model --force || echo "FAILED $m"
done
jq -r '[.llm, .call.input_tokens, .call.output_tokens, .call.cost_usd, .call.wall_s, .exit_code] | @tsv' \
  ~/slack-exports/newsletters/newsletter-kirkland-*.*.report.json
```

Running all 21 models costs roughly the sum of each model's worst case (dry-run each with
`--llm M --dry-run` to see it); `gpt-6-astra` and `claude-opus-5` are the most expensive.
`gpt-5.5-pro` has no price (cost n/a). Keep the whole loop to models you mean to compare.

### Flags

| Flag | Meaning |
|------|---------|
| `--region KEY` | Required. Priority region. |
| `--llm SPEC` | `provider:model` or a registry id/alias (`--list-models`): anthropic, openai, google (Gemini), `fake:echo`, `fake:file=<path>`, `openai:<model>@https://host/v1` for an unregistered compatible endpoint. A model the registry lacks is refused with the available list. Default: `$SLACKBACKUP_LLM`, else config `llm.default`. |
| `--list-models` | Print the registry and exit (no `--region` needed). |
| `--tag TAG` | Insert `.TAG` into every output name; `--tag model` uses the model slug. |
| `--days N` / `--to YYYY-MM-DD` | Window length (default 30) and end (default: date of the newest post). |
| `--effort low..max` | Sent only to models flagged `effort` in the registry (Claude Opus/Sonnet 5.x); dropped for others (default config `llm.effort`, `high`). |
| `--budget-tokens N` | Input budget (default 150000); lowest-priority messages are trimmed to fit, primary/core never. |
| `--exports-dir`, `--config`, `--out-dir` | Override digest dir, config file, output dir. |
| `--dry-run` | No LLM call. |
| `--force` | Overwrite an existing newsletter for the region/date. Without it a rerun exits 1 before any call. |
| `--allow-link-strip` | De-link unknown URLs and publish instead of rejecting. |

### Exit codes

| Exit | Meaning |
|------|---------|
| 0 | Newsletter written (or dry run done). |
| 1 | Failure: bad config/region, no digest for the window, primary/core over budget, output exists without `--force`, LLM error, truncated reply (`*.partial.md` kept). |
| 2 | Link check failed: output saved as `newsletter-{region}-{to}.rejected.md`, findings in the report and stderr. Review, then rerun or use `--allow-link-strip`. |

### Outputs

Directory `~/slack-exports/newsletters/` (outside the repo; not touched by `export prune` or the
nightly `llm-context/` rebuild). Files, with `{to}` the window end date:

| File | Content |
|------|---------|
| `newsletter-{region}-{to}.md` | The newsletter (the deliverable). |
| `newsletter-{region}-{to}.report.json` | Window, files used, per-channel dispositions, trimming, estimated and actual tokens, validation findings, warnings. |
| `newsletter-{region}-{to}.input.json` | Dry run only: the exact package that would be sent. |
| `newsletter-{region}-{to}.system.md` | Dry run only: the rendered system prompt. |
| `newsletter-{region}-{to}.rejected.md` / `.partial.md` | Failure artefacts (exit 2 / truncated). |
| `llm-calls.jsonl` | One line per call attempt (provider, model, sizes, timing) plus one `record: summary` line per successful call (tokens, cost, retries); never prompt or reply text. |

The package contains Slack message text. A real (non-fake) run sends it to the chosen provider.

### Credentials and environment

Keys are read from the environment at call time: `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`,
`GEMINI_API_KEY` (the `key_env` of each provider in `config/llm-models.json`). Unset variables are
filled from `~/.config/llmcall/keys.env` (override `$LLMCALL_KEYS_FILE`): `NAME=value` lines, mode
600, outside the repo; an exported variable wins. Set up once (values copied from AudioScribe's
`.env`, never printed):

```bash
mkdir -p ~/.config/llmcall && chmod 700 ~/.config/llmcall
umask 077; src=~/proj/AudioScribe/.env
for p in ANTHROPIC OPENAI GEMINI; do grep "^AUDIOSCRIBE_${p}_API_KEY=" "$src" | sed "s/^AUDIOSCRIBE_//"; done \
  > ~/.config/llmcall/keys.env && chmod 600 ~/.config/llmcall/keys.env
scripts/newsletter.py --list-models    # key column shows set/missing only
```

Without `ANTHROPIC_API_KEY`, Anthropic falls back to the SDK's own credentials (`ant auth login`);
OpenAI and Gemini models require their key. Nothing is read from repo config files. `SLACKBACKUP_LLM`
sets the default `provider:model`. `LLMCALL_OFFLINE=1` makes every provider except `fake`
fail before any SDK import (the test suite sets it; set it yourself to rehearse safely).
Run with the uv1 venv python (`scripts/newsletter.py` uses it); `uv run` has no environment here.

### Editing `config/newsletter-regions.json`

Closed key set: unknown keys are errors. Per region: `workspace`, `label`, `nearby` (ordered
list of region keys; order is also trim priority). The nearby-region graph is a geographic guess
(decision D1 in docs/DESIGN-newsletter.md §8) and needs operator confirmation: edit the `nearby`
lists, keeping every key a defined region. Channel globs live under `channels` (`core`, `ao`,
`bot_log`, `exclude`); `window_days`, `budget_tokens`, `max_output_tokens`, `limits` and
`llm.{default,effort}` are the other tunables. The prompt template is
`docs/llm-context/prompts/newsletter-regional.md`.

### Switching LLM

Per run: `--llm provider:model`. Per shell: `export SLACKBACKUP_LLM=anthropic:claude-sonnet-5-5`.
Permanently: `llm.default` in the config.
