# ADR-0010: Digest v7 Adds `kind` and `participants` to Channel Records

Status: Accepted
Date: 2026-12-07

## Context

sat-060 puts DMs, group DMs and opted-in private channels in one private register (`private.json`)
and one private digest (`f3-private-digest`), separate from the public channel digests. Inside that
digest a consumer must tell a DM from a private channel from a public one, and look a conversation
up by person: a DM's archive name carries one opaque user id (`dm-<userid>`) and the digest only
had `participant_count`. The register name is the archive directory slug, so a `private-` name
prefix would move archive directories; the type is carried in a field instead.

## Decision

`export digest` output becomes `schema_version: "slack-llm-digest-v7"`. Every `channels[]` record
gains:

- `kind`: `dm` (1:1 and group DMs), `private_channel`, or `public_channel`. Taken from the
  register entry; absent in the register, a DM-shaped entry (id `D*`, name `dm-*`/`mpdm-*`) is `dm`
  and anything else `public_channel`.
- `participants` (only `dm` and `private_channel` records): sorted user ids of every author of a
  message anywhere in the conversation's local archive (not limited to `export_scope`), plus the
  counterpart id of a 1:1 DM named `dm-<userid>`. Each id is added to the workspace's `user_index`.

Register names are unchanged.

## Consequences

- Purely additive (ADR-0001 convention), so a v6 reader that ignores unknown keys keeps working;
  the version is bumped so consumers can tell which records carry `kind`.
- Old registers and digests without the fields still load: `kind` is derived, `participants` is
  treated as absent.
- `participants` lists archive authors, so a member who never posted is not listed (the 1:1
  counterpart excepted).
- `docs/llm-context/uploads/ingestion-contract.md` is updated with the schema (ADR-0008).
