#!/usr/bin/env python3
"""Google Colab (AI Ultra) runtime inspection, Drive bridge, and dataset staging CLI."""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import json
import os
import pathlib
import sys
import uuid
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
RC_DIR = ROOT / "external" / "autoresearchclaw"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_WHOAMI_EMAIL_CACHE: dict[tuple[str, str, bool, bool | None], str] = {}


def _is_email_hint(raw: str) -> bool:
    """Return True iff *raw* is a pure account email hint (not a filesystem path)."""
    s = (raw or "").strip()
    if not s or s.lower() == "auto":
        return False
    if s.startswith(("~", ".")) or "/" in s or "\\" in s or os.path.isabs(s):
        return False
    if "@" not in s or any(ch.isspace() for ch in s):
        return False
    local_part, _, domain = s.partition("@")
    return bool(local_part and domain and "@" not in domain)


def _drive_hint_matches(mount_path: pathlib.Path, hint: str) -> bool:
    """Match normalized lowercase *hint* against a Drive mount's account key.

    Full email hints (`local@domain`) require exact equality so `ann@example.org`
    cannot match `joann@example.org`; `local@` matches prefix, `@domain` matches
    suffix, and non-email partial hints use substring matching.
    """
    norm_hint = (hint or "").strip().lower()
    if not norm_hint:
        return True
    key = _drive_account_match_key(mount_path)
    if _is_email_hint(norm_hint):
        return key == norm_hint
    if "@" in norm_hint:
        if norm_hint.count("@") == 1 and norm_hint.endswith("@") and len(norm_hint) > 1:
            return key.startswith(norm_hint)
        if norm_hint.count("@") == 1 and norm_hint.startswith("@") and len(norm_hint) > 1:
            return key.endswith(norm_hint)
        return key == norm_hint
    return norm_hint in key


def _drive_account_match_key(mount_path: pathlib.Path) -> str:
    """Extract account directory label (e.g. `GoogleDrive-user@gmail.com`) without ancestor paths."""
    for part in (mount_path.name, mount_path.parent.name):
        if part.lower().startswith("googledrive-"):
            return part[len("googledrive-"):].lower()
    return mount_path.parent.name.lower()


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


def query_colab_whoami_email(
    *,
    auth: str = "oauth2",
    proxy_url: str = "",
    auto_proxy: bool = True,
    public_api: bool | None = None,
) -> str:
    """Return cached `colab whoami` email when non-interactively signed in, else `""`."""
    cache_key = (auth.strip().lower(), proxy_url.strip(), bool(auto_proxy), public_api)
    if cache_key in _WHOAMI_EMAIL_CACHE:
        return _WHOAMI_EMAIL_CACHE[cache_key]
    email = ""
    try:
        ensure_rc_importable()
        from researchclaw.config import ColabCliConfig
        from researchclaw.experiment.colab_cli_sandbox import ColabCliSandbox

        cfg = ColabCliConfig(
            auth=auth,
            proxy_url=proxy_url,
            auto_proxy=auto_proxy,
            public_api=public_api,
        )
        info = ColabCliSandbox.query_whoami(cfg)
        if info.get("ok") and isinstance(info.get("email"), str):
            email = str(info["email"]).strip()
    except Exception:  # noqa: BLE001
        email = ""
    if email:
        _WHOAMI_EMAIL_CACHE[cache_key] = email
    return email


