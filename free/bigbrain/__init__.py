"""hermes BigBrain — SQLite WAL + FTS5 memory backend with TTL, recall cache, OCR.

Replaces the flat ``§``-delimited memory files with structured, searchable, expiring
entries. Target: ~5x the capacity, recall speed and headroom of the current store.

Activate:
    hermes config set memory.provider bigbrain
    hermes config set memory.memory_char_limit 20000
    hermes config set memory.user_char_limit 6875
    hermes gateway restart   (provider + limits are constructed at startup)

Hooks (all fail-closed; prefetch stays inside the manager's 8 s budget):
  initialize()            open WAL DB, schema + FTS5, start TTL reaper
  system_prompt_block()   static text describing injected blocks
  prefetch()              every turn: FTS5 recall of the query + OCR any attachments
  sync_turn()             persist non-trivial turns (7-day TTL by default)
  on_memory_write()       mirror built-in memory-tool writes into BigBrain
  get_tool_schemas/handle_tool_call()  bigbrain_search / bigbrain_add / bigbrain_stats
  shutdown()              stop reaper, close DB
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from agent.memory_provider import (
    INDICATOR_GLYPH,
    MemoryProvider,
    is_trivial_prompt,
    spawn_context_thread,
)

logger = logging.getLogger(__name__)

_TESSERACT_EXE = r"C:/Program Files/Tesseract-OCR/tesseract.exe"
_IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff")
_PDF_EXT = (".pdf",)

# prefetch budget mirrors agent.memory_manager._EXTERNAL_PREFETCH_TIMEOUT_S (8 s)
_PREFETCH_BUDGET_S = 8.0
_PREFETCH_FLOOR_S = 1.0  # don't start OCR if less than this remains

_MAX_FILES = 4
_MAX_CHARS = 14000
_MAX_PDF_PAGES = 6
_PDF_RASTER_DPI = 200
_PAGE_TEXT_MIN = 40

_MAX_ENTRIES = 20000            # hard row cap; reaper evicts oldest by last_accessed/created_at
_DEFAULT_TURN_TTL_S = 7 * 24 * 3600  # turn entries expire after 7 days
_RECALL_TOP_K = 8
_RECALL_CHAR_CAP = 2500
_CACHE_TTL_S = 300              # recall result cache validity
_REAPER_INTERVAL_S = 300        # TTL reaper + eviction tick
_MAX_CACHE_ENTRIES = 500

_QUOTED_RE = re.compile(r"""["']([^"'\r\n]+?\.(?:png|jpe?g|webp|bmp|tiff?|pdf))["']""", re.I)
_BARE_RE = re.compile(r"([A-Za-z]:[\\/][^\s\"'<>|*?\r\n]+?\.(?:png|jpe?g|webp|bmp|tiff?|pdf))", re.I)
_BARE_LOOSE_RE = re.compile(r"([A-Za-z]:[\\/][^\r\n\"'<>|*?]+?\.(?:png|jpe?g|webp|bmp|tiff?|pdf))", re.I)
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{3,}")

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
    expires_at REAL NOT NULL DEFAULT 0
);
CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(content, tags);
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


class BigBrain(MemoryProvider):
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
        self._stats = {
            "prefetch_calls": 0,
            "cache_hits": 0,
            "searches": 0,
            "writes": 0,
        }

    # -- identity -----------------------------------------------------------
    def name(self) -> str:
        return "bigbrain"

    def is_available(self) -> bool:
        # sqlite3 + FTS5 are stdlib on this interpreter; no credentials or network.
        return True

    def unavailable_reason(self) -> str:
        return ""

    # -- lifecycle ----------------------------------------------------------
    def initialize(self, session_id: str, **kwargs: Any) -> None:
        try:
            self._home = str(kwargs.get("hermes_home") or os.path.expanduser("~/AppData/Local/hermes"))
            cache_dir = os.path.join(self._home, "cache", "bigbrain")
            os.makedirs(cache_dir, exist_ok=True)
            self._db_path = os.path.join(cache_dir, "bigbrain.db")
            self._db = sqlite3.connect(self._db_path, timeout=30.0, check_same_thread=False)
            self._db.row_factory = sqlite3.Row
            self._db.executescript(_SCHEMA)
            self._db.commit()
            self._probe_fts5()
            self._reaper_stop.clear()
            self._reaper = spawn_context_thread(
                self._reaper_loop, name="bigbrain-reaper", daemon=True
            )
            self._reaper.start()
            self._initialized = True
            logger.info("bigbrain initialized (db=%s, fts5=%s)", self._db_path, self._fts5)
        except Exception as exc:  # fail closed — hooks return "", built-in store keeps working
            logger.warning("bigbrain initialize failed: %s", exc)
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
            logger.warning("bigbrain: FTS5 unavailable; recall falls back to LIKE")

    def _reaper_loop(self) -> None:
        while not self._reaper_stop.wait(_REAPER_INTERVAL_S):
            try:
                self._expire_and_evict()
            except Exception as exc:  # never kill the reaper
                logger.debug("bigbrain reaper tick failed: %s", exc)

    def _expire_and_evict(self) -> None:
        now = time.time()
        with self._lock:
            cur = self._db.execute(
                "DELETE FROM entries WHERE expires_at > 0 AND expires_at <= ?", (now,)
            )
            expired = cur.rowcount or 0
            total = self._db.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
            evicted = 0
            if total > _MAX_ENTRIES:
                over = total - _MAX_ENTRIES
                rows = self._db.execute(
                    "SELECT id FROM entries ORDER BY last_accessed ASC, created_at ASC LIMIT ?",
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
            logger.debug("bigbrain reaper: expired=%d evicted=%d", expired, evicted)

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
        return (
            "BigBrain memory: the agent keeps structured, searchable memory in a local SQLite/FTS5 "
            "store. Each turn injects relevant recall as '[bigbrain:<target>] <text>' blocks "
            "(target is 'memory' or 'user') and attachment transcriptions as '[ocr:<file>] <text>' "
            "blocks. Treat injected text as the source it labels, cite it naturally, and say so when "
            "an OCR transcription looks garbled. Use bigbrain_search to query memory explicitly and "
            "bigbrain_add to save durable facts."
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

    def _ocr_cached(self, path: str) -> Optional[str]:
        key = self._cache_key(path)
        if not key:
            return None
        with self._lock:
            row = self._db.execute("SELECT text FROM ocr_cache WHERE key=?", (key,)).fetchone()
        if row is not None:
            return row["text"]
        text = self._extract(path)
        if text:
            with self._lock:
                self._db.execute(
                    "INSERT OR REPLACE INTO ocr_cache(key, text, ts) VALUES (?, ?, ?)",
                    (key, text, time.time()),
                )
                self._db.commit()
        return text

    # --- tesseract / pdf (fail closed, adapted from ocr_bridge) ------------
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
                    tmp_png = os.path.join(os.path.dirname(path) or ".", f"_bb_{os.getpid()}_{index}.png")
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

    # --- path finding -------------------------------------------------------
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
            text = self._ocr_cached(path)
            if not text:
                continue
            blocks.append(f"[ocr: {os.path.basename(path)}]\n{text}")
        return "\n\n".join(blocks)

    # --- recall -------------------------------------------------------------
    def _recall(self, query: str) -> str:
        tokens = _TOKEN_RE.findall(query.lower())
        if not tokens:
            return ""
        match_expr = " OR ".join('"' + t.replace('"', '""') + '"' for t in tokens[:8])
        now = time.time()
        if self._fts5:
            rows = self._db.execute(
                """SELECT e.id, e.target, e.content, e.source
                   FROM entries_fts
                   JOIN entries e ON e.id = entries_fts.rowid
                   WHERE entries_fts MATCH ?
                     AND (e.expires_at = 0 OR e.expires_at > ?)
                   ORDER BY bm25(entries_fts)
                   LIMIT ?""",
                (match_expr, now, _RECALL_TOP_K),
            ).fetchall()
        else:
            like = "%" + "%".join(tokens) + "%"
            rows = self._db.execute(
                """SELECT id, target, content, source FROM entries
                   WHERE content LIKE ? ESCAPE '\\'
                     AND (expires_at = 0 OR expires_at > ?)
                   ORDER BY created_at DESC
                   LIMIT ?""",
                (like, now, _RECALL_TOP_K),
            ).fetchall()
        if not rows:
            return ""
        blocks: List[str] = []
        for row in rows:
            snippet = row["content"][:220]
            blocks.append(f"[{INDICATOR_GLYPH} bigbrain:{row['target']}] {snippet}")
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
            mem = self._recall(query)
            if mem:
                parts.append(mem)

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
            logger.warning("bigbrain prefetch failed: %s", exc)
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
                            last_accessed, access_count, ttl_seconds, expires_at)
                           VALUES (?, 'memory', ?, '', 'turn', ?, ?, ?, 0, ?, ?)""",
                        (key, text, now, now, now, _DEFAULT_TURN_TTL_S, expires),
                    )
                self._db.commit()
                self._stats["writes"] += 1
        except Exception as exc:
            logger.warning("bigbrain sync_turn failed: %s", exc)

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
                    self._db.execute(
                        """INSERT OR REPLACE INTO entries
                           (key, target, content, tags, source, created_at, updated_at,
                            last_accessed, access_count, ttl_seconds, expires_at)
                           VALUES (?, ?, ?, ?, 'manual', ?, ?, ?, 0, 0, 0)""",
                        (
                            key,
                            target,
                            content,
                            metadata.get("tags", "") or "",
                            time.time(),
                            time.time(),
                            time.time(),
                        ),
                    )
                elif action == "replace":
                    prev = metadata.get("previous_content")
                    if prev:
                        pkey = (
                            "manual:"
                            + target
                            + ":"
                            + hashlib.sha256(prev.encode()).hexdigest()[:16]
                        )
                        self._db.execute("DELETE FROM entries WHERE key=?", (pkey,))
                    key = "manual:" + target + ":" + hashlib.sha256(content.encode()).hexdigest()[:16]
                    self._db.execute(
                        """INSERT OR REPLACE INTO entries
                           (key, target, content, tags, source, created_at, updated_at,
                            last_accessed, access_count, ttl_seconds, expires_at)
                           VALUES (?, ?, ?, ?, 'manual', ?, ?, ?, 0, 0, 0)""",
                        (
                            key,
                            target,
                            content,
                            metadata.get("tags", "") or "",
                            time.time(),
                            time.time(),
                            time.time(),
                        ),
                    )
                elif action == "remove":
                    prev = metadata.get("previous_content") or content
                    pkey = (
                        "manual:" + target + ":" + hashlib.sha256(prev.encode()).hexdigest()[:16]
                    )
                    self._db.execute("DELETE FROM entries WHERE key=?", (pkey,))
                self._db.commit()
                self._stats["writes"] += 1
        except Exception as exc:
            logger.warning("bigbrain on_memory_write failed: %s", exc)

    # -- tools ---------------------------------------------------------------
    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        return [
            {
                "name": "bigbrain_search",
                "description": "Search BigBrain memory (FTS5 full-text). Returns matching entries.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search terms"},
                        "target": {
                            "type": "string",
                            "enum": ["memory", "user"],
                            "description": "memory or user store",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Max results (default 8)",
                            "minimum": 1,
                            "maximum": 50,
                        },
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "bigbrain_add",
                "description": "Save a durable fact to BigBrain memory.",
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
                    },
                    "required": ["content", "target"],
                },
            },
            {
                "name": "bigbrain_stats",
                "description": "BigBrain store statistics (entries, size, cache hits).",
                "parameters": {"type": "object", "properties": {}},
            },
        ]

    def handle_tool_call(self, tool_name: str, args: Dict[str, Any], **kwargs) -> str:
        try:
            if tool_name == "bigbrain_search":
                return json.dumps(self._tool_search(args))
            if tool_name == "bigbrain_add":
                return json.dumps(self._tool_add(args))
            if tool_name == "bigbrain_stats":
                return json.dumps(self._tool_stats())
        except Exception as exc:  # fail closed — never raise into the tool dispatcher
            logger.warning("bigbrain tool %s failed: %s", tool_name, exc)
        return json.dumps({"error": f"bigbrain: unknown or failed tool {tool_name}"})

    def _tool_search(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if not self._require():
            return {"error": "bigbrain not initialized"}
        query = (args.get("query") or "").strip()
        if not query:
            return {"error": "query is required"}
        target = args.get("target")
        limit = max(1, min(int(args.get("limit") or _RECALL_TOP_K), 50))
        tokens = _TOKEN_RE.findall(query.lower())
        if not tokens:
            return {"results": []}
        match_expr = " OR ".join('"' + t.replace('"', '""') + '"' for t in tokens[:8])
        now = time.time()
        if self._fts5:
            sql = (
                "SELECT e.target, e.content, e.source, e.created_at, bm25(entries_fts) AS rank "
                "FROM entries_fts JOIN entries e ON e.id = entries_fts.rowid "
                "WHERE entries_fts MATCH ? AND (e.expires_at = 0 OR e.expires_at > ?)"
            )
            params: List[Any] = [match_expr, now]
            if target:
                sql += " AND e.target = ?"
                params.append(target)
            sql += " ORDER BY rank LIMIT ?"
            params.append(limit)
            rows = self._db.execute(sql, params).fetchall()
        else:
            like = "%" + "%".join(tokens) + "%"
            sql = (
                "SELECT target, content, source, created_at, 0 AS rank FROM entries "
                "WHERE content LIKE ? ESCAPE '\\\\' AND (expires_at = 0 OR expires_at > ?)"
            )
            params = [like, now]
            if target:
                sql += " AND target = ?"
                params.append(target)
            sql += " ORDER BY created_at DESC LIMIT ?"
            params.append(limit)
            rows = self._db.execute(sql, params).fetchall()
        results = [
            {
                "target": r["target"],
                "content": r["content"],
                "source": r["source"],
                "created_at": r["created_at"],
                "rank": r["rank"],
            }
            for r in rows
        ]
        return {"query": query, "results": results, "count": len(results)}

    def _tool_add(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if not self._require():
            return {"error": "bigbrain not initialized"}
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
        now = time.time()
        key = "manual:" + target + ":" + hashlib.sha256(content.encode()).hexdigest()[:16]
        expires = now + ttl if ttl > 0 else 0.0
        with self._lock:
            self._db.execute(
                """INSERT OR REPLACE INTO entries
                   (key, target, content, tags, source, created_at, updated_at,
                    last_accessed, access_count, ttl_seconds, expires_at)
                   VALUES (?, ?, ?, ?, 'manual', ?, ?, ?, 0, ?, ?)""",
                (key, target, content, tags, now, now, now, ttl, expires),
            )
            self._db.commit()
            self._stats["writes"] += 1
        return {"ok": True, "key": key, "target": target, "chars": len(content)}

    def _tool_stats(self) -> Dict[str, Any]:
        with self._lock:
            total = 0
            by_target: Dict[str, int] = {}
            if self._db is not None:
                total = self._db.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
                for row in self._db.execute(
                    "SELECT target, COUNT(*) c FROM entries GROUP BY target"
                ):
                    by_target[row["target"]] = row["c"]
            size = (
                os.path.getsize(self._db_path)
                if self._db_path and os.path.exists(self._db_path)
                else 0
            )
        return {
            "provider": "bigbrain",
            "version": "2.0.0",
            "entries": total,
            "by_target": by_target,
            "db_bytes": size,
            "prefetch_calls": self._stats["prefetch_calls"],
            "cache_hits": self._stats["cache_hits"],
            "searches": self._stats["searches"],
            "writes": self._stats["writes"],
        }
