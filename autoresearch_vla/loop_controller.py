#!/usr/bin/env python3
"""Closed-loop Embodied VLA controller: Co-Scientist (Mac agy) -> AutoResearchClaw (Mac agy acp + ssh3 robomme-policy) -> SQLite empirical memory."""

from __future__ import annotations

import argparse
import ast
import dataclasses
import datetime as dt
import json
import os
import pathlib
import re
import signal
import sqlite3
import subprocess
import sys
import uuid
from collections.abc import Callable
from typing import Any

try:
    from autoresearch_vla.bootstrap_external import verify_external_tree
    from autoresearch_vla.export_experiment_brief import (
        DEFAULT_COSCI_DB,
        export_from_compact_memory,
        export_from_coscientist,
        list_untested_awr_vla_candidates,
    )
    from autoresearch_vla.memory_index import (
        DEFAULT_COMPACT_DB,
        open_db,
        record_empirical_outcome,
    )
except ModuleNotFoundError:  # pragma: no cover - direct `python3 autoresearch_vla/loop_controller.py`
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from autoresearch_vla.bootstrap_external import verify_external_tree
    from autoresearch_vla.export_experiment_brief import (
        DEFAULT_COSCI_DB,
        export_from_compact_memory,
        export_from_coscientist,
        list_untested_awr_vla_candidates,
    )
    from autoresearch_vla.memory_index import (
        DEFAULT_COMPACT_DB,
        open_db,
        record_empirical_outcome,
    )

ROOT = pathlib.Path(__file__).resolve().parents[1]
COSCI_DIR = ROOT / "external" / "co-scientist"
RC_DIR = ROOT / "external" / "autoresearchclaw"
COSCI_CFG = ROOT / "autoresearch_vla" / "configs" / "co-scientist.vla.toml"
RC_CFG = ROOT / "autoresearch_vla" / "configs" / "researchclaw.ssh3.robomme.yaml"
BASELINE_CANDIDATE = ROOT / "autoresearch_vla" / "robomme_harness" / "editable_memory_module.py"
DEFAULT_GOAL = (
    "Design a lightweight causal episodic memory module (<4M params) over frozen pi0.5 "
    "SigLIP tokens and proprioceptive states for RoboMME manipulation tasks (VideoUnmask, "
    "ButtonUnmaskSwap, PickXtimes, PatternLock) under occlusion and demonstration recall."
)


def _ensure_rc_importable() -> None:
    rc_str = str(RC_DIR)
    if rc_str not in sys.path:
        sys.path.insert(0, rc_str)


def _extract_python_code(text: str) -> str:
    fence = re.search(r"```(?:python)?\s*\n(.+?)```", text, re.S | re.I)
    body = fence.group(1) if fence else text
    return body.strip() + "\n"


def _validate_candidate_ast(code: str) -> tuple[bool, str]:
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return False, f"SyntaxError: {exc}"
    classes = {node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)}
    if "CandidateMemoryPolicy" not in classes:
        return False, "Missing required `class CandidateMemoryPolicy(nn.Module)`"

    forbidden_modules = {"subprocess", "socket", "shutil", "urllib", "requests", "httpx", "ctypes"}
    forbidden_calls = {"eval", "exec", "open", "compile", "__import__", "system", "popen"}
    docstring_nodes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
            ):
                docstring_nodes.add(id(node.body[0].value))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".")[0]
                if root_mod in forbidden_modules:
                    return False, f"Forbidden import {alias.name!r} in editable_memory_module.py"
        elif isinstance(node, ast.ImportFrom):
            root_mod = (node.module or "").split(".")[0]
            if root_mod in forbidden_modules:
                return False, f"Forbidden import from {node.module!r} in editable_memory_module.py"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in forbidden_calls:
                return False, f"Forbidden call {node.func.id!r} in editable_memory_module.py"
            if isinstance(node.func, ast.Attribute) and node.func.attr in ("system", "popen", "rmtree", "unlink"):
                return False, f"Forbidden method call {node.func.attr!r} in editable_memory_module.py"
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstring_nodes:
            for path_tok in ("prepare_eval.py", "readonly_manifest.json", "/tmp/"):
                if path_tok in node.value:
                    return False, f"Forbidden path literal {path_tok!r} in editable_memory_module.py"
    return True, "ok"


