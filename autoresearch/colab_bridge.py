#!/usr/bin/env python3
"""Google Colab (AI Ultra) runtime inspection, Drive bridge, and compact dataset staging."""

from __future__ import annotations

import argparse
import ast
import json
import os
import pathlib
import subprocess
import sys
import uuid
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
RC_DIR = ROOT / "external" / "autoresearchclaw"


def _ensure_rc_importable() -> None:
    rc_str = str(RC_DIR)
    if rc_str not in sys.path:
        sys.path.insert(0, rc_str)


def _rc_venv_python() -> pathlib.Path | None:
    cand = RC_DIR / ".venv" / "bin" / "python"
    return cand if cand.is_file() else None


def discover_local_google_drives(home: pathlib.Path | None = None) -> list[pathlib.Path]:
    """Discover local Google Drive for Desktop `My Drive` mount directories."""
    base_home = pathlib.Path(home) if home is not None else pathlib.Path.home()
    found: list[pathlib.Path] = []
    cloud_storage = base_home / "Library" / "CloudStorage"
    if cloud_storage.is_dir():
        for entry in sorted(cloud_storage.glob("GoogleDrive-*")):
            for sub in ("My Drive", "MyDrive"):
                cand = entry / sub
                if cand.is_dir():
                    found.append(cand)
                    break
    for legacy in (base_home / "Google Drive" / "My Drive", base_home / "Google Drive"):
        if legacy.is_dir() and legacy not in found:
            found.append(legacy)
    return found


def colab_preflight_report(
    *,
    auth: str = "oauth2",
    gpu: str = "A100",
    proxy_url: str = "",
    auto_proxy: bool = True,
    public_api: bool | None = None,
) -> dict[str, Any]:
    """Inspect Colab CLI installation, proxy routing, auth state, CCU usage, and Drive mounts."""
    try:
        _ensure_rc_importable()
        from researchclaw.config import ColabCliConfig
        from researchclaw.experiment.colab_cli_sandbox import (
            ColabCliSandbox,
            build_colab_cli_env,
            resolve_colab_binary,
        )
    except ModuleNotFoundError:
        rc_py = _rc_venv_python()
        if rc_py is None or pathlib.Path(sys.executable).resolve() == rc_py.resolve():
            raise
        cp = subprocess.run(
            [
                str(rc_py),
                "-c",
                (
                    "import json, sys; "
                    f"sys.path.insert(0, {str(ROOT)!r}); "
                    "from autoresearch.colab_bridge import colab_preflight_report; "
                    f"print(json.dumps(colab_preflight_report(auth={auth!r}, gpu={gpu!r}, "
                    f"proxy_url={proxy_url!r}, auto_proxy={auto_proxy!r}, public_api={public_api!r})))"
                ),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        return json.loads(cp.stdout.strip().splitlines()[-1])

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
) -> dict[str, Any]:
    """Export a 16x-smaller pooled SigLIP feature-proxy tarball from `ssh3` (CPU-only, `/mnt/bigdata` staging)."""
    dest_tar_gz = pathlib.Path(dest_tar_gz).expanduser().resolve()
    dest_tar_gz.parent.mkdir(parents=True, exist_ok=True)
    tag = f"robomme_proxy_{uuid.uuid4().hex[:8]}"
    remote_tar = f"{remote_tmp_dir.rstrip('/')}/{tag}.tar.gz"

    exporter_py = (
        "import json, pathlib, shutil, sys, tarfile\n"
        "import numpy as np\n"
        f"ds_root = pathlib.Path({remote_dataset_root!r})\n"
        f"tmp_base = pathlib.Path({remote_tmp_dir!r}) / {tag!r}\n"
        f"out_tar = pathlib.Path({remote_tar!r})\n"
        f"tasks = {list(tasks)!r}\n"
        f"limits = {{'train': {max(1, int(train_eps))}, 'val': {max(1, int(val_eps))}}}\n"
        "tmp_base.mkdir(parents=True, exist_ok=True)\n"
        "exported = 0\n"
        "try:\n"
        "    for task in tasks:\n"
        "        for split, limit in limits.items():\n"
        "            sdir = (ds_root / task / split).resolve()\n"
        "            if not sdir.is_dir():\n"
        "                raise FileNotFoundError(f'missing split dir: {sdir}')\n"
        "            files = sorted(sdir.glob('episode_*.npz'))[:limit]\n"
        "            dst_split = tmp_base / task / split\n"
        "            dst_split.mkdir(parents=True, exist_ok=True)\n"
        "            for fp in files:\n"
        "                with np.load(fp, allow_pickle=False) as d:\n"
        "                    pooled = d['features'].astype('float32').mean(axis=1, keepdims=True)\n"
        "                    np.savez_compressed(\n"
        "                        dst_split / fp.name,\n"
        "                        features=pooled,\n"
        "                        states=d['states'].astype('float32'),\n"
        "                        actions=d['actions'].astype('float32'),\n"
        "                        action_mask=d['action_mask'].astype('bool'),\n"
        "                        demo_mask=d['demo_mask'].astype('bool'),\n"
        "                        exec_start_idx=d['exec_start_idx'],\n"
        "                    )\n"
        "                    exported += 1\n"
        "    with tarfile.open(out_tar, 'w:gz') as tf:\n"
        "        for item in sorted(tmp_base.rglob('*')):\n"
        "            tf.add(item, arcname=item.relative_to(tmp_base).as_posix(), recursive=False)\n"
        "    print(json.dumps({'episodes': exported, 'bytes': out_tar.stat().st_size}))\n"
        "finally:\n"
        "    shutil.rmtree(tmp_base, ignore_errors=True)\n"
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
        timeout=600,
        check=False,
    )
    if cp_pack.returncode != 0:
        raise RuntimeError(
            f"Remote proxy export on {ssh_host} failed: {(cp_pack.stderr or cp_pack.stdout)[-500:]}"
        )
    try:
        cp_scp = subprocess.run(
            ["scp", "-q", f"{ssh_host}:{remote_tar}", str(dest_tar_gz)],
            capture_output=True,
            text=True,
            timeout=600,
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


def write_colab_drive_worker(drive_queue_dir: pathlib.Path) -> pathlib.Path:
    """Write hardened `colab_worker.py` into a local Google Drive queue directory."""
    target_dir = pathlib.Path(drive_queue_dir).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    worker_py = target_dir / "colab_worker.py"
    try:
        _ensure_rc_importable()
        from researchclaw.experiment.colab_sandbox import ColabDriveSandbox

        ColabDriveSandbox.write_worker_notebook(worker_py)
    except ModuleNotFoundError:
        worker_py.write_text(_read_worker_template_stdlib(), encoding="utf-8")
    return worker_py


def main(argv: list[str] | None = None) -> int:
    try:
        import yaml as _unused_yaml  # noqa: F401
    except ImportError:
        rc_py = _rc_venv_python()
        if rc_py is not None and pathlib.Path(sys.executable).resolve() != rc_py.resolve():
            existing_pp = os.environ.get("PYTHONPATH", "")
            os.environ["PYTHONPATH"] = (
                f"{ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(ROOT)
            )
            os.execv(
                str(rc_py),
                [
                    str(rc_py),
                    "-m",
                    "autoresearch.colab_bridge",
                    *(argv if argv is not None else sys.argv[1:]),
                ],
            )

    parser = argparse.ArgumentParser(
        description="Google Colab (AI Ultra) runtime helper for autoresearch."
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
        )
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "write-drive-worker":
        wp = write_colab_drive_worker(args.drive_dir)
        print(json.dumps({"ok": True, "worker_script": str(wp)}, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
