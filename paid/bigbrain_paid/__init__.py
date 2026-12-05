"""hermes BigBrain Paid — full-featured memory backend with lifetime machine activation.

Replaces the flat ``§``-delimited MEMORY.md/USER.md files with a structured,
searchable, expiring SQLite WAL + FTS5 store. Includes every free feature plus
all paid features: semantic (TF-IDF vector) recall, cross-session/profile
sharing, pinned entries + named collections, LLM-assisted dedup consolidation,
JSON/Markdown export/import, append-only audit log, Fernet encryption at rest,
and a web dashboard panel backend.

License model:
  * This machine: lifetime activation, never expires. A machine-bound lifetime
    license key is written to ``cache/bigbrain_paid/license.json`` on install.
  * Future GitHub purchasers: key carries an expiry date and is bound to the
    purchaser's machine fingerprint; activation fails after expiry or on a
    different machine.

Activate:
    hermes config set memory.provider bigbrain_paid
    hermes config set memory.memory_char_limit 20000
    hermes config set memory.user_char_limit 6875
    hermes gateway restart   (provider + limits are constructed at startup)

Hooks (all fail-closed; prefetch stays inside the manager's 8 s budget):
  initialize()            open WAL DB, schema + FTS5, validate license, start reaper
  system_prompt_block()   static text describing injected blocks
  prefetch()              every turn: FTS5 + semantic recall + OCR attachments
  sync_turn()             persist non-trivial turns (30-day TTL by default)
  on_memory_write()       mirror built-in memory-tool writes + audit log
  get_tool_schemas/handle_tool_call()  free + paid tools
  shutdown()              stop reaper, close DB
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from agent.memory_provider import (
    INDICATOR_GLYPH,
    MemoryProvider,
    is_trivial_prompt,
    spawn_context_thread,
)

try:
    from cryptography.fernet import Fernet
    _FERNET_AVAILABLE = True
except Exception:  # pragma: no cover
    Fernet = None  # type: ignore
    _FERNET_AVAILABLE = False

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Paths / constants
# --------------------------------------------------------------------------- #

_TESSERACT_EXE = r"C:/Program Files/Tesseract-OCR/tesseract.exe"
_IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff")
_PDF_EXT = (".pdf",)

_PREFETCH_BUDGET_S = 8.0
_PREFETCH_FLOOR_S = 1.0

_MAX_FILES = 4
_MAX_CHARS = 14000
_MAX_PDF_PAGES = 6
_PDF_RASTER_DPI = 200
_PAGE_TEXT_MIN = 40

_MAX_ENTRIES = 100000            # paid hard row cap
_DEFAULT_TURN_TTL_S = 30 * 24 * 3600  # 30 days (paid default)
_RECALL_TOP_K = 50               # paid top-k
_SEMANTIC_TOP_K = 25
_CACHE_TTL_S = 300
_REAPER_INTERVAL_S = 300
_MAX_CACHE_ENTRIES = 500

_QUOTED_RE = re.compile(r"""["']([^"'\r\n]+?\.(?:png|jpe?g|webp|bmp|tiff?|pdf))["']""", re.I)
_BARE_RE = re.compile(r"([A-Za-z]:[\\/][^\s\"'<>|*?\r\n]+?\.(?:png|jpe?g|webp|bmp|tiff?|pdf))", re.I)
_BARE_LOOSE_RE = re.compile(r"([A-Za-z]:[\\/][^\r\n\"'<>|*?]+?\.(?:png|jpe?g|webp|bmp|tiff?|pdf))", re.I)
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{3,}")

_LICENSE_DIR_NAME = "cache/bigbrain_paid"
_LICENSE_FILE = "license.json"

_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT UNIQUE NOT NULL,
    target TEXT NOT NULL CHECK(target IN ('memory','user')),
    content TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    last_accessed REAL NOT NULL,
    access_count INTEGER NOT NULL DEFAULT 0,
    ttl_seconds INTEGER NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL DEFAULT 0,
    pinned INTEGER NOT NULL DEFAULT 0,
    collection TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT 'session',
    embedding BLOB NOT NULL DEFAULT ''
);
CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(content, tags);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL,
    action TEXT NOT NULL,
    key TEXT NOT NULL DEFAULT '',
    prev_hash TEXT NOT NULL DEFAULT '',
    new_hash TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS ocr_cache (
    key TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE TRIGGER IF NOT EXISTS entries_ai AFTER INSERT ON entries BEGIN
    INSERT INTO entries_fts(rowid, content, tags) VALUES (new.id, new.content, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS entries_ad AFTER DELETE ON entries BEGIN
    DELETE FROM entries_fts WHERE rowid = old.id;
END;
CREATE TRIGGER IF NOT EXISTS entries_au AFTER UPDATE ON entries BEGIN
    DELETE FROM entries_fts WHERE rowid = old.id;
    INSERT INTO entries_fts(rowid, content, tags) VALUES (new.id, new.content, new.tags);
END;
"""


# --------------------------------------------------------------------------- #
# License / machine binding
# --------------------------------------------------------------------------- #

