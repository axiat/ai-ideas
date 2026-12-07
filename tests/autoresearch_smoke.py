#!/usr/bin/env python3
"""Unit, regression, and end-to-end tests for domain-general `autoresearch`, pluggable harnesses, Google Colab (`colab_cli` / `colab_drive`) execution, meta-device invariants, and external patch reproducibility."""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from typing import Any

try:
    from autoresearch.bootstrap_external import (
        apply_external_patches,
        verify_external_tree,
    )
    from autoresearch.colab_bridge import (
        discover_local_google_drives,
        write_colab_drive_worker,
    )
    from autoresearch.export_experiment_brief import (
        export_from_compact_memory,
        export_from_coscientist,
        list_untested_awr_candidates,
    )
    from autoresearch.harnesses import load_harness, normalize_backend
    from autoresearch.harnesses.robomme import prepare_eval
    from autoresearch.harnesses.robomme.plugin import (
        build_remote_entry_script,
        validate_robomme_candidate_ast,
    )
    from autoresearch.loop_controller import (
        _parse_codex_audit_flags,
        run_cycle,
        update_coscientist_hypothesis_outcome,
    )
    from autoresearch.memory_index import (
        build_compact_index,
        open_db,
        record_empirical_outcome,
        search_memory,
    )
except ModuleNotFoundError:  # pragma: no cover - direct `python3 tests/autoresearch_smoke.py`
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from autoresearch.bootstrap_external import (
        apply_external_patches,
        verify_external_tree,
    )
    from autoresearch.colab_bridge import (
        discover_local_google_drives,
        write_colab_drive_worker,
    )
    from autoresearch.export_experiment_brief import (
        export_from_compact_memory,
        export_from_coscientist,
        list_untested_awr_candidates,
    )
    from autoresearch.harnesses import load_harness, normalize_backend
    from autoresearch.harnesses.robomme import prepare_eval
    from autoresearch.harnesses.robomme.plugin import (
        build_remote_entry_script,
        validate_robomme_candidate_ast,
    )
    from autoresearch.loop_controller import (
        _parse_codex_audit_flags,
        run_cycle,
        update_coscientist_hypothesis_outcome,
    )
    from autoresearch.memory_index import (
        build_compact_index,
        open_db,
        record_empirical_outcome,
        search_memory,
    )

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _mp_open_db_barrier_worker(
    db_str: str,
    barrier: Any,
    result_queue: Any,
) -> None:
    try:
        barrier.wait(timeout=20.0)
        conn = open_db(pathlib.Path(db_str))
        try:
            jm = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            uv = int(conn.execute("PRAGMA user_version").fetchone()[0])
            result_queue.put(("ok", jm, uv))
        finally:
            conn.close()
    except BaseException as exc:  # noqa: BLE001
        result_queue.put(("err", type(exc).__name__, str(exc)))


