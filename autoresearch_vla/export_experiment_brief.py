#!/usr/bin/env python3
"""Export structured VLA experiment briefs from Co-Scientist or ai-ideas compact memory."""

from __future__ import annotations

import argparse
import json
import pathlib
import sqlite3
from typing import Any

from autoresearch_vla.memory_index import DEFAULT_COMPACT_DB, open_db, search_memory

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_COSCI_DB = ROOT / "tmp" / "coscientist_vla_data" / "co_scientist.db"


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


def export_from_coscientist(
    cosci_db: pathlib.Path = DEFAULT_COSCI_DB,
    *,
    session_id: str | None = None,
    limit: int = 5,
    only_untested: bool = False,
    compact_db: pathlib.Path = DEFAULT_COMPACT_DB,
) -> list[dict[str, Any]]:
    cosci_db = pathlib.Path(cosci_db)
    if not cosci_db.is_file():
        return []

    tested_hyp_ids: list[str] = []
    if only_untested and pathlib.Path(compact_db).is_file():
        mconn = open_db(compact_db)
        try:
            tested_hyp_ids = sorted(
                {
                    str(r["item_id"]).removeprefix("cosci:")
                    for r in mconn.execute(
                        "SELECT DISTINCT item_id FROM empirical_runs WHERE item_id LIKE 'cosci:%'"
                    )
                    if r["item_id"]
                }
            )
        finally:
            mconn.close()

    conn = sqlite3.connect(f"file:{cosci_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        params: list[Any] = []
        where = "WHERE state NOT IN ('rejected', 'quarantined', 'retired')"
        if session_id:
            where += " AND session_id = ?"
            params.append(session_id)
        if only_untested and tested_hyp_ids:
            placeholders = ",".join("?" for _ in tested_hyp_ids)
            where += f" AND id NOT IN ({placeholders})"
            params.extend(tested_hyp_ids)
        rows = conn.execute(
            f"""
            SELECT id, session_id, created_at, strategy, title, summary,
                   full_text, artifact_path, elo, matches_played, state
            FROM hypotheses
            {where}
            ORDER BY CASE WHEN elo IS NULL THEN 0 ELSE 1 END DESC,
                     elo DESC,
                     matches_played DESC,
                     created_at DESC
            LIMIT ?
            """,
            [*params, max(1, int(limit))],
        ).fetchall()
        data_dir = cosci_db.parent
        out: list[dict[str, Any]] = []
        for r in rows:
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
                    "target_harness": "/mnt/bigdata/qinning/autoresearch/robomme_harness/prepare_eval.py",
                    "editable_whitelist": ["editable_memory_module.py"],
                    "primary_metric": "proxy_score",
                    "metric_direction": "maximize",
                }
            )
            if len(out) >= max(1, int(limit)):
                break
        return out
    finally:
        conn.close()


def export_from_compact_memory(
    query: str = "episodic spatial memory gating occluded manipulation VLA",
    *,
    db_path: pathlib.Path = DEFAULT_COMPACT_DB,
    only_awr_ready: bool = True,
    limit: int = 5,
) -> list[dict[str, Any]]:
    hits = search_memory(
        query,
        db_path=db_path,
        top_k=limit,
        only_awr_ready=only_awr_ready,
        include_revised=True,
    )
    briefs: list[dict[str, Any]] = []
    for h in hits:
        body = h.get("revised_markdown") or h.get("summary") or ""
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
                "target_harness": "/mnt/bigdata/qinning/autoresearch/robomme_harness/prepare_eval.py",
                "editable_whitelist": ["editable_memory_module.py"],
                "primary_metric": "proxy_score",
                "metric_direction": "maximize",
            }
        )
    return briefs


def list_untested_awr_vla_candidates(
    *,
    db_path: pathlib.Path = DEFAULT_COMPACT_DB,
    limit: int = 5,
) -> list[dict[str, Any]]:
    conn = open_db(db_path)
    try:
        rows = conn.execute(
            """
            SELECT m.*
            FROM memory_items m
            LEFT JOIN empirical_runs e ON e.item_id = m.item_id
            WHERE m.awr_ready = 1
              AND e.run_id IS NULL
              AND (
                  m.theme LIKE '%VLA%'
                  OR m.theme LIKE '%World Models%'
                  OR m.revised_markdown LIKE '%VLA%'
                  OR m.revised_markdown LIKE '%memory%'
              )
            ORDER BY m.row_number DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
        return [
            {
                "item_id": r["item_id"],
                "source": "ai-ideas-awr",
                "title": r["title"],
                "statement": r["summary"],
                "mechanism": (r["revised_markdown"] or r["summary"])[:2500],
                "target_harness": "/mnt/bigdata/qinning/autoresearch/robomme_harness/prepare_eval.py",
                "editable_whitelist": ["editable_memory_module.py"],
                "primary_metric": "proxy_score",
                "metric_direction": "maximize",
            }
            for r in rows
        ]
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export VLA experiment briefs.")
    parser.add_argument("--source", choices=("auto", "coscientist", "awr"), default="auto")
    parser.add_argument("--query", type=str, default="episodic memory gating occluded manipulation VLA")
    parser.add_argument("--limit", type=int, default=3)
    parser.add_argument("--out", type=pathlib.Path, default=None)
    args = parser.parse_args(argv)

    briefs: list[dict[str, Any]] = []
    if args.source in ("auto", "coscientist"):
        briefs = export_from_coscientist(limit=args.limit, only_untested=True)
    if not briefs and args.source in ("auto", "awr"):
        briefs = list_untested_awr_vla_candidates(limit=args.limit)
        if not briefs:
            briefs = export_from_compact_memory(args.query, limit=args.limit)

    payload = json.dumps(briefs, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