def discover_local_google_drives(
    home: pathlib.Path | None = None,
    *,
    account_hint: str = "",
    strict_hint: bool = False,
    allow_whoami: bool = True,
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
    if allow_whoami and not hint and home is None and len(found) > 1:
        who_email = query_colab_whoami_email().lower()
        if who_email:
            hint = who_email

    if hint and found:
        prioritized = [p for p in found if _drive_hint_matches(p, hint)]
        others = [p for p in found if not _drive_hint_matches(p, hint)]
        if strict_hint:
            if prioritized:
                return prioritized
            has_named_accounts = any(
                p.parent.name.lower().startswith("googledrive-") for p in found
            )
            return [] if has_named_accounts else found
        return prioritized + others
    return found


def resolve_drive_mount_root(
    drive_root: str | pathlib.Path | None = None,
    *,
    home: pathlib.Path | None = None,
    account_hint: str = "",
    allow_whoami: bool = True,
) -> pathlib.Path | None:
    """Resolve a target Google Drive `My Drive` mount from `--drive-root`, `--account-hint`, or `whoami`."""
    raw = str(drive_root or "").strip()
    is_email_hint = _is_email_hint(raw) and not pathlib.Path(raw).expanduser().exists()
    if not raw or raw.lower() == "auto" or is_email_hint:
        eff_hint = raw if is_email_hint else account_hint
        strict = bool(is_email_hint or (account_hint or "").strip())
        drives = discover_local_google_drives(
            home=home,
            account_hint=eff_hint,
            strict_hint=strict,
            allow_whoami=allow_whoami,
        )
        return drives[0].resolve() if drives else None

    expanded = pathlib.Path(raw).expanduser()
    try:
        resolved = expanded.resolve()
    except OSError:
        resolved = expanded

    if resolved.name in ("My Drive", "MyDrive"):
        return resolved
    if resolved.name.startswith("GoogleDrive-"):
        for sub in ("My Drive", "MyDrive"):
            sub_dir = resolved / sub
            if sub_dir.is_dir():
                return sub_dir.resolve()
    for anc in resolved.parents:
        if anc.name in ("My Drive", "MyDrive"):
            return anc
    for mount in discover_local_google_drives(
        home=home, account_hint=account_hint, allow_whoami=allow_whoami
    ):
        m_real = mount.resolve()
        try:
            resolved.relative_to(m_real)
            return m_real
        except ValueError:
            continue
    return resolved


def normalize_colab_drive_queue_dir(
    raw_drive_root: str | pathlib.Path | None,
    *,
    home: pathlib.Path | None = None,
    account_hint: str = "",
    allow_whoami: bool = True,
) -> pathlib.Path | None:
    """Normalize a Drive root / queue path so bare `My Drive` roots map to `autoresearch/colab_queue`."""
    raw = str(raw_drive_root or "").strip()
    is_email_hint = _is_email_hint(raw) and not pathlib.Path(raw).expanduser().exists()
    if not raw or raw.lower() == "auto" or is_email_hint:
        eff_hint = raw if is_email_hint else account_hint
        strict = bool(is_email_hint or (account_hint or "").strip())
        drives = discover_local_google_drives(
            home=home,
            account_hint=eff_hint,
            strict_hint=strict,
            allow_whoami=allow_whoami,
        )
        if not drives:
            return None
        return drives[0].resolve() / "autoresearch" / "colab_queue"

    expanded = pathlib.Path(raw).expanduser()
    try:
        resolved = expanded.resolve()
    except OSError:
        resolved = expanded

    if resolved.name in ("My Drive", "MyDrive"):
        return resolved / "autoresearch" / "colab_queue"
    if resolved.name.startswith("GoogleDrive-"):
        for sub in ("My Drive", "MyDrive"):
            sub_dir = resolved / sub
            if sub_dir.is_dir():
                return sub_dir.resolve() / "autoresearch" / "colab_queue"
    return resolved


def resolve_drive_dataset_dest(
    filename: str,
    *,
    dest: pathlib.Path | None = None,
    drive_root: str | pathlib.Path | None = None,
    account_hint: str = "",
    home: pathlib.Path | None = None,
    strict: bool = False,
) -> pathlib.Path:
    """Resolve destination path for a staged dataset archive across `--dest`, `--drive-root`, or Google Drive."""
    if dest is not None:
        return pathlib.Path(dest).expanduser().resolve()
    raw_dr = str(drive_root or "").strip()
    explicit_drive_req = bool(
        (raw_dr and raw_dr.lower() != "auto") or (account_hint or "").strip()
    )
    mount = resolve_drive_mount_root(
        drive_root, home=home, account_hint=account_hint
    )
    if mount is not None and (not strict or not explicit_drive_req or mount.exists()):
        if mount.name in ("My Drive", "MyDrive"):
            return mount / "autoresearch" / "datasets" / filename
        return mount / "datasets" / filename
    if strict and explicit_drive_req:
        raise FileNotFoundError(
            f"No local Google Drive mount matching drive_root={drive_root!r} account_hint={account_hint!r}"
        )
    return (ROOT / "tmp" / filename).resolve()


def infer_colab_mounted_drive_path(
    local_dir: pathlib.Path,
    *,
    home: pathlib.Path | None = None,
) -> str:
    """Map a local Google Drive path onto Colab's `/content/drive/MyDrive/...` mount path."""
    target = pathlib.Path(local_dir).expanduser().resolve()
    if target.name in ("My Drive", "MyDrive"):
        return "/content/drive/MyDrive"
    for anc in target.parents:
        if anc.name in ("My Drive", "MyDrive"):
            rel_posix = target.relative_to(anc).as_posix()
            return (
                "/content/drive/MyDrive"
                if rel_posix in ("", ".")
                else f"/content/drive/MyDrive/{rel_posix}"
            )
    for drive_root in discover_local_google_drives(home=home, allow_whoami=False):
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
    account_hint: str = "",
    drive_root: str = "",
) -> dict[str, Any]:
    """Inspect Colab CLI installation, proxy routing, auth state, whoami email, CCU usage, and Drive mounts."""
    ensure_rc_importable()
    from researchclaw.config import ColabCliConfig
    from researchclaw.experiment.colab_cli_sandbox import (
        ColabCliSandbox,
        _redact_proxy_url,
        _select_proxy_from_env,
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
    try:
        cli_env = build_colab_cli_env(cfg)
    except ValueError as exc:
        active_proxy = _redact_proxy_url(
            (cfg.proxy_url or "").strip() or os.environ.get("COLAB_PROXY_URL", "")
        )
        cli_ok, cli_detail = False, str(exc)
    else:
        active_proxy = _redact_proxy_url(_select_proxy_from_env(cli_env))
        cli_ok, cli_detail = ColabCliSandbox.check_colab_available(cfg)
    whoami = (
        ColabCliSandbox.query_whoami(cfg)
        if cli_ok
        else {"ok": False, "email": "", "skipped": "unauthenticated"}
    )
    auth_email = str(whoami.get("email") or "").strip()
    if auth_email:
        _WHOAMI_EMAIL_CACHE[
            (auth.strip().lower(), proxy_url.strip(), bool(auto_proxy), public_api)
        ] = auth_email
    usage = (
        ColabCliSandbox.query_usage(cfg)
        if cli_ok
        else {"ok": False, "skipped": "unauthenticated"}
    )
    eff_hint = account_hint or auth_email
    drives = [
        str(p)
        for p in discover_local_google_drives(
            account_hint=eff_hint, allow_whoami=False
        )
    ]
    selected_queue = normalize_colab_drive_queue_dir(
        drive_root or "auto", account_hint=eff_hint, allow_whoami=False
    )
    return {
        "colab_binary": colab_bin,
        "proxy_url": active_proxy,
        "auth_mode": auth,
        "requested_gpu": gpu,
        "colab_cli_ready": cli_ok,
        "colab_cli_detail": cli_detail,
        "authenticated_email": auth_email,
        "compute_units": usage,
        "local_google_drives": drives,
        "selected_drive_queue": str(selected_queue) if selected_queue is not None else "",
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
    """Backward-compatible wrapper delegating RoboMME dataset export to `autoresearch.harnesses.robomme`."""
    from autoresearch.harnesses.robomme.plugin import (
        export_robomme_proxy_slice as _export_impl,
    )

    return _export_impl(
        dest_tar_gz=dest_tar_gz,
        ssh_host=ssh_host,
        remote_dataset_root=remote_dataset_root,
        remote_tmp_dir=remote_tmp_dir,
        tasks=tasks,
        train_eps=train_eps,
        val_eps=val_eps,
        feature_dtype=feature_dtype,
    )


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


def _render_ipynb_fallback(source: str) -> str:
    notebook = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "colab": {"provenance": [], "gpuType": "A100"},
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
                "execution_count": None,
                "metadata": {"id": "rc_colab_drive_worker"},
                "outputs": [],
                "source": source.splitlines(keepends=True),
            }
        ],
    }
    return json.dumps(notebook, indent=2) + "\n"


