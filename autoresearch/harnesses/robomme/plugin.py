"""RoboMME Embodied VLA causal episodic memory plugin for `autoresearch`."""

from __future__ import annotations

import ast
import dataclasses
import json
import os
import pathlib
import shlex
import shutil
import subprocess
import tarfile
import uuid
from typing import Any

from autoresearch.colab_bridge import (
    discover_local_google_drives,
    ensure_rc_importable,
    resolve_drive_dataset_dest,
    resolve_drive_mount_root,
)
from autoresearch.harnesses import normalize_backend
from autoresearch.harnesses.base import HarnessPlugin, IterationVerdict, OutcomeVerdict

HARNESS_DIR = pathlib.Path(__file__).resolve().parent
ROOT = HARNESS_DIR.parents[2]
CONFIGS_DIR = ROOT / "autoresearch" / "configs"
DEFAULT_LOCAL_EXTRACTED_DIR = ROOT / "tmp" / "datasets" / "robomme-tttrm-all"
REMOTE_STAGED_MARKER = "/content/datasets/.robomme-proxy.staged"

SSH3_HARNESS_DIR = "/mnt/bigdata/qinning/autoresearch/harnesses/robomme"
SSH3_LEGACY_HARNESS_DIR = "/mnt/bigdata/qinning/autoresearch/robomme_harness"


def discover_local_robomme_proxy_tar(
    *,
    home: pathlib.Path | None = None,
    account_hint: str = "",
    drive_root: str | pathlib.Path | None = None,
) -> pathlib.Path | None:
    """Locate a locally staged RoboMME proxy `.tar.gz` across env override, Google Drive, or `tmp/`."""
    env_tar = os.environ.get("ROBOMME_PROXY_TAR_GZ", "").strip()
    if env_tar:
        ep = pathlib.Path(env_tar).expanduser()
        if ep.is_file():
            return ep.resolve()

    candidates: list[pathlib.Path] = []
    raw_drive = str(drive_root or "").strip()
    explicit_drive = bool(raw_drive and raw_drive.lower() != "auto")
    strict_hint = bool((account_hint or "").strip())
    if explicit_drive:
        mount = resolve_drive_mount_root(
            drive_root, home=home, account_hint=account_hint
        )
        if mount is not None and mount.is_dir():
            candidates.extend(
                [
                    mount / "autoresearch" / "datasets" / "robomme-proxy.tar.gz",
                    mount / "datasets" / "robomme-proxy.tar.gz",
                ]
            )
    else:
        candidates.extend(
            drive / "autoresearch" / "datasets" / "robomme-proxy.tar.gz"
            for drive in discover_local_google_drives(
                home=home, account_hint=account_hint, strict_hint=strict_hint
            )
        )
    if not strict_hint and not explicit_drive:
        candidates.append(ROOT / "tmp" / "robomme-proxy.tar.gz")
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def ensure_local_robomme_proxy_unpacked(
    *,
    home: pathlib.Path | None = None,
    account_hint: str = "",
    drive_root: str | pathlib.Path | None = None,
    target_dir: pathlib.Path | None = None,
) -> pathlib.Path | None:
    """Unpack locally staged `robomme-proxy.tar.gz` into `tmp/datasets/robomme-tttrm-all` when needed."""
    dest_dir = (target_dir or DEFAULT_LOCAL_EXTRACTED_DIR).expanduser().resolve()
    local_tar = discover_local_robomme_proxy_tar(
        home=home,
        account_hint=account_hint,
        drive_root=drive_root,
    )
    if local_tar is None:
        return dest_dir if (dest_dir / "PatternLock" / "train").is_dir() else None

    fsize = local_tar.stat().st_size
    marker = dest_dir / ".robomme-proxy.staged"
    if (
        (dest_dir / "PatternLock" / "train").is_dir()
        and marker.is_file()
        and marker.read_text(encoding="utf-8", errors="ignore").strip() == str(fsize)
    ):
        return dest_dir

    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(local_tar, "r:gz") as tf:
        for member in tf.getmembers():
            member_target = (dest_dir / member.name).resolve()
            member_target.relative_to(dest_dir)
        try:
            tf.extractall(dest_dir, filter="data")
        except TypeError:  # pragma: no cover - Python < 3.12
            tf.extractall(dest_dir)
    marker.write_text(f"{fsize}\n", encoding="utf-8")
    return dest_dir


