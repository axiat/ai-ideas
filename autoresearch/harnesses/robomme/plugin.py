"""RoboMME Embodied VLA causal episodic memory plugin for `autoresearch`."""

from __future__ import annotations

import ast
import dataclasses
import json
import os
import pathlib
import shutil
import subprocess
from typing import Any

from autoresearch.colab_bridge import discover_local_google_drives
from autoresearch.harnesses import normalize_backend
from autoresearch.harnesses.base import HarnessPlugin, IterationVerdict, OutcomeVerdict

HARNESS_DIR = pathlib.Path(__file__).resolve().parent
ROOT = HARNESS_DIR.parents[2]
CONFIGS_DIR = ROOT / "autoresearch" / "configs"

SSH3_HARNESS_DIR = "/mnt/bigdata/qinning/autoresearch/harnesses/robomme"
SSH3_LEGACY_HARNESS_DIR = "/mnt/bigdata/qinning/autoresearch/robomme_harness"


def discover_local_robomme_proxy_tar(
    *,
    home: pathlib.Path | None = None,
) -> pathlib.Path | None:
    """Locate a locally staged RoboMME proxy `.tar.gz` across env override, Google Drive, or `tmp/`."""
    env_tar = os.environ.get("ROBOMME_PROXY_TAR_GZ", "").strip()
    if env_tar:
        ep = pathlib.Path(env_tar).expanduser()
        if ep.is_file():
            return ep.resolve()
    candidates = [
        *(
            drive / "autoresearch" / "datasets" / "robomme-proxy.tar.gz"
            for drive in discover_local_google_drives(home=home)
        ),
        ROOT / "tmp" / "robomme-proxy.tar.gz",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def validate_robomme_candidate_ast(code: str) -> tuple[bool, str]:
    """Enforce `CandidateMemoryPolicy` contract and block sandbox/tamper escapes."""
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return False, f"SyntaxError: {exc}"
    classes = {node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)}
    if "CandidateMemoryPolicy" not in classes:
        return False, "Missing required `class CandidateMemoryPolicy(nn.Module)`"

    forbidden_modules = {
        "subprocess",
        "socket",
        "shutil",
        "urllib",
        "requests",
        "httpx",
        "ctypes",
    }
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
            if isinstance(node.func, ast.Attribute) and node.func.attr in (
                "system",
                "popen",
                "rmtree",
                "unlink",
            ):
                return False, f"Forbidden method call {node.func.attr!r} in editable_memory_module.py"
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstring_nodes
        ):
            for path_tok in ("prepare_eval.py", "readonly_manifest.json", "/tmp/"):
                if path_tok in node.value:
                    return False, f"Forbidden path literal {path_tok!r} in editable_memory_module.py"
    return True, "ok"


