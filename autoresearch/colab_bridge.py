#!/usr/bin/env python3
"""Google Colab (AI Ultra) runtime inspection, Drive bridge, and compact dataset staging."""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import uuid
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
RC_DIR = ROOT / "external" / "autoresearchclaw"


def ensure_rc_importable() -> None:
    """Ensure `researchclaw` and pure-Python `yaml` are importable from any Python >= 3.11."""
    if importlib.util.find_spec("yaml") is None:
        for sp in sorted((RC_DIR / ".venv" / "lib").glob("python*/site-packages")):
            yaml_init = sp / "yaml" / "__init__.py"
            if yaml_init.is_file():
                spec = importlib.util.spec_from_file_location(
                    "yaml",
                    str(yaml_init),
                    submodule_search_locations=[str(sp / "yaml")],
                )
                if spec is not None and spec.loader is not None:
                    mod = importlib.util.module_from_spec(spec)
                    sys.modules["yaml"] = mod
                    spec.loader.exec_module(mod)
                    break
    rc_str = str(RC_DIR)
    if rc_str not in sys.path:
        sys.path.insert(0, rc_str)


def _rc_venv_python() -> pathlib.Path | None:
    cand = RC_DIR / ".venv" / "bin" / "python"
    return cand if cand.is_file() else None


def discover_local_google_drives(
    home: pathlib.Path | None = None,
    *,
    account_hint: str = "",
) -> list[pathlib.Path]:
    """Discover deduplicated local Google Drive for Desktop `My Drive` mount directories."""
    base_home = pathlib.Path(home) if home is not None else pathlib.Path.home()
    found: list[pathlib.Path] = []
    seen_real: set[pathlib.Path] = set()

    def _add(cand: pathlib.Path) -> None:
        try:
            if not cand.is_dir():
                return
            real = cand.resolve()
        except OSError:
            return
        if real not in seen_real:
            seen_real.add(real)
            found.append(cand)

    cloud_storage = base_home / "Library" / "CloudStorage"
    if cloud_storage.is_dir():
        for entry in sorted(cloud_storage.glob("GoogleDrive-*")):
            for sub in ("My Drive", "MyDrive"):
                cand = entry / sub
                if cand.is_dir():
                    _add(cand)
                    break

    legacy_my_drive = base_home / "Google Drive" / "My Drive"
    legacy_root = base_home / "Google Drive"
    if legacy_my_drive.is_dir():
        _add(legacy_my_drive)
    elif legacy_root.is_dir() and not (legacy_root / "MyDrive").is_dir():
        _add(legacy_root)
    elif (legacy_root / "MyDrive").is_dir():
        _add(legacy_root / "MyDrive")

    hint = (account_hint or "").strip().lower()
    if hint and found:
        prioritized = [p for p in found if hint in str(p).lower()]
        others = [p for p in found if hint not in str(p).lower()]
        return prioritized + others
    return found


def infer_colab_mounted_drive_path(
    local_dir: pathlib.Path,
    *,
    home: pathlib.Path | None = None,
) -> str:
    """Map a local Google Drive path onto Colab's `/content/drive/MyDrive/...` mount path."""
    target = pathlib.Path(local_dir).expanduser().resolve()
    for drive_root in discover_local_google_drives(home=home):
        try:
            rel = target.relative_to(drive_root.resolve())
        except ValueError:
            continue
        rel_posix = rel.as_posix()
        return (
            "/content/drive/MyDrive"
            if rel_posix in ("", ".")
            else f"/content/drive/MyDrive/{rel_posix}"
        )
    return "/content/drive/MyDrive/autoresearch/colab_queue"


