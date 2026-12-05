# hermes-bigbrain

BigBrain — SQLite WAL + FTS5 memory backend for Hermes Agent. Replaces the flat `§`-delimited MEMORY.md/USER.md files with structured, searchable, expiring entries.

## Free vs paid

| Feature | Free | Paid |
|---|---:|---:|
| SQLite WAL backend | ✅ | ✅ |
| FTS5 full-text recall every turn (prefetch hook) | ✅ | ✅ |
| OCR attachments (images/PDFs via local Tesseract) | ✅ | ✅ |
| TTL expiration + LRU eviction (20k entry cap) | ✅ | ✅ |
| Recall cache (~1 ms on repeat queries) | ✅ | ✅ |
| `bigbrain_search` / `bigbrain_add` / `bigbrain_stats` tools | ✅ | ✅ |
| Mirror built-in memory-tool writes (add/replace/remove) | ✅ | ✅ |
| Fail-closed hooks — never breaks a turn | ✅ | ✅ |
| Vector / semantic recall (embeddings + re-rank) | ❌ | ✅ |
| Cross-session / cross-profile memory sharing | ❌ | ✅ |
| Pinned + never-expire entries, named collections | ❌ | ✅ |
| LLM-assisted dedup & consolidation (cron) | ❌ | ✅ |
| Export / import (JSON, Markdown) | ❌ | ✅ |
| Audit log (actor, timestamp, action) | ❌ | ✅ |
| Encryption at rest (Fernet) | ❌ | ✅ |
| Web dashboard panel | ❌ | ✅ |
| Higher limits (100k entries, top-k 50) | ❌ | ✅ |

All features discussed so far ship in the **free** version. The **paid** version is specified in `PAID_FEATURES.md` and implemented as `PaidBigBrain(BigBrain)` in `paid/`.

## Install (free)

```powershell
# Option A: copy the plugin into the active Hermes home
.\free\install.ps1

# Option B: manual
# copy free/bigbrain/* -> $HERMES_HOME/plugins/bigbrain/

# Activate (provider + char limits are read at gateway start):
hermes config set memory.provider bigbrain
hermes config set memory.memory_char_limit 20000
hermes config set memory.user_char_limit 6875
hermes gateway restart        # BigBrain autoloads here
```

## Usage (free)

- `bigbrain_search(query, target="memory", limit=8)` — FTS5 full-text search of memory.
- `bigbrain_add(content, target="memory", tags="", ttl_seconds=0)` — save a durable fact (ttl 0 = never).
- `bigbrain_stats()` — entry counts, cache hits, db bytes.
- Paste an image/PDF path in a message → OCR'd and injected as `[ocr:<file>]` on the next turn.
- Recall is injected as `[🧠 bigbrain:memory] ...` / `[🧠 bigbrain:user] ...` blocks; cite the labeled source.

## Autoload on gateway restart

`memory.provider` is constructed at agent startup (verified-architecture.md). Setting `memory.provider=bigbrain` in config.yaml means BigBrain loads automatically on every `hermes gateway restart` — no per-session setup.

## Paid version

See `PAID_FEATURES.md` for the premium feature spec and `paid/bigbrain_paid.py` for the extension skeleton. Contact for a paid license key.

## License

MIT (free version). Paid version is commercial.
