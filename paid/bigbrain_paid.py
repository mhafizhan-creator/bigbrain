# hermes BigBrain — paid plugin skeleton
#
# Extends the free BigBrain plugin (free/bigbrain/__init__.py). Premium features
# are stubbed here with a clear "paid feature" contract; they activate once a
# license key is validated in initialize().
#
# Install: copy this file + free/bigbrain/__init__.py into
#   $HERMES_HOME/plugins/bigbrain_paid/
# Then:
#   hermes config set memory.provider bigbrain_paid
#   hermes gateway restart

from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, List, Optional

# Vendor the free BigBrain module from the same repo checkout.
_HERE = os.path.dirname(os.path.abspath(__file__))
_FREE = os.path.normpath(os.path.join(_HERE, "..", "free", "bigbrain"))
if _FREE not in sys.path:
    sys.path.insert(0, _FREE)

from bigbrain import BigBrain  # noqa: E402


class PaidBigBrain(BigBrain):
    """BigBrain with paid features. Degrades to free behavior without a license."""

    def name(self) -> str:
        return "bigbrain_paid"

    def __init__(self) -> None:
        super().__init__()
        self._licensed = False
        self._license_key = ""

    def initialize(self, session_id: str, **kwargs: Any) -> None:
        # Free base initializes the WAL/FTS5 store, reaper, etc.
        super().initialize(session_id, **kwargs)
        self._license_key = os.environ.get("BIGBRAIN_LICENSE_KEY", "")
        self._licensed = bool(self._license_key)
        if self._licensed:
            # Premium background jobs (embedder, consolidator, audit flush) start here.
            pass
        else:
            # Paid features degrade gracefully to free behavior.
            pass

    # -- tool schemas (free + premium) --------------------------------------
    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        schemas = super().get_tool_schemas()
        if self._licensed:
            schemas += [
                {
                    "name": "bigbrain_semantic_search",
                    "description": "Semantic (embedding) recall of BigBrain memory.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "target": {"type": "string", "enum": ["memory", "user"]},
                            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                        },
                        "required": ["query"],
                    },
                },
                {
                    "name": "bigbrain_consolidate",
                    "description": "LLM-assisted dedup and consolidation of memory entries.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "dry_run": {"type": "boolean", "default": True},
                        },
                        "required": [],
                    },
                },
                {
                    "name": "bigbrain_export",
                    "description": "Export BigBrain memory to JSON or Markdown.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "format": {"type": "string", "enum": ["json", "md"], "default": "json"},
                            "path": {"type": "string"},
                        },
                        "required": ["path"],
                    },
                },
                {
                    "name": "bigbrain_audit",
                    "description": "Query the BigBrain audit log.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
                            "actor": {"type": "string"},
                            "action": {"type": "string"},
                        },
                        "required": [],
                    },
                },
            ]
        return schemas

    def handle_tool_call(self, tool_name: str, args: Dict[str, Any], **kwargs) -> str:
        if not self._licensed and tool_name in (
            "bigbrain_semantic_search",
            "bigbrain_consolidate",
            "bigbrain_export",
            "bigbrain_audit",
        ):
            return self._paid_error(tool_name)
        return super().handle_tool_call(tool_name, args, **kwargs)

    @staticmethod
    def _paid_error(tool_name: str) -> str:
        return json.dumps(
            {
                "error": (
                    f"{tool_name} is a paid BigBrain feature. "
                    "Activate a paid license (BIGBRAIN_LICENSE_KEY) to unlock it."
                ),
                "paid_feature": True,
            }
        )

    # -- premium feature stubs (licensed only) ------------------------------
    def bigbrain_semantic_search(self, query: str, target: str, limit: int = 8):
        if not self._licensed:
            raise RuntimeError("paid feature")
        # Embed query, cosine-rank stored embeddings, fuse with FTS5 results.
        raise NotImplementedError("semantic search: embeddings backend to be wired")

    def bigbrain_consolidate(self, dry_run: bool = True):
        if not self._licensed:
            raise RuntimeError("paid feature")
        # Embedding-similarity candidate merges; write only when dry_run=False.
        raise NotImplementedError("consolidation: dedup job to be wired")

    def bigbrain_export(self, fmt: str, path: str):
        if not self._licensed:
            raise RuntimeError("paid feature")
        raise NotImplementedError("export: JSON/Markdown writer to be wired")

    def bigbrain_audit(self, limit: int, actor: str, action: str):
        if not self._licensed:
            raise RuntimeError("paid feature")
        raise NotImplementedError("audit log: append-only audit table to be wired")