def colab_preflight_report(
    *,
    auth: str = "oauth2",
    gpu: str = "A100",
    proxy_url: str = "",
    auto_proxy: bool = True,
    public_api: bool | None = None,
) -> dict[str, Any]:
    """Inspect Colab CLI installation, proxy routing, auth state, CCU usage, and Drive mounts."""
    ensure_rc_importable()
    from researchclaw.config import ColabCliConfig
    from researchclaw.experiment.colab_cli_sandbox import (
        ColabCliSandbox,
        build_colab_cli_env,
        resolve_colab_binary,
    )

    cfg = ColabCliConfig(
        auth=auth,
        gpu=gpu,
        proxy_url=proxy_url,
        auto_proxy=auto_proxy,
        public_api=public_api,
    )
    colab_bin = resolve_colab_binary(cfg.colab_binary)
    cli_env = build_colab_cli_env(cfg)
    active_proxy = (
        cli_env.get("HTTPS_PROXY")
        or cli_env.get("https_proxy")
        or cli_env.get("HTTP_PROXY")
        or ""
    )
    cli_ok, cli_detail = ColabCliSandbox.check_colab_available(cfg)
    usage = ColabCliSandbox.query_usage(cfg) if cli_ok else {"ok": False, "skipped": "unauthenticated"}
    drives = [str(p) for p in discover_local_google_drives()]
    return {
        "colab_binary": colab_bin,
        "proxy_url": active_proxy,
        "auth_mode": auth,
        "requested_gpu": gpu,
        "colab_cli_ready": cli_ok,
        "colab_cli_detail": cli_detail,
        "compute_units": usage,
        "local_google_drives": drives,
    }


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
        raise ValueError(f"Unsupported feature_dtype {feature_dtype!r}; expected 'float16' or 'float32'")
    dest_tar_gz = pathlib.Path(dest_tar_gz).expanduser().resolve()
    dest_tar_gz.parent.mkdir(parents=True, exist_ok=True)
    tag = f"robomme_proxy_{uuid.uuid4().hex[:8]}"
    remote_tar = f"{remote_tmp_dir.rstrip('/')}/{tag}.tar.gz"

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
            "~/envs/robomme-official/bin/python -c " + subprocess.list2cmdline([exporter_py]),
        ],
        capture_output=True,
        text=True,
        timeout=1800,
        check=False,
    )
    if cp_pack.returncode != 0:
        subprocess.run(
            ["ssh", "-o", "BatchMode=yes", ssh_host, f"rm -f {remote_tar}"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        raise RuntimeError(
            f"Remote proxy export on {ssh_host} failed: {(cp_pack.stderr or cp_pack.stdout)[-500:]}"
        )
    try:
        cp_scp = subprocess.run(
            ["scp", "-q", f"{ssh_host}:{remote_tar}", str(dest_tar_gz)],
            capture_output=True,
            text=True,
            timeout=1800,
            check=False,
        )
        if cp_scp.returncode != 0:
            raise RuntimeError(f"scp failed: {cp_scp.stderr.strip()}")
    finally:
        subprocess.run(
            ["ssh", "-o", "BatchMode=yes", ssh_host, f"rm -f {remote_tar}"],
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


def _read_worker_template_stdlib() -> str:
    colab_sb_py = RC_DIR / "researchclaw" / "experiment" / "colab_sandbox.py"
    tree = ast.parse(colab_sb_py.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "COLAB_WORKER_TEMPLATE"
                    and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                ):
                    return node.value.value
    raise RuntimeError(f"COLAB_WORKER_TEMPLATE not found in {colab_sb_py}")


def write_colab_drive_worker(
    drive_queue_dir: pathlib.Path,
    *,
    home: pathlib.Path | None = None,
) -> pathlib.Path:
    """Write hardened `colab_worker.py` into a local Google Drive queue directory."""
    target_dir = pathlib.Path(drive_queue_dir).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    colab_mount_path = infer_colab_mounted_drive_path(target_dir, home=home)
    worker_py = target_dir / "colab_worker.py"
    try:
        ensure_rc_importable()
        from researchclaw.experiment.colab_sandbox import ColabDriveSandbox

        ColabDriveSandbox.write_worker_notebook(
            worker_py, colab_drive_root=colab_mount_path
        )
    except ModuleNotFoundError:
        tpl = _read_worker_template_stdlib().replace(
            '_CONFIGURED_DRIVE_ROOT = "/content/drive/MyDrive/autoresearch/colab_queue"',
            f"_CONFIGURED_DRIVE_ROOT = {colab_mount_path!r}",
            1,
        )
        worker_py.write_text(tpl, encoding="utf-8")
    return worker_py


def main(argv: list[str] | None = None, *, prog: str | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Google Colab (AI Ultra) runtime helper for autoresearch.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="Inspect Colab CLI, proxy, auth, AI Ultra CCU balance, and Drive mounts.")
    p_st.add_argument("--auth", choices=("oauth2", "adc"), default="oauth2")
    p_st.add_argument("--gpu", type=str, default="A100")
    p_st.add_argument("--proxy-url", type=str, default="")

    p_exp = sub.add_parser(
        "export-robomme-proxy",
        help="Export compact pooled RoboMME feature-proxy slice from ssh3 to local file or Google Drive.",
    )
    p_exp.add_argument(
        "--dest",
        type=pathlib.Path,
        default=None,
        help="Destination .tar.gz path (defaults to first mounted Google Drive `My Drive/autoresearch/datasets/robomme-proxy.tar.gz` or `tmp/robomme-proxy.tar.gz`).",
    )
    p_exp.add_argument("--ssh-host", type=str, default="ssh3")
    p_exp.add_argument("--train-eps", type=int, default=24)
    p_exp.add_argument("--val-eps", type=int, default=12)
    p_exp.add_argument("--feature-dtype", choices=("float16", "float32"), default="float16")

    p_wk = sub.add_parser(
        "write-drive-worker",
        help="Write `colab_worker.py` into a Google Drive queue folder for 24h background Colab execution.",
    )
    p_wk.add_argument("--drive-dir", type=pathlib.Path, required=True)

    args = parser.parse_args(argv)
    if args.cmd == "status":
        rep = colab_preflight_report(
            auth=args.auth,
            gpu=args.gpu,
            proxy_url=args.proxy_url,
        )
        print(json.dumps(rep, indent=2))
        return 0 if rep["colab_cli_ready"] else 1

    if args.cmd == "export-robomme-proxy":
        dest = args.dest
        if dest is None:
            drives = discover_local_google_drives()
            if drives:
                dest = drives[0] / "autoresearch" / "datasets" / "robomme-proxy.tar.gz"
            else:
                dest = ROOT / "tmp" / "robomme-proxy.tar.gz"
        res = export_robomme_proxy_slice(
            dest_tar_gz=dest,
            ssh_host=args.ssh_host,
            train_eps=args.train_eps,
            val_eps=args.val_eps,
            feature_dtype=args.feature_dtype,
        )
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "write-drive-worker":
        wp = write_colab_drive_worker(args.drive_dir)
        print(
            json.dumps(
                {
                    "ok": True,
                    "worker_script": str(wp),
                    "colab_drive_root": infer_colab_mounted_drive_path(wp.parent),
                },
                indent=2,
            )
        )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
