"""Headless Google Colab CLI (`google-colab-cli`) sandbox for GPU/TPU experiments.

Supports Google AI Ultra / Colab Pro+ accelerators (`H100`, `A100`, `L4`, `G4`,
`T4`, `V5E1`, `V6E1`) directly from a local terminal or autonomous agent loop:
  1. Non-interactive credential & proxy resolution (`--auth oauth2|adc`,
     `stdin=DEVNULL` so missing/expired tokens never block unattended runs).
  2. Warm VM session reuse across inner-loop iterations with fresh child-process
     execution per run (zero `sys.modules` or GPU VRAM leakage between runs)
     or one-shot ephemeral teardown (`reuse_session=False`).
  3. Accelerator capacity fallback (`gpu_fallbacks`, e.g. `A100 -> L4 -> T4`)
     when regional capacity or tier quota rejects the primary accelerator.
  4. Deterministic `atexit` and `close()` teardown (`colab stop -s <session>`)
     so idle VMs never leak compute units.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import re
import shutil
import socket
import ssl
import subprocess
import tarfile
import time
import uuid
import weakref
from pathlib import Path

from researchclaw.config import ColabCliConfig
from researchclaw.experiment.sandbox import (
    SandboxResult,
    parse_metrics,
    validate_entry_point,
    validate_entry_point_resolved,
)

logger = logging.getLogger(__name__)

_META_PREFIX = "__RC_COLAB_META__:"
_COLAB_BANNER_RE = re.compile(r"^\[colab\]\s")
_SAFE_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_UPLOAD_CHUNK_BYTES = 12 * 1024 * 1024  # 12 MiB raw (~16 MiB base64 JSON per HTTP PUT)
_CAPACITY_ERR_TOKENS = (
    "allocation refused",
    "toomanyassignments",
    "precondition failed",
    "412",
    "400",
    "bad request",
    "unavailable",
    "quota",
    "entitlement",
    "capacity",
)
_AUTH_PROMPT_TOKENS = (
    "to authorize colab-cli",
    "enter the authorization code",
    "no valid default credentials",
    "eoferror",
)
_SESSION_LOST_UPLOAD_TOKENS = (
    "appears to be lost",
    "not found",
    "401",
    "404",
    "pruned",
    "expired",
    "connection was lost",
    "connection aborted",
    "connection reset",
    "502",
    "503",
)
_SESSION_LOST_EXEC_TOKENS = (
    "appears to be lost",
    "401 client error",
    "404 client error",
    "no active sessions",
    "connection was lost",
)
_KERNEL_CRASH_TOKENS = (
    "kernel dead",
    "kernel restarting",
)

_CACHED_AUTO_PROXY: str | None = None
_AUTO_PROXY_PROBED: bool = False


def resolve_colab_binary(binary: str = "colab") -> str | None:
    """Locate the `colab` executable, including `~/.local/bin/colab` from `uv tool install`."""
    raw = (binary or "colab").strip()
    if os.path.isabs(raw):
        return raw if os.access(raw, os.X_OK) else None
    found = shutil.which(raw)
    if found:
        return found
    if raw == "colab":
        uv_candidate = Path.home() / ".local" / "bin" / "colab"
        if uv_candidate.is_file() and os.access(uv_candidate, os.X_OK):
            return str(uv_candidate)
    return None


def _can_reach_colab_direct(timeout_sec: float = 2.0) -> bool:
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request("https://colab.research.google.com/", method="HEAD")
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            return int(getattr(resp, "status", 200)) < 500
    except Exception:  # noqa: BLE001
        return False


def _detect_local_proxy_if_needed() -> str:
    global _AUTO_PROXY_PROBED, _CACHED_AUTO_PROXY
    if _AUTO_PROXY_PROBED:
        return _CACHED_AUTO_PROXY or ""
    _AUTO_PROXY_PROBED = True
    if _can_reach_colab_direct(timeout_sec=1.5):
        _CACHED_AUTO_PROXY = ""
        return ""
    for port in (7897, 7890):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(0.25)
        try:
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                _CACHED_AUTO_PROXY = f"http://127.0.0.1:{port}"
                return _CACHED_AUTO_PROXY
        finally:
            sock.close()
    _CACHED_AUTO_PROXY = ""
    return ""


def build_colab_cli_env(config: ColabCliConfig) -> dict[str, str]:
    """Construct child environment for `colab` CLI calls with proxy support."""
    env = os.environ.copy()
    explicit_proxy = (config.proxy_url or env.get("COLAB_PROXY_URL", "")).strip()
    if explicit_proxy:
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[key] = explicit_proxy
        return env
    has_env_proxy = any(
        env.get(k, "").strip()
        for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
    )
    if not has_env_proxy and config.auto_proxy:
        detected = _detect_local_proxy_if_needed()
        if detected:
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                env[key] = detected
    return env


def _clean_colab_stdout(raw_stdout: str) -> tuple[str, dict[str, object] | None]:
    """Strip unsolicited `[colab] ` auto-update banners and extract `__RC_COLAB_META__`."""
    kept_lines: list[str] = []
    meta: dict[str, object] | None = None
    for line in raw_stdout.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith(_META_PREFIX):
            payload_str = stripped[len(_META_PREFIX) :].strip()
            try:
                parsed = json.loads(payload_str)
                if isinstance(parsed, dict):
                    meta = parsed
                    continue
            except json.JSONDecodeError:
                pass
        if _COLAB_BANNER_RE.match(line):
            continue
        kept_lines.append(line)
    return "".join(kept_lines), meta


def _build_remote_runner_source(
    *,
    bundle_remote_path: str,
    remote_run_dir: str,
    entry_point: str,
    args: list[str],
    env_vars: dict[str, str],
    timeout_sec: int,
) -> str:
    spec = {
        "bundle": bundle_remote_path,
        "run_dir": remote_run_dir,
        "entry_point": entry_point,
        "args": list(args),
        "env_vars": dict(env_vars),
        "timeout_sec": max(1, int(timeout_sec)),
        "meta_prefix": _META_PREFIX,
    }
    return (
        "import json, os, pathlib, shutil, signal, subprocess, sys, tarfile, threading, time\n"
        f"_SPEC = json.loads({json.dumps(spec)!r})\n"
        "def _safe_extract(tar_path: pathlib.Path, dest: pathlib.Path) -> None:\n"
        "    dest_resolved = dest.resolve()\n"
        "    with tarfile.open(tar_path, 'r:gz') as tf:\n"
        "        for m in tf.getmembers():\n"
        "            target = (dest_resolved / m.name).resolve()\n"
        "            target.relative_to(dest_resolved)\n"
        "        try:\n"
        "            tf.extractall(dest_resolved, filter='data')\n"
        "        except TypeError:\n"
        "            tf.extractall(dest_resolved)\n"
        "def _probe_gpu() -> str:\n"
        "    try:\n"
        "        cp = subprocess.run(['nvidia-smi', '--query-gpu=name,memory.total', '--format=csv,noheader'], capture_output=True, text=True, timeout=5)\n"
        "        if cp.returncode == 0 and cp.stdout.strip():\n"
        "            return cp.stdout.strip().splitlines()[0].strip()\n"
        "    except Exception:\n"
        "        pass\n"
        "    return 'cpu'\n"
        "def _run() -> None:\n"
        "    bundle = pathlib.Path(_SPEC['bundle'])\n"
        "    run_dir = pathlib.Path(_SPEC['run_dir'])\n"
        "    if run_dir.exists():\n"
        "        shutil.rmtree(run_dir, ignore_errors=True)\n"
        "    run_dir.mkdir(parents=True, exist_ok=True)\n"
        "    try:\n"
        "        _safe_extract(bundle, run_dir)\n"
        "    finally:\n"
        "        try:\n"
        "            bundle.unlink()\n"
        "        except OSError:\n"
        "            pass\n"
        "    child_env = os.environ.copy()\n"
        "    child_env.update(_SPEC['env_vars'])\n"
        "    cmd = [sys.executable, '-u', _SPEC['entry_point'], *_SPEC['args']]\n"
        "    t0 = time.monotonic()\n"
        "    proc = subprocess.Popen(\n"
        "        cmd,\n"
        "        cwd=str(run_dir),\n"
        "        env=child_env,\n"
        "        stdout=subprocess.PIPE,\n"
        "        stderr=subprocess.PIPE,\n"
        "        text=True,\n"
        "        encoding='utf-8',\n"
        "        errors='replace',\n"
        "        bufsize=1,\n"
        "        start_new_session=True,\n"
        "    )\n"
        "    def _pump(src, dst):\n"
        "        try:\n"
        "            for ln in src:\n"
        "                dst.write(ln)\n"
        "                dst.flush()\n"
        "        except Exception:\n"
        "            pass\n"
        "    t_out = threading.Thread(target=_pump, args=(proc.stdout, sys.stdout), daemon=True)\n"
        "    t_err = threading.Thread(target=_pump, args=(proc.stderr, sys.stderr), daemon=True)\n"
        "    t_out.start()\n"
        "    t_err.start()\n"
        "    timed_out = False\n"
        "    try:\n"
        "        rc = proc.wait(timeout=float(_SPEC['timeout_sec']))\n"
        "    except subprocess.TimeoutExpired:\n"
        "        timed_out = True\n"
        "        rc = -1\n"
        "        try:\n"
        "            os.killpg(proc.pid, signal.SIGTERM)\n"
        "            proc.wait(timeout=5)\n"
        "        except Exception:\n"
        "            try:\n"
        "                os.killpg(proc.pid, signal.SIGKILL)\n"
        "            except Exception:\n"
        "                pass\n"
        "    t_out.join(timeout=5)\n"
        "    t_err.join(timeout=5)\n"
        "    elapsed = round(time.monotonic() - t0, 3)\n"
        "    shutil.rmtree(run_dir, ignore_errors=True)\n"
        "    meta = {'returncode': int(rc), 'timed_out': timed_out, 'elapsed_sec': elapsed, 'gpu': _probe_gpu()}\n"
        "    sys.stdout.write('\\n' + _SPEC['meta_prefix'] + json.dumps(meta) + '\\n')\n"
        "    sys.stdout.flush()\n"
        "_run()\n"
    )


class ColabCliSandbox:
    """Execute experiments on Google Colab GPUs/TPUs via `google-colab-cli` (`colab`)."""

    _live_instances: list[weakref.ReferenceType[ColabCliSandbox]] = []
    _atexit_registered: bool = False

    def __init__(self, config: ColabCliConfig, workdir: Path) -> None:
        self.config = config
        self.workdir = workdir.resolve()
        self.workdir.mkdir(parents=True, exist_ok=True)
        self._run_counter = 0
        self._colab_bin = resolve_colab_binary(config.colab_binary)
        self._cli_env = build_colab_cli_env(config)
        explicit_state = (getattr(config, "state_file", "") or "").strip()
        if explicit_state:
            self._use_default_store = False
            self._state_file: Path | None = Path(explicit_state).expanduser().resolve()
            self._ephemeral_state_file = False
        elif config.keep_alive:
            self._use_default_store = True
            self._state_file = None
            self._ephemeral_state_file = False
        else:
            self._use_default_store = False
            self._state_file = self.workdir / f"_colab_cli_sessions_{uuid.uuid4().hex[:6]}.json"
            self._ephemeral_state_file = True
        self._active_session: str | None = None
        self._owns_session: bool = False
        self._session_setup_done: bool = False
        self._allocated_hardware: str = ""

        ColabCliSandbox._live_instances = [
            r for r in ColabCliSandbox._live_instances if r() is not None
        ]
        ColabCliSandbox._live_instances.append(weakref.ref(self))
        if not ColabCliSandbox._atexit_registered:
            atexit.register(ColabCliSandbox._cleanup_all_instances)
            ColabCliSandbox._atexit_registered = True

    @classmethod
    def _cleanup_all_instances(cls) -> None:
        for ref in list(cls._live_instances):
            inst = ref()
            if inst is not None:
                try:
                    inst.close()
                except Exception:  # noqa: BLE001
                    pass

    # ------------------------------------------------------------------
    # Static preflight & account compute-unit inspection
    # ------------------------------------------------------------------

    @staticmethod
    def _base_global_args(
        colab_bin: str,
        config: ColabCliConfig,
        *,
        state_file: Path | None = None,
    ) -> list[str]:
        cmd = [colab_bin, "--auth", config.auth or "oauth2"]
        if state_file is not None:
            cmd.extend(["--config", str(state_file)])
        if config.public_api is True:
            cmd.append("--public-api")
        elif config.public_api is False:
            cmd.append("--no-public-api")
        return cmd

    @classmethod
    def check_colab_available(cls, config: ColabCliConfig) -> tuple[bool, str]:
        """Non-interactively verify `colab` binary, network/proxy reachability, and auth."""
        colab_bin = resolve_colab_binary(config.colab_binary)
        if not colab_bin:
            return (
                False,
                f"Colab CLI binary {config.colab_binary!r} not found. "
                "Install via `uv tool install google-colab-cli`.",
            )
        env = build_colab_cli_env(config)
        proxy_used = env.get("HTTPS_PROXY") or env.get("https_proxy") or ""
        cmd = [*cls._base_global_args(colab_bin, config), "sessions"]
        try:
            cp = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=25,
                check=False,
            )
        except subprocess.TimeoutExpired:
            proxy_hint = (
                f" (proxy={proxy_used})"
                if proxy_used
                else " (set COLAB_PROXY_URL or experiment.colab_cli.proxy_url if behind a firewall)"
            )
            return False, f"Colab CLI `sessions` timed out after 25s{proxy_hint}"
        except OSError as exc:
            return False, f"Failed to invoke Colab CLI: {exc}"

        combined = f"{cp.stdout}\n{cp.stderr}".strip()
        lower = combined.lower()
        if any(tok in lower for tok in _AUTH_PROMPT_TOKENS):
            proxy_prefix = f"HTTPS_PROXY={proxy_used} " if proxy_used else ""
            if (config.auth or "oauth2").lower() == "adc":
                hint = (
                    "gcloud auth application-default login "
                    "--scopes=openid,https://www.googleapis.com/auth/cloud-platform,"
                    "https://www.googleapis.com/auth/userinfo.email,"
                    "https://www.googleapis.com/auth/colaboratory"
                )
            else:
                hint = f"{proxy_prefix}colab sessions"
            return (
                False,
                f"Colab CLI installed ({colab_bin}) but not yet authenticated. "
                f"Run `{hint}` once in an interactive terminal with your Google AI Ultra account.",
            )
        if cp.returncode != 0:
            return False, f"Colab CLI check failed (rc={cp.returncode}): {combined[-400:]}"

        clean_out, _ = _clean_colab_stdout(cp.stdout)
        summary = clean_out.strip() or "0 active sessions"
        via = f", proxy={proxy_used}" if proxy_used else ""
        return True, f"Colab CLI ready ({colab_bin}{via}): {summary.splitlines()[0][:200]}"

    @classmethod
    def query_usage(cls, config: ColabCliConfig) -> dict[str, object]:
        """Query Google AI Ultra / Colab Pro+ compute-unit balance via `colab usage`."""
        colab_bin = resolve_colab_binary(config.colab_binary)
        if not colab_bin:
            return {"ok": False, "error": f"Colab CLI binary not found: {config.colab_binary!r}"}
        env = build_colab_cli_env(config)
        cmd = [*cls._base_global_args(colab_bin, config), "usage"]
        try:
            cp = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=25,
                check=False,
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        clean_out, _ = _clean_colab_stdout(cp.stdout)
        if cp.returncode != 0:
            return {
                "ok": False,
                "returncode": cp.returncode,
                "error": (cp.stderr or clean_out).strip()[-400:],
            }
        return {"ok": True, "usage_text": clean_out.strip()}

    @classmethod
    def stop_named_session(cls, config: ColabCliConfig, session_name: str) -> bool:
        """Stop an explicitly named Colab session in the active session store."""
        colab_bin = resolve_colab_binary(config.colab_binary)
        if not colab_bin or not session_name:
            return False
        env = build_colab_cli_env(config)
        explicit_state = (getattr(config, "state_file", "") or "").strip()
        state_fp = Path(explicit_state).expanduser().resolve() if explicit_state else None
        cmd = [*cls._base_global_args(colab_bin, config, state_file=state_fp), "stop", "-s", session_name]
        try:
            cp = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=45,
                check=False,
            )
            return cp.returncode == 0
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------
    # SandboxProtocol public methods
    # ------------------------------------------------------------------

    def run(self, code: str, *, timeout_sec: int = 300) -> SandboxResult:
        self._run_counter += 1
        staging = self.workdir / f"_colab_cli_run_{self._run_counter}"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True, exist_ok=True)
        (staging / "main.py").write_text(code, encoding="utf-8")
        self._inject_harness(staging)
        return self._execute_staged_dir(
            staging,
            entry_point="main.py",
            timeout_sec=timeout_sec,
            args=None,
            env_overrides=None,
        )

    def run_project(
        self,
        project_dir: Path,
        *,
        entry_point: str = "main.py",
        timeout_sec: int = 300,
        args: list[str] | None = None,
        env_overrides: dict[str, str] | None = None,
    ) -> SandboxResult:
        err = validate_entry_point(entry_point)
        if err:
            return SandboxResult(
                returncode=-1, stdout="", stderr=err, elapsed_sec=0.0, metrics={}
            )

        self._run_counter += 1
        staging = self.workdir / f"_colab_cli_proj_{self._run_counter}"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True, exist_ok=True)
        self._inject_harness(staging)

        for src_item in project_dir.iterdir():
            dest = staging / src_item.name
            if dest.name == "experiment_harness.py":
                continue
            if src_item.is_dir():
                shutil.copytree(src_item, dest, dirs_exist_ok=True)
            elif src_item.is_file():
                dest.write_bytes(src_item.read_bytes())

        if not (staging / entry_point).exists():
            return SandboxResult(
                returncode=-1,
                stdout="",
                stderr=f"Entry point {entry_point} not found",
                elapsed_sec=0.0,
                metrics={},
            )
        err2 = validate_entry_point_resolved(staging, entry_point)
        if err2:
            return SandboxResult(
                returncode=-1, stdout="", stderr=err2, elapsed_sec=0.0, metrics={}
            )

        return self._execute_staged_dir(
            staging,
            entry_point=entry_point,
            timeout_sec=timeout_sec,
            args=args,
            env_overrides=env_overrides,
        )

    def close(self) -> None:
        """Release any agent-provisioned Colab VM so idle compute units are never burned."""
        sess = self._active_session
        owns = self._owns_session
        self._active_session = None
        self._owns_session = False
        self._session_setup_done = False

        if sess and owns and not self.config.keep_alive and self._colab_bin:
            try:
                self._run_colab(["stop", "-s", sess], timeout_sec=45)
                logger.info("Stopped Colab session %s", sess)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Best-effort stop of Colab session %s failed: %s", sess, exc)

        if self._state_file is not None and self._ephemeral_state_file and not self.config.keep_alive:
            for p in (self._state_file, Path(f"{self._state_file}.lock")):
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass

    def _invalidate_dead_session(self) -> None:
        """Clear cached warm-session state when the remote Colab VM has expired or disconnected."""
        stale = self._active_session
        self._active_session = None
        self._owns_session = False
        self._session_setup_done = False
        self._allocated_hardware = ""
        if stale and self._colab_bin:
            try:
                self._run_colab(["sessions"], timeout_sec=20.0)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------
    # Internal session & execution plumbing
    # ------------------------------------------------------------------

    @staticmethod
    def _inject_harness(target_dir: Path) -> None:
        harness_src = Path(__file__).parent / "harness_template.py"
        if harness_src.exists():
            dest = target_dir / "experiment_harness.py"
            dest.write_text(harness_src.read_text(encoding="utf-8"), encoding="utf-8")

    def _run_colab(
        self, sub_args: list[str], *, timeout_sec: float = 120.0
    ) -> subprocess.CompletedProcess[str]:
        if not self._colab_bin:
            raise RuntimeError(
                f"Colab CLI binary {self.config.colab_binary!r} not found. "
                "Install via `uv tool install google-colab-cli`."
            )
        cmd = [
            *self._base_global_args(
                self._colab_bin, self.config, state_file=self._state_file
            ),
            *sub_args,
        ]
        return subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self._cli_env,
            timeout=timeout_sec,
            check=False,
        )

    def _hardware_candidates(self) -> list[tuple[str, str]]:
        if self.config.tpu:
            return [("tpu", self.config.tpu.strip())]
        if self.config.gpu:
            primary = self.config.gpu.strip()
            chain = [("gpu", primary)]
            seen = {primary.upper()}
            for fb in self.config.gpu_fallbacks:
                fb_clean = fb.strip()
                if fb_clean and fb_clean.upper() not in seen:
                    chain.append(("gpu", fb_clean))
                    seen.add(fb_clean.upper())
            return chain
        return [("cpu", "")]

    def _ensure_session(self) -> str:
        if self._active_session:
            return self._active_session

        # Attach to an existing user-managed session (e.g. pre-mounted Drive or round-shared VM)
        if self.config.session_name and (self.config.keep_alive or not self._ephemeral_state_file):
            cp_list = self._run_colab(["sessions"], timeout_sec=30)
            if cp_list.returncode == 0 and f"[{self.config.session_name}]" in cp_list.stdout:
                self._active_session = self.config.session_name
                self._owns_session = False
                self._allocated_hardware = "attached"
                self._run_session_bootstrap_once(self._active_session)
                return self._active_session

        sess_name = self.config.session_name or f"rc-{uuid.uuid4().hex[:8]}"
        candidates = self._hardware_candidates()
        errors: list[str] = []

        for idx, (hw_kind, hw_val) in enumerate(candidates):
            new_args = ["new", "-s", sess_name]
            if hw_kind == "gpu" and hw_val:
                new_args.extend(["--gpu", hw_val])
            elif hw_kind == "tpu" and hw_val:
                new_args.extend(["--tpu", hw_val])
            if self.config.high_mem:
                new_args.append("--high-mem")

            cp_new = self._run_colab(new_args, timeout_sec=180)
            if cp_new.returncode == 0:
                self._active_session = sess_name
                self._owns_session = True
                self._allocated_hardware = hw_val or "CPU"
                logger.info(
                    "Provisioned Colab session %s (hardware=%s, high_mem=%s)",
                    sess_name,
                    self._allocated_hardware,
                    self.config.high_mem,
                )
                self._run_session_bootstrap_once(sess_name)
                return sess_name

            detail = f"{cp_new.stdout}\n{cp_new.stderr}".strip()
            errors.append(f"{hw_kind}={hw_val or 'CPU'}: {detail[-300:]}")
            lower = detail.lower()
            is_capacity = any(tok in lower for tok in _CAPACITY_ERR_TOKENS)
            if not is_capacity or idx >= len(candidates) - 1:
                break
            logger.warning(
                "Colab %s=%s unavailable (%s); falling back to next accelerator...",
                hw_kind,
                hw_val,
                detail[-160:],
            )

        raise RuntimeError(
            f"Failed to provision Colab session {sess_name!r}: " + " | ".join(errors)
        )

    def _exec_inline_python(
        self, sess_name: str, code: str, *, timeout_sec: float = 120.0
    ) -> subprocess.CompletedProcess[str]:
        script_fp = self.workdir / f"_colab_inline_{uuid.uuid4().hex[:8]}.py"
        script_fp.write_text(code, encoding="utf-8")
        try:
            return self._run_colab(
                ["exec", "-s", sess_name, "--timeout", "0", "-f", str(script_fp)],
                timeout_sec=timeout_sec,
            )
        finally:
            try:
                script_fp.unlink()
            except OSError:
                pass

    def _upload_file(
        self,
        sess_name: str,
        local_path: Path,
        remote_path: str,
        *,
        skip_if_matching_size: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Upload `local_path` to `remote_path`, automatically chunking files > 12 MiB."""
        fsize = local_path.stat().st_size
        parent_posix = Path(remote_path).parent.as_posix()
        needs_mkdir = parent_posix not in ("", ".", "/", "/content", "content")

        if skip_if_matching_size or needs_mkdir:
            prep_code = (
                "import os, pathlib\n"
                f"rp = pathlib.Path({remote_path!r})\n"
                "rp.parent.mkdir(parents=True, exist_ok=True)\n"
                "print('__RC_SIZE__:' + (str(rp.stat().st_size) if rp.is_file() else '-1'))\n"
            )
            cp_prep = self._exec_inline_python(sess_name, prep_code, timeout_sec=60.0)
            if cp_prep.returncode != 0:
                return cp_prep
            if skip_if_matching_size and f"__RC_SIZE__:{fsize}" in cp_prep.stdout:
                return cp_prep

        if fsize <= _UPLOAD_CHUNK_BYTES:
            return self._run_colab(
                ["upload", "-s", sess_name, str(local_path), remote_path],
                timeout_sec=240.0,
            )

        uid = uuid.uuid4().hex[:8]
        remote_parts: list[str] = []
        try:
            with local_path.open("rb") as fh:
                part_idx = 0
                while True:
                    chunk = fh.read(_UPLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    local_part = self.workdir / f"_up_part_{uid}_{part_idx:04d}.bin"
                    remote_part = f"/content/_rc_part_{uid}_{part_idx:04d}.bin"
                    local_part.write_bytes(chunk)
                    try:
                        cp_part = self._run_colab(
                            ["upload", "-s", sess_name, str(local_part), remote_part],
                            timeout_sec=240.0,
                        )
                    finally:
                        try:
                            local_part.unlink()
                        except OSError:
                            pass
                    if cp_part.returncode != 0:
                        return cp_part
                    remote_parts.append(remote_part)
                    part_idx += 1

            assemble_code = (
                "import os, pathlib\n"
                f"parts = {remote_parts!r}\n"
                f"dst = pathlib.Path({remote_path!r})\n"
                "dst.parent.mkdir(parents=True, exist_ok=True)\n"
                "tmp = dst.with_name(dst.name + '.part_tmp')\n"
                "with tmp.open('wb') as out:\n"
                "    for p in parts:\n"
                "        pp = pathlib.Path(p)\n"
                "        with pp.open('rb') as inp:\n"
                "            out.write(inp.read())\n"
                "        pp.unlink()\n"
                "os.replace(tmp, dst)\n"
            )
            return self._exec_inline_python(sess_name, assemble_code, timeout_sec=180.0)
        except Exception:
            if remote_parts:
                cleanup_code = (
                    "import pathlib\n"
                    f"for p in {remote_parts!r}:\n"
                    "    pathlib.Path(p).unlink(missing_ok=True)\n"
                )
                try:
                    self._exec_inline_python(sess_name, cleanup_code, timeout_sec=30.0)
                except Exception:  # noqa: BLE001
                    pass
            raise

    def _run_session_bootstrap_once(self, sess_name: str) -> None:
        if self._session_setup_done:
            return
        for raw_src, remote_dst in getattr(self.config, "bootstrap_uploads", ()) or ():
            optional = raw_src.startswith("?")
            clean_src = raw_src[1:].strip() if optional else raw_src.strip()
            src_path = Path(clean_src).expanduser().resolve()
            if not src_path.is_file():
                if optional:
                    continue
                raise FileNotFoundError(f"Colab bootstrap_uploads source missing: {src_path}")
            cp_boot = self._upload_file(
                sess_name,
                src_path,
                remote_dst,
                skip_if_matching_size=True,
            )
            if cp_boot.returncode != 0:
                raise RuntimeError(
                    f"Colab bootstrap upload ({src_path.name} -> {remote_dst}) failed on {sess_name}: "
                    f"{(cp_boot.stderr or cp_boot.stdout)[-400:]}"
                )
        if self.config.packages:
            cp_pkg = self._run_colab(
                ["install", "-s", sess_name, *self.config.packages],
                timeout_sec=max(300.0, float(self.config.timeout_sec)),
            )
            if cp_pkg.returncode != 0:
                raise RuntimeError(
                    f"Colab package install failed on {sess_name}: "
                    f"{(cp_pkg.stderr or cp_pkg.stdout)[-400:]}"
                )
        if self.config.setup_script.strip():
            cp_set = self._exec_inline_python(
                sess_name,
                "import subprocess, sys\n"
                f"cp = subprocess.run(['bash', '-lc', {self.config.setup_script!r}], text=True)\n"
                "sys.exit(cp.returncode)\n",
                timeout_sec=max(300.0, float(self.config.timeout_sec)),
            )
            if cp_set.returncode != 0:
                raise RuntimeError(
                    f"Colab setup_script failed on {sess_name}: "
                    f"{(cp_set.stderr or cp_set.stdout)[-400:]}"
                )
        self._session_setup_done = True

    def _execute_staged_dir(
        self,
        staging: Path,
        *,
        entry_point: str,
        timeout_sec: int,
        args: list[str] | None,
        env_overrides: dict[str, str] | None,
    ) -> SandboxResult:
        effective_timeout = max(1, int(timeout_sec or self.config.timeout_sec))
        task_id = f"task-{uuid.uuid4().hex[:8]}"
        bundle_local = self.workdir / f"_bundle_{task_id}.tar.gz"
        runner_local = self.workdir / f"_runner_{task_id}.py"
        bundle_remote = f"/content/_rc_bundle_{task_id}.tar.gz"
        remote_run_dir = f"{self.config.remote_workdir.rstrip('/')}/{task_id}"

        merged_env: dict[str, str] = {}
        for k, v in self.config.env_vars:
            if _SAFE_ENV_NAME.match(k):
                merged_env[k] = v
        for k, v in (env_overrides or {}).items():
            if _SAFE_ENV_NAME.match(k):
                merged_env[k] = str(v)

        with tarfile.open(bundle_local, "w:gz") as tf:
            for item in sorted(staging.rglob("*")):
                if "__pycache__" in item.parts or item.suffix in (".pyc", ".pyo"):
                    continue
                rel = item.relative_to(staging)
                tf.add(item, arcname=rel.as_posix(), recursive=False)

        runner_local.write_text(
            _build_remote_runner_source(
                bundle_remote_path=bundle_remote,
                remote_run_dir=remote_run_dir,
                entry_point=entry_point,
                args=list(args or []),
                env_vars=merged_env,
                timeout_sec=effective_timeout,
            ),
            encoding="utf-8",
        )

        t0 = time.monotonic()
        try:
            for attempt in range(2):
                try:
                    sess_name = self._ensure_session()
                except Exception as exc:  # noqa: BLE001
                    return SandboxResult(
                        returncode=-1,
                        stdout="",
                        stderr=str(exc),
                        elapsed_sec=time.monotonic() - t0,
                        metrics={},
                    )

                cp_up = self._upload_file(sess_name, bundle_local, bundle_remote)
                if cp_up.returncode != 0:
                    up_diag = f"{cp_up.stdout}\n{cp_up.stderr}".lower()
                    if attempt == 0 and any(tok in up_diag for tok in _SESSION_LOST_UPLOAD_TOKENS):
                        logger.warning(
                            "Colab session %s lost during upload (%s); re-provisioning...",
                            sess_name,
                            (cp_up.stderr or cp_up.stdout).strip()[-160:],
                        )
                        self._invalidate_dead_session()
                        continue
                    return SandboxResult(
                        returncode=-1,
                        stdout="",
                        stderr=f"Colab bundle upload failed: {(cp_up.stderr or cp_up.stdout)[-400:]}",
                        elapsed_sec=time.monotonic() - t0,
                        metrics={},
                    )

                try:
                    cp_exec = self._run_colab(
                        [
                            "exec",
                            "-s",
                            sess_name,
                            "--timeout",
                            str(float(self.config.idle_timeout_sec)),
                            "-f",
                            str(runner_local),
                        ],
                        timeout_sec=float(effective_timeout) + 90.0,
                    )
                except subprocess.TimeoutExpired:
                    elapsed = time.monotonic() - t0
                    if self._owns_session and not self.config.keep_alive:
                        self.close()
                    else:
                        try:
                            self._run_colab(["restart-kernel", "-s", sess_name], timeout_sec=30.0)
                        except Exception:  # noqa: BLE001
                            pass
                    return SandboxResult(
                        returncode=-1,
                        stdout="",
                        stderr=f"Colab execution exceeded outer timeout ({effective_timeout + 90}s)",
                        elapsed_sec=elapsed,
                        metrics={},
                        timed_out=True,
                    )

                elapsed = time.monotonic() - t0
                clean_stdout, meta = _clean_colab_stdout(cp_exec.stdout)
                if meta is None and cp_exec.returncode != 0:
                    exec_diag = f"{cp_exec.stdout}\n{cp_exec.stderr}".lower()
                    session_missing = (
                        f"session '{sess_name.lower()}' not found" in exec_diag
                        or any(tok in exec_diag for tok in _SESSION_LOST_EXEC_TOKENS)
                    )
                    if session_missing:
                        logger.warning(
                            "Colab session %s lost before/during exec; invalidating...",
                            sess_name,
                        )
                        self._invalidate_dead_session()
                        if attempt == 0:
                            continue
                    elif any(tok in exec_diag for tok in _KERNEL_CRASH_TOKENS):
                        cp_rk = self._run_colab(
                            ["restart-kernel", "-s", sess_name], timeout_sec=30.0
                        )
                        if cp_rk.returncode != 0:
                            self._invalidate_dead_session()

                if meta is not None:
                    rc = int(meta.get("returncode", cp_exec.returncode))
                    timed_out = bool(meta.get("timed_out", False))
                    remote_elapsed = float(meta.get("elapsed_sec", elapsed))
                else:
                    rc = cp_exec.returncode if cp_exec.returncode != 0 else -1
                    timed_out = False
                    remote_elapsed = elapsed

                metrics = parse_metrics(clean_stdout)
                return SandboxResult(
                    returncode=rc,
                    stdout=clean_stdout,
                    stderr=cp_exec.stderr,
                    elapsed_sec=remote_elapsed,
                    metrics=metrics,
                    timed_out=timed_out,
                )

            return SandboxResult(
                returncode=-1,
                stdout="",
                stderr="Colab session recovery exhausted retries",
                elapsed_sec=time.monotonic() - t0,
                metrics={},
            )
        finally:
            for tmp_fp in (bundle_local, runner_local):
                try:
                    if tmp_fp.exists():
                        tmp_fp.unlink()
                except OSError:
                    pass
            if not self.config.reuse_session:
                self.close()
