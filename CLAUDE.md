# CLAUDE.md — Slack Backup

**Tier:** Standard
**Standards:** docs/framework/doc-standard.md _(read-only — do not edit)_

<!-- Framework sections — managed by the framework.
     On framework upgrade, replace from ## Reading Order through ## Memory System
     with the updated content from the CLAUDE.md template. Preserve all sections
     above this comment and any project-specific sections added below. -->
## Reading Order
1. Current state — `bd prime` _(auto-loaded when bd in use)_
2. CONTEXT.md — purpose, capabilities, use cases
3. DESIGN.md — architecture, modules
4. docs/adr/ — why key decisions were made
5. docs/references/ _(optional)_ — external document summaries

## Document Map
| Content | Default Location |
|---------|---------|
| Purpose, capabilities | docs/CONTEXT.md |
| Quality goals, stakeholders | docs/CONTEXT.md |
| Glossary | docs/CONTEXT.md |
| Architecture, modules, data model | docs/DESIGN.md |
| Deployment, configuration, failure modes | docs/OPERATIONS.md |
| Authorization / session re-auth workflow | docs/OPERATIONS.md §Authorization |
| Current state | `bd ready` |
| Identified work | bd |
| Technical decisions | docs/adr/ |
| External doc summaries | docs/references/ _(optional)_ |

## Placement Rules
- New capabilities → docs/CONTEXT.md §Core Capabilities + use case if actor-driven
- Architecture changes → docs/DESIGN.md + affected diagrams
- New risk identified → `bd remember`
- Operational changes → docs/OPERATIONS.md
- Resolved decisions → docs/adr/
- New terms → docs/CONTEXT.md §Glossary

## Maintenance Protocol

Claude does not monitor documents between sessions, detect drift, or update documents
without explicit instruction.

- At session start or phase transition: run `/session-start-check`
- After any code or architecture change: run `/doc-trigger-check`
- To trigger a state review: "review project state before we start"

## Memory System _(when bd is in use)_
| System | Scope | Use for |
|--------|-------|---------|
| `bd remember` / `bd memories` | Project-scoped | Project rationale, design decisions, process insights — travels with the repo |
| MEMORY.md (auto-memory) | User-scoped | User preferences, cross-project style conventions |

Do not use MEMORY.md for project rationale. Do not use `bd remember` for user preferences.

## Design Documents (project-specific)

This project has split `docs/DESIGN.md` by capability rather than keeping one
monolithic file — check all of these, not just `docs/DESIGN.md`:

| Document | Covers |
|----------|--------|
| docs/DESIGN.md | Per-channel message backup (archive/resume, channels.json) |
| docs/DESIGN-export.md | Monthly JSON export of an archived channel |
| docs/DESIGN-files.md | Channel catalog + canvas/file harvesting — **designed, not yet implemented** |
| docs/DESIGN-dms.md | Private register (`private.json`: DMs, group DMs, opted-in private channels), backup, and the cross-workspace `f3-private-digest` |
| docs/DESIGN-newsletter.md | Region-specific newsletter generator (`newsletter build`) and the provider-neutral `src/llmcall/` LLM call package — **implemented (scripts/newsletter.py; slackbackup newsletter build pending W5)** |
| docs/references/slackdump-cli-notes.md | slackdump CLI behavior/cost/gotchas — check before re-deriving anything about how slackdump itself behaves |

A digest/profile/sidecar schema change (docs/DESIGN-export.md is the schema authority) requires
a matching update to docs/llm-context/uploads/ingestion-contract.md — it is the consumer-facing restatement
of that schema for the LLM context pack and must not drift from it (see
docs/adr/0008-llm-context-pack-decomposition.md).

## Before Implementing (interim, project-scoped)

