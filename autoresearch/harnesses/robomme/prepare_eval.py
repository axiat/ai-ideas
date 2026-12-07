#!/usr/bin/env python3
"""Read-only evaluation harness for RoboMME VLA memory autoresearch on `ssh3`.

Enforces four invariants:
1. Read-only SHA-256 anti-tamper seal over `prepare_eval.py` and dataset split config.
2. Storage guard: outputs, checkpoints, logs, and caches go to `/mnt/bigdata/qinning/autoresearch`
   so root `/` (94% full on `ssh3`) is never polluted.
3. Environment & VRAM guard: sets `HF_ENDPOINT=https://hf-mirror.com` and
   `XLA_PYTHON_CLIENT_PREALLOCATE=false`, checks `nvidia-smi` free VRAM before GPU allocation,
   and runs an offscreen Vulkan camera variance preflight for closed-loop simulation.
4. Multi-seed 3-condition evaluation (`baseline_no_memory`, `baseline_uniform_memory`,
   `proposed_memory`) emitting AutoResearchClaw-compatible `SUMMARY` and `condition=...` lines.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import datetime as dt
import functools
import hashlib
import importlib.util
import json
import math
import os
import pathlib
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any, TypeVar

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("XLA_PYTHON_CLIENT_PREALLOCATE", "false")

HARNESS_DIR = pathlib.Path(__file__).resolve().parent
SEAL_FILE = HARNESS_DIR / "readonly_manifest.json"
DEFAULT_BIGDATA_ROOT = pathlib.Path("/mnt/bigdata/qinning/autoresearch")
DEFAULT_DATASET_ROOT = pathlib.Path("/home/qinning/datasets/robomme-tttrm-all")
DEFAULT_PROXY_TASKS = ("VideoUnmask", "ButtonUnmaskSwap", "PickXtimes", "PatternLock")
DEFAULT_SEEDS = (7, 42)
MAX_CANDIDATE_PARAMS = 4_000_000
CAUSALITY_ATOL = 1e-5
MAX_CPU_FW_BW_MS = 600.0

_F = TypeVar("_F", bound=Callable[..., Any])


_SIGTERM_SCOPE_DEPTH = 0


@contextlib.contextmanager
def _scoped_sigterm_exit() -> Iterator[None]:
    """Convert SIGTERM to SystemExit(143) on the main thread so `finally:` cleanup runs."""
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
        # SIGTERM cannot abort serve_policy.py process-group teardown mid-flight.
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


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: pathlib.Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _canonical_split_spec() -> dict[str, Any]:
    return {
        "proxy_tasks": list(DEFAULT_PROXY_TASKS),
        "train_glob": "train/episode_*.npz",
        "val_glob": "val/episode_*.npz",
        "seeds": list(DEFAULT_SEEDS),
        "action_horizon": 20,
        "action_dim": 8,
    }


def write_seal(manifest_path: pathlib.Path = SEAL_FILE) -> dict[str, Any]:
    this_file = pathlib.Path(__file__).resolve()
    spec_json = json.dumps(_canonical_split_spec(), sort_keys=True).encode("utf-8")
    payload = {
        "schema_version": "robomme-readonly-seal-v1",
        "prepare_eval_sha256": _sha256_file(this_file),
        "split_spec_sha256": _sha256_bytes(spec_json),
        "split_spec": _canonical_split_spec(),
    }
    manifest_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return payload


def verify_seal(manifest_path: pathlib.Path = SEAL_FILE) -> tuple[bool, str]:
    this_file = pathlib.Path(__file__).resolve()
    if not manifest_path.is_file():
        return False, f"missing readonly seal: {manifest_path}"
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"corrupt readonly seal: {exc}"
    actual_self = _sha256_file(this_file)
    if data.get("prepare_eval_sha256") != actual_self:
        return False, (
            f"TAMPER_DETECTED: prepare_eval.py sha256={actual_self} "
            f"!= sealed {data.get('prepare_eval_sha256')}"
        )
    spec_json = json.dumps(_canonical_split_spec(), sort_keys=True).encode("utf-8")
    actual_spec = _sha256_bytes(spec_json)
    if data.get("split_spec_sha256") != actual_spec:
        return False, "TAMPER_DETECTED: split specification modified"
    return True, "readonly seal verified"


def query_gpu_free_mb() -> tuple[int, int, str]:
    """Return (free_mb, total_mb, gpu_name) for the first CUDA-visible GPU, or (0, 0, 'none')."""
    cvd_raw = os.environ.get("CUDA_VISIBLE_DEVICES")
    cmd = ["nvidia-smi"]
    if cvd_raw is not None:
        cvd_tokens = [tok.strip() for tok in cvd_raw.split(",") if tok.strip()]
        if not cvd_tokens or cvd_tokens[0].lower() in ("-1", "nodevfiles", "none"):
            return 0, 0, "none"
        cmd.append(f"--id={cvd_tokens[0]}")
    cmd.extend(
        [
            "--query-gpu=memory.free,memory.total,name",
            "--format=csv,noheader,nounits",
        ]
    )
    try:
        cp = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if cp.returncode != 0 or not cp.stdout.strip():
            return 0, 0, "none"
        first = cp.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in first.split(",")]
        return int(parts[0]), int(parts[1]), parts[2]
    except Exception:
        return 0, 0, "none"


def enforce_output_storage_guard(output_dir: pathlib.Path, *, allow_local_tmp: bool) -> pathlib.Path:
    resolved = output_dir.expanduser().resolve()
    if not allow_local_tmp and pathlib.Path("/mnt/bigdata").is_dir():
        try:
            resolved.relative_to(pathlib.Path("/mnt/bigdata").resolve())
        except ValueError as exc:
            raise RuntimeError(
                f"Storage guard blocked output_dir={resolved}: on ssh3 all outputs must "
                "reside under /mnt/bigdata to protect the 94%-full root partition."
            ) from exc
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def check_offscreen_render_variance() -> tuple[bool, float, str]:
    """Verify ManiSkill3 / RoboMME headless Vulkan rendering produces non-blank frames."""
    robomme_py = pathlib.Path("/home/qinning/envs/robomme-official/bin/python")
    if not robomme_py.is_file():
        return False, 0.0, f"missing robomme-official python: {robomme_py}"
    probe_code = (
        "import json, numpy as np\n"
        "from robomme.env_record_wrapper import BenchmarkEnvBuilder\n"
        "b = BenchmarkEnvBuilder(env_id='PatternLock', dataset='test', action_space='joint_angle', max_steps=10)\n"
        "env = b.make_env_for_episode(0)\n"
        "obs, info = env.reset()\n"
        "frame = np.asarray(obs['front_rgb_list'][-1], dtype=np.float32)\n"
        "std = float(frame.std())\n"
        "env.close()\n"
        "print(json.dumps({'frame_std': std, 'shape': list(frame.shape)}))\n"
    )
    cp = subprocess.run(
        [str(robomme_py), "-c", probe_code],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    if cp.returncode != 0:
        return False, 0.0, (cp.stderr or cp.stdout)[-400:]
    for line in reversed(cp.stdout.strip().splitlines()):
        if line.strip().startswith("{"):
            payload = json.loads(line)
            std = float(payload.get("frame_std", 0.0))
            return std > 1.0, std, f"shape={payload.get('shape')} std={std:.3f}"
    return False, 0.0, "no JSON output from render probe"


def _load_candidate_module(module_path: pathlib.Path):
    spec = importlib.util.spec_from_file_location("candidate_memory_mod", str(module_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load candidate module from {module_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    cls = getattr(mod, "CandidateMemoryPolicy", None)
    if cls is None:
        raise RuntimeError(f"{module_path} must define class CandidateMemoryPolicy(nn.Module)")
    return cls


def _load_proxy_episodes(
    dataset_root: pathlib.Path,
    tasks: tuple[str, ...],
    split: str,
    max_episodes_per_task: int,
) -> list[dict[str, Any]]:
    import numpy as np

    episodes: list[dict[str, Any]] = []
    for task_idx, task in enumerate(tasks):
        split_dir = dataset_root / task / split
        if not split_dir.is_dir():
            raise FileNotFoundError(f"missing dataset split dir: {split_dir}")
        files = sorted(split_dir.glob("episode_*.npz"))[:max_episodes_per_task]
        if not files:
            raise FileNotFoundError(f"no episodes in {split_dir}")
        for fp in files:
            with np.load(fp, allow_pickle=False) as d:
                # Average 16 spatial SigLIP tokens -> (T, 2048) compact visual representation
                feats = d["features"].astype("float32").mean(axis=1)
                states = d["states"].astype("float32")
                actions = d["actions"].astype("float32")
                action_mask = d["action_mask"].astype("bool")
                demo_mask = d["demo_mask"].astype("bool")
                exec_start = int(d["exec_start_idx"])
            exec_mask = (~demo_mask).copy()
            if exec_start > 0:
                exec_mask[:exec_start] = False
            episodes.append(
                {
                    "task": task,
                    "task_idx": task_idx,
                    "pooled_vis": feats,
                    "states": states,
                    "actions": actions,
                    "action_mask": action_mask,
                    "demo_mask": demo_mask,
                    "exec_mask": exec_mask,
                }
            )
    return episodes


def verify_candidate_invariants(
    cls_fn: Any,
    *,
    max_params: int = MAX_CANDIDATE_PARAMS,
    atol: float = CAUSALITY_ATOL,
) -> dict[str, Any]:
    """Mechanically enforce parameter cap, shape, finiteness, and strict prefix causality."""
    import torch

    with torch.random.fork_rng(devices=[]):
        return _verify_candidate_invariants_impl(
            cls_fn,
            max_params=max_params,
            atol=atol,
        )


def _verify_candidate_invariants_impl(
    cls_fn: Any,
    *,
    max_params: int = MAX_CANDIDATE_PARAMS,
    atol: float = CAUSALITY_ATOL,
) -> dict[str, Any]:
    import torch

    torch.default_generator.manual_seed(0)
    net = cls_fn().eval()
    total_params = sum(int(p.numel()) for p in net.parameters())
    if total_params <= 0 or total_params > max_params:
        raise RuntimeError(
            f"PARAM_BUDGET_VIOLATION: CandidateMemoryPolicy has {total_params} parameters "
            f"(allowed range 1..{max_params})"
        )

    bsz, seq_len = 2, 16

    # Zero-VRAM device-placement check on PyTorch `meta` device:
    # Instantiating on CPU then calling `.to("meta")` mirrors `cls_fn().to(device)` in
    # `run_feature_proxy`, while `StrictMetaDeviceMode` intercepts every ATen dispatch
    # so CPU index tensors in `gather`/`index_select`/advanced indexing (which raw
    # `meta` kernels ignore), missing `device=pooled_vis.device` factory calls,
    # unregistered tensor attributes in `__init__`, and hardcoded `.cuda()` calls
    # are all caught with zero GPU memory allocation.
    from torch.utils._python_dispatch import TorchDispatchMode
    from torch.utils._pytree import tree_flatten

    class _StrictMetaDeviceMode(TorchDispatchMode):
        def __torch_dispatch__(
            self,
            func: Any,
            types: Any,
            args: tuple[Any, ...] = (),
            kwargs: dict[str, Any] | None = None,
        ) -> Any:
            kw = kwargs or {}
            flat_args, _ = tree_flatten((args, kw))
            tensors = [a for a in flat_args if isinstance(a, torch.Tensor)]
            devices = {t.device.type for t in tensors}
            req_dev = kw.get("device")
            is_cuda_kw = (
                (isinstance(req_dev, str) and req_dev.startswith("cuda"))
                or (isinstance(req_dev, torch.device) and req_dev.type == "cuda")
            )
            if "cuda" in devices or is_cuda_kw:
                raise RuntimeError(
                    f"hardcoded CUDA device in {func}; derive device from pooled_vis.device"
                )
            if "meta" in devices and len(devices) > 1:
                non_meta = [
                    f"{t.device!s}{tuple(t.shape)}" for t in tensors if t.device.type != "meta"
                ]
                raise RuntimeError(
                    f"mixed devices in {func}: meta combined with {non_meta}"
                )
            return func(*args, **kw)

    try:
        net_meta = cls_fn().to("meta")
        net_meta.train()
        with _StrictMetaDeviceMode():
            for meta_len in (1, seq_len):
                vis_meta = torch.empty((bsz, meta_len, 2048), dtype=torch.float32, device="meta")
                st_meta = torch.empty((bsz, meta_len, 8), dtype=torch.float32, device="meta")
                dm_meta = torch.empty((bsz, meta_len), dtype=torch.bool, device="meta")
                out_meta = net_meta(vis_meta, st_meta, dm_meta)
                if out_meta.device.type != "meta":
                    raise RuntimeError(
                        f"expected output on 'meta' device, got {out_meta.device!s}"
                    )
                if tuple(out_meta.shape) != (bsz, meta_len, 20, 8):
                    raise RuntimeError(
                        f"meta T={meta_len} output shape {tuple(out_meta.shape)} != {(bsz, meta_len, 20, 8)}"
                    )
                if out_meta.requires_grad:
                    out_meta.mean().backward()
                net_meta.zero_grad(set_to_none=True)
    except Exception as exc:
        err_text = str(exc)
        err_lower = err_text.lower()
        if any(
            tok in err_lower
            for tok in (
                "tensor.item()",
                "_local_scalar_dense",
                "nonzero",
                "data-dependent",
                "cannot copy out of meta tensor",
            )
        ):
            raise RuntimeError(
                f"DATA_DEPENDENT_CONTROL_FLOW_VIOLATION: meta-device verification failed ({exc}); "
                "avoid Python branching on tensor values (`if demo_mask.any():`, `.item()`, `torch.nonzero`) "
                "inside forward() and use branchless tensor ops (`torch.where`) instead"
            ) from exc
        raise RuntimeError(
            f"DEVICE_PLACEMENT_VIOLATION: meta-device forward/backward failed ({exc}); "
            "pass device=pooled_vis.device to all tensors (including index tensors) created in forward() "
            "and register fixed constant tensors in __init__ via self.register_buffer(...)"
        ) from exc

    vis = torch.randn(bsz, seq_len, 2048, dtype=torch.float32)
    states = torch.randn(bsz, seq_len, 8, dtype=torch.float32)
    demo_mask = torch.zeros(bsz, seq_len, dtype=torch.bool)
    demo_mask[:, :5] = True

    def _clone_state_value(val: Any) -> Any:
        if isinstance(val, torch.Tensor):
            return val.detach().clone()
        if isinstance(val, dict):
            return {k: _clone_state_value(v) for k, v in val.items()}
        if isinstance(val, list):
            return [_clone_state_value(v) for v in val]
        if isinstance(val, tuple):
            return tuple(_clone_state_value(v) for v in val)
        return copy.deepcopy(val)

    def _clone_state_dict(sd: dict[str, Any]) -> dict[str, Any]:
        return {k: _clone_state_value(v) for k, v in sd.items()}

    def _check_causality(
        model: Any,
        *,
        stage_label: str,
        check_train_mode: bool = True,
    ) -> tuple[float, float]:
        max_p = 0.0
        max_t = 0.0
        pert_inputs: list[tuple[int, Any, Any, Any]] = []
        with torch.random.fork_rng(devices=[]):
            for t_cut in (1, 5, 11):
                torch.default_generator.manual_seed(100 + t_cut)
                vis_p = vis.clone()
                st_p = states.clone()
                dm_p = demo_mask.clone()
                vis_p[:, t_cut:] = torch.randn_like(vis_p[:, t_cut:]) * 50.0 + 25.0
                st_p[:, t_cut:] = torch.randn_like(st_p[:, t_cut:]) * 50.0 - 25.0
                dm_p[:, t_cut:] = ~dm_p[:, t_cut:]
                pert_inputs.append((t_cut, vis_p, st_p, dm_p))

        model.eval()
        with torch.no_grad():
            out_single = model(vis[:, :1], states[:, :1], demo_mask[:, :1])
            if tuple(out_single.shape) != (bsz, 1, 20, 8):
                raise RuntimeError(
                    f"SHAPE_VIOLATION ({stage_label}): T=1 output shape {tuple(out_single.shape)} != {(bsz, 1, 20, 8)}"
                )
            if not bool(torch.isfinite(out_single).all().item()):
                raise RuntimeError(
                    f"NON_FINITE_OUTPUT ({stage_label}): CandidateMemoryPolicy emitted NaN/Inf on T=1"
                )

            out_full = model(vis, states, demo_mask)
            if tuple(out_full.shape) != (bsz, seq_len, 20, 8):
                raise RuntimeError(
                    f"SHAPE_VIOLATION ({stage_label}): output shape {tuple(out_full.shape)} != {(bsz, seq_len, 20, 8)}"
                )
            if not bool(torch.isfinite(out_full).all().item()):
                raise RuntimeError(
                    f"NON_FINITE_OUTPUT ({stage_label}): CandidateMemoryPolicy emitted NaN/Inf"
                )

            for t_cut, vis_p, st_p, dm_p in pert_inputs:
                out_pert = model(vis_p, st_p, dm_p)
                pert_diff = float((out_full[:, :t_cut] - out_pert[:, :t_cut]).abs().max().item())
                if not math.isfinite(pert_diff) or pert_diff > atol:
                    raise RuntimeError(
                        f"CAUSAL_LEAKAGE_DETECTED ({stage_label}, eval): step < {t_cut} output changed by "
                        f"{pert_diff:.3e} (> {atol:.1e}) when future frames >= {t_cut} were modified"
                    )
                max_p = max(max_p, pert_diff)

                out_trunc = model(vis[:, :t_cut], states[:, :t_cut], demo_mask[:, :t_cut])
                trunc_diff = float((out_full[:, :t_cut] - out_trunc).abs().max().item())
                if not math.isfinite(trunc_diff) or trunc_diff > atol:
                    raise RuntimeError(
                        f"STREAMING_PREFIX_MISMATCH ({stage_label}, eval): step < {t_cut} full-sequence output differs "
                        f"from truncated prefix call by {trunc_diff:.3e} (> {atol:.1e})"
                    )
                max_t = max(max_t, trunc_diff)

        if check_train_mode:
            # Verify strict prefix causality in `.train()` mode with identical RNG seed and
            # restored state_dict snapshot so Dropout masks align identically while BatchNorm1d /
            # InstanceNorm1d / train-only future-peeking ops are caught immediately.
            snap = _clone_state_dict(model.state_dict())
            model.train()
            try:
                with torch.random.fork_rng(devices=[]), torch.no_grad():
                    torch.default_generator.manual_seed(12345)
                    out_full_tr = model(vis, states, demo_mask)
                    if not bool(torch.isfinite(out_full_tr).all().item()):
                        raise RuntimeError(
                            f"NON_FINITE_OUTPUT ({stage_label}, train): CandidateMemoryPolicy emitted NaN/Inf"
                        )
                    for t_cut, vis_p, st_p, dm_p in pert_inputs:
                        model.load_state_dict(_clone_state_dict(snap))
                        model.train()
                        torch.default_generator.manual_seed(12345)
                        out_pert_tr = model(vis_p, st_p, dm_p)
                        pert_tr_diff = float(
                            (out_full_tr[:, :t_cut] - out_pert_tr[:, :t_cut]).abs().max().item()
                        )
                        if not math.isfinite(pert_tr_diff) or pert_tr_diff > atol:
                            raise RuntimeError(
                                f"CAUSAL_LEAKAGE_DETECTED ({stage_label}, train): step < {t_cut} output changed by "
                                f"{pert_tr_diff:.3e} (> {atol:.1e}) when future frames >= {t_cut} were modified"
                            )
                        max_p = max(max_p, pert_tr_diff)
            finally:
                model.load_state_dict(_clone_state_dict(snap))
                model.eval()
        return max_p, max_t

    max_pert_diff, max_trunc_diff = _check_causality(net, stage_label="init")

    # Post-step + zero-weight nudge causality check: catches zero-initialized
    # non-causal gates/projections/slices (`ZeroInitLeaky`) and BatchNorm/train-mode
    # leakage after parameter updates without corrupting valid non-zero constrained
    # parameters (e.g. small positive temperatures/scales) or frozen parameters.
    with torch.random.fork_rng(devices=[]):
        torch.default_generator.manual_seed(7)
        net_probe = cls_fn()
        trainable_params = [p for p in net_probe.parameters() if p.requires_grad]
        with torch.no_grad():
            for param in trainable_params:
                if param.is_floating_point():
                    zero_mask = param.abs() < 1e-8
                    if bool(zero_mask.any().item()):
                        param[zero_mask] = torch.randn_like(param)[zero_mask] * 0.02
        net_probe.train()
        if trainable_params:
            probe_opt = torch.optim.AdamW(trainable_params, lr=1e-2)
            probe_target = torch.randn(bsz, seq_len, 20, 8, dtype=torch.float32)
            for _step in range(2):
                probe_opt.zero_grad(set_to_none=True)
                probe_out = net_probe(vis, states, demo_mask)
                probe_loss = torch.nn.functional.mse_loss(probe_out, probe_target)
                if probe_loss.requires_grad:
                    probe_loss.backward()
                    probe_opt.step()
        post_p, post_t = _check_causality(net_probe, stage_label="post_step")
    max_pert_diff = max(max_pert_diff, post_p)
    max_trunc_diff = max(max_trunc_diff, post_t)

    # Throughput guard: reject pure-Python per-timestep RNN loops before multi-epoch training
    vis_bench = torch.randn(1, 256, 2048, dtype=torch.float32)
    st_bench = torch.randn(1, 256, 8, dtype=torch.float32)
    dm_bench = torch.zeros(1, 256, dtype=torch.bool)
    dm_bench[:, :40] = True
    net.train()
    t_bench0 = time.perf_counter()
    out_bench = net(vis_bench, st_bench, dm_bench)
    if out_bench.requires_grad:
        out_bench.mean().backward()
    fw_bw_ms = (time.perf_counter() - t_bench0) * 1000.0
    net.zero_grad(set_to_none=True)
    if fw_bw_ms > MAX_CPU_FW_BW_MS:
        raise RuntimeError(
            f"LATENCY_BUDGET_EXCEEDED: T=256 forward+backward took {fw_bw_ms:.1f} ms "
            f"(> {MAX_CPU_FW_BW_MS:.0f} ms); replace Python 'for t in range(seq_len)' loops "
            "with vectorized causal attention, causal Conv1d, cumsum, or chunked tensor ops"
        )

    return {
        "total_params": total_params,
        "meta_device_verified": True,
        "max_future_perturbation_diff": max_pert_diff,
        "max_prefix_truncation_diff": max_trunc_diff,
        "cpu_t256_fw_bw_ms": round(fw_bw_ms, 2),
    }


def run_feature_proxy(
    *,
    candidate_path: pathlib.Path,
    dataset_root: pathlib.Path,
    output_dir: pathlib.Path,
    epochs: int = 12,
    train_eps_per_task: int = 24,
    val_eps_per_task: int = 12,
    min_free_vram_mb: int = 8000,
    lr: float = 1.5e-3,
) -> dict[str, Any]:
    free_mb, _, gpu_name = query_gpu_free_mb()
    if free_mb < min_free_vram_mb:
        # Mask CUDA devices before importing torch so neither PyTorch nor candidate
        # code can initialize a CUDA context on active GPUs during CPU fallback.
        os.environ["CUDA_VISIBLE_DEVICES"] = ""

    import numpy as np
    import torch
    import torch.nn as nn

    CandidateCls = _load_candidate_module(candidate_path)
    invariant_report = verify_candidate_invariants(CandidateCls)

    class NoMemoryBaseline(nn.Module):
        def __init__(self, d_vis: int = 2048, d_state: int = 8, d_model: int = 256) -> None:
            super().__init__()
            self.net = nn.Sequential(
                nn.LayerNorm(d_vis + d_state),
                nn.Linear(d_vis + d_state, d_model),
                nn.GELU(),
                nn.Linear(d_model, d_model),
                nn.GELU(),
                nn.Linear(d_model, 20 * 8),
            )

        def forward(self, pooled_vis: torch.Tensor, states: torch.Tensor, demo_mask: torch.Tensor) -> torch.Tensor:
            bsz, seq_len, _ = pooled_vis.shape
            x = torch.cat([pooled_vis, states], dim=-1)
            return self.net(x).view(bsz, seq_len, 20, 8)

    class UniformMemoryBaseline(nn.Module):
        def __init__(self, d_vis: int = 2048, d_state: int = 8, d_model: int = 256) -> None:
            super().__init__()
            self.vis_proj = nn.Sequential(nn.LayerNorm(d_vis), nn.Linear(d_vis, d_model), nn.GELU())
            self.state_proj = nn.Sequential(nn.Linear(d_state, d_model), nn.GELU())
            self.head = nn.Sequential(
                nn.LayerNorm(d_model * 2),
                nn.Linear(d_model * 2, d_model),
                nn.GELU(),
                nn.Linear(d_model, 20 * 8),
            )

        def forward(self, pooled_vis: torch.Tensor, states: torch.Tensor, demo_mask: torch.Tensor) -> torch.Tensor:
            bsz, seq_len, _ = pooled_vis.shape
            h = self.vis_proj(pooled_vis) + self.state_proj(states)
            csum = torch.cumsum(h, dim=1)
            counts = torch.arange(1, seq_len + 1, device=h.device, dtype=h.dtype).view(1, seq_len, 1)
            mean_mem = csum / counts
            return self.head(torch.cat([h, mean_mem], dim=-1)).view(bsz, seq_len, 20, 8)

    use_cuda = free_mb >= min_free_vram_mb and torch.cuda.is_available()
    device = torch.device("cuda" if use_cuda else "cpu")

    train_eps = _load_proxy_episodes(dataset_root, DEFAULT_PROXY_TASKS, "train", train_eps_per_task)
    val_eps = _load_proxy_episodes(dataset_root, DEFAULT_PROXY_TASKS, "val", val_eps_per_task)

    def _to_tensors(ep: dict[str, Any]) -> dict[str, torch.Tensor]:
        return {
            "pooled_vis": torch.from_numpy(ep["pooled_vis"]).unsqueeze(0).to(device),
            "states": torch.from_numpy(ep["states"]).unsqueeze(0).to(device),
            "actions": torch.from_numpy(ep["actions"]).unsqueeze(0).to(device),
            "action_mask": torch.from_numpy(ep["action_mask"]).unsqueeze(0).to(device),
            "demo_mask": torch.from_numpy(ep["demo_mask"]).unsqueeze(0).to(device),
            "exec_mask": torch.from_numpy(ep["exec_mask"]).unsqueeze(0).to(device),
        }

    train_gpu = [_to_tensors(ep) for ep in train_eps]
    val_gpu = [_to_tensors(ep) for ep in val_eps]

    def _masked_mse(pred: torch.Tensor, ep_t: dict[str, torch.Tensor]) -> torch.Tensor:
        step_mask = ep_t["exec_mask"].unsqueeze(-1) & ep_t["action_mask"]  # (1, T, 20)
        weight = step_mask.unsqueeze(-1).float()  # (1, T, 20, 1)
        sq = (pred - ep_t["actions"]).pow(2) * weight
        denom = (weight.sum() * pred.shape[-1]).clamp(min=1.0)
        return sq.sum() / denom

    condition_builders = {
        "baseline_no_memory": NoMemoryBaseline,
        "baseline_uniform_memory": UniformMemoryBaseline,
        "proposed_memory": CandidateCls,
    }

    per_condition_seeds: dict[str, list[dict[str, float]]] = {k: [] for k in condition_builders}
    if use_cuda:
        torch.cuda.reset_peak_memory_stats(device)

    for seed in DEFAULT_SEEDS:
        for cond_name, cls_fn in condition_builders.items():
            torch.manual_seed(seed)
            np.random.seed(seed)
            model = cls_fn().to(device)
            trainable_params = [p for p in model.parameters() if p.requires_grad]
            if trainable_params:
                opt = torch.optim.AdamW(trainable_params, lr=lr, weight_decay=1e-4)
                rng = np.random.default_rng(seed)

                model.train()
                for _ in range(epochs):
                    order = rng.permutation(len(train_gpu))
                    for idx_batch in np.array_split(order, max(1, len(train_gpu) // 8)):
                        opt.zero_grad(set_to_none=True)
                        batch_loss = torch.zeros((), device=device)
                        for idx in idx_batch:
                            ep_t = train_gpu[int(idx)]
                            pred = model(ep_t["pooled_vis"], ep_t["states"], ep_t["demo_mask"])
                            batch_loss = batch_loss + _masked_mse(pred, ep_t)
                        if batch_loss.requires_grad:
                            (batch_loss / max(1, len(idx_batch))).backward()
                            torch.nn.utils.clip_grad_norm_(trainable_params, 1.0)
                            opt.step()

            model.eval()
            val_losses: list[float] = []
            t_infer_start = time.perf_counter()
            total_steps = 0
            with torch.no_grad():
                for ep_t in val_gpu:
                    pred = model(ep_t["pooled_vis"], ep_t["states"], ep_t["demo_mask"])
                    val_losses.append(float(_masked_mse(pred, ep_t).item()))
                    total_steps += int(ep_t["pooled_vis"].shape[1])
            if use_cuda:
                torch.cuda.synchronize(device)
            infer_ms = ((time.perf_counter() - t_infer_start) * 1000.0) / max(1, total_steps)
            mse_val = float(sum(val_losses) / len(val_losses))
            if not math.isfinite(mse_val):
                raise RuntimeError(
                    f"NON_FINITE_VAL_LOSS: condition={cond_name} seed={seed} produced {mse_val}"
                )
            proxy_score = float(1.0 / (1.0 + mse_val))
            per_condition_seeds[cond_name].append(
                {
                    "seed": float(seed),
                    "val_action_mse": mse_val,
                    "proxy_score": proxy_score,
                    "infer_ms": infer_ms,
                }
            )

    peak_vram_mb = (
        float(torch.cuda.max_memory_allocated(device) / (1024 * 1024))
        if use_cuda
        else 0.0
    )

    # Compute memory_gain_pct relative to baseline_no_memory per seed
    for s_idx in range(len(DEFAULT_SEEDS)):
        base_mse = per_condition_seeds["baseline_no_memory"][s_idx]["val_action_mse"]
        for cond_name in condition_builders:
            cur_mse = per_condition_seeds[cond_name][s_idx]["val_action_mse"]
            gain = 100.0 * (base_mse - cur_mse) / max(base_mse, 1e-8)
            per_condition_seeds[cond_name][s_idx]["memory_gain_pct"] = gain

    summary_metrics: dict[str, dict[str, float]] = {}
    for cond_name, runs in per_condition_seeds.items():
        summary_metrics[cond_name] = {}
        for mkey in ("proxy_score", "val_action_mse", "memory_gain_pct", "infer_ms"):
            vals = [r[mkey] for r in runs]
            mean_v = sum(vals) / len(vals)
            var_v = sum((v - mean_v) ** 2 for v in vals) / max(1, len(vals))
            std_v = math.sqrt(var_v)
            summary_metrics[cond_name][f"{mkey}_mean"] = mean_v
            summary_metrics[cond_name][f"{mkey}_std"] = std_v
            for r in runs:
                print(
                    f"condition={cond_name} seed={int(r['seed'])} {mkey}: {r[mkey]:.6f}"
                )
            print(
                f"SUMMARY condition={cond_name} metric={mkey} "
                f"mean={mean_v:.6f} std={std_v:.6f}"
            )

    prop = summary_metrics["proposed_memory"]
    print(f"primary_metric: {prop['proxy_score_mean']:.6f}")
    print(f"proxy_score: {prop['proxy_score_mean']:.6f}")
    print(f"val_action_mse: {prop['val_action_mse_mean']:.6f}")
    print(f"memory_gain_pct: {prop['memory_gain_pct_mean']:.4f}")
    print(f"infer_ms: {prop['infer_ms_mean']:.4f}")
    print(f"peak_vram_mb: {peak_vram_mb:.2f}")

    report = {
        "mode": "feature-proxy",
        "device": str(device),
        "gpu_name": gpu_name,
        "free_vram_mb_at_start": free_mb,
        "peak_vram_mb": round(peak_vram_mb, 2),
        "tasks": list(DEFAULT_PROXY_TASKS),
        "train_episodes": len(train_eps),
        "val_episodes": len(val_eps),
        "candidate_sha256": _sha256_file(candidate_path),
        "candidate_invariants": invariant_report,
        "per_condition_seeds": per_condition_seeds,
        "summary": summary_metrics,
        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    }
    (output_dir / "eval_summary.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    results_tsv = output_dir.parent / "results.tsv"
    write_header = not results_tsv.exists()
    with results_tsv.open("a", encoding="utf-8") as fh:
        if write_header:
            fh.write(
                "timestamp\tmode\tcandidate_sha12\tproxy_score\tval_action_mse\t"
                "memory_gain_pct\tinfer_ms\tpeak_vram_mb\n"
            )
        fh.write(
            f"{report['timestamp']}\tfeature-proxy\t{report['candidate_sha256'][:12]}\t"
            f"{prop['proxy_score_mean']:.6f}\t{prop['val_action_mse_mean']:.6f}\t"
            f"{prop['memory_gain_pct_mean']:.4f}\t{prop['infer_ms_mean']:.4f}\t"
            f"{peak_vram_mb:.2f}\n"
        )
    return report


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _is_local_tcp_listening(port: int, log_path: pathlib.Path) -> bool:
    """Passively check whether 127.0.0.1/0.0.0.0:`port` is listening without sending raw non-HTTP probes."""
    proc_tcp = pathlib.Path("/proc/net/tcp")
    if proc_tcp.is_file():
        hex_port = f":{port:04X} "
        try:
            for line in proc_tcp.read_text(encoding="utf-8", errors="ignore").splitlines()[1:]:
                cols = line.split()
                if len(cols) >= 4 and hex_port in (cols[1] + " ") and cols[3] == "0A":
                    return True
        except OSError:
            pass
    if log_path.is_file():
        try:
            text = log_path.read_text(encoding="utf-8", errors="ignore")
            if "Creating server" in text:
                return True
        except OSError:
            pass
    return False


def _teardown_sim_policy_server(
    srv_log: Any, server_proc: subprocess.Popen[Any]
) -> None:
    """Stop and reap `serve_policy.py` process group with SIGTERM deferred until done."""
    with _defer_sigterm_exit():
        srv_log.close()
        try:
            os.killpg(server_proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except Exception:
            pass
        try:
            server_proc.wait(timeout=10)
        except Exception:
            pass
        try:
            os.killpg(server_proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except Exception:
            try:
                server_proc.kill()
            except Exception:
                pass
        try:
            server_proc.wait(timeout=5)
        except Exception:
            pass


@_with_scoped_sigterm_exit
def run_sim_proxy(
    *,
    output_dir: pathlib.Path,
    checkpoint_dir: pathlib.Path,
    config_name: str = "mme_vla_suite",
    tasks: tuple[str, ...] = ("PatternLock", "ButtonUnmaskSwap"),
    episodes_per_task: int = 3,
    max_steps: int = 1300,
    min_free_vram_mb: int = 10_000,
    seed: int = 7,
) -> dict[str, Any]:
    """Closed-loop RoboMME WebSocket policy server + ManiSkill3 simulation proxy."""
    free_mb, total_mb, gpu_name = query_gpu_free_mb()
    if free_mb < min_free_vram_mb:
        raise RuntimeError(
            f"VRAM_GUARD_BLOCKED: sim-proxy requires >= {min_free_vram_mb} MiB free VRAM, "
            f"but only {free_mb}/{total_mb} MiB is free on {gpu_name}. "
            "Wait for active GPU jobs to finish or use --mode feature-proxy."
        )
    render_ok, render_std, render_msg = check_offscreen_render_variance()
    if not render_ok:
        raise RuntimeError(f"RENDER_GUARD_BLOCKED: {render_msg}")

    policy_py = pathlib.Path("/home/qinning/code/robomme-policy/.venv/bin/python")
    policy_repo = pathlib.Path("/home/qinning/code/robomme-policy")
    sim_py = pathlib.Path("/home/qinning/envs/robomme-official/bin/python")
    port = _find_free_port()

    srv_env = os.environ.copy()
    srv_env["HF_ENDPOINT"] = "https://hf-mirror.com"
    srv_env["XLA_PYTHON_CLIENT_PREALLOCATE"] = "false"
    srv_env["OPENPI_DATA_HOME"] = str(DEFAULT_BIGDATA_ROOT / "cache" / "openpi")

    srv_log_path = output_dir / "policy_server.log"
    srv_log = srv_log_path.open("w", encoding="utf-8")
    server_proc = subprocess.Popen(
        [
            str(policy_py),
            "scripts/serve_policy.py",
            f"--seed={seed}",
            f"--port={port}",
            "policy:checkpoint",
            f"--policy.dir={checkpoint_dir}",
            f"--policy.config={config_name}",
        ],
        cwd=str(policy_repo),
        env=srv_env,
        stdout=srv_log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 240.0
        ready = False
        while time.monotonic() < deadline:
            if server_proc.poll() is not None:
                raise RuntimeError(
                    f"serve_policy.py exited early ({server_proc.returncode}); see {srv_log_path}"
                )
            if _is_local_tcp_listening(port, srv_log_path):
                ready = True
                break
            time.sleep(2.0)
        if not ready:
            raise RuntimeError("serve_policy.py did not start listening within 240s")

        client_code = f"""
