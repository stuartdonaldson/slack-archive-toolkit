# DESIGN — Private Register: DMs, Group DMs and Opted-in Private Channels

Companion to `docs/DESIGN.md` (channel backup) and `docs/DESIGN-export.md` (export/digest
pipeline; schema authority). Covers the `private` CLI group (`private.py`/`private_logic.py`,
formerly `dm`/`dm_logic.py`, sat-5dr then sat-060) and how private conversations flow through the
*existing*, unmodified backup and export pipelines via a separate tracked-list file.

## Why private conversations are kept apart

`slackdump.py`'s `list_channels()` deliberately filters DM conversations out of every channel
listing (see its docstring): a plain 1:1 DM (`is_im`, blank name, `D`-prefixed id) and a group DM
(`is_mpim`, Slack-given name `mpdm-<user>--<user>--...-N`, embedding every participant's real
username) are privacy-sensitive in a way an ordinary channel is not. Private channels the archive
account belongs to are the same class: they must never reach the public channel digests. This
project's git history was squashed once to purge an earlier DM-id→user-id mapping, so the design
keeps the same PII discipline (separate storage, gitignored, never mixed into `channels.json`).

## Solution Strategy: a second tracked-list file, with `kind`

`channels.json` is `[{id, name, workspace}, ...]`, consumed by `backup_logic.run()` and
`export_logic.select_channels()`/`build_digest()` with no awareness of what a "channel" is beyond
that shape. Private conversations are tracked in a **separate file, `private.json`** (renamed from
`dms.json`, sat-060), in the same shape plus a `kind`. `backup_logic.run()`, `select_channels()`,
`build_digest()` and `build_user_profiles()` take either file unchanged, and no public digest can
contain a private conversation because it is never in `channels.json`. There is no exclusion
filter to write or get wrong.

### `kind`

| `kind` | Meaning | Entered by |
|--------|---------|------------|
| `dm` | 1:1 DM (name `dm-<userid>`) or group DM (`mpdm-...`) | `private register-matching` (auto, nightly) |
| `private_channel` | Private channel the account is a member of | `private add` (opt-in only) |
| `public_channel` | `channels.json` entries; field optional there | `channel register` |

`channel_logic.entry_kind()` derives a missing kind: id `D*` or name `mpdm-*` → `dm` (a `dm-` name alone never makes a DM);
otherwise `private_channel` when loading `private.json` (`private_logic.load`) and
`public_channel` elsewhere. `channel_logic.validate()` rejects an unknown `kind` value. The
register `name` is the archive directory slug (`backup_logic.channel_dir()`) and is never renamed;
`kind` carries the type. The digest carries `kind` and `participants` per channel record (see
`docs/DESIGN-export.md`, v7, and `docs/adr/0010-digest-v7-conversation-kind-and-participants.md`).

## `private_logic.py`

- **`register_matching(workspace_glob, private_file, include_group=True)`** mirrors
  `channel_logic.register_matching()`'s add/prune shape for `kind=dm` only.
  - Discovery always uses the cheap **member-only** tier (`slackdump.list_dms()`); no full-tier
    scan, no rate-limit risk. A 1:1 DM's blank name is synthesized as `dm-<other-user-id>`.
  - Pruning removes a tracked `kind=dm` entry absent from a fresh listing (reason `missing`).
    **`kind=private_channel` entries are never pruned or modified**: they are absent from the DM
    listing by construction. `--no-group` tracks 1:1 DMs only.
- **`untracked_private_channels(workspace_glob, private_file, channels_file)`** lists every
  catalog entry with `member=True` and `is_private=True` (fast tier) in neither file. The nightly
  script prints them via `private report-untracked` as a runnable `/bin/sh` script on stdout
  (sat-ate): per channel a comment line `# <ws> / <name> (<id>)` then
  `./slackbackup private add <ws> <id> --private-file private.json`, shell-quoted, so
  `report-untracked | sh` opts everything in. Count and progress go to stderr. With `--activity`
  (`--activity-days`, default 90; nightly passes it on Wednesday only) `attach_activity()` probes each
  channel with one `slackdump archive -time-from` into a throwaway directory (`probe_activity()`,
  nothing kept) and the comment gains `- N messages in 90d, last YYYY-MM-DD` / `- no messages in
  90d` / `- activity unknown`; channels with recent messages sort first. The window bounds what
  is visible: "no messages in 90d" does not say how long ago the last post was.
  This is separate from `channel_logic.register_matching()`, which still skips private channels
  with reason `private`.
