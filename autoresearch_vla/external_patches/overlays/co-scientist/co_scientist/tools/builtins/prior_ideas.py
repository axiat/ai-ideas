"""Bounded top-K historical idea & empirical VLA run lookup without context pollution."""

from __future__ import annotations

import asyncio
import os
import pathlib
import sys
import time
from typing import Any

from ..base import ToolCtx, ToolResult

_AI_IDEAS_ROOT = pathlib.Path(__file__).resolve().parents[5]


def _query_compact_db(query: str, top_k: int, only_awr_ready: bool) -> dict[str, Any]:
    db_override = os.environ.get("COSCI_PRIOR_IDEAS_DB", "").strip()
    db_path = (
        pathlib.Path(db_override)
        if db_override
        else (_AI_IDEAS_ROOT / ".ai-ideas" / "compact_memory.sqlite3")
    )
    if not db_path.is_file():
        return {"query": query, "n": 0, "results": [], "note": "compact_memory.sqlite3 not present"}

    if str(_AI_IDEAS_ROOT) not in sys.path:
        sys.path.insert(0, str(_AI_IDEAS_ROOT))
    from autoresearch_vla.memory_index import search_memory

    hits = search_memory(
        query,
        db_path=db_path,
        top_k=top_k,
        only_awr_ready=only_awr_ready,
        include_revised=False,
    )
    return {"query": query, "n": len(hits), "results": hits}


class PriorIdeasSearchTool:
    name = "literature_prior_ideas"
    description = (
        "Search the local bounded SQLite index of 2,670+ previously evaluated Embodied AI / VLA "
        "ideas, review rejection causes, AwR revisions, and ssh3 RoboMME empirical benchmarks. "
        "Use this to avoid repeating dead-end ideas and build on empirical findings."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Mechanism, failure mode, or VLA memory concept to check against prior attempts.",
            },
            "top_k": {"type": "integer", "minimum": 1, "maximum": 8, "default": 5},
            "only_awr_ready": {"type": "boolean", "default": False},
        },
        "required": ["query"],
    }

    async def call(self, args: dict[str, Any], ctx: ToolCtx) -> ToolResult:
        t0 = time.monotonic()
        query = str(args.get("query") or "").strip()
        if not query:
            return ToolResult(is_error=True, error_message="empty query")
        top_k = max(1, min(int(args.get("top_k") or 5), 8))
        only_awr = bool(args.get("only_awr_ready", False))
        try:
            payload = await asyncio.to_thread(_query_compact_db, query, top_k, only_awr)
        except Exception as exc:
            return ToolResult(is_error=True, error_message=f"prior_ideas lookup failed: {exc}")
        return ToolResult(
            content=payload,
            duration_ms=int((time.monotonic() - t0) * 1000),
            result_bytes=len(str(payload)),
        )