class AutoresearchSmoke(unittest.TestCase):
    def test_compact_memory_build_search_and_domain_general_writeback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            ledger = root / "ledger.tsv"
            ledger.write_text(
                "date\tsource\ttheme\tidea\tverdict\treason\toverlap\tcategory\n"
                "2026-09-20\thunt\tVLA - Architecture\t"
                "Episodic keyframe gating for occluded manipulation in GR00T VLA\t"
                "accept-w-rev\tNeeds stronger uniform pooling baseline\tlow\tdesign-fixable\n"
                "2026-09-21\thunt\tOptimization - Algorithms\t"
                "Muon spectral norm preconditioning for transformer blocks\t"
                "accept-w-rev\tNeeds wall-clock comparison\tlow\tdesign-fixable\n",
                encoding="utf-8",
            )
            awr_dir = root / "awr"
            awr_dir.mkdir()
            (awr_dir / "r000002.md").write_text(
                "# AwR Result r000002\n"
                "Status: ready\n"
                "Original Idea: Episodic keyframe gating for occluded manipulation in GR00T VLA\n\n"
                "## Revised Idea\n"
                "Use surprise-gated causal episodic slots over frozen SigLIP tokens.\n",
                encoding="utf-8",
            )
            (awr_dir / "r000003.md").write_text(
                "# AwR Result r000003\n"
                "Status: ready\n"
                "Original Idea: Muon spectral norm preconditioning for transformer blocks\n\n"
                "## Revised Idea\n"
                "Newton-Schulz 5-step orthogonalized momentum with adaptive layerwise trust ratio.\n",
                encoding="utf-8",
            )
            # Standalone orphan AwR item with custom non-VLA Theme header
            (awr_dir / "r000099.md").write_text(
                "# AwR Result r000099\n"
                "Status: ready\n"
                "Theme: Compiler Systems\n"
                "Original Idea: Polyhedral tile fusion for sparse kernels\n\n"
                "## Revised Idea\n"
                "Fuse gather-scatter tiles in shared SRAM.\n",
                encoding="utf-8",
            )

            db = root / "compact.sqlite3"
            stats = build_compact_index(db_path=db, ledger_path=ledger, awr_dir=awr_dir)
            self.assertEqual(stats["ledger_indexed"], 2)
            self.assertEqual(stats["awr_ready_total"], 3)

            # Domain-filtered AwR lookup (`robomme` sees only VLA candidate)
            vla_cands = list_untested_awr_candidates(db_path=db, limit=5, harness="robomme")
            self.assertEqual([c["item_id"] for c in vla_cands], ["ledger:r000002"])

            # Unconstrained `theme_keywords=()` sees all 3 untested AwR candidates across domains
            all_cands = list_untested_awr_candidates(
                db_path=db, limit=10, harness="robomme", theme_keywords=()
            )
            self.assertEqual(len(all_cands), 3)

            # Record a non-VLA empirical run and ensure zero VLA/ssh3 hardcoding leaks in
            rec_opt = record_empirical_outcome(
                run_id="opt-colab-001",
                item_id=None,
                theme="Optimization - Algorithms",
                domain="nano_lm",
                backend="colab_cli",
                primary_metric_key="val_bpb",
                primary_metric_value=0.982,
                hypothesis_title="Spectral Trust-Ratio Muon",
                source_framework="co-scientist",
                target_repo="colab_cli:nano-lm",
                eval_mode="train-5min",
                stage15_decision="PROCEED",
                db_path=db,
            )
            self.assertTrue(rec_opt["ok"])
            opt_hits = search_memory("Spectral Trust-Ratio Muon", db_path=db, top_k=2)
            self.assertEqual(opt_hits[0]["theme"], "Optimization - Algorithms")
            self.assertNotIn("VLA", opt_hits[0]["reason"])
            self.assertNotIn("ssh3", opt_hits[0]["reason"])
            self.assertEqual(opt_hits[0]["empirical_runs"][0]["primary_metric_key"], "val_bpb")
            self.assertAlmostEqual(
                opt_hits[0]["empirical_runs"][0]["primary_metric_value"], 0.982
            )

            # Record RoboMME VLA empirical run on ledger:r000002
            rec_vla = record_empirical_outcome(
                run_id="run-001",
                item_id="ledger:r000002",
                theme="VLA - Architecture",
                domain="robomme",
                backend="ssh3",
                primary_metric_key="proxy_score",
                primary_metric_value=0.931,
                hypothesis_title="Episodic keyframe gating",
                source_framework="autoresearchclaw",
                target_repo="ssh3:/home/qinning/code/robomme-policy",
                eval_mode="feature-proxy",
                proxy_score=0.931,
                memory_gain_pct=26.4,
                val_action_mse=0.074,
                infer_ms=0.95,
                peak_vram_mb=525.0,
                stage15_decision="PROCEED",
                failure_diagnosis="Beat uniform baseline across seeds",
                db_path=db,
            )
            self.assertTrue(rec_vla["ok"])
            self.assertEqual(
                list_untested_awr_candidates(db_path=db, limit=5, harness="robomme"), []
            )

            briefs = export_from_compact_memory(
                "episodic keyframe gating",
                db_path=db,
                only_awr_ready=True,
                limit=1,
                harness="robomme",
                backend="colab",
            )
            self.assertEqual(len(briefs), 1)
            self.assertIn("surprise-gated", briefs[0]["mechanism"])
            self.assertTrue(briefs[0]["target_harness"].startswith("colab_cli:"))

    def test_legacy_sqlite_schema_migration_preserves_existing_empirical_runs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = pathlib.Path(td) / "legacy_compact.sqlite3"
            raw_conn = sqlite3.connect(str(db))
            # Create pre-refactor schema WITHOUT domain/backend/primary_metric_* columns
            raw_conn.executescript(
                """
                CREATE TABLE empirical_runs (
                    run_id TEXT PRIMARY KEY,
                    item_id TEXT,
                    hypothesis_title TEXT NOT NULL,
                    source_framework TEXT NOT NULL,
                    target_repo TEXT NOT NULL,
                    eval_mode TEXT NOT NULL,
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
                INSERT INTO empirical_runs VALUES (
                    'legacy-run-1', 'cosci:h1', 'Legacy Hypothesis', 'co-scientist',
                    'ssh3:/repo', 'feature-proxy', 0.912, 18.5, 0.09, 1.1, 480.0,
                    'PROCEED', 'Legacy pass', '', '{}', '2026-12-04T00:00:00Z'
                );
                """
            )
            raw_conn.close()

            migrated = open_db(db)
            cols = {
                str(r["name"])
                for r in migrated.execute("PRAGMA table_info(empirical_runs)")
            }
            row = migrated.execute(
                "SELECT run_id, proxy_score, domain, primary_metric_key FROM empirical_runs"
            ).fetchone()
            migrated.close()
            self.assertTrue(
                {"domain", "backend", "primary_metric_key", "primary_metric_value"}.issubset(cols)
            )
            self.assertEqual(row["run_id"], "legacy-run-1")
            self.assertAlmostEqual(row["proxy_score"], 0.912)

    def test_custom_non_vla_harness_plugin_cycle_and_minimization_metric(self) -> None:
        schema_sql = (
            ROOT / "external" / "co-scientist" / "co_scientist" / "storage" / "schema.sql"
        ).read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            plugin_dir = root / "toy_lm_harness"
            plugin_dir.mkdir()
            (plugin_dir / "editable_opt.py").write_text("LR = 1e-3\n", encoding="utf-8")
            (plugin_dir / "co-sci.toml").write_text(
                f'[storage]\ndata_dir = "{(root / "cosci_data").as_posix()}"\n',
                encoding="utf-8",
            )
            (plugin_dir / "plugin.py").write_text(
                """
import pathlib
from autoresearch.harnesses.base import HarnessPlugin, IterationVerdict, OutcomeVerdict

HERE = pathlib.Path(__file__).resolve().parent

class ToyLmPlugin(HarnessPlugin):
    name = "toy_lm"
    default_theme = "Language Modeling"
    default_goal = "Minimize validation bits-per-byte on toy byte sequences."
    default_query = "adaptive learning rate schedule byte transformer"
    awr_theme_keywords = ("Language Modeling",)
    editable_filename = "editable_opt.py"
    primary_metric = "val_bpb"
    metric_direction = "minimize"
    eval_mode = "bpb-eval"

    def baseline_candidate_path(self) -> pathlib.Path:
        return HERE / "editable_opt.py"

    def coscientist_config_path(self) -> pathlib.Path:
        return HERE / "co-sci.toml"

    def researchclaw_config_path(self, backend: str = "colab_cli") -> pathlib.Path:
        return HERE / "rc.yaml"

    def target_harness_label(self, backend: str = "colab_cli") -> str:
        return f"{backend}:toy_lm/eval.py"

    def target_repo_label(self, backend: str = "colab_cli") -> str:
        return f"{backend}:toy_lm"

    def build_synthesis_prompt(self, brief, baseline_code, feedback_block) -> str:
        return f"Synthesize {brief['title']}"

    def validate_candidate_code(self, code: str):
        return ("LR" in code), "ok"

    def stage_iteration_project(self, iter_dir, *, candidate_code, run_tag, backend, eval_options):
        iter_dir.mkdir(parents=True, exist_ok=True)
        (iter_dir / "editable_opt.py").write_text(candidate_code, encoding="utf-8")
        (iter_dir / "main.py").write_text("print('val_bpb: 0.95')\\n", encoding="utf-8")
        return {"entry_point": "main.py"}

    def is_better_score(self, candidate: float, incumbent: float) -> bool:
        return candidate < incumbent  # minimization!

    def score_iteration(self, iteration: int, metrics: dict[str, float]) -> IterationVerdict:
        bpb = float(metrics["val_bpb"])
        return IterationVerdict(ok=True, primary_score=bpb, early_stop=(bpb < 1.0), history_note=f"bpb={bpb}")

    def decide_outcome(self, best_metrics: dict[str, float]) -> OutcomeVerdict:
        bpb = float(best_metrics["val_bpb"])
        dec = "PROCEED" if bpb < 1.0 else "PIVOT"
        return OutcomeVerdict(decision=dec, diagnosis=f"val_bpb={bpb:.4f}", primary_score=bpb)

def get_harness():
    return ToyLmPlugin()
""",
                encoding="utf-8",
            )

            plugin = load_harness(str(plugin_dir))
            self.assertEqual(plugin.name, "toy_lm")
            self.assertEqual(plugin.metric_direction, "minimize")

            cosci_data = root / "cosci_data"
            cosci_data.mkdir(parents=True)
            cosci_db = cosci_data / "co_scientist.db"
            compact_db = root / "compact.sqlite3"
            conn = sqlite3.connect(str(cosci_db))
            conn.executescript(schema_sql)
            conn.close()

            call_idx = {"n": 0}
            observed_prefs: list[str] = []

            def fake_ideate(
                goal: str,
                *,
                harness: Any,
                backend: str,
                num_ideas: int = 1,
                preferences_file: pathlib.Path | None = None,
                cosci_db: pathlib.Path = cosci_db,
                compact_db: pathlib.Path = compact_db,
                only_untested: bool = True,
                **_kw: Any,
            ) -> list[dict[str, Any]]:
                call_idx["n"] += 1
                k = call_idx["n"]
                observed_prefs.append(
                    preferences_file.read_text(encoding="utf-8")
                    if preferences_file is not None and preferences_file.is_file()
                    else ""
                )
                iconn = sqlite3.connect(str(cosci_db))
                with iconn:
                    iconn.execute(
                        """
                        INSERT INTO sessions VALUES (
                            ?, '2026-12-05T00:00:00Z', '2026-12-05T00:01:00Z',
                            'done', ?, '{}', '{}', 10000, 1.0, NULL, NULL
                        )
                        """,
                        (f"ses_{k}", goal),
                    ) if len(iconn.execute("PRAGMA table_info(sessions)").fetchall()) == 11 else iconn.execute(
                        """
                        INSERT INTO sessions (
                            id, created_at, updated_at, status, research_goal,
                            research_plan, config_snapshot, budget_tokens, budget_usd
                        ) VALUES (?, '2026-12-05T00:00:00Z', '2026-12-05T00:01:00Z',
                                  'done', ?, '{}', '{}', 10000, 1.0)
                        """,
                        (f"ses_{k}", goal),
                    )
                    iconn.execute(
                        """
                        INSERT INTO hypotheses (
                            id, session_id, created_at, created_by, strategy, parent_ids,
                            title, summary, full_text, artifact_path, elo, matches_played, state
                        ) VALUES (?, ?, '2026-12-05T00:00:30Z', 'generation', 'literature', '[]',
                                  ?, 'Summary', 'Mechanism', '', 1220.0, 2, 'in_tournament')
                        """,
                        (f"lm_hyp_{k}", f"ses_{k}", f"LM Idea {k}"),
                    )
                iconn.close()
                return export_from_coscientist(
                    cosci_db=cosci_db,
                    session_id=f"ses_{k}",
                    limit=num_ideas,
                    only_untested=only_untested,
                    compact_db=compact_db,
                    harness=harness,
                    backend=backend,
                )

            def fake_eval(
                brief: dict[str, Any],
                *,
                harness: Any,
                backend: str,
                db_path: pathlib.Path = compact_db,
                cosci_db: pathlib.Path = cosci_db,
                **_kw: Any,
            ) -> dict[str, Any]:
                # Round 1: high val_bpb 1.18 (PIVOT); Round 2: lower val_bpb 0.91 (PROCEED; lower is better!)
                bpb = 1.18 if brief["item_id"].endswith("_1") else 0.91
                dec = "PIVOT" if bpb >= 1.0 else "PROCEED"
                run_id = f"run-{brief['item_id'].replace(':', '-')}"
                rec = record_empirical_outcome(
                    run_id=run_id,
                    item_id=brief["item_id"],
                    theme=brief["theme"],
                    domain="toy_lm",
                    backend=backend,
                    primary_metric_key="val_bpb",
                    primary_metric_value=bpb,
                    hypothesis_title=brief["title"],
                    source_framework="co-scientist",
                    target_repo="colab_cli:toy_lm",
                    eval_mode="bpb-eval",
                    stage15_decision=dec,
                    failure_diagnosis=f"val_bpb={bpb}",
                    db_path=db_path,
                )
                wb = update_coscientist_hypothesis_outcome(
                    cosci_db=cosci_db,
                    item_id=brief["item_id"],
                    run_id=run_id,
                    hypothesis_title=brief["title"],
                    domain="toy_lm",
                    eval_mode="bpb-eval",
                    decision=dec,
                    diagnosis=f"val_bpb={bpb}",
                    primary_metric_key="val_bpb",
                    primary_score=bpb,
                )
                return {
                    "run_id": run_id,
                    "item_id": brief["item_id"],
                    "decision": dec,
                    "primary_metric_key": "val_bpb",
                    "primary_score": bpb,
                    "memory_writeback": rec,
                    "coscientist_writeback": wb,
                }

            cyc = run_cycle(
                harness=plugin,
                backend="colab",
                rounds=2,
                ideas_per_round=1,
                evals_per_round=1,
                db_path=compact_db,
                cosci_db=cosci_db,
                cycle_output_dir=root / "lm_cycle",
                ideate_fn=fake_ideate,
                eval_fn=fake_eval,
            )
            self.assertEqual(cyc["domain"], "toy_lm")
            self.assertEqual(cyc["backend"], "colab_cli")
            # Lower val_bpb (0.91 < 1.18) must win `best_run` under metric_direction="minimize"
            self.assertEqual(cyc["best_run"]["item_id"], "cosci:lm_hyp_2")
            self.assertAlmostEqual(cyc["best_run"]["primary_score"], 0.91)
            self.assertIn("val_bpb=1.18000", observed_prefs[1])

    def test_end_to_end_colab_cli_evaluation_with_real_pytorch_harness_and_writeback(
        self,
    ) -> None:
        torch_py = (
            sys.executable
            if importlib.util.find_spec("torch") is not None
            else str(ROOT / "external" / "autoresearchclaw" / ".venv" / "bin" / "python")
        )
        schema_sql = (
            ROOT / "external" / "co-scientist" / "co_scientist" / "storage" / "schema.sql"
        ).read_text(encoding="utf-8")

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            baseline_src = (
                ROOT / "autoresearch" / "harnesses" / "robomme" / "editable_memory_module.py"
            ).read_text(encoding="utf-8")

            # Fake local `agy` ACP stdio server emitting the valid PyTorch CandidateMemoryPolicy
            fake_agy_py = root / "fake_agy.py"
            fake_agy_py.write_text(
                f"""
import json, sys
CODE = "```python\\n" + {baseline_src!r} + "\\n```"
for line in sys.stdin:
    msg = json.loads(line)
    mid = msg.get("id")
    m = msg.get("method")
    if m == "initialize":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"protocolVersion": 1}}}}) + "\\n")
    elif m == "session/new":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": "s1", "models": {{"currentModelId": "gemini-4-neon-high"}}}}}}) + "\\n")
    elif m == "session/set_model":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{}}}}) + "\\n")
    elif m == "session/prompt":
        upd = {{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": "s1", "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": CODE}}}}}}}}
        sys.stdout.write(json.dumps(upd) + "\\n")
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn", "usage": {{"inputTokens": 10, "outputTokens": 20, "totalTokens": 30}}}}}}) + "\\n")
    elif m == "session/close":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{}}}}) + "\\n")
    sys.stdout.flush()
""",
                encoding="utf-8",
            )
            fake_agy = root / "agy"
            fake_agy.write_text(
                f'#!/bin/sh\nexec "{torch_py}" "{fake_agy_py}" "$@"\n', encoding="utf-8"
            )
            fake_agy.chmod(0o755)

            # Fake `colab` CLI executing the uploaded tarball + runner inside an isolated VM directory using `torch_py`
            vm_root = root / "colab_vm"
            vm_root.mkdir()
            colab_log = root / "colab_calls.jsonl"
            fake_colab_py = root / "fake_colab.py"
            fake_colab_py.write_text(
                f"""
import json, pathlib, shutil, subprocess, sys
VM = pathlib.Path({str(vm_root)!r})
LOG = pathlib.Path({str(colab_log)!r})
args = sys.argv[1:]
with LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
idx = 0
while idx < len(args):
    if args[idx] in ("--auth", "--config", "-c", "--client-oauth-config"):
        idx += 2
    elif args[idx] in ("--public-api", "--no-public-api", "--logtostderr"):
        idx += 1
    else:
        break
sub = args[idx] if idx < len(args) else ""
rest = args[idx + 1:]
if sub in ("sessions", "new", "stop", "install"):
    sys.exit(0)
if sub == "upload":
    pos = []
    i = 0
    while i < len(rest):
        if rest[i] in ("-s", "--session"):
            i += 2
        else:
            pos.append(rest[i])
            i += 1
    dst = VM / pos[1].lstrip("/")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pos[0], dst)
    sys.exit(0)
if sub == "exec":
    f_path = ""
    i = 0
    while i < len(rest):
        if rest[i] in ("-s", "--session", "--timeout", "--output-image", "--env"):
            i += 2
        elif rest[i] in ("-f", "--file"):
            f_path = rest[i + 1]
            i += 2
        else:
            i += 1
    cdir = VM / "content"
    cdir.mkdir(parents=True, exist_ok=True)
    patched = pathlib.Path(f_path).read_text(encoding="utf-8").replace("/content", str(cdir))
    rfile = VM / "_run.py"
    rfile.write_text(patched, encoding="utf-8")
    child_env = dict(__import__("os").environ)
    extracted_ds = cdir / "datasets" / "robomme-tttrm-all"
    if (extracted_ds / "PatternLock" / "train").is_dir():
        child_env["ROBOMME_DATASET_ROOT"] = str(extracted_ds)
    cp = subprocess.run([{torch_py!r}, str(rfile)], cwd=str(cdir), env=child_env, text=True, capture_output=True)
    sys.stdout.write(cp.stdout)
    sys.stderr.write(cp.stderr)
    sys.exit(cp.returncode)
sys.exit(2)
""",
                encoding="utf-8",
            )
            fake_colab = root / "colab"
            fake_colab.write_text(
                f'#!/bin/sh\nexec "{torch_py}" "{fake_colab_py}" "$@"\n', encoding="utf-8"
            )
            fake_colab.chmod(0o755)

            cosci_db = root / "co_scientist.db"
            conn = sqlite3.connect(str(cosci_db))
            conn.executescript(schema_sql)
            with conn:
                conn.execute(
                    """
                    INSERT INTO sessions (
                        id, created_at, updated_at, status, research_goal,
                        research_plan, config_snapshot, budget_tokens, budget_usd
                    ) VALUES ('ses_c1', '2026-12-05T00:00:00Z', '2026-12-05T00:05:00Z',
                              'done', 'Colab VLA', '{}', '{}', 100000, 5.0)
                    """
                )
                conn.execute(
                    """
                    INSERT INTO hypotheses (
                        id, session_id, created_at, created_by, strategy, parent_ids,
                        title, summary, full_text, artifact_path, elo, matches_played, state
                    ) VALUES ('hyp_colab_1', 'ses_c1', '2026-12-05T00:02:00Z', 'generation',
                              'literature', '[]', 'Colab Keyframe Gate', 'Summary', 'Mechanism',
                              '', 1250.0, 3, 'in_tournament')
                    """
                )
            conn.close()
            compact_db = root / "compact.sqlite3"

            # Run inside `torch_py` with PATH prefixed by `root` so `agy` and `colab` resolve to our fakes
            runner_code = f"""
import io, json, os, pathlib, sys, tarfile
import numpy as np
sys.path.insert(0, {str(ROOT)!r})
os.environ["PATH"] = {str(root)!r} + os.pathsep + os.environ.get("PATH", "")
os.environ["ROBOMME_PROXY_TAR_GZ"] = str(pathlib.Path({str(root)!r}) / "missing_proxy.tar.gz")
from autoresearch.export_experiment_brief import export_from_coscientist
from autoresearch.loop_controller import evaluate_brief_with_autoresearchclaw

cosci_db = pathlib.Path({str(cosci_db)!r})
compact_db = pathlib.Path({str(compact_db)!r})
brief = export_from_coscientist(cosci_db, limit=1, harness="robomme", backend="colab")[0]

# 1. Fail-closed check when dataset is absent and allow_synthetic_dataset=False:
# Missing dataset is an infrastructure error (`decision == "ERROR"`), NOT a scientific `PIVOT`!
res_fail = evaluate_brief_with_autoresearchclaw(
    brief,
    harness="robomme",
    backend="colab",
    max_iterations=1,
    epochs=1,
    train_eps=2,
    val_eps=2,
    allow_synthetic_dataset=False,
    colab_proxy_url="http://127.0.0.1:7897",
    db_path=compact_db,
    cosci_db=cosci_db,
    output_dir=pathlib.Path({str(root)!r}) / "eval_fail_missing_ds",
)
assert res_fail["decision"] == "ERROR", res_fail
assert "RoboMME proxy dataset not found" in res_fail["diagnosis"], res_fail
assert res_fail["coscientist_writeback"]["new_state"] == "in_tournament", res_fail
still_untested = export_from_coscientist(
    cosci_db, limit=5, only_untested=True, compact_db=compact_db, harness="robomme", backend="colab"
)
assert len(still_untested) == 1, still_untested

# 2. Headless Colab staged proxy tarball upload + setup_script unpack + PyTorch execution (allow_synthetic_dataset=False!)
staged_tar = pathlib.Path({str(root)!r}) / "staged-robomme-proxy.tar.gz"
rng = np.random.default_rng(2026)
with tarfile.open(staged_tar, "w:gz", compresslevel=1) as tf:
    for task in ("VideoUnmask", "ButtonUnmaskSwap", "PickXtimes", "PatternLock"):
        for split, n_ep in (("train", 3), ("val", 2)):
            for ep in range(n_ep):
                buf = io.BytesIO()
                np.savez(
                    buf,
                    features=rng.standard_normal((24, 1, 2048)).astype("float16"),
                    states=rng.standard_normal((24, 8)).astype("float32") * 0.2,
                    actions=rng.standard_normal((24, 20, 8)).astype("float32") * 0.2,
                    action_mask=np.ones((24, 20), dtype=bool),
                    demo_mask=np.array([True] * 6 + [False] * 18, dtype=bool),
                    exec_start_idx=np.int64(6),
                )
                raw = buf.getvalue()
                ti = tarfile.TarInfo(name=f"{{task}}/{{split}}/episode_{{ep:03d}}.npz")
                ti.size = len(raw)
                tf.addfile(ti, io.BytesIO(raw))

os.environ["ROBOMME_PROXY_TAR_GZ"] = str(staged_tar)
res_ok = evaluate_brief_with_autoresearchclaw(
    brief,
    harness="robomme",
    backend="colab",
    colab_gpu="A100",
    max_iterations=1,
    epochs=3,
    train_eps=3,
    val_eps=2,
    allow_synthetic_dataset=False,
    colab_proxy_url="http://127.0.0.1:7897",
    db_path=compact_db,
    cosci_db=cosci_db,
    output_dir=pathlib.Path({str(root)!r}) / "eval_ok_staged_ds",
)
print("E2E_COLAB_RESULT:" + json.dumps(res_ok))
"""
            cp = subprocess.run(
                [torch_py, "-c", runner_code],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            self.assertEqual(cp.returncode, 0, cp.stderr or cp.stdout)
            res_line = next(
                ln for ln in cp.stdout.splitlines() if ln.startswith("E2E_COLAB_RESULT:")
            )
            res_ok = json.loads(res_line.removeprefix("E2E_COLAB_RESULT:"))
            self.assertEqual(res_ok["domain"], "robomme")
            self.assertEqual(res_ok["backend"], "colab_cli")
            self.assertIn(res_ok["decision"], ("PROCEED", "REFINE", "PIVOT"))
            self.assertIsNotNone(res_ok["primary_score"])
            self.assertGreater(float(res_ok["primary_score"]), 0.0)

            logged_calls = [
                json.loads(ln)
                for ln in colab_log.read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            self.assertTrue(any("new" in c and "A100" in c for c in logged_calls))
            self.assertTrue(any("stop" in c for c in logged_calls))

    def test_prepare_eval_meta_device_invariant_catches_hardcoded_cpu_and_unregistered_buffer(
        self,
    ) -> None:
        probe_script = """
import pathlib, sys
import torch
import torch.nn as nn

root = pathlib.Path(sys.argv[1])
sys.path.insert(0, str(root))
from autoresearch.harnesses.robomme import editable_memory_module, prepare_eval

good_rep = prepare_eval.verify_candidate_invariants(editable_memory_module.CandidateMemoryPolicy)
assert good_rep["meta_device_verified"] is True, good_rep

class HardcodedCpuForwardPolicy(nn.Module):
    def __init__(self, d_vis=2048, d_state=8, action_horizon=20, action_dim=8, d_model=64):
        super().__init__()
        self.proj = nn.Linear(d_vis + d_state, action_horizon * action_dim)

    def forward(self, pooled_vis, states, demo_mask):
        b, t, _ = pooled_vis.shape
        cpu_mask = torch.zeros(b, t, 20, 8)
        return self.proj(torch.cat([pooled_vis, states], dim=-1)).view(b, t, 20, 8) + cpu_mask

class UnregisteredBufferInitPolicy(nn.Module):
    def __init__(self, d_vis=2048, d_state=8, action_horizon=20, action_dim=8, d_model=64):
        super().__init__()
        self.proj = nn.Linear(d_vis + d_state, action_horizon * action_dim)
        self.fixed_scale = torch.ones(1, 1, 20, 8)

    def forward(self, pooled_vis, states, demo_mask):
        b, t, _ = pooled_vis.shape
        return self.proj(torch.cat([pooled_vis, states], dim=-1)).view(b, t, 20, 8) * self.fixed_scale

class GatherCpuIndexPolicy(nn.Module):
    def __init__(self, d_vis=2048, d_state=8, action_horizon=20, action_dim=8, d_model=64):
        super().__init__()
        self.proj = nn.Linear(d_vis + d_state, action_horizon * action_dim)

    def forward(self, pooled_vis, states, demo_mask):
        b, t, _ = pooled_vis.shape
        h = self.proj(torch.cat([pooled_vis, states], dim=-1))
        idx_cpu = torch.arange(t).view(1, t, 1).expand(b, t, 160)
        return torch.gather(h, 1, idx_cpu).view(b, t, 20, 8)

class HardcodedCudaPolicy(nn.Module):
    def __init__(self, d_vis=2048, d_state=8, action_horizon=20, action_dim=8, d_model=64):
        super().__init__()
        self.proj = nn.Linear(d_vis + d_state, action_horizon * action_dim)

    def forward(self, pooled_vis, states, demo_mask):
        b, t, _ = pooled_vis.shape
        cuda_bias = torch.zeros(b, t, 20, 8, device="cuda")
        return self.proj(torch.cat([pooled_vis, states], dim=-1)).view(b, t, 20, 8) + cuda_bias

class DataDependentBranchPolicy(nn.Module):
    def __init__(self, d_vis=2048, d_state=8, action_horizon=20, action_dim=8, d_model=64):
        super().__init__()
        self.proj = nn.Linear(d_vis + d_state, action_horizon * action_dim)

    def forward(self, pooled_vis, states, demo_mask):
        b, t, _ = pooled_vis.shape
        out = self.proj(torch.cat([pooled_vis, states], dim=-1)).view(b, t, 20, 8)
        if demo_mask.any():
            out = out * 1.1
        return out

for cls in (
    HardcodedCpuForwardPolicy,
    UnregisteredBufferInitPolicy,
    GatherCpuIndexPolicy,
    HardcodedCudaPolicy,
):
    caught = False
    try:
        prepare_eval.verify_candidate_invariants(cls)
    except RuntimeError as exc:
        assert "DEVICE_PLACEMENT_VIOLATION" in str(exc), str(exc)
        caught = True
    assert caught, f"{cls.__name__} was not rejected by verify_candidate_invariants"

caught_branch = False
try:
    prepare_eval.verify_candidate_invariants(DataDependentBranchPolicy)
except RuntimeError as exc:
    assert "DATA_DEPENDENT_CONTROL_FLOW_VIOLATION" in str(exc), str(exc)
    caught_branch = True
assert caught_branch, "DataDependentBranchPolicy was not classified as DATA_DEPENDENT_CONTROL_FLOW_VIOLATION"
print("META_DEVICE_REGRESSION_OK")
"""
        torch_py = (
            sys.executable
            if importlib.util.find_spec("torch") is not None
            else str(ROOT / "external" / "autoresearchclaw" / ".venv" / "bin" / "python")
        )
        cp = subprocess.run(
            [torch_py, "-c", probe_script, str(ROOT)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(cp.returncode, 0, cp.stderr or cp.stdout)
        self.assertIn("META_DEVICE_REGRESSION_OK", cp.stdout)

    def test_external_patches_verify_and_fresh_clone_idempotent_apply(self) -> None:
        live_ver = verify_external_tree(target_root=ROOT)
        self.assertTrue(live_ver["all_ok"], live_ver)

        with tempfile.TemporaryDirectory() as td:
            tmp_root = pathlib.Path(td)
            for name in ("co-scientist", "autoresearchclaw"):
                src_repo = ROOT / "external" / name
                dst_repo = tmp_root / "external" / name
                dst_repo.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(
                    ["git", "clone", "--quiet", "--no-hardlinks", str(src_repo), str(dst_repo)],
                    check=True,
                )
                subprocess.run(["git", "-C", str(dst_repo), "checkout", "--", "."], check=True)
                subprocess.run(["git", "-C", str(dst_repo), "clean", "-fd", "-q"], check=True)

            pre_ver = verify_external_tree(target_root=tmp_root)
            self.assertFalse(pre_ver["all_ok"])

            first_apply = apply_external_patches(target_root=tmp_root)
            self.assertTrue(first_apply["ok"])
            self.assertEqual(first_apply["repos"]["co-scientist"]["patch_action"], "applied")
            self.assertEqual(first_apply["repos"]["autoresearchclaw"]["patch_action"], "applied")
            self.assertGreater(first_apply["repos"]["co-scientist"]["overlays_updated"], 0)
            self.assertGreater(first_apply["repos"]["autoresearchclaw"]["overlays_updated"], 0)

            second_apply = apply_external_patches(target_root=tmp_root)
            self.assertTrue(second_apply["ok"])
            self.assertEqual(
                second_apply["repos"]["co-scientist"]["patch_action"], "already_applied"
            )
            self.assertEqual(
                second_apply["repos"]["autoresearchclaw"]["patch_action"], "already_applied"
            )
            self.assertEqual(second_apply["repos"]["co-scientist"]["overlays_updated"], 0)
            self.assertEqual(second_apply["repos"]["autoresearchclaw"]["overlays_updated"], 0)

    def test_candidate_ast_and_entry_script_validation_for_ssh3_and_colab(self) -> None:
        good_code = (
            ROOT / "autoresearch" / "harnesses" / "robomme" / "editable_memory_module.py"
        ).read_text(encoding="utf-8")
        ok, msg = validate_robomme_candidate_ast(good_code)
        self.assertTrue(ok, msg)

        bad_escape, msg_esc = validate_robomme_candidate_ast(
            "import subprocess\nclass CandidateMemoryPolicy:\n    pass\n"
        )
        self.assertFalse(bad_escape)
        self.assertIn("subprocess", msg_esc)

        val_path = (
            ROOT / "external" / "autoresearchclaw" / "researchclaw" / "experiment" / "validator.py"
        )
        spec = importlib.util.spec_from_file_location("rc_validator", str(val_path))
        assert spec is not None and spec.loader is not None
        val_mod = importlib.util.module_from_spec(spec)
        sys.modules["rc_validator"] = val_mod
        spec.loader.exec_module(val_mod)

        for backend, synth in (
            ("ssh3", False),
            ("colab", False),
            ("colab", True),
            ("colab_drive", False),
        ):
            entry_py = build_remote_entry_script(
                "unit_test_tag",
                8,
                16,
                8,
                backend=backend,
                allow_synthetic_dataset=synth,
            )
            v = val_mod.validate_code(entry_py)
            self.assertTrue(v.ok, f"{backend} synth={synth}: {[i.message for i in v.errors]}")
            self.assertEqual(val_mod.check_code_complexity(entry_py), [])

    def test_colab_bridge_drive_discovery_and_worker_export(self) -> None:
        from autoresearch.colab_bridge import infer_colab_mounted_drive_path

        self.assertEqual(normalize_backend("colab"), "colab_cli")
        self.assertEqual(normalize_backend("colab-drive"), "colab_drive")
        with tempfile.TemporaryDirectory() as td:
            fake_home = pathlib.Path(td)
            acct1 = (
                fake_home
                / "Library"
                / "CloudStorage"
                / "GoogleDrive-alpha@example.com"
                / "My Drive"
            )
            acct2 = (
                fake_home
                / "Library"
                / "CloudStorage"
                / "GoogleDrive-ultra@example.com"
                / "My Drive"
            )
            acct1.mkdir(parents=True)
            acct2.mkdir(parents=True)
            # Symlink `~/Google Drive -> GoogleDrive-alpha@example.com` must NOT create duplicates or parent entries
            (fake_home / "Google Drive").symlink_to(acct1.parent)

            drives = discover_local_google_drives(home=fake_home)
            self.assertEqual(drives, [acct1, acct2])

            hinted = discover_local_google_drives(home=fake_home, account_hint="ultra@")
            self.assertEqual(hinted[0], acct2)

            qdir = acct2 / "autoresearch" / "colab_queue"
            worker_path = write_colab_drive_worker(qdir, home=fake_home)
            self.assertTrue(worker_path.is_file())
            worker_txt = worker_path.read_text(encoding="utf-8")
            self.assertIn("_READY", worker_txt)
            self.assertIn("/content/drive/MyDrive/autoresearch/colab_queue", worker_txt)
            self.assertEqual(
                infer_colab_mounted_drive_path(qdir, home=fake_home),
                "/content/drive/MyDrive/autoresearch/colab_queue",
            )

    def test_headless_colab_staged_tarball_local_backend_and_cross_domain_isolation(
        self,
    ) -> None:
        import io
        import tarfile
        from autoresearch.loop_controller import (
            _build_empirical_preferences_text,
            _load_and_customize_rc_config,
            run_doctor,
        )

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # 1. Verify `load_harness` preserves inner ModuleNotFoundError and ignores unrelated CWD `./robomme`
            broken_dir = root / "broken_plugin"
            broken_dir.mkdir()
            (broken_dir / "plugin.py").write_text(
                "import nonexistent_pkg_xyz_999\n", encoding="utf-8"
            )
            with self.assertRaises(ModuleNotFoundError) as cm:
                load_harness(str(broken_dir))
            self.assertEqual(cm.exception.name, "nonexistent_pkg_xyz_999")

            cwd_before = pathlib.Path.cwd()
            try:
                (root / "robomme").mkdir()
                os.chdir(root)
                builtin_p = load_harness("robomme")
                self.assertEqual(builtin_p.name, "robomme")
            finally:
                os.chdir(cwd_before)

            # 2. Verify legacy `vla-*` rows migrate to `domain='robomme'` and NEVER leak into non-VLA preferences
            db = root / "legacy_iso.sqlite3"
            raw_conn = sqlite3.connect(str(db))
            raw_conn.executescript(
                """
                CREATE TABLE empirical_runs (
                    run_id TEXT PRIMARY KEY,
                    item_id TEXT,
                    hypothesis_title TEXT NOT NULL,
                    source_framework TEXT NOT NULL,
                    target_repo TEXT NOT NULL,
                    eval_mode TEXT NOT NULL,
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
                INSERT INTO empirical_runs VALUES (
                    'vla-20261204-213530-ee276e', 'cosci:h_vla', 'Frozen pi0.5 SigLIP Memory',
                    'co-scientist', 'ssh3:/home/qinning/code/robomme-policy', 'feature-proxy',
                    0.925, 21.0, 0.08, 1.0, 500.0, 'PROCEED', 'Beat baselines', '', '{}',
                    '2026-12-04T21:35:30Z'
                );
                """
            )
            raw_conn.close()

            self.assertEqual(_build_empirical_preferences_text(db, domain="toy_lm"), "")
            self.assertIn("SigLIP", _build_empirical_preferences_text(db, domain="robomme"))

            # 3. Verify Co-Scientist cross-session export isolates VLA sessions from non-VLA harnesses
            schema_sql = (
                ROOT / "external" / "co-scientist" / "co_scientist" / "storage" / "schema.sql"
            ).read_text(encoding="utf-8")
            cosci_db = root / "cosci_iso.db"
            cconn = sqlite3.connect(str(cosci_db))
            cconn.executescript(schema_sql)
            with cconn:
                cconn.execute(
                    """
                    INSERT INTO sessions (
                        id, created_at, updated_at, status, research_goal,
                        research_plan, config_snapshot, budget_tokens, budget_usd
                    ) VALUES ('ses_vla', '2026-12-05T00:00:00Z', '2026-12-05T00:05:00Z',
                              'done', 'Design causal memory for RoboMME VLA manipulation', '{}', '{}', 1000, 1.0)
                    """
                )
                cconn.execute(
                    """
                    INSERT INTO hypotheses (
                        id, session_id, created_at, created_by, strategy, parent_ids,
                        title, summary, full_text, artifact_path, elo, matches_played, state
                    ) VALUES ('hyp_vla_only', 'ses_vla', '2026-12-05T00:01:00Z', 'generation',
                              'literature', '[]', 'SigLIP Keyframe Slot Gate', 'VLA memory', 'Body',
                              '', 1300.0, 4, 'in_tournament')
                    """
                )
            cconn.close()

            lm_dir = root / "mini_lm"
            lm_dir.mkdir()
            (lm_dir / "train.py").write_text("LR = 1e-3\n", encoding="utf-8")
            (lm_dir / "plugin.py").write_text(
                """
import pathlib
from autoresearch.harnesses.base import HarnessPlugin, IterationVerdict, OutcomeVerdict
HERE = pathlib.Path(__file__).resolve().parent
class MiniLm(HarnessPlugin):
    name = "mini_lm"
    default_theme = "Language Modeling"
    default_goal = "Minimize byte-level perplexity on language modeling."
    default_query = "byte transformer perplexity"
    awr_theme_keywords = ("Language Modeling",)
    editable_filename = "train.py"
    primary_metric = "val_bpb"
    metric_direction = "minimize"
    def baseline_candidate_path(self): return HERE / "train.py"
    def coscientist_config_path(self): return HERE / "co.toml"
    def researchclaw_config_path(self, backend="local"):
        return HERE.parent / "rc_keepalive.yaml"
    def target_harness_label(self, backend="local"): return "mini_lm"
    def target_repo_label(self, backend="local"): return "mini_lm"
    def build_synthesis_prompt(self, b, c, f): return ""
    def validate_candidate_code(self, c): return True, "ok"
    def stage_iteration_project(self, iter_dir, *, candidate_code, **kw):
        iter_dir.mkdir(parents=True, exist_ok=True)
        (iter_dir / "main.py").write_text("import torch\\nprint('val_bpb: 0.777')\\n", encoding="utf-8")
        return {"entry_point": "main.py"}
    def is_better_score(self, a, b): return a < b
    def score_iteration(self, i, m): return IterationVerdict(ok=True, primary_score=m["val_bpb"])
    def decide_outcome(self, m): return OutcomeVerdict(decision="PROCEED", diagnosis="ok", primary_score=m["val_bpb"])
def get_harness(): return MiniLm()
""",
                encoding="utf-8",
            )
            lm_plugin = load_harness(str(lm_dir))
            self.assertEqual(
                export_from_coscientist(cosci_db, harness=lm_plugin, limit=5), []
            )
            self.assertEqual(
                len(export_from_coscientist(cosci_db, harness="robomme", limit=5)), 1
            )

            # 4. Verify `--backend local` resolves a torch-capable Python and executes cleanly
            rc_yaml = root / "rc_keepalive.yaml"
            rc_yaml.write_text(
                "project:\n  name: mini\n  mode: full-auto\n"
                "research:\n  topic: mini\n"
                "runtime:\n  timezone: UTC\n"
                "notifications:\n  channel: console\n"
                "knowledge_base:\n  backend: markdown\n  root: tmp/rc_kb\n"
                "llm:\n  provider: acp\n  primary_model: gemini-4-neon-high\n"
                "experiment:\n  mode: colab_cli\n  colab_cli:\n    keep_alive: true\n    session_name: warm-ultra\n",
                encoding="utf-8",
            )
            # Preserves YAML keep_alive=True when colab_keep_alive=None
            cfg_colab = _load_and_customize_rc_config(lm_plugin, "colab_cli", colab_keep_alive=None)
            self.assertTrue(cfg_colab.experiment.colab_cli.keep_alive)
            self.assertEqual(cfg_colab.experiment.colab_cli.session_name, "warm-ultra")

            cfg_local = _load_and_customize_rc_config(lm_plugin, "local")
            from researchclaw.experiment.factory import create_sandbox

            sb_local = create_sandbox(cfg_local.experiment, root / "local_sb")
            local_proj = root / "local_proj"
            lm_plugin.stage_iteration_project(local_proj, candidate_code="LR = 1e-3\n")
            local_res = sb_local.run_project(local_proj, entry_point="main.py", timeout_sec=30)
            self.assertEqual(local_res.returncode, 0, local_res.stderr)
            self.assertAlmostEqual(float(local_res.metrics["val_bpb"]), 0.777, places=4)

            # 5. Verify RoboMME `customize_rc_config` auto-registers locally staged `robomme-proxy.tar.gz`
            proxy_tar = root / "robomme-proxy.tar.gz"
            with tarfile.open(proxy_tar, "w:gz", compresslevel=1) as tf:
                raw = b"placeholder-npz-bytes"
                ti = tarfile.TarInfo(name="PatternLock/train/episode_000.npz")
                ti.size = len(raw)
                tf.addfile(ti, io.BytesIO(raw))

            old_env = os.environ.get("ROBOMME_PROXY_TAR_GZ")
            os.environ["ROBOMME_PROXY_TAR_GZ"] = str(proxy_tar)
            try:
                robomme_p = load_harness("robomme")
                rc_robo = _load_and_customize_rc_config(
                    robomme_p, "colab_cli", eval_options={"dataset_root": ""}
                )
                uploads = rc_robo.experiment.colab_cli.bootstrap_uploads
                self.assertTrue(
                    any(dst == "/content/datasets/robomme-proxy.tar.gz" for _, dst in uploads),
                    uploads,
                )
                doc_local = run_doctor(harness="robomme", backend="local")
                self.assertTrue(doc_local["backend_ok"], doc_local)
            finally:
                if old_env is None:
                    os.environ.pop("ROBOMME_PROXY_TAR_GZ", None)
                else:
                    os.environ["ROBOMME_PROXY_TAR_GZ"] = old_env

    def test_codex_audit_flag_parser_and_readonly_seal(self) -> None:
        has_issue, has_crit = _parse_codex_audit_flags(
            "- PASS: shapes match\n- CRITICAL_ISSUE: future frames leak."
        )
        self.assertTrue(has_issue)
        self.assertTrue(has_crit)

        ok, msg = prepare_eval.verify_seal()
        self.assertTrue(ok, msg)

    def test_infra_error_non_poisoning_pref_dedup_local_unpack_and_preflight_vram_guard(
        self,
    ) -> None:
        import io
        import tarfile
        from unittest import mock

        from autoresearch.colab_bridge import (
            normalize_colab_drive_queue_dir,
            resolve_drive_dataset_dest,
        )
        from autoresearch.export_experiment_brief import resolve_cosci_db_for_harness
        from autoresearch.harnesses.robomme.plugin import (
            ensure_local_robomme_proxy_unpacked,
        )
        from autoresearch.loop_controller import (
            _build_empirical_preferences_text,
            _classify_sandbox_failure,
            evaluate_brief_with_autoresearchclaw as eval_brief_fn,
        )

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # 1. [LOW] Rebuild idempotency when ledger.tsv has custom project `source` values
            ledger = root / "ledger.tsv"
            ledger.write_text(
                "date\tsource\ttheme\tidea\tverdict\treason\toverlap\tcategory\n"
                "2026-12-01\tmy_custom_project\tVLA - Architecture\t"
                "Project-tagged VLA memory idea\taccept-w-rev\tReason\tlow\tdesign-fixable\n",
                encoding="utf-8",
            )
            db = root / "compact_rebuild.sqlite3"
            build_compact_index(db_path=db, ledger_path=ledger, awr_dir=None)
            # Second rebuild MUST NOT fail with UNIQUE constraint on `ledger:r000002`!
            stats2 = build_compact_index(db_path=db, ledger_path=ledger, awr_dir=None)
            self.assertEqual(stats2["ledger_indexed"], 1)

            # 2. [HIGH-5] ERROR runs do not poison memory_items or preferences, and preferences deduplicate by item_id
            record_empirical_outcome(
                run_id="r-err-1",
                item_id="cosci:h_retry",
                domain="robomme",
                backend="ssh3",
                primary_metric_key="proxy_score",
                primary_metric_value=None,
                hypothesis_title="Retryable Hypothesis",
                source_framework="co-scientist",
                target_repo="ssh3:/repo",
                eval_mode="feature-proxy",
                stage15_decision="ERROR",
                failure_diagnosis="SSH timed out",
                db_path=db,
            )
            self.assertEqual(search_memory("Retryable Hypothesis", db_path=db), [])
            self.assertEqual(_build_empirical_preferences_text(db, domain="robomme"), "")

            record_empirical_outcome(
                run_id="r-old",
                item_id="cosci:h_retry",
                domain="robomme",
                backend="ssh3",
                primary_metric_key="proxy_score",
                primary_metric_value=0.901,
                hypothesis_title="Retryable Hypothesis",
                source_framework="co-scientist",
                target_repo="ssh3:/repo",
                eval_mode="feature-proxy",
                stage15_decision="REFINE",
                failure_diagnosis="First valid run",
                db_path=db,
            )
            record_empirical_outcome(
                run_id="r-latest",
                item_id="cosci:h_retry",
                domain="robomme",
                backend="ssh3",
                primary_metric_key="proxy_score",
                primary_metric_value=0.945,
                hypothesis_title="Retryable Hypothesis",
                source_framework="co-scientist",
                target_repo="ssh3:/repo",
                eval_mode="feature-proxy",
                stage15_decision="PROCEED",
                failure_diagnosis="Second valid run",
                db_path=db,
            )
            prefs = _build_empirical_preferences_text(db, domain="robomme")
            self.assertEqual(prefs.count("Retryable Hypothesis"), 1)
            self.assertIn("0.94500", prefs)
            self.assertNotIn("0.90100", prefs)
            self.assertNotIn("SSH timed out", prefs)
            retry_hits = search_memory("Retryable Hypothesis", db_path=db, top_k=2)
            self.assertEqual(len(retry_hits), 1)
            self.assertNotIn(
                "ERROR",
                [er["stage15_decision"] for er in retry_hits[0]["empirical_runs"]],
            )

            # Candidate invariant errors classify as 'candidate', while timeouts/missing-ds/setup.sh/SSH-255 classify as 'infra'
            class _StubRes:
                def __init__(self, rc: int, stderr: str, timed_out: bool = False) -> None:
                    self.returncode = rc
                    self.stdout = ""
                    self.stderr = stderr
                    self.timed_out = timed_out

            self.assertEqual(
                _classify_sandbox_failure(_StubRes(1, "RuntimeError: CAUSAL_LEAKAGE_DETECTED")),
                "candidate",
            )
            self.assertEqual(
                _classify_sandbox_failure(_StubRes(1, "RuntimeError: LATENCY_BUDGET_EXCEEDED")),
                "candidate",
            )
            self.assertEqual(
                _classify_sandbox_failure(_StubRes(-1, "SSH timed out", timed_out=True)),
                "infra",
            )
            self.assertEqual(
                _classify_sandbox_failure(_StubRes(2, "setup.sh failed (exit 2):\ntar: unexpected EOF")),
                "infra",
            )
            self.assertEqual(
                _classify_sandbox_failure(_StubRes(255, "kex_exchange_identification: read: Connection reset")),
                "infra",
            )

            # 3. [MEDIUM-2] Multi-account Drive disambiguation + My Drive root guard + .ipynb worker export
            fake_home = root / "home"
            gmail_md = fake_home / "Library" / "CloudStorage" / "GoogleDrive-drcxqn@gmail.com" / "My Drive"
            usc_md = fake_home / "Library" / "CloudStorage" / "GoogleDrive-qinningx@usc.edu" / "My Drive"
            gmail_md.mkdir(parents=True)
            usc_md.mkdir(parents=True)

            self.assertEqual(
                normalize_colab_drive_queue_dir(gmail_md, home=fake_home),
                gmail_md.resolve() / "autoresearch" / "colab_queue",
            )
            self.assertEqual(
                resolve_drive_dataset_dest(
                    "robomme-proxy.tar.gz",
                    account_hint="qinningx@usc.edu",
                    home=fake_home,
                ),
                usc_md.resolve() / "autoresearch" / "datasets" / "robomme-proxy.tar.gz",
            )
            with self.assertRaises(FileNotFoundError):
                resolve_drive_dataset_dest(
                    "robomme-proxy.tar.gz",
                    account_hint="unmounted@example.com",
                    home=fake_home,
                    strict=True,
                )
            self.assertIsNone(
                normalize_colab_drive_queue_dir(
                    "auto", home=fake_home, account_hint="unmounted@example.com"
                )
            )
            # Backend-specific `doctor_check`: staging only in gmail Drive must NOT mark usc `colab_drive` staged
            (gmail_md / "autoresearch" / "datasets").mkdir(parents=True, exist_ok=True)
            (gmail_md / "autoresearch" / "datasets" / "robomme-proxy.tar.gz").write_bytes(b"tar")
            robo_p = load_harness("robomme")

            class _FakeExp:
                def __init__(self, dr: str) -> None:
                    self.colab_drive = type("CD", (), {"drive_root": dr})()

            fake_rc_usc = type("RC", (), {"experiment": _FakeExp(str(usc_md / "autoresearch" / "colab_queue"))})()
            self.assertFalse(
                robo_p.doctor_check("colab_drive", fake_rc_usc)["local_proxy_dataset_staged"]
            )
            (usc_md / "autoresearch" / "datasets").mkdir(parents=True, exist_ok=True)
            (usc_md / "autoresearch" / "datasets" / "robomme-proxy.tar.gz").write_bytes(b"tar")
            self.assertTrue(
                robo_p.doctor_check("colab_drive", fake_rc_usc)["local_proxy_dataset_staged"]
            )
            wp = write_colab_drive_worker(gmail_md, home=fake_home)
            self.assertEqual(wp.parent, gmail_md.resolve() / "autoresearch" / "colab_queue")
            self.assertTrue((wp.parent / "colab_worker.ipynb").is_file())

            # 4. [MEDIUM-4] & [MEDIUM-6] Custom plugin Co-Scientist DB resolution + domain-scoped only_untested
            schema_sql = (
                ROOT / "external" / "co-scientist" / "co_scientist" / "storage" / "schema.sql"
            ).read_text(encoding="utf-8")
            custom_pdir = root / "custom_dom"
            custom_pdir.mkdir()
            (custom_pdir / "cand.py").write_text("X = 1\n", encoding="utf-8")
            custom_cosci_dir = root / "custom_cosci_store"
            custom_cosci_dir.mkdir()
            (custom_pdir / "cosci.toml").write_text(
                f'[storage]\ndata_dir = "{custom_cosci_dir.as_posix()}"\n',
                encoding="utf-8",
            )
            (custom_pdir / "plugin.py").write_text(
                "import pathlib\n"
                "from autoresearch.harnesses.base import HarnessPlugin, IterationVerdict, OutcomeVerdict\n"
                "HERE = pathlib.Path(__file__).resolve().parent\n"
                "class CustomDom(HarnessPlugin):\n"
                "    name = 'custom_dom'\n"
                "    default_theme = 'Systems'\n"
                "    default_goal = 'Optimize custom_dom latency'\n"
                "    default_query = 'custom_dom'\n"
                "    awr_theme_keywords = ('Systems',)\n"
                "    editable_filename = 'cand.py'\n"
                "    primary_metric = 'lat_ms'\n"
                "    metric_direction = 'minimize'\n"
                "    def baseline_candidate_path(self): return HERE / 'cand.py'\n"
                "    def coscientist_config_path(self): return HERE / 'cosci.toml'\n"
                "    def researchclaw_config_path(self, backend='local'): return HERE / 'rc.yaml'\n"
                "    def target_harness_label(self, backend='local'): return 'custom_dom'\n"
                "    def target_repo_label(self, backend='local'): return 'custom_dom'\n"
                "    def build_synthesis_prompt(self, b, c, f): return ''\n"
                "    def validate_candidate_code(self, c): return True, 'ok'\n"
                "    def stage_iteration_project(self, d, **kw): return {'entry_point': 'main.py'}\n"
                "    def is_better_score(self, a, b): return a < b\n"
                "    def score_iteration(self, i, m): return IterationVerdict(ok=True, primary_score=m['lat_ms'])\n"
                "    def decide_outcome(self, m): return OutcomeVerdict(decision='PROCEED', diagnosis='ok', primary_score=m['lat_ms'])\n"
                "def get_harness(): return CustomDom()\n",
                encoding="utf-8",
            )
            c_plugin = load_harness(str(custom_pdir))
            resolved_db = resolve_cosci_db_for_harness(c_plugin)
            self.assertEqual(resolved_db, (custom_cosci_dir / "co_scientist.db").resolve())

            cconn = sqlite3.connect(str(resolved_db))
            cconn.executescript(schema_sql)
            with cconn:
                cconn.execute(
                    "INSERT INTO sessions (id, created_at, updated_at, status, research_goal, research_plan, config_snapshot, budget_tokens, budget_usd) "
                    "VALUES ('s_cd', '2026-12-05T00:00:00Z', '2026-12-05T00:01:00Z', 'done', 'Optimize custom_dom latency', '{}', '{}', 1000, 1.0)"
                )
                cconn.execute(
                    "INSERT INTO hypotheses (id, session_id, created_at, created_by, strategy, parent_ids, title, summary, full_text, artifact_path, elo, matches_played, state) "
                    "VALUES ('h_shared', 's_cd', '2026-12-05T00:00:30Z', 'generation', 'literature', '[]', 'CustomDom Kernel', 'Summary', 'Body', '', 1240.0, 2, 'in_tournament')"
                )
            cconn.close()
            # Record run in ANOTHER domain ('other_dom'): must still be untested for 'custom_dom'!
            record_empirical_outcome(
                run_id="r-other-dom",
                item_id="cosci:h_shared",
                domain="other_dom",
                backend="local",
                primary_metric_key="lat_ms",
                primary_metric_value=1.5,
                hypothesis_title="CustomDom Kernel",
                source_framework="co-scientist",
                target_repo="other_dom",
                eval_mode="bench",
                stage15_decision="PROCEED",
                db_path=db,
            )
            exported_cd = export_from_coscientist(
                cosci_db=None, only_untested=True, compact_db=db, harness=c_plugin
            )
            self.assertEqual([b["item_id"] for b in exported_cd], ["cosci:h_shared"])

            # 5. [MEDIUM-5] Automatic unpacking of locally staged robomme-proxy.tar.gz with marker check
            tar_fp = root / "local-robomme-proxy.tar.gz"
            with tarfile.open(tar_fp, "w:gz", compresslevel=1) as tf:
                payload = b"npz-stub"
                ti = tarfile.TarInfo(name="PatternLock/train/episode_000.npz")
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))
            unpack_target = root / "unpacked_robomme"
            with mock.patch.dict(os.environ, {"ROBOMME_PROXY_TAR_GZ": str(tar_fp)}):
                out_unpacked = ensure_local_robomme_proxy_unpacked(target_dir=unpack_target)
                self.assertEqual(out_unpacked, unpack_target.resolve())
                self.assertTrue((unpack_target / "PatternLock" / "train" / "episode_000.npz").is_file())
                self.assertEqual(
                    (unpack_target / ".robomme-proxy.staged").read_text(encoding="utf-8").strip(),
                    str(tar_fp.stat().st_size),
                )

            # 6. [MEDIUM-6] prepare_eval --mode preflight skips Vulkan probe when free VRAM < min_free_vram_mb
            ds_stub = root / "ds_stub"
            ds_stub.mkdir()
            preflight_out = root / "preflight_out"
            with (
                mock.patch.object(prepare_eval, "query_gpu_free_mb", return_value=(4096, 24564, "RTX 4090")),
                mock.patch.object(
                    prepare_eval,
                    "check_offscreen_render_variance",
                    side_effect=AssertionError("Vulkan GPU probe must NOT run when free VRAM is below threshold"),
                ),
            ):
                rc_pf = prepare_eval.main(
                    [
                        "--mode",
                        "preflight",
                        "--dataset-root",
                        str(ds_stub),
                        "--output-dir",
                        str(preflight_out),
                        "--min-free-vram-mb",
                        "8000",
                        "--allow-local-tmp",
                    ]
                )
            self.assertEqual(rc_pf, 0)

            # 7. [MEDIUM-6] Non-VLA `closed_loop_summary.json` omits VLA-only keys (`memory_gain_pct`, `val_action_mse`) and keeps `metrics`
            (custom_pdir / "rc.yaml").write_text(
                "project:\n  name: cd\n  mode: full-auto\n"
                "research:\n  topic: cd\n"
                "runtime:\n  timezone: UTC\n"
                "notifications:\n  channel: console\n"
                "knowledge_base:\n  backend: markdown\n  root: tmp/rc_kb\n"
                "llm:\n  provider: acp\n  primary_model: gemini-4-neon-high\n"
                "  acp:\n    agent: agy\n    transport: stdio\n"
                "experiment:\n  mode: sandbox\n",
                encoding="utf-8",
            )
            (custom_pdir / "plugin.py").write_text(
                (custom_pdir / "plugin.py")
                .read_text(encoding="utf-8")
                .replace(
                    "def stage_iteration_project(self, d, **kw): return {'entry_point': 'main.py'}",
                    "def stage_iteration_project(self, d, **kw):\n"
                    "        d.mkdir(parents=True, exist_ok=True)\n"
                    "        (d / 'main.py').write_text(\"print('lat_ms: 0.42')\\n\", encoding='utf-8')\n"
                    "        return {'entry_point': 'main.py'}",
                ),
                encoding="utf-8",
            )
            c_plugin_live = load_harness(str(custom_pdir))
            fake_bin = root / "fake_acp_bin"
            fake_bin.mkdir()
            fake_agy_cd = fake_bin / "agy"
            fake_agy_cd.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "for ln in sys.stdin:\n"
                "    m = json.loads(ln)\n"
                "    mid, meth = m.get('id'), m.get('method')\n"
                "    if meth == 'initialize':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'protocolVersion': 1}}) + '\\n')\n"
                "    elif meth == 'session/new':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 's1', 'models': {'currentModelId': 'gemini-4-neon-high'}}}) + '\\n')\n"
                "    elif meth == 'session/prompt':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's1', 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': '```python\\nX = 2\\n```'}}}}) + '\\n')\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn'}}) + '\\n')\n"
                "    elif meth == 'session/close':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {}}) + '\\n')\n"
                "    sys.stdout.flush()\n",
                encoding="utf-8",
            )
            fake_agy_cd.chmod(0o755)
            out_cd = root / "cd_eval_out"
            with mock.patch.dict(
                os.environ,
                {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"},
            ):
                res_cd = eval_brief_fn(
                    exported_cd[0],
                    harness=c_plugin_live,
                    backend="local",
                    max_iterations=1,
                    db_path=db,
                    output_dir=out_cd,
                )
            self.assertEqual(res_cd["decision"], "PROCEED")
            self.assertNotIn("memory_gain_pct", res_cd)
            self.assertNotIn("val_action_mse", res_cd)
            self.assertAlmostEqual(float(res_cd["metrics"]["lat_ms"]), 0.42, places=4)
            # Also verified unified cosci_db resolution updated `s_cd` / `h_shared` in `custom_cosci_dir/co_scientist.db`!
            self.assertEqual(res_cd["coscientist_writeback"]["new_state"], "pinned")

            # 8. Multi-iteration (`max_iterations=2`) sandbox infra error on iter 1 MUST abort immediately
            # as `ERROR` instead of letting iter 2 LLM prose/validation failure poison the hypothesis as `PIVOT`!
            cconn2 = sqlite3.connect(str(resolved_db))
            with cconn2:
                cconn2.execute(
                    "INSERT INTO hypotheses (id, session_id, created_at, created_by, strategy, parent_ids, title, summary, full_text, artifact_path, elo, matches_played, state) "
                    "VALUES ('h_multi_infra', 's_cd', '2026-12-05T00:00:45Z', 'generation', 'literature', '[]', 'MultiIter Infra Guard', 'Summary', 'Body', '', 1260.0, 2, 'in_tournament')"
                )
            cconn2.close()
            (custom_pdir / "plugin.py").write_text(
                (custom_pdir / "plugin.py")
                .read_text(encoding="utf-8")
                .replace(
                    "def validate_candidate_code(self, c): return True, 'ok'",
                    "def validate_candidate_code(self, c): return ('X =' in c), 'missing X'",
                )
                .replace(
                    "(d / 'main.py').write_text(\"print('lat_ms: 0.42')\\n\", encoding='utf-8')",
                    "(d / 'main.py').write_text(\"raise FileNotFoundError('RoboMME proxy dataset not found')\\n\", encoding='utf-8')",
                ),
                encoding="utf-8",
            )
            c_plugin_infra = load_harness(str(custom_pdir))
            turn_fp = root / "acp_turns.txt"
            turn_fp.write_text("0", encoding="utf-8")
            fake_agy_cd.write_text(
                f"#!{sys.executable}\n"
                "import json, pathlib, sys\n"
                f"tf = pathlib.Path({str(turn_fp)!r})\n"
                "for ln in sys.stdin:\n"
                "    m = json.loads(ln)\n"
                "    mid, meth = m.get('id'), m.get('method')\n"
                "    if meth == 'initialize':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'protocolVersion': 1}}) + '\\n')\n"
                "    elif meth == 'session/new':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 's1', 'models': {'currentModelId': 'gemini-4-neon-high'}}}) + '\\n')\n"
                "    elif meth == 'session/prompt':\n"
                "        n = int(tf.read_text()) + 1\n"
                "        tf.write_text(str(n))\n"
                "        reply = '```python\\nX = 2\\n```' if n == 1 else 'Plain text explaining dataset is missing'\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's1', 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': reply}}}}) + '\\n')\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn'}}) + '\\n')\n"
                "    elif meth == 'session/close':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {}}) + '\\n')\n"
                "    sys.stdout.flush()\n",
                encoding="utf-8",
            )
            b_multi = [
                b for b in export_from_coscientist(cosci_db=resolved_db, harness=c_plugin_infra)
                if b["item_id"] == "cosci:h_multi_infra"
            ][0]
            with mock.patch.dict(
                os.environ,
                {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"},
            ):
                res_multi = eval_brief_fn(
                    b_multi,
                    harness=c_plugin_infra,
                    backend="local",
                    max_iterations=2,
                    db_path=db,
                    output_dir=root / "cd_eval_multi_infra",
                )
            self.assertEqual(res_multi["decision"], "ERROR", res_multi)
            self.assertEqual(int(turn_fp.read_text(encoding="utf-8")), 1)
            self.assertEqual(res_multi["coscientist_writeback"]["new_state"], "in_tournament")

    def test_run_cycle_output_dir_isolates_child_eval_artifacts_and_acp_cwd(self) -> None:
        from unittest import mock
        from autoresearch.loop_controller import evaluate_brief_with_autoresearchclaw

        schema_sql = (
            ROOT / "external" / "co-scientist" / "co_scientist" / "storage" / "schema.sql"
        ).read_text(encoding="utf-8")

        def _snapshot_root_tmp() -> set[pathlib.Path]:
            tmp_root = ROOT / "tmp"
            if not tmp_root.exists():
                return set()
            return set(tmp_root.rglob("*"))

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            pdir = root / "iso_dom"
            pdir.mkdir()
            (pdir / "cand.py").write_text("VAL = 1.0\n", encoding="utf-8")
            cosci_store = root / "cosci_store"
            cosci_store.mkdir()
            (pdir / "cosci.toml").write_text(
                f'[storage]\ndata_dir = "{cosci_store.as_posix()}"\n', encoding="utf-8"
            )
            (pdir / "rc.yaml").write_text(
                "project:\n  name: iso\n  mode: full-auto\n"
                "research:\n  topic: iso\n"
                "runtime:\n  timezone: UTC\n"
                "notifications:\n  channel: console\n"
                "knowledge_base:\n  backend: markdown\n  root: tmp/rc_kb\n"
                "llm:\n  provider: acp\n  primary_model: gemini-4-neon-high\n"
                "  acp:\n    agent: agy\n    transport: stdio\n"
                "experiment:\n  mode: sandbox\n",
                encoding="utf-8",
            )
            (pdir / "plugin.py").write_text(
                "import pathlib\n"
                "from autoresearch.harnesses.base import HarnessPlugin, IterationVerdict, OutcomeVerdict\n"
                "HERE = pathlib.Path(__file__).resolve().parent\n"
                "class IsoDom(HarnessPlugin):\n"
                "    name = 'iso_dom'\n"
                "    default_theme = 'Systems'\n"
                "    default_goal = 'Isolate cycle output dir'\n"
                "    default_query = 'iso_dom'\n"
                "    awr_theme_keywords = ('Systems',)\n"
                "    editable_filename = 'cand.py'\n"
                "    primary_metric = 'score'\n"
                "    metric_direction = 'maximize'\n"
                "    def baseline_candidate_path(self): return HERE / 'cand.py'\n"
                "    def coscientist_config_path(self): return HERE / 'cosci.toml'\n"
                "    def researchclaw_config_path(self, backend='local'): return HERE / 'rc.yaml'\n"
                "    def target_harness_label(self, backend='local'): return 'iso_dom'\n"
                "    def target_repo_label(self, backend='local'): return 'iso_dom'\n"
                "    def build_synthesis_prompt(self, b, c, f): return 'synth'\n"
                "    def validate_candidate_code(self, c): return True, 'ok'\n"
                "    def stage_iteration_project(self, d, **kw):\n"
                "        d.mkdir(parents=True, exist_ok=True)\n"
                "        (d / 'main.py').write_text(\"print('score: 0.95')\\n\", encoding='utf-8')\n"
                "        return {'entry_point': 'main.py'}\n"
                "    def is_better_score(self, a, b): return a > b\n"
                "    def score_iteration(self, i, m): return IterationVerdict(ok=True, primary_score=m['score'])\n"
                "    def decide_outcome(self, m): return OutcomeVerdict(decision='PROCEED', diagnosis='ok', primary_score=m['score'])\n"
                "def get_harness(): return IsoDom()\n",
                encoding="utf-8",
            )
            plugin = load_harness(str(pdir))
            cosci_db = cosci_store / "co_scientist.db"
            compact_db = root / "compact.sqlite3"
            cconn = sqlite3.connect(str(cosci_db))
            cconn.executescript(schema_sql)
            with cconn:
                cconn.execute(
                    "INSERT INTO sessions (id, created_at, updated_at, status, research_goal, research_plan, config_snapshot, budget_tokens, budget_usd) "
                    "VALUES ('s_iso', '2026-12-05T00:00:00Z', '2026-12-05T00:01:00Z', 'done', 'Isolate cycle output dir', '{}', '{}', 1000, 1.0)"
                )
                for idx in (1, 2):
                    cconn.execute(
                        "INSERT INTO hypotheses (id, session_id, created_at, created_by, strategy, parent_ids, title, summary, full_text, artifact_path, elo, matches_played, state) "
                        "VALUES (?, 's_iso', '2026-12-05T00:00:30Z', 'generation', 'literature', '[]', ?, 'Summary', 'Body', '', ?, 2, 'in_tournament')",
                        (f"h_iso_{idx}", f"Iso Idea {idx}", 1260.0 - idx),
                    )
            cconn.close()

            fake_bin = root / "fake_bin"
            fake_bin.mkdir()
            fake_agy = fake_bin / "agy"
            fake_agy.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "for ln in sys.stdin:\n"
                "    m = json.loads(ln)\n"
                "    mid, meth = m.get('id'), m.get('method')\n"
                "    if meth == 'initialize':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'protocolVersion': 1}}) + '\\n')\n"
                "    elif meth == 'session/new':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 's1', 'models': {'currentModelId': 'gemini-4-neon-high'}}}) + '\\n')\n"
                "    elif meth == 'session/prompt':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's1', 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': '```python\\nVAL = 2.0\\n```'}}}}) + '\\n')\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn'}}) + '\\n')\n"
                "    elif meth == 'session/close':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {}}) + '\\n')\n"
                "    sys.stdout.flush()\n",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)

            cycle_dir = root / "isolated_cycle_out"
            pre_tmp = _snapshot_root_tmp()
            with mock.patch.dict(
                os.environ,
                {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"},
            ):
                cyc = run_cycle(
                    harness=plugin,
                    backend="local",
                    rounds=1,
                    ideas_per_round=2,
                    evals_per_round=2,
                    max_iterations=1,
                    reuse_untested=True,
                    fallback_awr=False,
                    db_path=compact_db,
                    cosci_db=cosci_db,
                    cycle_output_dir=cycle_dir,
                    ideate_fn=lambda *_a, **_kw: [],
                    eval_fn=evaluate_brief_with_autoresearchclaw,
                )
            post_tmp = _snapshot_root_tmp()
            self.assertEqual(post_tmp - pre_tmp, set())

            for eval_idx, ev in enumerate(cyc["rounds"][0]["evaluations"], start=1):
                expected_eval_dir = (cycle_dir / f"round_1_eval_{eval_idx}").resolve()
                self.assertEqual(pathlib.Path(ev["artifact_dir"]).resolve(), expected_eval_dir)
                self.assertTrue((expected_eval_dir / "closed_loop_summary.json").is_file())
                self.assertTrue((expected_eval_dir / "_rc_acp_cwd").is_dir())
                self.assertTrue((expected_eval_dir / "tmp" / "rc_kb").is_dir())

            # Also verify a strict eval_fn WITHOUT `output_dir` or `**kwargs` still works without TypeError
            def strict_eval_no_output_dir(
                brief: dict[str, Any],
                *,
                harness: Any,
                backend: str,
                max_iterations: int,
                epochs: int,
                train_eps: int,
                val_eps: int,
                min_free_vram_mb: int | None,
                dataset_root: str,
                allow_synthetic_dataset: bool,
                colab_gpu: str | None,
                colab_high_mem: bool | None,
                colab_session: str | None,
                colab_keep_alive: bool | None,
                colab_proxy_url: str | None,
                colab_drive_root: str | None,
                colab_account_hint: str,
                model: str,
                verify_with_codex: bool,
                db_path: pathlib.Path,
                cosci_db: pathlib.Path,
            ) -> dict[str, Any]:
                return {"item_id": brief["item_id"], "decision": "REFINE", "primary_score": 0.5}

            cconn2 = sqlite3.connect(str(cosci_db))
            with cconn2:
                cconn2.execute(
                    "INSERT INTO hypotheses (id, session_id, created_at, created_by, strategy, parent_ids, title, summary, full_text, artifact_path, elo, matches_played, state) "
                    "VALUES ('h_iso_3', 's_iso', '2026-12-05T00:00:40Z', 'generation', 'literature', '[]', 'Iso Idea 3', 'Summary', 'Body', '', 1270.0, 2, 'in_tournament')"
                )
            cconn2.close()
            cyc_strict = run_cycle(
                harness=plugin,
                backend="local",
                rounds=1,
                evals_per_round=1,
                reuse_untested=True,
                fallback_awr=False,
                db_path=compact_db,
                cosci_db=cosci_db,
                cycle_output_dir=root / "strict_cycle_out",
                ideate_fn=lambda *_a, **_kw: [],
                eval_fn=strict_eval_no_output_dir,
            )
            self.assertEqual(cyc_strict["decision_counts"]["REFINE"], 1)

            # Verify tilde `cycle_output_dir` expansion AND `round_shared_colab_session`
            # mid-round 404 recovery teardown (no `./~` in CWD, no leaked replacement `rc-*` VMs).
            (pdir / "rc.yaml").write_text(
                "project:\n  name: iso\n  mode: full-auto\n"
                "research:\n  topic: iso\n"
                "runtime:\n  timezone: UTC\n"
                "notifications:\n  channel: console\n"
                "knowledge_base:\n  backend: markdown\n  root: tmp/rc_kb\n"
                "llm:\n  provider: acp\n  primary_model: gemini-4-neon-high\n"
                "  acp:\n    agent: agy\n    transport: stdio\n    cwd: tmp/rc_acp_cwd\n"
                "experiment:\n  mode: colab_cli\n  colab_cli:\n    colab_binary: colab\n    auto_proxy: false\n",
                encoding="utf-8",
            )
            cconn3 = sqlite3.connect(str(cosci_db))
            with cconn3:
                for idx in (4, 5):
                    cconn3.execute(
                        "INSERT INTO hypotheses (id, session_id, created_at, created_by, strategy, parent_ids, title, summary, full_text, artifact_path, elo, matches_played, state) "
                        "VALUES (?, 's_iso', '2026-12-05T00:00:50Z', 'generation', 'literature', '[]', ?, 'Summary', 'Body', '', ?, 2, 'in_tournament')",
                        (f"h_iso_{idx}", f"Iso Idea {idx}", 1290.0 - idx),
                    )
            cconn3.close()

            vm_content = root / "colab_vm" / "content"
            vm_content.mkdir(parents=True)
            srv_sessions = root / "srv_sessions.json"
            srv_sessions.write_text("{}", encoding="utf-8")
            eval1_flag = root / "eval1_done.flag"
            fake_colab = fake_bin / "colab"
            fake_colab.write_text(
                f"#!{sys.executable}\n"
                "import json, pathlib, shutil, subprocess, sys\n"
                f"VM = pathlib.Path({str(vm_content)!r})\n"
                f"ST = pathlib.Path({str(srv_sessions)!r})\n"
                f"E1 = pathlib.Path({str(eval1_flag)!r})\n"
                "args = sys.argv[1:]\n"
                "idx = 0\n"
                "while idx < len(args):\n"
                "    if args[idx] in ('--auth', '--config', '-c', '--client-oauth-config'): idx += 2\n"
                "    elif args[idx] in ('--public-api', '--no-public-api'): idx += 1\n"
                "    else: break\n"
                "sub = args[idx] if idx < len(args) else ''\n"
                "if sub in ('new', 'upload', 'exec', 'stop'):\n"
                "    assert '--config' in args, f'Expected isolated --config, got {args}'\n"
                "rest = args[idx + 1:]\n"
                "sess = rest[rest.index('-s') + 1] if '-s' in rest else ''\n"
                "st = json.loads(ST.read_text(encoding='utf-8'))\n"
                "if sub == 'sessions':\n"
                "    for k in st: sys.stdout.write(f'[{k}] ep-{k} | Hardware: A100 | Shape: High-RAM | Variant: GPU\\n')\n"
                "    sys.exit(0)\n"
                "if sub == 'new':\n"
                "    st[sess] = 'alive'; ST.write_text(json.dumps(st), encoding='utf-8'); sys.exit(0)\n"
                "if sub == 'upload':\n"
                "    if sess.startswith('rc-r1-') and E1.exists():\n"
                "        sys.stderr.write('[colab] 404 Client Error: round shared session died\\n'); sys.exit(1)\n"
                "    pos = [rest[i] for i in range(len(rest)) if rest[i] not in ('-s', '--session') and (i == 0 or rest[i - 1] not in ('-s', '--session'))]\n"
                "    dst = VM / pos[1].lstrip('/').removeprefix('content/')\n"
                "    dst.parent.mkdir(parents=True, exist_ok=True); shutil.copy2(pos[0], dst); sys.exit(0)\n"
                "if sub == 'exec':\n"
                "    E1.write_text('1', encoding='utf-8')\n"
                "    f_idx = rest.index('-f') + 1\n"
                "    code = pathlib.Path(rest[f_idx]).read_text(encoding='utf-8').replace('/content', str(VM))\n"
                "    rf = VM.parent / '_r.py'; rf.write_text(code, encoding='utf-8')\n"
                "    cp = subprocess.run([sys.executable, str(rf)], cwd=str(VM), text=True, capture_output=True)\n"
                "    sys.stdout.write(cp.stdout); sys.stderr.write(cp.stderr); sys.exit(cp.returncode)\n"
                "if sub == 'stop':\n"
                "    st.pop(sess, None); ST.write_text(json.dumps(st), encoding='utf-8'); sys.exit(0)\n"
                "sys.exit(2)\n",
                encoding="utf-8",
            )
            fake_colab.chmod(0o755)

            fake_home_dir = root / "tilde_home"
            fake_home_dir.mkdir()
            scratch_cwd = root / "scratch_cwd"
            scratch_cwd.mkdir()
            prev_cwd = pathlib.Path.cwd()
            pre_tmp_colab = _snapshot_root_tmp()
            try:
                os.chdir(scratch_cwd)
                with mock.patch.dict(
                    os.environ,
                    {
                        "HOME": str(fake_home_dir),
                        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
                    },
                ):
                    cyc_colab = run_cycle(
                        harness=plugin,
                        backend="colab_cli",
                        rounds=1,
                        evals_per_round=2,
                        max_iterations=1,
                        reuse_untested=True,
                        fallback_awr=False,
                        db_path=compact_db,
                        cosci_db=cosci_db,
                        cycle_output_dir=pathlib.Path("~/tilde_cycle_out"),
                        ideate_fn=lambda *_a, **_kw: [],
                        eval_fn=evaluate_brief_with_autoresearchclaw,
                    )
            finally:
                os.chdir(prev_cwd)
            self.assertEqual(_snapshot_root_tmp() - pre_tmp_colab, set())
            self.assertFalse((scratch_cwd / "~").exists())
            self.assertEqual(cyc_colab["decision_counts"]["PROCEED"], 2)
            resolved_tilde = (fake_home_dir / "tilde_cycle_out").resolve()
            self.assertTrue((resolved_tilde / "cycle_summary.json").is_file())
            self.assertTrue((resolved_tilde / "round_1_eval_1").is_dir())
            self.assertTrue((resolved_tilde / "round_1_eval_2").is_dir())
            self.assertEqual(json.loads(srv_sessions.read_text(encoding="utf-8")), {})

    def test_robomme_doctor_check_cross_account_isolation_on_colab_cli_and_local(self) -> None:
        from unittest import mock
        import autoresearch.harnesses.robomme.plugin as robo_mod
        from autoresearch.loop_controller import _load_and_customize_rc_config

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_home = root / "home"
            gmail_md = (
                fake_home
                / "Library"
                / "CloudStorage"
                / "GoogleDrive-alpha@gmail.com"
                / "My Drive"
            )
            usc_md = (
                fake_home
                / "Library"
                / "CloudStorage"
                / "GoogleDrive-qinningx@usc.edu"
                / "My Drive"
            )
            (gmail_md / "autoresearch" / "datasets").mkdir(parents=True)
            (gmail_md / "autoresearch" / "datasets" / "robomme-proxy.tar.gz").write_bytes(
                b"gmail-tar"
            )
            usc_md.mkdir(parents=True)

            robo_p = load_harness("robomme")
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("ROBOMME_PROXY_TAR_GZ", "COLAB_DRIVE_ROOT")
            }
            with (
                mock.patch.dict(os.environ, clean_env, clear=True),
                mock.patch.object(
                    robo_mod, "DEFAULT_LOCAL_EXTRACTED_DIR", root / "no_unpacked_ds"
                ),
            ):
                # 1. colab_cli with `--colab-account-hint qinningx@usc.edu` must NOT false-positive on alpha@gmail.com
                rc_colab_usc = _load_and_customize_rc_config(
                    robo_p,
                    "colab_cli",
                    colab_account_hint="qinningx@usc.edu",
                    eval_options={"home": fake_home},
                    project_root=root / "proj_c1",
                )
                self.assertEqual(rc_colab_usc.experiment.colab_cli.bootstrap_uploads, ())
                rep_colab_usc = robo_p.doctor_check("colab_cli", rc_colab_usc)
                self.assertFalse(rep_colab_usc["local_proxy_dataset_staged"], rep_colab_usc)
                self.assertEqual(rep_colab_usc["local_proxy_dataset_tar"], "")

                # colab_cli with `alpha@gmail.com` DOES find its staged tarball
                rc_colab_gmail = _load_and_customize_rc_config(
                    robo_p,
                    "colab_cli",
                    colab_account_hint="alpha@gmail.com",
                    eval_options={"home": fake_home},
                    project_root=root / "proj_c2",
                )
                rep_colab_gmail = robo_p.doctor_check("colab_cli", rc_colab_gmail)
                self.assertTrue(rep_colab_gmail["local_proxy_dataset_staged"], rep_colab_gmail)

                # 2. local with `account_hint` or `drive_root` pointing to usc_md must NOT false-positive on alpha@gmail.com
                rc_local_usc = _load_and_customize_rc_config(
                    robo_p,
                    "local",
                    colab_account_hint="qinningx@usc.edu",
                    eval_options={"home": fake_home},
                    project_root=root / "proj_l1",
                )
                rep_local_usc = robo_p.doctor_check("local", rc_local_usc)
                self.assertFalse(rep_local_usc["local_proxy_dataset_staged"], rep_local_usc)

                rc_local_dr = _load_and_customize_rc_config(
                    robo_p,
                    "local",
                    colab_drive_root=str(usc_md),
                    eval_options={"home": fake_home},
                    project_root=root / "proj_l2",
                )
                rep_local_dr = robo_p.doctor_check("local", rc_local_dr)
                self.assertFalse(rep_local_dr["local_proxy_dataset_staged"], rep_local_dr)

                # 2b. `COLAB_DRIVE_ROOT` env var pointing to usc_md must also prevent cross-account
                # fallback on `colab_cli`, and an unrelated unpacked `DEFAULT_LOCAL_EXTRACTED_DIR`
                # must NOT false-positive a hinted `local` check for usc_md!
                foreign_unpacked = root / "foreign_unpacked_ds"
                (foreign_unpacked / "PatternLock" / "train").mkdir(parents=True)
                with (
                    mock.patch.dict(os.environ, {"COLAB_DRIVE_ROOT": str(usc_md)}),
                    mock.patch.object(robo_mod, "DEFAULT_LOCAL_EXTRACTED_DIR", foreign_unpacked),
                ):
                    rc_colab_env = _load_and_customize_rc_config(
                        robo_p,
                        "colab_cli",
                        eval_options={"home": fake_home},
                        project_root=root / "proj_c_env",
                    )
                    self.assertFalse(
                        robo_p.doctor_check("colab_cli", rc_colab_env)["local_proxy_dataset_staged"]
                    )
                    self.assertFalse(
                        robo_p.doctor_check("local", rc_local_usc)["local_proxy_dataset_staged"]
                    )

                # Once staged inside usc_md, both colab_cli and local report True for usc_md!
                usc_tar = usc_md / "autoresearch" / "datasets" / "robomme-proxy.tar.gz"
                usc_tar.parent.mkdir(parents=True, exist_ok=True)
                usc_tar.write_bytes(b"usc-tar")

                rc_colab_usc_ok = _load_and_customize_rc_config(
                    robo_p,
                    "colab_cli",
                    colab_account_hint="qinningx@usc.edu",
                    eval_options={"home": fake_home},
                    project_root=root / "proj_c3",
                )
                self.assertTrue(
                    robo_p.doctor_check("colab_cli", rc_colab_usc_ok)["local_proxy_dataset_staged"]
                )
                rep_local_usc_ok = robo_p.doctor_check("local", rc_local_usc)
                self.assertTrue(rep_local_usc_ok["local_proxy_dataset_staged"])
                self.assertEqual(
                    rep_local_usc_ok["local_proxy_dataset_tar"], str(usc_tar.resolve())
                )

    def test_failure_classification_error_retry_cap_migration_version_synthetic_isolation_and_guards(
        self,
    ) -> None:
        import io
        from unittest import mock

        from autoresearch.bootstrap_external import export_external_patches
        from autoresearch.loop_controller import (
            _classify_sandbox_failure,
            evaluate_brief_with_autoresearchclaw,
            main as loop_main,
            run_ideate,
        )
        from autoresearch.memory_index import SCHEMA_USER_VERSION

        # 1. Failure classification: Colab transport/kernel death -> 'infra'; candidate timeout -> 'candidate'
        class _StubRes:
            def __init__(
                self, rc: int, stderr: str, stdout: str = "", timed_out: bool = False
            ) -> None:
                self.returncode = rc
                self.stdout = stdout
                self.stderr = stderr
                self.timed_out = timed_out

        self.assertEqual(
            _classify_sandbox_failure(
                _StubRes(-1, "Colab transport/runner error (colab exec rc=1, missing runner metadata): RuntimeError: Connection was lost.")
            ),
            "infra",
        )
        self.assertEqual(
            _classify_sandbox_failure(
                _StubRes(1, "RuntimeError: Kernel dead before the code finished.")
            ),
            "infra",
        )
        self.assertEqual(
            _classify_sandbox_failure(
                _StubRes(1, "", stdout="[colab] Session 'rc-1' appears to be lost (404/401). Cleaning up.")
            ),
            "infra",
        )
        self.assertEqual(
            _classify_sandbox_failure(
                _StubRes(
                    -1,
                    "CANDIDATE_EXECUTION_TIMEOUT: Candidate execution timed out after 300s",
                    timed_out=True,
                )
            ),
            "candidate",
        )
        self.assertEqual(
            _classify_sandbox_failure(
                _StubRes(-1, "Colab execution exceeded outer timeout (390s)", timed_out=True)
            ),
            "infra",
        )
        self.assertEqual(
            _classify_sandbox_failure(
                _StubRes(
                    -1,
                    "Colab transport/runner error (colab exec rc=1, missing runner metadata): RuntimeError: Connection was lost.",
                    stdout="checking shape_violation and CANDIDATE_EXECUTION_TIMEOUT...",
                )
            ),
            "infra",
        )
        self.assertEqual(
            _classify_sandbox_failure(
                _StubRes(-1, "setup.sh timed out after 900s", timed_out=True)
            ),
            "infra",
        )

        # 2. `--max-iterations >= 1` validation (CLI and programmatic)
        with self.assertRaises(ValueError):
            evaluate_brief_with_autoresearchclaw({"title": "t"}, max_iterations=0)
        with self.assertRaises(ValueError):
            run_cycle(max_iterations=0)
        for bad_cmd in (
            ["evaluate", "--max-iterations", "0"],
            ["cycle", "--max-iterations", "-2"],
        ):
            with mock.patch("sys.stderr", new=io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    loop_main(bad_cmd)
                self.assertEqual(cm.exception.code, 2)

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # 3. PRAGMA user_version gates legacy backfill so multi-iteration PIVOT rows are NEVER rewritten to ERROR
            db = root / "mig_guard.sqlite3"
            c0 = open_db(db)
            ver = int(c0.execute("PRAGMA user_version").fetchone()[0])
            self.assertEqual(ver, SCHEMA_USER_VERSION)
            c0.close()

            record_empirical_outcome(
                run_id="r-multi-pivot",
                item_id="cosci:h_multi_piv",
                domain="robomme",
                backend="colab_cli",
                primary_metric_key="proxy_score",
                primary_metric_value=None,
                hypothesis_title="Multi-Iter Genuine Pivot",
                source_framework="co-scientist",
                target_repo="colab_cli:robomme",
                eval_mode="feature-proxy",
                stage15_decision="PIVOT",
                failure_diagnosis="Iteration 1 LLM synthesis error: blip; Iteration 2 failed validation: SyntaxError",
                db_path=db,
            )
            record_empirical_outcome(
                run_id="r-cand-timeout-pivot",
                item_id="cosci:h_slow_piv",
                domain="robomme",
                backend="colab_cli",
                primary_metric_key="proxy_score",
                primary_metric_value=None,
                hypothesis_title="Slow Candidate Timeout Pivot",
                source_framework="co-scientist",
                target_repo="colab_cli:robomme",
                eval_mode="feature-proxy",
                stage15_decision="PIVOT",
                failure_diagnosis="Iteration 1 execution failed on colab_cli (rc=-1): CANDIDATE_EXECUTION_TIMEOUT: Candidate execution timed out after 300s",
                db_path=db,
            )
            # Re-opening DB MUST keep both genuine PIVOT rows as PIVOT!
            c1 = open_db(db)
            decs = {
                str(r["run_id"]): str(r["stage15_decision"])
                for r in c1.execute("SELECT run_id, stage15_decision FROM empirical_runs")
            }
            c1.close()
            self.assertEqual(decs["r-multi-pivot"], "PIVOT")
            self.assertEqual(decs["r-cand-timeout-pivot"], "PIVOT")

            # Also verify on a user_version=0 legacy DB: pure infra PIVOT migrates to ERROR while multi-iter candidate PIVOT stays PIVOT
            legacy_db = root / "legacy_v0.sqlite3"
            lc = sqlite3.connect(str(legacy_db))
            lc.executescript(
                """
                CREATE TABLE empirical_runs (
                    run_id TEXT PRIMARY KEY,
                    item_id TEXT,
                    hypothesis_title TEXT NOT NULL,
                    source_framework TEXT NOT NULL,
                    target_repo TEXT NOT NULL,
                    eval_mode TEXT NOT NULL,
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
                INSERT INTO empirical_runs VALUES
                    ('leg-infra', 'cosci:h_leg_inf', 'Leg Infra', 'co-scientist', 'ssh3:/r', 'feature-proxy',
                     NULL, NULL, NULL, NULL, NULL, 'PIVOT', 'Iteration 1: RoboMME proxy dataset not found', '', '{}', '2026-12-04T00:00:00Z'),
                    ('leg-mixed', 'cosci:h_leg_mix', 'Leg Mixed', 'co-scientist', 'ssh3:/r', 'feature-proxy',
                     NULL, NULL, NULL, NULL, NULL, 'PIVOT', 'Iteration 1 LLM synthesis error: blip; Iteration 2 failed validation: SyntaxError', '', '{}', '2026-12-04T00:00:01Z'),
                    ('leg-mixed-rc1', 'cosci:h_leg_rc1', 'Leg Mixed RC1', 'co-scientist', 'ssh3:/r', 'feature-proxy',
                     NULL, NULL, NULL, NULL, NULL, 'PIVOT', 'Iteration 1 execution failed (rc=-1): SSH timed out; Iteration 2 execution failed on ssh3 (rc=1): RuntimeError: bad tensor', '', '{}', '2026-12-04T00:00:02Z');
                """
            )
            lc.close()
            lm = open_db(legacy_db)
            leg_decs = {
                str(r["run_id"]): str(r["stage15_decision"])
                for r in lm.execute("SELECT run_id, stage15_decision FROM empirical_runs")
            }
            self.assertEqual(int(lm.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_USER_VERSION)
            lm.close()
            self.assertEqual(leg_decs["leg-infra"], "ERROR")
            self.assertEqual(leg_decs["leg-mixed"], "PIVOT")
            self.assertEqual(leg_decs["leg-mixed-rc1"], "PIVOT")

            # 4. Bounded ERROR retry cap prevents perpetually erroring top-Elo hypothesis from starving cycles
            schema_sql = (
                ROOT / "external" / "co-scientist" / "co_scientist" / "storage" / "schema.sql"
            ).read_text(encoding="utf-8")
            cosci_db = root / "cosci_cap.db"
            cc = sqlite3.connect(str(cosci_db))
            cc.executescript(schema_sql)
            with cc:
                cc.execute(
                    "INSERT INTO sessions (id, created_at, updated_at, status, research_goal, research_plan, config_snapshot, budget_tokens, budget_usd) "
                    "VALUES ('s_cap', '2026-12-05T00:00:00Z', '2026-12-05T00:01:00Z', 'done', 'RoboMME VLA memory', '{}', '{}', 1000, 1.0)"
                )
                cc.execute(
                    "INSERT INTO hypotheses (id, session_id, created_at, created_by, strategy, parent_ids, title, summary, full_text, artifact_path, elo, matches_played, state) "
                    "VALUES ('h_flaky', 's_cap', '2026-12-05T00:00:10Z', 'generation', 'literature', '[]', 'Flaky Top VLA', 'Summary', 'Body', '', 1400.0, 4, 'in_tournament'), "
                    "('h_next', 's_cap', '2026-12-05T00:00:20Z', 'generation', 'literature', '[]', 'Next VLA', 'Summary', 'Body', '', 1300.0, 3, 'in_tournament')"
                )
            cc.close()
            cap_db = root / "cap_mem.sqlite3"
            for i in range(1, 3):
                record_empirical_outcome(
                    run_id=f"r-flaky-err-{i}",
                    item_id="cosci:h_flaky",
                    domain="robomme",
                    backend="ssh3",
                    hypothesis_title="Flaky Top VLA",
                    source_framework="co-scientist",
                    target_repo="ssh3:/r",
                    eval_mode="feature-proxy",
                    stage15_decision="ERROR",
                    failure_diagnosis="SSH timed out",
                    db_path=cap_db,
                )
            # 2 ERRORs (< default cap 3) -> still retryable
            before_cap = export_from_coscientist(
                cosci_db, limit=5, only_untested=True, compact_db=cap_db, harness="robomme"
            )
            self.assertEqual([b["item_id"] for b in before_cap], ["cosci:h_flaky", "cosci:h_next"])
            # 3rd ERROR hits default cap 3 -> excluded so h_next runs!
            record_empirical_outcome(
                run_id="r-flaky-err-3",
                item_id="cosci:h_flaky",
                domain="robomme",
                backend="ssh3",
                hypothesis_title="Flaky Top VLA",
                source_framework="co-scientist",
                target_repo="ssh3:/r",
                eval_mode="feature-proxy",
                stage15_decision="ERROR",
                failure_diagnosis="SSH timed out",
                db_path=cap_db,
            )
            after_cap = export_from_coscientist(
                cosci_db, limit=5, only_untested=True, compact_db=cap_db, harness="robomme"
            )
            self.assertEqual([b["item_id"] for b in after_cap], ["cosci:h_next"])

            # Same ERROR retry cap applies to AwR candidates
            ledger_awr = root / "awr_cap.tsv"
            ledger_awr.write_text(
                "date\tsource\ttheme\tidea\tverdict\treason\toverlap\tcategory\n"
                "2026-12-01\thunt\tVLA - Architecture\tFlaky AwR VLA idea\taccept-w-rev\tR\tlow\tcat\n",
                encoding="utf-8",
            )
            awr_dir = root / "awr_cap_dir"
            awr_dir.mkdir()
            (awr_dir / "r000002.md").write_text(
                "Status: ready\nOriginal Idea: Flaky AwR VLA idea\n\n## Revised Idea\nBody\n",
                encoding="utf-8",
            )
            build_compact_index(db_path=cap_db, ledger_path=ledger_awr, awr_dir=awr_dir)
            for i in range(1, 4):
                record_empirical_outcome(
                    run_id=f"r-awr-err-{i}",
                    item_id="ledger:r000002",
                    domain="robomme",
                    backend="ssh3",
                    hypothesis_title="Flaky AwR VLA idea",
                    source_framework="ai-ideas-awr",
                    target_repo="ssh3:/r",
                    eval_mode="feature-proxy",
                    stage15_decision="ERROR",
                    failure_diagnosis="SSH timed out",
                    db_path=cap_db,
                )
            self.assertEqual(
                list_untested_awr_candidates(db_path=cap_db, limit=5, harness="robomme"), []
            )

            # 5. `--allow-synthetic-dataset` MUST skip production compact_memory and Co-Scientist writebacks
            pdir = root / "synth_dom"
            pdir.mkdir()
            (pdir / "cand.py").write_text("VAL = 1.0\n", encoding="utf-8")
            (pdir / "cosci.toml").write_text(
                f'[storage]\ndata_dir = "{root.as_posix()}"\n', encoding="utf-8"
            )
            (pdir / "rc.yaml").write_text(
                "project:\n  name: synth\n  mode: full-auto\n"
                "research:\n  topic: synth\n"
                "runtime:\n  timezone: UTC\n"
                "notifications:\n  channel: console\n"
                "knowledge_base:\n  backend: markdown\n  root: tmp/rc_kb\n"
                "llm:\n  provider: acp\n  primary_model: gemini-4-neon-high\n"
                "  acp:\n    agent: agy\n    transport: stdio\n"
                "experiment:\n  mode: sandbox\n",
                encoding="utf-8",
            )
            (pdir / "plugin.py").write_text(
                "import pathlib\n"
                "from autoresearch.harnesses.base import HarnessPlugin, IterationVerdict, OutcomeVerdict\n"
                "HERE = pathlib.Path(__file__).resolve().parent\n"
                "class SynthDom(HarnessPlugin):\n"
                "    name = 'synth_dom'\n"
                "    default_theme = 'Systems'\n"
                "    default_goal = 'Synth test'\n"
                "    default_query = 'synth'\n"
                "    awr_theme_keywords = ('Systems',)\n"
                "    editable_filename = 'cand.py'\n"
                "    primary_metric = 'score'\n"
                "    metric_direction = 'maximize'\n"
                "    def baseline_candidate_path(self): return HERE / 'cand.py'\n"
                "    def coscientist_config_path(self): return HERE / 'cosci.toml'\n"
                "    def researchclaw_config_path(self, backend='local'): return HERE / 'rc.yaml'\n"
                "    def target_harness_label(self, backend='local'): return 'synth_dom'\n"
                "    def target_repo_label(self, backend='local'): return 'synth_dom'\n"
                "    def build_synthesis_prompt(self, b, c, f): return 'synth'\n"
                "    def validate_candidate_code(self, c): return True, 'ok'\n"
                "    def stage_iteration_project(self, d, **kw):\n"
                "        d.mkdir(parents=True, exist_ok=True)\n"
                "        (d / 'main.py').write_text(\"print('score: 0.99')\\n\", encoding='utf-8')\n"
                "        return {'entry_point': 'main.py'}\n"
                "    def is_better_score(self, a, b): return a > b\n"
                "    def score_iteration(self, i, m): return IterationVerdict(ok=True, primary_score=m['score'])\n"
                "    def decide_outcome(self, m): return OutcomeVerdict(decision='PROCEED', diagnosis='ok', primary_score=m['score'])\n"
                "def get_harness(): return SynthDom()\n",
                encoding="utf-8",
            )
            synth_plugin = load_harness(str(pdir))
            fake_bin = root / "fake_synth_bin"
            fake_bin.mkdir()
            fake_agy = fake_bin / "agy"
            fake_agy.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "for ln in sys.stdin:\n"
                "    m = json.loads(ln)\n"
                "    mid, meth = m.get('id'), m.get('method')\n"
                "    if meth == 'initialize':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'protocolVersion': 1}}) + '\\n')\n"
                "    elif meth == 'session/new':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 's1', 'models': {'currentModelId': 'gemini-4-neon-high'}}}) + '\\n')\n"
                "    elif meth == 'session/prompt':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's1', 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': '```python\\nVAL = 2.0\\n```'}}}}) + '\\n')\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn'}}) + '\\n')\n"
                "    elif meth == 'session/close':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {}}) + '\\n')\n"
                "    sys.stdout.flush()\n",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)

            synth_mem = root / "synth_prod_mem.sqlite3"
            open_db(synth_mem).close()
            synth_out = root / "synth_out"
            with mock.patch.dict(
                os.environ,
                {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"},
            ):
                res_synth = evaluate_brief_with_autoresearchclaw(
                    {"item_id": "cosci:h_next", "title": "Next VLA", "statement": "S", "mechanism": "M"},
                    harness=synth_plugin,
                    backend="local",
                    max_iterations=1,
                    allow_synthetic_dataset=True,
                    db_path=synth_mem,
                    cosci_db=cosci_db,
                    output_dir=synth_out,
                )
            self.assertEqual(res_synth["decision"], "PROCEED")
            self.assertTrue(res_synth["synthetic_dataset_allowed"])
            self.assertTrue(res_synth["memory_writeback"]["skipped"])
            self.assertTrue(res_synth["coscientist_writeback"]["skipped"])
            self.assertTrue((synth_out / "closed_loop_summary.json").is_file())
            sm = open_db(synth_mem)
            self.assertEqual(sm.execute("SELECT COUNT(*) FROM empirical_runs").fetchone()[0], 0)
            self.assertEqual(sm.execute("SELECT COUNT(*) FROM memory_items").fetchone()[0], 0)
            sm.close()
            cc_chk = sqlite3.connect(str(cosci_db))
            self.assertEqual(
                cc_chk.execute("SELECT state FROM hypotheses WHERE id = 'h_next'").fetchone()[0],
                "in_tournament",
            )
            self.assertEqual(
                cc_chk.execute("SELECT COUNT(*) FROM system_feedback").fetchone()[0], 0
            )
            cc_chk.close()

            # 6. Round-shared Colab `stop_named_session` failure preserves round state file and prints warning
            (pdir / "rc.yaml").write_text(
                "project:\n  name: synth\n  mode: full-auto\n"
                "research:\n  topic: synth\n"
                "runtime:\n  timezone: UTC\n"
                "notifications:\n  channel: console\n"
                "knowledge_base:\n  backend: markdown\n  root: tmp/rc_kb\n"
                "llm:\n  provider: acp\n  primary_model: gemini-4-neon-high\n"
                "  acp:\n    agent: agy\n    transport: stdio\n"
                "experiment:\n  mode: colab_cli\n  colab_cli:\n    colab_binary: colab\n    auto_proxy: false\n",
                encoding="utf-8",
            )
            vm_c = root / "round_fail_vm" / "content"
            vm_c.mkdir(parents=True)
            fake_colab_failstop = fake_bin / "colab"
            fake_colab_failstop.write_text(
                f"#!{sys.executable}\n"
                "import json, pathlib, shutil, subprocess, sys\n"
                f"VM = pathlib.Path({str(vm_c)!r})\n"
                "args = sys.argv[1:]\n"
                "cfg_arg = ''\n"
                "idx = 0\n"
                "while idx < len(args):\n"
                "    if args[idx] in ('--config', '-c'): cfg_arg = args[idx + 1]; idx += 2\n"
                "    elif args[idx] in ('--auth', '--client-oauth-config'): idx += 2\n"
                "    elif args[idx] in ('--public-api', '--no-public-api'): idx += 1\n"
                "    else: break\n"
                "sub = args[idx] if idx < len(args) else ''\n"
                "rest = args[idx + 1:]\n"
                "sess = rest[rest.index('-s') + 1] if '-s' in rest else ''\n"
                "if sub == 'sessions': sys.exit(0)\n"
                "if sub == 'new':\n"
                "    if cfg_arg: pathlib.Path(cfg_arg).write_text(json.dumps({sess: 'alive'}), encoding='utf-8')\n"
                "    sys.exit(0)\n"
                "if sub == 'upload':\n"
                "    pos = [rest[i] for i in range(len(rest)) if rest[i] not in ('-s', '--session') and (i == 0 or rest[i - 1] not in ('-s', '--session'))]\n"
                "    dst = VM / pos[1].lstrip('/').removeprefix('content/')\n"
                "    dst.parent.mkdir(parents=True, exist_ok=True); shutil.copy2(pos[0], dst); sys.exit(0)\n"
                "if sub == 'exec':\n"
                "    f_idx = rest.index('-f') + 1\n"
                "    code = pathlib.Path(rest[f_idx]).read_text(encoding='utf-8').replace('/content', str(VM))\n"
                "    rf = VM.parent / '_r.py'; rf.write_text(code, encoding='utf-8')\n"
                "    cp = subprocess.run([sys.executable, str(rf)], cwd=str(VM), text=True, capture_output=True)\n"
                "    sys.stdout.write(cp.stdout); sys.stderr.write(cp.stderr); sys.exit(cp.returncode)\n"
                "if sub == 'stop':\n"
                "    sys.stderr.write('[colab] 503 Service Unavailable during unassign\\n')\n"
                "    sys.exit(1)\n"
                "sys.exit(2)\n",
                encoding="utf-8",
            )
            fake_colab_failstop.chmod(0o755)
            cc_fs = sqlite3.connect(str(cosci_db))
            with cc_fs:
                cc_fs.execute(
                    "INSERT INTO sessions (id, created_at, updated_at, status, research_goal, research_plan, config_snapshot, budget_tokens, budget_usd) "
                    "VALUES ('s_syn', '2026-12-05T00:00:00Z', '2026-12-05T00:01:00Z', 'done', 'Synth test', '{}', '{}', 1000, 1.0)"
                )
                for idx in (1, 2):
                    cc_fs.execute(
                        "INSERT INTO hypotheses (id, session_id, created_at, created_by, strategy, parent_ids, title, summary, full_text, artifact_path, elo, matches_played, state) "
                        "VALUES (?, 's_syn', '2026-12-05T00:00:30Z', 'generation', 'literature', '[]', ?, 'Summary', 'Body', '', ?, 2, 'in_tournament')",
                        (f"h_fs_{idx}", f"FailStop {idx}", 1350.0 - idx),
                    )
            cc_fs.close()
            cyc_fs_dir = root / "cyc_failstop"
            err_buf = io.StringIO()
            with (
                mock.patch.dict(
                    os.environ,
                    {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"},
                ),
                mock.patch("sys.stderr", new=err_buf),
            ):
                cyc_fs = run_cycle(
                    harness=synth_plugin,
                    backend="colab_cli",
                    rounds=1,
                    evals_per_round=2,
                    max_iterations=1,
                    reuse_untested=True,
                    fallback_awr=False,
                    db_path=synth_mem,
                    cosci_db=cosci_db,
                    cycle_output_dir=cyc_fs_dir,
                    ideate_fn=lambda *_a, **_kw: [],
                    eval_fn=evaluate_brief_with_autoresearchclaw,
                )
            preserved_sf = cyc_fs_dir / f"_round_{cyc_fs['cycle_id']}_1_colab_sessions.json"
            self.assertTrue(preserved_sf.is_file(), "Round state file must be preserved when colab stop fails")
            self.assertIn("failed to stop round-shared Colab session", err_buf.getvalue())

            # 6b. Verify evaluate_brief_with_autoresearchclaw forwards sandbox._pending_stop_sessions
            # into colab_session_tracker so failed-stop timed-out fallback sessions are never dropped
            # before run_cycle unlinks the round state file.
            tracker_probe: list[str] = []

            class _StubPendingSb:
                def __init__(self) -> None:
                    self._provisioned_sessions = ["rc-ok-1"]
                    self._pending_stop_sessions = ["rc-timedout-pending"]

                def run_project(self, *_a: Any, **_kw: Any) -> Any:
                    res = _StubRes(0, "", stdout="score: 0.99\n")
                    res.elapsed_sec = 0.1
                    res.metrics = {"score": 0.99}
                    return res

                def close(self) -> None:
                    return None

            with (
                mock.patch.dict(
                    os.environ,
                    {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"},
                ),
                mock.patch(
                    "researchclaw.experiment.factory.create_sandbox",
                    return_value=_StubPendingSb(),
                ),
            ):
                evaluate_brief_with_autoresearchclaw(
                    {"item_id": "cosci:h_next", "title": "Pending Tracker", "statement": "S", "mechanism": "M"},
                    harness=synth_plugin,
                    backend="colab_cli",
                    max_iterations=1,
                    allow_synthetic_dataset=True,
                    colab_session_tracker=tracker_probe,
                    db_path=synth_mem,
                    cosci_db=cosci_db,
                    output_dir=root / "pending_tracker_out",
                )
            self.assertIn("rc-ok-1", tracker_probe)
            self.assertIn("rc-timedout-pending", tracker_probe)

            # 7. `run_ideate` terminates spawned process group on KeyboardInterrupt
            killed_pgs: list[tuple[int, int]] = []

            class _FakeProc:
                pid = 424242

                def wait(self, timeout: float | None = None) -> int:
                    if not killed_pgs:
                        raise KeyboardInterrupt()
                    return -15

                def poll(self) -> int | None:
                    return None if not killed_pgs else -15

            with (
                mock.patch("subprocess.Popen", return_value=_FakeProc()),
                mock.patch(
                    "os.killpg",
                    side_effect=lambda pgid, sig: killed_pgs.append((pgid, int(sig))),
                ),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    run_ideate(
                        "Test Ctrl-C cleanup",
                        harness=synth_plugin,
                        cosci_db=root / "co_scientist.db",
                        compact_db=synth_mem,
                    )
            self.assertTrue(any(pgid == 424242 for pgid, _ in killed_pgs), killed_pgs)

            # 8. `export_external_patches` checks all repos exist BEFORE deleting tracked overlays
            fake_patch_root = root / "tracked_patches"
            existing_ov = fake_patch_root / "overlays" / "co-scientist" / "keep_me.py"
            existing_ov.parent.mkdir(parents=True)
            existing_ov.write_text("# must survive missing source repo\n", encoding="utf-8")
            with self.assertRaises(FileNotFoundError):
                export_external_patches(
                    source_root=root / "empty_source_root",
                    patch_root=fake_patch_root,
                )
            self.assertTrue(existing_ov.is_file())
            self.assertFalse((fake_patch_root / ".overlays_staging").exists())

    def test_colab_session_tracker_separation_cycle_state_isolation_cli_retry_cap_and_close_resilience(
        self,
    ) -> None:
        import io
        from unittest import mock

        from autoresearch import export_experiment_brief as eeb_mod
        from autoresearch import loop_controller as lc_mod
        from autoresearch.loop_controller import evaluate_brief_with_autoresearchclaw

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # Build a tiny synth plugin + fake agy binary
            pdir = root / "dom2"
            pdir.mkdir()
            (pdir / "cand.py").write_text("VAL = 1.0\n", encoding="utf-8")
            (pdir / "cosci.toml").write_text(
                f'[storage]\ndata_dir = "{root.as_posix()}"\n', encoding="utf-8"
            )
            (pdir / "rc.yaml").write_text(
                "project:\n  name: dom2\n  mode: full-auto\n"
                "research:\n  topic: dom2\n"
                "runtime:\n  timezone: UTC\n"
                "notifications:\n  channel: console\n"
                "knowledge_base:\n  backend: markdown\n  root: tmp/rc_kb\n"
                "llm:\n  provider: acp\n  primary_model: gemini-4-neon-high\n"
                "  acp:\n    agent: agy\n    transport: stdio\n"
                "experiment:\n  mode: colab_cli\n  colab_cli:\n    colab_binary: colab\n    auto_proxy: false\n",
                encoding="utf-8",
            )
            (pdir / "plugin.py").write_text(
                "import pathlib\n"
                "from autoresearch.harnesses.base import HarnessPlugin, IterationVerdict, OutcomeVerdict\n"
                "HERE = pathlib.Path(__file__).resolve().parent\n"
                "class Dom2(HarnessPlugin):\n"
                "    name = 'dom2'\n"
                "    default_theme = 'Systems'\n"
                "    default_goal = 'Dom2 test'\n"
                "    default_query = 'systems memory'\n"
                "    awr_theme_keywords = ('Systems',)\n"
                "    editable_filename = 'cand.py'\n"
                "    primary_metric = 'score'\n"
                "    metric_direction = 'maximize'\n"
                "    def baseline_candidate_path(self): return HERE / 'cand.py'\n"
                "    def coscientist_config_path(self): return HERE / 'cosci.toml'\n"
                "    def researchclaw_config_path(self, backend='colab_cli'): return HERE / 'rc.yaml'\n"
                "    def target_harness_label(self, backend='colab_cli'): return 'dom2'\n"
                "    def target_repo_label(self, backend='colab_cli'): return 'dom2'\n"
                "    def build_synthesis_prompt(self, b, c, f): return 'dom2'\n"
                "    def validate_candidate_code(self, c): return True, 'ok'\n"
                "    def stage_iteration_project(self, d, **kw):\n"
                "        d.mkdir(parents=True, exist_ok=True)\n"
                "        (d / 'main.py').write_text(\"print('score: 0.99')\\n\", encoding='utf-8')\n"
                "        return {'entry_point': 'main.py'}\n"
                "    def is_better_score(self, a, b): return a > b\n"
                "    def score_iteration(self, i, m): return IterationVerdict(ok=True, primary_score=m['score'])\n"
                "    def decide_outcome(self, m): return OutcomeVerdict(decision='PROCEED', diagnosis='ok', primary_score=m['score'])\n"
                "def get_harness(): return Dom2()\n",
                encoding="utf-8",
            )
            dom2_plugin = load_harness(str(pdir))
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_agy = fake_bin / "agy"
            fake_agy.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "for ln in sys.stdin:\n"
                "    m = json.loads(ln)\n"
                "    mid, meth = m.get('id'), m.get('method')\n"
                "    if meth == 'initialize':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'protocolVersion': 1}}) + '\\n')\n"
                "    elif meth == 'session/new':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 's1', 'models': {'currentModelId': 'gemini-4-neon-high'}}}) + '\\n')\n"
                "    elif meth == 'session/prompt':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's1', 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': '```python\\nVAL = 2.0\\n```'}}}}) + '\\n')\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn'}}) + '\\n')\n"
                "    elif meth == 'session/close':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {}}) + '\\n')\n"
                "    sys.stdout.flush()\n",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)

            schema_sql = (
                ROOT / "external" / "co-scientist" / "co_scientist" / "storage" / "schema.sql"
            ).read_text(encoding="utf-8")
            cosci_db = root / "co_scientist.db"
            cc = sqlite3.connect(str(cosci_db))
            cc.executescript(schema_sql)
            with cc:
                cc.execute(
                    "INSERT INTO sessions (id, created_at, updated_at, status, research_goal, research_plan, config_snapshot, budget_tokens, budget_usd) "
                    "VALUES ('s_d2', '2026-12-05T00:00:00Z', '2026-12-05T00:01:00Z', 'done', 'Dom2 test', '{}', '{}', 1000, 1.0)"
                )
                for idx in range(1, 5):
                    cc.execute(
                        "INSERT INTO hypotheses (id, session_id, created_at, created_by, strategy, parent_ids, title, summary, full_text, artifact_path, elo, matches_played, state) "
                        "VALUES (?, 's_d2', '2026-12-05T00:00:30Z', 'generation', 'literature', '[]', ?, 'Summary', 'Body', '', ?, 2, 'in_tournament')",
                        (f"h_d2_{idx}", f"Dom2 Hyp {idx}", 1400.0 - idx),
                    )
            cc.close()
            mem_db = root / "dom2_mem.sqlite3"
            open_db(mem_db).close()

            # 1. Serious #2a: `run_cycle` keeps active reusable provisioned sessions strictly separate
            # from pending-stop sessions: eval 2 MUST receive the healthy active session (NEVER the
            # pending-stop session), while `finally:` stops BOTH active and pending-stop sessions!
            seen_sessions_passed: list[str] = []
            stopped_in_finally: list[str] = []
            eval_call_num = {"n": 0}

            class _StubRes2:
                def __init__(self) -> None:
                    self.returncode = 0
                    self.stdout = "score: 0.99\n"
                    self.stderr = ""
                    self.elapsed_sec = 0.1
                    self.timed_out = False
                    self.metrics = {"score": 0.99}

            class _StubMixSb:
                def __init__(self, exp_cfg: Any, _wd: Any) -> None:
                    eval_call_num["n"] += 1
                    seen_sessions_passed.append(str(exp_cfg.colab_cli.session_name))
                    if eval_call_num["n"] == 1:
                        self._active_session = "rc-healthy-a100"
                        self._provisioned_sessions = ["rc-healthy-a100"]
                        self._pending_stop_sessions = ["rc-timedout-h100"]
                    else:
                        self._active_session = str(exp_cfg.colab_cli.session_name)
                        self._provisioned_sessions = []
                        self._pending_stop_sessions = []

                def run_project(self, *_a: Any, **_kw: Any) -> Any:
                    return _StubRes2()

                def close(self) -> None:
                    # Simulate ColabCliSandbox.close() clearing _active_session
                    self._active_session = None

            shared_out_dir = root / "shared_cycle_out"
            with (
                mock.patch.dict(
                    os.environ,
                    {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"},
                ),
                mock.patch(
                    "researchclaw.experiment.factory.create_sandbox",
                    side_effect=_StubMixSb,
                ),
                mock.patch(
                    "researchclaw.experiment.colab_cli_sandbox.ColabCliSandbox.stop_named_session",
                    side_effect=lambda _cfg, s: (stopped_in_finally.append(s) or False),
                ),
            ):
                cyc1 = run_cycle(
                    harness=dom2_plugin,
                    backend="colab_cli",
                    rounds=1,
                    evals_per_round=2,
                    max_iterations=1,
                    reuse_untested=True,
                    fallback_awr=False,
                    db_path=mem_db,
                    cosci_db=cosci_db,
                    cycle_output_dir=shared_out_dir,
                    ideate_fn=lambda *_a, **_kw: [],
                    eval_fn=evaluate_brief_with_autoresearchclaw,
                )

            self.assertEqual(len(seen_sessions_passed), 2)
            self.assertEqual(
                seen_sessions_passed[1],
                "rc-healthy-a100",
                f"eval 2 must reuse healthy active session, not pending-stop: {seen_sessions_passed}",
            )
            self.assertIn("rc-healthy-a100", stopped_in_finally)
            self.assertIn("rc-timedout-h100", stopped_in_finally)

            # 2. Serious #2b: Preserved round state file includes `cycle_id`, so a second cycle
            # reusing the SAME `--output-dir` NEVER deletes cycle 1's preserved state file!
            cyc1_sf = shared_out_dir / f"_round_{cyc1['cycle_id']}_1_colab_sessions.json"
            cyc1_sf.write_text('{"rc-timedout-h100": "ep-preserved"}\n', encoding="utf-8")
            with (
                mock.patch.dict(
                    os.environ,
                    {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"},
                ),
                mock.patch(
                    "researchclaw.experiment.factory.create_sandbox",
                    side_effect=_StubMixSb,
                ),
                mock.patch(
                    "researchclaw.experiment.colab_cli_sandbox.ColabCliSandbox.stop_named_session",
                    return_value=True,
                ),
            ):
                cyc2 = run_cycle(
                    harness=dom2_plugin,
                    backend="colab_cli",
                    rounds=1,
                    evals_per_round=2,
                    max_iterations=1,
                    reuse_untested=True,
                    fallback_awr=False,
                    db_path=mem_db,
                    cosci_db=cosci_db,
                    cycle_output_dir=shared_out_dir,
                    ideate_fn=lambda *_a, **_kw: [],
                    eval_fn=evaluate_brief_with_autoresearchclaw,
                )
            self.assertNotEqual(cyc1["cycle_id"], cyc2["cycle_id"])
            self.assertTrue(
                cyc1_sf.is_file(),
                "Cycle 2 reusing --output-dir MUST NOT delete cycle 1's preserved state file",
            )
            cyc2_sf = shared_out_dir / f"_round_{cyc2['cycle_id']}_1_colab_sessions.json"
            self.assertFalse(cyc2_sf.exists())

            # 3. Minor #7c: `sandbox.close()` and tracker recording STILL execute even if `acp.close()` raises!
            sb_closed_flag = {"closed": False, "ran": False}
            tracker_dict: dict[str, list[str]] = {
                "active_sessions": [],
                "pending_stop_sessions": [],
            }

            class _RaisingCloseSb:
                def __init__(self) -> None:
                    self._active_session = "rc-survives-acp-err"
                    self._provisioned_sessions = ["rc-survives-acp-err"]
                    self._pending_stop_sessions = ["rc-dead-err"]

                def run_project(self, *_a: Any, **_kw: Any) -> Any:
                    sb_closed_flag["ran"] = True
                    return _StubRes2()

                def close(self) -> None:
                    sb_closed_flag["closed"] = True
                    self._active_session = None

            from researchclaw.llm.acp_client import ACPClient as _RealACPClient

            _orig_acp_close = _RealACPClient.close

            def _boom_after_run(self_acp: Any) -> None:
                if sb_closed_flag["ran"]:
                    _orig_acp_close(self_acp)
                    raise RuntimeError("boom in acp.close")
                _orig_acp_close(self_acp)

            with (
                mock.patch.dict(
                    os.environ,
                    {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"},
                ),
                mock.patch(
                    "researchclaw.experiment.factory.create_sandbox",
                    return_value=_RaisingCloseSb(),
                ),
                mock.patch.object(
                    _RealACPClient,
                    "close",
                    autospec=True,
                    side_effect=_boom_after_run,
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "boom in acp.close"):
                    evaluate_brief_with_autoresearchclaw(
                        {"item_id": "cosci:h_d2_1", "title": "Close Guard", "statement": "S", "mechanism": "M"},
                        harness=dom2_plugin,
                        backend="colab_cli",
                        max_iterations=1,
                        allow_synthetic_dataset=True,
                        colab_session_tracker=tracker_dict,
                        db_path=mem_db,
                        cosci_db=cosci_db,
                        output_dir=root / "close_guard_out",
                    )
            self.assertTrue(sb_closed_flag["ran"])
            self.assertTrue(sb_closed_flag["closed"])
            self.assertEqual(tracker_dict["active_sessions"], ["rc-survives-acp-err"])
            self.assertEqual(tracker_dict["pending_stop_sessions"], ["rc-dead-err"])

            # 4. Serious #5: CLI `export_experiment_brief` & `loop_controller evaluate` MUST NOT bypass
            # `only_untested` / `DEFAULT_MAX_ERROR_RETRIES = 3` via unfiltered `export_from_compact_memory()`,
            # while explicit `--query` still returns matching entries.
            awr_cap_db = root / "cli_cap.sqlite3"
            ledger_cli = root / "cli_ledger.tsv"
            ledger_cli.write_text(
                "date\tsource\ttheme\tidea\tverdict\treason\toverlap\tcategory\n"
                "2026-12-01\thunt\tVLA - Architecture\tTested VLA episodic slot\taccept-w-rev\tR\tlow\tcat\n"
                "2026-12-02\thunt\tVLA - Architecture\tCapped ERROR VLA episodic slot\taccept-w-rev\tR\tlow\tcat\n",
                encoding="utf-8",
            )
            awr_cli_dir = root / "awr_cli"
            awr_cli_dir.mkdir()
            (awr_cli_dir / "r000002.md").write_text(
                "Status: ready\nOriginal Idea: Tested VLA episodic slot\n\n## Revised Idea\nVLA episodic memory\n",
                encoding="utf-8",
            )
            (awr_cli_dir / "r000003.md").write_text(
                "Status: ready\nOriginal Idea: Capped ERROR VLA episodic slot\n\n## Revised Idea\nVLA episodic memory\n",
                encoding="utf-8",
            )
            build_compact_index(db_path=awr_cap_db, ledger_path=ledger_cli, awr_dir=awr_cli_dir)
            record_empirical_outcome(
                run_id="r-cli-tested",
                item_id="ledger:r000002",
                domain="robomme",
                backend="ssh3",
                hypothesis_title="Tested VLA episodic slot",
                source_framework="ai-ideas-awr",
                target_repo="ssh3:/r",
                eval_mode="feature-proxy",
                stage15_decision="PIVOT",
                failure_diagnosis="low score",
                db_path=awr_cap_db,
            )
            for idx in range(1, 4):
                record_empirical_outcome(
                    run_id=f"r-cli-err-{idx}",
                    item_id="ledger:r000003",
                    domain="robomme",
                    backend="ssh3",
                    hypothesis_title="Capped ERROR VLA episodic slot",
                    source_framework="ai-ideas-awr",
                    target_repo="ssh3:/r",
                    eval_mode="feature-proxy",
                    stage15_decision="ERROR",
                    failure_diagnosis="SSH timed out",
                    db_path=awr_cap_db,
                )

            self.assertEqual(
                export_from_compact_memory(
                    "VLA episodic memory",
                    db_path=awr_cap_db,
                    only_untested=True,
                    max_error_retries=3,
                    harness="robomme",
                ),
                [],
            )

            # Test both CLI entry points with patched compact DB (no `--query` -> empty / SystemExit; explicit `--query` -> returns hits)
            def _list_awr_patched(**kw: Any) -> list[dict[str, Any]]:
                kw.setdefault("db_path", awr_cap_db)
                return list_untested_awr_candidates(**kw)

            def _export_cm_patched(query: str | None = None, **kw: Any) -> list[dict[str, Any]]:
                kw.setdefault("db_path", awr_cap_db)
                return export_from_compact_memory(query, **kw)

            buf_noq = io.StringIO()
            with (
                mock.patch.object(eeb_mod, "list_untested_awr_candidates", side_effect=_list_awr_patched),
                mock.patch.object(eeb_mod, "export_from_compact_memory", side_effect=_export_cm_patched),
                mock.patch("sys.stdout", new=buf_noq),
            ):
                rc_eeb = eeb_mod.main(["--source", "awr", "--harness", "robomme"])
            self.assertEqual(rc_eeb, 0)
            self.assertEqual(json.loads(buf_noq.getvalue()), [])

            buf_withq = io.StringIO()
            with (
                mock.patch.object(eeb_mod, "list_untested_awr_candidates", side_effect=_list_awr_patched),
                mock.patch.object(eeb_mod, "export_from_compact_memory", side_effect=_export_cm_patched),
                mock.patch("sys.stdout", new=buf_withq),
            ):
                rc_eeb_q = eeb_mod.main(
                    ["--source", "awr", "--harness", "robomme", "--query", "VLA episodic memory"]
                )
            self.assertEqual(rc_eeb_q, 0)
            self.assertGreaterEqual(len(json.loads(buf_withq.getvalue())), 1)

            with (
                mock.patch.object(lc_mod, "list_untested_awr_candidates", side_effect=_list_awr_patched),
                mock.patch.object(lc_mod, "export_from_compact_memory", side_effect=_export_cm_patched),
            ):
                with self.assertRaises(SystemExit) as cm_eval:
                    lc_mod.main(["evaluate", "--source", "awr", "--harness", "robomme"])
            self.assertIn("No candidate briefs found", str(cm_eval.exception))

            # 5. Minor #7b: `apply_external_patches` handles relative `patch_root` via `.resolve()`
            rel_work = root / "rel_apply_test"
            fake_repo = rel_work / "external" / "mini"
            fake_repo.mkdir(parents=True)
            subprocess.run(["git", "-C", str(fake_repo), "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(fake_repo), "config", "user.email", "t@t.com"], check=True)
            subprocess.run(["git", "-C", str(fake_repo), "config", "user.name", "T"], check=True)
            (fake_repo / "a.txt").write_text("hello\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(fake_repo), "add", "a.txt"], check=True)
            subprocess.run(["git", "-C", str(fake_repo), "commit", "-m", "init"], check=True, capture_output=True)
            base_sha = subprocess.run(
                ["git", "-C", str(fake_repo), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            (fake_repo / "a.txt").write_text("hello patched\n", encoding="utf-8")
            patch_txt = subprocess.run(
                ["git", "-C", str(fake_repo), "diff", "--binary", base_sha, "--"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            import hashlib

            patched_sha = hashlib.sha256((fake_repo / "a.txt").read_bytes()).hexdigest()
            subprocess.run(["git", "-C", str(fake_repo), "checkout", "--", "a.txt"], check=True)

            rel_patch_dir = rel_work / "rel_patches"
            rel_patch_dir.mkdir(parents=True)
            (rel_patch_dir / "mini.patch").write_text(patch_txt, encoding="utf-8")
            (rel_patch_dir / "manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": "autoresearch-external-v1",
                        "repos": {
                            "mini": {
                                "rel_path": "external/mini",
                                "upstream_url": "https://example.invalid/mini.git",
                                "base_commit": base_sha,
                                "patch_file": "mini.patch",
                                "patch_sha256": hashlib.sha256(patch_txt.encode("utf-8")).hexdigest(),
                                "overlay_dir": "overlays/mini",
                                "patched_files": {"a.txt": patched_sha},
                                "overlay_files": {},
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            old_cwd = os.getcwd()
            try:
                os.chdir(rel_work)
                res_rel = apply_external_patches(
                    target_root=pathlib.Path("."),
                    patch_root=pathlib.Path("rel_patches"),
                )
            finally:
                os.chdir(old_cwd)
            self.assertTrue(res_rel["ok"])
            self.assertEqual(res_rel["repos"]["mini"]["patch_action"], "applied")
            self.assertEqual((fake_repo / "a.txt").read_text(encoding="utf-8"), "hello patched\n")

    def test_run_cycle_rotated_session_cleanup_on_abort_and_only_untested_beyond_top20_and_title_kw(
        self,
    ) -> None:
        from unittest import mock

        from autoresearch.loop_controller import (
            _record_colab_session_tracker,
            evaluate_brief_with_autoresearchclaw,
        )

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # 1. `_record_colab_session_tracker` removes `_invalidated_owned_sessions` from
            # `active_sessions` and queues them in `pending_stop_sessions`.
            tracker: dict[str, list[str]] = {
                "active_sessions": ["rc-r1-dead"],
                "pending_stop_sessions": [],
            }

            class _DeadOwnedSb:
                _provisioned_sessions = ["rc-r1-dead", "rc-fresh-live"]
                _pending_stop_sessions: list[str] = []
                _invalidated_attached_sessions: set[str] = set()
                _invalidated_owned_sessions = {"rc-r1-dead"}
                _active_session = "rc-fresh-live"

            _record_colab_session_tracker(
                tracker,
                _DeadOwnedSb(),
                live_active_sess="rc-fresh-live",
                has_active_attr=True,
            )
            self.assertEqual(tracker["active_sessions"], ["rc-fresh-live"])
            self.assertEqual(tracker["pending_stop_sessions"], ["rc-r1-dead"])

            # 2. In `run_cycle`, if Eval 1 fails leaving its round session in `pending_stop_sessions`
            # so `eff_colab_session` rotates for Eval 2, and Eval 2 aborts with an exception before
            # recording into `round_session_tracker`, `finally:` MUST still stop BOTH the original
            # round session AND the rotated Eval 2 session!
            pdir = root / "dom_rot"
            pdir.mkdir()
            (pdir / "cand.py").write_text("VAL = 1.0\n", encoding="utf-8")
            (pdir / "cosci.toml").write_text(
                f'[storage]\ndata_dir = "{root.as_posix()}"\n', encoding="utf-8"
            )
            (pdir / "rc.yaml").write_text(
                "project:\n  name: dom_rot\n  mode: full-auto\n"
                "research:\n  topic: dom_rot\n"
                "runtime:\n  timezone: UTC\n"
                "notifications:\n  channel: console\n"
                "knowledge_base:\n  backend: markdown\n  root: tmp/rc_kb\n"
                "llm:\n  provider: acp\n  primary_model: gemini-4-neon-high\n"
                "  acp:\n    agent: agy\n    transport: stdio\n"
                "experiment:\n  mode: colab_cli\n  colab_cli:\n    colab_binary: colab\n    auto_proxy: false\n",
                encoding="utf-8",
            )
            (pdir / "plugin.py").write_text(
                "import pathlib\n"
                "from autoresearch.harnesses.base import HarnessPlugin, IterationVerdict, OutcomeVerdict\n"
                "HERE = pathlib.Path(__file__).resolve().parent\n"
                "class DomRot(HarnessPlugin):\n"
                "    name = 'dom_rot'\n"
                "    default_theme = 'Systems'\n"
                "    default_goal = 'DomRot test'\n"
                "    default_query = 'systems'\n"
                "    awr_theme_keywords = ('Systems',)\n"
                "    editable_filename = 'cand.py'\n"
                "    primary_metric = 'score'\n"
                "    metric_direction = 'maximize'\n"
                "    def baseline_candidate_path(self): return HERE / 'cand.py'\n"
                "    def coscientist_config_path(self): return HERE / 'cosci.toml'\n"
                "    def researchclaw_config_path(self, backend='colab_cli'): return HERE / 'rc.yaml'\n"
                "    def target_harness_label(self, backend='colab_cli'): return 'dom_rot'\n"
                "    def target_repo_label(self, backend='colab_cli'): return 'dom_rot'\n"
                "    def build_synthesis_prompt(self, b, c, f): return 'dom_rot'\n"
                "    def validate_candidate_code(self, c): return True, 'ok'\n"
                "    def stage_iteration_project(self, d, **kw):\n"
                "        d.mkdir(parents=True, exist_ok=True)\n"
                "        (d / 'main.py').write_text(\"print('score: 0.99')\\n\", encoding='utf-8')\n"
                "        return {'entry_point': 'main.py'}\n"
                "    def is_better_score(self, a, b): return a > b\n"
                "    def score_iteration(self, i, m): return IterationVerdict(ok=True, primary_score=m['score'])\n"
                "    def decide_outcome(self, m): return OutcomeVerdict(decision='PROCEED', diagnosis='ok', primary_score=m['score'])\n"
                "def get_harness(): return DomRot()\n",
                encoding="utf-8",
            )
            rot_plugin = load_harness(str(pdir))
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_agy = fake_bin / "agy"
            fake_agy.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "for ln in sys.stdin:\n"
                "    m = json.loads(ln)\n"
                "    mid, meth = m.get('id'), m.get('method')\n"
                "    if meth == 'initialize':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'protocolVersion': 1}}) + '\\n')\n"
                "    elif meth == 'session/new':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 's1', 'models': {'currentModelId': 'gemini-4-neon-high'}}}) + '\\n')\n"
                "    elif meth == 'session/prompt':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's1', 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': '```python\\nVAL = 2.0\\n```'}}}}) + '\\n')\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn'}}) + '\\n')\n"
                "    elif meth == 'session/close':\n"
                "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {}}) + '\\n')\n"
                "    sys.stdout.flush()\n",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)
            schema_sql = (
                ROOT / "external" / "co-scientist" / "co_scientist" / "storage" / "schema.sql"
            ).read_text(encoding="utf-8")
            cosci_db = root / "co_scientist.db"
            cc = sqlite3.connect(str(cosci_db))
            cc.executescript(schema_sql)
            with cc:
                cc.execute(
                    "INSERT INTO sessions (id, created_at, updated_at, status, research_goal, research_plan, config_snapshot, budget_tokens, budget_usd) "
                    "VALUES ('s_rot', '2026-12-05T00:00:00Z', '2026-12-05T00:01:00Z', 'done', 'DomRot test', '{}', '{}', 1000, 1.0)"
                )
                for idx in (1, 2):
                    cc.execute(
                        "INSERT INTO hypotheses (id, session_id, created_at, created_by, strategy, parent_ids, title, summary, full_text, artifact_path, elo, matches_played, state) "
                        "VALUES (?, 's_rot', '2026-12-05T00:00:30Z', 'generation', 'literature', '[]', ?, 'Summary', 'Body', '', ?, 2, 'in_tournament')",
                        (f"h_rot_{idx}", f"DomRot Hyp {idx}", 1400.0 - idx),
                    )
            cc.close()
            mem_db = root / "rot_mem.sqlite3"
            open_db(mem_db).close()

            seen_sess: list[str] = []
            stopped_sess: list[str] = []
            call_num = {"n": 0}

            class _FailOnceSb:
                def __init__(self, sess_name: str) -> None:
                    self._active_session = None
                    self._provisioned_sessions: list[str] = []
                    self._pending_stop_sessions = [sess_name]

                def run_project(self, *_a: Any, **_kw: Any) -> Any:
                    return type(
                        "R",
                        (),
                        {
                            "returncode": -1,
                            "stdout": "",
                            "stderr": "Failed to provision Colab session",
                            "elapsed_sec": 0.1,
                            "timed_out": True,
                            "metrics": {},
                        },
                    )()

                def close(self) -> None:
                    pass

            def _create_sb_side_effect(exp_cfg: Any, _wd: Any) -> Any:
                call_num["n"] += 1
                sname = str(exp_cfg.colab_cli.session_name)
                seen_sess.append(sname)
                if call_num["n"] == 1:
                    return _FailOnceSb(sname)
                # Eval 2 aborts abruptly before sandbox/tracker recording!
                raise KeyboardInterrupt("simulated ctrl-c during eval 2")

            with (
                mock.patch.dict(
                    os.environ,
                    {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"},
                ),
                mock.patch(
                    "researchclaw.experiment.factory.create_sandbox",
                    side_effect=_create_sb_side_effect,
                ),
                mock.patch(
                    "researchclaw.experiment.colab_cli_sandbox.ColabCliSandbox.stop_named_session",
                    side_effect=lambda _cfg, s: (stopped_sess.append(s) or True),
                ),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    run_cycle(
                        harness=rot_plugin,
                        backend="colab_cli",
                        rounds=1,
                        evals_per_round=2,
                        max_iterations=1,
                        reuse_untested=True,
                        fallback_awr=False,
                        db_path=mem_db,
                        cosci_db=cosci_db,
                        cycle_output_dir=root / "rot_cycle_out",
                        ideate_fn=lambda *_a, **_kw: [],
                        eval_fn=evaluate_brief_with_autoresearchclaw,
                    )

            self.assertEqual(len(seen_sess), 2)
            self.assertNotEqual(seen_sess[0], seen_sess[1])
            self.assertIn(seen_sess[0], stopped_sess)
            self.assertIn(seen_sess[1], stopped_sess)

            # 3. `export_from_compact_memory(..., only_untested=True)` MUST NOT starve when >20
            # top-ranked rows are already tested/error-capped, AND `list_untested_awr_candidates()`
            # MUST match domain keywords present in `m.title`!
            big_db = root / "big_top20.sqlite3"
            big_ledger = root / "big_ledger.tsv"
            big_awr = root / "big_awr"
            big_awr.mkdir()
            rows_tsv = ["date\tsource\ttheme\tidea\tverdict\treason\toverlap\tcategory"]
            for i in range(1, 26):
                row_num = i + 1
                rows_tsv.append(
                    f"2026-12-01\thunt\tVLA - Memory\tVLA episodic memory slot {i:02d}\taccept-w-rev\tR\tlow\tcat"
                )
                (big_awr / f"r{row_num:06d}.md").write_text(
                    f"Status: ready\nOriginal Idea: VLA episodic memory slot {i:02d}\n\n"
                    f"## Revised Idea\nVLA episodic memory slot design number {i:02d}.\n",
                    encoding="utf-8",
                )
            # Standalone awr: row where keyword "VLA" appears ONLY in m.title
            # (m.theme="General", and both m.summary and m.revised_markdown lack "VLA")
            (big_awr / "r000099.md").write_text(
                "Status: ready\nTheme: General\nOriginal Idea: VLA Title-Only Match Idea\n\n"
                "## Revised Idea\nSparse temporal routing for sequential control.\n",
                encoding="utf-8",
            )
            big_ledger.write_text("\n".join(rows_tsv) + "\n", encoding="utf-8")
            build_compact_index(db_path=big_db, ledger_path=big_ledger, awr_dir=big_awr)

            # Verify SQL row truly isolates keyword "VLA" to m.title only
            check_conn = open_db(big_db)
            try:
                title_row = check_conn.execute(
                    "SELECT theme, title, summary, revised_markdown FROM memory_items WHERE item_id = 'awr:r000099'"
                ).fetchone()
            finally:
                check_conn.close()
            self.assertIsNotNone(title_row)
            self.assertIn("VLA", str(title_row["title"]))
            self.assertNotIn("vla", str(title_row["theme"]).lower())
            self.assertNotIn("vla", str(title_row["summary"]).lower())
            self.assertNotIn("vla", str(title_row["revised_markdown"]).lower())

            # Mark 22 of the 25 items as tested (PIVOT) or 3x ERROR-capped
            for row_num in range(2, 24):
                if row_num <= 21:
                    record_empirical_outcome(
                        run_id=f"r-big-{row_num}",
                        item_id=f"ledger:r{row_num:06d}",
                        domain="robomme",
                        backend="ssh3",
                        hypothesis_title=f"VLA episodic memory slot {row_num - 1:02d}",
                        source_framework="ai-ideas-awr",
                        target_repo="ssh3:/r",
                        eval_mode="feature-proxy",
                        stage15_decision="PIVOT",
                        failure_diagnosis="tested",
                        db_path=big_db,
                    )
                else:
                    for err_i in range(3):
                        record_empirical_outcome(
                            run_id=f"r-big-err-{row_num}-{err_i}",
                            item_id=f"ledger:r{row_num:06d}",
                            domain="robomme",
                            backend="ssh3",
                            hypothesis_title=f"VLA episodic memory slot {row_num - 1:02d}",
                            source_framework="ai-ideas-awr",
                            target_repo="ssh3:/r",
                            eval_mode="feature-proxy",
                            stage15_decision="ERROR",
                            failure_diagnosis="SSH timed out",
                            db_path=big_db,
                        )

            untested_cm = export_from_compact_memory(
                "VLA episodic memory slot",
                db_path=big_db,
                only_untested=True,
                max_error_retries=3,
                limit=5,
                harness="robomme",
            )
            got_ids = {b["item_id"] for b in untested_cm}
            self.assertTrue(
                {"ledger:r000024", "ledger:r000025", "ledger:r000026"}.issubset(got_ids),
                f"Expected untested items beyond top-20 excluded set, got: {got_ids}",
            )
            for row_num in range(2, 24):
                self.assertNotIn(f"ledger:r{row_num:06d}", got_ids)

            # Title-only domain keyword match is returned by list_untested_awr_candidates()
            awr_title_only = list_untested_awr_candidates(
                db_path=big_db,
                limit=10,
                harness="robomme",
                theme_keywords=("VLA",),
            )
            self.assertIn("awr:r000099", [b["item_id"] for b in awr_title_only])

    def test_drive_worker_auto_upgrade_finally_resilience_reused_cycle_dir_and_blank_query(
        self,
    ) -> None:
        from unittest import mock
        import io
        from autoresearch import export_experiment_brief as eeb_mod
        from autoresearch import loop_controller as lc_mod
        from autoresearch.harnesses import load_harness
        from autoresearch.loop_controller import (
            _load_and_customize_rc_config,
            run_cycle,
        )

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # 1. Item 4: Stale pre-manifest colab_worker.py / colab_worker.ipynb on an existing
            # Drive queue are automatically upgraded via SHA-256 comparison in ensure_drive_queue,
            # while already up-to-date worker files are NOT rewritten (mtime preserved).
            qdir = root / "My Drive" / "autoresearch" / "colab_queue"
            qdir.mkdir(parents=True)
            old_py = qdir / "colab_worker.py"
            old_ipynb = qdir / "colab_worker.ipynb"
            old_py.write_text("# stale pre-manifest worker v0\n", encoding="utf-8")
            old_ipynb.write_text('{"cells": [{"source": ["# stale"]}]}\n', encoding="utf-8")

            plugin = load_harness("robomme")
            _load_and_customize_rc_config(
                plugin,
                "colab_drive",
                colab_drive_root=str(qdir),
                ensure_drive_queue=True,
                project_root=root,
            )
            upgraded_py = old_py.read_text(encoding="utf-8")
            upgraded_nb = json.loads(old_ipynb.read_text(encoding="utf-8"))
            self.assertIn("expected_files", upgraded_py)
            self.assertIn("Declared entry point not found", upgraded_py)
            nb_src = "".join(upgraded_nb["cells"][0]["source"])
            self.assertEqual(nb_src, upgraded_py)

            # Second call with identical content must not rewrite files (mtime untouched)
            old_mtime = 1_700_000_000.0
            os.utime(old_py, (old_mtime, old_mtime))
            os.utime(old_ipynb, (old_mtime, old_mtime))
            _load_and_customize_rc_config(
                plugin,
                "colab_drive",
                colab_drive_root=str(qdir),
                ensure_drive_queue=True,
                project_root=root,
            )
            self.assertEqual(int(old_py.stat().st_mtime), int(old_mtime))
            self.assertEqual(int(old_ipynb.stat().st_mtime), int(old_mtime))

            # 2. Item 7a: run_cycle's finally block wraps `_load_and_customize_rc_config` and each
            # `stop_named_session` in try/except so one failure never skips remaining VMs or masks
            # the original exception from the round body!
            compact_db = root / "compact.sqlite3"
            open_db(compact_db).close()
            schema_sql = (
                ROOT / "external" / "co-scientist" / "co_scientist" / "storage" / "schema.sql"
            ).read_text(encoding="utf-8")
            cosci_db = root / "cosci.sqlite3"
            cconn = sqlite3.connect(str(cosci_db))
            cconn.executescript(schema_sql)
            with cconn:
                cconn.execute(
                    "INSERT INTO sessions (id, created_at, updated_at, status, research_goal, research_plan, config_snapshot, budget_tokens, budget_usd) "
                    "VALUES ('s1', '2026-12-05T00:00:00Z', '2026-12-05T00:01:00Z', 'done', 'goal', '{}', '{}', 1000, 1.0)"
                )
                cconn.execute(
                    "INSERT INTO hypotheses (id, session_id, created_at, created_by, strategy, parent_ids, title, summary, full_text, artifact_path, elo, matches_played, state) "
                    "VALUES ('h1', 's1', '2026-12-05T00:00:30Z', 'generation', 'literature', '[]', 'Hyp 1', 'S1', 'M1', '', 1300.0, 1, 'in_tournament')"
                )
                cconn.execute(
                    "INSERT INTO hypotheses (id, session_id, created_at, created_by, strategy, parent_ids, title, summary, full_text, artifact_path, elo, matches_played, state) "
                    "VALUES ('h2', 's1', '2026-12-05T00:00:31Z', 'generation', 'literature', '[]', 'Hyp 2', 'S2', 'M2', '', 1250.0, 1, 'in_tournament')"
                )
            cconn.close()

            stop_attempts: list[str] = []

            class _BoomEvalError(RuntimeError):
                pass

            def _eval_registers_two_sessions_then_raises(
                brief: dict[str, Any], **kwargs: Any
            ) -> dict[str, Any]:
                tracker = kwargs.get("colab_session_tracker")
                if isinstance(tracker, dict):
                    tracker["active_sessions"].extend(["rc-extra-vm-a", "rc-extra-vm-b"])
                raise _BoomEvalError("original eval failure must not be masked")

            def _flaky_stop(_cfg: Any, sess_name: str) -> bool:
                stop_attempts.append(sess_name)
                if len(stop_attempts) == 1:
                    raise RuntimeError("simulated transient stop crash on first session")
                return True

            lc_mod._ensure_rc_importable()
            from researchclaw.experiment.colab_cli_sandbox import ColabCliSandbox

            with (
                mock.patch.object(
                    lc_mod,
                    "_load_and_customize_rc_config",
                    side_effect=RuntimeError("simulated config load failure in finally"),
                ),
                mock.patch.object(
                    ColabCliSandbox,
                    "stop_named_session",
                    side_effect=_flaky_stop,
                ),
                mock.patch.object(
                    lc_mod,
                    "evaluate_brief_with_autoresearchclaw",
                    side_effect=_eval_registers_two_sessions_then_raises,
                ),
            ):
                # Rebind default eval_fn identity match by calling run_cycle with patched symbol
                with self.assertRaisesRegex(
                    _BoomEvalError, "original eval failure must not be masked"
                ):
                    run_cycle(
                        goal="goal",
                        harness=plugin,
                        backend="colab_cli",
                        rounds=1,
                        evals_per_round=2,
                        reuse_untested=True,
                        fallback_awr=False,
                        db_path=compact_db,
                        cosci_db=cosci_db,
                        cycle_output_dir=root / "fin_out",
                        ideate_fn=lambda *_a, **_kw: [],
                        eval_fn=lc_mod.evaluate_brief_with_autoresearchclaw,
                    )
            # First stop raised, yet ALL remaining round sessions were still attempted!
            self.assertEqual(len(stop_attempts), 3)
            self.assertIn("rc-extra-vm-a", stop_attempts)
            self.assertIn("rc-extra-vm-b", stop_attempts)

            # 2b. When `_load_and_customize_rc_config` fails inside `run_cycle`'s `finally:`,
            # the fallback MUST still load base YAML `RCConfig` to preserve custom `auth="adc"`,
            # `colab_binary`, and `public_api=False` settings before dropping to bare defaults!
            adc_yaml = root / "custom_adc_rc.yaml"
            adc_yaml.write_text(
                "project:\n  name: adc_test\n  mode: full-auto\n"
                "research:\n  topic: adc_test\n"
                "runtime:\n  timezone: UTC\n"
                "notifications:\n  channel: console\n"
                "knowledge_base:\n  backend: markdown\n  root: tmp/rc_kb\n"
                "llm:\n  provider: acp\n  primary_model: gemini-4-neon-high\n"
                "  acp:\n    agent: agy\n    transport: stdio\n"
                "experiment:\n  mode: colab_cli\n  colab_cli:\n"
                "    colab_binary: /custom/bin/colab\n"
                "    auth: adc\n"
                "    public_api: false\n"
                "    auto_proxy: false\n",
                encoding="utf-8",
            )
            seen_stop_cfgs: list[Any] = []
            with (
                mock.patch.object(
                    plugin,
                    "researchclaw_config_path",
                    return_value=adc_yaml,
                ),
                mock.patch.object(
                    lc_mod,
                    "_load_and_customize_rc_config",
                    side_effect=RuntimeError("simulated customize failure"),
                ),
                mock.patch.object(
                    ColabCliSandbox,
                    "stop_named_session",
                    side_effect=lambda cfg, s: (seen_stop_cfgs.append((cfg, s)) or True),
                ),
                mock.patch.object(
                    lc_mod,
                    "evaluate_brief_with_autoresearchclaw",
                    side_effect=_eval_registers_two_sessions_then_raises,
                ),
            ):
                with self.assertRaises(_BoomEvalError):
                    run_cycle(
                        goal="goal",
                        harness=plugin,
                        backend="colab_cli",
                        rounds=1,
                        evals_per_round=2,
                        reuse_untested=True,
                        fallback_awr=False,
                        db_path=compact_db,
                        cosci_db=cosci_db,
                        cycle_output_dir=root / "fin_adc_out",
                        ideate_fn=lambda *_a, **_kw: [],
                        eval_fn=lc_mod.evaluate_brief_with_autoresearchclaw,
                    )
            self.assertEqual(len(seen_stop_cfgs), 3)
            for cfg_used, _sess in seen_stop_cfgs:
                self.assertEqual(cfg_used.auth, "adc")
                self.assertEqual(cfg_used.colab_binary, "/custom/bin/colab")
                self.assertIs(cfg_used.public_api, False)
                self.assertIs(cfg_used.auto_proxy, False)
                self.assertTrue(str(cfg_used.state_file).endswith("_colab_sessions.json"))

            # 3. Item 7b: Reusing `cycle_output_dir` across consecutive `run_cycle` calls scopes
            # second cycle's child eval dirs under `{cycle_id}_round_{round_idx}_eval_{eval_idx}`
            # without overwriting first cycle's `round_1_eval_1` evidence!
            reused_dir = root / "reused_cycle_dir"
            seen_out_dirs: list[pathlib.Path] = []

            def _stub_eval(
                brief: dict[str, Any],
                *,
                output_dir: pathlib.Path | None = None,
                **_kw: Any,
            ) -> dict[str, Any]:
                assert output_dir is not None
                output_dir.mkdir(parents=True, exist_ok=True)
                seen_out_dirs.append(output_dir)
                marker = output_dir / "closed_loop_summary.json"
                marker.write_text(
                    json.dumps({"item_id": brief["item_id"], "dir": output_dir.name}),
                    encoding="utf-8",
                )
                return {
                    "item_id": brief["item_id"],
                    "decision": "PIVOT",
                    "artifact_dir": str(output_dir),
                }

            cyc1 = run_cycle(
                goal="goal",
                harness=plugin,
                backend="local",
                rounds=1,
                evals_per_round=1,
                reuse_untested=True,
                fallback_awr=False,
                db_path=compact_db,
                cosci_db=cosci_db,
                cycle_output_dir=reused_dir,
                ideate_fn=lambda *_a, **_kw: [],
                eval_fn=_stub_eval,
            )
            first_dir = (reused_dir / "round_1_eval_1").resolve()
            self.assertEqual(seen_out_dirs[-1].resolve(), first_dir)
            first_payload = json.loads(
                (first_dir / "closed_loop_summary.json").read_text(encoding="utf-8")
            )

            cyc2 = run_cycle(
                goal="goal",
                harness=plugin,
                backend="local",
                rounds=1,
                evals_per_round=1,
                reuse_untested=True,
                fallback_awr=False,
                db_path=compact_db,
                cosci_db=cosci_db,
                cycle_output_dir=reused_dir,
                ideate_fn=lambda *_a, **_kw: [],
                eval_fn=_stub_eval,
            )
            second_dir = seen_out_dirs[-1].resolve()
            self.assertEqual(
                second_dir,
                (reused_dir / f"{cyc2['cycle_id']}_round_1_eval_1").resolve(),
            )
            self.assertNotEqual(first_dir, second_dir)
            # Earlier cycle's evidence in round_1_eval_1 is completely untouched!
            self.assertEqual(
                json.loads((first_dir / "closed_loop_summary.json").read_text(encoding="utf-8")),
                first_payload,
            )
            self.assertNotEqual(cyc1["cycle_id"], cyc2["cycle_id"])

            # 4. Item 7c: Blank `--query ""` and `--query "   "` normalize to `None` in CLI parsing
            # (never bypassing `only_untested`), and `export_from_compact_memory("   ")` falls back
            # to `plugin.default_query` rather than `""`.
            q_db = root / "q_compact.sqlite3"
            q_ledger = root / "q_ledger.tsv"
            q_awr = root / "q_awr"
            q_awr.mkdir()
            q_ledger.write_text(
                "\n".join(
                    [
                        "date\tsource\ttheme\tidea\tverdict\treason\toverlap\tcategory",
                        "2026-12-01\thunt\tVLA - Memory\tTested RoboMME memory item\taccept-w-rev\tR\tlow\tcat",
                        "2026-12-02\thunt\tVLA - Memory\tUntested RoboMME memory item\taccept-w-rev\tR\tlow\tcat",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (q_awr / "r000002.md").write_text(
                "Status: ready\nOriginal Idea: Tested RoboMME memory item\n\n"
                "## Revised Idea\nTested episodic memory routing for RoboMME VLA.\n",
                encoding="utf-8",
            )
            (q_awr / "r000003.md").write_text(
                "Status: ready\nOriginal Idea: Untested RoboMME memory item\n\n"
                "## Revised Idea\nUntested episodic memory routing for RoboMME VLA.\n",
                encoding="utf-8",
            )
            build_compact_index(db_path=q_db, ledger_path=q_ledger, awr_dir=q_awr)
            record_empirical_outcome(
                run_id="r-tested-q",
                item_id="ledger:r000002",
                domain="robomme",
                backend="ssh3",
                hypothesis_title="Tested RoboMME memory item",
                source_framework="ai-ideas-awr",
                target_repo="ssh3:/r",
                eval_mode="feature-proxy",
                stage15_decision="PIVOT",
                failure_diagnosis="already tested",
                db_path=q_db,
            )

            # Whitespace-only query falls back to plugin.default_query instead of empty string
            ws_hits = export_from_compact_memory(
                "   ",
                db_path=q_db,
                only_untested=True,
                limit=5,
                harness="robomme",
            )
            self.assertEqual([b["item_id"] for b in ws_hits], ["ledger:r000003"])

            # export_experiment_brief CLI with `--query ""` and `--query "   "` must NOT bypass only_untested
            for blank_q in ("", "   "):
                out_json = root / f"brief_{len(blank_q)}.json"
                with (
                    mock.patch.object(eeb_mod, "DEFAULT_COMPACT_DB", q_db),
                    mock.patch.object(
                        eeb_mod,
                        "list_untested_awr_candidates",
                        wraps=lambda **kw: list_untested_awr_candidates(db_path=q_db, **kw),
                    ),
                ):
                    rc = eeb_mod.main(
                        [
                            "--harness",
                            "robomme",
                            "--source",
                            "awr",
                            "--query",
                            blank_q,
                            "--limit",
                            "5",
                            "--out",
                            str(out_json),
                        ]
                    )
                self.assertEqual(rc, 0)
                exported = json.loads(out_json.read_text(encoding="utf-8"))
                self.assertEqual([b["item_id"] for b in exported], ["ledger:r000003"])

            # loop_controller CLI `evaluate --source awr --query ""` must NOT pick already-tested item
            picked_briefs: list[dict[str, Any]] = []
            with (
                mock.patch.object(
                    lc_mod,
                    "list_untested_awr_candidates",
                    side_effect=lambda **kw: list_untested_awr_candidates(db_path=q_db, **kw),
                ),
                mock.patch.object(
                    lc_mod,
                    "export_from_compact_memory",
                    side_effect=lambda *a, **kw: export_from_compact_memory(
                        *a, db_path=q_db, **kw
                    ),
                ),
                mock.patch.object(
                    lc_mod,
                    "evaluate_brief_with_autoresearchclaw",
                    side_effect=lambda brief, **_kw: (
                        picked_briefs.append(brief) or {"item_id": brief["item_id"], "decision": "PIVOT"}
                    ),
                ),
                mock.patch("sys.stdout", new=io.StringIO()),
            ):
                rc_lc = lc_mod.main(
                    [
                        "evaluate",
                        "--harness",
                        "robomme",
                        "--source",
                        "awr",
                        "--query",
                        "   ",
                    ]
                )
            self.assertEqual(rc_lc, 0)
            self.assertEqual(len(picked_briefs), 1)
            self.assertEqual(picked_briefs[0]["item_id"], "ledger:r000003")

    def test_colab_worker_ipynb_preserves_colab_metadata_and_run_cycle_caches_colab_cfg(
        self,
    ) -> None:
        from unittest import mock
        from autoresearch import loop_controller as lc_mod
        from autoresearch.harnesses import load_harness
        from autoresearch.loop_controller import run_cycle

        lc_mod._ensure_rc_importable()
        from researchclaw.experiment.colab_cli_sandbox import ColabCliSandbox
        from researchclaw.experiment.colab_sandbox import ColabDriveSandbox

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            qdir = root / "My Drive" / "autoresearch" / "colab_queue"
            qdir.mkdir(parents=True)

            # 1. Simulate a Colab-saved notebook with execution_count, outputs, gpuType="H100",
            #    provenance, and an extra user cell.
            worker_py = write_colab_drive_worker(qdir, home=root)
            current_py = worker_py.read_text(encoding="utf-8")
            worker_ipynb = qdir / "colab_worker.ipynb"

            sample_outputs = [
                {
                    "output_type": "stream",
                    "name": "stdout",
                    "text": ["[worker] polling Drive queue...\n"],
                }
            ]
            extra_user_cell = {
                "cell_type": "code",
                "execution_count": 2,
                "metadata": {"id": "user_gpu_check"},
                "outputs": [
                    {
                        "output_type": "stream",
                        "name": "stdout",
                        "text": ["NVIDIA H100 80GB HBM3\n"],
                    }
                ],
                "source": ["!nvidia-smi\n"],
            }
            colab_saved_nb = {
                "nbformat": 4,
                "nbformat_minor": 5,
                "metadata": {
                    "colab": {
                        "provenance": [{"file_id": "colab_saved_123"}],
                        "gpuType": "H100",
                    },
                    "accelerator": "GPU",
                    "kernelspec": {
                        "display_name": "Python 3",
                        "language": "python",
                        "name": "python3",
                    },
                },
                "cells": [
                    {
                        "cell_type": "code",
                        "execution_count": 7,
                        "metadata": {"id": "rc_colab_drive_worker"},
                        "outputs": sample_outputs,
                        "source": current_py.splitlines(keepends=True),
                    },
                    extra_user_cell,
                ],
            }
            worker_ipynb.write_text(
                json.dumps(colab_saved_nb, indent=2) + "\n", encoding="utf-8"
            )
            pinned_mtime = 1_700_000_123.0
            os.utime(worker_py, (pinned_mtime, pinned_mtime))
            os.utime(worker_ipynb, (pinned_mtime, pinned_mtime))

            # 1a. Up-to-date worker cell -> skip write completely (preserve mtime, outputs, metadata, extra cell)
            write_colab_drive_worker(qdir, home=root)
            self.assertEqual(int(worker_py.stat().st_mtime), int(pinned_mtime))
            self.assertEqual(int(worker_ipynb.stat().st_mtime), int(pinned_mtime))
            kept_nb = json.loads(worker_ipynb.read_text(encoding="utf-8"))
            self.assertEqual(kept_nb["metadata"]["colab"]["gpuType"], "H100")
            self.assertEqual(kept_nb["cells"][0]["execution_count"], 7)
            self.assertEqual(kept_nb["cells"][0]["outputs"], sample_outputs)
            self.assertEqual(kept_nb["cells"][1], extra_user_cell)

            # 1b. Outdated worker cell -> update ONLY worker cell source, preserving outputs,
            #     execution_count, gpuType="H100", provenance, and extra user cell (atomic replace, no .tmp)!
            colab_saved_nb["cells"][0]["source"] = ["# outdated colab worker v1\n"]
            worker_ipynb.write_text(
                json.dumps(colab_saved_nb, indent=2) + "\n", encoding="utf-8"
            )
            write_colab_drive_worker(qdir, home=root)
            upgraded_nb = json.loads(worker_ipynb.read_text(encoding="utf-8"))
            self.assertEqual("".join(upgraded_nb["cells"][0]["source"]), current_py)
            self.assertEqual(upgraded_nb["cells"][0]["execution_count"], 7)
            self.assertEqual(upgraded_nb["cells"][0]["outputs"], sample_outputs)
            self.assertEqual(upgraded_nb["metadata"]["colab"]["gpuType"], "H100")
            self.assertEqual(
                upgraded_nb["metadata"]["colab"]["provenance"],
                [{"file_id": "colab_saved_123"}],
            )
            self.assertEqual(len(upgraded_nb["cells"]), 2)
            self.assertEqual(upgraded_nb["cells"][1], extra_user_cell)
            self.assertEqual(list(qdir.glob("*.tmp")), [])

            # 1c. Fallback to first code cell when metadata.id is stripped (with preceding markdown cell)
            #     via direct ColabDriveSandbox.write_worker_ipynb()
            direct_nb_path = root / "direct_worker.ipynb"
            markdown_cell = {
                "cell_type": "markdown",
                "metadata": {},
                "source": ["# Custom Notes\n"],
            }
            direct_nb = {
                "nbformat": 4,
                "nbformat_minor": 5,
                "metadata": {"colab": {"provenance": [], "gpuType": "H100"}},
                "cells": [
                    markdown_cell,
                    {
                        "cell_type": "code",
                        "execution_count": 4,
                        "metadata": {},
                        "outputs": sample_outputs,
                        "source": ["# stale without id\n"],
                    },
                    extra_user_cell,
                ],
            }
            direct_nb_path.write_text(
                json.dumps(direct_nb, indent=2) + "\n", encoding="utf-8"
            )
            custom_mount = "/content/drive/MyDrive/autoresearch/custom_queue"
            ColabDriveSandbox.write_worker_ipynb(
                direct_nb_path, colab_drive_root=custom_mount
            )
            direct_out = json.loads(direct_nb_path.read_text(encoding="utf-8"))
            expected_direct_src = ColabDriveSandbox._render_worker_source(custom_mount)
            self.assertEqual(direct_out["cells"][0], markdown_cell)
            self.assertEqual("".join(direct_out["cells"][1]["source"]), expected_direct_src)
            self.assertEqual(direct_out["cells"][1]["execution_count"], 4)
            self.assertEqual(direct_out["cells"][1]["outputs"], sample_outputs)
            self.assertEqual(direct_out["cells"][2], extra_user_cell)
            self.assertEqual(direct_out["metadata"]["colab"]["gpuType"], "H100")

            # Re-running write_worker_ipynb when already equal preserves mtime
            os.utime(direct_nb_path, (pinned_mtime, pinned_mtime))
            ColabDriveSandbox.write_worker_ipynb(
                direct_nb_path, colab_drive_root=custom_mount
            )
            self.assertEqual(int(direct_nb_path.stat().st_mtime), int(pinned_mtime))

            # 1d. Colab-saved trailing-newline strip and CRLF endings MUST still count as equal (no rewrite / mtime churn)
            colab_stripped_nb = json.loads(worker_ipynb.read_text(encoding="utf-8"))
            colab_stripped_nb["cells"][0]["source"] = (
                current_py.rstrip("\n").replace("\n", "\r\n").splitlines(keepends=True)
            )
            worker_ipynb.write_text(
                json.dumps(colab_stripped_nb, indent=2) + "\n", encoding="utf-8"
            )
            os.utime(worker_ipynb, (pinned_mtime, pinned_mtime))
            write_colab_drive_worker(qdir, home=root)
            self.assertEqual(int(worker_ipynb.stat().st_mtime), int(pinned_mtime))

            # 1e. Transient Drive FUSE OSError reading existing .ipynb MUST propagate instead of
            #     clobbering gpuType="H100", outputs, and extra user cells with fallback_ipynb!
            orig_nb_bytes = worker_ipynb.read_bytes()
            resolved_worker_ipynb = worker_ipynb.resolve()
            orig_read_text = pathlib.Path.read_text

            def _flaky_nb_read_text(self_p: pathlib.Path, *a: Any, **kw: Any) -> str:
                if self_p.resolve() == resolved_worker_ipynb:
                    raise OSError("Simulated transient Drive FUSE EIO")
                return orig_read_text(self_p, *a, **kw)

            with mock.patch.object(pathlib.Path, "read_text", _flaky_nb_read_text):
                with self.assertRaises(OSError):
                    write_colab_drive_worker(qdir, home=root)
            self.assertEqual(worker_ipynb.read_bytes(), orig_nb_bytes)

            # 1f. nbformat 4.5 top-level cell["id"] == "rc_colab_drive_worker" (and regenerated ID
            #     carrying the worker header) placed AFTER a user code cell MUST NOT clobber cell 0!
            nb45_path = root / "nb45_worker.ipynb"
            leading_user_cell = {
                "cell_type": "code",
                "id": "user_setup_cell",
                "execution_count": 1,
                "metadata": {},
                "outputs": [],
                "source": ["!nvidia-smi\n"],
            }
            nb45_doc = {
                "nbformat": 4,
                "nbformat_minor": 5,
                "metadata": {"colab": {"gpuType": "H100"}},
                "cells": [
                    leading_user_cell,
                    {
                        "cell_type": "code",
                        "id": "rc_colab_drive_worker",
                        "execution_count": 9,
                        "metadata": {},
                        "outputs": sample_outputs,
                        "source": ["# outdated v4.5 worker\n"],
                    },
                ],
            }
            nb45_path.write_text(json.dumps(nb45_doc, indent=2) + "\n", encoding="utf-8")
            ColabDriveSandbox.write_worker_ipynb(
                nb45_path, colab_drive_root=custom_mount
            )
            nb45_after = json.loads(nb45_path.read_text(encoding="utf-8"))
            self.assertEqual(nb45_after["cells"][0], leading_user_cell)
            self.assertEqual("".join(nb45_after["cells"][1]["source"]), expected_direct_src)
            self.assertEqual(nb45_after["cells"][1]["execution_count"], 9)
            self.assertEqual(nb45_after["cells"][1]["outputs"], sample_outputs)

            # Also when Colab regenerates cell id but worker header remains in cell 1
            nb45_after["cells"][1]["id"] = "random_colab_id_99"
            nb45_after["cells"][1]["source"] = [
                "# === ResearchClaw Colab Worker ===\n",
                "# outdated header worker\n",
            ]
            nb45_path.write_text(json.dumps(nb45_after, indent=2) + "\n", encoding="utf-8")
            ColabDriveSandbox.write_worker_ipynb(
                nb45_path, colab_drive_root=custom_mount
            )
            nb45_hdr = json.loads(nb45_path.read_text(encoding="utf-8"))
            self.assertEqual(nb45_hdr["cells"][0], leading_user_cell)
            self.assertEqual("".join(nb45_hdr["cells"][1]["source"]), expected_direct_src)

            # 1g. End-to-end ModuleNotFoundError stdlib fallback path of write_colab_drive_worker
            from autoresearch import colab_bridge as cb_mod

            fb_nb = json.loads(worker_ipynb.read_text(encoding="utf-8"))
            fb_nb["cells"][0]["source"] = ["# outdated for stdlib fallback\n"]
            worker_ipynb.write_text(json.dumps(fb_nb, indent=2) + "\n", encoding="utf-8")
            with mock.patch.object(
                cb_mod,
                "ensure_rc_importable",
                side_effect=ModuleNotFoundError("simulated missing researchclaw"),
            ):
                write_colab_drive_worker(qdir, home=root)
            fb_after = json.loads(worker_ipynb.read_text(encoding="utf-8"))
            self.assertEqual("".join(fb_after["cells"][0]["source"]), current_py)
            self.assertEqual(fb_after["metadata"]["colab"]["gpuType"], "H100")
            self.assertEqual(fb_after["cells"][0]["execution_count"], 7)
            self.assertEqual(fb_after["cells"][1], extra_user_cell)

            # 2. run_cycle caches resolved round ColabCliConfig at round start and reuses it in
            #    finally: even if the YAML config file disappears mid-round!
            compact_db = root / "cached_compact.sqlite3"
            open_db(compact_db).close()
            schema_sql = (
                ROOT / "external" / "co-scientist" / "co_scientist" / "storage" / "schema.sql"
            ).read_text(encoding="utf-8")
            cosci_db = root / "cached_cosci.sqlite3"
            cconn = sqlite3.connect(str(cosci_db))
            cconn.executescript(schema_sql)
            with cconn:
                cconn.execute(
                    "INSERT INTO sessions (id, created_at, updated_at, status, research_goal, research_plan, config_snapshot, budget_tokens, budget_usd) "
                    "VALUES ('s1', '2026-12-06T00:00:00Z', '2026-12-06T00:01:00Z', 'done', 'goal', '{}', '{}', 1000, 1.0)"
                )
                cconn.execute(
                    "INSERT INTO hypotheses (id, session_id, created_at, created_by, strategy, parent_ids, title, summary, full_text, artifact_path, elo, matches_played, state) "
                    "VALUES ('h1', 's1', '2026-12-06T00:00:30Z', 'generation', 'literature', '[]', 'Hyp 1', 'S1', 'M1', '', 1300.0, 1, 'in_tournament')"
                )
                cconn.execute(
                    "INSERT INTO hypotheses (id, session_id, created_at, created_by, strategy, parent_ids, title, summary, full_text, artifact_path, elo, matches_played, state) "
                    "VALUES ('h2', 's1', '2026-12-06T00:00:31Z', 'generation', 'literature', '[]', 'Hyp 2', 'S2', 'M2', '', 1250.0, 1, 'in_tournament')"
                )
            cconn.close()

            ephemeral_yaml = root / "ephemeral_adc_rc.yaml"
            ephemeral_yaml.write_text(
                "project:\n  name: cache_test\n  mode: full-auto\n"
                "research:\n  topic: cache_test\n"
                "runtime:\n  timezone: UTC\n"
                "notifications:\n  channel: console\n"
                "knowledge_base:\n  backend: markdown\n  root: tmp/rc_kb\n"
                "llm:\n  provider: acp\n  primary_model: gemini-4-neon-high\n"
                "  acp:\n    agent: agy\n    transport: stdio\n"
                "experiment:\n  mode: colab_cli\n  colab_cli:\n"
                "    colab_binary: /cached/bin/colab\n"
                "    auth: adc\n"
                "    public_api: false\n"
                "    auto_proxy: false\n",
                encoding="utf-8",
            )
            plugin = load_harness("robomme")
            cached_stop_cfgs: list[Any] = []

            def _eval_deletes_yaml_then_succeeds(
                brief: dict[str, Any], **kwargs: Any
            ) -> dict[str, Any]:
                if ephemeral_yaml.exists():
                    ephemeral_yaml.unlink()
                return {
                    "item_id": brief["item_id"],
                    "decision": "PIVOT",
                    "best_metrics": {"proxy_score": 0.5},
                }

            with (
                mock.patch.object(
                    plugin,
                    "researchclaw_config_path",
                    return_value=ephemeral_yaml,
                ),
                mock.patch.object(
                    ColabCliSandbox,
                    "stop_named_session",
                    side_effect=lambda cfg, s: (cached_stop_cfgs.append((cfg, s)) or True),
                ),
                mock.patch.object(
                    lc_mod,
                    "evaluate_brief_with_autoresearchclaw",
                    side_effect=_eval_deletes_yaml_then_succeeds,
                ),
            ):
                run_cycle(
                    goal="goal",
                    harness=plugin,
                    backend="colab_cli",
                    rounds=1,
                    evals_per_round=2,
                    reuse_untested=True,
                    fallback_awr=False,
                    db_path=compact_db,
                    cosci_db=cosci_db,
                    cycle_output_dir=root / "cached_out",
                    ideate_fn=lambda *_a, **_kw: [],
                    eval_fn=lc_mod.evaluate_brief_with_autoresearchclaw,
                )
            self.assertFalse(ephemeral_yaml.exists())
            self.assertEqual(len(cached_stop_cfgs), 1)
            cfg_reused, _sess = cached_stop_cfgs[0]
            self.assertEqual(cfg_reused.auth, "adc")
            self.assertEqual(cfg_reused.colab_binary, "/cached/bin/colab")
            self.assertIs(cfg_reused.public_api, False)
            self.assertIs(cfg_reused.auto_proxy, False)
            self.assertTrue(str(cfg_reused.state_file).endswith("_colab_sessions.json"))

    def test_audit_p0_and_p1_regressions(self) -> None:
        import io
        import sqlite3
        import subprocess
        import tarfile
        from unittest import mock

        from autoresearch import bootstrap_external as be_mod
        from autoresearch import colab_bridge as cb_mod
        from autoresearch import export_experiment_brief as eeb_mod
        from autoresearch import loop_controller as lc_mod
        from autoresearch import memory_index as mi_mod
        from autoresearch.harnesses import load_harness
        from autoresearch.harnesses.robomme import plugin as robomme_plugin_mod
        from autoresearch.harnesses.robomme import prepare_eval

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # 1. P0-5 & P1-1 & P1-12: Colab setup_script fails on corrupt tar without deleting archive,
            #    uses stat (not wc -c), and supports both MyDrive/autoresearch/datasets and MyDrive/datasets.
            cb_mod.ensure_rc_importable()
            import yaml

            for yname in ("researchclaw.colab.robomme.yaml", "researchclaw.colab_drive.robomme.yaml"):
                ydata = yaml.safe_load((ROOT / "autoresearch" / "configs" / yname).read_text(encoding="utf-8"))
                exp = ydata["experiment"]
                ss = exp["colab_cli"]["setup_script"] if "colab_cli" in exp else exp["colab_drive"]["setup_script"]
                self.assertIn("set -euo pipefail", ss)
                self.assertNotIn("wc -c", ss)
                self.assertIn("MyDrive/autoresearch/datasets/robomme-proxy.tar.gz", ss)
                self.assertIn("MyDrive/datasets/robomme-proxy.tar.gz", ss)

            cli_y = yaml.safe_load(
                (ROOT / "autoresearch" / "configs" / "researchclaw.colab.robomme.yaml").read_text(encoding="utf-8")
            )
            fake_content = root / "content"
            (fake_content / "datasets").mkdir(parents=True)
            corrupt_tar = fake_content / "datasets" / "robomme-proxy.tar.gz"
            corrupt_tar.write_bytes(b"NOT_A_VALID_GZIP_TAR")
            ss_corrupt = cli_y["experiment"]["colab_cli"]["setup_script"].replace(
                "/content", str(fake_content)
            )
            cp_bad = subprocess.run(["bash", "-lc", ss_corrupt], capture_output=True, text=True, check=False)
            self.assertNotEqual(cp_bad.returncode, 0, "Corrupt tar must fail setup_script")
            self.assertTrue(corrupt_tar.is_file(), "Failed tar must NOT delete uploaded archive")
            corrupt_tar.unlink()

            # Valid tar at alternative Drive path MyDrive/datasets/robomme-proxy.tar.gz succeeds
            alt_drive_tar = fake_content / "drive" / "MyDrive" / "datasets" / "robomme-proxy.tar.gz"
            alt_drive_tar.parent.mkdir(parents=True, exist_ok=True)
            with tarfile.open(alt_drive_tar, "w:gz") as tf:
                info = tarfile.TarInfo("PatternLock/train/episode_000.npz")
                payload = b"dummy"
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
            cp_ok = subprocess.run(["bash", "-lc", ss_corrupt], capture_output=True, text=True, check=False)
            self.assertEqual(cp_ok.returncode, 0, cp_ok.stderr)
            self.assertTrue((fake_content / "datasets" / "robomme-tttrm-all" / "PatternLock" / "train").is_dir())
            self.assertTrue((fake_content / "datasets" / ".robomme-proxy.staged").is_file())

            # P1-1: doctor_check on colab_cli accepts remote dataset_root without checking local Mac fs
            robo = load_harness("robomme")
            rc_cli = lc_mod._load_and_customize_rc_config(
                robo,
                "colab_cli",
                eval_options={"dataset_root": "/content/datasets/robomme-tttrm-all"},
                project_root=root,
            )
            doc_cli = robo.doctor_check("colab_cli", rc_cli)
            self.assertTrue(doc_cli["local_proxy_dataset_staged"])
            self.assertFalse(doc_cli["local_proxy_dataset_unpacked"])

            # 2. P0-8: Direct script invocation works + ~ path is NOT an email hint
            for script_rel in ("autoresearch/export_experiment_brief.py", "autoresearch/colab_bridge.py"):
                cp_h = subprocess.run(
                    [sys.executable, str(ROOT / script_rel), "--help"],
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(cp_h.returncode, 0, f"{script_rel} --help failed: {cp_h.stderr}")
            self.assertFalse(
                cb_mod._is_email_hint("~/Library/CloudStorage/GoogleDrive-user@gmail.com/My Drive/new_queue")
            )
            self.assertTrue(cb_mod._is_email_hint("user@gmail.com"))

            # 3. P1-6: _build_empirical_preferences_text preserves scoreless PIVOT & suppresses stale PROCEED
            pref_db = root / "prefs.sqlite3"
            mi_mod.open_db(pref_db).close()
            mi_mod.record_empirical_outcome(
                run_id="r-old-proceed",
                item_id="cosci:h_stale",
                domain="robomme",
                backend="ssh3",
                primary_metric_key="proxy_score",
                primary_metric_value=0.95,
                hypothesis_title="Flaky Memory Gate",
                source_framework="co-scientist",
                target_repo="ssh3:/r",
                eval_mode="feature-proxy",
                stage15_decision="PROCEED",
                failure_diagnosis="Old passing run",
                db_path=pref_db,
            )
            mi_mod.record_empirical_outcome(
                run_id="r-new-pivot",
                item_id="cosci:h_stale",
                domain="robomme",
                backend="ssh3",
                primary_metric_key="proxy_score",
                primary_metric_value=None,
                hypothesis_title="Flaky Memory Gate",
                source_framework="co-scientist",
                target_repo="ssh3:/r",
                eval_mode="feature-proxy",
                stage15_decision="PIVOT",
                failure_diagnosis="CAUSAL_LEAKAGE_DETECTED in train mode",
                db_path=pref_db,
            )
            prefs_txt = lc_mod._build_empirical_preferences_text(pref_db, domain="robomme")
            self.assertIn("[PIVOT]", prefs_txt)
            self.assertIn("CAUSAL_LEAKAGE_DETECTED", prefs_txt)
            self.assertNotIn("0.95000", prefs_txt)
            self.assertNotIn("[PROCEED]", prefs_txt)

            # 4. P1-7 & P1-8 & P1-19: --query under --source auto, empty --brief-json,
            #    multi-domain Co-Scientist SQL starvation, empty awr_theme_keywords, max_error_retries=0,
            #    and cosci_db_from_config relative anchor.
            cosci_dir = root / "cosci_multi"
            cosci_dir.mkdir()
            cosci_db = cosci_dir / "co_scientist.db"
            schema_sql = (
                ROOT / "external" / "co-scientist" / "co_scientist" / "storage" / "schema.sql"
            ).read_text(encoding="utf-8")
            cconn = sqlite3.connect(cosci_db)
            cconn.executescript(schema_sql)
            now = "2026-12-07T00:00:00+00:00"
            cconn.execute(
                "INSERT INTO sessions (id, created_at, updated_at, status, research_goal, research_plan, config_snapshot, budget_tokens, budget_usd) "
                "VALUES ('s_other', ?, ?, 'done', 'Quantum chemistry catalysis', '{}', '{}', 1000, 1.0)",
                (now, now),
            )
            cconn.execute(
                "INSERT INTO sessions (id, created_at, updated_at, status, research_goal, research_plan, config_snapshot, budget_tokens, budget_usd) "
                "VALUES ('s_robo', ?, ?, 'done', 'RoboMME VLA episodic memory', '{}', '{}', 1000, 1.0)",
                (now, now),
            )
            for i in range(30):
                cconn.execute(
                    "INSERT INTO hypotheses (id, session_id, created_at, created_by, strategy, parent_ids, title, summary, full_text, artifact_path, elo, matches_played, state) "
                    "VALUES (?, 's_other', ?, 'generation', 'lit', '[]', ?, ?, ?, '', ?, 5, 'active')",
                    (f"h_other_{i}", now, f"Catalyst {i}", "Quantum catalyst", "Catalysis details", 1800.0 - i),
                )
            cconn.execute(
                "INSERT INTO hypotheses (id, session_id, created_at, created_by, strategy, parent_ids, title, summary, full_text, artifact_path, elo, matches_played, state) "
                "VALUES ('h_robo_1', 's_robo', ?, 'generation', 'lit', '[]', 'RoboMME Alpha Slot', 'VLA episodic slot', 'alpha bottleneck', '', 1200.0, 2, 'active')",
                (now,),
            )
            cconn.execute(
                "INSERT INTO hypotheses (id, session_id, created_at, created_by, strategy, parent_ids, title, summary, full_text, artifact_path, elo, matches_played, state) "
                "VALUES ('h_robo_2', 's_robo', ?, 'generation', 'lit', '[]', 'RoboMME Beta Slot', 'VLA temporal gate', 'unique_query_token_xyz', '', 1190.0, 2, 'active')",
                (now,),
            )
            cconn.commit()
            cconn.close()

            # Starvation check: 30 unrelated higher-Elo rows must NOT starve robomme rows
            got_robo = eeb_mod.export_from_coscientist(
                cosci_db=cosci_db, limit=2, only_untested=False, harness="robomme"
            )
            self.assertEqual([b["item_id"] for b in got_robo], ["cosci:h_robo_1", "cosci:h_robo_2"])

            # --query filtering in export_from_coscientist
            got_q = eeb_mod.export_from_coscientist(
                cosci_db=cosci_db, query="unique_query_token_xyz", limit=2, harness="robomme"
            )
            self.assertEqual([b["item_id"] for b in got_q], ["cosci:h_robo_2"])
            self.assertEqual(
                eeb_mod.export_from_coscientist(
                    cosci_db=cosci_db, query="totally_absent_query_999", limit=2, harness="robomme"
                ),
                [],
            )

            # Empty --brief-json exits cleanly via SystemExit (never IndexError)
            empty_brief = root / "empty_brief.json"
            empty_brief.write_text("[]\n", encoding="utf-8")
            with self.assertRaises(SystemExit):
                lc_mod.main(["evaluate", "--brief-json", str(empty_brief)])

            # max_error_retries=0 excludes item after 1 ERROR (not infinite retries!)
            err0_db = root / "err0.sqlite3"
            ledger0 = root / "ledger0.tsv"
            ledger0.write_text(
                "date\tsource\ttheme\tidea\tverdict\treason\toverlap\tcategory\n"
                "2026-12-01\thunt\tVLA\tErrorZero Candidate A\taccept-w-rev\tR\tlow\tcat\n"
                "2026-12-01\thunt\tChemistry\tUnrelated Catalyst B\taccept-w-rev\tR\tlow\tcat\n",
                encoding="utf-8",
            )
            awr_dir0 = root / "awr0"
            awr_dir0.mkdir()
            (awr_dir0 / "r000002.md").write_text(
                "Status: ready\nTheme: VLA\nOriginal Idea: ErrorZero Candidate A\n\n## Revised Idea\nVLA episodic memory.\n",
                encoding="utf-8",
            )
            (awr_dir0 / "r000003.md").write_text(
                "Status: ready\nTheme: Chemistry\nOriginal Idea: Unrelated Catalyst B\n\n## Revised Idea\nQuantum chemistry.\n",
                encoding="utf-8",
            )
            mi_mod.build_compact_index(db_path=err0_db, ledger_path=ledger0, awr_dir=awr_dir0)
            mi_mod.record_empirical_outcome(
                run_id="r-err0-1",
                item_id="ledger:r000002",
                domain="robomme",
                backend="ssh3",
                hypothesis_title="ErrorZero Candidate A",
                source_framework="ai-ideas-awr",
                target_repo="ssh3:/r",
                eval_mode="feature-proxy",
                stage15_decision="ERROR",
                failure_diagnosis="transient",
                db_path=err0_db,
            )
            self.assertEqual(
                eeb_mod.list_untested_awr_candidates(
                    db_path=err0_db, limit=5, harness="robomme", max_error_retries=0
                ),
                [],
            )
            self.assertEqual(
                len(
                    eeb_mod.list_untested_awr_candidates(
                        db_path=err0_db, limit=5, harness="robomme", max_error_retries=None
                    )
                ),
                1,
            )

            # Plugin with awr_theme_keywords=() does NOT export cross-domain candidates
            class _EmptyKwPlugin(robomme_plugin_mod.RobommeHarnessPlugin):
                name = "robotics_only"
                default_theme = "RoboticsOnly"
                awr_theme_keywords = ()

            self.assertEqual(
                eeb_mod.list_untested_awr_candidates(
                    db_path=err0_db, limit=5, harness=_EmptyKwPlugin(), max_error_retries=None
                ),
                [],
            )

            # P1-19: cosci_db_from_config anchors relative data_dir at external/co-scientist
            rel_toml = root / "nested" / "sub" / "custom.toml"
            rel_toml.parent.mkdir(parents=True)
            rel_toml.write_text('[storage]\ndata_dir = "../../tmp/coscientist_data"\n', encoding="utf-8")
            self.assertEqual(
                eeb_mod.cosci_db_from_config(rel_toml),
                (ROOT / "tmp" / "coscientist_data" / "co_scientist.db").resolve(),
            )

            # 5. P1-9: verify_candidate_invariants catches ZeroInitLeaky & BatchNormLeaky, accepts Dropout causal model
            py_env = ROOT / "external" / "autoresearchclaw" / ".venv" / "bin" / "python"
            if not py_env.is_file():
                py_env = pathlib.Path(sys.executable)
            p19_probe = (
                "import sys\n"
                f"sys.path.insert(0, {str(ROOT)!r})\n"
                "import torch, torch.nn as nn\n"
                "from autoresearch.harnesses.robomme import prepare_eval\n"
                "class ZeroInitLeaky(nn.Module):\n"
                "    def __init__(self):\n"
                "        super().__init__()\n"
                "        self.base = nn.Linear(2056, 160)\n"
                "        self.leak = nn.Linear(2048, 160)\n"
                "        nn.init.zeros_(self.leak.weight)\n"
                "        nn.init.zeros_(self.leak.bias)\n"
                "    def forward(self, vis, states, demo_mask):\n"
                "        b, t, _ = vis.shape\n"
                "        x = torch.cat([vis, states], dim=-1)\n"
                "        fut = vis.mean(dim=1, keepdim=True).expand_as(vis)\n"
                "        return (self.base(x) + self.leak(fut)).view(b, t, 20, 8)\n"
                "class DoubleZeroSaddleLeaky(nn.Module):\n"
                "    def __init__(self):\n"
                "        super().__init__()\n"
                "        self.base = nn.Linear(2056, 160)\n"
                "        self.gate = nn.Parameter(torch.zeros(1))\n"
                "        self.leak = nn.Linear(2048, 160)\n"
                "        nn.init.zeros_(self.leak.weight)\n"
                "        nn.init.zeros_(self.leak.bias)\n"
                "    def forward(self, vis, states, demo_mask):\n"
                "        b, t, _ = vis.shape\n"
                "        x = torch.cat([vis, states], dim=-1)\n"
                "        fut = vis.mean(dim=1, keepdim=True).expand_as(vis)\n"
                "        return (self.base(x) + self.gate * self.leak(fut)).view(b, t, 20, 8)\n"
                "class BatchNormLeaky(nn.Module):\n"
                "    def __init__(self):\n"
                "        super().__init__()\n"
                "        self.proj = nn.Linear(2056, 32)\n"
                "        self.bn = nn.BatchNorm1d(32)\n"
                "        self.head = nn.Linear(32, 160)\n"
                "    def forward(self, vis, states, demo_mask):\n"
                "        b, t, _ = vis.shape\n"
                "        h = self.proj(torch.cat([vis, states], dim=-1))\n"
                "        h = self.bn(h.transpose(1, 2)).transpose(1, 2)\n"
                "        return self.head(h).view(b, t, 20, 8)\n"
                "class CausalWithDropout(nn.Module):\n"
                "    def __init__(self):\n"
                "        super().__init__()\n"
                "        self.proj = nn.Linear(2056, 32)\n"
                "        self.drop = nn.Dropout(0.2)\n"
                "        self.head = nn.Linear(32, 160)\n"
                "    def forward(self, vis, states, demo_mask):\n"
                "        b, t, _ = vis.shape\n"
                "        h = self.drop(torch.relu(self.proj(torch.cat([vis, states], dim=-1))))\n"
                "        return self.head(h).view(b, t, 20, 8)\n"
                "class ValidPositiveScaleCausal(nn.Module):\n"
                "    def __init__(self):\n"
                "        super().__init__()\n"
                "        self.proj = nn.Linear(2056, 160)\n"
                "        self.scale = nn.Parameter(torch.tensor(0.01))\n"
                "    def forward(self, vis, states, demo_mask):\n"
                "        b, t, _ = vis.shape\n"
                "        x = torch.cat([vis, states], dim=-1)\n"
                "        return (self.proj(x) / torch.sqrt(self.scale)).view(b, t, 20, 8)\n"
                "for bad in (ZeroInitLeaky, DoubleZeroSaddleLeaky, BatchNormLeaky):\n"
                "    try:\n"
                "        prepare_eval.verify_candidate_invariants(bad)\n"
                "    except RuntimeError as exc:\n"
                "        assert 'CAUSAL_LEAKAGE' in str(exc) or 'STREAMING_PREFIX' in str(exc), str(exc)\n"
                "    else:\n"
                "        raise AssertionError(f'{bad.__name__} bypassed causality check')\n"
                "for good in (CausalWithDropout, ValidPositiveScaleCausal):\n"
                "    rep = prepare_eval.verify_candidate_invariants(good)\n"
                "    assert rep['meta_device_verified'] is True\n"
                "print('P1_9_OK')\n"
            )
            cp_p19 = subprocess.run([str(py_env), "-c", p19_probe], capture_output=True, text=True, check=False)
            if cp_p19.returncode == 0:
                self.assertIn("P1_9_OK", cp_p19.stdout)
            elif "No module named 'torch'" not in cp_p19.stderr:
                self.fail(f"P1-9 causality probe failed: {cp_p19.stdout}\n{cp_p19.stderr}")

            # 6. P1-10: query_gpu_free_mb respects CUDA_VISIBLE_DEVICES (including case-insensitive None)
            for masked_val in ("", "-1", "None", "NoDevFiles"):
                with (
                    mock.patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": masked_val}, clear=False),
                    mock.patch.object(prepare_eval.subprocess, "run") as m_smi,
                ):
                    self.assertEqual(prepare_eval.query_gpu_free_mb(), (0, 0, "none"))
                    m_smi.assert_not_called()
            with (
                mock.patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": "2,3"}, clear=False),
                mock.patch.object(
                    prepare_eval.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="12000, 24000, RTX\n", stderr=""),
                ) as m_smi2,
            ):
                self.assertEqual(prepare_eval.query_gpu_free_mb(), (12000, 24000, "RTX"))
                called_cmd = m_smi2.call_args[0][0]
                self.assertIn("--id=2", called_cmd)

            # 7. P1-11: dynamic execution of run_sim_proxy client loop (exact 20th-retry reset boundary,
            #    bounded reset timeout, fail-fast add_buffer, dynamic ckpt label, and SIGKILL pg cleanup)
            pe_src = (ROOT / "autoresearch" / "harnesses" / "robomme" / "prepare_eval.py").read_text(encoding="utf-8")
            self.assertNotIn("ckpt79999\t", pe_src)
            self.assertIn("os.killpg(server_proc.pid, signal.SIGKILL)", pe_src)

            sim_stubs = root / "sim_stubs"
            (sim_stubs / "openpi_client").mkdir(parents=True)
            (sim_stubs / "openpi_client" / "__init__.py").write_text("", encoding="utf-8")
            (sim_stubs / "openpi_client" / "websocket_client_policy.py").write_text(
                "import os\n"
                "class MMEVLAWebsocketClientPolicy:\n"
                "    def __init__(self, host, port):\n"
                "        self.reset_calls = 0\n"
                "        self.fail_resets = int(os.environ.get('SIM_FAIL_RESETS', '0'))\n"
                "        self.fail_add = os.environ.get('SIM_FAIL_ADD', '0') == '1'\n"
                "    def reset(self):\n"
                "        self.reset_calls += 1\n"
                "        if self.reset_calls <= self.fail_resets:\n"
                "            return {'reset_finished': False}\n"
                "        return {'reset_finished': True}\n"
                "    def add_buffer(self, _buf):\n"
                "        return {'add_buffer_finished': not self.fail_add}\n"
                "    def infer(self, _obs):\n"
                "        return {'actions': [[0.0] * 8] * 16}\n",
                encoding="utf-8",
            )
            (sim_stubs / "env_runner.py").write_text(
                "class EnvRunner:\n"
                "    def __init__(self, task, videos, max_steps=10):\n"
                "        self.num_episodes = 1\n"
                "    def make_env(self, ep): pass\n"
                "    def get_init_obs(self):\n"
                "        return {'images': [0], 'wrist_images': [0], 'states': [0], 'task_goal': 'g'}\n"
                "    def step(self, act):\n"
                "        return (0, 0, 0), True, 'success'\n"
                "    def close_env(self): pass\n",
                encoding="utf-8",
            )
            (sim_stubs / "utils.py").write_text(
                "from collections import deque\n"
                "class EpisodeState:\n"
                "    def __init__(self):\n"
                "        self.image_buffer, self.wrist_image_buffer, self.state_buffer = [], [], []\n"
                "        self.exec_start_idx = 0\n"
                "        self.action_plan = deque()\n"
                "        self.count = 0\n"
                "    def get_current_obs(self): return 0, 0, 0\n"
                "    def clear_buffers(self): pass\n"
                "    def add_observation(self, *a): pass\n"
                "def pack_buffer(*a): return {}\n",
                encoding="utf-8",
            )
            stub_srv_py = root / "stub_server.py"
            stub_srv_py.write_text(
                "import os, signal, sys, time\n"
                "if os.environ.get('SIM_IGNORE_SIGTERM') == '1':\n"
                "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "print('Creating server', flush=True)\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )

            def _run_mocked_sim(out_sub: pathlib.Path, ckpt_dir: pathlib.Path, env_extra: dict[str, str]) -> dict[str, Any]:
                out_sub.mkdir(parents=True, exist_ok=True)
                orig_popen = prepare_eval.subprocess.Popen
                orig_run = prepare_eval.subprocess.run
                spawned_pids: list[int] = []

                def _fake_popen(cmd: list[str], **kw: Any) -> Any:
                    if any("serve_policy.py" in str(a) for a in cmd):
                        kw["cwd"] = str(root)
                        srv_env = dict(kw.get("env") or os.environ)
                        srv_env.update(env_extra)
                        kw["env"] = srv_env
                        p = orig_popen([sys.executable, str(stub_srv_py)], **kw)
                        spawned_pids.append(p.pid)
                        return p
                    return orig_popen(cmd, **kw)

                def _fake_run(cmd: list[str], **kw: Any) -> Any:
                    code_str = cmd[2]
                    # Speed up 0.25s sleeps in test and inject our stub modules ahead of sys.path
                    code_str = code_str.replace("time.sleep(0.25)", "time.sleep(0.001)")
                    code_str = f"import sys; sys.path.insert(0, {str(sim_stubs)!r})\n" + code_str
                    run_env = os.environ.copy()
                    run_env.update(env_extra)
                    return orig_run([sys.executable, "-c", code_str], env=run_env, **kw)

                with (
                    mock.patch.object(prepare_eval, "query_gpu_free_mb", return_value=(20_000, 24_000, "GPU")),
                    mock.patch.object(prepare_eval, "check_offscreen_render_variance", return_value=(True, 10.0, "ok")),
                    mock.patch.object(prepare_eval.subprocess, "Popen", side_effect=_fake_popen),
                    mock.patch.object(prepare_eval.subprocess, "run", side_effect=_fake_run),
                    mock.patch.object(prepare_eval.time, "sleep", return_value=None),
                ):
                    try:
                        return prepare_eval.run_sim_proxy(
                            output_dir=out_sub,
                            checkpoint_dir=ckpt_dir,
                            tasks=("PatternLock",),
                            episodes_per_task=1,
                            max_steps=5,
                        )
                    finally:
                        self.assertEqual(len(spawned_pids), 1)
                        with self.assertRaises(ProcessLookupError):
                            os.kill(spawned_pids[0], 0)

            # 20 failed resets then True on the 21st call (20th retry) MUST succeed, write ckpt40000,
            # and SIGKILL a SIGTERM-ignoring server process group in finally.
            sim_parent = root / "sim_runs"
            sim_ok = _run_mocked_sim(
                sim_parent / "run_ok",
                root / "ckpts" / "40000",
                {"SIM_FAIL_RESETS": "20", "SIM_FAIL_ADD": "0", "SIM_IGNORE_SIGTERM": "1"},
            )
            self.assertEqual(sim_ok["proxy_sr"], 1.0)
            tsv_txt = (sim_parent / "results.tsv").read_text(encoding="utf-8")
            self.assertIn("\tckpt40000\t", tsv_txt)
            self.assertNotIn("ckpt79999", tsv_txt)

            # 21 failed resets MUST fail fast with RuntimeError (no infinite loop)
            with self.assertRaisesRegex(RuntimeError, "websocket reset did not finish"):
                _run_mocked_sim(
                    sim_parent / "run_rst_fail",
                    root / "ckpts" / "40000",
                    {"SIM_FAIL_RESETS": "21", "SIM_FAIL_ADD": "0"},
                )

            # Failed add_buffer MUST fail fast with RuntimeError
            with self.assertRaisesRegex(RuntimeError, "websocket add_buffer did not finish"):
                _run_mocked_sim(
                    sim_parent / "run_add_fail",
                    root / "ckpts" / "40000",
                    {"SIM_FAIL_RESETS": "0", "SIM_FAIL_ADD": "1"},
                )

            # 8. P1-13: load_harness accepts Path & picks subclass over imported RobommeHarnessPlugin
            sub_dir = root / "sub_harness"
            sub_dir.mkdir()
            (sub_dir / "plugin.py").write_text(
                "from autoresearch.harnesses.robomme.plugin import RobommeHarnessPlugin\n"
                "class CustomSubPlugin(RobommeHarnessPlugin):\n"
                "    name = 'custom_sub_leaf'\n",
                encoding="utf-8",
            )
            loaded_sub = load_harness(sub_dir)
            self.assertEqual(loaded_sub.name, "custom_sub_leaf")

            # P1-13: run_ideate passes temp config overriding data_dir when explicit cosci_db differs
            captured_cmds: list[list[str]] = []
            seen_cfg_text: list[str] = []

            class _FakePopen:
                def __init__(self, cmd: list[str], **_kw: Any) -> None:
                    captured_cmds.append(list(cmd))
                    cfg_p = pathlib.Path(cmd[cmd.index("--config") + 1])
                    seen_cfg_text.append(cfg_p.read_text(encoding="utf-8"))
                def wait(self, timeout: float | None = None) -> int:
                    return 0
                def poll(self) -> int:
                    return 0

            with mock.patch.object(lc_mod.subprocess, "Popen", side_effect=_FakePopen):
                lc_mod.run_ideate(
                    "goal", harness="robomme", cosci_db=cosci_db, compact_db=pref_db
                )
            self.assertEqual(len(captured_cmds), 1)
            used_cfg = pathlib.Path(captured_cmds[0][captured_cmds[0].index("--config") + 1])
            self.assertFalse(used_cfg.exists(), "Temporary override TOML must be cleaned up")
            self.assertIn(str(cosci_db.parent.resolve()), seen_cfg_text[0])

            # _build_cosci_config_with_data_dir handles inline comments on [storage] header without duplicate tables
            import tomllib

            commented_toml = root / "commented.toml"
            commented_toml.write_text('[storage] # local sqlite\ndata_dir = "./old"\n', encoding="utf-8")
            out_toml = lc_mod._build_cosci_config_with_data_dir(commented_toml, root / "new_data")
            try:
                parsed_toml = tomllib.loads(out_toml.read_text(encoding="utf-8"))
                self.assertEqual(parsed_toml["storage"]["data_dir"], str((root / "new_data").resolve()))
            finally:
                out_toml.unlink(missing_ok=True)

            # CJK multi-term query matching in export_experiment_brief
            self.assertGreater(
                eeb_mod._query_match_score("三维记忆 视觉编码", "面向动态场景的三维记忆与视觉编码机制"),
                0,
            )

            # P1-13: export_robomme_proxy_slice atomic scp leaves no partial dest on scp failure
            atomic_dest = root / "atomic.tar.gz"
            with mock.patch.object(
                robomme_plugin_mod.subprocess,
                "run",
                side_effect=[
                    subprocess.CompletedProcess(args=[], returncode=0, stdout='{"episodes":1}\n', stderr=""),
                    subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="broken pipe"),
                    subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
                ],
            ):
                with self.assertRaises(RuntimeError):
                    robomme_plugin_mod.export_robomme_proxy_slice(dest_tar_gz=atomic_dest)
            self.assertFalse(atomic_dest.exists())

            # 9. P1-14: record_empirical_outcome updates summary/reason/FTS/vector atomically on re-eval
            mi_mod.record_empirical_outcome(
                run_id="r-reeval-1",
                item_id="cosci:h_reeval",
                domain="robomme",
                backend="ssh3",
                primary_metric_key="proxy_score",
                primary_metric_value=0.40,
                hypothesis_title="Reeval Idea",
                hypothesis_summary="Initial summary alpha",
                source_framework="co-scientist",
                target_repo="ssh3:/r",
                eval_mode="feature-proxy",
                stage15_decision="PIVOT",
                failure_diagnosis="old_token_alpha",
                db_path=pref_db,
            )
            mi_mod.record_empirical_outcome(
                run_id="r-reeval-2",
                item_id="cosci:h_reeval",
                domain="robomme",
                backend="ssh3",
                primary_metric_key="proxy_score",
                primary_metric_value=0.98,
                hypothesis_title="Reeval Idea",
                hypothesis_summary="Updated summary beta_magic_token",
                source_framework="co-scientist",
                target_repo="ssh3:/r",
                eval_mode="feature-proxy",
                stage15_decision="PROCEED",
                failure_diagnosis="new_token_beta_diag",
                db_path=pref_db,
            )
            hits_beta = mi_mod.search_memory("new_token_beta_diag", db_path=pref_db, top_k=3)
            self.assertTrue(any(h["item_id"] == "cosci:h_reeval" for h in hits_beta))
            hits_sum = mi_mod.search_memory("beta_magic_token", db_path=pref_db, top_k=3)
            self.assertTrue(any(h["item_id"] == "cosci:h_reeval" for h in hits_sum))

            # 10. P1-17: bootstrap_external verifies patch_sha256 before writing, resets dirty index & stray overlays
            be_root = root / "be_test"
            fake_repo = be_root / "external" / "co-scientist"
            fake_repo.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(fake_repo)], check=True)
            subprocess.run(["git", "-C", str(fake_repo), "config", "user.email", "t@t"], check=True)
            subprocess.run(["git", "-C", str(fake_repo), "config", "user.name", "t"], check=True)
            (fake_repo / "co_scientist").mkdir()
            (fake_repo / "co_scientist" / "a.py").write_text("x = 1\n", encoding="utf-8")
            (fake_repo / "co_scientist" / "b.py").write_text("y = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(fake_repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(fake_repo), "commit", "-q", "-m", "init"], check=True)
            (fake_repo / "co_scientist" / "a.py").write_text("x = 2\n", encoding="utf-8")
            (fake_repo / "co_scientist" / "ov.py").write_text("z = 1\n", encoding="utf-8")
            mini_specs = {
                "co-scientist": {
                    "rel_path": "external/co-scientist",
                    "upstream_url": str(fake_repo),
                    "overlay_allow_prefixes": ("co_scientist/",),
                }
            }
            patch_dir = root / "be_patches"
            with mock.patch.object(be_mod, "EXTERNAL_SPECS", mini_specs):
                # Dirty index rejected on export
                subprocess.run(["git", "-C", str(fake_repo), "add", "co_scientist/a.py"], check=True)
                with self.assertRaises(RuntimeError):
                    be_mod.export_external_patches(source_root=be_root, patch_root=patch_dir)
                subprocess.run(["git", "-C", str(fake_repo), "reset", "-q"], check=True)
                be_mod.export_external_patches(source_root=be_root, patch_root=patch_dir)

                # Tampered patch rejected BEFORE modifying target repo
                target_root = root / "be_target"
                target_repo = target_root / "external" / "co-scientist"
                subprocess.run(["git", "clone", "-q", str(fake_repo), str(target_repo)], check=True)
                orig_a = (target_repo / "co_scientist" / "a.py").read_text(encoding="utf-8")
                pf = patch_dir / "co-scientist.patch"
                orig_patch = pf.read_text(encoding="utf-8")
                pf.write_text(orig_patch + "# tampered\n", encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    be_mod.apply_external_patches(target_root=target_root, patch_root=patch_dir)
                self.assertEqual((target_repo / "co_scientist" / "a.py").read_text(encoding="utf-8"), orig_a)
                self.assertFalse((target_repo / "co_scientist" / "ov.py").exists())
                pf.write_text(orig_patch, encoding="utf-8")

                # Dirty index + extra modified file + stray overlay cleaned up by --reset-modified
                (target_repo / "co_scientist" / "b.py").write_text("y = 999\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(target_repo), "add", "co_scientist/b.py"], check=True)
                (target_repo / "co_scientist" / "stray.py").write_text("bad\n", encoding="utf-8")
                app_res = be_mod.apply_external_patches(
                    target_root=target_root, patch_root=patch_dir, reset_modified=True
                )
                self.assertTrue(app_res["ok"])
                self.assertFalse((target_repo / "co_scientist" / "stray.py").exists())
                self.assertEqual((target_repo / "co_scientist" / "b.py").read_text(encoding="utf-8"), "y = 1\n")

    def test_p1_1_3_7_8_12_13_14_regressions(self) -> None:
        """Targeted regressions for P1-1, P1-3 (run_cycle), P1-7, P1-8, P1-12, P1-13, and P1-14."""
        import shutil
        import signal
        import threading
        import tomllib
        from unittest import mock

        import autoresearch.bootstrap_external as be_mod
        import autoresearch.colab_bridge as cb_mod
        import autoresearch.export_experiment_brief as eeb_mod
        import autoresearch.loop_controller as lc_mod
        import autoresearch.memory_index as mi_mod
        from autoresearch.harnesses import load_harness

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # ----------------------------------------------------------
            # P1-1: cosci_db tilde expansion, filename validation, and
            #       LEGACY_COSCI_DB config override when cosci_db=None
            # ----------------------------------------------------------
            fake_home = root / "tilde_home"
            tilde_dir = fake_home / "cosci_data"
            tilde_dir.mkdir(parents=True)
            tilde_db = tilde_dir / "co_scientist.db"
            schema_sql = (
                ROOT / "external" / "co-scientist" / "co_scientist" / "storage" / "schema.sql"
            ).read_text(encoding="utf-8")
            cc = sqlite3.connect(str(tilde_db))
            cc.executescript(schema_sql)
            cc.execute(
                "INSERT INTO sessions (id, created_at, updated_at, status, research_goal, research_plan, config_snapshot, budget_tokens, budget_usd) "
                "VALUES ('s_tilde', '2026-12-07T00:00:00Z', '2026-12-07T00:00:01Z', 'done', 'RoboMME VLA memory', '{}', '{}', 1000, 1.0)"
            )
            cc.execute(
                "INSERT INTO hypotheses (id, session_id, created_at, created_by, strategy, parent_ids, title, summary, full_text, artifact_path, elo, matches_played, state) "
                "VALUES ('h_tilde', 's_tilde', '2026-12-07T00:00:02Z', 'generation', 'literature', '[]', 'Tilde VLA', 'RoboMME summary', 'Body', '', 1300.0, 2, 'in_tournament')"
            )
            cc.commit()
            cc.close()

            with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
                self.assertEqual(
                    lc_mod._list_cosci_sessions(pathlib.Path("~/cosci_data/co_scientist.db")),
                    ["s_tilde"],
                )
                tilde_briefs = eeb_mod.export_from_coscientist(
                    cosci_db=pathlib.Path("~/cosci_data/co_scientist.db"),
                    harness="robomme",
                    only_untested=False,
                )
                self.assertEqual([b["item_id"] for b in tilde_briefs], ["cosci:h_tilde"])

            # Non-co_scientist.db filename rejected in run_ideate
            with self.assertRaisesRegex(ValueError, "co_scientist.db"):
                lc_mod.run_ideate(
                    "goal",
                    harness="robomme",
                    cosci_db=root / "wrong_name.sqlite3",
                )

            # When cosci_db=None and LEGACY_COSCI_DB exists (while DEFAULT_COSCI_DB does not),
            # run_ideate MUST override [storage].data_dir to LEGACY_COSCI_DB.parent!
            legacy_dir = root / "legacy_cosci"
            legacy_dir.mkdir()
            legacy_db = legacy_dir / "co_scientist.db"
            shutil.copy2(tilde_db, legacy_db)
            missing_default_db = root / "missing_default" / "co_scientist.db"
            base_cfg_toml = root / "base_cosci.toml"
            base_cfg_toml.write_text(
                f'[storage]\ndata_dir = "{missing_default_db.parent.as_posix()}"\n',
                encoding="utf-8",
            )
            seen_override_data_dirs: list[str] = []

            class _FakeIdeatePopen:
                pid = -1

                def __init__(self, cmd: list[str], **_kw: Any) -> None:
                    cfg_p = pathlib.Path(cmd[cmd.index("--config") + 1])
                    parsed = tomllib.loads(cfg_p.read_text(encoding="utf-8"))
                    seen_override_data_dirs.append(parsed["storage"]["data_dir"])

                def wait(self, timeout: float | None = None) -> int:
                    return 0

                def poll(self) -> int | None:
                    return 0

            robo_plugin = load_harness("robomme")
            with (
                mock.patch.object(eeb_mod, "DEFAULT_COSCI_DB", missing_default_db),
                mock.patch.object(eeb_mod, "LEGACY_COSCI_DB", legacy_db),
                mock.patch.object(robo_plugin, "coscientist_config_path", return_value=base_cfg_toml),
                mock.patch.object(lc_mod.subprocess, "Popen", side_effect=_FakeIdeatePopen),
            ):
                out_leg = lc_mod.run_ideate(
                    "RoboMME VLA memory",
                    harness=robo_plugin,
                    cosci_db=None,
                    compact_db=root / "empty_compact.sqlite3",
                )
            self.assertEqual(seen_override_data_dirs, [str(legacy_dir.resolve())])
            self.assertEqual([b["item_id"] for b in out_leg], ["cosci:h_tilde"])

            # ----------------------------------------------------------
            # P1-3 (run_cycle): Pruned round-shared keep_alive=True VM is
            #       stopped via tracked backend endpoint on round cleanup
            # ----------------------------------------------------------
            pdir = root / "p1_3_dom"
            pdir.mkdir()
            (pdir / "cand.py").write_text("VAL = 1.0\n", encoding="utf-8")
            (pdir / "cosci.toml").write_text(
                f'[storage]\ndata_dir = "{root.as_posix()}"\n', encoding="utf-8"
            )
            (pdir / "rc.yaml").write_text(
                "project:\n  name: p13\n  mode: full-auto\n"
                "research:\n  topic: p13\n"
                "runtime:\n  timezone: UTC\n"
                "notifications:\n  channel: console\n"
                "knowledge_base:\n  backend: markdown\n  root: tmp/rc_kb\n"
                "llm:\n  provider: acp\n  primary_model: gemini-4-neon-high\n"
                "  acp:\n    agent: agy\n    transport: stdio\n"
                "experiment:\n  mode: colab_cli\n  colab_cli:\n    colab_binary: colab\n    auto_proxy: false\n",
                encoding="utf-8",
            )
            (pdir / "plugin.py").write_text(
                "import pathlib\n"
                "from autoresearch.harnesses.base import HarnessPlugin, IterationVerdict, OutcomeVerdict\n"
                "HERE = pathlib.Path(__file__).resolve().parent\n"
                "class P13Dom(HarnessPlugin):\n"
                "    name = 'p13_dom'\n"
                "    default_theme = 'P13'\n"
                "    default_goal = 'P13 goal'\n"
                "    default_query = 'p13'\n"
                "    awr_theme_keywords = ('P13',)\n"
                "    editable_filename = 'cand.py'\n"
                "    primary_metric = 'score'\n"
                "    metric_direction = 'maximize'\n"
                "    def baseline_candidate_path(self): return HERE / 'cand.py'\n"
                "    def coscientist_config_path(self): return HERE / 'cosci.toml'\n"
                "    def researchclaw_config_path(self, backend='local'): return HERE / 'rc.yaml'\n"
                "    def target_harness_label(self, backend='local'): return 'p13_dom'\n"
                "    def target_repo_label(self, backend='local'): return 'p13_dom'\n"
                "    def build_synthesis_prompt(self, b, c, f): return 'synth'\n"
                "    def validate_candidate_code(self, c): return True, 'ok'\n"
                "    def stage_iteration_project(self, d, **kw):\n"
                "        d.mkdir(parents=True, exist_ok=True)\n"
                "        (d / 'main.py').write_text('print(\"score: 0.9\")\\n', encoding='utf-8')\n"
                "        return {'entry_point': 'main.py'}\n"
                "    def is_better_score(self, a, b): return a > b\n"
                "    def score_iteration(self, i, m): return IterationVerdict(ok=True, primary_score=m['score'])\n"
                "    def decide_outcome(self, m): return OutcomeVerdict(decision='PROCEED', diagnosis='ok', primary_score=m['score'])\n"
                "def get_harness(): return P13Dom()\n",
                encoding="utf-8",
            )
            p13_plugin = load_harness(pdir)
            p13_srv = root / "p13_srv.json"
            p13_srv.write_text(
                json.dumps({"live": [], "stop_calls": [], "exec_n": 0}),
                encoding="utf-8",
            )
            fake_bin = root / "p13_bin"
            fake_bin.mkdir()
            # Fake agy ACP
            fake_agy = fake_bin / "agy"
            fake_agy.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "for ln in sys.stdin:\n"
                "    m = json.loads(ln); rid = m.get('id'); meth = m.get('method')\n"
                "    if meth == 'initialize': print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'protocolVersion':1}}), flush=True)\n"
                "    elif meth == 'session/new': print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'sessionId':'s1','models':{'currentModelId':'gemini-4-neon-high'}}}), flush=True)\n"
                "    elif meth == 'session/set_model': print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{}}), flush=True)\n"
                "    elif meth == 'session/prompt':\n"
                "        print(json.dumps({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':'s1','update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'```python\\nVAL = 2.0\\n```'}}}}), flush=True)\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'stopReason':'end_turn'}}), flush=True)\n"
                "    elif meth == 'session/close': sys.exit(0)\n",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)
            # Fake colab matching google-colab-cli 0.8.1: exec 1 succeeds, exec 2 hits 401/404 and prunes sessions.json
            fake_colab = fake_bin / "colab"
            fake_colab.write_text(
                f"#!{sys.executable}\n"
                "import json, pathlib, sys\n"
                f"SRV = pathlib.Path({str(p13_srv)!r})\n"
                "srv = json.loads(SRV.read_text(encoding='utf-8'))\n"
                "args = sys.argv[1:]\n"
                "cfg = ''\n"
                "i = 0\n"
                "while i < len(args):\n"
                "    if args[i] in ('--config', '-c'): cfg = args[i+1]; i += 2\n"
                "    elif args[i] in ('--auth', '--client-oauth-config'): i += 2\n"
                "    elif args[i] in ('--public-api', '--no-public-api'): i += 1\n"
                "    else: break\n"
                "sub = args[i] if i < len(args) else ''\n"
                "rest = args[i+1:]\n"
                "sess = rest[rest.index('-s') + 1] if '-s' in rest else ''\n"
                "store = json.loads(pathlib.Path(cfg).read_text()) if (cfg and pathlib.Path(cfg).is_file()) else {}\n"
                "if sub == 'sessions':\n"
                "    by_ep = {v['endpoint']: k for k, v in store.items() if isinstance(v, dict) and 'endpoint' in v}\n"
                "    for ep in srv['live']:\n"
                "        print(f\"[{by_ep.get(ep, '?')}] {ep} | Hardware: A100 | Shape: STANDARD | Variant: GPU\")\n"
                "    sys.exit(0)\n"
                "if sub == 'new':\n"
                "    ep = f'm-s-round-{len(srv[\"live\"]) + 1}'\n"
                "    srv['live'].append(ep); SRV.write_text(json.dumps(srv))\n"
                "    store[sess] = {'name': sess, 'endpoint': ep, 'token': 't', 'url': 'https://rt.example'}\n"
                "    if cfg: pathlib.Path(cfg).write_text(json.dumps(store))\n"
                "    print('[colab] Session READY.'); sys.exit(0)\n"
                "if sub == 'upload': sys.exit(0)\n"
                "if sub == 'exec':\n"
                "    srv['exec_n'] += 1; SRV.write_text(json.dumps(srv))\n"
                "    if srv['exec_n'] == 2:\n"
                "        store.pop(sess, None)\n"
                "        if cfg: pathlib.Path(cfg).write_text(json.dumps(store))\n"
                "        print(f\"[colab] Session '{sess}' appears to be lost (404/401). Cleaning up.\")\n"
                "        sys.exit(1)\n"
                "    print('score: 0.9')\n"
                "    print('__RC_COLAB_META__:{\"returncode\":0,\"timed_out\":false,\"elapsed_sec\":0.1,\"gpu\":\"A100\"}')\n"
                "    sys.exit(0)\n"
                "if sub == 'stop':\n"
                "    srv['stop_calls'].append(sess)\n"
                "    if sess in store:\n"
                "        ep = store[sess]['endpoint']\n"
                "        if ep in srv['live']: srv['live'].remove(ep)\n"
                "        store.pop(sess, None)\n"
                "        if cfg: pathlib.Path(cfg).write_text(json.dumps(store))\n"
                "        SRV.write_text(json.dumps(srv)); sys.exit(0)\n"
                "    if sess in srv['live']:\n"
                "        srv['live'].remove(sess); SRV.write_text(json.dumps(srv)); sys.exit(0)\n"
                "    SRV.write_text(json.dumps(srv))\n"
                "    sys.stderr.write(f\"[colab] Session '{sess}' not found.\\n\"); sys.exit(1)\n"
                "sys.exit(2)\n",
                encoding="utf-8",
            )
            fake_colab.chmod(0o755)
            p13_cosci = root / "co_scientist.db"
            c13 = sqlite3.connect(str(p13_cosci))
            c13.executescript(schema_sql)
            c13.execute(
                "INSERT INTO sessions (id, created_at, updated_at, status, research_goal, research_plan, config_snapshot, budget_tokens, budget_usd) "
                "VALUES ('s13', '2026-12-07T00:00:00Z', '2026-12-07T00:00:01Z', 'done', 'P13 goal', '{}', '{}', 1000, 1.0)"
            )
            for idx in (1, 2):
                c13.execute(
                    "INSERT INTO hypotheses (id, session_id, created_at, created_by, strategy, parent_ids, title, summary, full_text, artifact_path, elo, matches_played, state) "
                    "VALUES (?, 's13', '2026-12-07T00:00:02Z', 'generation', 'literature', '[]', ?, 'P13', 'Body', '', ?, 2, 'in_tournament')",
                    (f"h13_{idx}", f"P13 H{idx}", 1400.0 - idx),
                )
            c13.commit()
            c13.close()
            p13_mem = root / "p13_mem.sqlite3"
            mi_mod.open_db(p13_mem).close()
            p13_out = root / "p13_cycle"
            with mock.patch.dict(
                os.environ,
                {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"},
            ):
                cyc13 = lc_mod.run_cycle(
                    goal="P13 goal",
                    harness=p13_plugin,
                    backend="colab_cli",
                    rounds=1,
                    evals_per_round=2,
                    max_iterations=1,
                    reuse_untested=True,
                    fallback_awr=False,
                    db_path=p13_mem,
                    cosci_db=p13_cosci,
                    cycle_output_dir=p13_out,
                    ideate_fn=lambda *_a, **_kw: [],
                    eval_fn=lc_mod.evaluate_brief_with_autoresearchclaw,
                )
            p13_after = json.loads(p13_srv.read_text(encoding="utf-8"))
            self.assertEqual(
                p13_after["live"],
                [],
                f"run_cycle leaked pruned round-shared VM: {p13_after}",
            )
            self.assertIn("m-s-round-1", p13_after["stop_calls"])
            self.assertFalse(
                (p13_out / f"_round_{cyc13['cycle_id']}_1_colab_sessions.json").exists()
            )

            # ----------------------------------------------------------
            # P1-7: colab_bridge exact email hint matching
            # ----------------------------------------------------------
            cb_home = root / "cb_home"
            joann = cb_home / "Library" / "CloudStorage" / "GoogleDrive-joann@example.org" / "My Drive"
            ann = cb_home / "Library" / "CloudStorage" / "GoogleDrive-ann@example.org" / "My Drive"
            joann.mkdir(parents=True)
            self.assertEqual(
                cb_mod.discover_local_google_drives(
                    home=cb_home, account_hint="ann@example.org", strict_hint=True
                ),
                [],
            )
            self.assertEqual(
                cb_mod.discover_local_google_drives(
                    home=cb_home, account_hint="ann@", strict_hint=True
                ),
                [],
            )
            ann.mkdir(parents=True)
            self.assertEqual(
                cb_mod.discover_local_google_drives(
                    home=cb_home, account_hint="ann@example.org", strict_hint=True
                ),
                [ann],
            )
            self.assertEqual(
                set(
                    cb_mod.discover_local_google_drives(
                        home=cb_home, account_hint="example.org", strict_hint=True
                    )
                ),
                {ann, joann},
            )

            # ----------------------------------------------------------
            # P1-8: prepare_eval causality probe preserves frozen params,
            #       non-tensor extra_state, empty trainable_params, Dropout,
            #       and isolates caller RNG state (runs under torch venv)
            # ----------------------------------------------------------
            rc_venv_py = ROOT / "external" / "autoresearchclaw" / ".venv" / "bin" / "python"
            torch_py = rc_venv_py if rc_venv_py.is_file() else pathlib.Path(sys.executable)
            p18_probe = (
                "import sys, torch, torch.nn as nn\n"
                f"sys.path.insert(0, {str(ROOT)!r})\n"
                "from autoresearch.harnesses.robomme import prepare_eval\n"
                "class FrozenAndExtraStateCausal(nn.Module):\n"
                "    def __init__(self):\n"
                "        super().__init__()\n"
                "        self.frozen_zero = nn.Parameter(torch.zeros(4), requires_grad=False)\n"
                "        self.proj = nn.Linear(2056, 160)\n"
                "        self.drop = nn.Dropout(0.1)\n"
                "        self._meta = {'version': 1, 'tag': 'ok'}\n"
                "    def get_extra_state(self):\n"
                "        return dict(self._meta)\n"
                "    def set_extra_state(self, state):\n"
                "        self._meta = dict(state)\n"
                "    def forward(self, vis, states, demo_mask):\n"
                "        if vis.device.type != 'meta':\n"
                "            assert float(self.frozen_zero.abs().max().item()) == 0.0, 'frozen param mutated!'\n"
                "        x = torch.cat([vis, states], dim=-1)\n"
                "        y = self.proj(self.drop(x))\n"
                "        return y.view(vis.shape[0], vis.shape[1], 20, 8)\n"
                "class AllFrozenCausal(nn.Module):\n"
                "    def __init__(self):\n"
                "        super().__init__()\n"
                "        self.frozen_w = nn.Parameter(torch.zeros(2056, 160), requires_grad=False)\n"
                "    def forward(self, vis, states, demo_mask):\n"
                "        if vis.device.type != 'meta':\n"
                "            assert float(self.frozen_w.abs().max().item()) == 0.0, 'frozen_w mutated!'\n"
                "        x = torch.cat([vis, states], dim=-1)\n"
                "        return (x @ self.frozen_w).view(vis.shape[0], vis.shape[1], 20, 8)\n"
                "class TrainOnlyNonLeafExtraState(nn.Module):\n"
                "    def __init__(self):\n"
                "        super().__init__()\n"
                "        self.proj = nn.Linear(2056, 160)\n"
                "        self._buf = None\n"
                "    def get_extra_state(self):\n"
                "        return {'tag': 'v1', 'buf': self._buf}\n"
                "    def set_extra_state(self, state):\n"
                "        self._buf = state.get('buf')\n"
                "    def forward(self, vis, states, demo_mask):\n"
                "        out = self.proj(torch.cat([vis, states], dim=-1))\n"
                "        if self.training:\n"
                "            self._buf = out[:, :1, :2]\n"
                "        return out.view(vis.shape[0], vis.shape[1], 20, 8)\n"
                "orig_fork = torch.random.fork_rng\n"
                "fork_kw = []\n"
                "def _spy_fork(*a, **kw):\n"
                "    fork_kw.append((a, kw))\n"
                "    return orig_fork(*a, **kw)\n"
                "torch.random.fork_rng = _spy_fork\n"
                "try:\n"
                "    torch.manual_seed(987654)\n"
                "    rng_before = torch.get_rng_state().clone()\n"
                "    expected_next = torch.randn(4)\n"
                "    torch.set_rng_state(rng_before)\n"
                "    rep1 = prepare_eval.verify_candidate_invariants(FrozenAndExtraStateCausal)\n"
                "    assert rep1['meta_device_verified'] is True\n"
                "    actual_next = torch.randn(4)\n"
                "    assert torch.equal(expected_next, actual_next), 'RNG state leaked out of verify_candidate_invariants!'\n"
                "    rep2 = prepare_eval.verify_candidate_invariants(AllFrozenCausal)\n"
                "    assert rep2['meta_device_verified'] is True\n"
                "    rep3 = prepare_eval.verify_candidate_invariants(TrainOnlyNonLeafExtraState)\n"
                "    assert rep3['meta_device_verified'] is True\n"
                "    assert fork_kw and all(kw.get('devices') == [] for _a, kw in fork_kw), f'fork_rng must pass devices=[]: {fork_kw}'\n"
                "finally:\n"
                "    torch.random.fork_rng = orig_fork\n"
                "print('P1_8_OK')\n"
            )
            cp_p18 = subprocess.run(
                [str(torch_py), "-c", p18_probe],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                cp_p18.returncode,
                0,
                f"P1-8 torch probe failed:\nSTDOUT:\n{cp_p18.stdout}\nSTDERR:\n{cp_p18.stderr}",
            )
            self.assertIn("P1_8_OK", cp_p18.stdout)

            # Also verify prepare_eval.py's run_sim_proxy finally unconditionally killpg(SIGKILL)
            pe_src = (
                ROOT / "autoresearch" / "harnesses" / "robomme" / "prepare_eval.py"
            ).read_text(encoding="utf-8")
            self.assertIn("os.killpg(server_proc.pid, signal.SIGKILL)", pe_src)
            # Confirm SIGKILL is NOT nested inside `except Exception:` of `server_proc.wait(timeout=10)`
            finally_idx = pe_src.index("srv_log.close()")
            finally_block = pe_src[finally_idx : finally_idx + 700]
            self.assertIn(
                "        try:\n"
                "            server_proc.wait(timeout=10)\n"
                "        except Exception:\n"
                "            pass\n"
                "        try:\n"
                "            os.killpg(server_proc.pid, signal.SIGKILL)",
                finally_block,
            )

            # ----------------------------------------------------------
            # P1-12: bootstrap_external pre-mutation git apply --check
            #        prevents mutating repo 1 when repo 2 cannot apply
            # ----------------------------------------------------------
            be2_root = root / "be2_src"
            r1_src = be2_root / "external" / "repo1"
            r2_src = be2_root / "external" / "repo2"
            for rdir, pkg in ((r1_src, "pkg1"), (r2_src, "pkg2")):
                (rdir / pkg).mkdir(parents=True)
                (rdir / pkg / "m.py").write_text("v = 1\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(rdir), "init", "-q"], check=True)
                subprocess.run(["git", "-C", str(rdir), "config", "user.email", "t@e.com"], check=True)
                subprocess.run(["git", "-C", str(rdir), "config", "user.name", "t"], check=True)
                subprocess.run(["git", "-C", str(rdir), "add", "."], check=True)
                subprocess.run(["git", "-C", str(rdir), "commit", "-q", "-m", "base"], check=True)
                (rdir / pkg / "m.py").write_text("v = 2\n", encoding="utf-8")
                (rdir / pkg / "ov.py").write_text("ov = 1\n", encoding="utf-8")
            two_specs = {
                "repo1": {"rel_path": "external/repo1", "upstream_url": str(r1_src), "overlay_allow_prefixes": ("pkg1/",)},
                "repo2": {"rel_path": "external/repo2", "upstream_url": str(r2_src), "overlay_allow_prefixes": ("pkg2/",)},
            }
            pdir2 = root / "be2_patches"
            with mock.patch.object(be_mod, "EXTERNAL_SPECS", two_specs):
                be_mod.export_external_patches(source_root=be2_root, patch_root=pdir2)
                tgt2 = root / "be2_tgt"
                r1_tgt = tgt2 / "external" / "repo1"
                r2_tgt = tgt2 / "external" / "repo2"
                subprocess.run(["git", "clone", "-q", str(r1_src), str(r1_tgt)], check=True)
                subprocess.run(["git", "clone", "-q", str(r2_src), str(r2_tgt)], check=True)
                # Introduce conflicting unstaged edit in repo2 so git apply --check fails
                (r2_tgt / "pkg2" / "m.py").write_text("v = 999_CONFLICT\n", encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "git apply --check failed"):
                    be_mod.apply_external_patches(
                        target_root=tgt2, patch_root=pdir2, reset_modified=False
                    )
                # Repo 1 MUST remain completely untouched!
                self.assertEqual((r1_tgt / "pkg1" / "m.py").read_text(encoding="utf-8"), "v = 1\n")
                self.assertFalse((r1_tgt / "pkg1" / "ov.py").exists())
                # Restore m.py, add stray unexported overlay in repo2 -> preflight must reject before mutating repo1!
                (r2_tgt / "pkg2" / "m.py").write_text("v = 1\n", encoding="utf-8")
                (r2_tgt / "pkg2" / "stray_unexported.py").write_text("bad = 1\n", encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "unexported overlay"):
                    be_mod.apply_external_patches(
                        target_root=tgt2, patch_root=pdir2, reset_modified=False
                    )
                self.assertEqual((r1_tgt / "pkg1" / "m.py").read_text(encoding="utf-8"), "v = 1\n")
                self.assertFalse((r1_tgt / "pkg1" / "ov.py").exists())

            # ----------------------------------------------------------
            # P1-13: _terminate_process_group unconditionally sends SIGKILL
            #        even after clean leader exit on SIGTERM
            # ----------------------------------------------------------
            sent_sigs: list[tuple[int, int]] = []

            class _CleanLeaderProc:
                pid = 515151

                def wait(self, timeout: float | None = None) -> int:
                    return 0

            with mock.patch(
                "os.killpg",
                side_effect=lambda pgid, sig: sent_sigs.append((pgid, int(sig))),
            ):
                lc_mod._terminate_process_group(_CleanLeaderProc())  # type: ignore[arg-type]
            self.assertEqual(
                sent_sigs,
                [(515151, int(signal.SIGTERM)), (515151, int(signal.SIGKILL))],
            )

            # ----------------------------------------------------------
            # P1-14: Concurrent first writes to record_empirical_outcome
            #        serialize cleanly via BEGIN IMMEDIATE + normalize category
            # ----------------------------------------------------------
            race_db = root / "race_compact.sqlite3"
            mi_mod.open_db(race_db).close()
            n_threads = 8
            barrier = threading.Barrier(n_threads)
            thread_errors: list[BaseException] = []

            def _worker(idx: int) -> None:
                try:
                    barrier.wait()
                    mi_mod.record_empirical_outcome(
                        run_id=f"race-run-{idx}",
                        item_id="cosci:race-shared-item",
                        hypothesis_title="Concurrent Hypothesis",
                        source_framework="co-scientist",
                        target_repo="local",
                        eval_mode="proxy",
                        domain="robomme",
                        backend="local",
                        primary_metric_value=0.5 + idx * 0.01,
                        stage15_decision="  PROCEED  " if idx % 2 == 0 else "   ",
                        db_path=race_db,
                    )
                except BaseException as exc:  # noqa: BLE001
                    thread_errors.append(exc)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(n_threads)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
            self.assertEqual(thread_errors, [], f"Concurrent writes raised: {thread_errors}")
            rc_conn = mi_mod.open_db(race_db)
            try:
                n_items = rc_conn.execute(
                    "SELECT COUNT(*) FROM memory_items WHERE item_id = 'cosci:race-shared-item'"
                ).fetchone()[0]
                n_runs = rc_conn.execute(
                    "SELECT COUNT(*) FROM empirical_runs WHERE item_id = 'cosci:race-shared-item'"
                ).fetchone()[0]
                cat = rc_conn.execute(
                    "SELECT category FROM memory_items WHERE item_id = 'cosci:race-shared-item'"
                ).fetchone()[0]
                self.assertEqual(n_items, 1)
                self.assertEqual(n_runs, n_threads)
                self.assertIn(cat, ("proceed", "empirical"))
                # Explicit whitespace-only decision normalizes to "empirical"
                mi_mod.record_empirical_outcome(
                    run_id="cat-blank-run",
                    item_id="cosci:cat-blank",
                    hypothesis_title="Blank Decision",
                    source_framework="co-scientist",
                    target_repo="local",
                    eval_mode="proxy",
                    stage15_decision="   ",
                    db_path=race_db,
                )
                blank_cat = rc_conn.execute(
                    "SELECT category FROM memory_items WHERE item_id = 'cosci:cat-blank'"
                ).fetchone()[0]
                self.assertEqual(blank_cat, "empirical")
            finally:
                rc_conn.close()

    def test_round2_p1_1_2_7_9_10_11_regressions(self) -> None:
        """Round 2 verified P1 regressions: concurrent open_db, SIGTERM cleanup, frozen/detached feature-proxy, URI/TOML/symlink/writeback, bootstrap preflight, and proxy redaction."""
        import multiprocessing as mp
        import signal
        import threading
        import time
        import tomllib
        from unittest import mock

        from autoresearch import bootstrap_external as be_mod
        from autoresearch import colab_bridge as cb_mod
        from autoresearch import loop_controller as lc_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)

            # ----------------------------------------------------------
            # P1-1: multiprocessing.Barrier-synchronized concurrent open_db()
            #       on brand-new, DELETE-mode v2, and DELETE-mode v1 DBs
            # ----------------------------------------------------------
            ctx = mp.get_context("spawn")
            n_procs = 6

            def _run_concurrent_open(db_path: pathlib.Path) -> None:
                bar = ctx.Barrier(n_procs)
                q: Any = ctx.Queue()
                procs = [
                    ctx.Process(
                        target=_mp_open_db_barrier_worker,
                        args=(str(db_path), bar, q),
                    )
                    for _ in range(n_procs)
                ]
                for p in procs:
                    p.start()
                for p in procs:
                    p.join(timeout=30.0)
                    if p.is_alive():
                        p.kill()
                        p.join(timeout=5.0)
                    self.assertEqual(p.exitcode, 0)
                outcomes = [q.get(timeout=5.0) for _ in range(n_procs)]
                errs = [o for o in outcomes if o[0] != "ok"]
                self.assertEqual(errs, [], f"Concurrent open_db() failed on {db_path}: {errs}")
                for _tag, jm, uv in outcomes:
                    self.assertEqual(jm, "wal")
                    self.assertGreaterEqual(uv, 2)

            # (a) Brand-new DB
            _run_concurrent_open(root / "mp_brand_new.sqlite3")

            # (b) Existing DELETE-mode v2 DB
            del_v2 = root / "mp_delete_v2.sqlite3"
            c_init = open_db(del_v2)
            c_init.close()
            raw_c = sqlite3.connect(str(del_v2))
            try:
                self.assertEqual(
                    str(raw_c.execute("PRAGMA journal_mode = DELETE").fetchone()[0]).lower(),
                    "delete",
                )
            finally:
                raw_c.close()
            _run_concurrent_open(del_v2)

            # (c) Existing DELETE-mode v1 DB requiring concurrent v1->v2 migration
            del_v1 = root / "mp_delete_v1.sqlite3"
            raw_v1 = sqlite3.connect(str(del_v1))
            try:
                raw_v1.execute("PRAGMA journal_mode = DELETE")
                raw_v1.execute(
                    """
                    CREATE TABLE empirical_runs (
                        run_id TEXT PRIMARY KEY,
                        item_id TEXT,
                        hypothesis_title TEXT NOT NULL,
                        source_framework TEXT NOT NULL,
                        target_repo TEXT NOT NULL,
                        eval_mode TEXT NOT NULL,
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
                    """
                )
                raw_v1.execute(
                    """
                    INSERT INTO empirical_runs (
                        run_id, item_id, hypothesis_title, source_framework,
                        target_repo, eval_mode, proxy_score, stage15_decision, created_at
                    ) VALUES (
                        'vla-migr-1', 'cosci:h1', 'H1', 'co-scientist',
                        'ssh3:/repo/robomme', 'feature-proxy', 0.81, 'PROCEED', '2026-01-01T00:00:00Z'
                    )
                    """
                )
                raw_v1.execute("PRAGMA user_version = 1")
                raw_v1.commit()
            finally:
                raw_v1.close()
            _run_concurrent_open(del_v1)
            chk_v1 = open_db(del_v1)
            try:
                migr_row = chk_v1.execute(
                    "SELECT domain, backend, primary_metric_value FROM empirical_runs WHERE run_id = 'vla-migr-1'"
                ).fetchone()
                self.assertEqual(migr_row["domain"], "robomme")
                self.assertEqual(migr_row["backend"], "ssh3")
                self.assertAlmostEqual(float(migr_row["primary_metric_value"]), 0.81)
            finally:
                chk_v1.close()

            # ----------------------------------------------------------
            # P1-2: Scoped SIGTERM -> SystemExit(143) runs `finally:` cleanup
            #       in loop_controller entrypoints & prepare_eval.run_sim_proxy,
            #       restores previous handler, and is safe on worker threads
            # ----------------------------------------------------------
            # Non-main thread safety (must not raise ValueError)
            thread_ok: list[bool] = []

            def _thread_check() -> None:
                with lc_mod._scoped_sigterm_exit():
                    with prepare_eval._scoped_sigterm_exit():
                        thread_ok.append(True)

            t_sig = threading.Thread(target=_thread_check)
            t_sig.start()
            t_sig.join(timeout=5.0)
            self.assertEqual(thread_ok, [True])

            # Handler restoration check on main thread
            prev_main_handler = signal.getsignal(signal.SIGTERM)
            with lc_mod._scoped_sigterm_exit():
                self.assertIsNot(signal.getsignal(signal.SIGTERM), prev_main_handler)
            self.assertEqual(signal.getsignal(signal.SIGTERM), prev_main_handler)

            # Real subprocess SIGTERM during loop_controller.run_ideate terminates child process group
            ideate_ready = root / "ideate_ready.txt"
            ideate_child_pid = root / "ideate_child.pid"
            ideate_script = root / "test_sigterm_ideate.py"
            ideate_script.write_text(
                "import os, pathlib, subprocess, sys, time\n"
                "from unittest import mock\n"
                f"sys.path.insert(0, {str(ROOT)!r})\n"
                "from autoresearch import loop_controller as lc\n"
                f"ready_fp = pathlib.Path({str(ideate_ready)!r})\n"
                f"pid_fp = pathlib.Path({str(ideate_child_pid)!r})\n"
                "orig_popen = subprocess.Popen\n"
                "def _fake_popen(*_a, **kw):\n"
                "    p = orig_popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)\n"
                "    pid_fp.write_text(str(p.pid), encoding='utf-8')\n"
                "    ready_fp.write_text('ready', encoding='utf-8')\n"
                "    return p\n"
                f"db_p = pathlib.Path({str(root / 'sig_ideate' / 'co_scientist.db')!r})\n"
                "db_p.parent.mkdir(parents=True, exist_ok=True)\n"
                "with mock.patch.object(subprocess, 'Popen', side_effect=_fake_popen):\n"
                "    lc.run_ideate('sigterm goal', cosci_db=db_p, wall_clock_sec=30)\n",
                encoding="utf-8",
            )
            p_ideate = subprocess.Popen([sys.executable, str(ideate_script)])
            try:
                for _ in range(100):
                    if ideate_ready.is_file() and ideate_child_pid.is_file():
                        break
                    time.sleep(0.05)
                self.assertTrue(ideate_ready.is_file())
                child_pid = int(ideate_child_pid.read_text(encoding="utf-8").strip())
                p_ideate.send_signal(signal.SIGTERM)
                rc_ideate = p_ideate.wait(timeout=10.0)
                self.assertEqual(rc_ideate, 143)
                child_dead = False
                for _ in range(40):
                    try:
                        os.kill(child_pid, 0)
                        time.sleep(0.05)
                    except ProcessLookupError:
                        child_dead = True
                        break
                self.assertTrue(child_dead, f"SIGTERM leaked co-scientist child PID {child_pid}")
            finally:
                if p_ideate.poll() is None:
                    p_ideate.kill()
                    p_ideate.wait()

            # Real subprocess SIGTERM during prepare_eval.run_sim_proxy kills serve_policy.py group
            sim_ready = root / "sim_ready.txt"
            sim_srv_pid = root / "sim_srv.pid"
            sim_out = root / "sim_out"
            sim_out.mkdir()
            sim_script = root / "test_sigterm_sim.py"
            sim_script.write_text(
                "import os, pathlib, subprocess, sys, time\n"
                "from unittest import mock\n"
                f"sys.path.insert(0, {str(ROOT)!r})\n"
                "from autoresearch.harnesses.robomme import prepare_eval as pe\n"
                f"ready_fp = pathlib.Path({str(sim_ready)!r})\n"
                f"pid_fp = pathlib.Path({str(sim_srv_pid)!r})\n"
                "orig_popen = subprocess.Popen\n"
                "def _fake_popen(*_a, **kw):\n"
                "    p = orig_popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)\n"
                "    pid_fp.write_text(str(p.pid), encoding='utf-8')\n"
                "    ready_fp.write_text('ready', encoding='utf-8')\n"
                "    return p\n"
                "with (\n"
                "    mock.patch.object(pe, 'query_gpu_free_mb', return_value=(20000, 24000, 'FakeGPU')),\n"
                "    mock.patch.object(pe, 'check_offscreen_render_variance', return_value=(True, 10.0, 'ok')),\n"
                "    mock.patch.object(pe, '_is_local_tcp_listening', return_value=False),\n"
                "    mock.patch.object(subprocess, 'Popen', side_effect=_fake_popen),\n"
                "):\n"
                f"    pe.run_sim_proxy(output_dir=pathlib.Path({str(sim_out)!r}), checkpoint_dir=pathlib.Path({str(sim_out)!r}))\n",
                encoding="utf-8",
            )
            p_sim = subprocess.Popen([sys.executable, str(sim_script)])
            try:
                for _ in range(100):
                    if sim_ready.is_file() and sim_srv_pid.is_file():
                        break
                    time.sleep(0.05)
                self.assertTrue(sim_ready.is_file())
                srv_pid = int(sim_srv_pid.read_text(encoding="utf-8").strip())
                p_sim.send_signal(signal.SIGTERM)
                rc_sim = p_sim.wait(timeout=10.0)
                self.assertEqual(rc_sim, 143)
                srv_dead = False
                for _ in range(40):
                    try:
                        os.kill(srv_pid, 0)
                        time.sleep(0.05)
                    except ProcessLookupError:
                        srv_dead = True
                        break
                self.assertTrue(srv_dead, f"SIGTERM leaked serve_policy.py PID {srv_pid}")
            finally:
                if p_sim.poll() is None:
                    p_sim.kill()
                    p_sim.wait()

            # Real subprocess SIGTERM during loop_controller.run_cycle runs round-shared Colab cleanup
            cyc_marker = root / "cyc_stopped.txt"
            cyc_ready = root / "cyc_ready.txt"
            cyc_script = root / "test_sigterm_cycle.py"
            cyc_script.write_text(
                "import pathlib, sys, time\n"
                "from unittest import mock\n"
                f"sys.path.insert(0, {str(ROOT)!r})\n"
                "from autoresearch import loop_controller as lc\n"
                "lc._ensure_rc_importable()\n"
                "from researchclaw.experiment.colab_cli_sandbox import ColabCliSandbox\n"
                f"ready_fp = pathlib.Path({str(cyc_ready)!r})\n"
                f"stop_fp = pathlib.Path({str(cyc_marker)!r})\n"
                "def _fake_eval(brief, **kw):\n"
                "    ready_fp.write_text('ready', encoding='utf-8')\n"
                "    time.sleep(60)\n"
                "    return {'decision': 'PIVOT'}\n"
                "def _fake_stop(_cfg, sess, **_kw):\n"
                "    with stop_fp.open('a', encoding='utf-8') as fh:\n"
                "        fh.write(sess + '\\n')\n"
                "    return True\n"
                "briefs = [\n"
                "    {'item_id': 'cosci:s1', 'title': 'H1', 'statement': 's1', 'mechanism': 'm1'},\n"
                "    {'item_id': 'cosci:s2', 'title': 'H2', 'statement': 's2', 'mechanism': 'm2'},\n"
                "]\n"
                "with (\n"
                "    mock.patch.object(lc, 'evaluate_brief_with_autoresearchclaw', side_effect=_fake_eval),\n"
                "    mock.patch.object(ColabCliSandbox, 'stop_named_session', side_effect=_fake_stop),\n"
                "):\n"
                "    lc.run_cycle(\n"
                "        'sigterm cycle',\n"
                "        backend='colab_cli',\n"
                "        rounds=1,\n"
                "        evals_per_round=2,\n"
                "        ideate_fn=lambda *_a, **_kw: briefs,\n"
                "        eval_fn=lc.evaluate_brief_with_autoresearchclaw,\n"
                f"        db_path=pathlib.Path({str(root / 'cyc_mem.sqlite3')!r}),\n"
                f"        cosci_db=pathlib.Path({str(root / 'cyc_cosci' / 'co_scientist.db')!r}),\n"
                f"        cycle_output_dir=pathlib.Path({str(root / 'cyc_out')!r}),\n"
                "    )\n",
                encoding="utf-8",
            )
            p_cyc = subprocess.Popen([sys.executable, str(cyc_script)])
            try:
                for _ in range(100):
                    if cyc_ready.is_file():
                        break
                    time.sleep(0.05)
                self.assertTrue(cyc_ready.is_file())
                p_cyc.send_signal(signal.SIGTERM)
                rc_cyc = p_cyc.wait(timeout=10.0)
                self.assertEqual(rc_cyc, 143)
                self.assertTrue(
                    cyc_marker.is_file() and cyc_marker.read_text(encoding="utf-8").strip().startswith("rc-r1-"),
                    "SIGTERM bypassed run_cycle finally round-shared Colab stop!",
                )
            finally:
                if p_cyc.poll() is None:
                    p_cyc.kill()
                    p_cyc.wait()

            # ----------------------------------------------------------
            # P1-7: AllFrozenCausal and DetachedOut complete run_feature_proxy
            #       without crashing (and AllFrozenCausal still passes invariants)
            # ----------------------------------------------------------
            rc_venv_py = ROOT / "external" / "autoresearchclaw" / ".venv" / "bin" / "python"
            torch_py = rc_venv_py if rc_venv_py.is_file() else pathlib.Path(sys.executable)
            p17_probe = (
                "import json, math, pathlib, sys, tempfile, numpy as np, torch\n"
                f"sys.path.insert(0, {str(ROOT)!r})\n"
                "from autoresearch.harnesses.robomme import prepare_eval as pe\n"
                "with tempfile.TemporaryDirectory() as td:\n"
                "    troot = pathlib.Path(td)\n"
                "    ds = troot / 'ds'\n"
                "    rng = np.random.default_rng(0)\n"
                "    for task in pe.DEFAULT_PROXY_TASKS:\n"
                "        for split in ('train', 'val'):\n"
                "            d = ds / task / split\n"
                "            d.mkdir(parents=True, exist_ok=True)\n"
                "            for ep_i in range(2):\n"
                "                T = 8\n"
                "                np.savez(\n"
                "                    d / f'episode_{ep_i:04d}.npz',\n"
                "                    features=rng.standard_normal((T, 16, 2048)).astype(np.float32),\n"
                "                    states=rng.standard_normal((T, 8)).astype(np.float32),\n"
                "                    actions=rng.standard_normal((T, 20, 8)).astype(np.float32),\n"
                "                    action_mask=np.ones((T, 20), dtype=bool),\n"
                "                    demo_mask=np.array([True, True] + [False] * (T - 2), dtype=bool),\n"
                "                    exec_start_idx=np.int64(2),\n"
                "                )\n"
                "    frozen_cand = troot / 'frozen_cand.py'\n"
                "    frozen_cand.write_text(\n"
                "        'import torch, torch.nn as nn\\n'\n"
                "        'class CandidateMemoryPolicy(nn.Module):\\n'\n"
                "        '    def __init__(self):\\n'\n"
                "        '        super().__init__()\\n'\n"
                "        '        self.w = nn.Parameter(torch.zeros(2056, 160), requires_grad=False)\\n'\n"
                "        '    def forward(self, vis, states, demo_mask):\\n'\n"
                "        '        x = torch.cat([vis, states], dim=-1)\\n'\n"
                "        '        return (x @ self.w).view(vis.shape[0], vis.shape[1], 20, 8)\\n',\n"
                "        encoding='utf-8',\n"
                "    )\n"
                "    detached_cand = troot / 'detached_cand.py'\n"
                "    detached_cand.write_text(\n"
                "        'import torch, torch.nn as nn\\n'\n"
                "        'class CandidateMemoryPolicy(nn.Module):\\n'\n"
                "        '    def __init__(self):\\n'\n"
                "        '        super().__init__()\\n'\n"
                "        '        self.proj = nn.Linear(2056, 160)\\n'\n"
                "        '    def forward(self, vis, states, demo_mask):\\n'\n"
                "        '        x = torch.cat([vis, states], dim=-1)\\n'\n"
                "        '        return self.proj(x).detach().view(vis.shape[0], vis.shape[1], 20, 8)\\n',\n"
                "        encoding='utf-8',\n"
                "    )\n"
                "    orig_seeds = pe.DEFAULT_SEEDS\n"
                "    pe.DEFAULT_SEEDS = (7,)\n"
                "    try:\n"
                "        for name, cpath in (('frozen', frozen_cand), ('detached', detached_cand)):\n"
                "            out_d = troot / f'out_{name}'\n"
                "            out_d.mkdir()\n"
                "            rep = pe.run_feature_proxy(\n"
                "                candidate_path=cpath,\n"
                "                dataset_root=ds,\n"
                "                output_dir=out_d,\n"
                "                epochs=2,\n"
                "                train_eps_per_task=2,\n"
                "                val_eps_per_task=2,\n"
                "                min_free_vram_mb=999999,\n"
                "            )\n"
                "            score = rep['summary']['proposed_memory']['proxy_score_mean']\n"
                "            assert math.isfinite(score) and score > 0.0, (name, score)\n"
                "            assert (out_d / 'eval_summary.json').is_file()\n"
                "    finally:\n"
                "        pe.DEFAULT_SEEDS = orig_seeds\n"
                "print('P1_7_OK')\n"
            )
            cp_p17 = subprocess.run(
                [str(torch_py), "-c", p17_probe],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                cp_p17.returncode,
                0,
                f"P1-7 feature-proxy probe failed:\nSTDOUT:\n{cp_p17.stdout}\nSTDERR:\n{cp_p17.stderr}",
            )
            self.assertIn("P1_7_OK", cp_p17.stdout)

            # ----------------------------------------------------------
            # P1-9: SQLite URI with #/?, spaced [ storage ] + non-BMP TOML +
            #       missing base cfg, symlink co_scientist.db -> archive/run.sqlite3,
            #       and update_coscientist_hypothesis_outcome harness fallback
            # ----------------------------------------------------------
            special_dir = root / "dir#hash?query=1"
            special_dir.mkdir(parents=True)
            special_db = special_dir / "co_scientist.db"
            sconn = sqlite3.connect(str(special_db))
            try:
                sconn.executescript(
                    """
                    CREATE TABLE sessions (id TEXT PRIMARY KEY, created_at TEXT, research_goal TEXT);
                    CREATE TABLE hypotheses (
                        id TEXT PRIMARY KEY, session_id TEXT, created_at TEXT,
                        strategy TEXT, title TEXT, summary TEXT, full_text TEXT,
                        artifact_path TEXT, elo REAL, matches_played INTEGER, state TEXT
                    );
                    CREATE TABLE system_feedback (
                        id TEXT PRIMARY KEY, session_id TEXT, created_at TEXT,
                        source TEXT, kind TEXT, target_id TEXT, text TEXT,
                        artifact_path TEXT, active INTEGER
                    );
                    INSERT INTO sessions VALUES ('s_special', '2026-01-01T00:00:00Z', 'robomme memory');
                    INSERT INTO hypotheses VALUES (
                        'h_special', 's_special', '2026-01-01T00:00:00Z',
                        'gen', 'RoboMME Special Path Idea', 'summary', 'full text',
                        '', 1550.0, 2, 'active'
                    );
                    """
                )
                sconn.commit()
            finally:
                sconn.close()
            self.assertEqual(lc_mod._list_cosci_sessions(special_db), ["s_special"])
            special_briefs = export_from_coscientist(
                cosci_db=special_db, limit=3, harness="robomme"
            )
            self.assertEqual(len(special_briefs), 1)
            self.assertEqual(special_briefs[0]["item_id"], "cosci:h_special")

            # TOML override: [ storage ] spacing + non-BMP dir_🚀 + missing base cfg FileNotFoundError
            spaced_toml = root / "spaced_cosci.toml"
            spaced_toml.write_text(
                '[llm]\nprovider = "agy_cli"\n\n[ storage ] # spaced header\ndata_dir = "./old"\n',
                encoding="utf-8",
            )
            emoji_dir = root / "dir_🚀_data"
            emoji_dir.mkdir()
            built_toml = lc_mod._build_cosci_config_with_data_dir(spaced_toml, emoji_dir)
            try:
                parsed_toml = tomllib.loads(built_toml.read_text(encoding="utf-8"))
                self.assertEqual(parsed_toml["storage"]["data_dir"], str(emoji_dir.resolve()))
                self.assertEqual(parsed_toml["llm"]["provider"], "agy_cli")
            finally:
                built_toml.unlink(missing_ok=True)
            with self.assertRaises(FileNotFoundError):
                lc_mod._build_cosci_config_with_data_dir(root / "does_not_exist.toml", emoji_dir)

            # Symlink co_scientist.db -> archive/run.sqlite3 passes basename check in run_ideate
            sym_parent = root / "sym_data"
            sym_archive = sym_parent / "archive"
            sym_archive.mkdir(parents=True)
            real_archive_db = sym_archive / "run.sqlite3"
            sqlite3.connect(str(real_archive_db)).close()
            sym_db = sym_parent / "co_scientist.db"
            sym_db.symlink_to(real_archive_db)
            captured_cfg_data_dir: list[str] = []

            class _DoneProc:
                pid = 0

                def wait(self, timeout: float | None = None) -> int:
                    return 0

            def _spy_ideate_popen(cmd: list[str], **_kw: Any) -> _DoneProc:
                cfg_fp = pathlib.Path(cmd[cmd.index("--config") + 1])
                parsed = tomllib.loads(cfg_fp.read_text(encoding="utf-8"))
                captured_cfg_data_dir.append(str(parsed["storage"]["data_dir"]))
                return _DoneProc()

            with (
                mock.patch.object(subprocess, "Popen", side_effect=_spy_ideate_popen),
                mock.patch.object(lc_mod, "export_from_coscientist", return_value=[]),
            ):
                lc_mod.run_ideate("symlink goal", cosci_db=sym_db, wall_clock_sec=30)
            self.assertEqual(captured_cfg_data_dir, [str(sym_parent.resolve())])

            # update_coscientist_hypothesis_outcome(..., cosci_db=None) tries harness first,
            # falls back to resolve_default_cosci_db() for default domain='autoresearch'
            with (
                mock.patch.object(lc_mod, "resolve_cosci_db_for_harness", return_value=special_db) as m_har,
                mock.patch.object(lc_mod, "resolve_default_cosci_db") as m_def,
            ):
                wb_robomme = update_coscientist_hypothesis_outcome(
                    cosci_db=None,
                    item_id="cosci:h_special",
                    run_id="r-p19-robomme",
                    hypothesis_title="RoboMME Special Path Idea",
                    domain="robomme",
                    decision="PROCEED",
                    diagnosis="good",
                )
                self.assertTrue(wb_robomme["updated"])
                m_har.assert_called_once_with("robomme")
                m_def.assert_not_called()

            with mock.patch.object(lc_mod, "resolve_default_cosci_db", return_value=special_db) as m_def2:
                wb_default = update_coscientist_hypothesis_outcome(
                    cosci_db=None,
                    item_id="cosci:h_special",
                    run_id="r-p19-default",
                    hypothesis_title="RoboMME Special Path Idea",
                    decision="REFINE",
                    diagnosis="ok",
                )
                self.assertTrue(wb_default["updated"])
                m_def2.assert_called_once()

            # ----------------------------------------------------------
            # P1-10: bootstrap_external dirty edit outside patch hunk,
            #        non-ASCII untracked overlay, clone-missing non-empty dir,
            #        and empty patched_files with non-empty patch
            # ----------------------------------------------------------
            b10_src = root / "b10_src"
            r1_s = b10_src / "external" / "repo1"
            r2_s = b10_src / "external" / "repo2"
            for rdir, pkg in ((r1_s, "pkg1"), (r2_s, "pkg2")):
                (rdir / pkg).mkdir(parents=True)
                lines = [f"line_{i} = {i}\n" for i in range(1, 35)]
                (rdir / pkg / "m.py").write_text("".join(lines), encoding="utf-8")
                subprocess.run(["git", "-C", str(rdir), "init", "-q"], check=True)
                subprocess.run(["git", "-C", str(rdir), "config", "user.email", "t@e.com"], check=True)
                subprocess.run(["git", "-C", str(rdir), "config", "user.name", "t"], check=True)
                subprocess.run(["git", "-C", str(rdir), "add", "."], check=True)
                subprocess.run(["git", "-C", str(rdir), "commit", "-q", "-m", "base"], check=True)
                # Patch only line 1
                lines[0] = "line_1 = 999\n"
                (rdir / pkg / "m.py").write_text("".join(lines), encoding="utf-8")
            specs10 = {
                "repo1": {"rel_path": "external/repo1", "upstream_url": str(r1_s), "overlay_allow_prefixes": ("pkg1/",)},
                "repo2": {"rel_path": "external/repo2", "upstream_url": str(r2_s), "overlay_allow_prefixes": ("pkg2/",)},
            }
            pdir10 = root / "b10_patches"
            with mock.patch.object(be_mod, "EXTERNAL_SPECS", specs10):
                be_mod.export_external_patches(source_root=b10_src, patch_root=pdir10)
                tgt10 = root / "b10_tgt"
                r1_t = tgt10 / "external" / "repo1"
                r2_t = tgt10 / "external" / "repo2"
                subprocess.run(["git", "clone", "-q", str(r1_s), str(r1_t)], check=True)
                subprocess.run(["git", "clone", "-q", str(r2_s), str(r2_t)], check=True)
                orig_r1 = (r1_t / "pkg1" / "m.py").read_text(encoding="utf-8")

                # (a) Dirty edit on line 34 of repo2/pkg2/m.py (OUTSIDE patch hunk at line 1!)
                r2_lines = (r2_t / "pkg2" / "m.py").read_text(encoding="utf-8").splitlines(keepends=True)
                r2_lines[-1] = "line_34 = 99999\n"
                (r2_t / "pkg2" / "m.py").write_text("".join(r2_lines), encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "modified tracked file"):
                    be_mod.apply_external_patches(target_root=tgt10, patch_root=pdir10, reset_modified=False)
                self.assertEqual((r1_t / "pkg1" / "m.py").read_text(encoding="utf-8"), orig_r1)

                # (b) Restore m.py, add non-ASCII stray overlay pkg2/实验.py -> must be caught before mutating repo1
                subprocess.run(["git", "-C", str(r2_t), "checkout", "--", "pkg2/m.py"], check=True)
                non_ascii_ov = r2_t / "pkg2" / "实验.py"
                non_ascii_ov.write_text("x = 1\n", encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "unexported overlay"):
                    be_mod.apply_external_patches(target_root=tgt10, patch_root=pdir10, reset_modified=False)
                self.assertEqual((r1_t / "pkg1" / "m.py").read_text(encoding="utf-8"), orig_r1)
                non_ascii_ov.unlink()

                # (c) Under clone_missing=True, non-empty directory without .git at repo2 rejects before mutating repo1
                tgt10_cm = root / "b10_tgt_cm"
                r1_cm = tgt10_cm / "external" / "repo1"
                r2_cm = tgt10_cm / "external" / "repo2"
                subprocess.run(["git", "clone", "-q", str(r1_s), str(r1_cm)], check=True)
                r2_cm.mkdir(parents=True)
                (r2_cm / "blocker.txt").write_text("hi", encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "non-empty directory"):
                    be_mod.apply_external_patches(
                        target_root=tgt10_cm, patch_root=pdir10, clone_missing=True, reset_modified=False
                    )
                self.assertEqual((r1_cm / "pkg1" / "m.py").read_text(encoding="utf-8"), orig_r1)

            # (d) Empty patched_files={} with non-empty deletion-only patch MUST apply patch (not all([]) == True)
            del_src = root / "del_src"
            r_del = del_src / "external" / "rdel"
            (r_del / "pkg").mkdir(parents=True)
            (r_del / "pkg" / "keep.py").write_text("k = 1\n", encoding="utf-8")
            (r_del / "pkg" / "obsolete.py").write_text("old = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(r_del), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(r_del), "config", "user.email", "t@e.com"], check=True)
            subprocess.run(["git", "-C", str(r_del), "config", "user.name", "t"], check=True)
            subprocess.run(["git", "-C", str(r_del), "add", "."], check=True)
            subprocess.run(["git", "-C", str(r_del), "commit", "-q", "-m", "base"], check=True)
            base_sha = subprocess.run(
                ["git", "-C", str(r_del), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
            ).stdout.strip()
            (r_del / "pkg" / "obsolete.py").unlink()
            del_patch_text = subprocess.run(
                ["git", "-C", str(r_del), "diff", "--binary", base_sha, "--"],
                capture_output=True, text=True, check=True,
            ).stdout
            del_patch_root = root / "del_patches"
            del_patch_root.mkdir()
            (del_patch_root / "rdel.patch").write_text(del_patch_text, encoding="utf-8")
            (del_patch_root / "manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": "autoresearch-external-v1",
                        "repos": {
                            "rdel": {
                                "rel_path": "external/rdel",
                                "upstream_url": str(r_del),
                                "base_commit": base_sha,
                                "patch_file": "rdel.patch",
                                "patch_sha256": be_mod._sha256_bytes(del_patch_text.encode("utf-8")),
                                "overlay_dir": "overlays/rdel",
                                "patched_files": {},
                                "overlay_files": {},
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            del_tgt = root / "del_tgt"
            subprocess.run(["git", "clone", "-q", str(r_del), str(del_tgt / "external" / "rdel")], check=True)
            with (
                mock.patch.object(
                    be_mod,
                    "EXTERNAL_SPECS",
                    {"rdel": {"rel_path": "external/rdel", "upstream_url": str(r_del), "overlay_allow_prefixes": ("pkg/",)}},
                ),
                mock.patch.object(be_mod, "verify_external_tree", return_value={"all_ok": True, "repos": {}}),
            ):
                app_res = be_mod.apply_external_patches(
                    target_root=del_tgt, patch_root=del_patch_root, reset_modified=False
                )
            self.assertEqual(app_res["repos"]["rdel"]["patch_action"], "applied")
            self.assertFalse((del_tgt / "external" / "rdel" / "pkg" / "obsolete.py").exists())

            # ----------------------------------------------------------
            # P1-11 (colab_bridge): colab_preflight_report redacts proxy credentials
            # ----------------------------------------------------------
            cb_mod.ensure_rc_importable()
            from researchclaw.experiment.colab_cli_sandbox import ColabCliSandbox

            with (
                mock.patch.object(ColabCliSandbox, "check_colab_available", return_value=(False, "unauth")),
                mock.patch.object(cb_mod, "discover_local_google_drives", return_value=[]),
                mock.patch.object(cb_mod, "normalize_colab_drive_queue_dir", return_value=None),
            ):
                pref = cb_mod.colab_preflight_report(
                    proxy_url="http://alice:supersecretpass@127.0.0.1:7897",
                    auto_proxy=False,
                )
            self.assertNotIn("supersecretpass", pref["proxy_url"])
            self.assertNotIn("alice", pref["proxy_url"])
            self.assertIn("http://[REDACTED]@127.0.0.1:7897", pref["proxy_url"])

            # ----------------------------------------------------------
            # Review hardening: lock retry wall-clock deadline + :memory: DB + double-SIGTERM
            # ----------------------------------------------------------
            from autoresearch import memory_index as mi_mod

            mem_conn = mi_mod.open_db(pathlib.Path(":memory:"))
            try:
                self.assertEqual(
                    int(mem_conn.execute("PRAGMA user_version").fetchone()[0]),
                    mi_mod.SCHEMA_USER_VERSION,
                )
            finally:
                mem_conn.close()

            lock_attempts = {"n": 0}

            def _slow_locked_op() -> None:
                lock_attempts["n"] += 1
                time.sleep(0.06)
                raise sqlite3.OperationalError("database is locked")

            t_lock_start = time.monotonic()
            with self.assertRaises(sqlite3.OperationalError):
                mi_mod._run_with_lock_retry(
                    _slow_locked_op,
                    max_attempts=25,
                    base_delay=0.001,
                    max_delay=0.001,
                    timeout_sec=0.12,
                )
            self.assertLessEqual(lock_attempts["n"], 3)
            self.assertLess(time.monotonic() - t_lock_start, 0.5)

            # Double-SIGTERM during nested _with_scoped_sigterm_exit finally: teardown
            # MUST NOT abort cleanup mid-flight (tested for both loop_controller and prepare_eval).
            for mod_import in (
                "from autoresearch.loop_controller import _with_scoped_sigterm_exit",
                "from autoresearch.harnesses.robomme.prepare_eval import _with_scoped_sigterm_exit",
            ):
                dbl_script = (
                    "import sys, time\n"
                    f"sys.path.insert(0, {str(ROOT)!r})\n"
                    f"{mod_import}\n"
                    "@_with_scoped_sigterm_exit\n"
                    "def inner():\n"
                    "    try:\n"
                    "        print('READY', flush=True)\n"
                    "        time.sleep(10)\n"
                    "    finally:\n"
                    "        print('INNER_FINALLY_START', flush=True)\n"
                    "        time.sleep(0.25)\n"
                    "        print('INNER_FINALLY_DONE', flush=True)\n"
                    "@_with_scoped_sigterm_exit\n"
                    "def outer():\n"
                    "    try:\n"
                    "        inner()\n"
                    "    finally:\n"
                    "        print('OUTER_FINALLY_DONE', flush=True)\n"
                    "outer()\n"
                )
                dbl_proc = subprocess.Popen(
                    [sys.executable, "-c", dbl_script],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                try:
                    assert dbl_proc.stdout is not None
                    self.assertEqual(dbl_proc.stdout.readline().strip(), "READY")
                    dbl_proc.send_signal(signal.SIGTERM)
                    self.assertEqual(dbl_proc.stdout.readline().strip(), "INNER_FINALLY_START")
                    dbl_proc.send_signal(signal.SIGTERM)
                    rest_out, _rest_err = dbl_proc.communicate(timeout=5.0)
                    self.assertEqual(dbl_proc.returncode, 143)
                    self.assertIn("INNER_FINALLY_DONE", rest_out)
                    self.assertIn("OUTER_FINALLY_DONE", rest_out)
                finally:
                    if dbl_proc.poll() is None:
                        dbl_proc.kill()
                        dbl_proc.wait()

    def test_r3_p1_sigterm_teardown_symlink_artifacts_corrupt_toml_and_proxy(self) -> None:
        """Round 3 P1 regressions: P1-2 (colab_bridge), P1-4 (prepare_eval/loop_controller), P1-7, P1-8."""
        import signal
        import tomllib
        from unittest import mock
        import autoresearch.colab_bridge as cb_mod
        import autoresearch.harnesses.robomme.prepare_eval as pe_mod
        import autoresearch.loop_controller as lc_mod

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # ----------------------------------------------------------
            # R3-P1-2 (colab_bridge): whitespace HTTPS_PROXY does not shadow
            #          ALL_PROXY; ALL_PROXY takes precedence over HTTP_PROXY
            # ----------------------------------------------------------
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "COLAB_PROXY_URL": "",
                        "HTTPS_PROXY": "   ",
                        "https_proxy": "",
                        "ALL_PROXY": "socks5://u:p,a)ss@proxy.example:1080",
                        "all_proxy": "",
                        "HTTP_PROXY": "http://fallback.example:8080",
                        "http_proxy": "",
                    },
                    clear=False,
                ),
                mock.patch.object(
                    cb_mod,
                    "discover_local_google_drives",
                    return_value=[],
                ),
                mock.patch.object(
                    cb_mod,
                    "normalize_colab_drive_queue_dir",
                    return_value=None,
                ),
            ):
                cb_mod.ensure_rc_importable()
                from researchclaw.experiment.colab_cli_sandbox import ColabCliSandbox

                with (
                    mock.patch.object(
                        ColabCliSandbox,
                        "check_colab_available",
                        return_value=(False, "mocked"),
                    ),
                    mock.patch(
                        "researchclaw.experiment.colab_cli_sandbox.resolve_colab_binary",
                        return_value="/usr/bin/colab",
                    ),
                ):
                    rep = cb_mod.colab_preflight_report(auto_proxy=False)
                self.assertEqual(rep["proxy_url"], "socks5://[REDACTED]@proxy.example:1080")

            # R4-P1-5 (colab_bridge): HTTP_PROXY-only reports empty HTTPS proxy;
            # lowercase `https_proxy` wins over `HTTPS_PROXY`; HTTP `ALL_PROXY` mirrors cleanly
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "COLAB_PROXY_URL": "",
                        "HTTPS_PROXY": "",
                        "https_proxy": "",
                        "ALL_PROXY": "",
                        "all_proxy": "",
                        "HTTP_PROXY": "http://http-only.example:8080",
                        "http_proxy": "",
                    },
                    clear=False,
                ),
                mock.patch.object(cb_mod, "discover_local_google_drives", return_value=[]),
                mock.patch.object(cb_mod, "normalize_colab_drive_queue_dir", return_value=None),
            ):
                cb_mod.ensure_rc_importable()
                from researchclaw.experiment.colab_cli_sandbox import ColabCliSandbox

                with (
                    mock.patch.object(
                        ColabCliSandbox, "check_colab_available", return_value=(False, "mocked")
                    ),
                    mock.patch(
                        "researchclaw.experiment.colab_cli_sandbox.resolve_colab_binary",
                        return_value="/usr/bin/colab",
                    ),
                ):
                    rep_http_only = cb_mod.colab_preflight_report(auto_proxy=False)
                self.assertEqual(rep_http_only["proxy_url"], "")

            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "COLAB_PROXY_URL": "",
                        "HTTPS_PROXY": "http://upper.example:8082",
                        "https_proxy": "http://lower.example:8081",
                        "ALL_PROXY": "",
                        "all_proxy": "",
                        "HTTP_PROXY": "",
                        "http_proxy": "",
                    },
                    clear=False,
                ),
                mock.patch.object(cb_mod, "discover_local_google_drives", return_value=[]),
                mock.patch.object(cb_mod, "normalize_colab_drive_queue_dir", return_value=None),
            ):
                with (
                    mock.patch.object(
                        ColabCliSandbox, "check_colab_available", return_value=(False, "mocked")
                    ),
                    mock.patch(
                        "researchclaw.experiment.colab_cli_sandbox.resolve_colab_binary",
                        return_value="/usr/bin/colab",
                    ),
                ):
                    rep_lower = cb_mod.colab_preflight_report(auto_proxy=False)
                self.assertEqual(rep_lower["proxy_url"], "http://lower.example:8081")

            # R5-P1-7 / R5-P1-8 (colab_bridge): comma-in-username http proxy redacts cleanly via urlsplit
            # and explicit https:// / socks5h:// proxy fails fast without leaking credentials
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "COLAB_PROXY_URL": "",
                        "HTTPS_PROXY": "",
                        "https_proxy": "",
                        "ALL_PROXY": "",
                        "all_proxy": "",
                        "HTTP_PROXY": "",
                        "http_proxy": "",
                    },
                    clear=False,
                ),
                mock.patch.object(cb_mod, "discover_local_google_drives", return_value=[]),
                mock.patch.object(cb_mod, "normalize_colab_drive_queue_dir", return_value=None),
            ):
                with (
                    mock.patch.object(
                        ColabCliSandbox, "check_colab_available", return_value=(False, "mocked")
                    ),
                    mock.patch(
                        "researchclaw.experiment.colab_cli_sandbox.resolve_colab_binary",
                        return_value="/usr/bin/colab",
                    ),
                ):
                    rep_comma = cb_mod.colab_preflight_report(
                        proxy_url="http://demo,user:CANARY_CB@proxy.example:8080",
                        auto_proxy=False,
                    )
                    rep_bad_scheme = cb_mod.colab_preflight_report(
                        proxy_url="https://demo,user:CANARY_CB@proxy.example:8443",
                        auto_proxy=False,
                    )
                self.assertEqual(rep_comma["proxy_url"], "http://[REDACTED]@proxy.example:8080")
                self.assertFalse(rep_bad_scheme["colab_cli_ready"])
                self.assertEqual(
                    rep_bad_scheme["proxy_url"], "https://[REDACTED]@proxy.example:8443"
                )
                self.assertNotIn("CANARY_CB", rep_bad_scheme["colab_cli_detail"])
                self.assertIn("only 'http://'", rep_bad_scheme["colab_cli_detail"])
                with (
                    mock.patch.dict(
                        os.environ,
                        {"COLAB_PROXY_URL": "https://user:p]a[ss@proxy.example:8443"},
                        clear=False,
                    ),
                    mock.patch.object(
                        ColabCliSandbox, "check_colab_available", return_value=(False, "mocked")
                    ),
                    mock.patch(
                        "researchclaw.experiment.colab_cli_sandbox.resolve_colab_binary",
                        return_value="/usr/bin/colab",
                    ),
                ):
                    rep_ws_env = cb_mod.colab_preflight_report(
                        proxy_url="   ",
                        auto_proxy=False,
                    )
                self.assertFalse(rep_ws_env["colab_cli_ready"])
                self.assertEqual(
                    rep_ws_env["proxy_url"], "https://[REDACTED]@proxy.example:8443"
                )
                self.assertNotIn("p]a[ss", rep_ws_env["colab_cli_detail"])

            # R6-P1-10 & R6-P1-12 (colab_bridge): scheme-less / protocol-relative proxy URLs redact
            # cleanly in colab_preflight_report, and multi-mount hosts NEVER trigger default-arg
            # query_colab_whoami_email() after rejecting a proxy or receiving an empty whoami email
            fake_multi_home = root / "multi_drive_home"
            for acct in ("alpha@example.com", "beta@example.com"):
                (
                    fake_multi_home
                    / "Library"
                    / "CloudStorage"
                    / f"GoogleDrive-{acct}"
                    / "My Drive"
                ).mkdir(parents=True, exist_ok=True)
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "COLAB_PROXY_URL": "",
                        "HTTPS_PROXY": "",
                        "https_proxy": "",
                        "ALL_PROXY": "",
                        "all_proxy": "",
                        "HTTP_PROXY": "",
                        "http_proxy": "",
                    },
                    clear=False,
                ),
                mock.patch.object(pathlib.Path, "home", return_value=fake_multi_home),
                mock.patch.object(
                    cb_mod,
                    "query_colab_whoami_email",
                    side_effect=AssertionError("colab_preflight_report must not call default-arg whoami"),
                ),
                mock.patch(
                    "researchclaw.experiment.colab_cli_sandbox.resolve_colab_binary",
                    return_value="/usr/bin/colab",
                ),
            ):
                for raw_p, exp_p in (
                    (
                        "analyst:EXAMPLE_SECRET@proxy.example:3128",
                        "[REDACTED]@proxy.example:3128",
                    ),
                    (
                        "//analyst:EXAMPLE_SECRET@proxy.example:3128",
                        "//[REDACTED]@proxy.example:3128",
                    ),
                ):
                    rep_sl = cb_mod.colab_preflight_report(
                        proxy_url=raw_p, auto_proxy=False
                    )
                    self.assertFalse(rep_sl["colab_cli_ready"])
                    self.assertEqual(rep_sl["proxy_url"], exp_p)
                    self.assertNotIn("EXAMPLE_SECRET", rep_sl["colab_cli_detail"])
                    self.assertEqual(len(rep_sl["local_google_drives"]), 2)

                rep_rej = cb_mod.colab_preflight_report(
                    proxy_url="https://proxy.invalid:8443", auto_proxy=False
                )
                self.assertFalse(rep_rej["colab_cli_ready"])
                self.assertEqual(len(rep_rej["local_google_drives"]), 2)

                with (
                    mock.patch.object(
                        ColabCliSandbox,
                        "check_colab_available",
                        return_value=(True, "ok"),
                    ),
                    mock.patch.object(
                        ColabCliSandbox,
                        "query_whoami",
                        return_value={"ok": True, "email": ""},
                    ),
                    mock.patch.object(
                        ColabCliSandbox,
                        "query_usage",
                        return_value={"ok": True},
                    ),
                ):
                    rep_empty_who = cb_mod.colab_preflight_report(
                        auth="adc",
                        proxy_url="http://127.0.0.1:7897",
                        auto_proxy=False,
                    )
                self.assertTrue(rep_empty_who["colab_cli_ready"])
                self.assertEqual(rep_empty_who["authenticated_email"], "")
                self.assertEqual(len(rep_empty_who["local_google_drives"]), 2)

                # Direct `allow_whoami=False` on all three Drive helpers suppresses whoami fallback
                self.assertEqual(
                    len(cb_mod.discover_local_google_drives(allow_whoami=False)), 2
                )
                self.assertIsNotNone(
                    cb_mod.resolve_drive_mount_root("auto", allow_whoami=False)
                )
                self.assertIsNotNone(
                    cb_mod.normalize_colab_drive_queue_dir("auto", allow_whoami=False)
                )

            # ----------------------------------------------------------
            # R3-P1-4a: prepare_eval.run_sim_proxy_eval finally: defers first SIGTERM
            #           until server_proc killpg(SIGKILL) + wait finish, then exits 143
            # ----------------------------------------------------------
            pe_events: list[str] = []

            class _FakeServerProc:
                pid = 424242

                def poll(self) -> int | None:
                    return None

                def wait(self, timeout: float | None = None) -> int:
                    pe_events.append(f"wait:{timeout}")
                    if timeout == 10:
                        os.kill(os.getpid(), signal.SIGTERM)
                    return 0

                def kill(self) -> None:
                    pe_events.append("kill")

            def _fake_killpg(pid: int, sig: int) -> None:
                pe_events.append(f"killpg:{sig}")

            fake_ckpt = root / "ckpt_100"
            fake_ckpt.mkdir()
            fake_out = root / "sim_out"
            fake_out.mkdir()

            with (
                mock.patch.object(pe_mod, "query_gpu_free_mb", return_value=(40000, 48000, "MockGPU")),
                mock.patch.object(pe_mod, "check_offscreen_render_variance", return_value=(True, 10.0, "ok")),
                mock.patch.object(pe_mod, "_find_free_port", return_value=18999),
                mock.patch.object(pe_mod, "_is_local_tcp_listening", return_value=True),
                mock.patch.object(subprocess, "Popen", return_value=_FakeServerProc()),
                mock.patch.object(
                    subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(
                        [],
                        0,
                        json.dumps({"proxy_sr": 0.5, "infer_ms": 12.0, "tasks": {}}) + "\n",
                        "",
                    ),
                ),
                mock.patch.object(os, "killpg", side_effect=_fake_killpg),
            ):
                with self.assertRaises(SystemExit) as cm_pe:
                    pe_mod.run_sim_proxy(
                        checkpoint_dir=fake_ckpt,
                        output_dir=fake_out,
                    )
                self.assertEqual(cm_pe.exception.code, 143)
            self.assertEqual(
                pe_events,
                [
                    f"killpg:{int(signal.SIGTERM)}",
                    "wait:10",
                    f"killpg:{int(signal.SIGKILL)}",
                    "wait:5",
                ],
            )

            # ----------------------------------------------------------
            # R3-P1-4b: evaluate_brief_with_autoresearchclaw finally: defers first SIGTERM
            #           arriving during acp.close() until sandbox.close() & tracker finish
            # ----------------------------------------------------------
            eval_events: list[str] = []
            baseline_code_4b = (
                ROOT / "autoresearch" / "harnesses" / "robomme" / "editable_memory_module.py"
            ).read_text(encoding="utf-8")

            class _SigAcp:
                config = type("C", (), {"cwd": str(root)})()

                def chat(self, *_a: Any, **_kw: Any) -> Any:
                    return type("Resp", (), {"content": f"```python\n{baseline_code_4b}\n```"})()

                def close(self) -> None:
                    eval_events.append("acp_close_start")
                    os.kill(os.getpid(), signal.SIGTERM)
                    eval_events.append("acp_close_done")

            class _SigSandbox:
                _active_session = "rc-sig-eval"
                _pending_stop_sessions: list[str] = []
                _session_endpoints = {"rc-sig-eval": "m-s-sig-eval"}

                def run_project(self, *_a: Any, **_kw: Any) -> Any:
                    eval_events.append("run_project")
                    return type(
                        "Res",
                        (),
                        {
                            "returncode": 0,
                            "stdout": "proxy_score: 0.75\n",
                            "stderr": "",
                            "metrics": {"proxy_score": 0.75},
                            "elapsed_sec": 0.1,
                            "timed_out": False,
                        },
                    )()

                def close(self) -> None:
                    eval_events.append("sandbox_close")

            tracker_4b: dict[str, Any] = {}
            fake_brief = {
                "item_id": "awr:test-r3-p14",
                "title": "R3 SIGTERM Eval",
                "domain": "robomme",
            }
            cb_mod.ensure_rc_importable()
            from researchclaw.experiment import factory as rc_factory
            from researchclaw.llm.acp_client import ACPClient

            with (
                mock.patch.object(ACPClient, "from_rc_config", return_value=_SigAcp()),
                mock.patch.object(rc_factory, "create_sandbox", return_value=_SigSandbox()),
            ):
                with self.assertRaises(SystemExit) as cm_eval:
                    lc_mod.evaluate_brief_with_autoresearchclaw(
                        fake_brief,
                        backend="colab_cli",
                        max_iterations=1,
                        output_dir=root / "eval_4b",
                        allow_synthetic_dataset=True,
                        colab_session_tracker=tracker_4b,
                    )
                self.assertEqual(cm_eval.exception.code, 143)
            self.assertEqual(
                eval_events,
                ["run_project", "acp_close_start", "acp_close_done", "sandbox_close"],
            )
            self.assertIn("rc-sig-eval", tracker_4b.get("active_sessions", set()))

            # ----------------------------------------------------------
            # R3-P1-4c: run_cycle finally: defers first SIGTERM arriving during
            #           first stop_named_session until all round sessions stop & sf unlinks
            # ----------------------------------------------------------
            rc_stop_calls: list[str] = []
            cycle_out = root / "cycle_4c"

            def _fake_eval_4c(*_a: Any, **kw: Any) -> dict[str, Any]:
                trk = kw.get("colab_session_tracker")
                if isinstance(trk, dict):
                    active = trk.setdefault("active_sessions", [])
                    if "rc-round-extra" not in active:
                        active.append("rc-round-extra")
                # Ensure state file exists so we verify unlink completes under deferred SIGTERM
                sf = kw.get("colab_state_file")
                if sf is not None:
                    pathlib.Path(sf).parent.mkdir(parents=True, exist_ok=True)
                    pathlib.Path(sf).write_text("{}", encoding="utf-8")
                return {
                    "run_id": "r-4c",
                    "decision": "PIVOT",
                    "metrics": {"proxy_score": 0.4},
                }

            def _stop_4c(_cfg: Any, sess_name: str, **_kw: Any) -> bool:
                rc_stop_calls.append(sess_name)
                if len(rc_stop_calls) == 1:
                    os.kill(os.getpid(), signal.SIGTERM)
                return True

            cb_mod.ensure_rc_importable()
            from researchclaw.config import ColabCliConfig
            from researchclaw.experiment.colab_cli_sandbox import ColabCliSandbox

            fake_rc_4c = mock.MagicMock()
            fake_rc_4c.experiment.colab_cli = ColabCliConfig(auto_proxy=False)

            with (
                mock.patch.object(lc_mod, "_load_and_customize_rc_config", return_value=fake_rc_4c),
                mock.patch.object(
                    lc_mod,
                    "export_from_coscientist",
                    return_value=[
                        {"item_id": "cosci:h1", "title": "H1", "domain": "robomme"},
                        {"item_id": "cosci:h2", "title": "H2", "domain": "robomme"},
                    ],
                ),
                mock.patch.object(lc_mod, "evaluate_brief_with_autoresearchclaw", side_effect=_fake_eval_4c),
                mock.patch.object(ColabCliSandbox, "stop_named_session", side_effect=_stop_4c),
            ):
                with self.assertRaises(SystemExit) as cm_cyc:
                    lc_mod.run_cycle(
                        goal="r3 sigterm cycle test",
                        harness="robomme",
                        backend="colab_cli",
                        rounds=1,
                        evals_per_round=2,
                        reuse_untested=True,
                        cycle_output_dir=cycle_out,
                        allow_synthetic_dataset=True,
                        db_path=root / "compact_4c.db",
                        cosci_db=root / "missing_cosci_4c.db",
                        eval_fn=lc_mod.evaluate_brief_with_autoresearchclaw,
                    )
                self.assertEqual(cm_cyc.exception.code, 143)
            self.assertEqual(len(rc_stop_calls), 2, f"Expected both round sessions stopped: {rc_stop_calls}")
            self.assertIn("rc-round-extra", rc_stop_calls)
            leftover_sfs = list(cycle_out.glob("_round_*_colab_sessions.json"))
            self.assertEqual(leftover_sfs, [], f"Round state file leaked under SIGTERM: {leftover_sfs}")

            # ----------------------------------------------------------
            # R3-P1-7: Symlinked co_scientist.db checks eff_cosci_db.parent first,
            #          falling back to eff_cosci_db.resolve().parent only when empty
            # ----------------------------------------------------------
            real_dir = root / "real_cosci"
            (real_dir / "artifacts").mkdir(parents=True)
            real_db = real_dir / "co_scientist.db"
            rconn = sqlite3.connect(str(real_db))
            try:
                rconn.executescript(
                    """
                    CREATE TABLE sessions (id TEXT PRIMARY KEY, created_at TEXT, research_goal TEXT);
                    CREATE TABLE hypotheses (
                        id TEXT PRIMARY KEY, session_id TEXT, created_at TEXT,
                        strategy TEXT, title TEXT, summary TEXT, full_text TEXT,
                        artifact_path TEXT, elo REAL, matches_played INTEGER, state TEXT
                    );
                    INSERT INTO sessions VALUES ('s1', '2026-01-01T00:00:00Z', 'robomme memory');
                    INSERT INTO hypotheses VALUES (
                        'h_sym', 's1', '2026-01-01T00:00:00Z',
                        'gen', 'RoboMME Symlink Artifact Idea', 'db summary', 'db full',
                        'artifacts/h_sym.json', 1600.0, 3, 'active'
                    );
                    """
                )
                rconn.commit()
            finally:
                rconn.close()
            (real_dir / "artifacts" / "h_sym.json").write_text(
                json.dumps(
                    {
                        "record": {
                            "statement": "REAL_DIR_STATEMENT",
                            "mechanism": "REAL_DIR_MECHANISM",
                            "anticipated_outcomes": "REAL_DIR_OUTCOMES",
                            "novelty_argument": "REAL_DIR_NOVELTY",
                        }
                    }
                ),
                encoding="utf-8",
            )
            link_dir = root / "link_cosci"
            link_dir.mkdir(parents=True)
            link_db = link_dir / "co_scientist.db"
            link_db.symlink_to(real_db)

            # Case 1: link_dir has NO artifacts/ -> falls back to real_dir/artifacts/
            briefs_fallback = export_from_coscientist(cosci_db=link_db, limit=2, harness="robomme")
            self.assertEqual(len(briefs_fallback), 1)
            self.assertEqual(briefs_fallback[0]["statement"], "REAL_DIR_STATEMENT")
            self.assertEqual(briefs_fallback[0]["mechanism"], "REAL_DIR_MECHANISM")
            self.assertEqual(briefs_fallback[0]["falsification_experiment"], "REAL_DIR_OUTCOMES")
            self.assertEqual(briefs_fallback[0]["novelty_argument"], "REAL_DIR_NOVELTY")

            # Case 2: link_dir HAS artifacts/ (as created by run_ideate(cosci_db=link_db)) ->
            #         prefers link_dir/artifacts/ first!
            (link_dir / "artifacts").mkdir(parents=True)
            (link_dir / "artifacts" / "h_sym.json").write_text(
                json.dumps(
                    {
                        "record": {
                            "statement": "LINK_DIR_STATEMENT",
                            "mechanism": "LINK_DIR_MECHANISM",
                            "anticipated_outcomes": "LINK_DIR_OUTCOMES",
                            "novelty_argument": "LINK_DIR_NOVELTY",
                        }
                    }
                ),
                encoding="utf-8",
            )
            briefs_link_first = export_from_coscientist(cosci_db=link_db, limit=2, harness="robomme")
            self.assertEqual(len(briefs_link_first), 1)
            self.assertEqual(briefs_link_first[0]["statement"], "LINK_DIR_STATEMENT")
            self.assertEqual(briefs_link_first[0]["mechanism"], "LINK_DIR_MECHANISM")

            # ----------------------------------------------------------
            # R3-P1-8: update_coscientist_hypothesis_outcome(..., cosci_db=None)
            #          MUST raise tomllib.TOMLDecodeError on corrupt harness TOML
            #          instead of silently mutating default_co_scientist.db
            # ----------------------------------------------------------
            corrupt_dir = root / "corrupt_harness"
            corrupt_dir.mkdir(parents=True)
            corrupt_toml = corrupt_dir / "coscientist.toml"
            corrupt_toml.write_text("[storage\ndata_dir = 'broken\n", encoding="utf-8")
            (corrupt_dir / "plugin.py").write_text(
                "import pathlib\n"
                "from autoresearch.harnesses.robomme.plugin import RobommeHarnessPlugin\n"
                "class CorruptTomlHarness(RobommeHarnessPlugin):\n"
                "    name = 'corrupt_r3'\n"
                "    def coscientist_config_path(self) -> pathlib.Path:\n"
                f"        return pathlib.Path({str(corrupt_toml)!r})\n",
                encoding="utf-8",
            )
            default_db = root / "default_cosci.db"
            dconn = sqlite3.connect(str(default_db))
            try:
                dconn.executescript(
                    """
                    CREATE TABLE sessions (id TEXT PRIMARY KEY, created_at TEXT, research_goal TEXT);
                    CREATE TABLE hypotheses (
                        id TEXT PRIMARY KEY, session_id TEXT, created_at TEXT,
                        strategy TEXT, title TEXT, summary TEXT, full_text TEXT,
                        artifact_path TEXT, elo REAL, matches_played INTEGER, state TEXT
                    );
                    CREATE TABLE system_feedback (
                        id TEXT PRIMARY KEY, session_id TEXT, created_at TEXT,
                        source TEXT, kind TEXT, target_id TEXT, text TEXT,
                        artifact_path TEXT, active INTEGER
                    );
                    INSERT INTO sessions VALUES ('s_def', '2026-01-01T00:00:00Z', 'goal');
                    INSERT INTO hypotheses VALUES (
                        'h_def', 's_def', '2026-01-01T00:00:00Z',
                        'gen', 'Default Hyp', 's', 'f', '', 1500.0, 1, 'active'
                    );
                    """
                )
                dconn.commit()
            finally:
                dconn.close()

            with mock.patch.object(lc_mod, "resolve_default_cosci_db", return_value=default_db) as m_def_r3:
                with self.assertRaises(tomllib.TOMLDecodeError):
                    update_coscientist_hypothesis_outcome(
                        cosci_db=None,
                        item_id="cosci:h_def",
                        run_id="r-r3-p18",
                        hypothesis_title="Default Hyp",
                        domain=str(corrupt_dir),
                        decision="PIVOT",
                        diagnosis="should never write",
                    )
                m_def_r3.assert_not_called()

            # Confirm default DB state was NOT mutated
            dconn2 = sqlite3.connect(str(default_db))
            try:
                state_after = dconn2.execute(
                    "SELECT state FROM hypotheses WHERE id = 'h_def'"
                ).fetchone()[0]
                fb_count = dconn2.execute("SELECT COUNT(*) FROM system_feedback").fetchone()[0]
            finally:
                dconn2.close()
            self.assertEqual(state_after, "active")
            self.assertEqual(fb_count, 0)


if __name__ == "__main__":
    unittest.main()