- **`add(workspace, query, private_file, channels_file)`** (`private add <ws> <name|id>`) resolves
  against the member-only catalog and appends a `kind=private_channel` entry. It refuses a public
  channel, a non-member or unknown channel, an ambiguous name, and a channel already in either
  file. It never auto-registers: opt-in is the only path.

`dm` remains a deprecated alias of the `private` group (prints a notice on stderr), and
`--dms-file` an alias of `--private-file`.

## Storage: `private.json`, gitignored

Same location convention as `channels.json` (repo root), gitignored for the same reason, with
higher PII sensitivity (a 1:1 entry's name embeds a user id; a group entry's name embeds every
participant's username). `dms.json` stays in `.gitignore` until the migration has run.

## Backup and export — reused, not extended

```
./slackbackup private register-matching '*' --private-file private.json
./slackbackup private report-untracked '*' --private-file private.json --channels-file channels.json
./slackbackup private add f3pugetsound C0123ABC --private-file private.json    # opt in
./slackbackup backup run private.json ~/slack-backups
```

The nightly script (`scripts/nightly-backup-digest.sh`) runs `private register-matching`,
`private report-untracked`, then `backup run private.json` right after the channel equivalents;
the existing `export digest --jobs jobs/*.json` step picks up `jobs/f3-private-digest.json`
(gitignored, like every other real job file).

`jobs/f3-private-digest.json` (replaces `jobs/f3-dm-digest.json`; sat-3to naming and prune rules):

```jsonc
{
  "type": "digest",
  "channels_file": "private.json",
  "workspaces": ["*"],
  "days": null,
  "split_by_month": false,
  "out": "~/slack-exports/f3-private-digest-{as_of}.json",
  "users_out": "~/slack-exports/f3-private-users.json",
  "files_out": "~/slack-exports/f3-private-files.json",
  "leadership_handler": "none"
}
```

Existing `f3-dm-*` outputs in `~/slack-exports` stay in place as history; `export prune` ignores
that prefix (`prune_logic.FROZEN_PREFIXES`). Past public digests keep `admin-itqs` (no scrubbing).

## Migration (one time)

`scripts/migrate-to-private.py [--dry-run]` (paths default to the repo's `dms.json`,
`private.json`, `channels.json`, `jobs/`):

1. `dms.json` → `private.json`, adding `kind` (names and ids unchanged, so `~/slack-backups` is not
   touched).
2. Moves `f3pugetsound/admin-itqs` from `channels.json` into `private.json` as
   `private_channel` (`--move-from-channels WORKSPACE/NAME`, repeatable).
3. `jobs/f3-dm-digest.json` → `jobs/f3-private-digest.json` with `channels_file` and the
   `out`/`users_out`/`files_out` names renamed.

A target is written and re-read before its source is changed or deleted; it refuses when both an
old and a new file exist; re-running after success is a no-op. `~/slack-exports` is not touched.

## Test plan

**Unit** (`tests/test_slackdump.py`, `tests/test_private_logic.py`, `tests/test_private_register.py`,
`tests/test_private_cli.py`, `tests/test_export_kind.py`, `tests/test_migrate_to_private.py`,
`tests/test_prune_logic.py`):

1. `list_dms()` extracts `is_im` and `is_mpim`/`mpdm-` entries from the shared raw listing, always
   member-only; `include_group=False` excludes group DMs.
2. `register_matching()` discovers DMs with `kind=dm`, synthesizes 1:1 names, skips tracked
   entries, prunes only `kind=dm` entries (opted-in and old-shape private channels survive), and
   skips unregistered workspaces.
3. Old-shape (`dms.json`) entries load with a derived kind and still validate.
4. `private add` appends; refuses public, non-member, unknown and already-tracked channels.
5. The untracked report excludes tracked, public and non-member channels, and prints the copyable
   command.
6. Digest records carry `kind`; `dm`/`private_channel` records carry `participants` (archive
   authors across the whole archive plus the 1:1 counterpart), including the sharded and `--resume`
   paths.
7. Migration dry-run changes nothing; apply migrates all three items; re-run is a no-op; a failed
   target write leaves every source intact.

**Not separately tested** (by design): `backup_logic.run()` and `select_channels()` against
`private.json`; nothing in this feature adds a branch to them.
