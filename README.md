# hermes-bigbrain

BigBrain — SQLite WAL + FTS5 memory backend for Hermes Agent. Replaces the flat `§`-delimited MEMORY.md/USER.md files with structured, searchable, expiring entries.

## Free version — available now

All of the following ship in `free/bigbrain/` under the MIT license:

| Feature | Status |
|---|---:|
| SQLite WAL backend (`bigbrain.db` in `cache/bigbrain/`) | ✅ Now |
| FTS5 full-text recall on every turn (`prefetch` hook) | ✅ Now |
| OCR attachments — images/PDFs via local Tesseract + PyMuPDF | ✅ Now |
| TTL expiration + LRU eviction (20,000 entry cap) | ✅ Now |
| Recall cache (~1 ms on repeat queries) | ✅ Now |
| `bigbrain_search(query, target, limit)` tool | ✅ Now |
| `bigbrain_add(content, target, tags, ttl_seconds)` tool | ✅ Now |
| `bigbrain_stats()` tool | ✅ Now |
| Mirrors built-in memory-tool writes (add/replace/remove) | ✅ Now |
| Fail-closed hooks — never breaks a turn | ✅ Now |
| 5x memory capacity vs baseline (20,000 / 6,875 char limits) | ✅ Now |

## Free vs Paid — side by side

| Feature | Free (now) | Paid (coming soon) |
|---|---:|---:|
| SQLite WAL backend | ✅ | ✅ |
| FTS5 full-text recall every turn | ✅ | ✅ |
| OCR attachments (images/PDFs) | ✅ | ✅ |
| TTL expiration + LRU eviction | ✅ | ✅ |
| Recall cache (~1 ms repeat queries) | ✅ | ✅ |
| `bigbrain_search` / `bigbrain_add` / `bigbrain_stats` | ✅ | ✅ |
| Mirror built-in memory-tool writes | ✅ | ✅ |
| Fail-closed hooks | ✅ | ✅ |
| Vector / semantic recall | ❌ | ✅ |
| Cross-session / cross-profile memory | ❌ | ✅ |
| Pinned entries + named collections | ❌ | ✅ |
| LLM-assisted dedup & consolidation | ❌ | ✅ |
| Export / import (JSON, Markdown) | ❌ | ✅ |
| Audit log | ❌ | ✅ |
| Encryption at rest (Fernet) | ❌ | ✅ |
| Web dashboard panel | ❌ | ✅ |
| Entry cap | 20,000 | 100,000 |
| Recall top-k | 8 | 50 |
| Default turn TTL | 7 days | 30 days |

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

## Paid version — coming soon

Premium features are specified in `PAID_FEATURES.md` and stubbed as `PaidBigBrain(BigBrain)` in `paid/bigbrain_paid.py`. They are **not yet released** and will require a `BIGBRAIN_LICENSE_KEY`.

| Feature | Status |
|---|---:|
| Vector / semantic recall (embeddings + re-rank, fused with FTS5) | Coming soon |
| Cross-session / cross-profile memory sharing (`scope: session | profile | global`) | Coming soon |
| Pinned + never-expire entries, named collections | Coming soon |
| LLM-assisted dedup & consolidation (`bigbrain_consolidate`) | Coming soon |
| Export / import (JSON, Markdown) | Coming soon |
| Audit log (`bigbrain_audit`, actor/timestamp/action) | Coming soon |
| Encryption at rest (Fernet, `BIGBRAIN_PASSPHRASE`) | Coming soon |
| Web dashboard panel (`/memory/bigbrain`) | Coming soon |
| Higher limits — 100k entries, top-k 50, 30-day default TTL | Coming soon |

Without a license key, `PaidBigBrain` degrades to free-feature behavior and premium tools return a `paid_feature: true` error. With `BIGBRAIN_LICENSE_KEY` set, premium tools are advertised in tool schemas and callable.

**Coming soon activation:**

```powershell
hermes config set memory.provider bigbrain_paid
hermes gateway restart
```

## License

MIT (free version). Paid version is commercial.
