# hermes-bigbrain — Paid version spec

All free-version features ship in MIT-licensed `free/bigbrain/`. The paid version
`PaidBigBrain(BigBrain)` (`paid/bigbrain_paid.py`) extends the free plugin and
unlocks the premium features below. Each premium feature lists its interface so it
can be implemented or priced independently.

## P1 — Vector / semantic recall

**Problem:** FTS5 is keyword-only; "fiber budget" won't match "optical link loss."
**Design:** sentence-transformers embedding per entry (stored in a second SQLite
table or sqlite-vec). `bigbrain_semantic_search(query, target, limit)` returns
entries ranked by cosine similarity; results are merged with FTS5 via reciprocal
rank fusion. Runs entirely offline on the operator's machine; no external API.

Interface:
- `bigbrain_semantic_search(query, target, limit) -> {results, count}`
- Background embedder: embeds new entries on `sync_turn` / `on_memory_write`.

## P2 — Cross-session / cross-profile memory

**Problem:** BigBrain free is scoped to one agent/session store.
**Design:** `scope` column (`session | profile | global`). Global entries are
visible to every session/profile on the host. `bigbrain_list_scopes()` and a
`scope` filter on search/add. Profile isolation via `HERMES_HOME` is preserved;
global scope is opt-in per entry.

Interface:
- `bigbrain_add(content, target, scope="session", ...)`
- `bigbrain_search(query, target, scope, limit)`

## P3 — Pinned entries + named collections

**Problem:** 7-day TTL on turn entries and LRU eviction can drop important facts.
**Design:** `pinned` boolean — pinned entries never expire and are excluded from
LRU eviction. `collection` text field — named groups (e.g. "tender-digi",
"ftth-specs"). `bigbrain_list_collections()` and collection-scoped search.

Interface:
- `bigbrain_add(..., pinned=false, collection="")`
- `bigbrain_pin(key)`, `bigbrain_unpin(key)`
- `bigbrain_list_collections() -> [name, entry_count, ...]`

## P4 — LLM-assisted dedup & consolidation

**Problem:** Repeated turns create near-duplicate entries; the store drifts.
**Design:** nightly cron job compares new entries by embedding similarity; pairs
above threshold are merged into one canonical entry, duplicates marked
`superseded_by`. `bigbrain_consolidate(dry_run=true|false)` surfaces candidate
merges for approval before writing.

Interface:
- `bigbrain_consolidate(dry_run=true) -> {candidate_merges, count}`
- Runs via Hermes cron; respects `write_approval` gate.

## P5 — Export / import

**Problem:** No way to back up or migrate memory between hosts.
**Design:** `bigbrain_export(format="json"|"md", path)` writes all non-expired
entries with tags/source/ttl. `bigbrain_import(path, format)` restores, idempotent
by `key`. Useful for backup/restore and onboarding a new Hermes instance.

Interface:
- `bigbrain_export(format, path) -> {entries_exported, path}`
- `bigbrain_import(path, format) -> {entries_imported, skipped}`

## P6 — Audit log

**Problem:** No visibility into who wrote or read what, when.
**Design:** `audit_log` table: `ts, actor, session_id, target, action, key,
previous_content_hash, new_content_hash`. Every `on_memory_write`, `bigbrain_add`,
and `bigbrain_search` appends a row. `bigbrain_audit(limit, actor, action)` queries it.

Interface:
- `bigbrain_audit(limit=50, actor="", action="") -> {events, count}`

## P7 — Encryption at rest

**Problem:** `bigbrain.db` is plaintext SQLite; sensitive facts sit on disk.
**Design:** Fernet (AES-128-CBC + HMAC) encryption of the `content` field at rest,
key derived from a passphrase in `.env` (`BIGBRAIN_PASSPHRASE`). Search/recall
decrypts in-memory only. If the passphrase is unset, falls back to plaintext
(fail open, with a warning).

Interface:
- `bigbrain_set_passphrase(passphrase)` (stored in `.env` only)
- Transparent to `bigbrain_search` / `bigbrain_stats`.

## P8 — Web dashboard panel

**Problem:** Memory is only visible via tool calls.
**Design:** Hermes web dashboard route `/memory/bigbrain` listing entries with
search, TTL, pin, and collection controls. Protected by the existing dashboard
OAuth/token gate.

Interface: HTTP GET/POST `/memory/bigbrain` (dashboard plugin).

## Limits (paid vs free)

| Limit | Free | Paid |
|---|---:|---:|
| Entry cap | 20,000 | 100,000 |
| Recall top-k | 8 | 50 |
| Default turn TTL | 7 days | 30 days |
| Manual entry TTL max | none (0=never) | none (0=never) |
| Embedding model | none | bundled sentence-transformers |

## Activation

```powershell
hermes config set memory.provider bigbrain_paid
hermes gateway restart
```

The paid plugin must be installed at `$HERMES_HOME/plugins/bigbrain_paid/` and
vendors the free `bigbrain` module. A paid license key is validated on
`initialize()`; without it, the plugin degrades to free-feature behavior.
