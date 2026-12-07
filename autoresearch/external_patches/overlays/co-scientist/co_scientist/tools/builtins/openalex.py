"""OpenAlex academic search tool (unkeyed, broad CS/ML/science resilient)."""

from __future__ import annotations

import os
import re
import time
from typing import Any

import httpx

from ..base import ToolCtx, ToolResult
from ._http import get_with_retry

OPENALEX_URL = "https://api.openalex.org/works"


def _redact(text: str, api_key: str | None) -> str:
    """Strip the OpenAlex API key from text that may carry a request URL."""
    text = re.sub(r"(api_key=)[^&\s'\"]+", r"\1[redacted]", text)
    return text.replace(api_key, "[redacted]") if api_key else text


def _reconstruct_abstract(inverted: dict[str, list[int]] | None) -> str:
    if not isinstance(inverted, dict) or not inverted:
        return ""
    positions: list[tuple[int, str]] = []
    for word, idxs in inverted.items():
        if not isinstance(idxs, list):
            continue
        for pos in idxs:
            if isinstance(pos, int):
                positions.append((pos, word))
    if not positions:
        return ""
    positions.sort(key=lambda item: item[0])
    return " ".join(word for _, word in positions)[:2500]


class OpenAlexSearchTool:
    name = "literature_openalex"
    description = (
        "Search OpenAlex across computer science, machine learning, robotics, natural sciences, "
        "and engineering literature. Resilient against arXiv/S2 rate limits. Returns title, "
        "abstract, year, citation count, and canonical URLs."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Keywords or technical claim to search."},
            "max_results": {"type": "integer", "minimum": 1, "maximum": 25, "default": 10},
        },
        "required": ["query"],
    }

    def __init__(self, cfg: Any = None) -> None:
        self._cfg = cfg

    async def call(self, args: dict[str, Any], ctx: ToolCtx) -> ToolResult:
        t0 = time.monotonic()
        query = str(args.get("query") or "").strip()
        if not query:
            return ToolResult(is_error=True, error_message="empty query")
        per_page = max(1, min(int(args.get("max_results") or 10), 25))

        params: dict[str, Any] = {
            "search": query,
            "per-page": per_page,
            "mailto": "research@ai-ideas.local",
        }
        api_key = ""
        if self._cfg is not None:
            api_key = getattr(getattr(self._cfg, "secrets", None), "OPENALEX_API_KEY", "") or ""
        api_key = api_key or os.environ.get("OPENALEX_API_KEY", "")
        if api_key:
            params["api_key"] = api_key

        try:
            async with httpx.AsyncClient(timeout=25.0) as client:
                resp = await get_with_retry(client, OPENALEX_URL, params=params)
                data = resp.json()
        except httpx.HTTPStatusError as exc:
            r = exc.response
            return ToolResult(
                is_error=True,
                error_message=f"openalex failed: HTTP {r.status_code} {r.reason_phrase}".rstrip(),
            )
        except Exception as exc:
            return ToolResult(
                is_error=True,
                error_message=f"openalex failed: {_redact(str(exc) or type(exc).__name__, api_key)}",
            )

        out: list[dict[str, Any]] = []
        for item in data.get("results") or []:
            if not isinstance(item, dict):
                continue
            title = str(item.get("display_name") or item.get("title") or "").strip()
            abstract = _reconstruct_abstract(item.get("abstract_inverted_index"))
            doi = str(item.get("doi") or "").strip()
            oa_id = str(item.get("id") or "").strip()
            primary_loc = item.get("primary_location") or {}
            landing = ""
            if isinstance(primary_loc, dict):
                landing = str(primary_loc.get("landing_page_url") or "").strip()
            url = landing or doi or oa_id
            if not title or not url:
                continue
            out.append(
                {
                    "title": title,
                    "url": url,
                    "doi": doi or None,
                    "year": item.get("publication_year"),
                    "cited_by_count": item.get("cited_by_count", 0),
                    "abstract": abstract,
                }
            )

        payload = {"query": query, "n": len(out), "results": out}
        return ToolResult(
            content=payload,
            duration_ms=int((time.monotonic() - t0) * 1000),
            result_bytes=len(str(payload)),
        )
