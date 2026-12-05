#!/usr/bin/env python3
"""Unit and regression tests for autoresearch_vla memory index, Co-Scientist brief export, closed-loop cycle, meta-device invariants, and external patch reproducibility."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from typing import Any

try:
    from autoresearch_vla.bootstrap_external import (
        apply_external_patches,
        verify_external_tree,
    )
    from autoresearch_vla.export_experiment_brief import (
        export_from_compact_memory,
        export_from_coscientist,
        list_untested_awr_vla_candidates,
    )
    from autoresearch_vla.loop_controller import (
        _build_remote_entry_script,
        _parse_codex_audit_flags,
        _validate_candidate_ast,
        run_cycle,
        update_coscientist_hypothesis_outcome,
    )
    from autoresearch_vla.memory_index import (
        build_compact_index,
        record_empirical_outcome,
        search_memory,
    )
    from autoresearch_vla.robomme_harness import prepare_eval
except ModuleNotFoundError:  # pragma: no cover - direct `python3 tests/autoresearch_vla_smoke.py`
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from autoresearch_vla.bootstrap_external import (
        apply_external_patches,
        verify_external_tree,
    )
    from autoresearch_vla.export_experiment_brief import (
        export_from_compact_memory,
        export_from_coscientist,
        list_untested_awr_vla_candidates,
    )
    from autoresearch_vla.loop_controller import (
        _build_remote_entry_script,
        _parse_codex_audit_flags,
        _validate_candidate_ast,
        run_cycle,
        update_coscientist_hypothesis_outcome,
    )
    from autoresearch_vla.memory_index import (
        build_compact_index,
        record_empirical_outcome,
        search_memory,
    )
    from autoresearch_vla.robomme_harness import prepare_eval

ROOT = pathlib.Path(__file__).resolve().parents[1]


class AutoresearchVlaSmoke(unittest.TestCase):
    def test_compact_memory_build_search_and_empirical_writeback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            ledger = root / "ledger.tsv"
            ledger.write_text(
                "date\tsource\ttheme\tidea\tverdict\treason\toverlap\tcategory\n"
                "2026-09-20\thunt\tVLA - Architecture\t"
                "Episodic keyframe gating for occluded manipulation in GR00T VLA\t"
                "accept-w-rev\tNeeds stronger uniform pooling baseline\tlow\tdesign-fixable\n"
                "2026-09-21\thunt\tData Engines\t"
                "Synthetic rigid-body texture randomization\t"
                "reject\tHigh overlap with prior domain randomization\thigh\tnovelty-dead\n",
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
            db = root / "compact.sqlite3"
            stats = build_compact_index(db_path=db, ledger_path=ledger, awr_dir=awr_dir)
            self.assertEqual(stats["ledger_indexed"], 2)
            self.assertEqual(stats["awr_ready_total"], 1)

            cands = list_untested_awr_vla_candidates(db_path=db, limit=5)
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0]["item_id"], "ledger:r000002")

            rec = record_empirical_outcome(
                run_id="run-001",
                item_id="ledger:r000002",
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
            self.assertTrue(rec["ok"])

            # Once empirically tested, untested queue is empty
            self.assertEqual(list_untested_awr_vla_candidates(db_path=db, limit=5), [])

            hits = search_memory("episodic keyframe gating occluded VLA", db_path=db, top_k=2)
            self.assertGreaterEqual(len(hits), 1)
            self.assertEqual(hits[0]["item_id"], "ledger:r000002")
            self.assertEqual(hits[0]["empirical_runs"][0]["stage15_decision"], "PROCEED")
            self.assertAlmostEqual(hits[0]["empirical_runs"][0]["proxy_score"], 0.931)

            briefs = export_from_compact_memory(
                "episodic keyframe gating", db_path=db, only_awr_ready=True, limit=1
            )
            self.assertEqual(len(briefs), 1)
            self.assertIn("surprise-gated", briefs[0]["mechanism"])

    def test_coscientist_export_writeback_and_index_rebuild_preservation(self) -> None:
        schema_sql = (
            ROOT / "external" / "co-scientist" / "co_scientist" / "storage" / "schema.sql"
        ).read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            data_dir = root / "cosci_data"
            art_dir = data_dir / "artifacts" / "ses_01" / "hypotheses"
            art_dir.mkdir(parents=True)
            art_rel = "artifacts/ses_01/hypotheses/hyp_alpha.json"
            (data_dir / art_rel).write_text(
                json.dumps(
                    {
                        "strategy": "literature",
                        "record": {
                            "title": "Dual-Rate Kinematic Checkpoint Memory",
                            "statement": "Commit clean spatial slots on gripper velocity inflection.",
                            "mechanism": "Causal dual-bank slot attention with velocity gate.",
                            "anticipated_outcomes": "+15% reduction in occluded action MSE.",
                            "novelty_argument": "Avoids uniform temporal averaging.",
                        },
                    }
                ),
                encoding="utf-8",
            )
            cosci_db = data_dir / "co_scientist.db"
            conn = sqlite3.connect(str(cosci_db))
            conn.executescript(schema_sql)
            with conn:
                conn.execute(
                    """
                    INSERT INTO sessions (
                        id, created_at, updated_at, status, research_goal,
                        research_plan, config_snapshot, budget_tokens, budget_usd
                    ) VALUES ('ses_01', '2026-12-04T00:00:00Z', '2026-12-04T00:05:00Z',
                              'done', 'VLA memory', '{}', '{}', 100000, 5.0)
                    """
                )
                conn.execute(
                    """
                    INSERT INTO hypotheses (
                        id, session_id, created_at, created_by, strategy, parent_ids,
                        title, summary, full_text, artifact_path, elo, matches_played, state
                    ) VALUES (
                        'hyp_alpha', 'ses_01', '2026-12-04T00:02:00Z', 'generation', 'literature',
                        '[]', 'Dual-Rate Kinematic Checkpoint Memory',
                        'Fallback summary', 'Fallback full text', ?, 1248.5, 4, 'in_tournament'
                    )
                    """,
                    (art_rel,),
                )
                conn.execute(
                    """
                    INSERT INTO hypotheses (
                        id, session_id, created_at, created_by, strategy, parent_ids,
                        title, summary, full_text, artifact_path, elo, matches_played, state
                    ) VALUES (
                        'hyp_rej', 'ses_01', '2026-12-04T00:03:00Z', 'generation', 'literature',
                        '[]', 'Rejected Idea', 'Summary', 'Body', '', 1100.0, 2, 'rejected'
                    )
                    """
                )
            conn.close()

            compact_db = root / "compact.sqlite3"
            ledger = root / "ledger.tsv"
            ledger.write_text(
                "date\tsource\ttheme\tidea\tverdict\treason\toverlap\tcategory\n"
                "2026-09-20\thunt\tVLA - Architecture\tBaseline ledger row\treject\tOverlap\thigh\tnovelty-dead\n",
                encoding="utf-8",
            )
            build_compact_index(db_path=compact_db, ledger_path=ledger, awr_dir=None)

            exported = export_from_coscientist(
                cosci_db, limit=5, only_untested=True, compact_db=compact_db
            )
            self.assertEqual(len(exported), 1)
            self.assertEqual(exported[0]["item_id"], "cosci:hyp_alpha")
            self.assertIn("gripper velocity inflection", exported[0]["statement"])
            self.assertIn("Causal dual-bank slot attention", exported[0]["mechanism"])

            record_empirical_outcome(
                run_id="vla-cosci-001",
                item_id=exported[0]["item_id"],
                hypothesis_title=exported[0]["title"],
                hypothesis_summary=exported[0]["statement"],
                revised_markdown=exported[0]["mechanism"],
                source_framework="co-scientist",
                target_repo="ssh3:/home/qinning/code/robomme-policy",
                eval_mode="feature-proxy",
                proxy_score=0.935,
                memory_gain_pct=38.2,
                stage15_decision="PROCEED",
                failure_diagnosis="Beat uniform and no-memory baselines",
                db_path=compact_db,
            )

            # Untested Co-Scientist filter now excludes hyp_alpha
            self.assertEqual(
                export_from_coscientist(
                    cosci_db, limit=5, only_untested=True, compact_db=compact_db
                ),
                [],
            )

            # Search finds cosci:hyp_alpha and survives index rebuilds
            build_compact_index(db_path=compact_db, ledger_path=ledger, awr_dir=None)
            hits = search_memory(
                "Dual-Rate Kinematic Checkpoint velocity inflection",
                db_path=compact_db,
                top_k=3,
            )
            self.assertTrue(any(h["item_id"] == "cosci:hyp_alpha" for h in hits))
            cosci_hit = next(h for h in hits if h["item_id"] == "cosci:hyp_alpha")
            self.assertEqual(cosci_hit["empirical_runs"][0]["stage15_decision"], "PROCEED")

    def test_coscientist_state_and_feedback_writeback_on_proceed_pivot_refine(self) -> None:
        schema_sql = (
            ROOT / "external" / "co-scientist" / "co_scientist" / "storage" / "schema.sql"
        ).read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as td:
            cosci_db = pathlib.Path(td) / "co_scientist.db"
            conn = sqlite3.connect(str(cosci_db))
            conn.executescript(schema_sql)
            with conn:
                conn.execute(
                    """
                    INSERT INTO sessions (
                        id, created_at, updated_at, status, research_goal,
                        research_plan, config_snapshot, budget_tokens, budget_usd
                    ) VALUES ('ses_wb', '2026-12-04T00:00:00Z', '2026-12-04T00:05:00Z',
                              'done', 'VLA memory', '{}', '{}', 100000, 5.0)
                    """
                )
                for hid, title in (
                    ("hyp_win", "Winning Slot Memory"),
                    ("hyp_fail", "Failing Uniform Variant"),
                    ("hyp_mid", "Intermediate Gated Memory"),
                ):
                    conn.execute(
                        """
                        INSERT INTO hypotheses (
                            id, session_id, created_at, created_by, strategy, parent_ids,
                            title, summary, full_text, artifact_path, elo, matches_played, state
                        ) VALUES (?, 'ses_wb', '2026-12-04T00:02:00Z', 'generation', 'literature',
                                  '[]', ?, 'Summary', 'Body', '', 1200.0, 2, 'in_tournament')
                        """,
                        (hid, title),
                    )
            conn.close()

            wb_win = update_coscientist_hypothesis_outcome(
                cosci_db=cosci_db,
                item_id="cosci:hyp_win",
                run_id="run_win",
                hypothesis_title="Winning Slot Memory",
                eval_mode="feature-proxy",
                decision="PROCEED",
                diagnosis="Beat both baselines",
                proxy_score=0.942,
                memory_gain_pct=31.5,
            )
            self.assertTrue(wb_win["updated"])
            self.assertEqual(wb_win["new_state"], "pinned")
            self.assertEqual(wb_win["feedback_kind"], "pin")

            wb_fail = update_coscientist_hypothesis_outcome(
                cosci_db=cosci_db,
                item_id="cosci:hyp_fail",
                run_id="run_fail",
                hypothesis_title="Failing Uniform Variant",
                eval_mode="feature-proxy",
                decision="PIVOT",
                diagnosis="Underperformed no_memory baseline",
                proxy_score=0.812,
                memory_gain_pct=-4.2,
            )
            self.assertTrue(wb_fail["updated"])
            self.assertEqual(wb_fail["new_state"], "rejected")
            self.assertEqual(wb_fail["feedback_kind"], "rejection")

            wb_mid = update_coscientist_hypothesis_outcome(
                cosci_db=cosci_db,
                item_id="cosci:hyp_mid",
                run_id="run_mid",
                hypothesis_title="Intermediate Gated Memory",
                eval_mode="feature-proxy",
                decision="REFINE",
                diagnosis="Beat no_memory but trailed uniform",
                proxy_score=0.915,
                memory_gain_pct=12.0,
            )
            self.assertTrue(wb_mid["updated"])
            self.assertEqual(wb_mid["new_state"], "in_tournament")
            self.assertEqual(wb_mid["feedback_kind"], "directive")

            # Non-Co-Scientist or missing items degrade gracefully
            self.assertFalse(
                update_coscientist_hypothesis_outcome(
                    cosci_db=cosci_db,
                    item_id="ledger:r000002",
                    run_id="r_non",
                    hypothesis_title="Ledger item",
                    eval_mode="feature-proxy",
                    decision="PROCEED",
                    diagnosis="ok",
                )["updated"]
            )
            self.assertFalse(
                update_coscientist_hypothesis_outcome(
                    cosci_db=cosci_db,
                    item_id="cosci:missing_id",
                    run_id="r_miss",
                    hypothesis_title="Missing",
                    eval_mode="feature-proxy",
                    decision="PIVOT",
                    diagnosis="fail",
                )["updated"]
            )

            vconn = sqlite3.connect(str(cosci_db))
            states = dict(vconn.execute("SELECT id, state FROM hypotheses").fetchall())
            fb_rows = vconn.execute(
                "SELECT kind, target_id, text, artifact_path FROM system_feedback ORDER BY id"
            ).fetchall()
            vconn.close()

            self.assertEqual(
                states,
                {
                    "hyp_win": "pinned",
                    "hyp_fail": "rejected",
                    "hyp_mid": "in_tournament",
                },
            )
            self.assertEqual(len(fb_rows), 6)
            self.assertTrue(all(r[3] is None for r in fb_rows))
            # Export excludes rejected hyp_fail while retaining pinned hyp_win and in_tournament hyp_mid
            exported_ids = [
                b["item_id"] for b in export_from_coscientist(cosci_db, limit=10, only_untested=False)
            ]
            self.assertIn("cosci:hyp_win", exported_ids)
            self.assertIn("cosci:hyp_mid", exported_ids)
            self.assertNotIn("cosci:hyp_fail", exported_ids)

    def test_loop_controller_run_cycle_outer_rounds_and_stop_on_proceed(self) -> None:
        schema_sql = (
            ROOT / "external" / "co-scientist" / "co_scientist" / "storage" / "schema.sql"
        ).read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            cosci_db = root / "co_scientist.db"
            compact_db = root / "compact.sqlite3"
            conn = sqlite3.connect(str(cosci_db))
            conn.executescript(schema_sql)
            with conn:
                conn.execute(
                    """
                    INSERT INTO sessions (
                        id, created_at, updated_at, status, research_goal,
                        research_plan, config_snapshot, budget_tokens, budget_usd
                    ) VALUES ('ses_cyc', '2026-12-04T00:00:00Z', '2026-12-04T00:05:00Z',
                              'done', 'VLA cycle', '{}', '{}', 100000, 5.0)
                    """
                )
            conn.close()

            observed_prefs: list[str] = []
            call_counter = {"n": 0}

            def fake_ideate(
                goal: str,
                *,
                num_ideas: int = 2,
                max_wall_min: int = 10,
                wall_clock_sec: int | None = None,
                preferences_file: pathlib.Path | None = None,
                cosci_db: pathlib.Path = cosci_db,
                compact_db: pathlib.Path = compact_db,
                only_untested: bool = True,
            ) -> list[dict[str, Any]]:
                call_counter["n"] += 1
                idx = call_counter["n"]
                observed_prefs.append(
                    preferences_file.read_text(encoding="utf-8")
                    if preferences_file is not None and preferences_file.is_file()
                    else ""
                )
                hid = f"hyp_round_{idx}"
                ses_id = f"ses_cyc_{idx}"
                iconn = sqlite3.connect(str(cosci_db))
                with iconn:
                    iconn.execute(
                        """
                        INSERT INTO sessions (
                            id, created_at, updated_at, status, research_goal,
                            research_plan, config_snapshot, budget_tokens, budget_usd
                        ) VALUES (?, ?, ?, 'done', 'VLA cycle', '{}', '{}', 100000, 5.0)
                        """,
                        (ses_id, f"2026-12-04T00:0{idx}:00Z", f"2026-12-04T00:0{idx}:30Z"),
                    )
                    # Deliberately give Round 1 a leftover untested hypothesis with HIGHER Elo
                    # (1260.0) than Round 2's fresh feedback-conditioned hypothesis (1200.0)
                    # to ensure Round 2 prioritizes newly ideated briefs over stale leftovers.
                    primary_elo = 1275.0 if idx == 1 else 1200.0
                    iconn.execute(
                        """
                        INSERT INTO hypotheses (
                            id, session_id, created_at, created_by, strategy, parent_ids,
                            title, summary, full_text, artifact_path, elo, matches_played, state
                        ) VALUES (?, ?, ?, 'generation', 'literature', '[]',
                                  ?, 'Summary', 'Mechanism', '', ?, 2, 'in_tournament')
                        """,
                        (hid, ses_id, f"2026-12-04T00:0{idx}:10Z", f"Hypothesis R{idx}", primary_elo),
                    )
                    if idx == 1:
                        iconn.execute(
                            """
                            INSERT INTO hypotheses (
                                id, session_id, created_at, created_by, strategy, parent_ids,
                                title, summary, full_text, artifact_path, elo, matches_played, state
                            ) VALUES ('hyp_r1_leftover', ?, '2026-12-04T00:01:20Z', 'generation',
                                      'literature', '[]', 'Stale R1 Leftover', 'Summary',
                                      'Mechanism', '', 1260.0, 4, 'in_tournament')
                            """,
                            (ses_id,),
                        )
                iconn.close()
                return export_from_coscientist(
                    cosci_db=cosci_db,
                    session_id=ses_id,
                    limit=num_ideas,
                    only_untested=only_untested,
                    compact_db=compact_db,
                )

            def fake_eval(
                brief: dict[str, Any],
                *,
                db_path: pathlib.Path = compact_db,
                cosci_db: pathlib.Path = cosci_db,
                **_kwargs: Any,
            ) -> dict[str, Any]:
                is_second = brief["item_id"] == "cosci:hyp_round_2"
                decision = "PROCEED" if is_second else "PIVOT"
                score = 0.941 if is_second else 0.855
                gain = 29.4 if is_second else -2.1
                diag = "Beat baselines" if is_second else "Failed causal bottleneck"
                run_id = f"run-{brief['item_id'].replace(':', '-')}"
                rec = record_empirical_outcome(
                    run_id=run_id,
                    item_id=brief["item_id"],
                    hypothesis_title=brief["title"],
                    hypothesis_summary=brief["statement"],
                    revised_markdown=brief["mechanism"],
                    source_framework="co-scientist",
                    target_repo="ssh3:/home/qinning/code/robomme-policy",
                    eval_mode="feature-proxy",
                    proxy_score=score,
                    memory_gain_pct=gain,
                    stage15_decision=decision,
                    failure_diagnosis=diag,
                    db_path=db_path,
                )
                wb = update_coscientist_hypothesis_outcome(
                    cosci_db=cosci_db,
                    item_id=brief["item_id"],
                    run_id=run_id,
                    hypothesis_title=brief["title"],
                    eval_mode="feature-proxy",
                    decision=decision,
                    diagnosis=diag,
                    proxy_score=score,
                    memory_gain_pct=gain,
                )
                return {
                    "run_id": run_id,
                    "item_id": brief["item_id"],
                    "decision": decision,
                    "proposed_proxy_score": score,
                    "memory_gain_pct": gain,
                    "memory_writeback": rec,
                    "coscientist_writeback": wb,
                }

            res = run_cycle(
                "Test VLA cycle",
                rounds=2,
                ideas_per_round=2,
                evals_per_round=1,
                stop_on_proceed=False,
                db_path=compact_db,
                cosci_db=cosci_db,
                cycle_output_dir=root / "cycle_out",
                ideate_fn=fake_ideate,
                eval_fn=fake_eval,
            )
            self.assertEqual(res["rounds_completed"], 2)
            self.assertEqual(res["decision_counts"], {"PROCEED": 1, "REFINE": 0, "PIVOT": 1})
            self.assertEqual(res["best_run"]["item_id"], "cosci:hyp_round_2")
            self.assertEqual(observed_prefs[0], "")
            self.assertIn("[PIVOT] Hypothesis R1", observed_prefs[1])

            vconn = sqlite3.connect(str(cosci_db))
            states = dict(vconn.execute("SELECT id, state FROM hypotheses").fetchall())
            vconn.close()
            self.assertEqual(
                states,
                {
                    "hyp_round_1": "rejected",
                    "hyp_r1_leftover": "in_tournament",
                    "hyp_round_2": "pinned",
                },
            )

            # Verify stop_on_proceed halts outer loop immediately on first PROCEED
            def always_proceed_eval(brief: dict[str, Any], **_kw: Any) -> dict[str, Any]:
                return {
                    "run_id": "run-early",
                    "item_id": brief["item_id"],
                    "decision": "PROCEED",
                    "proposed_proxy_score": 0.95,
                }

            res_early = run_cycle(
                "Test early stop",
                rounds=3,
                ideas_per_round=1,
                evals_per_round=1,
                stop_on_proceed=True,
                db_path=compact_db,
                cosci_db=cosci_db,
                cycle_output_dir=root / "cycle_early",
                ideate_fn=fake_ideate,
                eval_fn=always_proceed_eval,
            )
            self.assertEqual(res_early["rounds_completed"], 1)
            self.assertEqual(res_early["decision_counts"]["PROCEED"], 1)

    def test_prepare_eval_meta_device_invariant_catches_hardcoded_cpu_and_unregistered_buffer(
        self,
    ) -> None:
        probe_script = """