def export_robomme_proxy_slice(
    *,
    dest_tar_gz: pathlib.Path,
    ssh_host: str = "ssh3",
    remote_dataset_root: str = "/home/qinning/datasets/robomme-tttrm-all",
    remote_tmp_dir: str = "/mnt/bigdata/qinning/autoresearch/tmp",
    tasks: tuple[str, ...] = ("VideoUnmask", "ButtonUnmaskSwap", "PickXtimes", "PatternLock"),
    train_eps: int = 24,
    val_eps: int = 12,
    feature_dtype: str = "float16",
) -> dict[str, Any]:
    """Export a compact pooled SigLIP feature-proxy tarball from `ssh3` (CPU-only, `/mnt/bigdata` staging)."""
    if feature_dtype not in ("float16", "float32"):
        raise ValueError(
            f"Unsupported feature_dtype {feature_dtype!r}; expected 'float16' or 'float32'"
        )
    dest_tar_gz = pathlib.Path(dest_tar_gz).expanduser().resolve()
    dest_tar_gz.parent.mkdir(parents=True, exist_ok=True)
    tag = f"robomme_proxy_{uuid.uuid4().hex[:8]}"
    remote_tar = f"{remote_tmp_dir.rstrip('/')}/{tag}.tar.gz"
    remote_tar_q = shlex.quote(remote_tar)

    exporter_py = (
        "import io, json, pathlib, tarfile\n"
        "import numpy as np\n"
        f"ds_root = pathlib.Path({remote_dataset_root!r})\n"
        f"out_tar = pathlib.Path({remote_tar!r})\n"
        f"tasks = {list(tasks)!r}\n"
        f"feat_dtype = {feature_dtype!r}\n"
        f"limits = {{'train': {max(1, int(train_eps))}, 'val': {max(1, int(val_eps))}}}\n"
        "out_tar.parent.mkdir(parents=True, exist_ok=True)\n"
        "exported = 0\n"
        "with tarfile.open(out_tar, 'w:gz', compresslevel=1) as tf:\n"
        "    for task in tasks:\n"
        "        for split, limit in limits.items():\n"
        "            sdir = (ds_root / task / split).resolve()\n"
        "            if not sdir.is_dir():\n"
        "                raise FileNotFoundError(f'missing split dir: {sdir}')\n"
        "            files = sorted(sdir.glob('episode_*.npz'))[:limit]\n"
        "            if not files:\n"
        "                raise FileNotFoundError(f'no episodes in {sdir}')\n"
        "            for fp in files:\n"
        "                with np.load(fp, allow_pickle=False) as d:\n"
        "                    pooled = d['features'].astype('float32').mean(axis=1, keepdims=True).astype(feat_dtype)\n"
        "                    buf = io.BytesIO()\n"
        "                    np.savez(\n"
        "                        buf,\n"
        "                        features=pooled,\n"
        "                        states=d['states'].astype('float32'),\n"
        "                        actions=d['actions'].astype('float32'),\n"
        "                        action_mask=d['action_mask'].astype('bool'),\n"
        "                        demo_mask=d['demo_mask'].astype('bool'),\n"
        "                        exec_start_idx=d['exec_start_idx'],\n"
        "                    )\n"
        "                raw = buf.getvalue()\n"
        "                ti = tarfile.TarInfo(name=f'{task}/{split}/{fp.name}')\n"
        "                ti.size = len(raw)\n"
        "                tf.addfile(ti, io.BytesIO(raw))\n"
        "                exported += 1\n"
        "print(json.dumps({'episodes': exported, 'bytes': out_tar.stat().st_size, 'feature_dtype': feat_dtype}))\n"
    )
    cp_pack = subprocess.run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            ssh_host,
            "~/envs/robomme-official/bin/python -c " + shlex.quote(exporter_py),
        ],
        capture_output=True,
        text=True,
        timeout=1800,
        check=False,
    )
    if cp_pack.returncode != 0:
        subprocess.run(
            ["ssh", "-o", "BatchMode=yes", ssh_host, f"rm -f -- {remote_tar_q}"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        raise RuntimeError(
            f"Remote proxy export on {ssh_host} failed: {(cp_pack.stderr or cp_pack.stdout)[-500:]}"
        )
    tmp_dest = dest_tar_gz.parent / f".{dest_tar_gz.name}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        cp_scp = subprocess.run(
            ["scp", "-q", f"{ssh_host}:{remote_tar}", str(tmp_dest)],
            capture_output=True,
            text=True,
            timeout=1800,
            check=False,
        )
        if cp_scp.returncode != 0:
            raise RuntimeError(f"scp failed: {cp_scp.stderr.strip()}")
        os.replace(tmp_dest, dest_tar_gz)
    except BaseException:
        try:
            tmp_dest.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        subprocess.run(
            ["ssh", "-o", "BatchMode=yes", ssh_host, f"rm -f -- {remote_tar_q}"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    pack_meta = json.loads(cp_pack.stdout.strip().splitlines()[-1])
    return {
        "ok": True,
        "dest_tar_gz": str(dest_tar_gz),
        "size_mb": round(dest_tar_gz.stat().st_size / (1024 * 1024), 2),
        "episodes_exported": pack_meta.get("episodes", 0),
        "feature_dtype": pack_meta.get("feature_dtype", feature_dtype),
        "tasks": list(tasks),
    }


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
    local_extracted = (
        str(DEFAULT_LOCAL_EXTRACTED_DIR) if norm_backend == "local" else ""
    )
    search_roots = [
        p
        for p in (
            dataset_root,
            local_extracted,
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
            "    print('[robomme] WARNING: using synthetic dataset fallback (smoke-test only)', flush=True)\n"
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
        account_hint = str(eval_options.get("account_hint", "") or "")
        raw_dr_opt = eval_options.get("drive_root")
        drive_root = (
            raw_dr_opt
            if (raw_dr_opt is not None and str(raw_dr_opt).strip())
            else (os.environ.get("COLAB_DRIVE_ROOT", "").strip() or None)
        )

        if norm_backend == "local" and not dataset_root:
            unpacked = ensure_local_robomme_proxy_unpacked(
                account_hint=account_hint,
                drive_root=drive_root,
            )
            if unpacked is not None:
                dataset_root = str(unpacked)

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
                "memory_gain_pct": gain_pct,
                "val_action_mse": float(mse_val) if mse_val is not None else None,
            },
        )

    def customize_rc_config(
        self,
        rc_cfg: Any,
        backend: str,
        eval_options: dict[str, Any],
    ) -> Any:
        norm_backend = normalize_backend(backend)
        account_hint = str(eval_options.get("account_hint", "") or "")
        raw_dr_opt = eval_options.get("drive_root")
        drive_root = (
            raw_dr_opt
            if (raw_dr_opt is not None and str(raw_dr_opt).strip())
            else (os.environ.get("COLAB_DRIVE_ROOT", "").strip() or None)
        )
        dataset_root = str(eval_options.get("dataset_root", "") or "")
        opt_home = eval_options.get("home")

        def _attach_opts(cfg_obj: Any) -> Any:
            try:
                object.__setattr__(
                    cfg_obj,
                    "_robomme_eval_options",
                    {
                        "account_hint": account_hint,
                        "drive_root": drive_root,
                        "dataset_root": dataset_root,
                        "home": opt_home,
                    },
                )
            except (AttributeError, TypeError):
                pass
            return cfg_obj

        if norm_backend != "colab_cli":
            return _attach_opts(rc_cfg)
        if dataset_root:
            return _attach_opts(rc_cfg)
        local_tar = discover_local_robomme_proxy_tar(
            home=opt_home,
            account_hint=account_hint,
            drive_root=drive_root,
        )
        if local_tar is None:
            return _attach_opts(rc_cfg)
        cc = rc_cfg.experiment.colab_cli
        existing = list(getattr(cc, "bootstrap_uploads", ()) or ())
        markers = dict(getattr(cc, "bootstrap_upload_markers", ()) or ())
        remote_target = "/content/datasets/robomme-proxy.tar.gz"
        changed = False
        if not any(entry[1] == remote_target for entry in existing if len(entry) >= 2):
            existing.append((f"?{local_tar}", remote_target))
            changed = True
        if markers.get(remote_target) != REMOTE_STAGED_MARKER:
            markers[remote_target] = REMOTE_STAGED_MARKER
            changed = True
        if changed:
            cc = dataclasses.replace(
                cc,
                bootstrap_uploads=tuple(existing),
                bootstrap_upload_markers=tuple(markers.items()),
            )
            exp = dataclasses.replace(rc_cfg.experiment, colab_cli=cc)
            return _attach_opts(dataclasses.replace(rc_cfg, experiment=exp))
        return _attach_opts(rc_cfg)

    def export_dataset_slice(
        self,
        *,
        dest_path: pathlib.Path | None = None,
        drive_root: str | pathlib.Path | None = None,
        account_hint: str = "",
        **kwargs: Any,
    ) -> dict[str, Any]:
        dest = resolve_drive_dataset_dest(
            "robomme-proxy.tar.gz",
            dest=dest_path,
            drive_root=drive_root,
            account_hint=account_hint,
            strict=True,
        )
        return export_robomme_proxy_slice(
            dest_tar_gz=dest,
            ssh_host=str(kwargs.get("ssh_host") or "ssh3"),
            train_eps=int(kwargs.get("train_eps", 24)),
            val_eps=int(kwargs.get("val_eps", 12)),
            feature_dtype=str(kwargs.get("feature_dtype") or "float16"),
        )

    def doctor_check(
        self,
        backend: str,
        rc_cfg: Any,
        *,
        account_hint: str = "",
        drive_root: str | pathlib.Path | None = None,
        home: pathlib.Path | None = None,
    ) -> dict[str, Any]:
        from autoresearch.harnesses.robomme import prepare_eval

        seal_ok, seal_msg = prepare_eval.verify_seal()
        norm_backend = normalize_backend(backend)
        if norm_backend != "ssh3":
            saved_opts = getattr(rc_cfg, "_robomme_eval_options", None) or {}
            eff_home = home if home is not None else saved_opts.get("home")
            cfg_ds_root = str(saved_opts.get("dataset_root", "") or "").strip()
            unpacked_ok = (DEFAULT_LOCAL_EXTRACTED_DIR / "PatternLock" / "train").is_dir() or (
                bool(cfg_ds_root)
                and (pathlib.Path(cfg_ds_root).expanduser() / "PatternLock" / "train").is_dir()
            )
            if norm_backend == "colab_drive":
                cd_cfg = getattr(getattr(rc_cfg, "experiment", None), "colab_drive", None)
                dr_val = getattr(cd_cfg, "drive_root", "") or ""
                mount = (
                    resolve_drive_mount_root(dr_val, home=eff_home)
                    if dr_val
                    else None
                )
                drive_tar: pathlib.Path | None = None
                drive_unpacked = False
                if mount is not None and mount.is_dir():
                    for rel_tar in (
                        pathlib.Path("autoresearch/datasets/robomme-proxy.tar.gz"),
                        pathlib.Path("datasets/robomme-proxy.tar.gz"),
                    ):
                        cand_t = mount / rel_tar
                        if cand_t.is_file():
                            drive_tar = cand_t.resolve()
                            break
                    for rel_ds in (
                        pathlib.Path("autoresearch/datasets/robomme-tttrm-all/PatternLock/train"),
                        pathlib.Path("datasets/robomme-tttrm-all/PatternLock/train"),
                    ):
                        if (mount / rel_ds).is_dir():
                            drive_unpacked = True
                            break
                staged_ok = (drive_tar is not None) or drive_unpacked
                local_tar = drive_tar
            elif norm_backend == "colab_cli":
                cc_cfg = getattr(getattr(rc_cfg, "experiment", None), "colab_cli", None)
                boot_uploads = getattr(cc_cfg, "bootstrap_uploads", ()) or ()
                configured_tar: pathlib.Path | None = None
                for entry in boot_uploads:
                    if len(entry) >= 2 and entry[1] == "/content/datasets/robomme-proxy.tar.gz":
                        raw_s = str(entry[0]).lstrip("?").strip()
                        p_s = pathlib.Path(raw_s).expanduser()
                        if p_s.is_file():
                            configured_tar = p_s.resolve()
                            break
                local_tar = configured_tar
                # On `colab_cli`, `cfg_ds_root` refers to a remote path inside the Colab VM
                # (e.g. `/content/datasets/...`), never a local Mac directory.
                staged_ok = local_tar is not None or bool(cfg_ds_root)
                unpacked_ok = False
            else:
                cd_cfg = getattr(getattr(rc_cfg, "experiment", None), "colab_drive", None)
                eff_hint = (
                    account_hint or str(saved_opts.get("account_hint", "") or "")
                ).strip()
                raw_saved_dr = saved_opts.get("drive_root")
                raw_cd_dr = getattr(cd_cfg, "drive_root", "") or ""
                eff_drive: str | pathlib.Path | None
                if drive_root is not None and str(drive_root).strip():
                    eff_drive = drive_root
                elif raw_saved_dr is not None and str(raw_saved_dr).strip():
                    eff_drive = raw_saved_dr
                elif raw_cd_dr.strip() and raw_cd_dr.strip().lower() != "auto":
                    eff_drive = raw_cd_dr.strip()
                else:
                    eff_drive = os.environ.get("COLAB_DRIVE_ROOT", "").strip() or None
                local_tar = discover_local_robomme_proxy_tar(
                    home=eff_home,
                    account_hint=eff_hint,
                    drive_root=eff_drive,
                )
                explicit_ds_ok = (
                    bool(cfg_ds_root)
                    and (pathlib.Path(cfg_ds_root).expanduser() / "PatternLock" / "train").is_dir()
                )
                explicit_eff_drive = bool(
                    eff_drive is not None
                    and str(eff_drive).strip()
                    and str(eff_drive).strip().lower() != "auto"
                )
                if eff_hint or explicit_eff_drive:
                    mount = resolve_drive_mount_root(
                        eff_drive, home=eff_home, account_hint=eff_hint
                    )
                    mount_unpacked = False
                    if mount is not None and mount.is_dir():
                        for rel_ds in (
                            pathlib.Path("autoresearch/datasets/robomme-tttrm-all/PatternLock/train"),
                            pathlib.Path("datasets/robomme-tttrm-all/PatternLock/train"),
                        ):
                            if (mount / rel_ds).is_dir():
                                mount_unpacked = True
                                break
                    staged_ok = (local_tar is not None) or explicit_ds_ok or mount_unpacked
                else:
                    staged_ok = (local_tar is not None) or unpacked_ok
            return {
                "harness_ok": seal_ok,
                "local_seal_ok": seal_ok,
                "local_seal_detail": seal_msg,
                "bundled_mode": True,
                "local_proxy_dataset_staged": staged_ok,
                "local_proxy_dataset_tar": str(local_tar) if local_tar is not None else "",
                "local_proxy_dataset_unpacked": unpacked_ok,
                "dataset_stage_hint": (
                    ""
                    if staged_ok
                    else "Run `python3 -m autoresearch.loop_controller colab export-robomme-proxy` once before real Colab runs."
                ),
            }

        ssh_cfg = getattr(getattr(rc_cfg, "experiment", None), "ssh_remote", None)
        if ssh_cfg is not None and getattr(ssh_cfg, "host", ""):
            ensure_rc_importable()
            from researchclaw.experiment.ssh_sandbox import _build_ssh_base

            ssh_cmd = _build_ssh_base(ssh_cfg)
            raw_py = (
                getattr(ssh_cfg, "remote_python", "")
                or "/home/qinning/envs/robomme-official/bin/python"
            ).strip()
        else:
            ssh_cmd = ["ssh", "-o", "BatchMode=yes", "ssh3"]
            raw_py = "/home/qinning/envs/robomme-official/bin/python"

        py_expr = (
            f"$HOME/{shlex.quote(raw_py[2:])}"
            if raw_py.startswith("~/")
            else shlex.quote(raw_py)
        )
        remote_cmd = (
            f"{py_expr} {shlex.quote(f'{SSH3_HARNESS_DIR}/prepare_eval.py')} "
            "--mode preflight "
            f"--output-dir {shlex.quote('/mnt/bigdata/qinning/autoresearch/runs/doctor_preflight')}"
        )
        cp_rem = subprocess.run(
            [*ssh_cmd, remote_cmd],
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
