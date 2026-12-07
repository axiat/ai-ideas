#!/usr/bin/env python3
"""Domain-general closed-loop autoresearch controller.

Orchestrates:
  1. `Kaimen-Inc/Co-Scientist` multi-round tournament ideation on local Mac `agy` subscription auth
  2. Bounded SQLite FTS5 + dense cosine RRF empirical memory (`compact_memory.sqlite3`)
  3. `aiming-lab/AutoResearchClaw` code synthesis (`agy acp --stdio`), optional Codex static critique,
     and pluggable execution across `ssh3`, Google Colab (`colab_cli` / `colab_drive` on AI Ultra),
     or local sandboxes
  4. Stage-15 `PROCEED` / `REFINE` / `PIVOT` writeback into both `compact_memory.sqlite3` and
     Co-Scientist's `hypotheses` state + `system_feedback` table
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import functools
import importlib.util
import inspect
import json
import os
import pathlib
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterator
from typing import Any, TypeVar

try:
    from autoresearch.bootstrap_external import verify_external_tree
    from autoresearch.colab_bridge import (
        colab_preflight_report,
        discover_local_google_drives,
        ensure_rc_importable,
        main as colab_bridge_main,
        normalize_colab_drive_queue_dir,
        write_colab_drive_worker,
    )
    from autoresearch.export_experiment_brief import (
        DEFAULT_MAX_ERROR_RETRIES,
        cosci_db_from_config,
        export_from_compact_memory,
        export_from_coscientist,
        list_untested_awr_candidates,
        resolve_cosci_db_for_harness,
        resolve_default_cosci_db,
    )
    from autoresearch.harnesses import (
        HarnessPlugin,
        list_harnesses,
        load_harness,
        normalize_backend,
    )
    from autoresearch.memory_index import (
        DEFAULT_COMPACT_DB,
        open_db,
        record_empirical_outcome,
    )
except ModuleNotFoundError:  # pragma: no cover - direct `python3 autoresearch/loop_controller.py`
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from autoresearch.bootstrap_external import verify_external_tree
    from autoresearch.colab_bridge import (
        colab_preflight_report,
        discover_local_google_drives,
        ensure_rc_importable,
        main as colab_bridge_main,
        normalize_colab_drive_queue_dir,
        write_colab_drive_worker,
    )
    from autoresearch.export_experiment_brief import (
        DEFAULT_MAX_ERROR_RETRIES,
        cosci_db_from_config,
        export_from_compact_memory,
        export_from_coscientist,
        list_untested_awr_candidates,
        resolve_cosci_db_for_harness,
        resolve_default_cosci_db,
    )
    from autoresearch.harnesses import (
        HarnessPlugin,
        list_harnesses,
        load_harness,
        normalize_backend,
    )
    from autoresearch.memory_index import (
        DEFAULT_COMPACT_DB,
        open_db,
        record_empirical_outcome,
    )

ROOT = pathlib.Path(__file__).resolve().parents[1]
COSCI_DIR = ROOT / "external" / "co-scientist"
RC_DIR = ROOT / "external" / "autoresearchclaw"

_F = TypeVar("_F", bound=Callable[..., Any])


def _normalize_db_path(path: pathlib.Path) -> pathlib.Path:
    """Resolve parent directories while preserving the final path component (including symlinks)."""
    exp = pathlib.Path(path).expanduser()
    return (exp.parent.resolve() / exp.name) if exp.name else exp.resolve()


_SIGTERM_SCOPE_DEPTH = 0


@contextlib.contextmanager
def _scoped_sigterm_exit() -> Iterator[None]:
    """Install a scoped main-thread SIGTERM -> SystemExit(143) handler so `finally:` cleanup runs."""
    global _SIGTERM_SCOPE_DEPTH
    if not hasattr(signal, "SIGTERM") or threading.current_thread() is not threading.main_thread():
        yield
        return
    if _SIGTERM_SCOPE_DEPTH > 0:
        _SIGTERM_SCOPE_DEPTH += 1
        try:
            yield
        finally:
            _SIGTERM_SCOPE_DEPTH -= 1
        return
    prev_handler = signal.getsignal(signal.SIGTERM)
    if prev_handler is signal.SIG_IGN:
        yield
        return

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        # Mask re-entrant SIGTERM while `finally:` cleanup is unwinding so a second
        # SIGTERM cannot abort Colab VM / ACP / co-scientist teardown mid-flight.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, _handle_sigterm)
    _SIGTERM_SCOPE_DEPTH = 1
    try:
        yield
    finally:
        _SIGTERM_SCOPE_DEPTH = 0
        signal.signal(signal.SIGTERM, prev_handler)


@contextlib.contextmanager
def _defer_sigterm_exit() -> Iterator[None]:
    """Defer SIGTERM delivery until teardown completes, then propagate cleanly."""
    if not hasattr(signal, "SIGTERM") or threading.current_thread() is not threading.main_thread():
        yield
        return
    try:
        prev_handler = signal.getsignal(signal.SIGTERM)
    except ValueError:
        yield
        return
    if prev_handler is signal.SIG_IGN:
        yield
        return
    pending = False

    def _defer_handler(_signum: int, _frame: Any) -> None:
        nonlocal pending
        pending = True

    try:
        signal.signal(signal.SIGTERM, _defer_handler)
    except ValueError:
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, prev_handler)
        if pending:
            if callable(prev_handler):
                prev_handler(signal.SIGTERM, None)
            else:
                raise SystemExit(143)


def _with_scoped_sigterm_exit(fn: _F) -> _F:
    @functools.wraps(fn)
    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        with _scoped_sigterm_exit():
            return fn(*args, **kwargs)

    return _wrapped  # type: ignore[return-value]

_CODEX_ISSUE_RE = re.compile(r"(?m)^\s*(?:[-*]\s*)?(CRITICAL_ISSUE|ISSUE)\b", re.I)
_CANDIDATE_TIMEOUT_TOKENS = (
    "candidate_execution_timeout",
    "candidate execution timed out",
)
_HARD_INFRA_STDERR_TOKENS = (
    "vram_guard_blocked",
    "render_guard_blocked",
    "tamper_detected",
    "storage guard blocked",
    "failed to provision colab session",
    "failed to probe existing colab session",
    "colab cli binary",
    "colab bundle upload failed",
    "colab bootstrap upload",
    "colab package install failed",
    "colab setup_script failed",
    "colab transport/runner error",
    "missing runner metadata",
    "setup.sh failed",
    "setup.sh timed out",
    "setup.sh error",
    "not yet authenticated",
    "colab execution exceeded outer timeout",
    "colab session recovery exhausted retries",
    "colab worker did not complete task",
    "colab worker did not write result.json",
    "failed to read result.json",
    "drive root not found",
    "colab_drive.drive_root is empty",
    "no local google drive mount found",
    "failed to create remote directory",
    "failed to upload code to ",
)
_CANDIDATE_INVARIANT_TOKENS = (
    "param_budget_violation",
    "data_dependent_control_flow_violation",
    "device_placement_violation",
    "shape_violation",
    "non_finite_output",
    "causal_leakage_detected",
    "streaming_prefix_mismatch",
    "latency_budget_exceeded",
    "non_finite_val_loss",
    "must define class",
)
_INFRA_SANDBOX_TOKENS = (
    "proxy dataset not found",
    "missing dataset split dir",
    "no episodes in ",
    *_HARD_INFRA_STDERR_TOKENS,
    "connection was lost",
    "kernel dead",
    "kernel restarting",
    "appears to be lost",
    "timeout waiting for output",
    "timeout waiting for reply",
    "ssh connection",
    "connection refused",
    "connection timed out",
    "broken pipe",
    "host key verification failed",
    "permission denied (publickey",
    "could not resolve hostname",
    "no route to host",
    "network is unreachable",
)


def _classify_sandbox_failure(sb_res: Any) -> str:
    """Return `'candidate'` for model/code/invariant failures, or `'infra'` for environment/timeout errors."""
    stderr_lower = str(getattr(sb_res, "stderr", "") or "").lower()
    combined = f"{getattr(sb_res, 'stdout', '')}\n{stderr_lower}".lower()
    # Unambiguous sandbox-wrapper/transport infra errors in stderr take precedence
    # over any candidate stdout text that may mention invariant names.
    if any(tok in stderr_lower for tok in _HARD_INFRA_STDERR_TOKENS):
        return "infra"
    # Runner-internal candidate execution timeout is classified as 'candidate' even
    # though `timed_out=True` and `rc=-1`.
    if any(tok in stderr_lower for tok in _CANDIDATE_TIMEOUT_TOKENS):
        return "candidate"
    if bool(getattr(sb_res, "timed_out", False)):
        return "infra"
    if any(tok in combined for tok in _CANDIDATE_INVARIANT_TOKENS):
        return "candidate"
    if any(tok in combined for tok in _INFRA_SANDBOX_TOKENS):
        return "infra"
    rc = int(getattr(sb_res, "returncode", 0))
    if rc in (-1, 97, 255):
        return "infra"
    return "candidate"


def _ensure_rc_importable() -> None:
    ensure_rc_importable()


def _resolve_local_sandbox_python() -> str:
    if importlib.util.find_spec("torch") is not None:
        return sys.executable
    rc_py = RC_DIR / ".venv" / "bin" / "python"
    if rc_py.is_file():
        return str(rc_py)
    return sys.executable


def _extract_python_code(text: str) -> str:
    fence = re.search(r"```(?:python)?\s*\n(.+?)```", text, re.S | re.I)
    body = fence.group(1) if fence else text
    return body.strip() + "\n"


def _parse_codex_audit_flags(audit_msg: str) -> tuple[bool, bool]:
    has_issue = False
    has_critical = False
    for match in _CODEX_ISSUE_RE.finditer(audit_msg or ""):
        has_issue = True
        if match.group(1).upper() == "CRITICAL_ISSUE":
            has_critical = True
    return has_issue, has_critical


def _optional_codex_audit(
    plugin: HarnessPlugin,
    code: str,
    hypothesis_title: str,
) -> str:
    """Optional lightweight Codex static critique of synthesized candidate module."""
    prompt = plugin.build_codex_audit_prompt(code, hypothesis_title)
    try:
        cp = subprocess.run(
            [
                "codex",
                "-c",
                "approval_policy=never",
                "exec",
                "-s",
                "read-only",
                "--skip-git-repo-check",
                "--ephemeral",
                prompt,
            ],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        return (cp.stdout or cp.stderr or "").strip()[:800]
    except Exception as exc:  # noqa: BLE001
        return f"codex_audit_skipped: {exc}"


def _load_and_customize_rc_config(
    plugin: HarnessPlugin,
    norm_backend: str,
    *,
    colab_gpu: str | None = None,
    colab_high_mem: bool | None = None,
    colab_session: str | None = None,
    colab_keep_alive: bool | None = None,
    colab_state_file: pathlib.Path | str | None = None,
    colab_proxy_url: str | None = None,
    colab_drive_root: str | None = None,
    colab_account_hint: str = "",
    eval_options: dict[str, Any] | None = None,
    ensure_drive_queue: bool = False,
    project_root: pathlib.Path = ROOT,
) -> Any:
    _ensure_rc_importable()
    from researchclaw.config import RCConfig
    from researchclaw.experiment.colab_cli_sandbox import validate_colab_session_name

    (project_root / "tmp" / "rc_kb").mkdir(parents=True, exist_ok=True)
    cfg_path = plugin.researchclaw_config_path(norm_backend)
    rc_cfg = RCConfig.load(cfg_path, project_root=project_root, check_paths=False)
    exp = rc_cfg.experiment
    eff_opts = dict(eval_options or {})
    if colab_account_hint:
        eff_opts.setdefault("account_hint", colab_account_hint)
    eff_env_drive = (
        colab_drive_root or os.environ.get("COLAB_DRIVE_ROOT", "").strip() or None
    )
    if eff_env_drive:
        eff_opts.setdefault("drive_root", eff_env_drive)

    if norm_backend == "local":
        sb_cfg = dataclasses.replace(
            exp.sandbox, python_path=_resolve_local_sandbox_python()
        )
        exp = dataclasses.replace(exp, mode="sandbox", sandbox=sb_cfg)
        rc_cfg = dataclasses.replace(rc_cfg, experiment=exp)
    elif norm_backend == "colab_cli":
        cc = exp.colab_cli
        updates: dict[str, Any] = {}
        if colab_gpu is not None:
            updates["gpu"] = colab_gpu
            if colab_gpu.strip().upper() == "H100":
                fbs = list(cc.gpu_fallbacks)
                if "A100" not in {f.strip().upper() for f in fbs if f.strip()}:
                    l4_idx = next(
                        (i for i, f in enumerate(fbs) if f.strip().upper() == "L4"),
                        0,
                    )
                    fbs.insert(l4_idx, "A100")
                    updates["gpu_fallbacks"] = tuple(fbs)
        if colab_high_mem is not None:
            updates["high_mem"] = bool(colab_high_mem)
        if colab_session is not None:
            if colab_session != "":
                validate_colab_session_name(colab_session)
            updates["session_name"] = colab_session
        if colab_keep_alive is not None:
            updates["keep_alive"] = bool(colab_keep_alive)
        if colab_state_file is not None:
            raw_sf = str(colab_state_file).strip()
            updates["state_file"] = (
                str(pathlib.Path(raw_sf).expanduser().resolve()) if raw_sf else ""
            )
        if colab_proxy_url is not None:
            updates["proxy_url"] = colab_proxy_url
        if updates:
            cc = dataclasses.replace(cc, **updates)
        exp = dataclasses.replace(exp, mode="colab_cli", colab_cli=cc)
        rc_cfg = dataclasses.replace(rc_cfg, experiment=exp)
    elif norm_backend == "colab_drive":
        cd = exp.colab_drive
        raw_root = (
            colab_drive_root
            or os.environ.get("COLAB_DRIVE_ROOT", "").strip()
            or cd.drive_root
            or ""
        ).strip()
        qdir = normalize_colab_drive_queue_dir(
            raw_root or "auto",
            account_hint=colab_account_hint,
        )
        if qdir is not None:
            if ensure_drive_queue:
                try:
                    qdir.mkdir(parents=True, exist_ok=True)
                    write_colab_drive_worker(
                        qdir, account_hint=colab_account_hint
                    )
                except OSError:
                    pass
            eff_root = str(qdir)
            eff_opts.setdefault("drive_root", eff_root)
        else:
            eff_root = ""
        cd = dataclasses.replace(cd, drive_root=eff_root)
        exp = dataclasses.replace(exp, mode="colab_drive", colab_drive=cd)
        rc_cfg = dataclasses.replace(rc_cfg, experiment=exp)

    return plugin.customize_rc_config(rc_cfg, norm_backend, eff_opts)


def update_coscientist_hypothesis_outcome(
    *,
    cosci_db: pathlib.Path | None = None,
    item_id: str | None,
    run_id: str,
    hypothesis_title: str,
    domain: str = "autoresearch",
    eval_mode: str = "benchmark",
    decision: str,
    diagnosis: str,
    primary_metric_key: str = "proxy_score",
    primary_score: float | None = None,
    proxy_score: float | None = None,
    memory_gain_pct: float | None = None,
    artifact_dir: str = "",
) -> dict[str, Any]:
    """Write empirical outcome back into Co-Scientist's `hypotheses` state and `system_feedback`."""
    if not item_id or not str(item_id).startswith("cosci:"):
        return {"updated": False, "reason": "non_coscientist_item"}
    if cosci_db is not None:
        eff_cosci_db = _normalize_db_path(pathlib.Path(cosci_db))
    else:
        try:
            import tomllib
        except ModuleNotFoundError:  # pragma: no cover
            import tomli as tomllib  # type: ignore[no-redef]
        try:
            load_harness(domain)
        except tomllib.TOMLDecodeError:
            raise
        except (ValueError, FileNotFoundError):
            eff_cosci_db = _normalize_db_path(resolve_default_cosci_db())
        else:
            eff_cosci_db = _normalize_db_path(resolve_cosci_db_for_harness(domain))
    if not eff_cosci_db.is_file():
        return {"updated": False, "reason": "coscientist_db_missing"}

    hyp_id = str(item_id).removeprefix("cosci:")
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    dec_upper = (decision or "").strip().upper()
    eff_score = primary_score if primary_score is not None else proxy_score

    conn = sqlite3.connect(str(eff_cosci_db), timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        row = conn.execute(
            "SELECT id, session_id, state FROM hypotheses WHERE id = ?",
            (hyp_id,),
        ).fetchone()
        if row is None:
            return {"updated": False, "reason": "hypothesis_not_found", "hypothesis_id": hyp_id}

        session_id = str(row["session_id"])
        old_state = str(row["state"])
        if dec_upper == "ERROR":
            return {
                "updated": False,
                "reason": "infrastructure_error",
                "hypothesis_id": hyp_id,
                "session_id": session_id,
                "old_state": old_state,
                "new_state": old_state,
            }
        if dec_upper == "PROCEED":
            new_state = "pinned"
            fb_kind = "pin"
        elif dec_upper == "PIVOT":
            new_state = "rejected"
            fb_kind = "rejection"
        else:
            new_state = old_state
            fb_kind = "directive"

        score_str = f"{eff_score:.6f}" if eff_score is not None else "n/a"
        gain_part = (
            f"; gain={memory_gain_pct:+.2f}%"
            if memory_gain_pct is not None
            else ""
        )
        note_text = (
            f"[Empirical {domain}/{eval_mode} run={run_id}] decision={dec_upper}; "
            f"{primary_metric_key}={score_str}{gain_part}; diagnosis={diagnosis}"
        )[:1000]
        global_text = (
            f"Empirical {dec_upper} on hypothesis {hypothesis_title!r} ({hyp_id}): "
            f"{primary_metric_key}={score_str}"
            f"{f', gain={memory_gain_pct:+.2f}%' if memory_gain_pct is not None else ''}. "
            f"{diagnosis}"
        )[:1000]

        with conn:
            if new_state != old_state:
                conn.execute(
                    "UPDATE hypotheses SET state = ? WHERE id = ? AND session_id = ?",
                    (new_state, hyp_id, session_id),
                )
            # Keep `artifact_path` NULL because Co-Scientist requires non-null
            # `artifact_path` values to resolve inside `cfg.data_dir`.
            conn.execute(
                """
                INSERT OR REPLACE INTO system_feedback (
                    id, session_id, created_at, source, kind, target_id,
                    text, artifact_path, active
                ) VALUES (?, ?, ?, 'human', ?, ?, ?, NULL, 1)
                """,
                (
                    f"fb_emp_{run_id}_t",
                    session_id,
                    now,
                    fb_kind,
                    hyp_id,
                    note_text,
                ),
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO system_feedback (
                    id, session_id, created_at, source, kind, target_id,
                    text, artifact_path, active
                ) VALUES (?, ?, ?, 'human', 'directive', NULL, ?, NULL, 1)
                """,
                (
                    f"fb_emp_{run_id}_g",
                    session_id,
                    now,
                    global_text,
                ),
            )
        return {
            "updated": True,
            "hypothesis_id": hyp_id,
            "session_id": session_id,
            "old_state": old_state,
            "new_state": new_state,
            "feedback_kind": fb_kind,
        }
    finally:
        conn.close()


def _build_empirical_preferences_text(
    db_path: pathlib.Path = DEFAULT_COMPACT_DB,
    *,
    domain: str = "",
    max_runs: int = 8,
) -> str:
    """Summarize recent valid empirical runs into a compact <=2KB preference note for Co-Scientist."""
    db_path = pathlib.Path(db_path)
    if not db_path.is_file():
        return ""
    limit_cap = max(1, int(max_runs))
    fetch_cap = max(32, limit_cap * 6)
    conn = open_db(db_path)
    try:
        if domain:
            raw_rows = conn.execute(
                """
                SELECT run_id, item_id, hypothesis_title, primary_metric_key,
                       primary_metric_value, proxy_score, memory_gain_pct,
                       stage15_decision, failure_diagnosis
                FROM empirical_runs
                WHERE domain = ?
                  AND UPPER(COALESCE(stage15_decision, '')) != 'ERROR'
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (domain, fetch_cap),
            ).fetchall()
        else:
            raw_rows = conn.execute(
                """
                SELECT run_id, item_id, hypothesis_title, primary_metric_key,
                       primary_metric_value, proxy_score, memory_gain_pct,
                       stage15_decision, failure_diagnosis
                FROM empirical_runs
                WHERE UPPER(COALESCE(stage15_decision, '')) != 'ERROR'
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (fetch_cap,),
            ).fetchall()
    finally:
        conn.close()

    rows: list[sqlite3.Row] = []
    seen_items: set[str] = set()
    for r in raw_rows:
        dedup_key = str(r["item_id"] or r["run_id"] or "")
        if dedup_key in seen_items:
            continue
        seen_items.add(dedup_key)
        rows.append(r)
        if len(rows) >= limit_cap:
            break

    if not rows:
        return ""

    label = f" ({domain})" if domain else ""
    lines = [
        f"Empirical benchmark outcomes{label} from prior outer-loop iterations "
        "(build on PROCEED mechanisms and avoid repeating PIVOT failure modes):"
    ]
    for r in rows:
        dec = str(r["stage15_decision"] or "TESTED").upper()
        title = str(r["hypothesis_title"] or "Untitled")[:110]
        mkey = str(r["primary_metric_key"] or "proxy_score")
        mval = r["primary_metric_value"] if r["primary_metric_value"] is not None else r["proxy_score"]
        score = f"{mval:.5f}" if mval is not None else "n/a"
        gain_str = (
            f", gain={r['memory_gain_pct']:+.2f}%"
            if r["memory_gain_pct"] is not None
            else ""
        )
        diag = str(r["failure_diagnosis"] or "")[:160]
        lines.append(f"- [{dec}] {title} ({mkey}={score}{gain_str}): {diag}")
    return "\n".join(lines)[:2000] + "\n"


def run_doctor(
    *,
    harness: HarnessPlugin | str = "robomme",
    backend: str = "ssh3",
    colab_gpu: str | None = None,
    colab_high_mem: bool | None = None,
    colab_proxy_url: str | None = None,
    colab_drive_root: str | None = None,
    colab_account_hint: str = "",
) -> dict[str, Any]:
    plugin = load_harness(harness)
    norm_backend = normalize_backend(backend)
    report: dict[str, Any] = {
        "harness": plugin.name,
        "backend": norm_backend,
    }

    # 1. Compact SQLite memory check
    report["compact_memory_exists"] = DEFAULT_COMPACT_DB.is_file()
    report["compact_memory_mb"] = (
        round(DEFAULT_COMPACT_DB.stat().st_size / (1024 * 1024), 2)
        if DEFAULT_COMPACT_DB.is_file()
        else 0.0
    )

    # 2. Reproducible external/ patch & overlay parity check
    ext_rep = verify_external_tree(target_root=ROOT)
    report["external_patches_ok"] = bool(ext_rep.get("all_ok"))
    report["external_patches"] = ext_rep

    # 3. Co-Scientist check
    cosci_bin = COSCI_DIR / ".venv" / "bin" / "co-scientist"
    cosci_cfg = plugin.coscientist_config_path()
    cp_cosci = subprocess.run(
        [str(cosci_bin), "--config", str(cosci_cfg), "doctor"],
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    report["co_scientist_ok"] = cp_cosci.returncode == 0
    report["co_scientist_detail"] = (cp_cosci.stdout or cp_cosci.stderr).strip()[-400:]

    # 4. AutoResearchClaw config + execution backend check
    rc_cfg = _load_and_customize_rc_config(
        plugin,
        norm_backend,
        colab_gpu=colab_gpu,
        colab_high_mem=colab_high_mem,
        colab_proxy_url=colab_proxy_url,
        colab_drive_root=colab_drive_root,
        colab_account_hint=colab_account_hint,
    )
    report["autoresearchclaw_config_ok"] = True

    if norm_backend == "ssh3":
        from researchclaw.experiment.ssh_sandbox import SshRemoteSandbox

        backend_ok, backend_msg = SshRemoteSandbox.check_ssh_available(rc_cfg.experiment.ssh_remote)
        report["backend_ok"] = backend_ok
        report["backend_detail"] = backend_msg
        report["ssh3_ok"] = backend_ok
    elif norm_backend == "colab_cli":
        colab_rep = colab_preflight_report(
            auth=rc_cfg.experiment.colab_cli.auth,
            gpu=rc_cfg.experiment.colab_cli.gpu,
            proxy_url=rc_cfg.experiment.colab_cli.proxy_url,
            auto_proxy=rc_cfg.experiment.colab_cli.auto_proxy,
            public_api=rc_cfg.experiment.colab_cli.public_api,
            account_hint=colab_account_hint,
            drive_root=colab_drive_root or "",
        )
        report["backend_ok"] = bool(colab_rep["colab_cli_ready"])
        report["backend_detail"] = colab_rep["colab_cli_detail"]
        report["colab"] = colab_rep
    elif norm_backend == "colab_drive":
        from researchclaw.experiment.colab_sandbox import ColabDriveSandbox

        backend_ok, backend_msg = ColabDriveSandbox.check_drive_available(
            rc_cfg.experiment.colab_drive
        )
        report["backend_ok"] = backend_ok
        report["backend_detail"] = backend_msg
        report["local_google_drives"] = [
            str(p) for p in discover_local_google_drives(account_hint=colab_account_hint)
        ]
    else:
        local_py = rc_cfg.experiment.sandbox.python_path
        cp_loc = subprocess.run(
            [str(local_py), "-c", "import sys; print(sys.executable)"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        report["backend_ok"] = cp_loc.returncode == 0
        report["backend_detail"] = (
            f"local python={local_py}"
            if cp_loc.returncode == 0
            else f"local python check failed ({local_py}): {(cp_loc.stderr or cp_loc.stdout).strip()[:200]}"
        )

    # 5. Domain harness check
    h_check = plugin.doctor_check(norm_backend, rc_cfg)
    report["harness_check"] = h_check
    report["harness_ok"] = bool(h_check.get("harness_ok", True))

    report["all_ok"] = bool(
        report["compact_memory_exists"]
        and report["external_patches_ok"]
        and report["co_scientist_ok"]
        and report["autoresearchclaw_config_ok"]
        and report["backend_ok"]
        and report["harness_ok"]
    )
    return report


def _list_cosci_sessions(cosci_db: pathlib.Path) -> list[str]:
    eff_db = _normalize_db_path(pathlib.Path(cosci_db))
    if not eff_db.is_file():
        return []
    conn = sqlite3.connect(f"{eff_db.as_uri()}?mode=ro", uri=True)
    try:
        return [
            str(r[0])
            for r in conn.execute("SELECT id FROM sessions ORDER BY created_at DESC")
            if r[0]
        ]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _terminate_process_group(proc: subprocess.Popen[Any]) -> None:
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 0:
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.wait(timeout=5)
    except Exception:  # noqa: BLE001
        pass
    if isinstance(pid, int) and pid > 0:
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.wait(timeout=2)
    except Exception:  # noqa: BLE001
        pass


def _positive_int_arg(raw: str) -> int:
    try:
        val = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer value: {raw!r}") from exc
    if val < 1:
        raise argparse.ArgumentTypeError(f"value must be >= 1, got {val}")
    return val


def _cosci_db_for_config(cosci_cfg_path: pathlib.Path) -> pathlib.Path:
    return cosci_db_from_config(cosci_cfg_path)


def _build_cosci_config_with_data_dir(
    base_cfg_path: pathlib.Path, data_dir: pathlib.Path
) -> pathlib.Path:
    """Write a temporary Co-Scientist TOML config overriding `[storage].data_dir`."""
    if not base_cfg_path.is_file():
        raise FileNotFoundError(
            f"Base Co-Scientist config not found: {base_cfg_path}"
        )
    raw = base_cfg_path.read_text(encoding="utf-8")
    encoded_dir = json.dumps(
        str(data_dir.expanduser().resolve()), ensure_ascii=False
    )
    lines = raw.splitlines()
    out_lines: list[str] = []
    in_storage = False
    found_storage = False
    replaced_key = False
    for line in lines:
        stripped = line.strip()
        header = stripped.split("#", 1)[0].strip()
        if header.startswith("[") and header.endswith("]"):
            if in_storage and not replaced_key:
                out_lines.append(f"data_dir = {encoded_dir}")
                replaced_key = True
            in_storage = re.fullmatch(r"\[\s*storage\s*\]", header) is not None
            if in_storage:
                found_storage = True
            out_lines.append(line)
            continue
        if in_storage and re.match(r"^\s*data_dir\s*=", line):
            out_lines.append(f"data_dir = {encoded_dir}")
            replaced_key = True
            continue
        out_lines.append(line)
    if in_storage and not replaced_key:
        out_lines.append(f"data_dir = {encoded_dir}")
    elif not found_storage:
        if out_lines and out_lines[-1].strip():
            out_lines.append("")
        out_lines.extend(["[storage]", f"data_dir = {encoded_dir}"])
    fd, tmp_name = tempfile.mkstemp(prefix="cosci-override-", suffix=".toml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(out_lines) + "\n")
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return pathlib.Path(tmp_name)


@_with_scoped_sigterm_exit
def run_ideate(
    goal: str | None = None,
    *,
    harness: HarnessPlugin | str = "robomme",
    backend: str = "ssh3",
    num_ideas: int = 3,
    max_wall_min: int = 12,
    wall_clock_sec: int | None = None,
    preferences_file: pathlib.Path | None = None,
    cosci_db: pathlib.Path | None = None,
    compact_db: pathlib.Path = DEFAULT_COMPACT_DB,
    only_untested: bool = False,
) -> list[dict[str, Any]]:
    plugin = load_harness(harness)
    cosci_cfg = plugin.coscientist_config_path()
    eff_goal = (goal or plugin.default_goal).strip()
    raw_cosci_db = (
        pathlib.Path(cosci_db).expanduser()
        if cosci_db is not None
        else resolve_cosci_db_for_harness(plugin).expanduser()
    )
    if raw_cosci_db.name != "co_scientist.db":
        raise ValueError(
            "Co-Scientist SQLite filename must be 'co_scientist.db' "
            f"(Co-Scientist writes to <storage.data_dir>/co_scientist.db), got {raw_cosci_db}"
        )
    eff_cosci_db = _normalize_db_path(raw_cosci_db)
    cosci_bin = COSCI_DIR / ".venv" / "bin" / "co-scientist"
    prior_sessions = set(_list_cosci_sessions(eff_cosci_db))

    effective_wall_sec = (
        max(30, int(wall_clock_sec))
        if wall_clock_sec is not None
        else max(60, int(max_wall_min) * 60)
    )
    tmp_cosci_cfg: pathlib.Path | None = None
    eff_cosci_cfg = cosci_cfg
    cfg_default_db = (
        _normalize_db_path(cosci_db_from_config(cosci_cfg))
        if cosci_cfg.is_file()
        else None
    )
    if cfg_default_db != eff_cosci_db:
        tmp_cosci_cfg = _build_cosci_config_with_data_dir(
            cosci_cfg, eff_cosci_db.parent
        )
        eff_cosci_cfg = tmp_cosci_cfg
    cmd = [
        str(cosci_bin),
        "--config",
        str(eff_cosci_cfg),
        "run",
        eff_goal,
        "--n",
        str(num_ideas),
        "--wall-clock",
        str(effective_wall_sec),
    ]
    if preferences_file is not None and pathlib.Path(preferences_file).is_file():
        cmd.extend(["--preferences-file", str(preferences_file)])

    env = os.environ.copy()
    env["COSCI_PRIOR_IDEAS_DB"] = str(compact_db)

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            text=True,
            env=env,
            start_new_session=True,
        )
        try:
            returncode = proc.wait(timeout=effective_wall_sec + 420)
        except subprocess.TimeoutExpired as exc:
            _terminate_process_group(proc)
            raise RuntimeError(
                f"co-scientist run timed out after {effective_wall_sec + 420}s"
            ) from exc
        except BaseException:
            _terminate_process_group(proc)
            raise
        finally:
            pid = getattr(proc, "pid", None)
            if isinstance(pid, int) and pid > 0:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except Exception:  # noqa: BLE001
                    pass
    finally:
        if tmp_cosci_cfg is not None:
            try:
                tmp_cosci_cfg.unlink(missing_ok=True)
            except OSError:
                pass
    if returncode != 0:
        raise RuntimeError(f"co-scientist run exited with code {returncode}")

    post_sessions = _list_cosci_sessions(eff_cosci_db)
    new_session_id = next((sid for sid in post_sessions if sid not in prior_sessions), None)
    if new_session_id is not None:
        return export_from_coscientist(
            cosci_db=eff_cosci_db,
            session_id=new_session_id,
            limit=num_ideas,
            only_untested=only_untested,
            compact_db=compact_db,
            harness=plugin,
            backend=backend,
        )
    return export_from_coscientist(
        cosci_db=eff_cosci_db,
        expected_goal=eff_goal,
        limit=num_ideas,
        only_untested=only_untested,
        compact_db=compact_db,
        harness=plugin,
        backend=backend,
    )


def _record_colab_session_tracker(
    tracker: dict[str, Any] | list[str],
    sandbox: Any,
    *,
    live_active_sess: str | None,
    has_active_attr: bool,
) -> None:
    """Record healthy active, pending-stop Colab sessions, and backend endpoints in `tracker`."""
    provisioned = [
        str(s) for s in (getattr(sandbox, "_provisioned_sessions", ()) or ()) if s
    ]
    pending = [
        str(s) for s in (getattr(sandbox, "_pending_stop_sessions", ()) or ()) if s
    ]
    invalidated = {
        str(s)
        for s in (
            *(getattr(sandbox, "_invalidated_attached_sessions", ()) or ()),
            *(getattr(sandbox, "_invalidated_owned_sessions", ()) or ()),
        )
        if s
    }
    raw_endpoints = getattr(sandbox, "_session_endpoints", None)
    pending_set = set(pending)
    live_str = str(live_active_sess) if live_active_sess else ""

    if isinstance(tracker, dict):
        active_list = tracker.setdefault("active_sessions", [])
        pending_list = tracker.setdefault("pending_stop_sessions", [])
        if isinstance(raw_endpoints, dict) and raw_endpoints:
            ep_map = tracker.setdefault("session_endpoints", {})
            if isinstance(ep_map, dict):
                for s_name, s_ep in raw_endpoints.items():
                    if isinstance(s_name, str) and s_name.strip() and isinstance(s_ep, str) and s_ep.strip():
                        ep_map[s_name.strip()] = s_ep.strip()

        def _add_unique(dst: list[str], name: str) -> None:
            if name and name not in dst:
                dst.append(name)

        for s in pending:
            _add_unique(pending_list, s)
            if s in active_list:
                active_list.remove(s)

        for s in invalidated:
            if s in active_list:
                active_list.remove(s)
            _add_unique(pending_list, s)

        for s in provisioned:
            if s in pending_set:
                continue
            if has_active_attr:
                if live_str and s == live_str:
                    if s in active_list:
                        active_list.remove(s)
                    active_list.append(s)
                else:
                    if s in active_list:
                        active_list.remove(s)
                    _add_unique(pending_list, s)
            else:
                _add_unique(active_list, s)

        if live_str and live_str not in pending_set and live_str not in invalidated:
            if live_str in active_list:
                active_list.remove(live_str)
            active_list.append(live_str)
        return

    for s in (*provisioned, *pending):
        if s and s not in tracker:
            tracker.append(s)


@_with_scoped_sigterm_exit
def evaluate_brief_with_autoresearchclaw(
    brief: dict[str, Any],
    *,
    harness: HarnessPlugin | str = "robomme",
    backend: str = "ssh3",
    max_iterations: int = 2,
    epochs: int = 10,
    train_eps: int = 20,
    val_eps: int = 10,
    min_free_vram_mb: int | None = None,
    dataset_root: str = "",
    allow_synthetic_dataset: bool = False,
    colab_gpu: str | None = None,
    colab_high_mem: bool | None = None,
    colab_session: str | None = None,
    colab_keep_alive: bool | None = None,
    colab_state_file: pathlib.Path | str | None = None,
    colab_session_tracker: dict[str, Any] | list[str] | None = None,
    colab_proxy_url: str | None = None,
    colab_drive_root: str | None = None,
    colab_account_hint: str = "",
    model: str = "gemini-4-neon-high",
    verify_with_codex: bool = False,
    db_path: pathlib.Path = DEFAULT_COMPACT_DB,
    cosci_db: pathlib.Path | None = None,
    output_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Synthesize candidate code via Mac `agy acp`, execute on `backend`, refine, and write back outcomes."""
    if int(max_iterations) < 1:
        raise ValueError(f"max_iterations must be >= 1, got {max_iterations}")
    max_iterations = int(max_iterations)
    plugin = load_harness(harness)
    norm_backend = normalize_backend(backend)

    _ensure_rc_importable()
    from researchclaw.experiment.factory import create_sandbox
    from researchclaw.llm.acp_client import ACPClient

    eval_options: dict[str, Any] = {
        "epochs": epochs,
        "train_eps": train_eps,
        "val_eps": val_eps,
        "dataset_root": dataset_root,
        "allow_synthetic_dataset": allow_synthetic_dataset,
    }
    if colab_account_hint:
        eval_options["account_hint"] = colab_account_hint
    eff_drive_opt = (
        colab_drive_root or os.environ.get("COLAB_DRIVE_ROOT", "").strip() or None
    )
    if eff_drive_opt:
        eval_options["drive_root"] = eff_drive_opt
    if min_free_vram_mb is not None:
        eval_options["min_free_vram_mb"] = min_free_vram_mb

    run_id = f"{plugin.name}-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    local_work = (
        pathlib.Path(output_dir).expanduser().resolve()
        if output_dir is not None
        else (ROOT / "tmp" / "autoresearch_runs" / run_id)
    )
    local_work.mkdir(parents=True, exist_ok=True)

    rc_acp_cwd = (
        local_work / "_rc_acp_cwd"
        if output_dir is not None
        else (ROOT / "tmp" / "rc_acp_cwd")
    )
    rc_acp_cwd.mkdir(parents=True, exist_ok=True)
    rc_proj_root = local_work if output_dir is not None else ROOT
    rc_cfg = _load_and_customize_rc_config(
        plugin,
        norm_backend,
        colab_gpu=colab_gpu,
        colab_high_mem=colab_high_mem,
        colab_session=colab_session,
        colab_keep_alive=colab_keep_alive,
        colab_state_file=colab_state_file,
        colab_proxy_url=colab_proxy_url,
        colab_drive_root=colab_drive_root,
        colab_account_hint=colab_account_hint,
        eval_options=eval_options,
        ensure_drive_queue=True,
        project_root=rc_proj_root,
    )

    baseline_ref = plugin.baseline_candidate_path().read_text(encoding="utf-8")
    acp = ACPClient.from_rc_config(rc_cfg)
    if not pathlib.Path(acp.config.cwd).is_absolute():
        acp.config = dataclasses.replace(acp.config, cwd=str(rc_acp_cwd))

    best_metrics: dict[str, float] = {}
    best_score: float | None = None
    best_code: str = ""
    history_notes: list[str] = []
    codex_notes: list[str] = []
    had_infra_error = False
    last_failure_kind = ""
    sandbox: Any = None

    if norm_backend == "ssh3":
        exec_timeout = rc_cfg.experiment.ssh_remote.timeout_sec
    elif norm_backend == "colab_cli":
        exec_timeout = rc_cfg.experiment.colab_cli.timeout_sec
    elif norm_backend == "colab_drive":
        exec_timeout = rc_cfg.experiment.colab_drive.timeout_sec
    else:
        exec_timeout = rc_cfg.experiment.time_budget_sec

    try:
        for iteration in range(1, max_iterations + 1):
            feedback_block = (
                "\n\n## Previous Iteration Diagnostics\n" + "\n".join(history_notes)
                if history_notes
                else ""
            )
            synth_prompt = plugin.build_synthesis_prompt(brief, baseline_ref, feedback_block)
            print(
                f"[loop_controller] {run_id} iter {iteration}/{max_iterations}: "
                f"synthesizing {plugin.editable_filename} for {brief.get('item_id')} ({model})...",
                file=sys.stderr,
                flush=True,
            )
            try:
                llm_resp = acp.chat(
                    [{"role": "user", "content": synth_prompt}],
                    model=model,
                    strip_thinking=True,
                )
            except Exception as exc:  # noqa: BLE001
                print(
                    f"[loop_controller] iter {iteration} LLM synthesis failed: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                had_infra_error = True
                last_failure_kind = "infra"
                history_notes.append(f"Iteration {iteration} LLM synthesis error: {exc}")
                continue

            cand_code = _extract_python_code(llm_resp.content)
            ast_ok, ast_msg = plugin.validate_candidate_code(cand_code)
            if not ast_ok:
                print(
                    f"[loop_controller] iter {iteration} static validation failed: {ast_msg}",
                    file=sys.stderr,
                    flush=True,
                )
                last_failure_kind = "candidate"
                history_notes.append(f"Iteration {iteration} failed validation: {ast_msg}")
                continue

            if verify_with_codex:
                print(
                    f"[loop_controller] iter {iteration}: running Codex static audit...",
                    file=sys.stderr,
                    flush=True,
                )
                audit_msg = _optional_codex_audit(
                    plugin, cand_code, str(brief.get("title", ""))
                )
                codex_notes.append(audit_msg)
                has_issue, has_critical = _parse_codex_audit_flags(audit_msg)
                if has_issue:
                    history_notes.append(
                        f"Iteration {iteration} Codex static audit flagged:\n{audit_msg}"
                    )
                if has_critical and iteration < max_iterations:
                    print(
                        f"[loop_controller] iter {iteration}: Codex flagged CRITICAL_ISSUE; refining before execution.",
                        file=sys.stderr,
                        flush=True,
                    )
                    last_failure_kind = "candidate"
                    continue

            iter_proj = local_work / f"iter_{iteration}"
            stage_info = plugin.stage_iteration_project(
                iter_proj,
                candidate_code=cand_code,
                run_tag=f"{run_id}_iter{iteration}",
                backend=norm_backend,
                eval_options=eval_options,
            )

            print(
                f"[loop_controller] iter {iteration}: executing {plugin.eval_mode} on {norm_backend}...",
                file=sys.stderr,
                flush=True,
            )
            try:
                if sandbox is None:
                    sandbox = create_sandbox(rc_cfg.experiment, local_work / "staging")

                sb_res = sandbox.run_project(
                    iter_proj,
                    entry_point=str(stage_info.get("entry_point") or "main.py"),
                    timeout_sec=exec_timeout,
                )
            except Exception as exc:  # noqa: BLE001
                had_infra_error = True
                last_failure_kind = "infra"
                history_notes.append(
                    f"Iteration {iteration} sandbox infrastructure error on {norm_backend}: {exc}"
                )
                break
            (iter_proj / "sandbox_result.json").write_text(
                json.dumps(
                    {
                        "backend": norm_backend,
                        "returncode": sb_res.returncode,
                        "elapsed_sec": round(sb_res.elapsed_sec, 2),
                        "timed_out": sb_res.timed_out,
                        "metrics": sb_res.metrics,
                        "stderr_tail": sb_res.stderr[-800:],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            if sb_res.returncode != 0:
                fkind = _classify_sandbox_failure(sb_res)
                last_failure_kind = fkind
                err_snip = (sb_res.stderr or sb_res.stdout)[-500:]
                history_notes.append(
                    f"Iteration {iteration} execution failed on {norm_backend} (rc={sb_res.returncode}): {err_snip}"
                )
                if fkind == "infra":
                    had_infra_error = True
                    break
                continue

            iter_verdict = plugin.score_iteration(iteration, sb_res.metrics)
            history_notes.append(iter_verdict.history_note)
            if not iter_verdict.ok:
                last_failure_kind = "candidate"
                continue

            if best_score is None or plugin.is_better_score(iter_verdict.primary_score, best_score):
                best_score = iter_verdict.primary_score
                best_metrics = dict(sb_res.metrics)
                best_code = cand_code

            if iter_verdict.early_stop:
                break
    finally:
        with _defer_sigterm_exit():
            try:
                acp.close()
            finally:
                if sandbox is not None:
                    live_active_sess = getattr(sandbox, "_active_session", None)
                    has_active_attr = hasattr(sandbox, "_active_session")
                    try:
                        close_fn = getattr(sandbox, "close", None)
                        if callable(close_fn):
                            close_fn()
                    finally:
                        if colab_session_tracker is not None:
                            _record_colab_session_tracker(
                                colab_session_tracker,
                                sandbox,
                                live_active_sess=live_active_sess,
                                has_active_attr=has_active_attr,
                            )

    title_str = str(brief.get("title", f"Untitled {plugin.name} Hypothesis"))
    eff_theme = str(brief.get("theme") or plugin.default_theme)
    target_repo = plugin.target_repo_label(norm_backend)
    eff_cosci_db = (
        _normalize_db_path(pathlib.Path(cosci_db))
        if cosci_db is not None
        else _normalize_db_path(resolve_cosci_db_for_harness(plugin))
    )

    if not best_metrics:
        decision = "ERROR" if (had_infra_error and last_failure_kind == "infra") else "PIVOT"
        diagnosis = "; ".join(history_notes[-2:]) or "No valid candidate completed evaluation"
        if allow_synthetic_dataset:
            print(
                f"[loop_controller] {run_id}: skipping compact_memory and Co-Scientist writeback "
                "because --allow-synthetic-dataset is enabled.",
                file=sys.stderr,
                flush=True,
            )
            rec: dict[str, Any] = {
                "ok": False,
                "skipped": True,
                "reason": "synthetic_dataset_smoke_run",
            }
            cosci_wb: dict[str, Any] = {
                "updated": False,
                "skipped": True,
                "reason": "synthetic_dataset_smoke_run",
            }
        else:
            rec = record_empirical_outcome(
                run_id=run_id,
                item_id=brief.get("item_id"),
                theme=eff_theme,
                domain=plugin.name,
                backend=norm_backend,
                primary_metric_key=plugin.primary_metric,
                hypothesis_title=title_str,
                hypothesis_summary=str(brief.get("statement", "")),
                revised_markdown=str(brief.get("mechanism", "")),
                source_framework=str(brief.get("source", "autoresearchclaw")),
                target_repo=target_repo,
                eval_mode=plugin.eval_mode,
                stage15_decision=decision,
                failure_diagnosis=diagnosis,
                artifact_dir=str(local_work),
                db_path=db_path,
            )
            cosci_wb = update_coscientist_hypothesis_outcome(
                cosci_db=eff_cosci_db,
                item_id=brief.get("item_id"),
                run_id=run_id,
                hypothesis_title=title_str,
                domain=plugin.name,
                eval_mode=plugin.eval_mode,
                decision=decision,
                diagnosis=diagnosis,
                primary_metric_key=plugin.primary_metric,
                artifact_dir=str(local_work),
            )
        fail_summary = {
            "run_id": run_id,
            "domain": plugin.name,
            "backend": norm_backend,
            "hypothesis_title": brief.get("title"),
            "item_id": brief.get("item_id"),
            "decision": decision,
            "diagnosis": diagnosis,
            "synthetic_dataset_allowed": bool(allow_synthetic_dataset),
            "artifact_dir": str(local_work),
            "codex_audit": codex_notes,
            "memory_writeback": rec,
            "coscientist_writeback": cosci_wb,
        }
        (local_work / "closed_loop_summary.json").write_text(
            json.dumps(fail_summary, indent=2) + "\n", encoding="utf-8"
        )
        return fail_summary

    outcome = plugin.decide_outcome(best_metrics)
    ed_rel = pathlib.PurePosixPath(plugin.editable_filename.replace("\\", "/"))
    best_file = local_work / ed_rel.parent / f"best_{ed_rel.name}"
    best_file.parent.mkdir(parents=True, exist_ok=True)
    best_file.write_text(best_code, encoding="utf-8")

    if allow_synthetic_dataset:
        print(
            f"[loop_controller] {run_id}: skipping compact_memory and Co-Scientist writeback "
            "because --allow-synthetic-dataset is enabled.",
            file=sys.stderr,
            flush=True,
        )
        rec = {
            "ok": False,
            "skipped": True,
            "reason": "synthetic_dataset_smoke_run",
        }
        cosci_wb = {
            "updated": False,
            "skipped": True,
            "reason": "synthetic_dataset_smoke_run",
        }
    else:
        rec = record_empirical_outcome(
            run_id=run_id,
            item_id=brief.get("item_id"),
            theme=eff_theme,
            domain=plugin.name,
            backend=norm_backend,
            primary_metric_key=plugin.primary_metric,
            primary_metric_value=outcome.primary_score,
            hypothesis_title=title_str,
            hypothesis_summary=str(brief.get("statement", "")),
            revised_markdown=str(brief.get("mechanism", "")),
            source_framework=str(brief.get("source", "autoresearchclaw")),
            target_repo=target_repo,
            eval_mode=plugin.eval_mode,
            proxy_score=outcome.primary_score if plugin.primary_metric == "proxy_score" else None,
            memory_gain_pct=outcome.gain_pct,
            val_action_mse=outcome.val_loss,
            infer_ms=outcome.infer_ms,
            peak_vram_mb=outcome.peak_vram_mb,
            stage15_decision=outcome.decision,
            failure_diagnosis=outcome.diagnosis,
            artifact_dir=str(local_work),
            metrics=best_metrics,
            db_path=db_path,
        )
        cosci_wb = update_coscientist_hypothesis_outcome(
            cosci_db=eff_cosci_db,
            item_id=brief.get("item_id"),
            run_id=run_id,
            hypothesis_title=title_str,
            domain=plugin.name,
            eval_mode=plugin.eval_mode,
            decision=outcome.decision,
            diagnosis=outcome.diagnosis,
            primary_metric_key=plugin.primary_metric,
            primary_score=outcome.primary_score,
            memory_gain_pct=outcome.gain_pct,
            artifact_dir=str(local_work),
        )
    summary: dict[str, Any] = {
        "run_id": run_id,
        "domain": plugin.name,
        "backend": norm_backend,
        "hypothesis_title": brief.get("title"),
        "item_id": brief.get("item_id"),
        "decision": outcome.decision,
        "diagnosis": outcome.diagnosis,
        "synthetic_dataset_allowed": bool(allow_synthetic_dataset),
        "primary_metric_key": plugin.primary_metric,
        "primary_score": outcome.primary_score,
        **outcome.extra_summary,
        "infer_ms": outcome.infer_ms,
        "peak_vram_mb": outcome.peak_vram_mb,
        "metrics": best_metrics,
        "artifact_dir": str(local_work),
        "codex_audit": codex_notes,
        "memory_writeback": rec,
        "coscientist_writeback": cosci_wb,
    }
    if outcome.gain_pct is not None and "memory_gain_pct" not in summary:
        summary["gain_pct"] = outcome.gain_pct
    if outcome.val_loss is not None and "val_action_mse" not in summary:
        summary["val_loss"] = outcome.val_loss
    (local_work / "closed_loop_summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    return summary


def _extract_run_score(plugin: HarnessPlugin, res: dict[str, Any]) -> float | None:
    for key in ("primary_score", "proposed_proxy_score", plugin.primary_metric):
        val = res.get(key)
        if isinstance(val, (int, float)):
            return float(val)
    return None


def _eval_fn_accepts_output_dir(eval_fn: Callable[..., Any]) -> bool:
    if eval_fn is evaluate_brief_with_autoresearchclaw:
        return True
    try:
        params = inspect.signature(eval_fn).parameters
    except (TypeError, ValueError):
        return False
    return "output_dir" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


@_with_scoped_sigterm_exit
def run_cycle(
    goal: str | None = None,
    *,
    harness: HarnessPlugin | str = "robomme",
    backend: str = "ssh3",
    rounds: int = 1,
    ideas_per_round: int = 2,
    evals_per_round: int = 1,
    max_wall_min: int = 10,
    wall_clock_sec: int | None = None,
    max_iterations: int = 2,
    epochs: int = 10,
    train_eps: int = 20,
    val_eps: int = 10,
    min_free_vram_mb: int | None = None,
    dataset_root: str = "",
    allow_synthetic_dataset: bool = False,
    colab_gpu: str | None = None,
    colab_high_mem: bool | None = None,
    colab_session: str | None = None,
    colab_keep_alive: bool | None = None,
    colab_proxy_url: str | None = None,
    colab_drive_root: str | None = None,
    colab_account_hint: str = "",
    model: str = "gemini-4-neon-high",
    verify_with_codex: bool = False,
    stop_on_proceed: bool = False,
    reuse_untested: bool = False,
    fallback_awr: bool = True,
    db_path: pathlib.Path = DEFAULT_COMPACT_DB,
    cosci_db: pathlib.Path | None = None,
    cycle_output_dir: pathlib.Path | None = None,
    ideate_fn: Callable[..., list[dict[str, Any]]] = run_ideate,
    eval_fn: Callable[..., dict[str, Any]] = evaluate_brief_with_autoresearchclaw,
) -> dict[str, Any]:
    """Run closed-loop outer rounds of Co-Scientist ideation -> untested selection -> evaluation -> writeback."""
    if int(max_iterations) < 1:
        raise ValueError(f"max_iterations must be >= 1, got {max_iterations}")
    max_iterations = int(max_iterations)
    plugin = load_harness(harness)
    norm_backend = normalize_backend(backend)
    eff_goal = (goal or plugin.default_goal).strip()
    eff_cosci_db = (
        _normalize_db_path(pathlib.Path(cosci_db))
        if cosci_db is not None
        else _normalize_db_path(resolve_cosci_db_for_harness(plugin))
    )

    rounds = max(1, int(rounds))
    ideas_per_round = max(1, int(ideas_per_round))
    evals_per_round = max(1, int(evals_per_round))

    cycle_id = f"cycle-{plugin.name}-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    work_dir = (
        pathlib.Path(cycle_output_dir).expanduser().resolve()
        if cycle_output_dir is not None
        else (ROOT / "tmp" / "autoresearch_cycles" / cycle_id)
    )
    reused_cycle_dir = (
        cycle_output_dir is not None
        and work_dir.exists()
        and (
            (work_dir / "cycle_summary.json").exists()
            or any(work_dir.glob("round_*_eval_*"))
            or any(work_dir.glob("*_round_*_eval_*"))
            or any(work_dir.glob("round_*_empirical_preferences.txt"))
            or any(work_dir.glob("*_round_*_empirical_preferences.txt"))
        )
    )
    work_dir.mkdir(parents=True, exist_ok=True)

    evaluated_ids: set[str] = set()
    round_reports: list[dict[str, Any]] = []
    counts = {"PROCEED": 0, "REFINE": 0, "PIVOT": 0}
    best_run: dict[str, Any] | None = None
    best_run_score: float | None = None

    for round_idx in range(1, rounds + 1):
        print(
            f"[loop_controller] {cycle_id} outer round {round_idx}/{rounds}: preparing ideation...",
            file=sys.stderr,
            flush=True,
        )
        prefs_text = _build_empirical_preferences_text(db_path=db_path, domain=plugin.name)
        prefs_file: pathlib.Path | None = None
        if prefs_text:
            prefs_name = (
                f"{cycle_id}_round_{round_idx}_empirical_preferences.txt"
                if reused_cycle_dir
                else f"round_{round_idx}_empirical_preferences.txt"
            )
            prefs_file = work_dir / prefs_name
            prefs_file.write_text(prefs_text, encoding="utf-8")

        pre_existing_untested = (
            [
                b
                for b in export_from_coscientist(
                    cosci_db=eff_cosci_db,
                    expected_goal=eff_goal,
                    limit=evals_per_round + len(evaluated_ids),
                    only_untested=True,
                    compact_db=db_path,
                    harness=plugin,
                    backend=norm_backend,
                )
                if b.get("item_id") not in evaluated_ids
            ]
            if reuse_untested
            else []
        )

        ideated_briefs: list[dict[str, Any]] = []
        ideate_skipped = False
        if reuse_untested and len(pre_existing_untested) >= evals_per_round:
            ideate_skipped = True
        else:
            ideated_briefs = ideate_fn(
                eff_goal,
                harness=plugin,
                backend=norm_backend,
                num_ideas=ideas_per_round,
                max_wall_min=max_wall_min,
                wall_clock_sec=wall_clock_sec,
                preferences_file=prefs_file,
                cosci_db=eff_cosci_db,
                compact_db=db_path,
                only_untested=True,
            )

        candidates: list[dict[str, Any]] = []
        known_cand_ids: set[str] = set()
        seed_sources = (
            pre_existing_untested
            if ideate_skipped
            else [
                *ideated_briefs,
                *export_from_coscientist(
                    cosci_db=eff_cosci_db,
                    expected_goal=eff_goal,
                    limit=evals_per_round + len(evaluated_ids) + 4,
                    only_untested=True,
                    compact_db=db_path,
                    harness=plugin,
                    backend=norm_backend,
                ),
            ]
        )
        for b in seed_sources:
            bid = str(b.get("item_id") or "")
            if bid and bid not in evaluated_ids and bid not in known_cand_ids:
                candidates.append(b)
                known_cand_ids.add(bid)

        if len(candidates) < evals_per_round and fallback_awr:
            for awr_b in list_untested_awr_candidates(
                db_path=db_path,
                limit=evals_per_round + len(evaluated_ids) + 4,
                harness=plugin,
                backend=norm_backend,
            ):
                bid = awr_b.get("item_id")
                if bid and bid not in evaluated_ids and bid not in known_cand_ids:
                    candidates.append(awr_b)
                    known_cand_ids.add(bid)
                    if len(candidates) >= evals_per_round:
                        break

        selected = candidates[:evals_per_round]
        eval_results: list[dict[str, Any]] = []
        stopped_early = False

        round_shared_colab_session: str | None = None
        round_shared_state_file: pathlib.Path | None = None
        round_cached_colab_cfg: Any = None
        round_assigned_sessions: list[str] = []
        round_session_tracker: dict[str, Any] = {
            "active_sessions": [],
            "pending_stop_sessions": [],
            "session_endpoints": {},
        }
        eff_colab_session = colab_session
        eff_colab_keep = colab_keep_alive
        if (
            eval_fn is evaluate_brief_with_autoresearchclaw
            and norm_backend == "colab_cli"
            and len(selected) > 1
            and not colab_session
            and colab_keep_alive is None
        ):
            round_shared_colab_session = f"rc-r{round_idx}-{uuid.uuid4().hex[:6]}"
            round_shared_state_file = (
                work_dir / f"_round_{cycle_id}_{round_idx}_colab_sessions.json"
            )
            eff_colab_session = round_shared_colab_session
            round_assigned_sessions.append(round_shared_colab_session)
            eff_colab_keep = True
            try:
                _init_cleanup_root = work_dir if cycle_output_dir is not None else ROOT
                round_cached_colab_cfg = _load_and_customize_rc_config(
                    plugin,
                    norm_backend,
                    colab_gpu=colab_gpu,
                    colab_state_file=round_shared_state_file,
                    colab_proxy_url=colab_proxy_url,
                    project_root=_init_cleanup_root,
                ).experiment.colab_cli
            except Exception:  # noqa: BLE001
                round_cached_colab_cfg = None

        pass_eval_output_dir = (
            cycle_output_dir is not None and _eval_fn_accepts_output_dir(eval_fn)
        )
        try:
            for eval_idx, brief in enumerate(selected, start=1):
                bid = str(brief.get("item_id") or "")
                if bid:
                    evaluated_ids.add(bid)
                eval_kwargs: dict[str, Any] = {
                    "harness": plugin,
                    "backend": norm_backend,
                    "max_iterations": max_iterations,
                    "epochs": epochs,
                    "train_eps": train_eps,
                    "val_eps": val_eps,
                    "min_free_vram_mb": min_free_vram_mb,
                    "dataset_root": dataset_root,
                    "allow_synthetic_dataset": allow_synthetic_dataset,
                    "colab_gpu": colab_gpu,
                    "colab_high_mem": colab_high_mem,
                    "colab_session": eff_colab_session,
                    "colab_keep_alive": eff_colab_keep,
                    "colab_proxy_url": colab_proxy_url,
                    "colab_drive_root": colab_drive_root,
                    "colab_account_hint": colab_account_hint,
                    "model": model,
                    "verify_with_codex": verify_with_codex,
                    "db_path": db_path,
                    "cosci_db": eff_cosci_db,
                }
                if round_shared_colab_session is not None:
                    eval_kwargs["colab_state_file"] = round_shared_state_file
                    eval_kwargs["colab_session_tracker"] = round_session_tracker
                if pass_eval_output_dir:
                    default_eval_dir = work_dir / f"round_{round_idx}_eval_{eval_idx}"
                    eval_kwargs["output_dir"] = (
                        work_dir / f"{cycle_id}_round_{round_idx}_eval_{eval_idx}"
                        if (reused_cycle_dir or default_eval_dir.exists())
                        else default_eval_dir
                    )
                res = eval_fn(brief, **eval_kwargs)
                if round_shared_colab_session is not None:
                    active_tracked = round_session_tracker.get("active_sessions") or []
                    pending_tracked = set(
                        round_session_tracker.get("pending_stop_sessions") or ()
                    )
                    if active_tracked:
                        eff_colab_session = active_tracked[-1]
                    elif eff_colab_session in pending_tracked:
                        used_names = pending_tracked | set(round_assigned_sessions)
                        while True:
                            cand_sess = f"rc-r{round_idx}-{uuid.uuid4().hex[:6]}"
                            if cand_sess not in used_names:
                                break
                        eff_colab_session = cand_sess
                        round_assigned_sessions.append(cand_sess)
                eval_results.append(res)
                dec = str(res.get("decision") or "PIVOT").upper()
                counts[dec] = counts.get(dec, 0) + 1
                cur_score = _extract_run_score(plugin, res)
                if cur_score is not None and (
                    best_run is None
                    or best_run_score is None
                    or plugin.is_better_score(cur_score, best_run_score)
                ):
                    best_run = res
                    best_run_score = cur_score
                if stop_on_proceed and dec == "PROCEED":
                    stopped_early = True
                    break
        finally:
            with _defer_sigterm_exit():
                if round_shared_colab_session is not None:
                    sessions_to_stop = list(
                        dict.fromkeys(
                            s.strip()
                            for s in (
                                *round_assigned_sessions,
                                *(round_session_tracker.get("active_sessions") or ()),
                                *(round_session_tracker.get("pending_stop_sessions") or ()),
                            )
                            if isinstance(s, str) and s.strip()
                        )
                    )
                    failed_stops: list[str] = []
                    cc_cleanup: Any = None
                    colab_cls: Any = None
                    cleanup_root = work_dir if cycle_output_dir is not None else ROOT
                    try:
                        _ensure_rc_importable()
                        from researchclaw.config import ColabCliConfig, RCConfig
                        from researchclaw.experiment.colab_cli_sandbox import (
                            ColabCliSandbox,
                        )

                        colab_cls = ColabCliSandbox
                        if round_cached_colab_cfg is not None:
                            cc_cleanup = round_cached_colab_cfg
                        else:
                            try:
                                cleanup_cfg = _load_and_customize_rc_config(
                                    plugin,
                                    norm_backend,
                                    colab_gpu=colab_gpu,
                                    colab_state_file=round_shared_state_file,
                                    colab_proxy_url=colab_proxy_url,
                                    project_root=cleanup_root,
                                )
                                cc_cleanup = cleanup_cfg.experiment.colab_cli
                            except Exception as cfg_exc:  # noqa: BLE001
                                print(
                                    f"[loop_controller] WARNING: failed to load RC config during round Colab cleanup "
                                    f"({cfg_exc}); falling back to base ColabCliConfig to stop {sessions_to_stop}.",
                                    file=sys.stderr,
                                    flush=True,
                                )
                                sf_str = (
                                    str(round_shared_state_file.expanduser().resolve())
                                    if round_shared_state_file is not None
                                    else ""
                                )
                                try:
                                    raw_rc = RCConfig.load(
                                        plugin.researchclaw_config_path(norm_backend),
                                        project_root=cleanup_root,
                                        check_paths=False,
                                    )
                                    fb_updates: dict[str, Any] = {"state_file": sf_str}
                                    if colab_proxy_url is not None:
                                        fb_updates["proxy_url"] = colab_proxy_url
                                    cc_cleanup = dataclasses.replace(
                                        raw_rc.experiment.colab_cli, **fb_updates
                                    )
                                except Exception:  # noqa: BLE001
                                    cc_cleanup = ColabCliConfig(
                                        state_file=sf_str,
                                        proxy_url=colab_proxy_url or "",
                                    )
                    except Exception as imp_exc:  # noqa: BLE001
                        failed_stops = list(sessions_to_stop)
                        print(
                            f"[loop_controller] WARNING: unable to initialize Colab cleanup ({imp_exc}); "
                            f"preserving state file {round_shared_state_file} for manual stop of {failed_stops}.",
                            file=sys.stderr,
                            flush=True,
                        )

                    tracked_endpoints = round_session_tracker.get("session_endpoints")
                    ep_lookup = tracked_endpoints if isinstance(tracked_endpoints, dict) else {}
                    if colab_cls is not None and cc_cleanup is not None:
                        for sess_to_stop in sessions_to_stop:
                            fb_ep = ep_lookup.get(sess_to_stop)
                            try:
                                if isinstance(fb_ep, str) and fb_ep.strip():
                                    try:
                                        stopped = bool(
                                            colab_cls.stop_named_session(
                                                cc_cleanup,
                                                sess_to_stop,
                                                fallback_endpoint=fb_ep.strip(),
                                            )
                                        )
                                    except TypeError:
                                        stopped = bool(
                                            colab_cls.stop_named_session(
                                                cc_cleanup, sess_to_stop
                                            )
                                        )
                                else:
                                    stopped = bool(
                                        colab_cls.stop_named_session(
                                            cc_cleanup, sess_to_stop
                                        )
                                    )
                            except Exception as stop_exc:  # noqa: BLE001
                                print(
                                    f"[loop_controller] WARNING: stop_named_session({sess_to_stop!r}) raised "
                                    f"{stop_exc}; continuing cleanup of remaining round sessions.",
                                    file=sys.stderr,
                                    flush=True,
                                )
                                stopped = False
                            if not stopped:
                                failed_stops.append(sess_to_stop)

                    if failed_stops:
                        retry_cmds = ""
                        if colab_cls is not None and cc_cleanup is not None:
                            try:
                                base_cmd = colab_cls._base_global_args(
                                    cc_cleanup.colab_binary or "colab",
                                    cc_cleanup,
                                    state_file=round_shared_state_file,
                                )
                                retry_cmds = "; ".join(
                                    shlex.join([*base_cmd, "stop", "-s", s])
                                    for s in failed_stops
                                )
                            except Exception:  # noqa: BLE001
                                retry_cmds = ""
                        hint_suffix = f" Manual cleanup: {retry_cmds}" if retry_cmds else ""
                        print(
                            f"[loop_controller] WARNING: failed to stop round-shared Colab session(s) "
                            f"{failed_stops}; preserving state file {round_shared_state_file} for retry."
                            f"{hint_suffix}",
                            file=sys.stderr,
                            flush=True,
                        )
                    elif round_shared_state_file is not None:
                        for sf_tmp in (
                            round_shared_state_file,
                            pathlib.Path(f"{round_shared_state_file}.lock"),
                        ):
                            try:
                                if sf_tmp.exists():
                                    sf_tmp.unlink()
                            except OSError:
                                pass

        round_reports.append(
            {
                "round": round_idx,
                "ideate_skipped": ideate_skipped,
                "ideated_untested_count": len(ideated_briefs),
                "selected_item_ids": [b.get("item_id") for b in selected],
                "evaluations": eval_results,
            }
        )
        (work_dir / "cycle_summary.json").write_text(
            json.dumps(
                {
                    "cycle_id": cycle_id,
                    "domain": plugin.name,
                    "backend": norm_backend,
                    "goal": eff_goal,
                    "rounds_requested": rounds,
                    "rounds_completed": len(round_reports),
                    "decision_counts": dict(counts),
                    "best_run": best_run,
                    "rounds": round_reports,
                    "artifact_dir": str(work_dir),
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        if stopped_early:
            break

    cycle_summary = {
        "cycle_id": cycle_id,
        "domain": plugin.name,
        "backend": norm_backend,
        "goal": eff_goal,
        "rounds_requested": rounds,
        "rounds_completed": len(round_reports),
        "decision_counts": counts,
        "best_run": best_run,
        "rounds": round_reports,
        "artifact_dir": str(work_dir),
    }
    (work_dir / "cycle_summary.json").write_text(
        json.dumps(cycle_summary, indent=2) + "\n", encoding="utf-8"
    )
    return cycle_summary


def _add_execution_args(p: argparse.ArgumentParser, *, default_iters: int) -> None:
    p.add_argument(
        "--harness",
        type=str,
        default="robomme",
        help=f"Domain harness plugin name or path (built-in: {', '.join(list_harnesses())}).",
    )
    p.add_argument(
        "--backend",
        type=str,
        default="ssh3",
        help="Execution backend: `ssh3` | `colab` (`colab_cli`) | `colab_drive` | `local`.",
    )
    p.add_argument("--max-iterations", type=_positive_int_arg, default=default_iters)
    p.add_argument("--epochs", type=int, default=10)
    p.add_argument("--train-eps", type=int, default=20)
    p.add_argument("--val-eps", type=int, default=10)
    p.add_argument("--min-free-vram-mb", type=int, default=None)
    p.add_argument("--dataset-root", type=str, default="")
    p.add_argument("--allow-synthetic-dataset", action="store_true")
    p.add_argument("--colab-gpu", type=str, default=None, help="Colab GPU (`H100`, `A100`, `L4`, `G4`, `T4`, or empty for CPU).")
    p.add_argument(
        "--colab-high-mem",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Request or omit `--high-mem` machine shape on Colab CLI (defaults to config setting).",
    )
    p.add_argument("--colab-session", type=str, default=None, help="Optional Colab session name to create or attach to.")
    p.add_argument(
        "--colab-keep-alive",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Keep Colab session running after evaluation completes (defaults to config setting).",
    )
    p.add_argument("--colab-proxy-url", type=str, default=None, help="Explicit HTTP/HTTPS proxy URL for Colab CLI.")
    p.add_argument("--colab-drive-root", type=str, default=None, help="Local Google Drive queue path, account email hint, or `auto` for `colab_drive`.")
    p.add_argument("--colab-account-hint", type=str, default="", help="Google account email hint (e.g. `qinningx@usc.edu`) to disambiguate multiple Drive mounts.")
    p.add_argument("--model", type=str, default="gemini-4-neon-high")
    p.add_argument("--verify-with-codex", action="store_true")


@_with_scoped_sigterm_exit
def main(argv: list[str] | None = None) -> int:
    raw_argv = list(argv if argv is not None else sys.argv[1:])
    if raw_argv and raw_argv[0] == "colab":
        return colab_bridge_main(
            raw_argv[1:], prog="python3 -m autoresearch.loop_controller colab"
        )

    parser = argparse.ArgumentParser(description="Domain-general Closed-Loop Autoresearch Controller.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_doc = sub.add_parser(
        "doctor",
        help="Verify Mac agy, Co-Scientist, AutoResearchClaw, external patches, backend, and harness.",
    )
    p_doc.add_argument("--harness", type=str, default="robomme")
    p_doc.add_argument("--backend", type=str, default="ssh3")
    p_doc.add_argument("--colab-gpu", type=str, default=None)
    p_doc.add_argument(
        "--colab-high-mem",
        action=argparse.BooleanOptionalAction,
        default=None,
    )
    p_doc.add_argument("--colab-proxy-url", type=str, default=None)
    p_doc.add_argument("--colab-drive-root", type=str, default=None)
    p_doc.add_argument("--colab-account-hint", type=str, default="")

    p_ideate = sub.add_parser("ideate", help="Run Co-Scientist tournament ideation via local Mac agy_cli.")
    p_ideate.add_argument("--harness", type=str, default="robomme")
    p_ideate.add_argument("--backend", type=str, default="ssh3")
    p_ideate.add_argument("--goal", type=str, default=None)
    p_ideate.add_argument("--n", type=int, default=2)
    p_ideate.add_argument("--max-wall-min", type=int, default=10)
    p_ideate.add_argument("--wall-clock-sec", type=int, default=None)

    p_eval = sub.add_parser("evaluate", help="Synthesize & evaluate one research hypothesis on `ssh3` or Google Colab.")
    p_eval.add_argument("--brief-json", type=pathlib.Path, default=None)
    p_eval.add_argument("--source", choices=("auto", "coscientist", "awr"), default="auto")
    p_eval.add_argument("--query", type=str, default=None)
    p_eval.add_argument("--output-dir", type=pathlib.Path, default=None)
    _add_execution_args(p_eval, default_iters=1)

    p_cycle = sub.add_parser(
        "cycle",
        help="Run end-to-end outer rounds: Co-Scientist ideate -> untested selection -> remote/Colab eval -> memory & Co-Scientist writeback.",
    )
    p_cycle.add_argument("--goal", type=str, default=None)
    p_cycle.add_argument("--rounds", type=int, default=1)
    p_cycle.add_argument("--n", "--ideas-per-round", dest="ideas_per_round", type=int, default=2)
    p_cycle.add_argument("--evals-per-round", type=int, default=1)
    p_cycle.add_argument("--max-wall-min", type=int, default=10)
    p_cycle.add_argument("--wall-clock-sec", type=int, default=None)
    _add_execution_args(p_cycle, default_iters=2)
    p_cycle.add_argument("--stop-on-proceed", action="store_true")
    p_cycle.add_argument("--reuse-untested", action="store_true")
    p_cycle.add_argument("--no-fallback-awr", dest="fallback_awr", action="store_false")
    p_cycle.add_argument("--output-dir", type=pathlib.Path, default=None)

    sub.add_parser("colab", help="Inspect Google Colab (AI Ultra) CLI, CCU balance, Drive mounts, or stage datasets.")

    args = parser.parse_args(raw_argv)
    if args.cmd == "doctor":
        rep = run_doctor(
            harness=args.harness,
            backend=args.backend,
            colab_gpu=args.colab_gpu,
            colab_high_mem=args.colab_high_mem,
            colab_proxy_url=args.colab_proxy_url,
            colab_drive_root=args.colab_drive_root,
            colab_account_hint=args.colab_account_hint,
        )
        print(json.dumps(rep, indent=2))
        return 0 if rep["all_ok"] else 1

    if args.cmd == "ideate":
        briefs = run_ideate(
            args.goal,
            harness=args.harness,
            backend=args.backend,
            num_ideas=args.n,
            max_wall_min=args.max_wall_min,
            wall_clock_sec=args.wall_clock_sec,
        )
        print(json.dumps(briefs, indent=2))
        return 0

    if args.cmd == "evaluate":
        plugin = load_harness(args.harness)
        eff_cosci_db = resolve_cosci_db_for_harness(plugin)
        if args.brief_json is not None:
            loaded = json.loads(args.brief_json.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                if not loaded:
                    raise SystemExit(
                        f"Brief JSON file contains an empty list: {args.brief_json}"
                    )
                brief = loaded[0]
            else:
                brief = loaded
            if not isinstance(brief, dict):
                raise SystemExit(
                    f"Brief JSON must contain an object or non-empty list of objects: {args.brief_json}"
                )
        else:
            norm_query = (
                args.query.strip()
                if isinstance(args.query, str) and args.query.strip()
                else None
            )
            cands: list[dict[str, Any]] = []
            if args.source in ("auto", "coscientist"):
                cands = export_from_coscientist(
                    cosci_db=eff_cosci_db,
                    query=norm_query,
                    limit=1,
                    only_untested=True,
                    harness=plugin,
                    backend=args.backend,
                )
            if not cands and args.source in ("auto", "awr"):
                if norm_query is not None:
                    cands = export_from_compact_memory(
                        norm_query,
                        limit=1,
                        harness=plugin,
                        backend=args.backend,
                        enforce_domain_keywords=False,
                    )
                else:
                    cands = list_untested_awr_candidates(
                        limit=1,
                        harness=plugin,
                        backend=args.backend,
                    )
                    if not cands:
                        cands = export_from_compact_memory(
                            plugin.default_query,
                            limit=1,
                            only_untested=True,
                            max_error_retries=DEFAULT_MAX_ERROR_RETRIES,
                            harness=plugin,
                            backend=args.backend,
                            enforce_domain_keywords=True,
                        )
            if not cands:
                raise SystemExit(f"No candidate briefs found for source={args.source!r}.")
            brief = cands[0]
        res = evaluate_brief_with_autoresearchclaw(
            brief,
            harness=plugin,
            backend=args.backend,
            max_iterations=args.max_iterations,
            epochs=args.epochs,
            train_eps=args.train_eps,
            val_eps=args.val_eps,
            min_free_vram_mb=args.min_free_vram_mb,
            dataset_root=args.dataset_root,
            allow_synthetic_dataset=args.allow_synthetic_dataset,
            colab_gpu=args.colab_gpu,
            colab_high_mem=args.colab_high_mem,
            colab_session=args.colab_session,
            colab_keep_alive=args.colab_keep_alive,
            colab_proxy_url=args.colab_proxy_url,
            colab_drive_root=args.colab_drive_root,
            colab_account_hint=args.colab_account_hint,
            model=args.model,
            verify_with_codex=args.verify_with_codex,
            cosci_db=eff_cosci_db,
            output_dir=args.output_dir,
        )
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "cycle":
        cycle_res = run_cycle(
            args.goal,
            harness=args.harness,
            backend=args.backend,
            rounds=args.rounds,
            ideas_per_round=args.ideas_per_round,
            evals_per_round=args.evals_per_round,
            max_wall_min=args.max_wall_min,
            wall_clock_sec=args.wall_clock_sec,
            max_iterations=args.max_iterations,
            epochs=args.epochs,
            train_eps=args.train_eps,
            val_eps=args.val_eps,
            min_free_vram_mb=args.min_free_vram_mb,
            dataset_root=args.dataset_root,
            allow_synthetic_dataset=args.allow_synthetic_dataset,
            colab_gpu=args.colab_gpu,
            colab_high_mem=args.colab_high_mem,
            colab_session=args.colab_session,
            colab_keep_alive=args.colab_keep_alive,
            colab_proxy_url=args.colab_proxy_url,
            colab_drive_root=args.colab_drive_root,
            colab_account_hint=args.colab_account_hint,
            model=args.model,
            verify_with_codex=args.verify_with_codex,
            stop_on_proceed=args.stop_on_proceed,
            reuse_untested=args.reuse_untested,
            fallback_awr=args.fallback_awr,
            cycle_output_dir=args.output_dir,
        )
        print(json.dumps(cycle_res, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
