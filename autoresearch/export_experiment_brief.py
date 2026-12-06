#!/usr/bin/env python3
"""Export structured experiment briefs from Co-Scientist or compact bounded memory."""

from __future__ import annotations

import argparse
import json
import pathlib
import sqlite3
from typing import Any

from autoresearch.harnesses import HarnessPlugin, load_harness, normalize_backend
from autoresearch.memory_index import DEFAULT_COMPACT_DB, open_db, search_memory

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_COSCI_DB = ROOT / "tmp" / "coscientist_data" / "co_scientist.db"
LEGACY_COSCI_DB = ROOT / "tmp" / "coscientist_vla_data" / "co_scientist.db"
DEFAULT_MAX_ERROR_RETRIES = 3


def resolve_default_cosci_db() -> pathlib.Path:
    if DEFAULT_COSCI_DB.is_file():
        return DEFAULT_COSCI_DB
    if LEGACY_COSCI_DB.is_file():
        return LEGACY_COSCI_DB
    return DEFAULT_COSCI_DB


def cosci_db_from_config(cosci_cfg_path: pathlib.Path) -> pathlib.Path:
    try:
        import tomllib
    except ModuleNotFoundError:  # pragma: no cover
        import tomli as tomllib  # type: ignore[no-redef]
    raw = tomllib.loads(cosci_cfg_path.read_text(encoding="utf-8"))
    rel = str((raw.get("storage") or {}).get("data_dir") or "../../tmp/coscientist_data")
    data_dir = (cosci_cfg_path.parent / rel).resolve()
    return data_dir / "co_scientist.db"


def resolve_cosci_db_for_harness(harness: HarnessPlugin | str = "robomme") -> pathlib.Path:
    """Resolve `co_scientist.db` consistently from `plugin.coscientist_config_path()`."""
    plugin = load_harness(harness)
    cfg_path = plugin.coscientist_config_path()
    if cfg_path.is_file():
        configured = cosci_db_from_config(cfg_path)
        if configured.is_file():
            return configured
        if configured == DEFAULT_COSCI_DB.resolve() and LEGACY_COSCI_DB.is_file():
            return LEGACY_COSCI_DB
        return configured
    return resolve_default_cosci_db()


