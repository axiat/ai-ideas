#!/usr/bin/env python3
"""Bounded SQLite FTS5 + dense cosine memory index for historical ideas and empirical runs.

Replaces unbounded prompt injection and multi-gigabyte shadow provenance snapshots
with a compact (<20 MiB) query-on-demand index over:
1. Historical ledger.tsv candidates (verdicts, failure categories, overlap reasons)
2. AwR `Status: ready` revised proposals (`tmp/awr-side/awr/r*.md`)
3. Downstream empirical experiment runs across pluggable domain harnesses and backends
   (e.g., `ssh3`, Google Colab `colab_cli` / `colab_drive`, local sandboxes)
"""

from __future__ import annotations

import argparse
import array
import csv
import datetime as dt
import hashlib
import json
import math
import pathlib
import random
import re
import sqlite3
import time
from collections.abc import Callable
from typing import Any, TypeVar

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_COMPACT_DB = ROOT / ".ai-ideas" / "compact_memory.sqlite3"
DEFAULT_LEDGER = ROOT / "ledger.tsv"
DEFAULT_AWR_DIR = ROOT / "tmp" / "awr-side" / "awr"

VEC_DIM = 512
RRF_K = 60
_TOKEN_RE = re.compile(r"[a-z0-9_]{2,32}")
_STOPWORDS = frozenset(
    {
        "on", "in", "at", "by", "of", "to", "as", "or", "is", "be", "an",
        "it", "if", "no", "so", "do", "up", "we",
        "the", "and", "for", "with", "that", "this", "from", "into", "over",
        "under", "between", "within", "without", "when", "where", "which",
        "while", "after", "before", "during", "through", "across", "using",
        "should", "would", "could", "can", "may", "are", "was", "were",
        "have", "has", "had", "not", "but", "only", "than", "then", "also",
        "each", "one", "two", "via", "per", "its", "their", "our", "any",
    }
)

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS memory_items (
    item_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    row_number INTEGER,
    date TEXT NOT NULL DEFAULT '',
    theme TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    verdict TEXT NOT NULL,
    overlap TEXT NOT NULL DEFAULT 'unknown',
    category TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    awr_ready INTEGER NOT NULL DEFAULT 0 CHECK (awr_ready IN (0, 1)),
    revised_markdown TEXT NOT NULL DEFAULT '',
    vector BLOB NOT NULL,
    norm REAL NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_memory_items_verdict ON memory_items(verdict, awr_ready);
CREATE INDEX IF NOT EXISTS idx_memory_items_theme ON memory_items(theme);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    item_id UNINDEXED,
    title,
    summary,
    theme,
    reason,
    revised_markdown,
    tokenize = 'unicode61'
);