import json, sys, time
sys.path.insert(0, "/home/qinning/code/robomme-policy/examples/robomme")
sys.path.insert(0, "/home/qinning/code/robomme-policy/packages/openpi-client/src")
from openpi_client import websocket_client_policy as wcp
from env_runner import EnvRunner
from utils import EpisodeState, pack_buffer

client = wcp.MMEVLAWebsocketClientPolicy("127.0.0.1", {port})
tasks = {list(tasks)!r}
eps = {int(episodes_per_task)}
max_steps = {int(max_steps)}
outcomes = []
per_task = {{}}
step_times = []
for task in tasks:
    runner = EnvRunner(task, {str(output_dir / 'videos')!r}, max_steps=max_steps)
    task_outcomes = []
    for ep in range(min(eps, runner.num_episodes)):
        resp = None
        for _rst_try in range(21):
            resp = client.reset()
            if not (isinstance(resp, dict) and not resp.get("reset_finished", True)):
                break
            if _rst_try < 20:
                time.sleep(0.25)
        else:
            raise RuntimeError(f"websocket reset did not finish: {{resp!r}}")
        runner.make_env(ep)
        pre = runner.get_init_obs()
        state = EpisodeState()
        state.image_buffer.extend(pre["images"])
        state.wrist_image_buffer.extend(pre["wrist_images"])
        state.state_buffer.extend(pre["states"])
        state.exec_start_idx = len(state.image_buffer) - 1
        img, wrist, rstate = state.get_current_obs()
        flag = "timeout"
        while state.count < max_steps:
            if not state.action_plan:
                t0 = time.perf_counter()
                bresp = client.add_buffer(pack_buffer(state.image_buffer, state.state_buffer, state.exec_start_idx))
                if isinstance(bresp, dict) and not bresp.get("add_buffer_finished", True):
                    raise RuntimeError(f"websocket add_buffer did not finish: {{bresp!r}}")
                chunk = client.infer({{
                    "observation/image": img,
                    "observation/wrist_image": wrist,
                    "observation/state": rstate,
                    "prompt": pre["task_goal"],
                }})["actions"]
                step_times.append((time.perf_counter() - t0) * 1000.0)
                state.action_plan.extend(chunk[:16])
                state.clear_buffers()
            act = state.action_plan.popleft()
            (img, wrist, rstate), stop, sflag = runner.step(act)
            state.count += 1
            if img is not None:
                state.add_observation(img, wrist, rstate)
            if stop:
                flag = sflag
                break
        runner.close_env()
        val = 1.0 if flag == "success" else 0.0
        outcomes.append(val)
        task_outcomes.append(val)
    per_task[task] = sum(task_outcomes) / max(1, len(task_outcomes))