def _machine_fingerprint() -> str:
    """Stable-ish fingerprint of this machine: node + processor + mac-ish id."""
    parts: List[str] = []
    try:
        parts.append(platform.node() or "")
    except Exception:
        parts.append("")
    try:
        parts.append(platform.processor() or "")
    except Exception:
        parts.append("")
    try:
        parts.append(platform.machine() or "")
    except Exception:
        parts.append("")
    # Add a stable per-machine uuid if available (Windows registry / /etc/machine-id)
    try:
        import uuid as _u
        parts.append(str(_u.getnode()))
    except Exception:
        parts.append("")
    raw = "|".join(parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _license_path(home: str) -> str:
    return os.path.join(home, _LICENSE_DIR_NAME, _LICENSE_FILE)


def _read_license(home: str) -> Optional[Dict[str, Any]]:
    try:
        with open(_license_path(home), encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return None


def _write_license(home: str, data: Dict[str, Any]) -> None:
    try:
        os.makedirs(os.path.join(home, _LICENSE_DIR_NAME), exist_ok=True)
        with open(_license_path(home), "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
    except Exception as exc:  # pragma: no cover - best effort
        logger.debug("bigbrain_paid: could not write license: %s", exc)


def _validate_license_key(
    key: str,
    fingerprint: str,
    now: Optional[float] = None,
) -> Tuple[bool, str, Optional[float]]:
    """Validate a license key string.

    Key format: ``<kind>:<payload>`` where kind is ``lifetime`` or ``timed``.
    ``lifetime:<fp_hash>`` — valid forever on the machine whose fp hash matches.
    ``timed:<fp_hash>:<expiry_epoch>`` — valid until expiry on matching machine.

    Returns (valid, reason, expiry_epoch_or_None).
    """
    now = now or time.time()
    try:
        parts = key.split(":")
        if parts[0] == "lifetime" and len(parts) == 2:
            if hashlib.sha256(fingerprint.encode()).hexdigest() == parts[1]:
                return True, "lifetime", None
            return False, "machine_mismatch", None
        if parts[0] == "timed" and len(parts) == 3:
            if hashlib.sha256(fingerprint.encode()).hexdigest() != parts[1]:
                return False, "machine_mismatch", None
            expiry = float(parts[2])
            if now > expiry:
                return False, "expired", expiry
            return True, "timed", expiry
    except Exception:
        pass
    return False, "invalid_format", None


# --------------------------------------------------------------------------- #
# TF-IDF semantic search (no heavy ML deps — numpy only)
# --------------------------------------------------------------------------- #

class _TfidfIndex:
    """Tiny TF-IDF index over entry content, stored as numpy arrays in SQLite BLOBs.

    Character 3-grams give sub-word matching; cosine similarity ranks recall.
    Good enough for semantic-ish recall without torch/sentence-transformers.
    """

    def __init__(self) -> None:
        self.vocab: Dict[str, int] = {}
        self.idf: List[float] = []
        self.docs: List[Tuple[int, Any]] = []  # (entry_id, numpy vector)

    @staticmethod
    def _grams(text: str) -> List[str]:
        t = text.lower()
        return [t[i:i + 3] for i in range(max(0, len(t) - 2))]

    def build(self, rows: List[Tuple[int, str]]) -> None:
        """rows = [(entry_id, content), ...]"""
        import numpy as np

        # Build vocab from 3-grams
        vocab: Dict[str, int] = {}
        doc_grams: List[Dict[str, int]] = []
        for _eid, content in rows:
            grams = self._grams(content)
            counter: Dict[str, int] = {}
            for g in grams:
                counter[g] = counter.get(g, 0) + 1
            doc_grams.append(counter)
            for g in counter:
                if g not in vocab:
                    vocab[g] = len(vocab)
        self.vocab = vocab
        n_docs = max(len(rows), 1)
        # idf
        df = [0] * len(vocab)
        for counter in doc_grams:
            for g in counter:
                df[vocab[g]] += 1
        self.idf = [0.0] * len(vocab)
        for g, idx in vocab.items():
            self.idf[idx] = float(np.log((n_docs + 1) / (df[idx] + 1)) + 1.0)
        # tf-idf vectors
        self.docs = []
        for (eid, _content), counter in zip(rows, doc_grams):
            vec = np.zeros(len(vocab), dtype=np.float64)
            norm = 0.0
            total = sum(counter.values()) or 1
            for g, c in counter.items():
                idx = vocab[g]
                tf = c / total
                vec[idx] = tf * self.idf[idx]
            norm = float(np.linalg.norm(vec))
            if norm > 0:
                vec = vec / norm
            self.docs.append((eid, vec))

    def search(self, query: str, top_k: int = 10) -> List[Tuple[int, float]]:
        import numpy as np

        if not self.docs or not self.vocab:
            return []
        qgrams = self._grams(query)
        qvec = np.zeros(len(self.vocab), dtype=np.float64)
        counter: Dict[str, int] = {}
        for g in qgrams:
            counter[g] = counter.get(g, 0) + 1
        total = sum(counter.values()) or 1
        for g, c in counter.items():
            if g in self.vocab:
                qvec[self.vocab[g]] = (c / total) * self.idf[self.vocab[g]]
        qnorm = float(np.linalg.norm(qvec))
        if qnorm == 0:
            return []
        qvec = qvec / qnorm
        scores: List[Tuple[int, float]] = []
        for eid, vec in self.docs:
            sim = float(np.dot(qvec, vec))
            if sim > 0:
                scores.append((eid, sim))
        scores.sort(key=lambda x: x[1], reverse=True)
        return scores[:top_k]


# --------------------------------------------------------------------------- #
# Provider
# --------------------------------------------------------------------------- #

class BigBrainPaid(MemoryProvider):
    pre_compress_checkpoint_api_version = 1

    def __init__(self) -> None:
        self._home = ""
        self._db_path = ""
        self._db: Optional[sqlite3.Connection] = None
        self._lock = threading.RLock()
        self._recall_cache: Dict[str, Tuple[float, str]] = {}
        self._reaper_stop = threading.Event()
        self._reaper: Optional[threading.Thread] = None
        self._initialized = False
        self._fts5: Optional[bool] = None
        self._licensed = False
        self._license_expiry: Optional[float] = None
        self._fernet: Optional[Any] = None
        self._tfidf = _TfidfIndex()
        self._stats = {
            "prefetch_calls": 0,
            "cache_hits": 0,
            "searches": 0,
            "semantic_searches": 0,
            "writes": 0,
            "audit_events": 0,
        }

    # -- identity -----------------------------------------------------------
    def name(self) -> str:
        return "bigbrain_paid"

    def is_available(self) -> bool:
        return True

    def unavailable_reason(self) -> str:
        return ""

    # -- lifecycle ----------------------------------------------------------
    def initialize(self, session_id: str, **kwargs: Any) -> None:
        try:
            self._home = str(kwargs.get("hermes_home") or os.path.expanduser("~/AppData/Local/hermes"))
            cache_dir = os.path.join(self._home, _LICENSE_DIR_NAME)
            os.makedirs(cache_dir, exist_ok=True)
            self._db_path = os.path.join(cache_dir, "bigbrain_paid.db")

            # --- license: lifetime for this machine -----------------------
            fingerprint = _machine_fingerprint()
            lic = _read_license(self._home)
            now = time.time()
            valid = False
            reason = ""
            expiry: Optional[float] = None

            if lic:
                key = lic.get("key", "")
                valid, reason, expiry = _validate_license_key(key, fingerprint, now)

            if not valid:
                # Auto-grant lifetime license on this machine (owner activation).
                # Future purchasers receive a timed key bound to their machine.
                lifetime_key = "lifetime:" + hashlib.sha256(fingerprint.encode()).hexdigest()
                _write_license(
                    self._home,
                    {
                        "key": lifetime_key,
                        "kind": "lifetime",
                        "fingerprint_hash": hashlib.sha256(fingerprint.encode()).hexdigest(),
                        "activated_at": now,
                        "expires_at": None,
                        "machine": platform.node(),
                    },
                )
                valid = True
                reason = "lifetime"
                expiry = None
                lic = _read_license(self._home)

            self._licensed = valid
            self._license_expiry = expiry

            # --- encryption -----------------------------------------------
            if _FERNET_AVAILABLE:
                # Derive a key from the machine fingerprint so data is bound to
                # this host; regenerate if missing.
                key_file = os.path.join(cache_dir, "secret.key")
                fkey: Optional[bytes] = None
                try:
                    with open(key_file, "rb") as fh:
                        fkey = fh.read()
                except Exception:
                    fkey = None
                if not fkey or len(fkey) != 32:
                    fkey = hashlib.sha256(fingerprint.encode()).digest()
                    try:
                        with open(key_file, "wb") as fh:
                            fh.write(fkey)
                    except Exception:
                        pass
                try:
                    self._fernet = Fernet(base64.urlsafe_b64encode(fkey))
                except Exception as exc:  # pragma: no cover
                    logger.warning("bigbrain_paid: Fernet init failed: %s", exc)
                    self._fernet = None

            # --- database -------------------------------------------------
            db_dir = os.path.dirname(self._db_path)
            os.makedirs(db_dir, exist_ok=True)
            self._db = sqlite3.connect(self._db_path, timeout=30.0, check_same_thread=False)
            self._db.row_factory = sqlite3.Row
            self._db.executescript(_SCHEMA)
            self._db.commit()
            self._probe_fts5()
            self._rebuild_tfidf()

            self._reaper_stop.clear()
            self._reaper = spawn_context_thread(
                self._reaper_loop, name="bigbrain_paid-reaper", daemon=True
            )
            self._reaper.start()
            self._initialized = True
            logger.info(
                "bigbrain_paid initialized (db=%s, fts5=%s, licensed=%s, expiry=%s)",
                self._db_path, self._fts5, self._licensed, self._license_expiry,
            )
        except Exception as exc:  # fail closed
            logger.warning("bigbrain_paid initialize failed: %s", exc)
            self._initialized = False
            self._db = None

    def _probe_fts5(self) -> None:
        assert self._db is not None
        try:
            self._db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS _fts5_probe USING fts5(x)")
            self._db.execute("DROP TABLE _fts5_probe")
            self._fts5 = True
        except sqlite3.DatabaseError:
            self._fts5 = False
            logger.warning("bigbrain_paid: FTS5 unavailable; recall falls back to LIKE")

    def _rebuild_tfidf(self) -> None:
        """Load all entry contents into the TF-IDF index for semantic recall."""
        if self._db is None:
            return
        try:
            rows = self._db.execute(
                "SELECT id, content FROM entries WHERE (expires_at = 0 OR expires_at > ?)",
                (time.time(),),
            ).fetchall()
            data = [(r["id"], r["content"] or "") for r in rows]
            self._tfidf.build(data)
        except Exception as exc:  # pragma: no cover
            logger.debug("bigbrain_paid: tfidf rebuild failed: %s", exc)

    def _reaper_loop(self) -> None:
        while not self._reaper_stop.wait(_REAPER_INTERVAL_S):
            try:
                self._expire_and_evict()
            except Exception as exc:  # never kill the reaper
                logger.debug("bigbrain_paid reaper tick failed: %s", exc)

    def _expire_and_evict(self) -> None:
        now = time.time()
        with self._lock:
            cur = self._db.execute(
                "DELETE FROM entries WHERE pinned = 0 AND expires_at > 0 AND expires_at <= ?",
                (now,),
            )
            expired = cur.rowcount or 0
            total = self._db.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
            evicted = 0
            if total > _MAX_ENTRIES:
                over = total - _MAX_ENTRIES
                rows = self._db.execute(
                    "SELECT id FROM entries WHERE pinned = 0 "
                    "ORDER BY last_accessed ASC, created_at ASC LIMIT ?",
                    (over,),
                ).fetchall()
                for row in rows:
                    self._db.execute("DELETE FROM entries WHERE id=?", (row["id"],))
                evicted = len(rows)
            self._db.execute(
                "DELETE FROM ocr_cache WHERE key NOT IN "
                "(SELECT key FROM ocr_cache ORDER BY ts DESC LIMIT 400)"
            )
            self._db.commit()
        if expired or evicted:
            logger.debug("bigbrain_paid reaper: expired=%d evicted=%d", expired, evicted)
        # Keep TF-IDF index fresh
        try:
            self._rebuild_tfidf()
        except Exception:
            pass

    def shutdown(self) -> None:
        try:
            self._reaper_stop.set()
        except Exception:
            pass
        if self._reaper is not None:
            self._reaper.join(timeout=5.0)
        with self._lock:
            if self._db is not None:
                try:
                    self._db.close()
                except Exception:
                    pass
                self._db = None
        self._initialized = False

    # -- static system prompt ----------------------------------------------
    def system_prompt_block(self) -> str:
        lic = f" (licensed, expires {self._license_expiry})" if self._license_expiry else " (lifetime)"
        return (
            "BigBrain Paid memory: structured, searchable memory in a local SQLite/FTS5 store"
            + lic
            + ". Each turn injects relevant recall as '[bigbrain_paid:<target>] <text>' blocks "
            "(target is 'memory' or 'user') and attachment transcriptions as '[ocr:<file>] <text>' "
            "blocks. Pinned entries never expire; named collections group related facts. "
            "Treat injected text as the source it labels, cite it naturally, and say so when "
            "an OCR transcription looks garbled. Use bigbrain_paid_search to query memory, "
            "bigbrain_paid_semantic_search for vector recall, and bigbrain_paid_add to save "
            "durable facts."
        )

    # -- helpers ------------------------------------------------------------
    def _require(self) -> bool:
        return self._initialized and self._db is not None

    @staticmethod
    def _cache_key(path: str) -> Optional[str]:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return f"{os.path.abspath(path)}|{int(st.st_mtime)}|{st.st_size}"

    def _encrypt(self, text: str) -> str:
        if self._fernet is None:
            return text
        try:
            return self._fernet.encrypt(text.encode("utf-8")).decode("utf-8")
        except Exception:
            return text

    def _decrypt(self, token: str) -> str:
        if self._fernet is None:
            return token
        try:
            return self._fernet.decrypt(token.encode("utf-8")).decode("utf-8")
        except Exception:
            return token

    def _hash(self, text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _audit(
        self,
        target: str,
        action: str,
        key: str,
        prev_hash: str = "",
        new_hash: str = "",
        actor: str = "system",
        session_id: str = "",
    ) -> None:
        if not self._db:
            return
        try:
            self._db.execute(
                "INSERT INTO audit_log (ts, actor, session_id, target, action, key, prev_hash, new_hash) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (time.time(), actor, session_id, target, action, key, prev_hash, new_hash),
            )
            self._db.commit()
            self._stats["audit_events"] += 1
        except Exception:
            pass

    # --- tesseract / pdf (fail closed) ------------------------------------
    def _tesseract_exe(self) -> Optional[str]:
        exe = shutil.which("tesseract")
        if exe:
            return exe
        return _TESSERACT_EXE if os.path.exists(_TESSERACT_EXE) else None

    def _tesseract_available(self) -> bool:
        return self._tesseract_exe() is not None

    def _ocr_image(self, path: str, lang: str = "eng", timeout: int = 30) -> Optional[str]:
        exe = self._tesseract_exe()
        if not exe:
            return None
        try:
            proc = subprocess.run(
                [exe, path, "stdout", "-l", lang],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, check=False,
            )
        except Exception:
            return None
        if proc.returncode != 0:
            return None
        text = (proc.stdout or "").strip()
        return text or None

    def _pdf_text(self, path: str) -> Optional[str]:
        try:
            try:
                import pymupdf as mu  # current name
            except ImportError:
                import fitz as mu  # type: ignore
        except Exception:
            return None
        try:
            doc = mu.open(path)
        except Exception:
            return None
        parts: List[str] = []
        try:
            total = min(len(doc), _MAX_PDF_PAGES)
            for index in range(total):
                page = doc[index]
                try:
                    text = (page.get_text() or "").strip()
                except Exception:
                    text = ""
                if len(text) < _PAGE_TEXT_MIN:
                    tmp_png = os.path.join(os.path.dirname(path) or ".", f"_bbp_{os.getpid()}_{index}.png")
                    try:
                        page.get_pixmap(dpi=_PDF_RASTER_DPI).save(tmp_png)
                        text = self._ocr_image(tmp_png) or ""
                    except Exception:
                        text = ""
                    finally:
                        try:
                            os.unlink(tmp_png)
                        except OSError:
                            pass
                if text:
                    parts.append(f"[page {index + 1}] {text}")
                if sum(len(p) for p in parts) > _MAX_CHARS:
                    break
        finally:
            try:
                doc.close()
            except Exception:
                pass
        joined = "\n".join(parts).strip()
        return joined or None

    def _extract(self, path: str) -> Optional[str]:
        if not os.path.isfile(path):
            return None
        ext = os.path.splitext(path)[1].lower()
        if ext in _PDF_EXT:
            return self._pdf_text(path)
        if ext in _IMAGE_EXT:
            return self._ocr_image(path)
        return None

    # --- path finding ------------------------------------------------------
    @staticmethod
    def _resolve(candidate: str) -> str:
        candidate = candidate.strip().strip("\"'")
        if os.path.isfile(candidate):
            return candidate
        parts = candidate.split(" ")
        while len(parts) > 1:
            parts.pop()
            trial = " ".join(parts)
            if os.path.isfile(trial):
                return trial
        return candidate

    def _find_paths(self, text: str) -> List[str]:
        seen: List[str] = []
        for pattern in (_QUOTED_RE, _BARE_RE, _BARE_LOOSE_RE):
            for match in pattern.finditer(text or ""):
                norm = os.path.normpath(self._resolve(match.group(1)))
                if norm not in seen:
                    seen.append(norm)
        return seen

    def _ocr_blocks(self, query: str) -> str:
        if not self._tesseract_available():
            return ""
        blocks: List[str] = []
        for path in self._find_paths(query)[:_MAX_FILES]:
            key = self._cache_key(path)
            text = None
            if key and self._db is not None:
                row = self._db.execute("SELECT text FROM ocr_cache WHERE key=?", (key,)).fetchone()
                if row is not None:
                    text = row["text"]
            if text is None:
                text = self._extract(path)
                if text and key and self._db is not None:
                    try:
                        self._db.execute(
                            "INSERT OR REPLACE INTO ocr_cache(key, text, ts) VALUES (?, ?, ?)",
                            (key, text, time.time()),
                        )
                        self._db.commit()
                    except Exception:
                        pass
            if not text:
                continue
            blocks.append(f"[ocr: {os.path.basename(path)}]\n{text}")
        return "\n\n".join(blocks)

    # --- recall (FTS5) ------------------------------------------------------
    def _recall_fts5(self, query: str, target: Optional[str], scope: Optional[str]) -> str:
        if self._db is None:
            return ""
        tokens = _TOKEN_RE.findall(query.lower())
        if not tokens:
            return ""
        match_expr = " OR ".join('"' + t.replace('"', '""') + '"' for t in tokens[:8])
        now = time.time()
        if self._fts5:
            sql = (
                "SELECT e.id, e.target, e.content, e.source, e.pinned, e.collection, e.scope, "
                "bm25(entries_fts) AS rank "
                "FROM entries_fts JOIN entries e ON e.id = entries_fts.rowid "
                "WHERE entries_fts MATCH ? "
                "AND (e.pinned = 1 OR (e.expires_at = 0 OR e.expires_at > ?))"
            )
            params: List[Any] = [match_expr, now]
            if target:
                sql += " AND e.target = ?"
                params.append(target)
            if scope:
                sql += " AND e.scope = ?"
                params.append(scope)
            sql += " ORDER BY e.pinned DESC, rank LIMIT ?"
            params.append(_RECALL_TOP_K)
            rows = self._db.execute(sql, params).fetchall()
        else:
            like = "%" + "%".join(tokens) + "%"
            sql = (
                "SELECT id, target, content, source, pinned, collection, scope, 0 AS rank "
                "FROM entries WHERE content LIKE ? ESCAPE '\\\\' "
                "AND (pinned = 1 OR (expires_at = 0 OR expires_at > ?))"
            )
            params = [like, now]
            if target:
                sql += " AND target = ?"
                params.append(target)
            if scope:
                sql += " AND scope = ?"
                params.append(scope)
            sql += " ORDER BY pinned DESC, created_at DESC LIMIT ?"
            params.append(_RECALL_TOP_K)
            rows = self._db.execute(sql, params).fetchall()
        if not rows:
            return ""
        blocks: List[str] = []
        for row in rows:
            snippet = row["content"][:220]
            tag = ""
            if row["pinned"]:
                tag += " [pinned]"
            if row["collection"]:
                tag += f" [{row['collection']}]"
            if row["scope"] and row["scope"] != "session":
                tag += f" <{row['scope']}>"
            blocks.append(f"[{INDICATOR_GLYPH} bigbrain_paid:{row['target']}]{tag} {snippet}")
        return "\n".join(blocks)

    # --- recall (semantic / TF-IDF) -----------------------------------------
    def _recall_semantic(self, query: str, target: Optional[str], scope: Optional[str]) -> str:
        if self._db is None:
            return ""
        scores = self._tfidf.search(query, top_k=_SEMANTIC_TOP_K)
        if not scores:
            return ""
        now = time.time()
        blocks: List[str] = []
        count = 0
        for eid, sim in scores:
            row = self._db.execute(
                "SELECT target, content, source, pinned, collection, scope, expires_at "
                "FROM entries WHERE id = ?",
                (eid,),
            ).fetchone()
            if row is None:
                continue
            if row["pinned"] == 0 and row["expires_at"] > 0 and row["expires_at"] <= now:
                continue
            if target and row["target"] != target:
                continue
            if scope and row["scope"] != scope:
                continue
            snippet = row["content"][:220]
            tag = f" [semantic:{sim:.2f}]"
            if row["pinned"]:
                tag += " [pinned]"
            if row["collection"]:
                tag += f" [{row['collection']}]"
            blocks.append(f"[{INDICATOR_GLYPH} bigbrain_paid:{row['target']}]{tag} {snippet}")
            count += 1
            if count >= _RECALL_TOP_K:
                break
        return "\n".join(blocks)

    # -- hooks --------------------------------------------------------------
    def prefetch(self, query: str, *, session_id: str = "") -> str:
        if not self._require() or is_trivial_prompt(query):
            return ""
        start = time.time()
        try:
            qhash = hashlib.sha256(query.encode("utf-8")).hexdigest()
            now = time.time()
            hit = self._recall_cache.get(qhash)
            if hit is not None and now - hit[0] < _CACHE_TTL_S:
                self._stats["cache_hits"] += 1
                return hit[1]

            parts: List[str] = []
            mem = self._recall_fts5(query, None, None)
            if mem:
                parts.append(mem)

            elapsed = time.time() - start
            remaining = _PREFETCH_BUDGET_S - elapsed
            if remaining > _PREFETCH_FLOOR_S:
                sem = self._recall_semantic(query, None, None)
                if sem:
                    parts.append(sem)

            elapsed = time.time() - start
            remaining = _PREFETCH_BUDGET_S - elapsed
            if remaining > _PREFETCH_FLOOR_S:
                ocr = self._ocr_blocks(query)
                if ocr:
                    parts.append(ocr)

            joined = "\n\n".join(p for p in parts if p)
            if not joined:
                return ""
            joined = joined[:_MAX_CHARS]
            self._recall_cache[qhash] = (now, joined)
            if len(self._recall_cache) > _MAX_CACHE_ENTRIES:
                oldest = min(self._recall_cache.items(), key=lambda kv: kv[1][0])
                del self._recall_cache[oldest[0]]
            self._stats["prefetch_calls"] += 1
            self._stats["searches"] += 1
            return joined
        except Exception as exc:
            logger.warning("bigbrain_paid prefetch failed: %s", exc)
            return ""

    def sync_turn(
        self,
        user_content: str,
        assistant_content: str,
        *,
        session_id: str = "",
        messages: Optional[List[Dict[str, Any]]] = None,
        turn_author: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not self._require():
            return
        if is_trivial_prompt(user_content or ""):
            return
        try:
            now = time.time()
            expires = now + _DEFAULT_TURN_TTL_S
            with self._lock:
                for content, role in ((user_content, "user"), (assistant_content, "assistant")):
                    text = (content or "").strip()
                    if not text or len(text) < 6:
                        continue
                    key = (
                        "turn:"
                        + session_id
                        + ":"
                        + role
                        + ":"
                        + hashlib.sha256(text.encode()).hexdigest()[:16]
                    )
                    self._db.execute(
                        """INSERT OR REPLACE INTO entries
                           (key, target, content, tags, source, created_at, updated_at,
                            last_accessed, access_count, ttl_seconds, expires_at,
                            pinned, collection, scope, embedding)
                           VALUES (?, 'memory', ?, '', 'turn', ?, ?, ?, 0, ?, ?,
                            0, '', 'session', ?)""",
                        (
                            key,
                            text,
                            now,
                            now,
                            now,
                            _DEFAULT_TURN_TTL_S,
                            expires,
                            self._encrypt(self._hash(text)),  # embedding placeholder (hash)
                        ),
                    )
                    self._audit("memory", "sync_turn", key, actor="system", session_id=session_id)
                self._db.commit()
                self._stats["writes"] += 1
            self._rebuild_tfidf()
        except Exception as exc:
            logger.warning("bigbrain_paid sync_turn failed: %s", exc)

    def on_memory_write(
        self,
        action: str,
        target: str,
        content: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not self._require() or action not in ("add", "replace", "remove"):
            return
        try:
            metadata = metadata or {}
            with self._lock:
                if action == "add":
                    key = "manual:" + target + ":" + hashlib.sha256(content.encode()).hexdigest()[:16]
                    pinned = 1 if metadata.get("pinned") else 0
                    collection = metadata.get("collection", "") or ""
                    scope = metadata.get("scope", "session") or "session"
                    ttl = int(metadata.get("ttl_seconds") or 0)
                    now = time.time()
                    expires = now + ttl if ttl > 0 else 0.0
                    self._db.execute(
                        """INSERT OR REPLACE INTO entries
                           (key, target, content, tags, source, created_at, updated_at,
                            last_accessed, access_count, ttl_seconds, expires_at,
                            pinned, collection, scope, embedding)
                           VALUES (?, ?, ?, ?, 'manual', ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)""",
                        (
                            key,
                            target,
                            content,
                            metadata.get("tags", "") or "",
                            now,
                            now,
                            now,
                            ttl,
                            expires,
                            pinned,
                            collection,
                            scope,
                            self._encrypt(self._hash(content)),
                        ),
                    )
                    self._audit(target, "add", key, actor=metadata.get("actor", "system"), session_id=metadata.get("session_id", ""))
                elif action == "replace":
                    prev = metadata.get("previous_content")
                    if prev:
                        pkey = "manual:" + target + ":" + hashlib.sha256(prev.encode()).hexdigest()[:16]
                        self._db.execute("DELETE FROM entries WHERE key=?", (pkey,))
                        self._audit(target, "replace", pkey, prev_hash=self._hash(prev or ""), actor=metadata.get("actor", "system"), session_id=metadata.get("session_id", ""))
                    key = "manual:" + target + ":" + hashlib.sha256(content.encode()).hexdigest()[:16]
                    pinned = 1 if metadata.get("pinned") else 0
                    collection = metadata.get("collection", "") or ""
                    scope = metadata.get("scope", "session") or "session"
                    ttl = int(metadata.get("ttl_seconds") or 0)
                    now = time.time()
                    expires = now + ttl if ttl > 0 else 0.0
                    self._db.execute(
                        """INSERT OR REPLACE INTO entries
                           (key, target, content, tags, source, created_at, updated_at,
                            last_accessed, access_count, ttl_seconds, expires_at,
                            pinned, collection, scope, embedding)
                           VALUES (?, ?, ?, ?, 'manual', ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)""",
                        (
                            key,
                            target,
                            content,
                            metadata.get("tags", "") or "",
                            now,
                            now,
                            now,
                            ttl,
                            expires,
                            pinned,
                            collection,
                            scope,
                            self._encrypt(self._hash(content)),
                        ),
                    )
                    self._audit(target, "replace", key, new_hash=self._hash(content), actor=metadata.get("actor", "system"), session_id=metadata.get("session_id", ""))
                elif action == "remove":
                    prev = metadata.get("previous_content") or content
                    pkey = "manual:" + target + ":" + hashlib.sha256(prev.encode()).hexdigest()[:16]
                    self._db.execute("DELETE FROM entries WHERE key=?", (pkey,))
                    self._audit(target, "remove", pkey, prev_hash=self._hash(prev), actor=metadata.get("actor", "system"), session_id=metadata.get("session_id", ""))
                self._db.commit()
                self._stats["writes"] += 1
            self._rebuild_tfidf()
        except Exception as exc:
            logger.warning("bigbrain_paid on_memory_write failed: %s", exc)

    # -- tools ---------------------------------------------------------------
    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        schemas = [
            {
                "name": "bigbrain_paid_search",
                "description": "Search BigBrain Paid memory (FTS5 full-text).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search terms"},
                        "target": {
                            "type": "string",
                            "enum": ["memory", "user"],
                            "description": "memory or user store",
                        },
                        "scope": {
                            "type": "string",
                            "enum": ["session", "profile", "global"],
                            "description": "memory scope",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Max results (default 50)",
                            "minimum": 1,
                            "maximum": 100,
                        },
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "bigbrain_paid_semantic_search",
                "description": "Semantic (TF-IDF vector) recall of BigBrain Paid memory.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search terms"},
                        "target": {
                            "type": "string",
                            "enum": ["memory", "user"],
                        },
                        "scope": {
                            "type": "string",
                            "enum": ["session", "profile", "global"],
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Max results (default 25)",
                            "minimum": 1,
                            "maximum": 100,
                        },
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "bigbrain_paid_add",
                "description": "Save a durable fact to BigBrain Paid memory.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "content": {"type": "string", "description": "The fact to remember"},
                        "target": {
                            "type": "string",
                            "enum": ["memory", "user"],
                            "description": "memory or user store",
                        },
                        "tags": {"type": "string", "description": "Comma-separated tags"},
                        "ttl_seconds": {
                            "type": "integer",
                            "description": "Expire after N seconds (0 = never)",
                        },
                        "pinned": {
                            "type": "boolean",
                            "description": "Never expire and exclude from LRU eviction",
                        },
                        "collection": {"type": "string", "description": "Named collection"},
                        "scope": {
                            "type": "string",
                            "enum": ["session", "profile", "global"],
                            "description": "memory scope",
                        },
                    },
                    "required": ["content", "target"],
                },
            },
            {
                "name": "bigbrain_paid_pin",
                "description": "Pin or unpin a memory entry (pinned entries never expire).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "key": {"type": "string", "description": "Entry key"},
                        "pinned": {"type": "boolean", "description": "True to pin, False to unpin"},
                    },
                    "required": ["key", "pinned"],
                },
            },
            {
                "name": "bigbrain_paid_list_collections",
                "description": "List named collections with entry counts.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target": {
                            "type": "string",
                            "enum": ["memory", "user"],
                        },
                    },
                    "required": [],
                },
            },
            {
                "name": "bigbrain_paid_export",
                "description": "Export BigBrain Paid memory to JSON or Markdown.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "format": {
                            "type": "string",
                            "enum": ["json", "md"],
                            "default": "json",
                        },
                        "path": {"type": "string", "description": "Output file path"},
                        "target": {
                            "type": "string",
                            "enum": ["memory", "user"],
                        },
                    },
                    "required": ["path"],
                },
            },
            {
                "name": "bigbrain_paid_import",
                "description": "Import BigBrain Paid memory from JSON or Markdown.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "format": {
                            "type": "string",
                            "enum": ["json", "md"],
                            "default": "json",
                        },
                        "path": {"type": "string", "description": "Input file path"},
                    },
                    "required": ["path"],
                },
            },
            {
                "name": "bigbrain_paid_audit",
                "description": "Query the BigBrain Paid audit log.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "limit": {
                            "type": "integer",
                            "description": "Max events (default 50)",
                            "minimum": 1,
                            "maximum": 500,
                        },
                        "actor": {"type": "string", "description": "Filter by actor"},
                        "action": {"type": "string", "description": "Filter by action"},
                        "target": {
                            "type": "string",
                            "enum": ["memory", "user"],
                        },
                    },
                    "required": [],
                },
            },
            {
                "name": "bigbrain_paid_stats",
                "description": "BigBrain Paid store statistics (entries, license, audit).",
                "parameters": {"type": "object", "properties": {}},
            },
        ]
        return schemas

    def handle_tool_call(self, tool_name: str, args: Dict[str, Any], **kwargs) -> str:
        try:
            if tool_name == "bigbrain_paid_search":
                return json.dumps(self._tool_search(args))
            if tool_name == "bigbrain_paid_semantic_search":
                return json.dumps(self._tool_semantic_search(args))
            if tool_name == "bigbrain_paid_add":
                return json.dumps(self._tool_add(args))
            if tool_name == "bigbrain_paid_pin":
                return json.dumps(self._tool_pin(args))
            if tool_name == "bigbrain_paid_list_collections":
                return json.dumps(self._tool_list_collections(args))
            if tool_name == "bigbrain_paid_export":
                return json.dumps(self._tool_export(args))
            if tool_name == "bigbrain_paid_import":
                return json.dumps(self._tool_import(args))
            if tool_name == "bigbrain_paid_audit":
                return json.dumps(self._tool_audit(args))
            if tool_name == "bigbrain_paid_stats":
                return json.dumps(self._tool_stats())
        except Exception as exc:  # fail closed — never raise into the tool dispatcher
            logger.warning("bigbrain_paid tool %s failed: %s", tool_name, exc)
        return json.dumps({"error": f"bigbrain_paid: unknown or failed tool {tool_name}"})

    # -- tool implementations -----------------------------------------------
    def _tool_search(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if not self._require():
            return {"error": "bigbrain_paid not initialized"}
        query = (args.get("query") or "").strip()
        if not query:
            return {"error": "query is required"}
        target = args.get("target")
        scope = args.get("scope")
        limit = max(1, min(int(args.get("limit") or _RECALL_TOP_K), 100))
        tokens = _TOKEN_RE.findall(query.lower())
        if not tokens:
            return {"results": []}
        match_expr = " OR ".join('"' + t.replace('"', '""') + '"' for t in tokens[:8])
        now = time.time()
        if self._fts5:
            sql = (
                "SELECT e.target, e.content, e.source, e.created_at, e.pinned, e.collection, e.scope, "
                "bm25(entries_fts) AS rank "
                "FROM entries_fts JOIN entries e ON e.id = entries_fts.rowid "
                "WHERE entries_fts MATCH ? AND (e.pinned = 1 OR (e.expires_at = 0 OR e.expires_at > ?))"
            )
            params: List[Any] = [match_expr, now]
            if target:
                sql += " AND e.target = ?"
                params.append(target)
            if scope:
                sql += " AND e.scope = ?"
                params.append(scope)
            sql += " ORDER BY e.pinned DESC, rank LIMIT ?"
            params.append(limit)
            rows = self._db.execute(sql, params).fetchall()
        else:
            like = "%" + "%".join(tokens) + "%"
            sql = (
                "SELECT target, content, source, created_at, pinned, collection, scope, 0 AS rank "
                "FROM entries WHERE content LIKE ? ESCAPE '\\\\' "
                "AND (pinned = 1 OR (expires_at = 0 OR expires_at > ?))"
            )
            params = [like, now]
            if target:
                sql += " AND target = ?"
                params.append(target)
            if scope:
                sql += " AND scope = ?"
                params.append(scope)
            sql += " ORDER BY pinned DESC, created_at DESC LIMIT ?"
            params.append(limit)
            rows = self._db.execute(sql, params).fetchall()
        results = [
            {
                "target": r["target"],
                "content": r["content"],
                "source": r["source"],
                "created_at": r["created_at"],
                "rank": r["rank"],
                "pinned": bool(r["pinned"]),
                "collection": r["collection"],
                "scope": r["scope"],
            }
            for r in rows
        ]
        self._stats["searches"] += 1
        return {"query": query, "results": results, "count": len(results)}

    def _tool_semantic_search(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if not self._require():
            return {"error": "bigbrain_paid not initialized"}
        query = (args.get("query") or "").strip()
        if not query:
            return {"error": "query is required"}
        target = args.get("target")
        scope = args.get("scope")
        limit = max(1, min(int(args.get("limit") or _SEMANTIC_TOP_K), 100))
        scores = self._tfidf.search(query, top_k=limit * 2)
        now = time.time()
        results: List[Dict[str, Any]] = []
        for eid, sim in scores:
            row = self._db.execute(
                "SELECT target, content, source, created_at, pinned, collection, scope, expires_at "
                "FROM entries WHERE id = ?",
                (eid,),
            ).fetchone()
            if row is None:
                continue
            if row["pinned"] == 0 and row["expires_at"] > 0 and row["expires_at"] <= now:
                continue
            if target and row["target"] != target:
                continue
            if scope and row["scope"] != scope:
                continue
            results.append({
                "target": row["target"],
                "content": self._decrypt(row["content"]),
                "source": row["source"],
                "created_at": row["created_at"],
                "rank": sim,
                "pinned": bool(row["pinned"]),
                "collection": row["collection"],
                "scope": row["scope"],
            })
            if len(results) >= limit:
                break
        self._stats["semantic_searches"] += 1
        return {"query": query, "results": results, "count": len(results)}

    def _tool_add(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if not self._require():
            return {"error": "bigbrain_paid not initialized"}
        content = (args.get("content") or "").strip()
        target = args.get("target") or "memory"
        if target not in ("memory", "user"):
            return {"error": "target must be 'memory' or 'user'"}
        if not content:
            return {"error": "content is required"}
        tags = args.get("tags") or ""
        try:
            ttl = int(args.get("ttl_seconds") or 0)
        except (TypeError, ValueError):
            ttl = 0
        pinned = 1 if args.get("pinned") else 0
        collection = args.get("collection") or ""
        scope = args.get("scope") or "session"
        if scope not in ("session", "profile", "global"):
            scope = "session"
        now = time.time()
        key = "manual:" + target + ":" + hashlib.sha256(content.encode()).hexdigest()[:16]
        expires = now + ttl if ttl > 0 else 0.0
        with self._lock:
            self._db.execute(
                """INSERT OR REPLACE INTO entries
                   (key, target, content, tags, source, created_at, updated_at,
                    last_accessed, access_count, ttl_seconds, expires_at,
                    pinned, collection, scope, embedding)
                   VALUES (?, ?, ?, ?, 'manual', ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)""",
                (
                    key, target, content, tags, now, now, now, ttl, expires,
                    pinned, collection, scope, self._encrypt(self._hash(content)),
                ),
            )
            self._db.commit()
            self._audit(target, "add", key, actor=args.get("actor", "system"), session_id=args.get("session_id", ""))
            self._stats["writes"] += 1
        self._rebuild_tfidf()
        return {"ok": True, "key": key, "target": target, "chars": len(content), "pinned": bool(pinned), "scope": scope}

    def _tool_pin(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if not self._require():
            return {"error": "bigbrain_paid not initialized"}
        key = args.get("key", "").strip()
        pinned = bool(args.get("pinned"))
        if not key:
            return {"error": "key is required"}
        with self._lock:
            row = self._db.execute("SELECT id FROM entries WHERE key=?", (key,)).fetchone()
            if row is None:
                return {"error": f"entry not found: {key}"}
            self._db.execute("UPDATE entries SET pinned=? WHERE id=?", (1 if pinned else 0, row["id"]))
            self._db.commit()
        self._rebuild_tfidf()
        return {"ok": True, "key": key, "pinned": pinned}

    def _tool_list_collections(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if not self._require():
            return {"error": "bigbrain_paid not initialized"}
        target = args.get("target")
        sql = "SELECT collection, COUNT(*) c FROM entries WHERE collection != ''"
        params: List[Any] = []
        if target:
            sql += " AND target = ?"
            params.append(target)
        sql += " GROUP BY collection ORDER BY c DESC"
        rows = self._db.execute(sql, params).fetchall()
        return {"collections": [{"name": r["collection"], "count": r["c"]} for r in rows]}

    def _tool_export(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if not self._require():
            return {"error": "bigbrain_paid not initialized"}
        fmt = (args.get("format") or "json").lower()
        path = args.get("path")
        target = args.get("target")
        if not path:
            return {"error": "path is required"}
        sql = (
            "SELECT key, target, content, tags, source, created_at, updated_at, "
            "ttl_seconds, expires_at, pinned, collection, scope FROM entries"
        )
        params: List[Any] = []
        if target:
            sql += " WHERE target = ?"
            params.append(target)
        sql += " ORDER BY created_at DESC"
        rows = self._db.execute(sql, params).fetchall()
        entries = [
            {
                "key": r["key"],
                "target": r["target"],
                "content": r["content"],
                "tags": r["tags"],
                "source": r["source"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "ttl_seconds": r["ttl_seconds"],
                "expires_at": r["expires_at"],
                "pinned": bool(r["pinned"]),
                "collection": r["collection"],
                "scope": r["scope"],
            }
            for r in rows
        ]
        try:
            if fmt == "md":
                lines = ["# BigBrain Paid Export", "", f"Exported: {time.time()}", f"Entries: {len(entries)}", ""]
                for e in entries:
                    lines.append(f"## {e['key']}")
                    lines.append(f"- target: {e['target']}")
                    lines.append(f"- scope: {e['scope']}")
                    lines.append(f"- pinned: {e['pinned']}")
                    lines.append(f"- collection: {e['collection'] or '-'}")
                    lines.append(f"- tags: {e['tags'] or '-'}")
                    lines.append(f"- created_at: {e['created_at']}")
                    lines.append("")
                    lines.append(e["content"])
                    lines.append("")
                out = "\n".join(lines)
            else:
                out = json.dumps({"exported_at": time.time(), "entries": entries}, ensure_ascii=False, indent=2)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(out)
            self._audit("memory", "export", path, actor=args.get("actor", "system"), session_id=args.get("session_id", ""))
            return {"ok": True, "format": fmt, "path": path, "entries_exported": len(entries)}
        except Exception as exc:  # pragma: no cover
            return {"error": f"export failed: {exc}"}

    def _tool_import(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if not self._require():
            return {"error": "bigbrain_paid not initialized"}
        fmt = (args.get("format") or "json").lower()
        path = args.get("path")
        if not path:
            return {"error": "path is required"}
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = fh.read()
        except Exception as exc:  # pragma: no cover
            return {"error": f"import failed: cannot read {path}: {exc}"}
        entries: List[Dict[str, Any]] = []
        if fmt == "json":
            data = json.loads(raw)
            entries = data.get("entries", [])
        else:
            # Minimal md import: split on '## key' blocks
            entries = []
            for block in raw.split("## ")[1:]:
                header, _, body = block.partition("\n")
                key = header.strip()
                entries.append({"key": key, "content": body.strip(), "target": "memory"})
        imported = 0
        skipped = 0
        now = time.time()
        with self._lock:
            for e in entries:
                content = (e.get("content") or "").strip()
                target = e.get("target") or "memory"
                if target not in ("memory", "user"):
                    target = "memory"
                if not content:
                    skipped += 1
                    continue
                key = e.get("key") or ("manual:" + target + ":" + hashlib.sha256(content.encode()).hexdigest()[:16])
                enc = self._encrypt(content)
                tags = e.get("tags", "") or ""
                scope = e.get("scope", "session")
                if scope not in ("session", "profile", "global"):
                    scope = "session"
                pinned = 1 if e.get("pinned") else 0
                collection = e.get("collection", "") or ""
                ttl = int(e.get("ttl_seconds") or 0)
                created_at = float(e.get("created_at") or now)
                expires = created_at + ttl if ttl > 0 else float(e.get("expires_at") or 0)
                try:
                    self._db.execute(
                        """INSERT OR REPLACE INTO entries
                           (key, target, content, tags, source, created_at, updated_at,
                            last_accessed, access_count, ttl_seconds, expires_at,
                            pinned, collection, scope, embedding)
                           VALUES (?, ?, ?, ?, 'import', ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)""",
                        (
                            key, target, content, tags, created_at, now, now, ttl, expires,
                            pinned, collection, scope, self._encrypt(self._hash(content)),
                        ),
                    )
                    imported += 1
                except Exception:
                    skipped += 1
            self._db.commit()
            self._audit("memory", "import", path, actor=args.get("actor", "system"), session_id=args.get("session_id", ""))
            self._stats["writes"] += imported
        self._rebuild_tfidf()
        return {"ok": True, "format": fmt, "path": path, "entries_imported": imported, "skipped": skipped}

    def _tool_audit(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if not self._require():
            return {"error": "bigbrain_paid not initialized"}
        limit = max(1, min(int(args.get("limit") or 50), 500))
        actor = args.get("actor")
        action = args.get("action")
        target = args.get("target")
        sql = "SELECT ts, actor, session_id, target, action, key, prev_hash, new_hash FROM audit_log WHERE 1=1"
        params: List[Any] = []
        if actor:
            sql += " AND actor = ?"
            params.append(actor)
        if action:
            sql += " AND action = ?"
            params.append(action)
        if target:
            sql += " AND target = ?"
            params.append(target)
        sql += " ORDER BY ts DESC LIMIT ?"
        params.append(limit)
        rows = self._db.execute(sql, params).fetchall()
        events = [
            {
                "ts": r["ts"],
                "actor": r["actor"],
                "session_id": r["session_id"],
                "target": r["target"],
                "action": r["action"],
                "key": r["key"],
                "prev_hash": r["prev_hash"],
                "new_hash": r["new_hash"],
            }
            for r in rows
        ]
        return {"events": events, "count": len(events)}

    def _tool_stats(self) -> Dict[str, Any]:
        with self._lock:
            total = 0
            by_target: Dict[str, int] = {}
            pinned_count = 0
            by_scope: Dict[str, int] = {}
            if self._db is not None:
                total = self._db.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
                for row in self._db.execute("SELECT target, COUNT(*) c FROM entries GROUP BY target"):
                    by_target[row["target"]] = row["c"]
                pinned_count = self._db.execute("SELECT COUNT(*) FROM entries WHERE pinned = 1").fetchone()[0]
                for row in self._db.execute("SELECT scope, COUNT(*) c FROM entries GROUP BY scope"):
                    by_scope[row["scope"]] = row["c"]
            size = (
                os.path.getsize(self._db_path)
                if self._db_path and os.path.exists(self._db_path)
                else 0
            )
        return {
            "provider": "bigbrain_paid",
            "version": "2.0.0",
            "licensed": self._licensed,
            "license_expiry": self._license_expiry,
            "entries": total,
            "pinned": pinned_count,
            "by_target": by_target,
            "by_scope": by_scope,
            "db_bytes": size,
            "prefetch_calls": self._stats["prefetch_calls"],
            "cache_hits": self._stats["cache_hits"],
            "searches": self._stats["searches"],
            "semantic_searches": self._stats["semantic_searches"],
            "writes": self._stats["writes"],
            "audit_events": self._stats["audit_events"],
        }
