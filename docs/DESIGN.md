# DESIGN — Slack Archive Toolkit

## Solution Strategy

This is a local-only Python CLI (`./slackbackup`, package `src/slackbackup/`). There is no
server, no scheduled cloud job, and no GitHub Actions workflow — those were an earlier design
(see `git log` before the Python rewrite) and have been fully superseded. The only scheduling
that exists is operator-controlled: an optional nightly Windows Task Scheduler job
(`scripts/nightly-backup-digest.sh`) that just invokes the same CLI a human would type — auth
keep-alive, auth pre-flight, one workspace's channel re-registration scan, `backup run`, then the
report-job digests (see `docs/OPERATIONS.md` §Nightly Backup for the exact sequence).

**This app never talks to the Slack API directly.** Confirmed by inspection — there is no
`requests`/`urllib`/`httpx` import anywhere in `src/slackbackup/`, and every Slack-facing
operation is a subprocess call to the third-party `slackdump` binary, all of them funneled
through one module, `src/slackbackup/slackdump.py` ("every call to the binary in this project
goes through here" — its own docstring). If a future change needs a new Slack capability, it
either already exists as a `slackdump` subcommand, or it's out of scope until `slackdump` adds
it — this project does not implement its own Slack API client.

What `slackdump` (the binary) owns, end to end:
- Authentication/session handling (`workspace import`, browser cookie + per-workspace token).
- Talking to the real Slack Web API: pagination, rate-limit backoff/retry, the wire format.
- Per-channel durable storage: its own `slackdump.sqlite` archive format, and the incremental
  `archive`/`resume` lifecycle (see Known Gaps in `docs/references/slackdump-cli-notes.md` for
  the two confirmed footguns: the inline `resume -dedupe` flag deletes thread-root rows, and
  `archive` over an *existing* directory duplicates data — both are why this app's own
  orchestration logic exists, see Building Block View). The standalone `tools dedupe -mode
  message-key -execute` command does not have the thread-root bug (verified SlackBackup-9hq) and
  runs automatically after every resume to clean up the duplicate rows `resume`'s lookback window
  re-inserts each cycle.
- Rendering an archive to the documented, stable **Slack Export** JSON format (`convert -f
  export`) and to channel/message listings (`list channels`, `search messages`, `search files`).

What this app adds on top — all pure Python, zero Slack API calls of their own, operating only
on `slackdump`'s output and on small JSON files this app maintains itself:
- **Channel tracking** (`channel_logic.py`) — `channels.json` is a deliberately minimal join-key
  list (`{id, name, workspace}`); decides whether to register one channel by exact name, or to
  bulk-discover every new public channel matching a glob across a workspace glob
  (`register_matching`), filtering out private/archived/`shuttered*`-named channels. The same
  call also prunes already-tracked channels that have since become archived or dropped out of a
  complete full-tier scan entirely (`shuttered*` exempt) — see `docs/DESIGN-files.md` §Pruning
  archived/missing channels.
- **Private register** (`private_logic.py`) — DMs, group DMs and opted-in private channels, in a
  deliberately *separate* file (`private.json`, `{id, name, workspace, kind}`; formerly `dms.json`)
  rather than a flag inside `channels.json` — see `docs/DESIGN-dms.md`.
- **Catalog** (`catalog_logic.py`) — a persistent, refreshable cache over `slackdump list
  channels`, two-tier (cheap member-only vs. expensive full), storing both Slack-mirrored fields
  (description — topic-else-purpose — plus raw `topic`/`purpose`, creator, created, is_private,
  is_archived) and fields this app derives and owns outright: `registered_at` (when *we* started
  tracking a channel), `last_posted` (the real last-message timestamp, only ever set once a backup
  actually finds message data), and `last_checked`/`last_action` (the cadence filter's own
  bookkeeping).
- **Backup orchestration** (`backup_logic.py`) — decides `archive` vs. `resume` per channel from
  *local* state (does a non-empty local archive already exist), auto-heals a channel stuck on an
  unresumable empty archive (wipe + fresh `archive`, never `archive`-over-existing per the
  documented footgun above), and processes a multi-channel run most-recently-active-first *within*
  each workspace but **interleaved across** workspaces (`_interleave_by_workspace`), because
  Slack's rate limit is per-workspace — spreading calls lets one workspace's bucket refill while
  another is being worked. A workspace whose catalog warm-up fails (expired session) is dropped
  from the run rather than aborting it. An optional `--workspace`/`--channel` comma-separated glob
  selector pair narrows a run to a subset of `channels.json` before any of this. A
  **tiered cadence filter** (`should_check_tonight`, table `BACKUP_CADENCE_TIERS`) then skips
  dormant/empty channels on non-due nights: cadence is keyed off `last_posted` age (active nightly,
  older tiers every 2–10 days), staggered by a stable hash of the channel id so a tier never all
  fires on one night, with `last_checked` as a downtime backstop. Skips are a pure catalog lookup —
  the channel's sqlite is never opened. Safe because the max 10-day cadence sits far inside Slack's
  ~90-day retention. `-full` bypasses the filter entirely.
- **Export pipeline** (`export_logic.py`) — read-only products built from the archive + catalog,
  detailed in `docs/DESIGN-export.md`: bounded per-channel-month JSON, a cross-workspace digest
  (`slack-llm-digest-v7`, with per-channel context and file/Canvas metadata — see §Files &
  Canvases in `docs/DESIGN-export.md`), a companion **`files_out` sidecar** carrying the extracted
  file text the digest itself no longer embeds (v2, cumulative across runs, slimmed to omit
  routine unsupported-media records — see ADR-0004/ADR-0006), a full
  user-profile roster, and operator-owned report jobs (`--jobs`). F3-specific leadership tagging is
  delegated to a pluggable handler (`handlers/`), keeping the engine general-purpose.
- **Untracked-channel digest** (`channel_digest_logic.py`) — an on-demand tool that archives
  channels by glob and writes a merge-aware JSON digest of surviving messages/files/orphaned
  Canvases, for content outside `channels.json` — see `docs/DESIGN-files.md`. Not in the nightly
  cadence.
- **Search** (`search_logic.py`) — the one capability that *does* make a live call per
  invocation (`slackdump search messages`), rendered to one HTML report.

This project's git history was squashed to a single initial commit before going public, to avoid
publishing now-removed `channels-T*.txt` files that mapped DM channel IDs to user IDs (mild PII).
The repo and its issue tracker (`bd`) otherwise keep full normal history from that point forward.

---

## Data Flow

```mermaid
flowchart LR
    subgraph Slack["Slack (cloud)"]
        API["Slack Web API"]
    end

    subgraph Bin["slackdump binary (3rd-party — github.com/rusq/slackdump)"]
        SD["workspace import/select/list · list channels\narchive · resume · convert -f export\nsearch messages · search files"]
    end

    subgraph App["this app — src/slackbackup/"]
        SDPY["slackdump.py\n(the only subprocess boundary)"]
        WSL["workspace_logic.py"]
        CHL["channel_logic.py"]
        DML["private_logic.py"]
        CATL["catalog_logic.py"]
        BKL["backup_logic.py"]
        EXPL["export_logic.py"]
        SRCHL["search_logic.py"]
    end

    subgraph Disk["Local files this app reads/writes"]
        TOK["~/.slackdump-tokens.json\n(xoxc- tokens, gitignored)"]
        CHJSON["channels.json\n(repo root — tracked-channel list)"]
        DMJSON["private.json\n(repo root — DMs + opted-in private channels, gitignored)"]
        CACHE["~/.cache/slackbackup/\n&lt;workspace&gt;.catalog.json"]
        ARCH["~/slack-backups/&lt;workspace&gt;/&lt;channel&gt;/\nslackdump.sqlite + __uploads/"]
        OUT["~/slack-exports/*.json\n(digest · files_out sidecar · user roster)\nsearch-results.html"]
    end

    API <-->|HTTPS, browser session cookie| SD
    SD <-->|subprocess: argv in, stdout/JSON out| SDPY

    SDPY --> WSL
    SDPY --> CHL
    SDPY --> DML
    SDPY --> CATL
    SDPY --> BKL
    SDPY --> EXPL
    SDPY --> SRCHL

    WSL <--> TOK
    CHL <--> CHJSON
    CHL --> CATL
    DML <--> DMJSON
    CATL <--> CACHE
    BKL --> CHJSON
    BKL --> DMJSON
    BKL --> CATL
    BKL <--> ARCH
    EXPL --> CHJSON
    EXPL --> DMJSON
    EXPL --> CATL
    EXPL <--> ARCH
    EXPL --> OUT
    SRCHL --> OUT
```

Reading this diagram: every arrow that touches `API` passes only through the `slackdump`
binary — no module in `App` ever points at `Slack` directly. `slackdump.py` is the single choke
point between this app and the binary; every other module calls *it*, never the binary directly
(enforced by convention, not code — see `catalog_logic.py`'s own docstring: "No code outside
this module should call `slackdump.list_channels()` directly," and the same pattern holds for
every other `slackdump.*` function).

---

## Concurrency: per-channel locking & subprocess timeouts

Two mechanisms (SlackBackup sat-7k9, sat-hh0), added after a nightly run stalled for hours
multiple times in a row (`~/slack-backups/nightly.log`, 2026-08-05→06 and 2026-08-08→09: a
channel's resume/dedupe step logs, then the next log line is 20+ hours later at the *next*
night's cron fire):

- **`channel_lock.py`** — an exclusive pidfile lock, one per channel directory, stored as a
  *sibling* of it (`<workspace_dir>/.<channel_slug>.lock`) rather than inside it, so it survives
  a `shutil.rmtree` of the channel directory itself (the empty-archive auto-heal path does
  exactly this while the lock is held). Locked at channel granularity, not workspace or
  archive-root — the channel directory is the actual unit of file conflict (one
  `slackdump.sqlite` + `__uploads`/`__bot-images`), and a coarser lock would block unrelated
  concurrent work for no reason (e.g. nightly grinding through one workspace's channels
  shouldn't stop a manual mid-day run against a different channel). A lock left behind by a dead
  process is detected via `os.kill(pid, 0)` (not file age — a suspended WSL2 host can make a
  live process's lock look hours "old" by mtime alone) and reclaimed automatically. Every tool
  that touches a channel directory acquires it: `backup_logic.backup_channel` (archive/resume +
  dedupe + bot-image backfill share one acquisition), `scripts/backfill-bot-images-existing-
  archives.py`, and every `export_logic.py` call site that invokes `convert_export`
  (`build_digest`, `gather_and_shard_digest_data`, `build_user_profiles`) plus the single-channel
  `export monthly` CLI. Batch loops (`backup_logic.run`, the export digest builders) treat a
  lock conflict as a soft skip — logged, counted, and the batch continues — the same way they
  already handle `slackdump.SlackdumpError`; the one-shot `export monthly` CLI has nowhere to
  skip to, so it reports the conflict and exits non-zero instead.
- **Subprocess timeouts** (`slackdump.py`: `ARCHIVE_TIMEOUT_SECONDS`, `RESUME_TIMEOUT_SECONDS`,
  `DEDUPE_TIMEOUT_SECONDS`) — bound how long an `archive`/`resume`/`tools dedupe` subprocess call
  is allowed to run before it's killed and the call fails with `SlackdumpError` (a normal,
  already-handled failure mode for every existing caller). Necessary even with the lock in
  place: the lock alone doesn't help if nothing ever releases it because the process holding it
  hung forever. Directly motivated by an observed case: `tools dedupe -mode message-key -execute`
  pegged at 100% CPU for 24+ minutes on a 966-message channel (a channel of similar size deduped
  in 185s for comparison) — a genuine algorithmic hang in `slackdump` itself, not I/O-blocked.
  `dedupe` (local sqlite-only, no network) gets a tight bound; `archive`/`resume` (real network
  I/O + file downloads, can legitimately run long on a channel's first-ever full history) get
  generous ones.
- **Thread re-scan on resume** (`slackdump.resume(thread_scan=...)`, `backup run --thread-scan
  {recent,full}`, sat-ax0) — plain `resume` never fetches late non-broadcast replies to threads
  older than its 1-week lookback. Every resume now runs `resume -channel-users -threads`;
  `recent` (default) adds `-skip-stale-threads p90d` (`slackdump.STALE_THREAD_WINDOW`: threads
  whose latest reply is within 90 days are re-read), `full` omits the filter and re-reads every
  known thread, catching revived dormant threads. The nightly script uses `full` when
  `$ARCHIVE_ROOT/.last-full-thread-sweep` is missing or 30+ days old (stamped only after a
  successful channels.json run, so failures retry; delete the file to force one), for both the
  channels.json and private.json runs. `--thread-scan full` also
  **bypasses the tiered cadence filter** in `backup_logic.run()` (like `-f`), so dormant channels
  are not skipped on a sweep or backfill. First-time `archive` and the sat-zg9 reconcile path
  (fresh archive into a temp dir, then copy new messages) already fetch threads and take no
  `thread_scan`. See
  `docs/references/slackdump-cli-notes.md` for the measured behaviour.
- **CHANNEL_USER fast-path dedupe** (`backup_logic._dedupe_channel_user_fast`, SlackBackup
  sat-ece) — even with the timeout above, `tools dedupe -mode message-key -execute` still hit
  `DEDUPE_TIMEOUT_SECONDS` and got killed on channels whose `CHANNEL_USER` table has grown very
  large (100k+ rows — observed 2026-08-09 on f3nation/3rd-f at 245,975 rows, f3nation/1st-f at
  263,310, f3nation/comz-nation at 162,690; channels under ~20k rows deduped fine in seconds).
  Root cause, confirmed by reading `slackdump`'s Go source
  (`internal/chunk/backend/dbase/repository/dedupe.go`): its dedupe SQL writes every join
  NULL-safe (`A.col = B.col OR (A.col IS NULL AND B.col IS NULL)`) to generically support
  entities with nullable key columns, which defeats SQLite's ability to use an index seek. Our
  `CHANNEL_USER` table's key columns (`CHANNEL_ID`, `USER_ID`) are `NOT NULL` in our schema, so
  that NULL-safety is unneeded overhead — a plain-equality query against the same table finished
  in 85ms against 245,975 rows in manual testing, vs. 900s+ via the CLI. `_dedupe_quietly` now
  runs a direct-SQL dedupe of `CHANNEL_USER` (group by `(CHANNEL_ID, USER_ID)`, keep only the row
  with `MAX(CHUNK_ID)` per group) *before* calling `slackdump.dedupe()`, so by the time the CLI's
  own `CHANNEL_USER` pass runs the table has already shrunk to its real (non-duplicated) size —
  `slackdump` has no per-table flag to skip `CHANNEL_USER` outright (checked via `slackdump help
  tools dedupe`), so keeping that pass cheap is what actually avoids the timeout, not skipping
  the CLI call. `MESSAGE`/`S_USER`/`CHANNEL`/`FILE` are deliberately left to the CLI, unreimplemented — those tables have stayed fast in every real archive observed so far. Not implemented
  (cosmetic, not correctness-critical): slackdump's own dedupe also prunes now-empty `CHUNK` rows
  that referenced purely-duplicate `CHANNEL_USER` rows (`prunableChunkIDs`/`deleteChunksByID` in
  its Go source) — the CLI dedupe that still runs afterward covers `CHUNK` pruning for the tables
  it fully owns.

---

## Building Block View

### Level 1 — Module responsibilities

| Module | Responsibility | Calls `slackdump.py`? |
|--------|----------------|------------------------|
| `slackdump.py` | Sole subprocess boundary to the `slackdump` binary. Every other module calls *this*, never `subprocess` directly. `archive`/`resume`/`tools dedupe` each pass a bounded timeout (see Concurrency, above) - a stuck subprocess is killed and raises `SlackdumpError` rather than hanging forever. | — (is the boundary) |
| `channel_lock.py` | Exclusive per-channel pidfile lock shared by every tool that touches a channel directory (see Concurrency, above). | No |
| `workspace_logic.py` | Registers a workspace session: looks up its `xoxc-` token in `~/.slackdump-tokens.json`, combines with a freshly-pasted `xoxd-` cookie, hands both to `slackdump workspace import`. | Yes |
| `channel_logic.py` | `channels.json` load/save/validate; single-channel registration by exact name (via the catalog); bulk glob- or comma-list-based discovery of new public channels (`register_matching`) with private/archived/`shuttered*` filtering; stamps `registered_at` in the catalog the moment a channel is first tracked; the same call also prunes already-tracked channels that are now archived or missing from a complete full-tier scan (`shuttered*` exempt, truncated scans never trigger a missing-prune — sat-21k). | No (via `catalog_logic`) |
| `private_logic.py` | `private.json` (private counterpart of `channels.json`, same shape plus `kind`, reusing `channel_logic.load`/`save`/`validate` directly) — nightly discovery/pruning of `kind=dm` entries via `slackdump.list_dms()` (member-only tier), the untracked-private-channel report and the opt-in `private add` (member-only catalog). See `docs/DESIGN-dms.md`. | Yes (`list_dms`, `select_workspace_or_die`; catalog fast tier) |
| `catalog_logic.py` | Owns the only call site for `slackdump.list_channels()`. Two-tier cache (fast member-only / expensive full) persisted to `~/.cache/slackbackup/<workspace>.catalog.json`. Also owns `registered_at`/`last_posted`/`effective_recency` — fields with no Slack-API source at all, purely this app's own bookkeeping. | Yes |
| `backup_logic.py` | Per-channel `archive`-vs-`resume` decision from local archive state; empty-archive auto-heal; updates `last_posted` and writes the `.last_backup` seal stamp after a successful backup; optional `--workspace`/`--channel` subset selectors; orders a multi-channel run by `effective_recency` within a workspace and interleaves across workspaces (`_interleave_by_workspace`) to spread per-workspace rate-limit pressure; tiered cadence filter (`should_check_tonight`) that skips not-due dormant/empty channels and records `last_checked`/`last_action`; `sync_catalog_from_local` (CLI `backup sync-catalog`) backfills `last_posted`/`registered_at` from local archives only, no API calls, for use after an interrupted run; timestamped logging + per-workspace progress + run summary. `backup_channel` acquires `channel_lock` for the whole archive/resume/dedupe/bot-image-backfill sequence; `run`'s per-channel loop treats a lock conflict as a soft skip, same as `SlackdumpError` (see Concurrency, above). `_dedupe_quietly` runs a direct-SQL `CHANNEL_USER` fast-path dedupe (`_dedupe_channel_user_fast`, sat-ece) before the CLI's `tools dedupe` call — see Concurrency, above. | Yes |
| `export_logic.py` | Read-only derived products from the archive + catalog (see `docs/DESIGN-export.md`): bounded monthly export, cross-workspace digest, user-profile roster, and report-job (`--jobs`) loading/path-templating. General-purpose: all F3-specific leadership logic is delegated to a pluggable handler (`handlers/`), not inline. Reads `slackdump.sqlite` directly only for the `FILE` table (channel-level files/Canvases have no message anchor and never appear in the message-export); everything else goes through the documented `convert -f export` boundary. Also owns the `files_out` sidecar's build/merge (`merge_files_out`), which keeps extracted file text out of the digest document itself. Every `convert_export` call site acquires `channel_lock` first and treats a conflict as a soft skip (`"locked"` channel/workspace status, alongside the existing `"missing_archive"`) - see Concurrency, above. | Yes (`convert_export` only) |
| `handlers/` (`__init__.py`, `f3.py`) | Region/workspace-specific digest processing pulled out of `export_logic.py`. `f3.py` holds every F3 title/role regex + leadership rollup behind a two-function protocol (`annotate_profile`, `build_leadership`); `__init__.py` is the registry (`get`/`NAMES`). Selected via `export digest --leadership-handler` or a job's `leadership_handler` field — see `docs/DESIGN-export.md`. | No |
| `channel_digest_logic.py` | On-demand `channel-digest run`: archives channels matching an fnmatch glob (e.g. `shuttered-*`, untracked) and writes/merges a schema-versioned (`slack-channel-digest-v2`) JSON of surviving messages/files/orphaned Canvases — for recovering content outside `channels.json`. Not in the nightly cadence — see `docs/DESIGN-files.md`. | Yes (`archive` + `convert_export`) |
| `search_logic.py` | Cross-workspace live message search → one HTML report. The only capability that makes a real API call on every invocation, no caching. | Yes |
| `files_logic.py` | Summarizes an existing `index.json`. The producers (`files fetch`/`files index`) are **not yet ported** — see `docs/DESIGN-files.md` — this module only consumes whatever schema they'd produce. | No |
| `selector_logic.py` | Shared comma-separated-list + glob matching (`matches_selector`/`split_selector_list` for workspace/channel selectors; `expand_path_selector` for `--jobs` filesystem-path expansion). | No |
| `cli.py` / `backup.py` / `channel.py` / `catalog.py` / `export.py` / `search.py` / `workspace.py` / `files.py` / `channel_digest.py` | Argparse wiring only — each non-`*_logic.py` module registers its subcommands and translates CLI args into a `*_logic` call. No business logic lives here. | No |

### Level 2 — Local storage

| Location | Owner | Contents | Disposable? |
|----------|-------|----------|-------------|
| `~/.slackdump-tokens.json` | Operator (manual) | `{workspace: xoxc-token}` — gitignored, lives outside the repo | No — re-acquiring a token is a manual browser step |
| `channels.json` (repo root) | `channel_logic.py` | `[{id, name, workspace}, ...]` — the tracked-channel list, intentionally minimal | No — this *is* the configuration |
| `private.json` (repo root) | `private_logic.py` | `[{id, name, workspace, kind}, ...]` — `kind` is `dm` or `private_channel`; same shape as `channels.json` plus `kind`, kept in a separate file/gitignore entry given its higher PII sensitivity (see `docs/DESIGN-dms.md`) | No — this *is* the configuration |
| `~/.cache/slackbackup/<workspace>.catalog.json` | `catalog_logic.py` | Per-channel: member/name/description/topic/purpose/is_private/is_archived/creator/created (Slack-mirrored; `description` is topic-else-purpose, `topic`/`purpose` are also kept raw) + registered_at/last_posted/last_checked/last_action (this app's own) | **Yes** — deleting it just forces a rebuild via `list channels` on next use; `registered_at`/`last_posted`/`last_checked` history is lost (cadence resets to "check everything once"), not catastrophic |
| `~/slack-backups/<workspace>/<channel>/slackdump.sqlite` (+`__uploads/`) | `slackdump` binary, orchestrated by `backup_logic.py` | The durable source of truth — full message history + downloaded file blobs | **No** — this is the actual backup; nothing else replaces it |
| `~/slack-exports/*.json`, `search-results.html` | `export_logic.py` / `search_logic.py` | Digests, the `files_out` sidecar, user rosters, monthly exports, search reports — all derived from the archive + catalog | Mostly — the digest/roster/search outputs are pure output. The **`files_out` sidecar is the one exception**: each run merges into the existing document and carries forward files whose source has since aged out of Slack's retention, so deleting it loses history the archive can no longer reproduce (see `docs/DESIGN-export.md` §`files_out` sidecar) |

---

## Known Gaps & Recommendations

| Gap | Assessment | Recommendation |
|-----|-----------|-----------------|
| `files fetch`/`files index` not ported to Python | Designed in `docs/DESIGN-files.md`, implemented as shell (`scripts/fetch-files.sh`, `scripts/build-file-index.sh`) but never ported — `files.py`'s handlers still raise `NotImplementedError`. | Port when the cross-channel file-harvesting use case is actually needed; `files_logic.py`'s `summarize()` already works against whatever `index.json` they'd produce. |
| What happens if `archive` is killed mid-fetch is unverified | Each channel's own state is self-healing across a clean stop/restart (idempotent per-channel archive/resume), but an interrupted `archive` call's partial-write behavior hasn't been tested against the real binary. | Worth a real test before relying on "Ctrl-C anytime" as a hard guarantee for a long multi-channel `backup run`. |
| No alerting on a failed unattended run | The nightly Windows Task Scheduler job logs to `~/slack-backups/nightly.log`, but nothing notifies the operator if it fails — failure is silent until someone checks. | Add a simple failure notification (e.g. a check that fails loudly, or a notification step) if unattended reliability becomes a real concern. |

---

## References

| Document | Covers |
|----------|--------|
| `docs/CONTEXT.md` | Purpose, capabilities, use cases, non-goals |
| `docs/DESIGN-export.md` | `export monthly`/`export digest`/`export users` — schemas, sealing, leadership inference, file content extraction, the `files_out` sidecar, report jobs |
| `docs/OPERATIONS.md` | Auth/session lifecycle, the nightly job's exact step sequence, cadence and catalog recovery |
| `docs/adr/` | Digest schema decisions — v2 additive evidence (0001), v3 condensation (0002), deterministic mentions identity (0003), v4 files sidecar (0004) |
| `docs/DESIGN-files.md` | Channel catalog (implemented) + Canvas/file harvesting (designed, not yet ported) |
| `docs/DESIGN-dms.md` | Private register (DMs, group DMs, opted-in private channels), backup, and the cross-workspace `f3-private-digest` |
| `docs/references/slackdump-cli-notes.md` | slackdump CLI behavior/cost/gotchas confirmed empirically — read before re-deriving anything about how slackdump itself behaves |
| slackdump | https://github.com/rusq/slackdump — CLI flags, auth, output formats |