sr = sum(outcomes) / max(1, len(outcomes))
ims = sum(step_times) / max(1, len(step_times))
print(json.dumps({{"proxy_sr": sr, "infer_ms": ims, "episodes": len(outcomes), "per_task_sr": per_task}}))
"""
        cp = subprocess.run(
            [str(sim_py), "-c", client_code],
            capture_output=True,
            text=True,
            timeout=1200,
            check=False,
        )
        if cp.returncode != 0:
            raise RuntimeError(f"sim client failed: {(cp.stderr or cp.stdout)[-600:]}")
        sim_res = json.loads(cp.stdout.strip().splitlines()[-1])
        sim_res["timestamp"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        sim_res["checkpoint_dir"] = str(checkpoint_dir)
        print(f"primary_metric: {sim_res['proxy_sr']:.6f}")
        print(f"proxy_score: {sim_res['proxy_sr']:.6f}")
        print(f"infer_ms: {sim_res['infer_ms']:.4f}")
        (output_dir / "eval_summary.json").write_text(json.dumps(sim_res, indent=2) + "\n", encoding="utf-8")
        ckpt_name = checkpoint_dir.name or "checkpoint"
        ckpt_label = f"ckpt{ckpt_name}" if ckpt_name.isdigit() else ckpt_name
        results_tsv = output_dir.parent / "results.tsv"
        write_header = not results_tsv.exists()
        with results_tsv.open("a", encoding="utf-8") as fh:
            if write_header:
                fh.write(
                    "timestamp\tmode\tcandidate_sha12\tproxy_score\tval_action_mse\t"
                    "memory_gain_pct\tinfer_ms\tpeak_vram_mb\n"
                )
            fh.write(
                f"{sim_res['timestamp']}\tsim-proxy\t{ckpt_label}\t"
                f"{sim_res['proxy_sr']:.6f}\t0.000000\t0.0000\t"
                f"{sim_res['infer_ms']:.4f}\t0.00\n"
            )
        return sim_res
    finally:
        _teardown_sim_policy_server(srv_log, server_proc)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only RoboMME VLA evaluation harness.")
    parser.add_argument(
        "--mode",
        choices=("seal", "preflight", "feature-proxy", "sim-proxy"),
        default="feature-proxy",
    )
    parser.add_argument(
        "--candidate",
        type=pathlib.Path,
        default=HARNESS_DIR / "editable_memory_module.py",
    )
    parser.add_argument(
        "--dataset-root",
        type=pathlib.Path,
        default=DEFAULT_DATASET_ROOT,
    )
    parser.add_argument(
        "--output-dir",
        type=pathlib.Path,
        default=DEFAULT_BIGDATA_ROOT / "runs" / "latest",
    )
    parser.add_argument("--epochs", type=int, default=12)
    parser.add_argument("--train-eps-per-task", type=int, default=24)
    parser.add_argument("--val-eps-per-task", type=int, default=12)
    parser.add_argument("--min-free-vram-mb", type=int, default=8000)
    parser.add_argument("--allow-local-tmp", action="store_true")
    parser.add_argument(
        "--checkpoint-dir",
        type=pathlib.Path,
        default=pathlib.Path("/home/qinning/models/robomme-framesamp-modul/79999"),
    )
    parser.add_argument(
        "--sim-tasks",
        type=str,
        default="PatternLock,ButtonUnmaskSwap",
    )
    parser.add_argument("--sim-episodes-per-task", type=int, default=3)
    parser.add_argument("--sim-max-steps", type=int, default=1300)
    args = parser.parse_args(argv)

    if args.mode == "seal":
        payload = write_seal(SEAL_FILE)
        print(json.dumps(payload, indent=2))
        return 0

    seal_ok, seal_msg = verify_seal(SEAL_FILE)
    if not seal_ok:
        print(seal_msg, file=sys.stderr)
        return 97

    out_dir = enforce_output_storage_guard(args.output_dir, allow_local_tmp=args.allow_local_tmp)

    if args.mode == "preflight":
        free_mb, total_mb, gpu_name = query_gpu_free_mb()
        skipped_low_vram = free_mb < args.min_free_vram_mb
        if skipped_low_vram:
            render_ok = False
            render_std = 0.0
            render_msg = (
                f"skipped offscreen Vulkan probe: free_vram_mb={free_mb} "
                f"< min_free_vram_mb={args.min_free_vram_mb}"
            )
        else:
            render_ok, render_std, render_msg = check_offscreen_render_variance()
        status = {
            "seal_ok": seal_ok,
            "output_dir": str(out_dir),
            "hf_endpoint": os.environ.get("HF_ENDPOINT"),
            "gpu_name": gpu_name,
            "free_vram_mb": free_mb,
            "total_vram_mb": total_mb,
            "dataset_exists": args.dataset_root.is_dir(),
            "checkpoint_exists": args.checkpoint_dir.is_dir(),
            "offscreen_render_ok": render_ok,
            "offscreen_render_skipped_low_vram": skipped_low_vram,
            "offscreen_frame_std": round(render_std, 4),
            "offscreen_detail": render_msg,
        }
        print(json.dumps(status, indent=2))
        render_gate_ok = render_ok or skipped_low_vram
        return 0 if (seal_ok and status["dataset_exists"] and render_gate_ok) else 1

    if args.mode == "feature-proxy":
        run_feature_proxy(
            candidate_path=args.candidate.resolve(),
            dataset_root=args.dataset_root.resolve(),
            output_dir=out_dir,
            epochs=args.epochs,
            train_eps_per_task=args.train_eps_per_task,
            val_eps_per_task=args.val_eps_per_task,
            min_free_vram_mb=args.min_free_vram_mb,
        )
        return 0

    if args.mode == "sim-proxy":
        sim_tasks = tuple(t.strip() for t in args.sim_tasks.split(",") if t.strip())
        run_sim_proxy(
            output_dir=out_dir,
            checkpoint_dir=args.checkpoint_dir,
            tasks=sim_tasks or ("PatternLock", "ButtonUnmaskSwap"),
            episodes_per_task=args.sim_episodes_per_task,
            max_steps=args.sim_max_steps,
            min_free_vram_mb=max(args.min_free_vram_mb, 10_000),
        )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
