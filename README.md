# 🧠 hermes-bigbrain

**Structured, searchable, expiring memory for Hermes Agent.**

Replaces the flat `§`-delimited MEMORY.md/USER.md files (capped at ~4 KB, no search, no TTL) with a **SQLite WAL + FTS5 memory backend** — full-text recall, OCR attachments, TTL expiration, LRU eviction, and fail-closed hooks that never break a turn.

BigBrain runs at the **Hermes agent layer**, so it works with **any AI** — local models (LM Studio, Qwen) or cloud APIs (NVIDIA, OpenRouter, Anthropic) — every turn, every provider.

---

## 🎯 The problem

Hermes' built-in memory is a flat Markdown file:

- **99% full** out of the box — new entries are refused
- **No search** — linear scan only
- **No TTL** — nothing ever expires
- **No eviction** — capped at ~4 KB with no way to free space

BigBrain fixes all of that.

---

## 🆓 Free version — available now (MIT)

Everything below ships in `free/bigbrain/` today:

| Feature | Status |
|---|---:|
| SQLite WAL backend with FTS5 full-text search | ✅ Now |
| Per-turn recall via `prefetch` hook | ✅ Now |
| OCR attachments — images & PDFs (local Tesseract) | ✅ Now |
| TTL expiration + LRU eviction (20,000 entry cap) | ✅ Now |
| Recall cache (~1 ms on repeat queries) | ✅ Now |
| `bigbrain_search` / `bigbrain_add` / `bigbrain_stats` tools | ✅ Now |
| Mirrors built-in memory-tool writes | ✅ Now |
| Fail-closed hooks — never breaks a turn | ✅ Now |
| **5× memory capacity** vs baseline (20,000 / 6,875 char limits) | ✅ Now |

**Install:**

```powershell
# Copy the plugin into your active Hermes home
.\free\install.ps1

# Or manual:
# copy free/bigbrain/* -> $HERMES_HOME/plugins/bigbrain/

# Activate (provider + char limits are read at gateway start):
hermes config set memory.provider bigbrain
hermes config set memory.memory_char_limit 20000
hermes config set memory.user_char_limit 6875
hermes gateway restart   # BigBrain autoloads here
```

**Usage:**

```python
# FTS5 full-text search of memory
bigbrain_search(query="fiber link budget", target="memory", limit=8)

# Save a durable fact (ttl_seconds=0 = never expires)
bigbrain_add(content="User prefers direct, concise communication", target="memory", tags="pref")

# Entry counts, cache hits, db bytes
bigbrain_stats()
```

Paste an image/PDF path in a message → it's OCR'd and injected as `[ocr:<file>]` on the next turn. Recall arrives as `[🧠 bigbrain:memory] ...` / `[🧠 bigbrain:user] ...` blocks — cite the labeled source.

---

## 💎 Paid version — coming soon

Premium features specified in `PAID_FEATURES.md`, implemented as `PaidBigBrain(BigBrain)` in `paid/bigbrain_paid/`. Requires a `BIGBRAIN_LICENSE_KEY`.

| Feature | Free | Paid |
|---|---:|---:|
| SQLite WAL backend | ✅ | ✅ |
| FTS5 full-text recall every turn | ✅ | ✅ |
| OCR attachments | ✅ | ✅ |
| TTL expiration + LRU eviction | ✅ | ✅ |
| Recall cache | ✅ | ✅ |
| `bigbrain_search` / `bigbrain_add` / `bigbrain_stats` | ✅ | ✅ |
| Mirror built-in memory-tool writes | ✅ | ✅ |
| Fail-closed hooks | ✅ | ✅ |
| **Vector / semantic recall** (TF-IDF fused with FTS5) | ❌ | ✅ |
| **Cross-session / cross-profile memory** (`session \| profile \| global`) | ❌ | ✅ |
| **Pinned entries + named collections** (never expire) | ❌ | ✅ |
| **LLM-assisted dedup & consolidation** | ❌ | ✅ |
| **Export / import** (JSON, Markdown) | ❌ | ✅ |
| **Audit log** (actor, timestamp, action) | ❌ | ✅ |
| **Encryption at rest** (Fernet, machine-bound) | ❌ | ✅ |
| **Web dashboard panel** (`/memory/bigbrain`) | ❌ | ✅ |
| **Entry cap** | 20,000 | 100,000 |
| **Recall top-k** | 8 | 50 |
| **Default turn TTL** | 7 days | 30 days |

**Coming soon activation:**

```powershell
hermes config set memory.provider bigbrain_paid
hermes gateway restart
```

Without a license key, `PaidBigBrain` degrades to free-feature behavior and premium tools return a `paid_feature: true` error. With `BIGBRAIN_LICENSE_KEY` set, premium tools are advertised and callable.

---

## 🔐 Lifetime activation (this machine)

On first start, BigBrain Paid auto-generates a **machine-bound lifetime license** — never expires, no key entry required:

- **Your laptop:** lifetime activation, no expiry
- **Future GitHub purchasers:** timed key bound to their machine fingerprint; fails after expiry or on a different machine

---

## 🏗️ Architecture

- **SQLite WAL** — concurrent-safe, crash-resistant
- **FTS5** — full-text search with bm25 ranking
- **TF-IDF** — semantic (vector-style) recall without heavy ML deps (numpy only)
- **Fail-closed** — every hook catches exceptions and returns `""`; never raises, never breaks a turn
- **8s prefetch budget** — OCR + recall stay inside Hermes' manager timeout
- **Model-agnostic** — works with any Hermes model provider

---

## 📄 License

MIT (free version). Paid version is commercial.

---

**Repository:** https://github.com/mhafizhan-creator/hermes-bigbrain