def _atomic_write_bytes(output_path: pathlib.Path, data: bytes) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.parent / f".{output_path.name}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        tmp_path.write_bytes(data)
        os.replace(tmp_path, output_path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _write_if_sha256_differs(output_path: pathlib.Path, content: str) -> bool:
    expected_bytes = content.encode("utf-8")
    expected_digest = hashlib.sha256(expected_bytes).digest()
    if output_path.is_file():
        try:
            current_digest = hashlib.sha256(output_path.read_bytes()).digest()
            if current_digest == expected_digest:
                return False
        except OSError:
            pass
    _atomic_write_bytes(output_path, expected_bytes)
    return True


def _cell_source_text(cell: dict[str, Any]) -> str | None:
    raw_src = cell.get("source")
    if isinstance(raw_src, list) and all(isinstance(part, str) for part in raw_src):
        return "".join(raw_src)
    if isinstance(raw_src, str):
        return raw_src
    return None


def _normalize_cell_source(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")


def _find_worker_code_cell(cells: list[Any]) -> dict[str, Any] | None:
    header_match: dict[str, Any] | None = None
    first_code: dict[str, Any] | None = None
    for cell in cells:
        if not isinstance(cell, dict):
            continue
        meta = cell.get("metadata")
        cell_type = cell.get("cell_type")
        if cell_type in (None, "code") and (
            (isinstance(meta, dict) and meta.get("id") == "rc_colab_drive_worker")
            or cell.get("id") == "rc_colab_drive_worker"
        ):
            return cell
        if cell_type == "code":
            if first_code is None:
                first_code = cell
            if header_match is None:
                src_txt = _cell_source_text(cell) or ""
                if "# === ResearchClaw Colab Worker ===" in src_txt:
                    header_match = cell
    return header_match if header_match is not None else first_code


def _sync_worker_ipynb(
    output_path: pathlib.Path, py_content: str, fallback_ipynb: str
) -> bool:
    if output_path.is_file():
        try:
            raw_text: str | None = output_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raw_text = None
        except UnicodeDecodeError:
            raw_text = ""
        if raw_text is not None:
            try:
                nb = json.loads(raw_text)
            except json.JSONDecodeError:
                nb = None
            if isinstance(nb, dict) and isinstance(nb.get("cells"), list):
                target_cell = _find_worker_code_cell(nb["cells"])
                if target_cell is not None:
                    existing_source = _cell_source_text(target_cell)
                    if (
                        existing_source is not None
                        and _normalize_cell_source(existing_source)
                        == _normalize_cell_source(py_content)
                    ):
                        return False
                    target_cell["source"] = py_content.splitlines(keepends=True)
                    updated_text = json.dumps(nb, indent=2) + "\n"
                    _atomic_write_bytes(output_path, updated_text.encode("utf-8"))
                    return True
    _atomic_write_bytes(output_path, fallback_ipynb.encode("utf-8"))
    return True


def write_colab_drive_worker(
    drive_queue_dir: pathlib.Path | str | None = None,
    *,
    home: pathlib.Path | None = None,
    account_hint: str = "",
) -> pathlib.Path:
    """Write or upgrade `colab_worker.py` and `colab_worker.ipynb` atomically while preserving Colab notebook metadata/outputs."""
    norm_dir = normalize_colab_drive_queue_dir(
        drive_queue_dir if drive_queue_dir is not None else "auto",
        home=home,
        account_hint=account_hint,
    )
    if norm_dir is None:
        raise FileNotFoundError(
            "No local Google Drive mount found; pass --drive-dir explicitly."
        )
    target_dir = norm_dir.resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    colab_mount_path = infer_colab_mounted_drive_path(target_dir, home=home)
    worker_py = target_dir / "colab_worker.py"
    worker_ipynb = target_dir / "colab_worker.ipynb"
    try:
        ensure_rc_importable()
        from researchclaw.experiment.colab_sandbox import ColabDriveSandbox

        py_content = ColabDriveSandbox._render_worker_source(colab_mount_path)
        ipynb_content = ColabDriveSandbox._render_worker_ipynb(colab_mount_path)
    except ModuleNotFoundError:
        py_content = _read_worker_template_stdlib()
        if colab_mount_path.strip():
            py_content = py_content.replace(
                '_CONFIGURED_DRIVE_ROOT = "/content/drive/MyDrive/autoresearch/colab_queue"',
                f"_CONFIGURED_DRIVE_ROOT = {colab_mount_path.strip()!r}",
                1,
            )
        ipynb_content = _render_ipynb_fallback(py_content)
    _write_if_sha256_differs(worker_py, py_content)
    _sync_worker_ipynb(worker_ipynb, py_content, ipynb_content)
    return worker_py


def main(argv: list[str] | None = None, *, prog: str | None = None) -> int:
    from autoresearch.harnesses import load_harness

    parser = argparse.ArgumentParser(
        prog=prog,
        description="Google Colab (AI Ultra) runtime helper for autoresearch.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser(
        "status",
        help="Inspect Colab CLI, proxy, auth, whoami email, AI Ultra CCU balance, and Drive mounts.",
    )
    p_st.add_argument("--auth", choices=("oauth2", "adc"), default="oauth2")
    p_st.add_argument("--gpu", type=str, default="A100")
    p_st.add_argument("--proxy-url", type=str, default="")
    p_st.add_argument("--account-hint", type=str, default="")
    p_st.add_argument("--drive-root", type=str, default="")

    p_ds = sub.add_parser(
        "export-dataset",
        help="Export compact dataset slice via a domain harness plugin (`--harness`).",
    )
    p_ds.add_argument("--harness", type=str, default="robomme")
    p_ds.add_argument("--dest", type=pathlib.Path, default=None)
    p_ds.add_argument("--drive-root", type=str, default="")
    p_ds.add_argument("--account-hint", type=str, default="")
    p_ds.add_argument("--ssh-host", type=str, default="ssh3")
    p_ds.add_argument("--train-eps", type=int, default=24)
    p_ds.add_argument("--val-eps", type=int, default=12)
    p_ds.add_argument("--feature-dtype", choices=("float16", "float32"), default="float16")

    p_exp = sub.add_parser(
        "export-robomme-proxy",
        help="Export compact pooled RoboMME feature-proxy slice from ssh3 to local file or Google Drive.",
    )
    p_exp.add_argument(
        "--dest",
        type=pathlib.Path,
        default=None,
        help="Destination .tar.gz path (defaults to selected Google Drive `My Drive/autoresearch/datasets/robomme-proxy.tar.gz` or `tmp/robomme-proxy.tar.gz`).",
    )
    p_exp.add_argument("--drive-root", type=str, default="")
    p_exp.add_argument("--account-hint", type=str, default="")
    p_exp.add_argument("--ssh-host", type=str, default="ssh3")
    p_exp.add_argument("--train-eps", type=int, default=24)
    p_exp.add_argument("--val-eps", type=int, default=12)
    p_exp.add_argument("--feature-dtype", choices=("float16", "float32"), default="float16")

    p_wk = sub.add_parser(
        "write-drive-worker",
        help="Write `colab_worker.py` and `colab_worker.ipynb` into a Google Drive queue folder.",
    )
    p_wk.add_argument("--drive-dir", type=pathlib.Path, default=None)
    p_wk.add_argument("--drive-root", type=str, default="")
    p_wk.add_argument("--account-hint", type=str, default="")

    args = parser.parse_args(argv)
    if args.cmd == "status":
        rep = colab_preflight_report(
            auth=args.auth,
            gpu=args.gpu,
            proxy_url=args.proxy_url,
            account_hint=args.account_hint,
            drive_root=args.drive_root,
        )
        print(json.dumps(rep, indent=2))
        return 0 if rep["colab_cli_ready"] else 1

    if args.cmd in ("export-dataset", "export-robomme-proxy"):
        harness_name = args.harness if args.cmd == "export-dataset" else "robomme"
        plugin = load_harness(harness_name)
        res = plugin.export_dataset_slice(
            dest_path=args.dest,
            drive_root=args.drive_root or None,
            account_hint=args.account_hint,
            ssh_host=args.ssh_host,
            train_eps=args.train_eps,
            val_eps=args.val_eps,
            feature_dtype=args.feature_dtype,
        )
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "write-drive-worker":
        target_arg: pathlib.Path | str | None = args.drive_dir or (args.drive_root or None)
        wp = write_colab_drive_worker(
            target_arg,
            account_hint=args.account_hint,
        )
        nb = wp.with_name("colab_worker.ipynb")
        print(
            json.dumps(
                {
                    "ok": True,
                    "worker_script": str(wp),
                    "worker_notebook": str(nb),
                    "colab_drive_root": infer_colab_mounted_drive_path(wp.parent),
                },
                indent=2,
            )
        )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