def _build_remote_entry_script(
    run_tag: str,
    epochs: int,
    train_eps: int,
    val_eps: int,
    min_free_vram_mb: int = 8000,
) -> str:
    out_dir = f"/mnt/bigdata/qinning/autoresearch/runs/{run_tag}"
    return (
        "import pathlib\n"
        "import sys\n\n"
        "HARNESS_DIR = '/mnt/bigdata/qinning/autoresearch/robomme_harness'\n"
        "if HARNESS_DIR not in sys.path:\n"
        "    sys.path.insert(0, HARNESS_DIR)\n"
        "import prepare_eval\n\n\n"
        "def run_benchmark() -> int:\n"
        "    here = pathlib.Path(__file__).resolve().parent\n"
        "    cand = here / 'editable_memory_module.py'\n"
        "    return int(\n"
        "        prepare_eval.main(\n"
        "            [\n"
        "                '--mode',\n"
        "                'feature-proxy',\n"
        "                '--candidate',\n"
        "                str(cand),\n"
        f"                '--output-dir',\n                {out_dir!r},\n"
        f"                '--epochs',\n                {str(int(epochs))!r},\n"
        f"                '--train-eps-per-task',\n                {str(int(train_eps))!r},\n"
        f"                '--val-eps-per-task',\n                {str(int(val_eps))!r},\n"
        f"                '--min-free-vram-mb',\n                {str(int(min_free_vram_mb))!r},\n"
        "            ]\n"
        "        )\n"
        "    )\n\n\n"
        "if __name__ == '__main__':\n"
        "    raise SystemExit(run_benchmark())\n"
    )


_CODEX_ISSUE_RE = re.compile(r"(?m)^\s*(?:[-*]\s*)?(CRITICAL_ISSUE|ISSUE)\b", re.I)


def _parse_codex_audit_flags(audit_msg: str) -> tuple[bool, bool]:
    has_issue = False
    has_critical = False
    for match in _CODEX_ISSUE_RE.finditer(audit_msg or ""):
        has_issue = True
        if match.group(1).upper() == "CRITICAL_ISSUE":
            has_critical = True
    return has_issue, has_critical


def _optional_codex_audit(code: str, hypothesis_title: str) -> str:
    """Optional lightweight Codex static critique of synthesized PyTorch module."""
    prompt = (
        f"Audit this FP32 PyTorch `CandidateMemoryPolicy` implementing {hypothesis_title!r}. "
        "Inputs are finite FP32 `pooled_vis` `(B, T, 2048)`, finite FP32 `states` `(B, T, 8)`, and boolean `demo_mask` `(B, T)` (`dtype=torch.bool`) with `T >= 1` (up to `T=900`), output FP32 `(B, T, 20, 8)`. "
        "Check: (1) output shape `(B, T, 20, 8)` for `T >= 1`, (2) strict causality on finite inputs (`[:t]` invariant to `t' > t`), "
        "(3) no slow Python `for t in range(T)` per-step loops, (4) every tensor (including index tensors) created inside `forward()` "
        "specifies `device=pooled_vis.device`, fixed constant tensors in `__init__` use `self.register_buffer(...)`, and `forward()` avoids "
        "data-dependent `.item()` / `if demo_mask.any():` / `torch.nonzero(...)` calls in favor of branchless `torch.where(...)`, "
        "and (5) FP32 NaN/div-by-zero bugs. "
        "Do NOT flag hypothetical FP16/autocast or `T=0` edge cases. "
        "Reply in <= 4 bullet lines starting with `PASS:`, `ISSUE:`, or `CRITICAL_ISSUE:`:\n\n"
        f"```python\n{code}\n```"
    )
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
    except Exception as exc:
        return f"codex_audit_skipped: {exc}"