CREATE TABLE IF NOT EXISTS empirical_runs (
    run_id TEXT PRIMARY KEY,
    item_id TEXT,
    hypothesis_title TEXT NOT NULL,
    source_framework TEXT NOT NULL,
    target_repo TEXT NOT NULL,
    eval_mode TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT '',
    backend TEXT NOT NULL DEFAULT '',
    primary_metric_key TEXT NOT NULL DEFAULT 'proxy_score',
    primary_metric_value REAL,
    proxy_score REAL,
    memory_gain_pct REAL,
    val_action_mse REAL,
    infer_ms REAL,
    peak_vram_mb REAL,
    stage15_decision TEXT NOT NULL DEFAULT '',
    failure_diagnosis TEXT NOT NULL DEFAULT '',
    artifact_dir TEXT NOT NULL DEFAULT '',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_empirical_runs_item ON empirical_runs(item_id);
"""

_SCHEMA_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS memory_items (
        item_id TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        row_number INTEGER,
        date TEXT NOT NULL DEFAULT '',
        theme TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL,
        summary TEXT NOT NULL,
        verdict TEXT NOT NULL,
        overlap TEXT NOT NULL DEFAULT 'unknown',
        category TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT '',
        awr_ready INTEGER NOT NULL DEFAULT 0 CHECK (awr_ready IN (0, 1)),
        revised_markdown TEXT NOT NULL DEFAULT '',
        vector BLOB NOT NULL,
        norm REAL NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_memory_items_verdict ON memory_items(verdict, awr_ready)",
    "CREATE INDEX IF NOT EXISTS idx_memory_items_theme ON memory_items(theme)",
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
        item_id UNINDEXED,
        title,
        summary,
        theme,
        reason,
        revised_markdown,
        tokenize = 'unicode61'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS empirical_runs (
        run_id TEXT PRIMARY KEY,
        item_id TEXT,
        hypothesis_title TEXT NOT NULL,
        source_framework TEXT NOT NULL,
        target_repo TEXT NOT NULL,
        eval_mode TEXT NOT NULL,
        domain TEXT NOT NULL DEFAULT '',
        backend TEXT NOT NULL DEFAULT '',
        primary_metric_key TEXT NOT NULL DEFAULT 'proxy_score',
        primary_metric_value REAL,
        proxy_score REAL,
        memory_gain_pct REAL,
        val_action_mse REAL,
        infer_ms REAL,
        peak_vram_mb REAL,
        stage15_decision TEXT NOT NULL DEFAULT '',
        failure_diagnosis TEXT NOT NULL DEFAULT '',
        artifact_dir TEXT NOT NULL DEFAULT '',
        metrics_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_empirical_runs_item ON empirical_runs(item_id)",
)
_REQUIRED_TABLES: frozenset[str] = frozenset(
    {"memory_items", "memory_fts", "empirical_runs"}
)
_T = TypeVar("_T")

_EMPIRICAL_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("domain", "TEXT NOT NULL DEFAULT ''"),
    ("backend", "TEXT NOT NULL DEFAULT ''"),
    ("primary_metric_key", "TEXT NOT NULL DEFAULT 'proxy_score'"),
    ("primary_metric_value", "REAL"),
)
SCHEMA_USER_VERSION = 2


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def embed_text(text: str, dim: int = VEC_DIM) -> tuple[bytes, float]:
    """Compute a deterministic signed word + bigram + char-4gram vector."""
    lowered = text.lower()
    tokens = [t for t in _TOKEN_RE.findall(lowered) if t not in _STOPWORDS]
    weights: dict[str, float] = {}
    for tok in tokens:
        weights[f"w1:{tok}"] = weights.get(f"w1:{tok}", 0.0) + 2.0
    for a, b in zip(tokens, tokens[1:]):
        key = f"w2:{a}_{b}"
        weights[key] = weights.get(key, 0.0) + 2.5
    compact = re.sub(r"\s+", " ", lowered).strip()[:512]
    for idx in range(max(0, len(compact) - 3)):
        gram = compact[idx : idx + 4]
        key = f"c4:{gram}"
        weights[key] = weights.get(key, 0.0) + 0.05

    vec = [0.0] * dim
    for feat, count in weights.items():
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        h = int.from_bytes(digest, "little")
        bucket = h % dim
        sign = 1.0 if ((h >> 32) & 1) == 0 else -1.0
        vec[bucket] += sign * (1.0 + math.log(count))

    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0.0:
        vec = [v / norm for v in vec]
        norm = 1.0
    buf = array.array("f", vec)
    return buf.tobytes(), norm


def _cosine(vec_a: array.array, blob_b: bytes, norm_b: float) -> float:
    if norm_b <= 0.0:
        return 0.0
    vec_b = array.array("f")
    vec_b.frombytes(blob_b)
    return float(sum(a * b for a, b in zip(vec_a, vec_b)))


def _is_sqlite_lock_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "database is locked" in msg or "database table is locked" in msg


def _run_with_lock_retry(
    fn: Callable[[], _T],
    *,
    max_attempts: int = 25,
    base_delay: float = 0.015,
    max_delay: float = 0.25,
    timeout_sec: float = 30.0,
) -> _T:
    deadline = time.monotonic() + max(0.0, float(timeout_sec))
    for attempt in range(max_attempts):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if not _is_sqlite_lock_error(exc) or attempt + 1 >= max_attempts:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            delay = min(max_delay, base_delay * (1.5**attempt)) * random.uniform(0.5, 1.5)
            time.sleep(min(delay, remaining))
    raise AssertionError("unreachable")  # pragma: no cover


def _schema_ready(conn: sqlite3.Connection) -> bool:
    user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if user_version < SCHEMA_USER_VERSION:
        return False
    tables = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    if not _REQUIRED_TABLES.issubset(tables):
        return False
    existing_cols = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(empirical_runs)")
    }
    return all(col_name in existing_cols for col_name, _col_def in _EMPIRICAL_MIGRATION_COLUMNS)


def _apply_empirical_migration_in_tx(conn: sqlite3.Connection) -> None:
    existing = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(empirical_runs)")
    }
    for col_name, col_def in _EMPIRICAL_MIGRATION_COLUMNS:
        if col_name not in existing:
            try:
                conn.execute(f"ALTER TABLE empirical_runs ADD COLUMN {col_name} {col_def}")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise

    user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if user_version >= SCHEMA_USER_VERSION:
        return

    conn.execute(
        """
        UPDATE empirical_runs
        SET domain = 'robomme'
        WHERE domain = ''
          AND (
              run_id LIKE 'vla-%'
              OR lower(target_repo) LIKE '%robomme%'
              OR eval_mode IN ('feature-proxy', 'sim-proxy')
          )
        """
    )
    conn.execute(
        """
        UPDATE empirical_runs
        SET backend = 'ssh3'
        WHERE backend = '' AND lower(target_repo) LIKE 'ssh3:%'
        """
    )
    conn.execute(
        """
        UPDATE empirical_runs
        SET primary_metric_value = proxy_score
        WHERE primary_metric_value IS NULL AND proxy_score IS NOT NULL
        """
    )
    conn.execute(
        """
        UPDATE empirical_runs
        SET stage15_decision = 'ERROR'
        WHERE primary_metric_value IS NULL
          AND proxy_score IS NULL
          AND stage15_decision = 'PIVOT'
          AND (
              failure_diagnosis LIKE '%execution failed (rc=-1)%'
              OR failure_diagnosis LIKE '%execution failed on %(rc=-1)%'
              OR failure_diagnosis LIKE '%proxy dataset not found%'
              OR failure_diagnosis LIKE '%SSH timed out%'
              OR failure_diagnosis LIKE '%Colab execution exceeded outer timeout%'
              OR failure_diagnosis LIKE '%Colab worker did not complete task%'
              OR (
                  failure_diagnosis LIKE '%LLM synthesis error%'
                  AND failure_diagnosis NOT LIKE '%; Iteration %'
              )
          )
          AND lower(failure_diagnosis) NOT LIKE '%failed validation%'
          AND lower(failure_diagnosis) NOT LIKE '%(rc=1)%'
          AND lower(failure_diagnosis) NOT LIKE '%(rc=2)%'
          AND lower(failure_diagnosis) NOT LIKE '%candidate_execution_timeout%'
          AND lower(failure_diagnosis) NOT LIKE '%candidate execution timed out%'
          AND lower(failure_diagnosis) NOT LIKE '%causal_leakage%'
          AND lower(failure_diagnosis) NOT LIKE '%shape_violation%'
          AND lower(failure_diagnosis) NOT LIKE '%param_budget_violation%'
          AND lower(failure_diagnosis) NOT LIKE '%device_placement_violation%'
        """
    )
    conn.execute(f"PRAGMA user_version = {SCHEMA_USER_VERSION}")


def _ensure_empirical_columns(
    conn: sqlite3.Connection,
    *,
    manage_transaction: bool = True,
) -> None:
    if not manage_transaction or conn.in_transaction:
        _apply_empirical_migration_in_tx(conn)
        return
    prev_iso = conn.isolation_level
    if prev_iso is not None:
        conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _apply_empirical_migration_in_tx(conn)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        if prev_iso is not None:
            conn.isolation_level = prev_iso


def open_db(
    db_path: pathlib.Path = DEFAULT_COMPACT_DB,
    *,
    isolation_level: str | None = "",
) -> sqlite3.Connection:
    is_memory = str(db_path) == ":memory:"
    db_path = pathlib.Path(db_path)
    if not is_memory:
        db_path.parent.mkdir(parents=True, exist_ok=True)
    open_deadline = time.monotonic() + 30.0
    conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")

        def _ensure_wal_mode() -> None:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            cur_mode = str(row[0]).strip().lower() if row is not None else ""
            if cur_mode != "wal":
                conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")

        _run_with_lock_retry(
            _ensure_wal_mode,
            timeout_sec=max(0.0, open_deadline - time.monotonic()),
        )

        def _init_schema_and_migrate() -> None:
            if _schema_ready(conn):
                return
            conn.execute("BEGIN IMMEDIATE")
            try:
                if not _schema_ready(conn):
                    for stmt in _SCHEMA_DDL_STATEMENTS:
                        conn.execute(stmt)
                    _ensure_empirical_columns(conn, manage_transaction=False)
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        _run_with_lock_retry(
            _init_schema_and_migrate,
            timeout_sec=max(0.0, open_deadline - time.monotonic()),
        )
        conn.isolation_level = isolation_level
        return conn
    except BaseException:
        conn.close()
        raise


def _parse_awr_ready_file(path: pathlib.Path) -> dict[str, Any] | None:
    stem = path.stem
    if "." in stem or not re.fullmatch(r"r\d{6}", stem):
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if "Status: ready" not in text:
        return None
    row_number = int(stem[1:])
    orig_match = re.search(r"^Original Idea:\s*(.+)$", text, re.M)
    theme_match = re.search(r"^Theme:\s*(.+)$", text, re.M)
    rev_match = re.search(r"^## Revised Idea\s*\n+(.+?)(?:\n## |\Z)", text, re.M | re.S)
    revised = rev_match.group(1).strip() if rev_match else text.strip()
    title = orig_match.group(1).strip() if orig_match else revised.splitlines()[0][:180]
    return {
        "key": stem,
        "row_number": row_number,
        "theme": theme_match.group(1).strip() if theme_match else "",
        "title": title,
        "revised_markdown": revised[:12000],
    }


def build_compact_index(
    *,
    db_path: pathlib.Path = DEFAULT_COMPACT_DB,
    ledger_path: pathlib.Path = DEFAULT_LEDGER,
    awr_dir: pathlib.Path | None = DEFAULT_AWR_DIR,
    default_awr_theme: str = "General",
) -> dict[str, Any]:
    """Ingest ledger.tsv and AwR Status: ready drafts into a compact index."""
    conn = open_db(db_path)
    now = _utc_now()

    awr_by_row: dict[int, dict[str, Any]] = {}
    if awr_dir is not None and pathlib.Path(awr_dir).is_dir():
        for md_path in sorted(pathlib.Path(awr_dir).glob("r*.md")):
            parsed = _parse_awr_ready_file(md_path)
            if parsed is not None:
                awr_by_row[parsed["row_number"]] = parsed

    ledger_count = 0
    awr_linked_count = 0
    orphan_awr_count = 0

    with conn:
        conn.execute(
            "DELETE FROM memory_fts WHERE item_id LIKE 'ledger:%' OR item_id LIKE 'awr:%' "
            "OR item_id IN ("
            "SELECT item_id FROM memory_items WHERE source IN ('hunt', 'weekly', 'awr-side')"
            ")"
        )
        conn.execute(
            "DELETE FROM memory_items WHERE item_id LIKE 'ledger:%' OR item_id LIKE 'awr:%' "
            "OR source IN ('hunt', 'weekly', 'awr-side')"
        )

        if pathlib.Path(ledger_path).is_file():
            with pathlib.Path(ledger_path).open("r", encoding="utf-8", newline="") as fh:
                reader = csv.reader(fh, delimiter="\t")
                rows = list(reader)
            for physical_row, row in enumerate(rows[1:], start=2):
                if len(row) < 7:
                    continue
                date_val, source, theme, idea, verdict, reason, overlap = row[:7]
                category = row[7] if len(row) >= 8 else ""
                item_id = f"ledger:r{physical_row:06d}"
                awr_entry = awr_by_row.pop(physical_row, None)
                awr_ready = 1 if awr_entry is not None else 0
                revised_md = awr_entry["revised_markdown"] if awr_entry else ""
                if awr_ready:
                    awr_linked_count += 1

                cleaned_idea = re.sub(r"^(?:Revisit|Evolve|Recheck):\s*", "", idea, flags=re.I)
                title = cleaned_idea.split(" — ", 1)[0].split(": ", 1)[0][:180].strip() or cleaned_idea[:180]
                full_text = "\n".join(
                    part for part in (theme, idea, reason, category, revised_md[:2000]) if part
                )
                vec_blob, norm = embed_text(full_text)
                conn.execute(
                    """
                    INSERT INTO memory_items (
                        item_id, source, row_number, date, theme, title, summary,
                        verdict, overlap, category, reason, awr_ready,
                        revised_markdown, vector, norm, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item_id,
                        source,
                        physical_row,
                        date_val,
                        theme,
                        title,
                        idea,
                        verdict,
                        overlap,
                        category,
                        reason,
                        awr_ready,
                        revised_md,
                        vec_blob,
                        norm,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO memory_fts (
                        item_id, title, summary, theme, reason, revised_markdown
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (item_id, title, idea, theme, reason, revised_md[:4000]),
                )
                ledger_count += 1

        for row_number, awr_entry in sorted(awr_by_row.items()):
            item_id = f"awr:{awr_entry['key']}"
            title = awr_entry["title"][:180]
            awr_theme = awr_entry.get("theme") or default_awr_theme
            revised_md = awr_entry["revised_markdown"]
            summary = revised_md.splitlines()[0][:400] if revised_md else title
            vec_blob, norm = embed_text(f"{awr_theme}\n{title}\n{revised_md[:2500]}")
            conn.execute(
                """
                INSERT INTO memory_items (
                    item_id, source, row_number, date, theme, title, summary,
                    verdict, overlap, category, reason, awr_ready,
                    revised_markdown, vector, norm, updated_at
                ) VALUES (?, 'awr-side', ?, '', ?, ?, ?, 'accept-w-rev', 'low', 'awr-ready', 'SA-possible in AwR revision', 1, ?, ?, ?, ?)
                """,
                (item_id, row_number, awr_theme, title, summary, revised_md, vec_blob, norm, now),
            )
            conn.execute(
                """
                INSERT INTO memory_fts (
                    item_id, title, summary, theme, reason, revised_markdown
                ) VALUES (?, ?, ?, ?, 'SA-possible in AwR revision', ?)
                """,
                (item_id, title, summary, awr_theme, revised_md[:4000]),
            )
            orphan_awr_count += 1

    conn.execute("VACUUM")
    conn.close()
    size_mb = round(pathlib.Path(db_path).stat().st_size / (1024 * 1024), 3)
    return {
        "db_path": str(db_path),
        "size_mb": size_mb,
        "ledger_indexed": ledger_count,
        "awr_ready_linked": awr_linked_count,
        "awr_ready_standalone": orphan_awr_count,
        "awr_ready_total": awr_linked_count + orphan_awr_count,
    }


def _fts_query_string(query: str) -> str:
    tokens = [t for t in _TOKEN_RE.findall(query.lower()) if t not in _STOPWORDS][:16]
    if not tokens:
        tokens = _TOKEN_RE.findall(query.lower())[:8]
    if not tokens:
        return ""
    deduped = list(dict.fromkeys(tokens))
    return " OR ".join(f'"{tok}"' for tok in deduped)


def search_memory(
    query: str,
    *,
    db_path: pathlib.Path = DEFAULT_COMPACT_DB,
    top_k: int = 5,
    only_awr_ready: bool = False,
    include_revised: bool = False,
    exclude_item_ids: set[str] | frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Hybrid BM25 + dense cosine RRF retrieval with bounded output footprint."""
    top_k = max(1, min(int(top_k), 20))
    excluded = frozenset(exclude_item_ids) if exclude_item_ids else frozenset()
    if not pathlib.Path(db_path).is_file():
        return []

    conn = open_db(db_path)
    try:
        fts_ranks: dict[str, int] = {}
        fts_expr = _fts_query_string(query)
        if fts_expr:
            sql = """
                SELECT m.item_id
                FROM memory_fts f
                JOIN memory_items m ON m.item_id = f.item_id
                WHERE memory_fts MATCH ?
            """
            params: list[Any] = [fts_expr]
            if only_awr_ready:
                sql += " AND m.awr_ready = 1"
            sql += " ORDER BY bm25(memory_fts) LIMIT ?"
            params.append(200 + len(excluded) if excluded else 200)
            rank = 0
            for row in conn.execute(sql, params):
                iid = row["item_id"]
                if iid in excluded:
                    continue
                rank += 1
                fts_ranks[iid] = rank
                if rank >= 200:
                    break

        q_blob, q_norm = embed_text(query)
        q_vec = array.array("f")
        q_vec.frombytes(q_blob)

        vec_sql = "SELECT item_id, vector, norm FROM memory_items"
        if only_awr_ready:
            vec_sql += " WHERE awr_ready = 1"
        scored_dense: list[tuple[float, str]] = []
        if q_norm > 0.0:
            for row in conn.execute(vec_sql):
                iid = row["item_id"]
                if iid in excluded:
                    continue
                sim = _cosine(q_vec, row["vector"], row["norm"])
                if sim > 0.01:
                    scored_dense.append((sim, iid))
        scored_dense.sort(reverse=True)
        dense_ranks = {item_id: rank for rank, (_, item_id) in enumerate(scored_dense[:200], start=1)}
        dense_sims = {item_id: sim for sim, item_id in scored_dense[:200]}

        candidate_ids = (set(fts_ranks) | set(dense_ranks)) - excluded
        if not candidate_ids:
            return []

        rrf_scores: list[tuple[float, str]] = []
        for item_id in candidate_ids:
            score = 0.0
            if item_id in fts_ranks:
                score += 1.0 / (RRF_K + fts_ranks[item_id])
            if item_id in dense_ranks:
                score += 1.0 / (RRF_K + dense_ranks[item_id])
            rrf_scores.append((score, item_id))
        rrf_scores.sort(reverse=True)
        chosen_ids = [item_id for _, item_id in rrf_scores[:top_k]]

        placeholders = ",".join("?" for _ in chosen_ids)
        rows_by_id = {
            row["item_id"]: row
            for row in conn.execute(
                f"SELECT * FROM memory_items WHERE item_id IN ({placeholders})",
                chosen_ids,
            )
        }
        emp_by_id: dict[str, list[dict[str, Any]]] = {}
        for erow in conn.execute(
            f"SELECT * FROM empirical_runs WHERE item_id IN ({placeholders}) "
            "AND UPPER(COALESCE(stage15_decision, '')) != 'ERROR' "
            "ORDER BY created_at DESC",
            chosen_ids,
        ):
            pm_key = erow["primary_metric_key"] or "proxy_score"
            pm_val = (
                erow["primary_metric_value"]
                if erow["primary_metric_value"] is not None
                else erow["proxy_score"]
            )
            emp_by_id.setdefault(erow["item_id"], []).append(
                {
                    "run_id": erow["run_id"],
                    "domain": erow["domain"] or "",
                    "backend": erow["backend"] or "",
                    "eval_mode": erow["eval_mode"],
                    "primary_metric_key": pm_key,
                    "primary_metric_value": pm_val,
                    "proxy_score": erow["proxy_score"],
                    "memory_gain_pct": erow["memory_gain_pct"],
                    "val_action_mse": erow["val_action_mse"],
                    "infer_ms": erow["infer_ms"],
                    "peak_vram_mb": erow["peak_vram_mb"],
                    "stage15_decision": erow["stage15_decision"],
                    "failure_diagnosis": erow["failure_diagnosis"][:240],
                }
            )

        results: list[dict[str, Any]] = []
        for rrf_score, item_id in rrf_scores[:top_k]:
            row = rows_by_id.get(item_id)
            if row is None:
                continue
            card: dict[str, Any] = {
                "item_id": item_id,
                "date": row["date"],
                "theme": row["theme"],
                "title": row["title"],
                "summary": row["summary"][:450],
                "verdict": row["verdict"],
                "overlap": row["overlap"],
                "category": row["category"],
                "reason": row["reason"][:350],
                "awr_ready": bool(row["awr_ready"]),
                "rrf_score": round(rrf_score, 5),
                "cosine_similarity": round(dense_sims.get(item_id, 0.0), 4),
                "empirical_runs": emp_by_id.get(item_id, [])[:3],
            }
            if include_revised and row["revised_markdown"]:
                card["revised_markdown"] = row["revised_markdown"][:3000]
            results.append(card)
        return results
    finally:
        conn.close()


def record_empirical_outcome(
    *,
    run_id: str,
    hypothesis_title: str,
    source_framework: str,
    target_repo: str,
    eval_mode: str,
    item_id: str | None = None,
    theme: str = "General",
    domain: str = "",
    backend: str = "",
    primary_metric_key: str = "proxy_score",
    primary_metric_value: float | None = None,
    hypothesis_summary: str = "",
    revised_markdown: str = "",
    proxy_score: float | None = None,
    memory_gain_pct: float | None = None,
    val_action_mse: float | None = None,
    infer_ms: float | None = None,
    peak_vram_mb: float | None = None,
    stage15_decision: str = "",
    failure_diagnosis: str = "",
    artifact_dir: str = "",
    metrics: dict[str, Any] | None = None,
    db_path: pathlib.Path = DEFAULT_COMPACT_DB,
) -> dict[str, Any]:
    """Record empirical evaluation metrics and link them into bounded memory."""
    conn = open_db(db_path, isolation_level=None)
    now = _utc_now()
    eff_primary_val = primary_metric_value if primary_metric_value is not None else proxy_score
    eff_proxy_score = proxy_score if proxy_score is not None else primary_metric_value
    eff_theme = (theme or "General").strip() or "General"
    eff_metric_key = (primary_metric_key or "primary_metric").strip() or "primary_metric"

    in_tx = False
    try:
        effective_item_id = item_id or f"emp:{run_id}"
        dec_upper = (stage15_decision or "").strip().upper()
        is_infra_error = dec_upper == "ERROR"
        gain_part = f" gain={memory_gain_pct}%" if memory_gain_pct is not None else ""
        emp_tag = (
            f"mode={eval_mode} {eff_metric_key}={eff_primary_val}"
            f"{gain_part} decision={stage15_decision}"
        )
        default_reason = f"evaluated on {target_repo} ({eval_mode})"
        conn.execute("BEGIN IMMEDIATE")
        in_tx = True
        existing_row = conn.execute(
            "SELECT item_id, source, theme, title, summary, reason, revised_markdown FROM memory_items WHERE item_id = ?",
            (effective_item_id,),
        ).fetchone()
        if not is_infra_error:
            new_verdict = (
                "empirical-pass" if dec_upper == "PROCEED" else "empirical-tested"
            )
            new_category = dec_upper.lower() or "empirical"
            if existing_row is None:
                summary = (
                    f"{hypothesis_summary.strip() or hypothesis_title} | {emp_tag}"
                )[:600]
                body_md = revised_markdown[:12000]
                new_reason = failure_diagnosis[:400] or default_reason
                vec_blob, norm = embed_text(
                    f"{eff_theme}\n{hypothesis_title}\n{summary}\n{new_reason}\n{body_md[:2000]}"
                )
                conn.execute(
                    """
                    INSERT INTO memory_items (
                        item_id, source, row_number, date, theme, title, summary,
                        verdict, overlap, category, reason, awr_ready,
                        revised_markdown, vector, norm, updated_at
                    ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, 'low', ?, ?, 0, ?, ?, ?, ?)
                    """,
                    (
                        effective_item_id,
                        source_framework,
                        now[:10],
                        eff_theme,
                        hypothesis_title[:180],
                        summary,
                        new_verdict,
                        new_category,
                        new_reason,
                        body_md,
                        vec_blob,
                        norm,
                        now,
                    ),
                )
                conn.execute("DELETE FROM memory_fts WHERE item_id = ?", (effective_item_id,))
                conn.execute(
                    """
                    INSERT INTO memory_fts (
                        item_id, title, summary, theme, reason, revised_markdown
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        effective_item_id,
                        hypothesis_title[:180],
                        summary,
                        eff_theme,
                        new_reason,
                        body_md[:4000],
                    ),
                )
            else:
                is_curated_item = (
                    effective_item_id.startswith(("ledger:", "awr:"))
                    or existing_row["source"] in ("hunt", "weekly", "awr-side")
                )
                if not is_curated_item:
                    upd_title = (hypothesis_title or str(existing_row["title"] or ""))[:180]
                    upd_theme = eff_theme if (theme or "").strip() else (str(existing_row["theme"] or "") or eff_theme)
                    base_summary = hypothesis_summary.strip()
                    if not base_summary:
                        prev_sum = str(existing_row["summary"] or "").strip()
                        base_summary = prev_sum.split(" | mode=", 1)[0].strip() if prev_sum else upd_title
                    upd_summary = f"{base_summary or upd_title} | {emp_tag}"[:600]
                    upd_reason = failure_diagnosis[:400] or str(existing_row["reason"] or "") or default_reason
                    upd_body = (
                        revised_markdown[:12000]
                        if revised_markdown.strip()
                        else str(existing_row["revised_markdown"] or "")[:12000]
                    )
                    vec_blob, norm = embed_text(
                        f"{upd_theme}\n{upd_title}\n{upd_summary}\n{upd_reason}\n{upd_body[:2000]}"
                    )
                    conn.execute(
                        """
                        UPDATE memory_items
                        SET theme = ?, title = ?, summary = ?, verdict = ?,
                            category = ?, reason = ?, revised_markdown = ?,
                            vector = ?, norm = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (
                            upd_theme,
                            upd_title,
                            upd_summary,
                            new_verdict,
                            new_category,
                            upd_reason,
                            upd_body,
                            vec_blob,
                            norm,
                            now,
                            effective_item_id,
                        ),
                    )
                    conn.execute("DELETE FROM memory_fts WHERE item_id = ?", (effective_item_id,))
                    conn.execute(
                        """
                        INSERT INTO memory_fts (
                            item_id, title, summary, theme, reason, revised_markdown
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            effective_item_id,
                            upd_title,
                            upd_summary,
                            upd_theme,
                            upd_reason,
                            upd_body[:4000],
                        ),
                    )
                else:
                    conn.execute(
                        "UPDATE memory_items SET updated_at = ? WHERE item_id = ?",
                        (now, effective_item_id),
                    )

        conn.execute(
            """
            INSERT OR REPLACE INTO empirical_runs (
                run_id, item_id, hypothesis_title, source_framework, target_repo,
                eval_mode, domain, backend, primary_metric_key, primary_metric_value,
                proxy_score, memory_gain_pct, val_action_mse,
                infer_ms, peak_vram_mb, stage15_decision, failure_diagnosis,
                artifact_dir, metrics_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                effective_item_id,
                hypothesis_title,
                source_framework,
                target_repo,
                eval_mode,
                domain,
                backend,
                eff_metric_key,
                eff_primary_val,
                eff_proxy_score,
                memory_gain_pct,
                val_action_mse,
                infer_ms,
                peak_vram_mb,
                stage15_decision,
                failure_diagnosis,
                artifact_dir,
                json.dumps(metrics or {}, sort_keys=True),
                now,
            ),
        )
        conn.execute("COMMIT")
        in_tx = False
        return {"ok": True, "run_id": run_id, "item_id": effective_item_id}
    except BaseException:
        if in_tx:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage compact bounded idea memory index.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build", help="Build compact SQLite FTS5+vector index.")
    p_build.add_argument("--db", type=pathlib.Path, default=DEFAULT_COMPACT_DB)
    p_build.add_argument("--ledger", type=pathlib.Path, default=DEFAULT_LEDGER)
    p_build.add_argument("--awr-dir", type=pathlib.Path, default=DEFAULT_AWR_DIR)
    p_build.add_argument("--default-theme", type=str, default="General")

    p_search = sub.add_parser("search", help="Query top-K bounded historical items.")
    p_search.add_argument("query", type=str)
    p_search.add_argument("--db", type=pathlib.Path, default=DEFAULT_COMPACT_DB)
    p_search.add_argument("--top-k", type=int, default=5)
    p_search.add_argument("--only-awr-ready", action="store_true")
    p_search.add_argument("--include-revised", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "build":
        stats = build_compact_index(
            db_path=args.db,
            ledger_path=args.ledger,
            awr_dir=args.awr_dir,
            default_awr_theme=args.default_theme,
        )
        print(json.dumps(stats, indent=2))
        return 0
    if args.cmd == "search":
        hits = search_memory(
            args.query,
            db_path=args.db,
            top_k=args.top_k,
            only_awr_ready=args.only_awr_ready,
            include_revised=args.include_revised,
        )
        print(json.dumps(hits, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