_Added 2026-08-09 per docs/lessons-learned/resolved/2026-08-09-subagent-dispatch-missed-related-code-search.md.
This is a project-scoped interim mitigation, not the durable fix — the same root causes are
tracked globally at /mnt/c/dev/DevStandard/docs/lessons-learned/2026-07-20-duplicated-call-site-logic-not-flagged-by-any-gate.md
(a second, independent project hit the same gap; see that file's 2026-08-09 addendum). When that
global work lands (implementation-gate / simplify skill update), re-derive whether this section is
still needed or can be removed in favor of the upstream fix._

- **Search before you write.** Before implementing new logic, grep this codebase for existing
  functions/modules doing something similar (especially in the same file). If you find a close
  match, extend/refactor it or explicitly note in the implementation why a separate function is
  warranted — don't add a second copy of a pattern you can see and name.
- **Review dispatched work before reporting it done.** When implementation work is delegated to a
  subagent (background Agent dispatch), run this project's `code-review` (or `simplify`) skill
  against the resulting diff before presenting that work to the user as complete. A subagent's own
  "tests pass" self-report is not a substitute for an independent reuse/simplification pass.

<!-- BEGIN BEADS INTEGRATION v:1 profile:minimal hash:6ffdf896 -->
## Beads Issue Tracker

This project uses **bd (beads)** for issue tracking. Run `bd prime` to see full workflow context and commands.

### Quick Reference

```bash
bd ready              # Find available work
bd show <id>          # View issue details
bd update <id> --claim  # Claim work
bd close <id>         # Complete work
```

### Rules

- Use `bd` for ALL task tracking — do NOT use TodoWrite, TaskCreate, or markdown TODO lists
- Run `bd prime` for detailed command reference and session close protocol
- Use `bd remember` for project knowledge; MEMORY.md holds user-scoped preferences only. Canonical table: `bd` skill §Memory Ownership (`$DEVSTANDARD/dot-claude/skills/bd/SKILL.md`)

**Architecture in one line:** issues live in a local Dolt DB; sync uses `refs/dolt/data` on your git remote; `.beads/issues.jsonl` is a passive export. See https://github.com/gastownhall/beads/blob/main/docs/core-concepts/sync-concepts.md for details and anti-patterns.

## Agent Context Profiles

The managed Beads block is task-tracking guidance, not permission to override repository, user, or orchestrator instructions.

- **Conservative (default)**: Use `bd` for task tracking. Do not run git commits, git pushes, or Dolt remote sync unless explicitly asked. At handoff, report changed files, validation, and suggested next commands.
- **Minimal**: Keep tool instruction files as pointers to `bd prime`; use the same conservative git policy unless active instructions say otherwise.
- **Team-maintainer**: Only when the repository explicitly opts in, agents may close beads, run quality gates, commit, and push as part of session close. A current "do not commit" or "do not push" instruction still wins.

## Session Completion

This protocol applies when ending a Beads implementation workflow. It is subordinate to explicit user, repository, and orchestrator instructions.

1. **File issues for remaining work** - Create beads for anything that needs follow-up
2. **Run quality gates** (if code changed) - Tests, linters, builds
3. **Update issue status** - Close finished work, update in-progress items
4. **Handle git/sync by active profile**:
   ```bash
   # Conservative/minimal/default: report status and proposed commands; wait for approval.
   git status

   # Team-maintainer opt-in only, unless current instructions forbid it:
   git pull --rebase
   bd dolt push
   git push
   git status
   ```
5. **Hand off** - Summarize changes, validation, issue status, and any blocked sync/commit/push step

**Critical rules:**
- Explicit user or orchestrator instructions override this Beads block.
- Do not commit or push without clear authority from the active profile or the current user request.
- If a required sync or push is blocked, stop and report the exact command and error.
<!-- END BEADS INTEGRATION -->

## Instruction Precedence

- Memory ownership (`bd remember` vs MEMORY.md) is the `bd` skill §Memory Ownership
  (`$DEVSTANDARD/dot-claude/skills/bd/SKILL.md`); it wins over any bd-generated memory line.