def _load_cosci_artifact_record(data_dir: pathlib.Path, artifact_path: str) -> dict[str, Any]:
    if not artifact_path:
        return {}
    cand = (data_dir / artifact_path).resolve()
    try:
        cand.relative_to(data_dir.resolve())
    except ValueError:
        return {}
    if not cand.is_file():
        return {}
    try:
        payload = json.loads(cand.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    rec = payload.get("record")
    return rec if isinstance(rec, dict) else {}


def _brief_harness_fields(
    harness: HarnessPlugin | str = "robomme",
    backend: str = "ssh3",
) -> dict[str, Any]:
    plugin = load_harness(harness)
    norm_backend = normalize_backend(backend)
    return {
        "domain": plugin.name,
        "theme": plugin.default_theme,
        "target_harness": plugin.target_harness_label(norm_backend),
        "editable_whitelist": [plugin.editable_filename],
        "primary_metric": plugin.primary_metric,
        "metric_direction": plugin.metric_direction,
    }


def _hypothesis_matches_plugin(
    plugin: HarnessPlugin,
    *,
    research_goal: str,
    title: str,
    summary: str,
    expected_goal: str | None = None,
) -> bool:
    goal_clean = (research_goal or "").strip().lower()
    if expected_goal and goal_clean and goal_clean == expected_goal.strip().lower():
        return True
    default_goal = (getattr(plugin, "default_goal", "") or "").strip().lower()
    if default_goal and goal_clean == default_goal:
        return True
    domain_tokens = [
        tok.strip().lower()
        for tok in (plugin.name, *(getattr(plugin, "awr_theme_keywords", ()) or ()))
        if tok and tok.strip()
    ]
    if not domain_tokens:
        return True
    haystack = f"{research_goal}\n{title}\n{summary}".lower()
    return any(tok in haystack for tok in domain_tokens)


def export_from_coscientist(
    cosci_db: pathlib.Path | None = None,
    *,
    session_id: str | None = None,
    expected_goal: str | None = None,
    limit: int = 5,
    only_untested: bool = False,
    max_error_retries: int | None = DEFAULT_MAX_ERROR_RETRIES,
    compact_db: pathlib.Path = DEFAULT_COMPACT_DB,
    harness: HarnessPlugin | str = "robomme",
    backend: str = "ssh3",
) -> list[dict[str, Any]]:
    plugin = load_harness(harness)
    eff_cosci_db = (
        pathlib.Path(cosci_db)
        if cosci_db is not None
        else resolve_cosci_db_for_harness(plugin)
    )
    if not eff_cosci_db.is_file():
        return []

    h_fields = _brief_harness_fields(plugin, backend)
    eff_err_cap = (
        int(max_error_retries)
        if (max_error_retries is not None and int(max_error_retries) > 0)
        else 0
    )
    tested_hyp_ids: list[str] = []
    if only_untested and pathlib.Path(compact_db).is_file():
        mconn = open_db(compact_db)
        try:
            tested_hyp_ids = sorted(
                {
                    str(r["item_id"]).removeprefix("cosci:")
                    for r in mconn.execute(
                        """
                        SELECT item_id
                        FROM empirical_runs
                        WHERE item_id LIKE 'cosci:%'
                          AND domain = ?
                        GROUP BY item_id
                        HAVING SUM(CASE WHEN UPPER(COALESCE(stage15_decision, '')) != 'ERROR' THEN 1 ELSE 0 END) > 0
                            OR (? > 0 AND SUM(CASE WHEN UPPER(COALESCE(stage15_decision, '')) = 'ERROR' THEN 1 ELSE 0 END) >= ?)
                        """,
                        (plugin.name, eff_err_cap, eff_err_cap),
                    )
                    if r["item_id"]
                }
            )
        finally:
            mconn.close()

    conn = sqlite3.connect(f"file:{eff_cosci_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        params: list[Any] = []
        where = "WHERE h.state NOT IN ('rejected', 'quarantined', 'retired')"
        if session_id:
            where += " AND h.session_id = ?"
            params.append(session_id)
        if only_untested and tested_hyp_ids:
            placeholders = ",".join("?" for _ in tested_hyp_ids)
            where += f" AND h.id NOT IN ({placeholders})"
            params.extend(tested_hyp_ids)
        fetch_cap = max(1, int(limit)) if session_id else max(25, int(limit) * 8)
        rows = conn.execute(
            f"""
            SELECT h.id, h.session_id, h.created_at, h.strategy, h.title, h.summary,
                   h.full_text, h.artifact_path, h.elo, h.matches_played, h.state,
                   COALESCE(s.research_goal, '') AS research_goal
            FROM hypotheses h
            LEFT JOIN sessions s ON s.id = h.session_id
            {where}
            ORDER BY CASE WHEN h.elo IS NULL THEN 0 ELSE 1 END DESC,
                     h.elo DESC,
                     h.matches_played DESC,
                     h.created_at DESC
            LIMIT ?
            """,
            [*params, fetch_cap],
        ).fetchall()
        data_dir = eff_cosci_db.parent
        out: list[dict[str, Any]] = []
        for r in rows:
            if session_id is None and not _hypothesis_matches_plugin(
                plugin,
                research_goal=str(r["research_goal"] or ""),
                title=str(r["title"] or ""),
                summary=str(r["summary"] or ""),
                expected_goal=expected_goal,
            ):
                continue
            item_id = f"cosci:{r['id']}"
            rec = _load_cosci_artifact_record(data_dir, str(r["artifact_path"] or ""))
            statement = str(rec.get("statement") or r["summary"] or r["title"] or "").strip()
            mechanism = str(rec.get("mechanism") or r["full_text"] or r["summary"] or "").strip()
            outcomes = str(rec.get("anticipated_outcomes") or "").strip()
            novelty = str(rec.get("novelty_argument") or "").strip()
            out.append(
                {
                    "item_id": item_id,
                    "source": "co-scientist",
                    "session_id": r["session_id"],
                    "state": r["state"],
                    "title": r["title"],
                    "statement": statement,
                    "mechanism": mechanism[:3000],
                    "falsification_experiment": outcomes,
                    "novelty_argument": novelty,
                    "elo": r["elo"],
                    "matches_played": r["matches_played"],
                    **h_fields,
                }
            )
            if len(out) >= max(1, int(limit)):
                break
        return out
    finally:
        conn.close()


def export_from_compact_memory(
    query: str | None = None,
    *,
    db_path: pathlib.Path = DEFAULT_COMPACT_DB,
    only_awr_ready: bool = True,
    only_untested: bool = False,
    max_error_retries: int | None = DEFAULT_MAX_ERROR_RETRIES,
    limit: int = 5,
    harness: HarnessPlugin | str = "robomme",
    backend: str = "ssh3",
    enforce_domain_keywords: bool = False,
) -> list[dict[str, Any]]:
    plugin = load_harness(harness)
    h_fields = _brief_harness_fields(plugin, backend)
    raw_query = query.strip() if isinstance(query, str) else ""
    eff_query = raw_query or plugin.default_query.strip()
    excluded_ids: set[str] = set()
    if only_untested and pathlib.Path(db_path).is_file():
        eff_err_cap = (
            int(max_error_retries)
            if (max_error_retries is not None and int(max_error_retries) > 0)
            else 0
        )
        mconn = open_db(db_path)
        try:
            excluded_ids = {
                str(r["item_id"])
                for r in mconn.execute(
                    """
                    SELECT item_id
                    FROM empirical_runs
                    WHERE item_id IS NOT NULL
                      AND domain = ?
                    GROUP BY item_id
                    HAVING SUM(CASE WHEN UPPER(COALESCE(stage15_decision, '')) != 'ERROR' THEN 1 ELSE 0 END) > 0
                        OR (? > 0 AND SUM(CASE WHEN UPPER(COALESCE(stage15_decision, '')) = 'ERROR' THEN 1 ELSE 0 END) >= ?)
                    """,
                    (plugin.name, eff_err_cap, eff_err_cap),
                )
                if r["item_id"]
            }
        finally:
            mconn.close()
    search_cap = (
        max(limit * 4, 20)
        if (enforce_domain_keywords or only_untested)
        else limit
    )
    hits = search_memory(
        eff_query,
        db_path=db_path,
        top_k=search_cap,
        only_awr_ready=only_awr_ready,
        include_revised=True,
        exclude_item_ids=excluded_ids if only_untested else None,
    )
    kw_lower = [
        k.strip().lower()
        for k in (plugin.awr_theme_keywords if enforce_domain_keywords else ())
        if k and k.strip()
    ]
    briefs: list[dict[str, Any]] = []
    for h in hits:
        if only_untested and h.get("item_id") in excluded_ids:
            continue
        body = h.get("revised_markdown") or h.get("summary") or ""
        if kw_lower:
            hay = f"{h.get('theme', '')}\n{h.get('title', '')}\n{h.get('summary', '')}\n{body}".lower()
            if not any(kw in hay for kw in kw_lower):
                continue
        item_fields = dict(h_fields)
        if h.get("theme"):
            item_fields["theme"] = h["theme"]
        briefs.append(
            {
                "item_id": h["item_id"],
                "source": "ai-ideas-awr" if h.get("awr_ready") else "ai-ideas-ledger",
                "title": h["title"],
                "statement": h["summary"],
                "mechanism": body[:2500],
                "prior_verdict": h["verdict"],
                "prior_reason": h["reason"],
                "empirical_runs": h.get("empirical_runs", []),
                **item_fields,
            }
        )
        if len(briefs) >= max(1, int(limit)):
            break
    return briefs


def list_untested_awr_candidates(
    *,
    db_path: pathlib.Path = DEFAULT_COMPACT_DB,
    limit: int = 5,
    harness: HarnessPlugin | str = "robomme",
    backend: str = "ssh3",
    theme_keywords: tuple[str, ...] | None = None,
    max_error_retries: int | None = DEFAULT_MAX_ERROR_RETRIES,
) -> list[dict[str, Any]]:
    """List untested `awr_ready=1` candidates matching optional domain `theme_keywords`."""
    if not pathlib.Path(db_path).is_file():
        return []
    plugin = load_harness(harness)
    h_fields = _brief_harness_fields(plugin, backend)
    keywords = (
        plugin.awr_theme_keywords
        if theme_keywords is None
        else tuple(k for k in theme_keywords if k)
    )
    eff_err_cap = (
        int(max_error_retries)
        if (max_error_retries is not None and int(max_error_retries) > 0)
        else 0
    )

    conn = open_db(db_path)
    try:
        params: list[Any] = []
        kw_clause = ""
        if keywords:
            parts: list[str] = []
            for kw in keywords:
                pat = f"%{kw}%"
                parts.append(
                    "m.theme LIKE ? OR m.title LIKE ? OR m.revised_markdown LIKE ? OR m.summary LIKE ?"
                )
                params.extend([pat, pat, pat, pat])
            kw_clause = " AND (" + " OR ".join(parts) + ")"

        rows = conn.execute(
            f"""
            SELECT m.*
            FROM memory_items m
            WHERE m.awr_ready = 1
              AND NOT EXISTS (
                  SELECT 1
                  FROM empirical_runs e
                  WHERE e.item_id = m.item_id
                    AND UPPER(COALESCE(e.stage15_decision, '')) != 'ERROR'
                    AND e.domain = ?
              )
              AND (
                  ? <= 0
                  OR (
                      SELECT COUNT(*)
                      FROM empirical_runs e2
                      WHERE e2.item_id = m.item_id
                        AND UPPER(COALESCE(e2.stage15_decision, '')) = 'ERROR'
                        AND e2.domain = ?
                  ) < ?
              )
              {kw_clause}
            ORDER BY m.row_number DESC
            LIMIT ?
            """,
            [plugin.name, eff_err_cap, plugin.name, eff_err_cap, *params, max(1, int(limit))],
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item_fields = dict(h_fields)
            if r["theme"]:
                item_fields["theme"] = r["theme"]
            out.append(
                {
                    "item_id": r["item_id"],
                    "source": "ai-ideas-awr",
                    "title": r["title"],
                    "statement": r["summary"],
                    "mechanism": (r["revised_markdown"] or r["summary"])[:2500],
                    **item_fields,
                }
            )
        return out
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export structured experiment briefs.")
    parser.add_argument("--harness", type=str, default="robomme")
    parser.add_argument("--backend", type=str, default="ssh3")
    parser.add_argument("--source", choices=("auto", "coscientist", "awr"), default="auto")
    parser.add_argument("--query", type=str, default=None)
    parser.add_argument("--limit", type=int, default=3)
    parser.add_argument("--out", type=pathlib.Path, default=None)
    args = parser.parse_args(argv)

    plugin = load_harness(args.harness)
    briefs: list[dict[str, Any]] = []
    if args.source in ("auto", "coscientist"):
        briefs = export_from_coscientist(
            limit=args.limit,
            only_untested=True,
            harness=plugin,
            backend=args.backend,
        )
    norm_query = (
        args.query.strip()
        if isinstance(args.query, str) and args.query.strip()
        else None
    )
    if not briefs and args.source in ("auto", "awr"):
        if norm_query is not None:
            briefs = export_from_compact_memory(
                norm_query,
                limit=args.limit,
                harness=plugin,
                backend=args.backend,
                enforce_domain_keywords=False,
            )
        else:
            briefs = list_untested_awr_candidates(
                limit=args.limit,
                harness=plugin,
                backend=args.backend,
            )
            if not briefs:
                briefs = export_from_compact_memory(
                    plugin.default_query,
                    limit=args.limit,
                    only_untested=True,
                    max_error_retries=DEFAULT_MAX_ERROR_RETRIES,
                    harness=plugin,
                    backend=args.backend,
                    enforce_domain_keywords=True,
                )

    payload = json.dumps(briefs, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