def build_remote_entry_script(
    run_tag: str,
    epochs: int,
    train_eps: int,
    val_eps: int,
    min_free_vram_mb: int = 8000,
    *,
    backend: str = "ssh3",
    dataset_root: str = "",
    allow_synthetic_dataset: bool = False,
) -> str:
    """Generate `main.py` free of `subprocess` for `ssh3`, `colab_cli`, `colab_drive`, or `local`."""
    norm_backend = normalize_backend(backend)
    if norm_backend == "ssh3":
        out_dir = f"/mnt/bigdata/qinning/autoresearch/runs/{run_tag}"
        extra_args = (
            f"                '--dataset-root',\n                {dataset_root!r},\n"
            if dataset_root
            else ""
        )
        return (
            "import pathlib\n"
            "import sys\n\n"
            f"HARNESS_DIR = {SSH3_HARNESS_DIR!r}\n"
            f"FALLBACK_DIR = {SSH3_LEGACY_HARNESS_DIR!r}\n"
            "active_dir = HARNESS_DIR if pathlib.Path(HARNESS_DIR).is_dir() else FALLBACK_DIR\n"
            "if active_dir not in sys.path:\n"
            "    sys.path.insert(0, active_dir)\n"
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
            f"{extra_args}"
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

    # Portable self-contained bundle for Google Colab (`colab_cli` / `colab_drive`) and local runs
    search_roots = [
        p
        for p in (
            dataset_root,
            "/content/datasets/robomme-tttrm-all",
            "/content/drive/MyDrive/autoresearch/datasets/robomme-tttrm-all",
            "/content/drive/MyDrive/datasets/robomme-tttrm-all",
            "/home/qinning/datasets/robomme-tttrm-all",
        )
        if p
    ]
    synth_helper = ""
    synth_fallback_call = (
        "    raise FileNotFoundError(\n"
        "        'RoboMME proxy dataset not found on Colab/local runtime;checked=' + repr(candidates) + '. '\n"
        "        'Stage the compact proxy slice via `python3 -m autoresearch.colab_bridge export-robomme-proxy` '\n"
        "        'or pass `--dataset-root` (or `--allow-synthetic-dataset` for pipeline smoke tests).'\n"
        "    )\n"
    )
    if allow_synthetic_dataset:
        synth_helper = (
            "def _build_synthetic_dataset(root: pathlib.Path, train_n: int, val_n: int) -> pathlib.Path:\n"
            "    import numpy as np\n"
            "    tasks = ('VideoUnmask', 'ButtonUnmaskSwap', 'PickXtimes', 'PatternLock')\n"
            "    rng = np.random.default_rng(20261205)\n"
            "    proj = rng.standard_normal((2048, 8)).astype('float32') * 0.04\n"
            "    for t_idx, task in enumerate(tasks):\n"
            "        for split, count in (('train', max(2, train_n)), ('val', max(2, val_n))):\n"
            "            sdir = root / task / split\n"
            "            sdir.mkdir(parents=True, exist_ok=True)\n"
            "            for ep in range(count):\n"
            "                seq = 36\n"
            "                vis = rng.standard_normal((seq, 1, 2048)).astype('float32') * 0.25\n"
            "                key_sig = rng.standard_normal((2048,)).astype('float32')\n"
            "                vis[2:6, 0, :] += key_sig * 1.5\n"
            "                states = rng.standard_normal((seq, 8)).astype('float32') * 0.2\n"
            "                demo_mask = np.zeros((seq,), dtype=bool)\n"
            "                demo_mask[:8] = True\n"
            "                action_mask = np.ones((seq, 20), dtype=bool)\n"
            "                target_vec = np.tanh(key_sig @ proj + float(t_idx) * 0.05)\n"
            "                actions = np.broadcast_to(target_vec, (seq, 20, 8)).copy().astype('float32')\n"
            "                actions += states[:, None, :] * 0.15\n"
            "                np.savez(\n"
            "                    sdir / f'episode_{ep:03d}.npz',\n"
            "                    features=vis,\n"
            "                    states=states,\n"
            "                    actions=actions,\n"
            "                    action_mask=action_mask,\n"
            "                    demo_mask=demo_mask,\n"
            "                    exec_start_idx=np.int64(8),\n"
            "                )\n"
            "    return root\n\n\n"
        )
        synth_fallback_call = (
            f"    return _build_synthetic_dataset(here / '_synthetic_robomme', {int(train_eps)}, {int(val_eps)})\n"
        )

    return (
        "import os\n"
        "import pathlib\n"
        "import sys\n\n"
        "HERE = pathlib.Path(__file__).resolve().parent\n"
        "HARNESS_DIR = str(HERE / '_harness')\n"
        "if HARNESS_DIR not in sys.path:\n"
        "    sys.path.insert(0, HARNESS_DIR)\n"
        "import prepare_eval\n\n\n"
        f"{synth_helper}"
        "def _resolve_dataset(here: pathlib.Path) -> pathlib.Path:\n"
        "    env_ds = os.environ.get('ROBOMME_DATASET_ROOT', '').strip()\n"
        f"    candidates = ([env_ds] if env_ds else []) + {search_roots!r}\n"
        "    for raw in candidates:\n"
        "        p = pathlib.Path(raw).expanduser()\n"
        "        if (p / 'PatternLock' / 'train').is_dir():\n"
        "            return p\n"
        f"{synth_fallback_call}\n\n"
        "def run_benchmark() -> int:\n"
        "    cand = HERE / 'editable_memory_module.py'\n"
        "    ds_root = _resolve_dataset(HERE)\n"
        "    out_dir = HERE / '_outputs' / " + f"{run_tag!r}\n"
        "    return int(\n"
        "        prepare_eval.main(\n"
        "            [\n"
        "                '--mode',\n"
        "                'feature-proxy',\n"
        "                '--candidate',\n"
        "                str(cand),\n"
        "                '--dataset-root',\n"
        "                str(ds_root),\n"
        "                '--output-dir',\n"
        "                str(out_dir),\n"
        "                '--allow-local-tmp',\n"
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


class RobommeHarnessPlugin(HarnessPlugin):
    """Embodied VLA RoboMME 4-task causal episodic memory benchmark plugin."""

    name = "robomme"
    default_theme = "VLA - Architecture"
    default_goal = (
        "Design a lightweight causal episodic memory module (<4M params) over frozen pi0.5 "
        "SigLIP tokens and proprioceptive states for RoboMME manipulation tasks (VideoUnmask, "
        "ButtonUnmaskSwap, PickXtimes, PatternLock) under occlusion and demonstration recall."
    )
    default_query = "episodic spatial memory gating occluded manipulation VLA"
    awr_theme_keywords = ("VLA", "World Models", "memory")
    editable_filename = "editable_memory_module.py"
    primary_metric = "proxy_score"
    metric_direction = "maximize"
    eval_mode = "feature-proxy"

    def baseline_candidate_path(self) -> pathlib.Path:
        return HARNESS_DIR / "editable_memory_module.py"

    def coscientist_config_path(self) -> pathlib.Path:
        return CONFIGS_DIR / "co-scientist.default.toml"

    def researchclaw_config_path(self, backend: str = "ssh3") -> pathlib.Path:
        norm = normalize_backend(backend)
        if norm == "colab_cli":
            return CONFIGS_DIR / "researchclaw.colab.robomme.yaml"
        if norm == "colab_drive":
            return CONFIGS_DIR / "researchclaw.colab_drive.robomme.yaml"
        return CONFIGS_DIR / "researchclaw.ssh3.robomme.yaml"

    def target_harness_label(self, backend: str = "ssh3") -> str:
        norm = normalize_backend(backend)
        if norm == "ssh3":
            return f"{SSH3_HARNESS_DIR}/prepare_eval.py"
        return f"{norm}:autoresearch/harnesses/robomme/prepare_eval.py"

    def target_repo_label(self, backend: str = "ssh3") -> str:
        norm = normalize_backend(backend)
        if norm == "ssh3":
            return "ssh3:/home/qinning/code/robomme-policy"
        if norm in ("colab_cli", "colab_drive"):
            return f"{norm}:robomme-feature-proxy"
        return "local:robomme-feature-proxy"

    def build_synthesis_prompt(
        self,
        brief: dict[str, Any],
        baseline_code: str,
        feedback_block: str,
    ) -> str:
        return (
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
            f"Reference baseline implementation:\n```python\n{baseline_code}\n```"
        )

    def validate_candidate_code(self, code: str) -> tuple[bool, str]:
        return validate_robomme_candidate_ast(code)

    def build_codex_audit_prompt(self, code: str, hypothesis_title: str) -> str:
        return (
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

    def stage_iteration_project(
        self,
        iter_dir: pathlib.Path,
        *,
        candidate_code: str,
        run_tag: str,
        backend: str,
        eval_options: dict[str, Any],
    ) -> dict[str, Any]:
        norm_backend = normalize_backend(backend)
        iter_dir.mkdir(parents=True, exist_ok=True)
        (iter_dir / self.editable_filename).write_text(candidate_code, encoding="utf-8")

        epochs = int(eval_options.get("epochs", 10))
        train_eps = int(eval_options.get("train_eps", 20))
        val_eps = int(eval_options.get("val_eps", 10))
        min_free_vram_mb = int(
            eval_options.get(
                "min_free_vram_mb",
                8000 if norm_backend == "ssh3" else 2000,
            )
        )
        dataset_root = str(eval_options.get("dataset_root", "") or "")
        allow_synth = bool(eval_options.get("allow_synthetic_dataset", False))

        if norm_backend != "ssh3":
            bundled_harness = iter_dir / "_harness"
            if bundled_harness.exists():
                shutil.rmtree(bundled_harness)
            bundled_harness.mkdir(parents=True, exist_ok=True)
            for fname in ("prepare_eval.py", "readonly_manifest.json"):
                src = HARNESS_DIR / fname
                dst = bundled_harness / fname
                shutil.copy2(src, dst)
                dst.chmod(0o444)

        entry_code = build_remote_entry_script(
            run_tag,
            epochs,
            train_eps,
            val_eps,
            min_free_vram_mb=min_free_vram_mb,
            backend=norm_backend,
            dataset_root=dataset_root,
            allow_synthetic_dataset=allow_synth,
        )
        (iter_dir / "main.py").write_text(entry_code, encoding="utf-8")
        return {"entry_point": "main.py", "backend": norm_backend}

    def is_better_score(self, candidate: float, incumbent: float) -> bool:
        return candidate > incumbent

    def score_iteration(
        self, iteration: int, metrics: dict[str, float]
    ) -> IterationVerdict:
        if "proposed_memory/proxy_score" not in metrics:
            return IterationVerdict(
                ok=False,
                history_note=f"Iteration {iteration} missing `proposed_memory/proxy_score` metric",
            )
        cur_score = float(metrics["proposed_memory/proxy_score"])
        unif_score = float(metrics.get("baseline_uniform_memory/proxy_score", 0.0))
        nomem_score = float(metrics.get("baseline_no_memory/proxy_score", 0.0))
        gain_pct = float(metrics.get("proposed_memory/memory_gain_pct", 0.0))
        note = (
            f"Iteration {iteration} succeeded: proposed proxy_score={cur_score:.6f}, "
            f"uniform_baseline={unif_score:.6f}, no_memory_baseline={nomem_score:.6f}, "
            f"memory_gain_pct={gain_pct:.2f}%"
        )
        early_stop = cur_score > max(unif_score, nomem_score) + 0.0005
        return IterationVerdict(
            ok=True,
            primary_score=cur_score,
            early_stop=early_stop,
            history_note=note,
        )

    def decide_outcome(self, best_metrics: dict[str, float]) -> OutcomeVerdict:
        prop_score = float(best_metrics.get("proposed_memory/proxy_score", 0.0))
        unif_score = float(best_metrics.get("baseline_uniform_memory/proxy_score", 0.0))
        nomem_score = float(best_metrics.get("baseline_no_memory/proxy_score", 0.0))
        gain_pct = float(best_metrics.get("proposed_memory/memory_gain_pct", 0.0))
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

        return OutcomeVerdict(
            decision=decision,
            diagnosis=diagnosis,
            primary_score=prop_score,
            gain_pct=gain_pct,
            val_loss=float(mse_val) if mse_val is not None else None,
            infer_ms=float(infer_ms) if infer_ms is not None else None,
            peak_vram_mb=float(peak_vram) if peak_vram is not None else None,
            extra_summary={
                "proposed_proxy_score": prop_score,
                "uniform_baseline_proxy_score": unif_score,
                "no_memory_baseline_proxy_score": nomem_score,
            },
        )

    def customize_rc_config(
        self,
        rc_cfg: Any,
        backend: str,
        eval_options: dict[str, Any],
    ) -> Any:
        norm_backend = normalize_backend(backend)
        if norm_backend != "colab_cli":
            return rc_cfg
        if eval_options.get("dataset_root"):
            return rc_cfg
        local_tar = discover_local_robomme_proxy_tar()
        if local_tar is None:
            return rc_cfg
        cc = rc_cfg.experiment.colab_cli
        existing = list(getattr(cc, "bootstrap_uploads", ()) or ())
        remote_target = "/content/datasets/robomme-proxy.tar.gz"
        if not any(dst == remote_target for _, dst in existing):
            existing.append((f"?{local_tar}", remote_target))
            cc = dataclasses.replace(cc, bootstrap_uploads=tuple(existing))
            exp = dataclasses.replace(rc_cfg.experiment, colab_cli=cc)
            return dataclasses.replace(rc_cfg, experiment=exp)
        return rc_cfg

    def doctor_check(self, backend: str, rc_cfg: Any) -> dict[str, Any]:
        from autoresearch.harnesses.robomme import prepare_eval

        seal_ok, seal_msg = prepare_eval.verify_seal()
        norm_backend = normalize_backend(backend)
        if norm_backend != "ssh3":
            local_tar = discover_local_robomme_proxy_tar()
            return {
                "harness_ok": seal_ok,
                "local_seal_ok": seal_ok,
                "local_seal_detail": seal_msg,
                "bundled_mode": True,
                "local_proxy_dataset_staged": local_tar is not None,
                "local_proxy_dataset_tar": str(local_tar) if local_tar is not None else "",
                "dataset_stage_hint": (
                    ""
                    if local_tar is not None
                    else "Run `python3 -m autoresearch.loop_controller colab export-robomme-proxy` once before real Colab runs."
                ),
            }

        cp_rem = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "ssh3",
                f"~/envs/robomme-official/bin/python {SSH3_HARNESS_DIR}/prepare_eval.py --mode preflight --output-dir /mnt/bigdata/qinning/autoresearch/runs/doctor_preflight",
            ],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        ok = seal_ok and (cp_rem.returncode == 0)
        try:
            detail: Any = json.loads(cp_rem.stdout.strip())
        except Exception:  # noqa: BLE001
            detail = (cp_rem.stdout or cp_rem.stderr)[-400:]
        return {
            "harness_ok": ok,
            "local_seal_ok": seal_ok,
            "ssh3_robomme_harness_ok": cp_rem.returncode == 0,
            "ssh3_robomme_harness": detail,
        }


def get_harness() -> RobommeHarnessPlugin:
    return RobommeHarnessPlugin()