import pathlib, sys
import torch
import torch.nn as nn

root = pathlib.Path(sys.argv[1])
sys.path.insert(0, str(root))
from autoresearch_vla.robomme_harness import editable_memory_module, prepare_eval

good_rep = prepare_eval.verify_candidate_invariants(editable_memory_module.CandidateMemoryPolicy)
assert good_rep["meta_device_verified"] is True, good_rep

class HardcodedCpuForwardPolicy(nn.Module):
    def __init__(self, d_vis=2048, d_state=8, action_horizon=20, action_dim=8, d_model=64):
        super().__init__()
        self.proj = nn.Linear(d_vis + d_state, action_horizon * action_dim)

    def forward(self, pooled_vis, states, demo_mask):
        b, t, _ = pooled_vis.shape
        cpu_mask = torch.zeros(b, t, 20, 8)  # missing device=pooled_vis.device
        return self.proj(torch.cat([pooled_vis, states], dim=-1)).view(b, t, 20, 8) + cpu_mask

class UnregisteredBufferInitPolicy(nn.Module):
    def __init__(self, d_vis=2048, d_state=8, action_horizon=20, action_dim=8, d_model=64):
        super().__init__()
        self.proj = nn.Linear(d_vis + d_state, action_horizon * action_dim)
        self.fixed_scale = torch.ones(1, 1, 20, 8)  # missing self.register_buffer(...)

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
        idx_cpu = torch.arange(t).view(1, t, 1).expand(b, t, 160)  # CPU index crashes CUDA gather!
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

            # Pure upstream commits fail parity before applying our patches + overlays
            pre_ver = verify_external_tree(target_root=tmp_root)
            self.assertFalse(pre_ver["all_ok"])

            # First apply succeeds cleanly on fresh upstream checkouts
            first_apply = apply_external_patches(target_root=tmp_root)
            self.assertTrue(first_apply["ok"])
            self.assertEqual(first_apply["repos"]["co-scientist"]["patch_action"], "applied")
            self.assertEqual(first_apply["repos"]["autoresearchclaw"]["patch_action"], "applied")
            self.assertGreater(first_apply["repos"]["co-scientist"]["overlays_updated"], 0)
            self.assertGreater(first_apply["repos"]["autoresearchclaw"]["overlays_updated"], 0)

            # Second apply is idempotent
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

            # Unexported new file under researchclaw/ or edit to an untracked-in-manifest file fails verify
            rogue_overlay = (
                tmp_root / "external" / "autoresearchclaw" / "researchclaw" / "rogue_unexported.py"
            )
            rogue_overlay.write_text("X = 1\n", encoding="utf-8")
            drift_ver = verify_external_tree(target_root=tmp_root)
            self.assertFalse(drift_ver["all_ok"])
            self.assertTrue(
                any(
                    "unexported overlay file: researchclaw/rogue_unexported.py" in m
                    for m in drift_ver["repos"]["autoresearchclaw"]["mismatches"]
                ),
                drift_ver,
            )
            rogue_overlay.unlink()

            tracked_other = (
                tmp_root / "external" / "co-scientist" / "co_scientist" / "__init__.py"
            )
            orig_init = tracked_other.read_text(encoding="utf-8")
            tracked_other.write_text(orig_init + "\n# drift\n", encoding="utf-8")
            drift_ver2 = verify_external_tree(target_root=tmp_root)
            self.assertFalse(drift_ver2["all_ok"])
            self.assertTrue(
                any(
                    "unexported modified file: co_scientist/__init__.py" in m
                    for m in drift_ver2["repos"]["co-scientist"]["mismatches"]
                ),
                drift_ver2,
            )

    def test_coscientist_export_only_untested_does_not_starve_behind_pinned_pool(self) -> None:
        schema_sql = (
            ROOT / "external" / "co-scientist" / "co_scientist" / "storage" / "schema.sql"
        ).read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            cosci_db = root / "co_scientist.db"
            compact_db = root / "compact.sqlite3"
            conn = sqlite3.connect(str(cosci_db))
            conn.executescript(schema_sql)
            with conn:
                conn.execute(
                    """
                    INSERT INTO sessions (
                        id, created_at, updated_at, status, research_goal,
                        research_plan, config_snapshot, budget_tokens, budget_usd
                    ) VALUES ('ses_big', '2026-12-04T00:00:00Z', '2026-12-04T00:05:00Z',
                              'done', 'VLA memory', '{}', '{}', 100000, 5.0)
                    """
                )
                for i in range(25):
                    hid = f"hyp_pinned_{i:02d}"
                    conn.execute(
                        """
                        INSERT INTO hypotheses (
                            id, session_id, created_at, created_by, strategy, parent_ids,
                            title, summary, full_text, artifact_path, elo, matches_played, state
                        ) VALUES (?, 'ses_big', '2026-12-04T00:02:00Z', 'generation', 'literature',
                                  '[]', ?, 'Summary', 'Mechanism', '', ?, 6, 'pinned')
                        """,
                        (hid, f"Pinned Winner {i}", 1300.0 + i),
                    )
                    record_empirical_outcome(
                        run_id=f"run-pinned-{i:02d}",
                        item_id=f"cosci:{hid}",
                        hypothesis_title=f"Pinned Winner {i}",
                        source_framework="co-scientist",
                        target_repo="ssh3:/home/qinning/code/robomme-policy",
                        eval_mode="feature-proxy",
                        proxy_score=0.91,
                        stage15_decision="PROCEED",
                        db_path=compact_db,
                    )
                conn.execute(
                    """
                    INSERT INTO hypotheses (
                        id, session_id, created_at, created_by, strategy, parent_ids,
                        title, summary, full_text, artifact_path, elo, matches_played, state
                    ) VALUES ('hyp_fresh_26', 'ses_big', '2026-12-04T00:04:00Z', 'generation',
                              'literature', '[]', 'Fresh Untested 26', 'Summary', 'Mechanism',
                              '', 1195.0, 1, 'in_tournament')
                    """
                )
            conn.close()

            exported = export_from_coscientist(
                cosci_db=cosci_db,
                limit=1,
                only_untested=True,
                compact_db=compact_db,
            )
            self.assertEqual(len(exported), 1)
            self.assertEqual(exported[0]["item_id"], "cosci:hyp_fresh_26")

    def test_candidate_ast_and_autoresearchclaw_entry_script_validation(self) -> None:
        good_code = (
            ROOT / "autoresearch_vla" / "robomme_harness" / "editable_memory_module.py"
        ).read_text(encoding="utf-8")
        ok, msg = _validate_candidate_ast(good_code)
        self.assertTrue(ok, msg)

        bad_missing, _ = _validate_candidate_ast("import torch\nx = 1\n")
        self.assertFalse(bad_missing)

        bad_escape, msg_esc = _validate_candidate_ast(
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

        entry_py = _build_remote_entry_script("unit_test_tag", 8, 16, 8)
        v = val_mod.validate_code(entry_py)
        self.assertTrue(v.ok, [i.message for i in v.errors])
        self.assertEqual(val_mod.check_code_complexity(entry_py), [])

    def test_codex_audit_flag_parser_handles_bullets_and_critical_tags(self) -> None:
        has_issue, has_crit = _parse_codex_audit_flags(
            "- PASS: shapes match\n- ISSUE \u2014 commit_score only biases retrieval."
        )
        self.assertTrue(has_issue)
        self.assertFalse(has_crit)

        has_issue2, has_crit2 = _parse_codex_audit_flags(
            "- CRITICAL_ISSUE: future frames leak via bidirectional attention."
        )
        self.assertTrue(has_issue2)
        self.assertTrue(has_crit2)

        has_issue3, has_crit3 = _parse_codex_audit_flags("- PASS: shapes ok\n- PASS: causal ok")
        self.assertFalse(has_issue3)
        self.assertFalse(has_crit3)

    def test_prepare_eval_readonly_seal_verifies(self) -> None:
        ok, msg = prepare_eval.verify_seal()
        self.assertTrue(ok, msg)


if __name__ == "__main__":
    unittest.main()