def update_coscientist_hypothesis_outcome(
    *,
    cosci_db: pathlib.Path = DEFAULT_COSCI_DB,
    item_id: str | None,
    run_id: str,
    hypothesis_title: str,
    eval_mode: str,
    decision: str,
    diagnosis: str,
    proxy_score: float | None = None,
    memory_gain_pct: float | None = None,
    artifact_dir: str = "",
) -> dict[str, Any]:
    """Write empirical outcome back into Co-Scientist's `hypotheses` state and `system_feedback`."""
    if not item_id or not str(item_id).startswith("cosci:"):
        return {"updated": False, "reason": "non_coscientist_item"}
    cosci_db = pathlib.Path(cosci_db)
    if not cosci_db.is_file():
        return {"updated": False, "reason": "coscientist_db_missing"}

    hyp_id = str(item_id).removeprefix("cosci:")
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    dec_upper = (decision or "").strip().upper()

    conn = sqlite3.connect(str(cosci_db), timeout=10.0)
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
        if dec_upper == "PROCEED":
            new_state = "pinned"
            fb_kind = "pin"
        elif dec_upper == "PIVOT":
            new_state = "rejected"
            fb_kind = "rejection"
        else:
            new_state = old_state
            fb_kind = "directive"

        score_str = f"{proxy_score:.6f}" if proxy_score is not None else "n/a"
        gain_str = f"{memory_gain_pct:+.2f}%" if memory_gain_pct is not None else "n/a"
        note_text = (
            f"[Empirical RoboMME {eval_mode} run={run_id}] decision={dec_upper}; "
            f"proxy_score={score_str}; memory_gain={gain_str}; diagnosis={diagnosis}"
        )[:1000]
        global_text = (
            f"Empirical {dec_upper} on hypothesis {hypothesis_title!r} ({hyp_id}): "
            f"proxy_score={score_str}, memory_gain={gain_str}. {diagnosis}"
        )[:1000]

        with conn:
            if new_state != old_state:
                conn.execute(
                    "UPDATE hypotheses SET state = ? WHERE id = ? AND session_id = ?",
                    (new_state, hyp_id, session_id),
                )
            # Keep `artifact_path` NULL in Co-Scientist's table because Co-Scientist
            # requires non-null `artifact_path` values to resolve inside `cfg.data_dir`.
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
    max_runs: int = 8,
) -> str:
    """Summarize recent empirical RoboMME runs into a compact <=2KB preference note for Co-Scientist."""
    db_path = pathlib.Path(db_path)
    if not db_path.is_file():
        return ""
    conn = open_db(db_path)
    try:
        rows = conn.execute(
            """
            SELECT hypothesis_title, proxy_score, memory_gain_pct,
                   stage15_decision, failure_diagnosis
            FROM empirical_runs
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (max(1, int(max_runs)),),
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        return ""

    lines = [
        "Empirical RoboMME 4-task feature-proxy outcomes from prior outer-loop iterations "
        "(build on PROCEED mechanisms and avoid repeating PIVOT failure modes):"
    ]
    for r in rows:
        dec = str(r["stage15_decision"] or "TESTED").upper()
        title = str(r["hypothesis_title"] or "Untitled")[:110]
        score = f"{r['proxy_score']:.5f}" if r["proxy_score"] is not None else "n/a"
        gain = f"{r['memory_gain_pct']:+.2f}%" if r["memory_gain_pct"] is not None else "n/a"
        diag = str(r["failure_diagnosis"] or "")[:160]
        lines.append(f"- [{dec}] {title} (proxy_score={score}, gain={gain}): {diag}")
    return "\n".join(lines)[:2000] + "\n"


def run_doctor() -> dict[str, Any]:
    report: dict[str, Any] = {}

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
    cp_cosci = subprocess.run(
        [str(cosci_bin), "--config", str(COSCI_CFG), "doctor"],
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    report["co_scientist_ok"] = cp_cosci.returncode == 0
    report["co_scientist_detail"] = (cp_cosci.stdout or cp_cosci.stderr).strip()[-400:]

    # 4. AutoResearchClaw config + ssh3 check
    _ensure_rc_importable()
    from researchclaw.config import RCConfig
    from researchclaw.experiment.ssh_sandbox import SshRemoteSandbox

    (ROOT / "tmp" / "rc_kb").mkdir(parents=True, exist_ok=True)
    rc_cfg = RCConfig.load(RC_CFG, project_root=ROOT, check_paths=False)
    ssh_ok, ssh_msg = SshRemoteSandbox.check_ssh_available(rc_cfg.experiment.ssh_remote)
    report["autoresearchclaw_config_ok"] = True
    report["ssh3_ok"] = ssh_ok
    report["ssh3_detail"] = ssh_msg

    # 5. ssh3 prepare_eval preflight
    cp_rem = subprocess.run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "ssh3",
            "~/envs/robomme-official/bin/python /mnt/bigdata/qinning/autoresearch/robomme_harness/prepare_eval.py --mode preflight --output-dir /mnt/bigdata/qinning/autoresearch/runs/doctor_preflight",
        ],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    report["ssh3_robomme_harness_ok"] = cp_rem.returncode == 0
    try:
        report["ssh3_robomme_harness"] = json.loads(cp_rem.stdout.strip())
    except Exception:
        report["ssh3_robomme_harness"] = (cp_rem.stdout or cp_rem.stderr)[-400:]

    report["all_ok"] = bool(
        report["compact_memory_exists"]
        and report["external_patches_ok"]
        and report["co_scientist_ok"]
        and report["autoresearchclaw_config_ok"]
        and report["ssh3_ok"]
        and report["ssh3_robomme_harness_ok"]
    )
    return report


def _list_cosci_sessions(cosci_db: pathlib.Path) -> list[str]:
    if not cosci_db.is_file():
        return []
    conn = sqlite3.connect(f"file:{cosci_db}?mode=ro", uri=True)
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


def run_ideate(
    goal: str,
    *,
    num_ideas: int = 3,
    max_wall_min: int = 12,
    wall_clock_sec: int | None = None,
    preferences_file: pathlib.Path | None = None,
    cosci_db: pathlib.Path = DEFAULT_COSCI_DB,
    compact_db: pathlib.Path = DEFAULT_COMPACT_DB,
    only_untested: bool = False,
) -> list[dict[str, Any]]:
    cosci_bin = COSCI_DIR / ".venv" / "bin" / "co-scientist"
    cosci_db = pathlib.Path(cosci_db)
    prior_sessions = set(_list_cosci_sessions(cosci_db))

    effective_wall_sec = (
        max(30, int(wall_clock_sec))
        if wall_clock_sec is not None
        else max(60, int(max_wall_min) * 60)
    )
    cmd = [
        str(cosci_bin),
        "--config",
        str(COSCI_CFG),
        "run",
        goal,
        "--n",
        str(num_ideas),
        "--wall-clock",
        str(effective_wall_sec),
    ]
    if preferences_file is not None and pathlib.Path(preferences_file).is_file():
        cmd.extend(["--preferences-file", str(preferences_file)])

    env = os.environ.copy()
    env["COSCI_PRIOR_IDEAS_DB"] = str(compact_db)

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
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=5)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                pass
        raise RuntimeError(
            f"co-scientist run timed out after {effective_wall_sec + 420}s"
        ) from exc
    if returncode != 0:
        raise RuntimeError(f"co-scientist run exited with code {returncode}")

    post_sessions = _list_cosci_sessions(cosci_db)
    new_session_id = next((sid for sid in post_sessions if sid not in prior_sessions), None)
    if new_session_id is not None:
        fresh = export_from_coscientist(
            cosci_db=cosci_db,
            session_id=new_session_id,
            limit=num_ideas,
            only_untested=only_untested,
            compact_db=compact_db,
        )
        if fresh:
            return fresh
    return export_from_coscientist(
        cosci_db=cosci_db,
        limit=num_ideas,
        only_untested=only_untested,
        compact_db=compact_db,
    )


def evaluate_brief_with_autoresearchclaw(
    brief: dict[str, Any],
    *,
    max_iterations: int = 2,
    epochs: int = 10,
    train_eps: int = 20,
    val_eps: int = 10,
    min_free_vram_mb: int = 8000,
    model: str = "gemini-4-neon-high",
    verify_with_codex: bool = False,
    db_path: pathlib.Path = DEFAULT_COMPACT_DB,
    cosci_db: pathlib.Path = DEFAULT_COSCI_DB,
) -> dict[str, Any]:
    """Synthesize `editable_memory_module.py` via Mac `agy acp`, run on `ssh3` via `SshRemoteSandbox`, refine, and log outcomes."""
    _ensure_rc_importable()
    from researchclaw.config import RCConfig
    from researchclaw.experiment.ssh_sandbox import SshRemoteSandbox
    from researchclaw.llm.acp_client import ACPClient

    rc_kb_dir = ROOT / "tmp" / "rc_kb"
    rc_acp_cwd = ROOT / "tmp" / "rc_acp_cwd"
    rc_kb_dir.mkdir(parents=True, exist_ok=True)
    rc_acp_cwd.mkdir(parents=True, exist_ok=True)
    rc_cfg = RCConfig.load(RC_CFG, project_root=ROOT, check_paths=False)

    run_id = f"vla-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    local_work = ROOT / "tmp" / "vla_runs" / run_id
    local_work.mkdir(parents=True, exist_ok=True)

    baseline_ref = BASELINE_CANDIDATE.read_text(encoding="utf-8")
    acp = ACPClient.from_rc_config(rc_cfg)
    if not pathlib.Path(acp.config.cwd).is_absolute():
        acp.config = dataclasses.replace(acp.config, cwd=str(rc_acp_cwd))

    best_metrics: dict[str, float] = {}
    best_code: str = ""
    history_notes: list[str] = []
    codex_notes: list[str] = []

    try:
        for iteration in range(1, max_iterations + 1):
            feedback_block = (
                "\n\n## Previous Iteration Diagnostics\n" + "\n".join(history_notes)
                if history_notes
                else ""
            )
            synth_prompt = (
                "Do NOT call any tools, file-write commands, or shell commands. "
                "Reply in plain text ONLY with a single ```python ... ``` code block "
                "containing the complete PyTorch module implementing the following "
                "Embodied VLA memory hypothesis for RoboMME:\n\n"
                f"Title: {brief.get('title')}\n"
                f"Hypothesis: {brief.get('statement')}\n"
                f"Mechanism: {brief.get('mechanism', '')[:1800]}\n"
                f"{feedback_block}\n\n"
                "Strict interface requirements:\n"
                "1. Define `class CandidateMemoryPolicy(nn.Module)` with `__init__(self, d_vis: int = 2048, d_state: int = 8, action_horizon: int = 20, action_dim: int = 8, d_model: int = 256)`.\n"
                "2. `forward(self, pooled_vis: torch.Tensor, states: torch.Tensor, demo_mask: torch.Tensor) -> torch.Tensor`:\n"
                "   - Inputs: `pooled_vis` shape `(B, T, 2048)` float32, `states` shape `(B, T, 8)` float32, `demo_mask` shape `(B, T)` bool.\n"
                "   - Output: predicted action chunks shape `(B, T, 20, 8)` float32.\n"
                "   - STRICT CAUSALITY: step `t` may only attend to or aggregate steps `<= t` (never leak `t' > t`!), and `model(x[:, :t])` must equal `model(x)[:, :t]`.\n"
                "   - VECTORIZED EXECUTION: episodes have `T = 300..900` steps; NEVER write Python `for t in range(seq_len):` per-timestep loops. Implement slot tracking, gating, counting, and pointer recall via parallel causal attention, causal `Conv1d`, `torch.cumsum`/`cummax`, or chunked tensor ops so `T=256` forward+backward runs in < 100 ms.\n"
                "   - DEVICE PLACEMENT & META SAFETY: `prepare_eval.py` verifies `cls().to('meta')` forward+backward with strict ATen dispatch; ALWAYS pass `device=pooled_vis.device` when creating ANY tensor (including index tensors like `torch.arange`) inside `forward()`, register fixed constant tensors in `__init__` via `self.register_buffer(...)`, and NEVER use data-dependent Python branching (`if demo_mask.any():`, `.item()`, `torch.nonzero`) inside `forward()` (use branchless `torch.where(...)` instead).\n"
                "   - Keep parameter count <= 4M and avoid subprocess, file I/O, or external imports beyond `math`, `torch`, `torch.nn`, `torch.nn.functional`.\n"
                "3. Return ONLY valid Python source code inside a single ```python ... ``` block in your message text.\n\n"
                f"Reference baseline implementation:\n```python\n{baseline_ref}\n```"
            )
            print(
                f"[loop_controller] {run_id} iter {iteration}/{max_iterations}: "
                f"synthesizing module for {brief.get('item_id')} ({model})...",
                file=sys.stderr,
                flush=True,
            )
            try:
                llm_resp = acp.chat(
                    [{"role": "user", "content": synth_prompt}],
                    model=model,
                    strip_thinking=True,
                )
            except Exception as exc:
                print(
                    f"[loop_controller] iter {iteration} LLM synthesis failed: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                history_notes.append(f"Iteration {iteration} LLM synthesis error: {exc}")
                continue
            cand_code = _extract_python_code(llm_resp.content)
            ast_ok, ast_msg = _validate_candidate_ast(cand_code)
            if not ast_ok:
                print(
                    f"[loop_controller] iter {iteration} AST check failed: {ast_msg}",
                    file=sys.stderr,
                    flush=True,
                )
                history_notes.append(f"Iteration {iteration} failed AST validation: {ast_msg}")
                continue

            if verify_with_codex:
                print(
                    f"[loop_controller] iter {iteration}: running Codex static audit...",
                    file=sys.stderr,
                    flush=True,
                )
                audit_msg = _optional_codex_audit(cand_code, str(brief.get("title", "")))
                codex_notes.append(audit_msg)
                has_issue, has_critical = _parse_codex_audit_flags(audit_msg)
                if has_issue:
                    history_notes.append(
                        f"Iteration {iteration} Codex static audit flagged:\n{audit_msg}"
                    )
                if has_critical and iteration < max_iterations:
                    print(
                        f"[loop_controller] iter {iteration}: Codex flagged CRITICAL_ISSUE; refining before ssh3 run.",
                        file=sys.stderr,
                        flush=True,
                    )
                    continue

            iter_proj = local_work / f"iter_{iteration}"
            iter_proj.mkdir(parents=True, exist_ok=True)
            (iter_proj / "editable_memory_module.py").write_text(cand_code, encoding="utf-8")
            (iter_proj / "main.py").write_text(
                _build_remote_entry_script(
                    f"{run_id}_iter{iteration}",
                    epochs,
                    train_eps,
                    val_eps,
                    min_free_vram_mb=min_free_vram_mb,
                ),
                encoding="utf-8",
            )

            print(
                f"[loop_controller] iter {iteration}: executing feature-proxy on ssh3...",
                file=sys.stderr,
                flush=True,
            )

            sandbox = SshRemoteSandbox(rc_cfg.experiment.ssh_remote, local_work / "staging")
            sb_res = sandbox.run_project(
                iter_proj,
                entry_point="main.py",
                timeout_sec=rc_cfg.experiment.ssh_remote.timeout_sec,
            )
            (iter_proj / "sandbox_result.json").write_text(
                json.dumps(
                    {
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

            if sb_res.returncode != 0 or "proposed_memory/proxy_score" not in sb_res.metrics:
                err_snip = (sb_res.stderr or sb_res.stdout)[-500:]
                history_notes.append(
                    f"Iteration {iteration} remote execution failed (rc={sb_res.returncode}): {err_snip}"
                )
                continue

            cur_score = sb_res.metrics["proposed_memory/proxy_score"]
            unif_score = sb_res.metrics.get("baseline_uniform_memory/proxy_score", 0.0)
            nomem_iter_score = sb_res.metrics.get("baseline_no_memory/proxy_score", 0.0)
            gain_pct = sb_res.metrics.get("proposed_memory/memory_gain_pct", 0.0)
            history_notes.append(
                f"Iteration {iteration} succeeded: proposed proxy_score={cur_score:.6f}, "
                f"uniform_baseline={unif_score:.6f}, no_memory_baseline={nomem_iter_score:.6f}, "
                f"memory_gain_pct={gain_pct:.2f}%"
            )
            if not best_metrics or cur_score > best_metrics.get("proposed_memory/proxy_score", -1.0):
                best_metrics = dict(sb_res.metrics)
                best_code = cand_code

            if cur_score > max(unif_score, nomem_iter_score) + 0.0005:
                break
    finally:
        acp.close()

    title_str = str(brief.get("title", "Untitled VLA Memory Hypothesis"))
    if not best_metrics:
        decision = "PIVOT"
        diagnosis = "; ".join(history_notes[-2:]) or "No valid candidate completed evaluation"
        rec = record_empirical_outcome(
            run_id=run_id,
            item_id=brief.get("item_id"),
            hypothesis_title=title_str,
            hypothesis_summary=str(brief.get("statement", "")),
            revised_markdown=str(brief.get("mechanism", "")),
            source_framework=str(brief.get("source", "autoresearchclaw")),
            target_repo="ssh3:/home/qinning/code/robomme-policy",
            eval_mode="feature-proxy",
            stage15_decision=decision,
            failure_diagnosis=diagnosis,
            artifact_dir=str(local_work),
            db_path=db_path,
        )
        cosci_wb = update_coscientist_hypothesis_outcome(
            cosci_db=cosci_db,
            item_id=brief.get("item_id"),
            run_id=run_id,
            hypothesis_title=title_str,
            eval_mode="feature-proxy",
            decision=decision,
            diagnosis=diagnosis,
            artifact_dir=str(local_work),
        )
        fail_summary = {
            "run_id": run_id,
            "hypothesis_title": brief.get("title"),
            "item_id": brief.get("item_id"),
            "decision": decision,
            "diagnosis": diagnosis,
            "artifact_dir": str(local_work),
            "codex_audit": codex_notes,
            "memory_writeback": rec,
            "coscientist_writeback": cosci_wb,
        }
        (local_work / "closed_loop_summary.json").write_text(
            json.dumps(fail_summary, indent=2) + "\n", encoding="utf-8"
        )
        return fail_summary

    prop_score = best_metrics.get("proposed_memory/proxy_score", 0.0)
    unif_score = best_metrics.get("baseline_uniform_memory/proxy_score", 0.0)
    nomem_score = best_metrics.get("baseline_no_memory/proxy_score", 0.0)
    gain_pct = best_metrics.get("proposed_memory/memory_gain_pct", 0.0)
    mse_val = best_metrics.get("proposed_memory/val_action_mse")
    infer_ms = best_metrics.get("proposed_memory/infer_ms")
    peak_vram = best_metrics.get("peak_vram_mb")

    if prop_score > unif_score and prop_score > nomem_score:
        decision = "PROCEED"
        diagnosis = (
            f"Beat both baselines on RoboMME 4-task proxy: proposed={prop_score:.6f} > "
            f"uniform={unif_score:.6f} > no_memory={nomem_score:.6f} (gain={gain_pct:+.2f}%)"
        )
    elif prop_score > nomem_score:
        decision = "REFINE"
        diagnosis = (
            f"Beat no_memory ({nomem_score:.6f}) with gain={gain_pct:+.2f}%, "
            f"but trailed uniform_memory ({prop_score:.6f} vs {unif_score:.6f})"
        )
    else:
        decision = "PIVOT"
        diagnosis = (
            f"Underperformed no_memory baseline ({prop_score:.6f} <= {nomem_score:.6f})"
        )

    best_file = local_work / "best_editable_memory_module.py"
    best_file.write_text(best_code, encoding="utf-8")

    rec = record_empirical_outcome(
        run_id=run_id,
        item_id=brief.get("item_id"),
        hypothesis_title=title_str,
        hypothesis_summary=str(brief.get("statement", "")),
        revised_markdown=str(brief.get("mechanism", "")),
        source_framework=str(brief.get("source", "autoresearchclaw")),
        target_repo="ssh3:/home/qinning/code/robomme-policy",
        eval_mode="feature-proxy",
        proxy_score=prop_score,
        memory_gain_pct=gain_pct,
        val_action_mse=mse_val,
        infer_ms=infer_ms,
        peak_vram_mb=peak_vram,
        stage15_decision=decision,
        failure_diagnosis=diagnosis,
        artifact_dir=str(local_work),
        metrics=best_metrics,
        db_path=db_path,
    )
    cosci_wb = update_coscientist_hypothesis_outcome(
        cosci_db=cosci_db,
        item_id=brief.get("item_id"),
        run_id=run_id,
        hypothesis_title=title_str,
        eval_mode="feature-proxy",
        decision=decision,
        diagnosis=diagnosis,
        proxy_score=prop_score,
        memory_gain_pct=gain_pct,
        artifact_dir=str(local_work),
    )
    summary = {
        "run_id": run_id,
        "hypothesis_title": brief.get("title"),
        "item_id": brief.get("item_id"),
        "decision": decision,
        "diagnosis": diagnosis,
        "proposed_proxy_score": prop_score,
        "uniform_baseline_proxy_score": unif_score,
        "no_memory_baseline_proxy_score": nomem_score,
        "memory_gain_pct": gain_pct,
        "val_action_mse": mse_val,
        "infer_ms": infer_ms,
        "peak_vram_mb": peak_vram,
        "artifact_dir": str(local_work),
        "codex_audit": codex_notes,
        "memory_writeback": rec,
        "coscientist_writeback": cosci_wb,
    }
    (local_work / "closed_loop_summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    return summary


def run_cycle(
    goal: str = DEFAULT_GOAL,
    *,
    rounds: int = 1,
    ideas_per_round: int = 2,
    evals_per_round: int = 1,
    max_wall_min: int = 10,
    wall_clock_sec: int | None = None,
    max_iterations: int = 2,
    epochs: int = 10,
    train_eps: int = 20,
    val_eps: int = 10,
    min_free_vram_mb: int = 8000,
    model: str = "gemini-4-neon-high",
    verify_with_codex: bool = False,
    stop_on_proceed: bool = False,
    reuse_untested: bool = False,
    fallback_awr: bool = True,
    db_path: pathlib.Path = DEFAULT_COMPACT_DB,
    cosci_db: pathlib.Path = DEFAULT_COSCI_DB,
    cycle_output_dir: pathlib.Path | None = None,
    ideate_fn: Callable[..., list[dict[str, Any]]] = run_ideate,
    eval_fn: Callable[..., dict[str, Any]] = evaluate_brief_with_autoresearchclaw,
) -> dict[str, Any]:
    """Run closed-loop outer rounds of Co-Scientist ideation -> untested selection -> AutoResearchClaw ssh3 evaluation -> memory & Co-Scientist writeback."""
    rounds = max(1, int(rounds))
    ideas_per_round = max(1, int(ideas_per_round))
    evals_per_round = max(1, int(evals_per_round))

    cycle_id = f"cycle-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    work_dir = pathlib.Path(cycle_output_dir) if cycle_output_dir is not None else (ROOT / "tmp" / "vla_cycles" / cycle_id)
    work_dir.mkdir(parents=True, exist_ok=True)

    evaluated_ids: set[str] = set()
    round_reports: list[dict[str, Any]] = []
    counts = {"PROCEED": 0, "REFINE": 0, "PIVOT": 0}
    best_run: dict[str, Any] | None = None

    for round_idx in range(1, rounds + 1):
        print(
            f"[loop_controller] {cycle_id} outer round {round_idx}/{rounds}: preparing ideation...",
            file=sys.stderr,
            flush=True,
        )
        prefs_text = _build_empirical_preferences_text(db_path=db_path)
        prefs_file: pathlib.Path | None = None
        if prefs_text:
            prefs_file = work_dir / f"round_{round_idx}_empirical_preferences.txt"
            prefs_file.write_text(prefs_text, encoding="utf-8")

        pre_existing_untested = (
            [
                b
                for b in export_from_coscientist(
                    cosci_db=cosci_db,
                    limit=evals_per_round + len(evaluated_ids),
                    only_untested=True,
                    compact_db=db_path,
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
                goal,
                num_ideas=ideas_per_round,
                max_wall_min=max_wall_min,
                wall_clock_sec=wall_clock_sec,
                preferences_file=prefs_file,
                cosci_db=cosci_db,
                compact_db=db_path,
                only_untested=True,
            )

        # Prioritize freshly ideated briefs from this round (which incorporate prior empirical
        # feedback), then backfill any remaining eval slots from older untested Co-Scientist
        # sessions and optionally AwR candidates.
        candidates: list[dict[str, Any]] = []
        known_cand_ids: set[str] = set()
        seed_sources = (
            pre_existing_untested
            if ideate_skipped
            else [
                *ideated_briefs,
                *export_from_coscientist(
                    cosci_db=cosci_db,
                    limit=evals_per_round + len(evaluated_ids) + 4,
                    only_untested=True,
                    compact_db=db_path,
                ),
            ]
        )
        for b in seed_sources:
            bid = str(b.get("item_id") or "")
            if bid and bid not in evaluated_ids and bid not in known_cand_ids:
                candidates.append(b)
                known_cand_ids.add(bid)

        if len(candidates) < evals_per_round and fallback_awr:
            for awr_b in list_untested_awr_vla_candidates(
                db_path=db_path,
                limit=evals_per_round + len(evaluated_ids) + 4,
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

        for brief in selected:
            bid = str(brief.get("item_id") or "")
            if bid:
                evaluated_ids.add(bid)
            res = eval_fn(
                brief,
                max_iterations=max_iterations,
                epochs=epochs,
                train_eps=train_eps,
                val_eps=val_eps,
                min_free_vram_mb=min_free_vram_mb,
                model=model,
                verify_with_codex=verify_with_codex,
                db_path=db_path,
                cosci_db=cosci_db,
            )
            eval_results.append(res)
            dec = str(res.get("decision") or "PIVOT").upper()
            counts[dec] = counts.get(dec, 0) + 1
            cur_score = res.get("proposed_proxy_score")
            if isinstance(cur_score, (int, float)) and (
                best_run is None
                or float(cur_score) > float(best_run.get("proposed_proxy_score", -1.0))
            ):
                best_run = res
            if stop_on_proceed and dec == "PROCEED":
                stopped_early = True
                break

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
                    "goal": goal,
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
        "goal": goal,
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


def main(argv: list[str] | None = None) -> int:
    try:
        import yaml as _unused_yaml  # noqa: F401
    except ImportError:
        rc_py = RC_DIR / ".venv" / "bin" / "python"
        if rc_py.is_file() and pathlib.Path(sys.executable).resolve() != rc_py.resolve():
            existing_pp = os.environ.get("PYTHONPATH", "")
            os.environ["PYTHONPATH"] = (
                f"{ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(ROOT)
            )
            os.execv(
                str(rc_py),
                [
                    str(rc_py),
                    "-m",
                    "autoresearch_vla.loop_controller",
                    *(argv if argv is not None else sys.argv[1:]),
                ],
            )
    parser = argparse.ArgumentParser(description="Closed-loop Embodied VLA Autoresearch Controller.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("doctor", help="Verify Mac agy, Co-Scientist, AutoResearchClaw, external patches, and ssh3 harness.")

    p_ideate = sub.add_parser("ideate", help="Run Co-Scientist tournament ideation via local Mac agy_cli.")
    p_ideate.add_argument("--goal", type=str, default=DEFAULT_GOAL)
    p_ideate.add_argument("--n", type=int, default=2)
    p_ideate.add_argument("--max-wall-min", type=int, default=10)
    p_ideate.add_argument("--wall-clock-sec", type=int, default=None)

    p_eval = sub.add_parser("evaluate", help="Synthesize & evaluate one VLA memory hypothesis on ssh3.")
    p_eval.add_argument("--brief-json", type=pathlib.Path, default=None)
    p_eval.add_argument("--source", choices=("auto", "coscientist", "awr"), default="auto")
    p_eval.add_argument("--query", type=str, default="episodic keyframe memory gating VLA occlusion")
    p_eval.add_argument("--max-iterations", type=int, default=1)
    p_eval.add_argument("--epochs", type=int, default=10)
    p_eval.add_argument("--train-eps", type=int, default=20)
    p_eval.add_argument("--val-eps", type=int, default=10)
    p_eval.add_argument("--min-free-vram-mb", type=int, default=8000)
    p_eval.add_argument("--model", type=str, default="gemini-4-neon-high")
    p_eval.add_argument("--verify-with-codex", action="store_true")

    p_cycle = sub.add_parser(
        "cycle",
        help="Run end-to-end outer rounds: Co-Scientist ideate -> untested selection -> AutoResearchClaw ssh3 eval -> memory & Co-Scientist writeback.",
    )
    p_cycle.add_argument("--goal", type=str, default=DEFAULT_GOAL)
    p_cycle.add_argument("--rounds", type=int, default=1)
    p_cycle.add_argument("--n", "--ideas-per-round", dest="ideas_per_round", type=int, default=2)
    p_cycle.add_argument("--evals-per-round", type=int, default=1)
    p_cycle.add_argument("--max-wall-min", type=int, default=10)
    p_cycle.add_argument("--wall-clock-sec", type=int, default=None)
    p_cycle.add_argument("--max-iterations", type=int, default=2)
    p_cycle.add_argument("--epochs", type=int, default=10)
    p_cycle.add_argument("--train-eps", type=int, default=20)
    p_cycle.add_argument("--val-eps", type=int, default=10)
    p_cycle.add_argument("--min-free-vram-mb", type=int, default=8000)
    p_cycle.add_argument("--model", type=str, default="gemini-4-neon-high")
    p_cycle.add_argument("--verify-with-codex", action="store_true")
    p_cycle.add_argument("--stop-on-proceed", action="store_true")
    p_cycle.add_argument("--reuse-untested", action="store_true")
    p_cycle.add_argument("--no-fallback-awr", dest="fallback_awr", action="store_false")
    p_cycle.add_argument("--output-dir", type=pathlib.Path, default=None)

    args = parser.parse_args(argv)
    if args.cmd == "doctor":
        rep = run_doctor()
        print(json.dumps(rep, indent=2))
        return 0 if rep["all_ok"] else 1

    if args.cmd == "ideate":
        briefs = run_ideate(
            args.goal,
            num_ideas=args.n,
            max_wall_min=args.max_wall_min,
            wall_clock_sec=args.wall_clock_sec,
        )
        print(json.dumps(briefs, indent=2))
        return 0

    if args.cmd == "evaluate":
        if args.brief_json is not None:
            loaded = json.loads(args.brief_json.read_text(encoding="utf-8"))
            brief = loaded[0] if isinstance(loaded, list) else loaded
        else:
            cands: list[dict[str, Any]] = []
            if args.source in ("auto", "coscientist"):
                cands = export_from_coscientist(limit=1, only_untested=True)
            if not cands and args.source in ("auto", "awr"):
                cands = list_untested_awr_vla_candidates(limit=1)
                if not cands:
                    cands = export_from_compact_memory(args.query, limit=1)
            if not cands:
                raise SystemExit(f"No candidate briefs found for source={args.source!r}.")
            brief = cands[0]
        res = evaluate_brief_with_autoresearchclaw(
            brief,
            max_iterations=args.max_iterations,
            epochs=args.epochs,
            train_eps=args.train_eps,
            val_eps=args.val_eps,
            min_free_vram_mb=args.min_free_vram_mb,
            model=args.model,
            verify_with_codex=args.verify_with_codex,
        )
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "cycle":
        cycle_res = run_cycle(
            args.goal,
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
