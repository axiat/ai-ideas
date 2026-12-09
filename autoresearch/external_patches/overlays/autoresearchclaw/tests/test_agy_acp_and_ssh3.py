"""Tests for native stdio ACP (`agy acp --stdio`), SshRemoteSandbox, ColabCliSandbox, ColabDriveSandbox, and Stage 15 stop."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

from researchclaw.config import ColabCliConfig, ColabDriveConfig, RCConfig, SshRemoteConfig
from researchclaw.experiment.colab_cli_sandbox import ColabCliSandbox
from researchclaw.experiment.colab_sandbox import ColabDriveSandbox
from researchclaw.experiment.ssh_sandbox import SshRemoteSandbox
from researchclaw.llm.acp_client import ACPClient, ACPConfig


def _write_fake_agy_acp(tmp_path: Path) -> Path:
    server_py = tmp_path / "fake_agy_acp.py"
    server_py.write_text(
        """
import json, os, sys

if os.environ.get("GEMINI_API_KEY"):
    sys.stderr.write("leaked GEMINI_API_KEY\\n")
    sys.exit(99)

active_model = "gemini-4-neon-high"
for line in sys.stdin:
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1, "agentInfo": {"name": "FakeAgy", "version": "1.5.24"}}}
        sys.stdout.write(json.dumps(resp) + "\\n")
        sys.stdout.flush()
    elif method == "session/new":
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "ses-123", "models": {"currentModelId": active_model}}}
        sys.stdout.write(json.dumps(resp) + "\\n")
        sys.stdout.flush()
    elif method == "session/set_model":
        active_model = params["modelId"]
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {}}) + "\\n")
        sys.stdout.flush()
    elif method == "session/prompt":
        text = params["prompt"][0]["text"]
        if "TRIGGER_PERM" in text:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": "srv-perm-1", "method": "session/request_permission", "params": {"sessionId": params["sessionId"]}}) + "\\n")
            sys.stdout.flush()
            perm_reply = json.loads(sys.stdin.readline())
            assert perm_reply["id"] == "srv-perm-1"
        reply = "OK" if "Confirm with: OK" in text else f"ECHO({active_model}): {text}"
        notif = {"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": params["sessionId"], "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}}}}
        sys.stdout.write(json.dumps(notif) + "\\n")
        done = {"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 50, "outputTokens": 12, "totalTokens": 62}}}
        sys.stdout.write(json.dumps(done) + "\\n")
        sys.stdout.flush()
    elif method == "session/close":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {}}) + "\\n")
        sys.stdout.flush()
""",
        encoding="utf-8",
    )
    wrapper = tmp_path / "agy"
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{server_py}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


def _write_fake_colab_cli(tmp_path: Path, *, unauthenticated: bool = False) -> tuple[Path, Path]:
    vm_root = tmp_path / "fake_colab_vm"
    vm_root.mkdir(parents=True, exist_ok=True)
    log_file = tmp_path / "fake_colab_calls.jsonl"
    script_py = tmp_path / "fake_colab_cli.py"
    script_py.write_text(
        f"""
import json, os, pathlib, shutil, subprocess, sys

VM_ROOT = pathlib.Path({str(vm_root)!r})
LOG_FILE = pathlib.Path({str(log_file)!r})
UNAUTH = {bool(unauthenticated)!r}

args = sys.argv[1:]
with LOG_FILE.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"args": args, "https_proxy": os.environ.get("HTTPS_PROXY", "")}}) + "\\n")

# Strip global options (--auth X, --config Y, --public-api, --no-public-api)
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

if UNAUTH:
    sys.stderr.write("To authorize colab-cli, visit this URL in any browser:\\n")
    _ = input("Enter the authorization code: ")
    sys.exit(1)

# Simulate unsolicited Colab CLI auto-update stdout banner on every command
sys.stdout.write("[colab] A new version of Colab CLI is available: 9.9.9 (current: 0.8.1)\\n")

if sub == "sessions":
    sys.stdout.write("[warm-1] ep-1 | Hardware: L4 | Shape: High-RAM | Variant: GPU\\n")
    sys.exit(0)

if sub == "usage":
    sys.stdout.write("Balance: 1984.5 compute units (AI Ultra)\\n")
    sys.exit(0)

if sub == "new":
    gpu = ""
    for i, tok in enumerate(rest):
        if tok == "--gpu" and i + 1 < len(rest):
            gpu = rest[i + 1]
    if gpu.upper() == "A100":
        sys.stderr.write("[colab] Allocation refused (precondition failed 412) for A100.\\n")
        sys.exit(1)
    sys.stderr.write(f"[colab] Provisioned {{gpu or 'CPU'}}\\n")
    sys.exit(0)

if sub == "install":
    sys.exit(0)

if sub == "upload":
    # upload -s <sess> <local> <remote>
    pos = []
    i = 0
    while i < len(rest):
        if rest[i] in ("-s", "--session"):
            i += 2
        else:
            pos.append(rest[i])
            i += 1
    local_p, remote_p = pathlib.Path(pos[0]), pos[1].lstrip("/")
    dst = VM_ROOT / remote_p
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(local_p, dst)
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
    code = pathlib.Path(f_path).read_text(encoding="utf-8")
    # Redirect /content inside fake VM to VM_ROOT / "content"
    content_dir = VM_ROOT / "content"
    content_dir.mkdir(parents=True, exist_ok=True)
    patched = code.replace("/content", str(content_dir))
    runner = VM_ROOT / "_exec_patched.py"
    runner.write_text(patched, encoding="utf-8")
    cp = subprocess.run([sys.executable, str(runner)], cwd=str(content_dir), text=True, capture_output=True)
    sys.stdout.write(cp.stdout)
    sys.stderr.write(cp.stderr)
    sys.exit(cp.returncode)

if sub in ("stop", "restart-kernel"):
    sys.exit(0)

sys.exit(2)
""",
        encoding="utf-8",
    )
    wrapper = tmp_path / "colab"
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{script_py}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper, log_file


def test_native_stdio_acp_client_roundtrip_and_model_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "must-not-leak")
    agy_bin = _write_fake_agy_acp(tmp_path)
    client = ACPClient(
        ACPConfig(
            agent=str(agy_bin),
            cwd=str(tmp_path),
            transport="stdio",
            model="gemini-4-neon-medium",
            timeout_sec=30,
        )
    )
    try:
        ok, detail = client.preflight()
        assert ok, detail
        r1 = client.chat([{"role": "user", "content": "Hello Autoresearch"}])
        assert "ECHO(gemini-4-neon-medium):" in r1.content
        assert "Hello Autoresearch" in r1.content
        assert r1.prompt_tokens == 50
        assert r1.completion_tokens == 12

        r2 = client.chat(
            [{"role": "user", "content": "TRIGGER_PERM Deep critique"}],
            model="gemini-4-carbon-high",
        )
        assert "ECHO(gemini-4-carbon-high):" in r2.content
        assert "TRIGGER_PERM Deep critique" in r2.content
    finally:
        client.close()


def test_ssh3_sandbox_disables_unshare_and_preserves_home_with_env_vars(tmp_path: Path) -> None:
    cfg = SshRemoteConfig(
        host="ssh3",
        user="qinning",
        remote_workdir="/mnt/bigdata/qinning/autoresearch/rc_runs",
        remote_python="/home/qinning/envs/robomme-official/bin/python",
        gpu_ids=(0,),
        isolate_network=False,
        override_home=False,
        env_vars=(
            ("HF_ENDPOINT", "https://hf-mirror.com"),
            ("XLA_PYTHON_CLIENT_PREALLOCATE", "false"),
        ),
    )
    sb = SshRemoteSandbox(cfg, tmp_path)
    cmd = sb._build_bare_exec_cmd(
        "/mnt/bigdata/qinning/autoresearch/rc_runs/rc-1",
        entry_point="main.py",
    )
    assert "unshare --net" not in cmd
    assert "HOME=" not in cmd
    assert "HF_ENDPOINT=https://hf-mirror.com" in cmd
    assert "XLA_PYTHON_CLIENT_PREALLOCATE=false" in cmd
    assert "/mnt/bigdata/qinning/autoresearch/rc_runs/rc-1" in cmd


def test_rc_config_loads_acp_stdio_colab_cli_and_stop_after_stage(tmp_path: Path) -> None:
    kb = tmp_path / "kb"
    kb.mkdir()
    cfg = RCConfig.from_dict(
        {
            "project": {"name": "autoresearch-colab", "mode": "full-auto"},
            "research": {"topic": "Autoresearch on Google Colab AI Ultra"},
            "runtime": {"timezone": "Asia/Shanghai", "stop_after_stage": 15},
            "notifications": {"channel": "console"},
            "knowledge_base": {"backend": "markdown", "root": "kb"},
            "llm": {
                "provider": "acp",
                "primary_model": "gemini-4-neon-high",
                "acp": {"agent": "agy", "transport": "stdio"},
            },
            "experiment": {
                "mode": "colab_cli",
                "metric_key": "proxy_score",
                "metric_direction": "maximize",
                "colab_cli": {
                    "gpu": "A100",
                    "gpu_fallbacks": ["L4", "T4"],
                    "high_mem": True,
                    "proxy_url": "http://127.0.0.1:7897",
                    "env_vars": {"XLA_PYTHON_CLIENT_PREALLOCATE": "false"},
                },
            },
        },
        project_root=tmp_path,
    )
    assert cfg.runtime.stop_after_stage == 15
    assert cfg.llm.acp.transport == "stdio"
    assert cfg.experiment.mode == "colab_cli"
    assert cfg.experiment.colab_cli.gpu == "A100"
    assert cfg.experiment.colab_cli.gpu_fallbacks == ("L4", "T4")
    assert cfg.experiment.colab_cli.high_mem is True
    assert cfg.experiment.colab_cli.proxy_url == "http://127.0.0.1:7897"
    assert dict(cfg.experiment.colab_cli.env_vars) == {"XLA_PYTHON_CLIENT_PREALLOCATE": "false"}


def test_colab_cli_sandbox_unauthenticated_does_not_hang(tmp_path: Path) -> None:
    unauth_bin, _ = _write_fake_colab_cli(tmp_path, unauthenticated=True)
    cfg = ColabCliConfig(
        colab_binary=str(unauth_bin),
        auto_proxy=False,
        proxy_url="http://127.0.0.1:7897",
    )
    ok, msg = ColabCliSandbox.check_colab_available(cfg)
    assert not ok
    assert "not yet authenticated" in msg
    assert "HTTPS_PROXY=http://127.0.0.1:7897 colab sessions" in msg


def test_colab_cli_sandbox_gpu_fallback_warm_reuse_and_teardown(tmp_path: Path) -> None:
    colab_bin, log_file = _write_fake_colab_cli(tmp_path, unauthenticated=False)
    cfg = ColabCliConfig(
        colab_binary=str(colab_bin),
        gpu="A100",
        gpu_fallbacks=("L4", "T4"),
        high_mem=True,
        reuse_session=True,
        auto_proxy=False,
        proxy_url="http://127.0.0.1:7897",
        env_vars=(("CUSTOM_FLAG", "ultra42"),),
    )

    ok, detail = ColabCliSandbox.check_colab_available(cfg)
    assert ok, detail
    usage = ColabCliSandbox.query_usage(cfg)
    assert usage["ok"] is True
    assert "1984.5 compute units" in str(usage["usage_text"])

    sb = ColabCliSandbox(cfg, tmp_path / "work")
    try:
        proj1 = tmp_path / "proj1"
        proj1.mkdir()
        (proj1 / "helper_mod.py").write_text("VAL = 0.875\n", encoding="utf-8")
        (proj1 / "main.py").write_text(
            "import os, helper_mod\n"
            "assert os.environ.get('CUSTOM_FLAG') == 'ultra42'\n"
            "print(f'proxy_score: {helper_mod.VAL:.6f}')\n",
            encoding="utf-8",
        )
        r1 = sb.run_project(proj1, entry_point="main.py", timeout_sec=30)
        assert r1.returncode == 0, r1.stderr
        assert "[colab]" not in r1.stdout
        assert pytest.approx(r1.metrics["proxy_score"], rel=1e-5) == 0.875

        # Second iteration edits helper_mod.py — must NOT hit stale sys.modules from iter 1
        # AND must reuse the warm session without calling `colab new` a second time!
        proj2 = tmp_path / "proj2"
        proj2.mkdir()
        (proj2 / "helper_mod.py").write_text("VAL = 0.942\n", encoding="utf-8")
        (proj2 / "main.py").write_text(
            "import helper_mod\nprint(f'proxy_score: {helper_mod.VAL:.6f}')\n",
            encoding="utf-8",
        )
        r2 = sb.run_project(proj2, entry_point="main.py", timeout_sec=30)
        assert r2.returncode == 0, r2.stderr
        assert pytest.approx(r2.metrics["proxy_score"], rel=1e-5) == 0.942
    finally:
        sb.close()

    calls = [json.loads(line)["args"] for line in log_file.read_text(encoding="utf-8").splitlines()]
    new_calls = [c for c in calls if "new" in c]
    stop_calls = [c for c in calls if "stop" in c]
    # 1 failed A100 attempt + 1 succeeded L4 fallback = 2 `new` calls total across 2 project runs
    assert len(new_calls) == 2
    assert any("A100" in c for c in new_calls)
    assert any("L4" in c for c in new_calls)
    assert len(stop_calls) == 1


def test_colab_drive_sandbox_atomic_ready_sentinel_and_delayed_result_sync(tmp_path: Path) -> None:
    drive_root = tmp_path / "FakeDrive"
    drive_root.mkdir()
    cfg = ColabDriveConfig(
        drive_root=str(drive_root),
        poll_interval_sec=1,
        timeout_sec=15,
        env_vars=(("DRIVE_ENV", "yes"),),
    )
    sb = ColabDriveSandbox(cfg, tmp_path / "drive_work")
    proj = tmp_path / "dproj"
    proj.mkdir()
    (proj / "main.py").write_text("print('proxy_score: 0.912')\n", encoding="utf-8")

    seen_spec: dict[str, object] = {}

    def _fake_drive_worker() -> None:
        pending = drive_root / "pending"
        done = drive_root / "done"
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if pending.is_dir():
                for td in list(pending.iterdir()):
                    if td.is_dir() and (td / "_READY").is_file():
                        spec = json.loads((td / "_rc_task_spec.json").read_text(encoding="utf-8"))
                        seen_spec.update(spec)
                        out_dir = done / td.name
                        out_dir.mkdir(parents=True, exist_ok=True)
                        import shutil
                        shutil.rmtree(td)
                        # Simulate Google Drive creating `done/<id>` 0.6s before `result.json` finishes syncing
                        time.sleep(0.6)
                        (out_dir / "result.json").write_text(
                            json.dumps({"returncode": 0, "stdout": "proxy_score: 0.912\n", "stderr": ""}),
                            encoding="utf-8",
                        )
                        return
            time.sleep(0.1)

    t = threading.Thread(target=_fake_drive_worker, daemon=True)
    t.start()
    res = sb.run_project(proj, entry_point="main.py", args=["--fast"], timeout_sec=10)
    t.join(timeout=5)
    assert res.returncode == 0, res.stderr
    assert pytest.approx(res.metrics["proxy_score"], rel=1e-5) == 0.912
    assert seen_spec.get("args") == ["--fast"]
    assert (seen_spec.get("env_vars") or {}).get("DRIVE_ENV") == "yes"

    # Verify partial mid-sync JSON bytes recover cleanly once atomic write completes
    done_partial = drive_root / "done" / "rc-partial1"
    done_partial.mkdir(parents=True, exist_ok=True)
    res_fp = done_partial / "result.json"
    res_fp.write_text('{"returncode": 0, "stdout": ', encoding="utf-8")

    def _finish_sync() -> None:
        time.sleep(0.35)
        res_fp.write_text(
            json.dumps({"returncode": 0, "stdout": "proxy_score: 0.955\n", "stderr": ""}),
            encoding="utf-8",
        )

    t2 = threading.Thread(target=_finish_sync, daemon=True)
    t2.start()
    partial_res = sb._collect_result(done_partial, 0.5)
    t2.join(timeout=3)
    assert partial_res.returncode == 0
    assert pytest.approx(partial_res.metrics["proxy_score"], rel=1e-5) == 0.955

    worker_out = tmp_path / "custom_worker.py"
    ColabDriveSandbox.write_worker_notebook(
        worker_out, colab_drive_root="/content/drive/MyDrive/autoresearch/custom_q"
    )
    assert "/content/drive/MyDrive/autoresearch/custom_q" in worker_out.read_text(encoding="utf-8")


def test_colab_cli_session_loss_recovery_chunked_bootstrap_and_keep_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import researchclaw.experiment.colab_cli_sandbox as ccs_mod

    # Lower chunk threshold to 1 KiB to exercise multi-chunk upload & remote assembly
    monkeypatch.setattr(ccs_mod, "_UPLOAD_CHUNK_BYTES", 1024)

    vm_gen = tmp_path / "vm_gen.txt"
    vm_gen.write_text("0", encoding="utf-8")
    dead_flag = tmp_path / "kill_active_vm.flag"
    log_file = tmp_path / "recovery_calls.jsonl"
    fake_py = tmp_path / "fake_colab_recovery.py"
    fake_py.write_text(
        f"""
import json, pathlib, shutil, subprocess, sys

ROOT = pathlib.Path({str(tmp_path)!r})
GEN_FP = pathlib.Path({str(vm_gen)!r})
DEAD_FP = pathlib.Path({str(dead_flag)!r})
LOG_FP = pathlib.Path({str(log_file)!r})

args = sys.argv[1:]
with LOG_FP.open("a", encoding="utf-8") as fh:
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

if sub == "sessions":
    sys.stdout.write("[colab] Pruned 1 stale local session(s).\\n")
    sys.exit(0)

if sub == "new":
    gen = int(GEN_FP.read_text(encoding="utf-8")) + 1
    GEN_FP.write_text(str(gen), encoding="utf-8")
    vm_dir = ROOT / f"vm_{{gen}}" / "content"
    if vm_dir.parent.exists():
        shutil.rmtree(vm_dir.parent)
    vm_dir.mkdir(parents=True, exist_ok=True)
    sys.exit(0)

if sub in ("stop", "restart-kernel", "install"):
    sys.exit(0)

gen = int(GEN_FP.read_text(encoding="utf-8"))
vm_content = ROOT / f"vm_{{gen}}" / "content"

if DEAD_FP.exists() and sub in ("upload", "exec"):
    DEAD_FP.unlink()
    sys.stderr.write("[colab] Session 'rc-warm' appears to be lost (404/401). Cleaning up.\\n")
    sys.exit(1)

if sub == "upload":
    pos = []
    i = 0
    while i < len(rest):
        if rest[i] in ("-s", "--session"):
            i += 2
        else:
            pos.append(rest[i])
            i += 1
    local_p = pathlib.Path(pos[0])
    rel_remote = pos[1].lstrip("/")
    if rel_remote.startswith("content/"):
        rel_remote = rel_remote[len("content/"):]
    dst = vm_content / rel_remote
    if not dst.parent.is_dir():
        sys.stdout.write("[colab] Upload failed: File or directory not found\\n")
        sys.exit(1)
    shutil.copy2(local_p, dst)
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
    code = pathlib.Path(f_path).read_text(encoding="utf-8").replace("/content", str(vm_content))
    rfile = ROOT / f"_exec_{{gen}}.py"
    rfile.write_text(code, encoding="utf-8")
    cp = subprocess.run([sys.executable, str(rfile)], cwd=str(vm_content), text=True, capture_output=True)
    sys.stdout.write(cp.stdout)
    sys.stderr.write(cp.stderr)
    sys.exit(cp.returncode)

sys.exit(2)
""",
        encoding="utf-8",
    )
    colab_bin = tmp_path / "colab_rec"
    colab_bin.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{fake_py}" "$@"\n', encoding="utf-8"
    )
    colab_bin.chmod(0o755)

    # Create a 3.2 KiB bootstrap payload (> 1 KiB chunk limit -> 4 chunks)
    boot_payload = tmp_path / "dataset_blob.bin"
    raw_bytes = (b"AI-ULTRA-COLAB-CHUNK-" * 170)[:3300]
    boot_payload.write_bytes(raw_bytes)

    kept_state = tmp_path / "kept_sessions.json"
    kept_state.write_text('{"rc": "alive"}\n', encoding="utf-8")

    cfg = ColabCliConfig(
        colab_binary=str(colab_bin),
        gpu="L4",
        gpu_fallbacks=("T4",),
        reuse_session=True,
        keep_alive=True,
        state_file=str(kept_state),
        auto_proxy=False,
        bootstrap_uploads=((str(boot_payload), "/content/datasets/nested/blob.bin"),),
        setup_script="test -f /content/datasets/nested/blob.bin",
    )

    sb = ColabCliSandbox(cfg, tmp_path / "work_rec")
    proj = tmp_path / "proj_rec"
    proj.mkdir()
    (proj / "main.py").write_text(
        "import pathlib\n"
        "content_root = pathlib.Path(__file__).resolve().parents[2]\n"
        "data = (content_root / 'datasets/nested/blob.bin').read_bytes()\n"
        f"assert len(data) == {len(raw_bytes)}, len(data)\n"
        "print('val_bpb: 0.880000')\n",
        encoding="utf-8",
    )
    try:
        r1 = sb.run_project(proj, entry_point="main.py", timeout_sec=30)
        assert r1.returncode == 0, r1.stderr
        assert pytest.approx(r1.metrics["val_bpb"], rel=1e-5) == 0.88

        # Simulate remote Colab VM expiring (404/401) between iter 1 and iter 2
        dead_flag.write_text("1", encoding="utf-8")
        r2 = sb.run_project(proj, entry_point="main.py", timeout_sec=30)
        assert r2.returncode == 0, r2.stderr
        assert pytest.approx(r2.metrics["val_bpb"], rel=1e-5) == 0.88
    finally:
        sb.close()

    # Verify session was re-provisioned onto vm_2 and keep_alive preserved state_file without calling stop
    assert int(vm_gen.read_text(encoding="utf-8")) == 2
    assert kept_state.is_file()
    calls = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
    assert not any("stop" in c for c in calls)
    assert sum(1 for c in calls if "_up_part_" in " ".join(c)) >= 8


def test_acp_stdio_drains_large_stderr_without_deadlock_and_surfaces_stderr_tail(
    tmp_path: Path,
) -> None:
    server_py = tmp_path / "noisy_agy_acp.py"
    server_py.write_text(
        """
import json, sys

# Emit >256 KiB on stderr during startup to exceed macOS 64 KiB pipe buffer
for idx in range(2200):
    sys.stderr.write(f"[agy-stderr-line-{idx:04d}] " + ("X" * 110) + "\\n")
sys.stderr.flush()

for line in sys.stdin:
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}}) + "\\n")
        sys.stdout.flush()
    elif method == "session/new":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "s-noisy", "models": {"currentModelId": "gemini-4-neon-high"}}}) + "\\n")
        sys.stdout.flush()
    elif method == "session/prompt":
        txt = params["prompt"][0]["text"]
        for k in range(1200):
            sys.stderr.write(f"[prompt-stderr-{k:04d}] " + ("Y" * 110) + "\\n")
        sys.stderr.flush()
        if "CRASH_WITH_STDERR" in txt:
            sys.stderr.write("FATAL_BACKEND_REASON: quota exhausted on neon\\n")
            sys.stderr.flush()
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": "backend error"}}) + "\\n")
            sys.stdout.flush()
            continue
        upd = {"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "s-noisy", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "DRAIN_OK"}}}}
        sys.stdout.write(json.dumps(upd) + "\\n")
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}}) + "\\n")
        sys.stdout.flush()
    elif method == "session/close":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {}}) + "\\n")
        sys.stdout.flush()
""",
        encoding="utf-8",
    )
    wrapper = tmp_path / "agy"
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{server_py}" "$@"\n', encoding="utf-8"
    )
    wrapper.chmod(0o755)

    client = ACPClient(
        ACPConfig(
            agent=str(wrapper),
            cwd=str(tmp_path),
            transport="stdio",
            model="gemini-4-neon-high",
            timeout_sec=15,
        )
    )
    try:
        resp = client.chat([{"role": "user", "content": "test large stderr"}])
        assert resp.content == "DRAIN_OK"
        assert len(client._stdio_stderr_tail) == 50

        with pytest.raises(RuntimeError, match="FATAL_BACKEND_REASON"):
            client.chat([{"role": "user", "content": "CRASH_WITH_STDERR"}])
    finally:
        client.close()


def test_colab_cli_session_name_validation_and_default_store_attach_without_keep_alive(
    tmp_path: Path,
) -> None:
    from researchclaw.experiment.colab_cli_sandbox import validate_colab_session_name

    for bad_name in ("foo/bar", "../escape", "colab", "COLAB", "?", ".", "..", "", "bad space", "x" * 65):
        with pytest.raises(ValueError):
            validate_colab_session_name(bad_name)
    assert validate_colab_session_name("my-warm_1.v2") == "my-warm_1.v2"

    vm_dir = tmp_path / "attached_vm" / "content"
    vm_dir.mkdir(parents=True)
    log_fp = tmp_path / "attach_calls.jsonl"
    fake_py = tmp_path / "fake_colab_attach.py"
    fake_py.write_text(
        f"""
import json, pathlib, shutil, subprocess, sys
VM = pathlib.Path({str(vm_dir)!r})
LOG = pathlib.Path({str(log_fp)!r})
args = sys.argv[1:]
with LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
has_custom_cfg = "--config" in args
idx = 0
while idx < len(args):
    if args[idx] in ("--auth", "--config", "-c", "--client-oauth-config"):
        idx += 2
    elif args[idx] in ("--public-api", "--no-public-api"):
        idx += 1
    else:
        break
sub = args[idx] if idx < len(args) else ""
rest = args[idx + 1:]
sys.stdout.write("[colab] Auto-update check banner mentioning [my-warm] in prose\\n")
if sub == "sessions":
    if has_custom_cfg:
        sys.stdout.write("[colab] No active sessions found on server.\\n")
    else:
        sys.stdout.write("[my-warm-other] ep-99 | Hardware: T4 | Shape: Standard | Variant: GPU\\n")
        sys.stdout.write("[my-warm] ep-42 | Hardware: A100 | Shape: High-RAM | Variant: GPU\\n")
    sys.exit(0)
if sub == "new":
    sys.stderr.write("ERROR: should have attached instead of calling new\\n")
    sys.exit(99)
if sub == "upload":
    pos = [rest[i] for i in range(len(rest)) if rest[i] not in ("-s", "--session") and (i == 0 or rest[i - 1] not in ("-s", "--session"))]
    dst = VM / pos[1].lstrip("/").removeprefix("content/")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pos[0], dst)
    sys.exit(0)
if sub == "exec":
    f_idx = rest.index("-f") + 1
    code = pathlib.Path(rest[f_idx]).read_text(encoding="utf-8").replace("/content", str(VM))
    rf = VM.parent / "_run.py"
    rf.write_text(code, encoding="utf-8")
    cp = subprocess.run([sys.executable, str(rf)], cwd=str(VM), text=True, capture_output=True)
    sys.stdout.write(cp.stdout)
    sys.stderr.write(cp.stderr)
    sys.exit(cp.returncode)
if sub == "stop":
    sys.exit(0)
sys.exit(2)
""",
        encoding="utf-8",
    )
    colab_bin = tmp_path / "colab_att"
    colab_bin.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{fake_py}" "$@"\n', encoding="utf-8"
    )
    colab_bin.chmod(0o755)

    # Even with keep_alive=False and state_file="", session_name="my-warm" must probe default store and attach!
    cfg = ColabCliConfig(
        colab_binary=str(colab_bin),
        session_name="my-warm",
        keep_alive=False,
        auto_proxy=False,
    )
    sb = ColabCliSandbox(cfg, tmp_path / "work_att")
    proj = tmp_path / "proj_att"
    proj.mkdir()
    (proj / "main.py").write_text("print('proxy_score: 0.961')\n", encoding="utf-8")
    try:
        res = sb.run_project(proj, entry_point="main.py", timeout_sec=20)
        assert res.returncode == 0, res.stderr
        assert pytest.approx(res.metrics["proxy_score"], rel=1e-5) == 0.961
        assert sb._owns_session is False
        assert sb._state_file is None
        assert sb._ephemeral_state_file is False
    finally:
        sb.close()

    calls = [json.loads(ln) for ln in log_fp.read_text(encoding="utf-8").splitlines()]
    assert not any("new" in c for c in calls)
    assert not any("stop" in c for c in calls)


def test_colab_cli_h100_high_mem_retry_a100_fallback_transient_upload_and_staged_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging
    import researchclaw.experiment.colab_cli_sandbox as ccs_mod

    caplog.set_level(logging.WARNING, logger="researchclaw.experiment.colab_cli_sandbox")
    monkeypatch.setattr(ccs_mod, "_UPLOAD_RETRY_BACKOFF_SEC", (0.01, 0.02))

    vm_dir = tmp_path / "h100_vm" / "content"
    vm_dir.mkdir(parents=True)
    log_fp = tmp_path / "h100_calls.jsonl"
    state_fp = tmp_path / "h100_state.json"
    upload_fail_counter = tmp_path / "up_fail_count.txt"
    upload_fail_counter.write_text("0", encoding="utf-8")
    expire_flag = tmp_path / "expire_owned.flag"

    fake_py = tmp_path / "fake_colab_h100.py"
    fake_py.write_text(
        f"""
import json, pathlib, shutil, subprocess, sys
VM = pathlib.Path({str(vm_dir)!r})
LOG = pathlib.Path({str(log_fp)!r})
UP_CNT = pathlib.Path({str(upload_fail_counter)!r})
EXP_FP = pathlib.Path({str(expire_flag)!r})
args = sys.argv[1:]
with LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
idx = 0
while idx < len(args):
    if args[idx] in ("--auth", "--config", "-c", "--client-oauth-config"):
        idx += 2
    elif args[idx] in ("--public-api", "--no-public-api"):
        idx += 1
    else:
        break
sub = args[idx] if idx < len(args) else ""
rest = args[idx + 1:]

if sub == "sessions":
    # Include a pre-existing [?] orphan and, when timeout simulated, a newly leaked [?] orphan
    sys.stdout.write("[?] ep-preexisting | Hardware: T4 | Shape: Standard | Variant: GPU\\n")
    if (VM.parent / "leaked_orphan.flag").exists():
        sys.stdout.write("[?] ep-leaked-timeout | Hardware: H100 | Shape: High-RAM | Variant: GPU\\n")
    if (VM.parent / "shared_alive.flag").exists():
        sys.stdout.write("[shared-s1] ep-shared | Hardware: A100 | Shape: High-RAM | Variant: GPU\\n")
    sys.exit(0)

if sub == "usage":
    sys.stdout.write("Current balance: 1842.75 compute units\\nUsage rate: 11.76/hr\\nActive assignments: 2\\n")
    sys.exit(0)

if sub == "new":
    gpu = rest[rest.index("--gpu") + 1] if "--gpu" in rest else "CPU"
    hm = "--high-mem" in rest
    if gpu == "H100" and hm:
        sys.stderr.write("[colab] Backend returned HTTP 503 while allocating H100; omit --high-mem.\\n")
        sys.exit(1)
    if gpu == "H100" and not hm:
        (VM.parent / "leaked_orphan.flag").write_text("1", encoding="utf-8")
        sys.stderr.write(
            "[colab] Allocation request for H100 timed out. "
            "Run `colab sessions` to check if an assignment succeeded on the server, "
            "or set COLAB_CLI_REQUEST_TIMEOUT to allow a longer wait.\\n"
        )
        sys.exit(1)
    if gpu == "A100":
        (VM.parent / "shared_alive.flag").write_text("1", encoding="utf-8")
        sys.exit(0)
    sys.exit(1)

if sub == "stop":
    if "ep-leaked-timeout" in rest:
        (VM.parent / "leaked_orphan.flag").unlink(missing_ok=True)
    sys.exit(0)

if EXP_FP.exists() and sub == "upload":
    EXP_FP.unlink()
    sys.stderr.write("[colab] Session appears to be lost (404).\\n")
    sys.exit(1)

if sub == "upload":
    n = int(UP_CNT.read_text(encoding="utf-8"))
    if n == 0:
        UP_CNT.write_text("1", encoding="utf-8")
        sys.stderr.write("[colab] Upload failed: 502 Bad Gateway (connection reset by peer)\\n")
        sys.exit(1)
    pos = [rest[i] for i in range(len(rest)) if rest[i] not in ("-s", "--session") and (i == 0 or rest[i - 1] not in ("-s", "--session"))]
    dst = VM / pos[1].lstrip("/").removeprefix("content/")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pos[0], dst)
    sys.exit(0)

if sub == "exec":
    # Simulate transient failure on very first setup_script run to test [MEDIUM-1] partial-bootstrap retry
    f_idx = rest.index("-f") + 1
    code = pathlib.Path(rest[f_idx]).read_text(encoding="utf-8")
    if "setup_marker_test" in code and not (VM.parent / "setup_failed_once.flag").exists():
        (VM.parent / "setup_failed_once.flag").write_text("1", encoding="utf-8")
        sys.stderr.write("transient setup_script failure\\n")
        sys.exit(1)
    patched = code.replace("/content", str(VM))
    rf = VM.parent / "_run.py"
    rf.write_text(patched, encoding="utf-8")
    cp = subprocess.run([sys.executable, str(rf)], cwd=str(VM), text=True, capture_output=True)
    sys.stdout.write(cp.stdout)
    sys.stderr.write(cp.stderr)
    sys.exit(cp.returncode)

sys.exit(2)
""",
        encoding="utf-8",
    )
    colab_bin = tmp_path / "colab_h100"
    colab_bin.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{fake_py}" "$@"\n', encoding="utf-8"
    )
    colab_bin.chmod(0o755)

    proxy_tar = tmp_path / "robomme-proxy.tar.gz"
    proxy_tar.write_bytes(b"STAGE-TARBALL-PAYLOAD-BYTES-12345")

    cfg = ColabCliConfig(
        colab_binary=str(colab_bin),
        gpu="H100",
        gpu_fallbacks=("L4", "T4"),
        high_mem=True,
        keep_alive=False,
        state_file=str(state_fp),
        auto_proxy=False,
        bootstrap_uploads=((str(proxy_tar), "/content/datasets/robomme-proxy.tar.gz"),),
        bootstrap_upload_markers=(
            ("/content/datasets/robomme-proxy.tar.gz", "/content/datasets/.robomme-proxy.staged"),
        ),
        setup_script=(
            "# setup_marker_test\n"
            "if [ -f /content/datasets/robomme-proxy.tar.gz ]; then "
            "wc -c < /content/datasets/robomme-proxy.tar.gz | tr -d '[:space:]' > /content/datasets/.robomme-proxy.staged && "
            "rm -f /content/datasets/robomme-proxy.tar.gz; fi"
        ),
    )

    usage = ColabCliSandbox.query_usage(cfg)
    assert usage["ok"] is True
    assert usage["current_balance"] == pytest.approx(1842.75)
    assert usage["usage_rate_hourly"] == pytest.approx(11.76)
    assert usage["active_assignments"] == 2

    sb = ColabCliSandbox(cfg, tmp_path / "work_h100")
    proj = tmp_path / "proj_h100"
    proj.mkdir()
    (proj / "main.py").write_text("print('proxy_score: 0.933')\n", encoding="utf-8")
    try:
        # Run 1 fails during first setup_script, leaving _active_session set with _session_setup_done=False
        r_fail = sb.run_project(proj, entry_point="main.py", timeout_sec=20)
        assert r_fail.returncode == -1
        assert sb._session_setup_done is False

        # Run 2 MUST re-run _run_session_bootstrap_once ([MEDIUM-1]) and succeed!
        r_ok = sb.run_project(proj, entry_point="main.py", timeout_sec=20)
        assert r_ok.returncode == 0, r_ok.stderr
        assert pytest.approx(r_ok.metrics["proxy_score"], rel=1e-5) == 0.933
        assert sb._session_setup_done is True

        # Trigger genuine 404 session expiry on owned session (keep_alive=False):
        # _invalidate_dead_session MUST run `colab stop -s <stale>` before re-provisioning ([HIGH-2])!
        expire_flag.write_text("1", encoding="utf-8")
        r_rec = sb.run_project(proj, entry_point="main.py", timeout_sec=20)
        assert r_rec.returncode == 0, r_rec.stderr
    finally:
        sb.close()

    # Second sandbox attaching to shared-s1 with `.robomme-proxy.staged` present MUST skip re-uploading proxy_tar ([HIGH-3])!
    cfg_shared = ColabCliConfig(
        colab_binary=str(colab_bin),
        session_name="shared-s1",
        keep_alive=True,
        auto_proxy=False,
        bootstrap_uploads=((str(proxy_tar), "/content/datasets/robomme-proxy.tar.gz"),),
        bootstrap_upload_markers=(
            ("/content/datasets/robomme-proxy.tar.gz", "/content/datasets/.robomme-proxy.staged"),
        ),
    )
    sb2 = ColabCliSandbox(cfg_shared, tmp_path / "work_shared2")
    try:
        r_sh = sb2.run_project(proj, entry_point="main.py", timeout_sec=20)
        assert r_sh.returncode == 0, r_sh.stderr
    finally:
        sb2.close()

    calls = [json.loads(ln) for ln in log_fp.read_text(encoding="utf-8").splitlines()]
    new_calls = [c for c in calls if "new" in c]
    # Verify H100(--high-mem) -> H100(no --high-mem) -> A100(--high-mem) BEFORE L4!
    assert "H100" in new_calls[0] and "--high-mem" in new_calls[0]
    assert "H100" in new_calls[1] and "--high-mem" not in new_calls[1]
    assert "A100" in new_calls[2]
    # Verify unowned [?] endpoints (both pre-existing and newly observed after timeout) are
    # NEVER auto-stopped (preventing killing concurrent/manual user VMs), while an actionable
    # manual cleanup warning IS logged for the newly observed endpoint!
    stop_calls = [c for c in calls if "stop" in c]
    assert not any("ep-leaked-timeout" in c for c in stop_calls)
    assert not any("ep-preexisting" in c for c in stop_calls)
    assert "ep-leaked-timeout" in caplog.text
    assert "colab stop -s ep-leaked-timeout" in caplog.text
    # Verify proxy_tar was uploaded ONLY once (first transient 502 retry + 1 succeeded upload = 2 CLI invocations, 0 on sb2!)
    proxy_uploads = [c for c in calls if "upload" in c and str(proxy_tar) in c]
    assert len(proxy_uploads) == 2


def test_colab_drive_worker_catch22_my_drive_guard_and_error_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from researchclaw.experiment.colab_sandbox import (
        COLAB_WORKER_TEMPLATE,
        resolve_colab_drive_queue_root,
    )

    # 1. `My Drive` root must never be polluted directly; appends `autoresearch/colab_queue`
    fake_my_drive = tmp_path / "GoogleDrive-drcxqn@gmail.com" / "My Drive"
    fake_my_drive.mkdir(parents=True)
    q_dir, mount = resolve_colab_drive_queue_root(fake_my_drive)
    assert q_dir == fake_my_drive.resolve() / "autoresearch" / "colab_queue"
    assert mount == fake_my_drive.resolve()

    sb = ColabDriveSandbox(ColabDriveConfig(drive_root=str(fake_my_drive)), tmp_path / "w")
    assert sb.drive_root == fake_my_drive.resolve() / "autoresearch" / "colab_queue"
    ok, detail = ColabDriveSandbox.check_drive_available(
        ColabDriveConfig(drive_root=str(fake_my_drive))
    )
    assert ok, detail

    # 2. `%run /content/colab_worker.py` must NOT treat `/content` as `DRIVE_ROOT`
    assert 'str(_FILE_PARENT).startswith("/content/drive/")' in COLAB_WORKER_TEMPLATE
    assert "setup_timeout = max(600," in COLAB_WORKER_TEMPLATE

    nb_path = tmp_path / "colab_worker.ipynb"
    ColabDriveSandbox.write_worker_ipynb(
        nb_path, colab_drive_root="/content/drive/MyDrive/autoresearch/colab_queue"
    )
    nb_obj = json.loads(nb_path.read_text(encoding="utf-8"))
    assert nb_obj["nbformat"] == 4
    assert len(nb_obj["cells"]) == 1

    # 3. Missing/corrupt result.json on error path MUST still clean up `task_done`!
    monkeypatch.setattr(ColabDriveSandbox, "_RESULT_SYNC_WINDOW_SEC", 0.4)
    broken_done = sb.done_dir / "rc-broken-task"
    broken_done.mkdir(parents=True)
    (broken_done / "result.json").write_text("{corrupt-json", encoding="utf-8")
    err_res = sb._collect_result(broken_done, 0.2)
    assert err_res.returncode == -1
    assert not broken_done.exists()

    # 4. Explicit non-matching email hint must NOT silently route into another Google account's Drive
    q_miss, m_miss = resolve_colab_drive_queue_root(
        "auto", home=tmp_path, account_hint="unmounted@usc.edu"
    )
    assert q_miss is None and m_miss is None
    ok_miss, _ = ColabDriveSandbox.check_drive_available(
        ColabDriveConfig(drive_root="unmounted@usc.edu")
    )
    assert not ok_miss


def test_colab_cli_orphan_snapshot_failure_never_stops_preexisting_vms_and_attached_dead_reprovision(
    tmp_path: Path,
) -> None:
    # Part 1: Failed pre-snapshot (`colab sessions` rc=1) followed by `colab new` timeout
    # MUST NOT kill pre-existing `[?]` browser/external Colab VMs!
    log1 = tmp_path / "snap_fail_calls.jsonl"
    sess_cnt = tmp_path / "sess_cnt.txt"
    sess_cnt.write_text("0", encoding="utf-8")
    fake1_py = tmp_path / "fake_snap_fail.py"
    fake1_py.write_text(
        f"""
import json, pathlib, sys
LOG = pathlib.Path({str(log1)!r})
CNT = pathlib.Path({str(sess_cnt)!r})
args = sys.argv[1:]
with LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
idx = 0
while idx < len(args):
    if args[idx] in ("--auth", "--config", "-c", "--client-oauth-config"):
        idx += 2
    elif args[idx] in ("--public-api", "--no-public-api"):
        idx += 1
    else:
        break
sub = args[idx] if idx < len(args) else ""
if sub == "sessions":
    n = int(CNT.read_text(encoding="utf-8"))
    CNT.write_text(str(n + 1), encoding="utf-8")
    if n == 0:
        sys.stderr.write("proxy transient 502\\n")
        sys.exit(1)
    sys.stdout.write("[?] m-s-user-browser-10hr | Hardware: A100 | Shape: High-RAM | Variant: GPU\\n")
    sys.exit(0)
if sub == "new":
    sys.stderr.write("[colab] Allocation request for A100 timed out.\\n")
    sys.exit(1)
if sub == "stop":
    sys.exit(0)
sys.exit(2)
""",
        encoding="utf-8",
    )
    bin1 = tmp_path / "colab_snap"
    bin1.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{fake1_py}" "$@"\n', encoding="utf-8"
    )
    bin1.chmod(0o755)

    sb1 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(bin1),
            gpu="A100",
            gpu_fallbacks=(),
            high_mem=False,
            auto_proxy=False,
        ),
        tmp_path / "w1",
    )
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "main.py").write_text("print('proxy_score: 0.91')\n", encoding="utf-8")
    try:
        r_fail = sb1.run_project(proj, entry_point="main.py", timeout_sec=15)
        assert r_fail.returncode == -1
    finally:
        sb1.close()
    calls1 = [json.loads(ln) for ln in log1.read_text(encoding="utf-8").splitlines()]
    assert not any("stop" in c for c in calls1), calls1

    # Part 2: Attached default-store session `my-warm` failing with 404 while still listed
    # in `colab sessions` MUST NOT re-attach to dead `my-warm` or stop `my-warm`; it must
    # allocate an isolated ephemeral `rc-*` session and clean up only that replacement VM!
    vm_ephem = tmp_path / "ephem_vm" / "content"
    vm_ephem.mkdir(parents=True)
    log2 = tmp_path / "reprov_calls.jsonl"
    fake2_py = tmp_path / "fake_reprov.py"
    fake2_py.write_text(
        f"""
import json, pathlib, shutil, subprocess, sys
VM = pathlib.Path({str(vm_ephem)!r})
LOG = pathlib.Path({str(log2)!r})
args = sys.argv[1:]
with LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
idx = 0
while idx < len(args):
    if args[idx] in ("--auth", "--config", "-c", "--client-oauth-config"):
        idx += 2
    elif args[idx] in ("--public-api", "--no-public-api"):
        idx += 1
    else:
        break
sub = args[idx] if idx < len(args) else ""
rest = args[idx + 1:]
sess = rest[rest.index("-s") + 1] if "-s" in rest else ""
if sub == "sessions":
    if "--config" not in args:
        # Stale `my-warm` still lingers on server list_assignments
        sys.stdout.write("[my-warm] ep-stale | Hardware: A100 | Shape: High-RAM | Variant: GPU\\n")
    else:
        sys.stdout.write("[colab] No active sessions found on server.\\n")
    sys.exit(0)
if sub == "new":
    assert sess != "my-warm" and sess.startswith("rc-"), sess
    assert "--config" in args
    sys.exit(0)
if sub == "upload":
    if sess == "my-warm":
        sys.stderr.write("[colab] Upload failed: 404 Client Error for runtime proxy\\n")
        sys.exit(1)
    pos = [rest[i] for i in range(len(rest)) if rest[i] not in ("-s", "--session") and (i == 0 or rest[i - 1] not in ("-s", "--session"))]
    dst = VM / pos[1].lstrip("/").removeprefix("content/")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pos[0], dst)
    sys.exit(0)
if sub == "exec":
    assert sess != "my-warm"
    f_idx = rest.index("-f") + 1
    code = pathlib.Path(rest[f_idx]).read_text(encoding="utf-8").replace("/content", str(VM))
    rf = VM.parent / "_run.py"
    rf.write_text(code, encoding="utf-8")
    cp = subprocess.run([sys.executable, str(rf)], cwd=str(VM), text=True, capture_output=True)
    sys.stdout.write(cp.stdout)
    sys.stderr.write(cp.stderr)
    sys.exit(cp.returncode)
if sub == "stop":
    sys.exit(0)
sys.exit(2)
""",
        encoding="utf-8",
    )
    bin2 = tmp_path / "colab_reprov"
    bin2.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{fake2_py}" "$@"\n', encoding="utf-8"
    )
    bin2.chmod(0o755)

    sb2 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(bin2),
            session_name="my-warm",
            keep_alive=False,
            auto_proxy=False,
        ),
        tmp_path / "w2",
    )
    try:
        r_ok = sb2.run_project(proj, entry_point="main.py", timeout_sec=20)
        assert r_ok.returncode == 0, r_ok.stderr
        assert pytest.approx(r_ok.metrics["proxy_score"], rel=1e-5) == 0.91
    finally:
        sb2.close()
    calls2 = [json.loads(ln) for ln in log2.read_text(encoding="utf-8").splitlines()]
    stop_targets = [c[c.index("-s") + 1] for c in calls2 if "stop" in c and "-s" in c]
    assert "my-warm" not in stop_targets
    assert len(stop_targets) == 1 and stop_targets[0].startswith("rc-")


def test_colab_cli_attached_session_recovery_with_keep_alive_and_explicit_state_file(
    tmp_path: Path,
) -> None:
    proj = tmp_path / "proj_att_rec"
    proj.mkdir()
    (proj / "main.py").write_text("print('proxy_score: 0.944')\n", encoding="utf-8")

    # Case A: keep_alive=True (default store + explicit state_file) — when attached `user-warm`
    # fails with 404, _ensure_session() MUST switch to `rc-<hex>` and NEVER run `colab new -s user-warm`.
    vm_ka = tmp_path / "vm_ka" / "content"
    vm_ka.mkdir(parents=True)
    log_ka = tmp_path / "ka_calls.jsonl"
    fake_ka = tmp_path / "fake_ka.py"
    fake_ka.write_text(
        f"""
import json, pathlib, shutil, subprocess, sys
VM = pathlib.Path({str(vm_ka)!r})
LOG = pathlib.Path({str(log_ka)!r})
args = sys.argv[1:]
with LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
idx = 0
while idx < len(args):
    if args[idx] in ("--auth", "--config", "-c", "--client-oauth-config"):
        idx += 2
    elif args[idx] in ("--public-api", "--no-public-api"):
        idx += 1
    else:
        break
sub = args[idx] if idx < len(args) else ""
rest = args[idx + 1:]
sess = rest[rest.index("-s") + 1] if "-s" in rest else ""
if sub == "sessions":
    sys.stdout.write("[user-warm] ep-dead | Hardware: A100 | Shape: High-RAM | Variant: GPU\\n")
    sys.exit(0)
if sub == "new":
    if sess == "user-warm":
        sys.stderr.write("FATAL: overwrote user-warm session!\\n")
        sys.exit(99)
    sys.exit(0)
if sub == "upload":
    if sess == "user-warm":
        sys.stderr.write("[colab] Upload failed: 404 Client Error for runtime proxy\\n")
        sys.exit(1)
    pos = [rest[i] for i in range(len(rest)) if rest[i] not in ("-s", "--session") and (i == 0 or rest[i - 1] not in ("-s", "--session"))]
    dst = VM / pos[1].lstrip("/").removeprefix("content/")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pos[0], dst)
    sys.exit(0)
if sub == "exec":
    if sess == "user-warm":
        sys.stderr.write("[colab] 404 Client Error: Session 'user-warm' appears to be lost\\n")
        sys.exit(1)
    assert sess.startswith("rc-") and sess != "user-warm", sess
    f_idx = rest.index("-f") + 1
    code = pathlib.Path(rest[f_idx]).read_text(encoding="utf-8").replace("/content", str(VM))
    rf = VM.parent / "_run.py"
    rf.write_text(code, encoding="utf-8")
    cp = subprocess.run([sys.executable, str(rf)], cwd=str(VM), text=True, capture_output=True)
    sys.stdout.write(cp.stdout)
    sys.stderr.write(cp.stderr)
    sys.exit(cp.returncode)
if sub == "stop":
    sys.exit(0)
sys.exit(2)
""",
        encoding="utf-8",
    )
    bin_ka = tmp_path / "colab_ka"
    bin_ka.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{fake_ka}" "$@"\n', encoding="utf-8"
    )
    bin_ka.chmod(0o755)

    boot_tar = tmp_path / "robomme-proxy.tar.gz"
    boot_tar.write_bytes(b"proxy-tarball-payload")

    sb_ka = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(bin_ka),
            session_name="user-warm",
            keep_alive=True,
            auto_proxy=False,
            bootstrap_uploads=((f"?{boot_tar}", "/content/datasets/robomme-proxy.tar.gz"),),
            setup_script="test -f /content/datasets/robomme-proxy.tar.gz",
        ),
        tmp_path / "w_ka",
    )
    try:
        r_ka = sb_ka.run_project(proj, entry_point="main.py", timeout_sec=20)
        assert r_ka.returncode == 0, r_ka.stderr
        assert pytest.approx(r_ka.metrics["proxy_score"], rel=1e-5) == 0.944
        assert sb_ka._active_session is not None and sb_ka._active_session.startswith("rc-")
    finally:
        sb_ka.close()

    ka_calls = [json.loads(ln) for ln in log_ka.read_text(encoding="utf-8").splitlines()]
    ka_new_targets = [c[c.index("-s") + 1] for c in ka_calls if "new" in c and "-s" in c]
    assert len(ka_new_targets) == 1 and ka_new_targets[0].startswith("rc-")
    assert "user-warm" not in ka_new_targets
    assert not any("stop" in c for c in ka_calls)

    # Case B: keep_alive=False AND explicit user state_file — recovery MUST switch to an
    # ephemeral state file + `rc-<hex>`, stop `rc-<hex>` via that ephemeral file on close(),
    # and leave the user's `state_file` completely untouched!
    user_state = tmp_path / "user_sessions.json"
    original_state_bytes = b'{"sessions": {"user-warm": "ep-user-123"}}\n'
    user_state.write_bytes(original_state_bytes)
    vm_sf = tmp_path / "vm_sf" / "content"
    vm_sf.mkdir(parents=True)
    log_sf = tmp_path / "sf_calls.jsonl"
    fake_sf = tmp_path / "fake_sf.py"
    fake_sf.write_text(
        f"""
import json, pathlib, shutil, subprocess, sys
VM = pathlib.Path({str(vm_sf)!r})
LOG = pathlib.Path({str(log_sf)!r})
USER_SF = str(pathlib.Path({str(user_state)!r}).resolve())
args = sys.argv[1:]
with LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
cfg_arg = ""
idx = 0
while idx < len(args):
    if args[idx] in ("--config", "-c"):
        cfg_arg = str(pathlib.Path(args[idx + 1]).resolve())
        idx += 2
    elif args[idx] in ("--auth", "--client-oauth-config"):
        idx += 2
    elif args[idx] in ("--public-api", "--no-public-api"):
        idx += 1
    else:
        break
sub = args[idx] if idx < len(args) else ""
rest = args[idx + 1:]
sess = rest[rest.index("-s") + 1] if "-s" in rest else ""
if sub == "sessions":
    if cfg_arg == USER_SF:
        sys.stdout.write("[user-warm] ep-user-123 | Hardware: A100 | Shape: High-RAM | Variant: GPU\\n")
    else:
        sys.stdout.write("[colab] No active sessions found on server.\\n")
    sys.exit(0)
if sub == "new":
    assert sess.startswith("rc-") and sess != "user-warm", sess
    assert cfg_arg and cfg_arg != USER_SF, cfg_arg
    pathlib.Path(cfg_arg).write_text(json.dumps({{"ephemeral": sess}}), encoding="utf-8")
    sys.exit(0)
if sub == "upload":
    if sess == "user-warm":
        sys.stderr.write("[colab] Upload failed: 404 Client Error for runtime proxy\\n")
        sys.exit(1)
    assert cfg_arg and cfg_arg != USER_SF, cfg_arg
    pos = [rest[i] for i in range(len(rest)) if rest[i] not in ("-s", "--session") and (i == 0 or rest[i - 1] not in ("-s", "--session"))]
    dst = VM / pos[1].lstrip("/").removeprefix("content/")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pos[0], dst)
    sys.exit(0)
if sub == "exec":
    if sess == "user-warm":
        sys.stderr.write("[colab] 404 Client Error: Session 'user-warm' appears to be lost\\n")
        sys.exit(1)
    assert sess.startswith("rc-") and cfg_arg != USER_SF
    f_idx = rest.index("-f") + 1
    code = pathlib.Path(rest[f_idx]).read_text(encoding="utf-8").replace("/content", str(VM))
    rf = VM.parent / "_run.py"
    rf.write_text(code, encoding="utf-8")
    cp = subprocess.run([sys.executable, str(rf)], cwd=str(VM), text=True, capture_output=True)
    sys.stdout.write(cp.stdout)
    sys.stderr.write(cp.stderr)
    sys.exit(cp.returncode)
if sub == "stop":
    assert sess.startswith("rc-") and sess != "user-warm", sess
    assert cfg_arg and cfg_arg != USER_SF, cfg_arg
    sys.exit(0)
sys.exit(2)
""",
        encoding="utf-8",
    )
    bin_sf = tmp_path / "colab_sf"
    bin_sf.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{fake_sf}" "$@"\n', encoding="utf-8"
    )
    bin_sf.chmod(0o755)

    sb_sf = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(bin_sf),
            session_name="user-warm",
            keep_alive=False,
            state_file=str(user_state),
            auto_proxy=False,
            bootstrap_uploads=((f"?{boot_tar}", "/content/datasets/robomme-proxy.tar.gz"),),
            setup_script="test -f /content/datasets/robomme-proxy.tar.gz",
        ),
        tmp_path / "w_sf",
    )
    ephemeral_path: Path | None = None
    try:
        r_sf = sb_sf.run_project(proj, entry_point="main.py", timeout_sec=20)
        assert r_sf.returncode == 0, r_sf.stderr
        assert pytest.approx(r_sf.metrics["proxy_score"], rel=1e-5) == 0.944
        assert sb_sf._ephemeral_state_file is True
        ephemeral_path = sb_sf._state_file
        assert ephemeral_path is not None and ephemeral_path != user_state.resolve()
    finally:
        sb_sf.close()

    assert user_state.read_bytes() == original_state_bytes
    assert ephemeral_path is not None and not ephemeral_path.exists()
    sf_calls = [json.loads(ln) for ln in log_sf.read_text(encoding="utf-8").splitlines()]
    sf_stops = [c[c.index("-s") + 1] for c in sf_calls if "stop" in c and "-s" in c]
    assert len(sf_stops) == 1 and sf_stops[0].startswith("rc-")


def test_acp_stdio_rpc_timeout_terminates_child_and_filters_session_update_by_session_id(
    tmp_path: Path,
) -> None:
    import os

    pids_file = tmp_path / "spawned_pids.txt"
    server_py = tmp_path / "timeout_and_filter_agy.py"
    server_py.write_text(
        f"""
import json, os, pathlib, sys, time

with pathlib.Path({str(pids_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(f"{{os.getpid()}}\\n")

sess_counter = 0
for line in sys.stdin:
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {{}}
    if method == "initialize":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"protocolVersion": 1}}}}) + "\\n")
        sys.stdout.flush()
    elif method == "session/new":
        sess_counter += 1
        sid = f"ses-{{os.getpid()}}-{{sess_counter}}"
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": sid, "models": {{"currentModelId": "gemini-4-neon-high"}}}}}}) + "\\n")
        sys.stdout.flush()
    elif method == "session/prompt":
        txt = params["prompt"][0]["text"]
        sid = params["sessionId"]
        if "HANG_FOREVER" in txt:
            sys.stderr.write("hung_backend_diag_marker\\n")
            sys.stderr.flush()
            time.sleep(60)
            continue
        # Emit mismatched sessionId and missing-sessionId chunks BEFORE the valid chunk
        for bad_params in (
            {{"sessionId": "stale-foreign-sid", "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "POISON_FOREIGN "}}}}}},
            {{"update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "POISON_MISSING_SID "}}}}}},
        ):
            sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "method": "session/update", "params": bad_params}}) + "\\n")
        good_params = {{"sessionId": sid, "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "ISOLATED_CLEAN_OK"}}}}}}
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "method": "session/update", "params": good_params}}) + "\\n")
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn"}}}}) + "\\n")
        sys.stdout.flush()
    elif method == "session/close":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{}}}}) + "\\n")
        sys.stdout.flush()
""",
        encoding="utf-8",
    )
    wrapper = tmp_path / "agy"
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{server_py}" "$@"\n', encoding="utf-8"
    )
    wrapper.chmod(0o755)

    client = ACPClient(
        ACPConfig(
            agent=str(wrapper),
            cwd=str(tmp_path),
            transport="stdio",
            model="gemini-4-neon-high",
            timeout_sec=1,
            keep_session=True,
        )
    )
    try:
        with pytest.raises(RuntimeError, match=r"ACP stdio session/prompt timed out.*hung_backend_diag_marker"):
            client.chat([{"role": "user", "content": "HANG_FOREVER"}])

        # Hung child must have been closed and terminated immediately on timeout
        assert client._stdio_proc is None
        assert client._stdio_queue is None
        first_pids = [
            int(p) for p in pids_file.read_text(encoding="utf-8").splitlines() if p.strip()
        ]
        assert len(first_pids) == 1
        with pytest.raises(ProcessLookupError):
            os.kill(first_pids[0], 0)

        # Next call on the same client spawns a fresh process and filters foreign sessionId chunks
        client.config.timeout_sec = 15
        resp = client.chat([{"role": "user", "content": "VERIFY_SESSION_ID_FILTER"}])
        assert resp.content == "ISOLATED_CLEAN_OK"
        all_pids = [
            int(p) for p in pids_file.read_text(encoding="utf-8").splitlines() if p.strip()
        ]
        assert len(all_pids) == 2 and all_pids[1] != first_pids[0]
    finally:
        client.close()

    # Also verify a frozen child with unread stdin and a full 64 KiB OS pipe buffer
    # never deadlocks `_stdio_rpc` (>64 KiB prompt write) or `close()` (`session/close` write),
    # and flushes `_stdio_queue`.
    import threading

    frozen_srv = tmp_path / "frozen_full_pipe_agy.py"
    frozen_srv.write_text(
        """
import json, sys, time

for _ in range(2):
    ln = sys.stdin.readline()
    m = json.loads(ln)
    mid, meth = m.get("id"), m.get("method")
    if meth == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}}) + "\\n")
    elif meth == "session/new":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "s-frozen", "models": {"currentModelId": "gemini-4-neon-high"}}}) + "\\n")
    sys.stdout.flush()
sys.stderr.write("frozen_unread_stdin_marker\\n")
sys.stderr.flush()
time.sleep(120)
""",
        encoding="utf-8",
    )
    frozen_bin = tmp_path / "agy_frozen"
    frozen_bin.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{frozen_srv}" "$@"\n', encoding="utf-8"
    )
    frozen_bin.chmod(0o755)

    frozen_client = ACPClient(
        ACPConfig(
            agent=str(frozen_bin),
            cwd=str(tmp_path),
            transport="stdio",
            model="gemini-4-neon-high",
            timeout_sec=1,
            keep_session=True,
        )
    )
    frozen_client._ensure_stdio_session(model="gemini-4-neon-high")
    held_queue = frozen_client._stdio_queue
    assert held_queue is not None
    held_queue.put("stale_unconsumed_frame")

    done_ev = threading.Event()
    caught_err: list[BaseException] = []

    def _invoke_large_prompt() -> None:
        try:
            frozen_client.chat([{"role": "user", "content": "Z" * 80_000}])
        except BaseException as exc:  # noqa: BLE001
            caught_err.append(exc)
        finally:
            done_ev.set()

    worker = threading.Thread(target=_invoke_large_prompt, daemon=True)
    worker.start()
    assert done_ev.wait(timeout=4.0), "ACPClient hung on full 64 KiB OS stdin pipe!"
    assert len(caught_err) == 1 and isinstance(caught_err[0], RuntimeError)
    assert "ACP stdio session/prompt timed out" in str(caught_err[0])
    assert "frozen_unread_stdin_marker" in str(caught_err[0])
    assert frozen_client._stdio_proc is None
    assert frozen_client._stdio_queue is None
    assert held_queue.empty()


def test_colab_cli_timeout_reconcile_only_stops_owned_session_and_preserves_state_on_stop_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    caplog.set_level(logging.INFO, logger="researchclaw.experiment.colab_cli_sandbox")

    # Part 1: Under default ephemeral state file, when `colab new` times out AFTER writing
    # our named session to our store while a concurrent unrelated `[?]` VM ALSO appears,
    # ONLY our provably owned named session is stopped; the `[?]` VM is untouched.
    log_p1 = tmp_path / "p1_calls.jsonl"
    owned_saved = tmp_path / "owned_saved.txt"
    fake_p1 = tmp_path / "fake_p1.py"
    fake_p1.write_text(
        f"""
import json, pathlib, sys
LOG = pathlib.Path({str(log_p1)!r})
OWNED = pathlib.Path({str(owned_saved)!r})
args = sys.argv[1:]
with LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
idx = 0
while idx < len(args):
    if args[idx] in ("--auth", "--config", "-c", "--client-oauth-config"):
        idx += 2
    elif args[idx] in ("--public-api", "--no-public-api"):
        idx += 1
    else:
        break
sub = args[idx] if idx < len(args) else ""
rest = args[idx + 1:]
sess = rest[rest.index("-s") + 1] if "-s" in rest else ""
if sub == "sessions":
    sys.stdout.write("[?] ep-user-concurrent-h100 | Hardware: H100 | Shape: High-RAM | Variant: GPU\\n")
    if OWNED.exists():
        saved = OWNED.read_text(encoding="utf-8").strip()
        if saved:
            sys.stdout.write(f"[{{saved}}] ep-owned-saved | Hardware: H100 | Shape: High-RAM | Variant: GPU\\n")
    sys.exit(0)
if sub == "new":
    OWNED.write_text(sess, encoding="utf-8")
    sys.stderr.write("[colab] Allocation request for H100 timed out.\\n")
    sys.exit(1)
if sub == "stop":
    if OWNED.exists() and OWNED.read_text(encoding="utf-8").strip() == sess:
        OWNED.unlink()
    sys.exit(0)
sys.exit(2)
""",
        encoding="utf-8",
    )
    bin_p1 = tmp_path / "colab_p1"
    bin_p1.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{fake_p1}" "$@"\n', encoding="utf-8"
    )
    bin_p1.chmod(0o755)

    sb1 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(bin_p1),
            gpu="H100",
            gpu_fallbacks=(),
            high_mem=False,
            auto_proxy=False,
        ),
        tmp_path / "w_p1",
    )
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "main.py").write_text("print('proxy_score: 0.91')\n", encoding="utf-8")
    try:
        r_fail = sb1.run_project(proj, entry_point="main.py", timeout_sec=15)
        assert r_fail.returncode == -1
    finally:
        sb1.close()
    calls_p1 = [json.loads(ln) for ln in log_p1.read_text(encoding="utf-8").splitlines()]
    stop_targets_p1 = [c[c.index("-s") + 1] for c in calls_p1 if "stop" in c and "-s" in c]
    assert len(stop_targets_p1) == 1 and stop_targets_p1[0].startswith("rc-")
    assert "ep-user-concurrent-h100" not in stop_targets_p1

    # Part 2: Failed `colab stop` in `close()` MUST log warning (not "Stopped Colab session"),
    # preserve ephemeral state file, and retry on the next `close()` call!
    vm_p2 = tmp_path / "vm_p2" / "content"
    vm_p2.mkdir(parents=True)
    stop_fail_flag = tmp_path / "fail_stop_once.flag"
    stop_fail_flag.write_text("1", encoding="utf-8")
    log_p2 = tmp_path / "p2_calls.jsonl"
    fake_p2 = tmp_path / "fake_p2.py"
    fake_p2.write_text(
        f"""
import json, pathlib, shutil, subprocess, sys
VM = pathlib.Path({str(vm_p2)!r})
FAIL_STOP = pathlib.Path({str(stop_fail_flag)!r})
LOG = pathlib.Path({str(log_p2)!r})
args = sys.argv[1:]
with LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
cfg_arg = ""
idx = 0
while idx < len(args):
    if args[idx] in ("--config", "-c"):
        cfg_arg = args[idx + 1]
        idx += 2
    elif args[idx] in ("--auth", "--client-oauth-config"):
        idx += 2
    elif args[idx] in ("--public-api", "--no-public-api"):
        idx += 1
    else:
        break
sub = args[idx] if idx < len(args) else ""
rest = args[idx + 1:]
sess = rest[rest.index("-s") + 1] if "-s" in rest else ""
if sub == "sessions":
    sys.stdout.write("[colab] No active sessions found on server.\\n")
    sys.exit(0)
if sub == "new":
    if cfg_arg:
        pathlib.Path(cfg_arg).write_text(json.dumps({{sess: {{"endpoint": "ep-p2"}}}}), encoding="utf-8")
    sys.exit(0)
if sub == "upload":
    pos = [rest[i] for i in range(len(rest)) if rest[i] not in ("-s", "--session") and (i == 0 or rest[i - 1] not in ("-s", "--session"))]
    dst = VM / pos[1].lstrip("/").removeprefix("content/")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pos[0], dst)
    sys.exit(0)
if sub == "exec":
    f_idx = rest.index("-f") + 1
    code = pathlib.Path(rest[f_idx]).read_text(encoding="utf-8").replace("/content", str(VM))
    rf = VM.parent / "_run.py"
    rf.write_text(code, encoding="utf-8")
    cp = subprocess.run([sys.executable, str(rf)], cwd=str(VM), text=True, capture_output=True)
    sys.stdout.write(cp.stdout)
    sys.stderr.write(cp.stderr)
    sys.exit(cp.returncode)
if sub == "stop":
    if sess == "already-gone":
        sys.stderr.write("[colab] Session 'already-gone' not found.\\n")
        sys.exit(1)
    if FAIL_STOP.exists():
        FAIL_STOP.unlink()
        sys.stderr.write("[colab] 502 Bad Gateway while unassigning runtime\\n")
        sys.exit(1)
    sys.exit(0)
sys.exit(2)
""",
        encoding="utf-8",
    )
    bin_p2 = tmp_path / "colab_p2"
    bin_p2.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{fake_p2}" "$@"\n', encoding="utf-8"
    )
    bin_p2.chmod(0o755)

    cfg_p2 = ColabCliConfig(
        colab_binary=str(bin_p2),
        gpu="L4",
        gpu_fallbacks=(),
        high_mem=False,
        keep_alive=False,
        auto_proxy=False,
    )
    sb2 = ColabCliSandbox(cfg_p2, tmp_path / "w_p2")
    res2 = sb2.run_project(proj, entry_point="main.py", timeout_sec=20)
    assert res2.returncode == 0
    ephem_sf = sb2._state_file
    assert ephem_sf is not None and ephem_sf.is_file()
    caplog.clear()

    # First close fails with 502 -> state file preserved, warning emitted, NOT logged as Stopped
    sb2.close()
    assert ephem_sf.is_file()
    assert len(sb2._pending_stop_sessions) == 1
    assert "Failed to stop Colab session" in caplog.text
    assert "Stopped Colab session" not in caplog.text

    # Second close retries -> succeeds and removes ephemeral state file
    caplog.clear()
    sb2.close()
    assert not ephem_sf.exists()
    assert sb2._pending_stop_sessions == []
    assert "Stopped Colab session" in caplog.text

    # Verify stop_named_session returns True for already-absent session (including unassign 404 without numeric code) and False on 502 failure
    assert ColabCliSandbox.stop_named_session(cfg_p2, "already-gone") is True
    stop_fail_flag.write_text("1", encoding="utf-8")
    assert ColabCliSandbox.stop_named_session(cfg_p2, "still-live") is False

    from researchclaw.experiment.colab_cli_sandbox import _is_session_already_gone

    assert _is_session_already_gone(
        "s1",
        "colabrequesterror: failed to issue request get https://colab.research.google.com/tun/m/unassign/m-s-abc: not found",
    )
    assert not _is_session_already_gone("s1", "[colab] 502 bad gateway while unassigning runtime")

    # Part 3: Timed-out `colab new` whose stop FAILS MUST rotate `sess_name` before GPU fallback
    # so the unstopped handle in the state file is NEVER overwritten, AND `close()` MUST still
    # retry `_pending_stop_sessions` even when `keep_alive=True`!
    log_p3 = tmp_path / "p3_calls.jsonl"
    store_p3 = tmp_path / "p3_store.json"
    fail_stop_p3 = tmp_path / "p3_fail_stop_once.flag"
    fail_stop_p3.write_text("1", encoding="utf-8")
    vm_p3 = tmp_path / "vm_p3" / "content"
    vm_p3.mkdir(parents=True)
    fake_p3 = tmp_path / "fake_p3.py"
    fake_p3.write_text(
        f"""
import json, pathlib, shutil, subprocess, sys
LOG = pathlib.Path({str(log_p3)!r})
STORE = pathlib.Path({str(store_p3)!r})
FAIL_STOP = pathlib.Path({str(fail_stop_p3)!r})
VM = pathlib.Path({str(vm_p3)!r})
args = sys.argv[1:]
with LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
idx = 0
while idx < len(args):
    if args[idx] in ("--auth", "--config", "-c", "--client-oauth-config"):
        idx += 2
    elif args[idx] in ("--public-api", "--no-public-api"):
        idx += 1
    else:
        break
sub = args[idx] if idx < len(args) else ""
rest = args[idx + 1:]
sess = rest[rest.index("-s") + 1] if "-s" in rest else ""
data = json.loads(STORE.read_text(encoding="utf-8")) if STORE.exists() else {{}}
if sub == "sessions":
    # Also include an unrelated concurrent T4 [?] VM; requesting H100 must NOT warn about T4
    sys.stdout.write("[?] ep-unrelated-t4 | Hardware: T4 | Shape: Standard | Variant: GPU\\n")
    for name, ep in data.items():
        sys.stdout.write(f"[{{name}}] {{ep}} | Hardware: H100 | Shape: High-RAM | Variant: GPU\\n")
    sys.exit(0)
if sub == "new":
    gpu = rest[rest.index("--gpu") + 1] if "--gpu" in rest else "CPU"
    if gpu == "H100":
        data[sess] = "ep-timed-out-h100"
        STORE.write_text(json.dumps(data), encoding="utf-8")
        sys.stderr.write("[colab] Allocation request for H100 timed out.\\n")
        sys.exit(1)
    assert sess not in data, f"FATAL: reused unstopped session name {{sess}}!"
    data[sess] = f"ep-ok-{{gpu}}"
    STORE.write_text(json.dumps(data), encoding="utf-8")
    sys.exit(0)
if sub == "upload":
    pos = [rest[i] for i in range(len(rest)) if rest[i] not in ("-s", "--session") and (i == 0 or rest[i - 1] not in ("-s", "--session"))]
    dst = VM / pos[1].lstrip("/").removeprefix("content/")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pos[0], dst)
    sys.exit(0)
if sub == "exec":
    f_idx = rest.index("-f") + 1
    code = pathlib.Path(rest[f_idx]).read_text(encoding="utf-8").replace("/content", str(VM))
    rf = VM.parent / "_run.py"
    rf.write_text(code, encoding="utf-8")
    cp = subprocess.run([sys.executable, str(rf)], cwd=str(VM), text=True, capture_output=True)
    sys.stdout.write(cp.stdout)
    sys.stderr.write(cp.stderr)
    sys.exit(cp.returncode)
if sub == "stop":
    if FAIL_STOP.exists():
        FAIL_STOP.unlink()
        sys.stderr.write("[colab] 503 Service Unavailable\\n")
        sys.exit(1)
    data.pop(sess, None)
    STORE.write_text(json.dumps(data), encoding="utf-8")
    sys.exit(0)
sys.exit(2)
""",
        encoding="utf-8",
    )
    bin_p3 = tmp_path / "colab_p3"
    bin_p3.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{fake_p3}" "$@"\n', encoding="utf-8"
    )
    bin_p3.chmod(0o755)
    sb3 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(bin_p3),
            gpu="H100",
            gpu_fallbacks=("A100",),
            high_mem=False,
            keep_alive=True,
            state_file=str(tmp_path / "p3_cfg.json"),
            auto_proxy=False,
        ),
        tmp_path / "w_p3",
    )
    caplog.clear()
    r3 = sb3.run_project(proj, entry_point="main.py", timeout_sec=20)
    assert r3.returncode == 0, r3.stderr
    assert "ep-unrelated-t4" not in caplog.text
    # Timed-out H100 session failed its immediate stop -> queued in _pending_stop_sessions,
    # while A100 fallback rotated to a DIFFERENT session name and succeeded!
    assert len(sb3._pending_stop_sessions) == 1
    timed_out_h100_sess = sb3._pending_stop_sessions[0]
    active_a100_sess = sb3._active_session
    assert active_a100_sess is not None and active_a100_sess != timed_out_h100_sess
    # Even with keep_alive=True, close() MUST retry stopping timed_out_h100_sess while leaving active_a100_sess running!
    sb3.close()
    assert sb3._pending_stop_sessions == []
    final_store = json.loads(store_p3.read_text(encoding="utf-8"))
    assert timed_out_h100_sess not in final_store
    assert active_a100_sess in final_store


def test_colab_cli_meta_none_transport_errors_and_candidate_timeout_distinction(
    tmp_path: Path,
) -> None:
    vm_dir = tmp_path / "vm_m3" / "content"
    vm_dir.mkdir(parents=True)
    mode_fp = tmp_path / "exec_mode.txt"
    fake_py = tmp_path / "fake_m3.py"
    fake_py.write_text(
        f"""
import pathlib, shutil, subprocess, sys
VM = pathlib.Path({str(vm_dir)!r})
MODE = pathlib.Path({str(mode_fp)!r})
args = sys.argv[1:]
idx = 0
while idx < len(args):
    if args[idx] in ("--auth", "--config", "-c", "--client-oauth-config"):
        idx += 2
    elif args[idx] in ("--public-api", "--no-public-api"):
        idx += 1
    else:
        break
sub = args[idx] if idx < len(args) else ""
rest = args[idx + 1:]
if sub in ("sessions", "new", "stop", "restart-kernel"):
    sys.exit(0)
if sub == "upload":
    pos = [rest[i] for i in range(len(rest)) if rest[i] not in ("-s", "--session") and (i == 0 or rest[i - 1] not in ("-s", "--session"))]
    dst = VM / pos[1].lstrip("/").removeprefix("content/")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pos[0], dst)
    sys.exit(0)
if sub == "exec":
    m = MODE.read_text(encoding="utf-8").strip()
    if m == "lost_stdout":
        # colab_cli writes 404/401 session-lost notice to stdout and exits 1 with empty stderr
        sys.stdout.write("[colab] A new version of Colab CLI is available: 9.9.9\\n")
        sys.stdout.write("[colab] Session 'rc-dead' appears to be lost (404/401). Cleaning up.\\n")
        sys.exit(1)
    if m == "conn_lost":
        sys.stdout.write("proxy_score: 0.999\\n")
        sys.stderr.write("Traceback:\\nRuntimeError: Connection was lost.\\n")
        sys.exit(1)
    if m == "kernel_dead":
        sys.stderr.write("RuntimeError: Kernel dead before the code finished.\\n")
        sys.exit(1)
    f_idx = rest.index("-f") + 1
    code = pathlib.Path(rest[f_idx]).read_text(encoding="utf-8").replace("/content", str(VM))
    rf = VM.parent / "_run.py"
    rf.write_text(code, encoding="utf-8")
    cp = subprocess.run([sys.executable, str(rf)], cwd=str(VM), text=True, capture_output=True)
    sys.stdout.write(cp.stdout)
    sys.stderr.write(cp.stderr)
    sys.exit(cp.returncode)
sys.exit(2)
""",
        encoding="utf-8",
    )
    colab_bin = tmp_path / "colab_m3"
    colab_bin.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{fake_py}" "$@"\n', encoding="utf-8"
    )
    colab_bin.chmod(0o755)

    cfg = ColabCliConfig(
        colab_binary=str(colab_bin),
        gpu="L4",
        gpu_fallbacks=(),
        high_mem=False,
        auto_proxy=False,
    )
    proj = tmp_path / "proj_m3"
    proj.mkdir()
    (proj / "main.py").write_text("import time; time.sleep(5)\n", encoding="utf-8")

    sb = ColabCliSandbox(cfg, tmp_path / "w_m3")
    try:
        mode_fp.write_text("lost_stdout", encoding="utf-8")
        r_lost = sb.run_project(proj, entry_point="main.py", timeout_sec=10)
        assert r_lost.returncode == -1
        assert "appears to be lost" in r_lost.stderr
        assert "missing runner metadata" in r_lost.stderr

        mode_fp.write_text("conn_lost", encoding="utf-8")
        r_conn = sb.run_project(proj, entry_point="main.py", timeout_sec=10)
        assert r_conn.returncode == -1
        assert r_conn.metrics == {}
        assert "Connection was lost." in r_conn.stderr
        assert "Colab transport/runner error" in r_conn.stderr

        mode_fp.write_text("kernel_dead", encoding="utf-8")
        r_kd = sb.run_project(proj, entry_point="main.py", timeout_sec=10)
        assert r_kd.returncode == -1
        assert "Kernel dead before the code finished." in r_kd.stderr

        # Runner-internal candidate timeout emits CANDIDATE_EXECUTION_TIMEOUT (distinguishable from infra)
        mode_fp.write_text("normal", encoding="utf-8")
        r_to = sb.run_project(proj, entry_point="main.py", timeout_sec=1)
        assert r_to.returncode == -1
        assert r_to.timed_out is True
        assert "CANDIDATE_EXECUTION_TIMEOUT" in r_to.stderr
    finally:
        sb.close()


def test_acp_stdio_hardening_no_skip_permissions_and_same_id_server_request_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "fake_home"
    fake_app = fake_home / ".gemini" / "antigravity-cli"
    fake_app.mkdir(parents=True)
    real_token = fake_app / "antigravity-oauth-token"
    real_token.write_text("secret-oauth-token-must-survive", encoding="utf-8")
    # Simulate permissive global settings + GEMINI.md that MUST NOT be inherited by isolated --gemini-dir
    (fake_app / "settings.json").write_text(
        json.dumps({"allowNonWorkspaceAccess": True, "permissions": {"allow": ["command(cat)"]}}),
        encoding="utf-8",
    )
    (fake_home / ".gemini" / "GEMINI.md").write_text("global instructions", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))

    argv_log = tmp_path / "agy_argv.json"
    perm_reply_log = tmp_path / "perm_reply.json"
    iso_snapshot_log = tmp_path / "iso_snapshot.json"
    server_py = tmp_path / "collide_id_agy.py"
    server_py.write_text(
        f"""
import json, pathlib, sys
pathlib.Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
if "--gemini-dir" in sys.argv:
    gd = pathlib.Path(sys.argv[sys.argv.index("--gemini-dir") + 1])
    snap = {{
        "gemini_dir": str(gd),
        "has_gemini_md": (gd / "GEMINI.md").exists(),
        "has_token": (gd / "antigravity-cli" / "antigravity-oauth-token").exists(),
        "has_migrated": (gd / "config" / ".migrated").exists(),
        "config": json.loads((gd / "config" / "config.json").read_text(encoding="utf-8")),
        "settings": json.loads((gd / "antigravity-cli" / "settings.json").read_text(encoding="utf-8")),
    }}
    pathlib.Path({str(iso_snapshot_log)!r}).write_text(json.dumps(snap), encoding="utf-8")
for line in sys.stdin:
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"protocolVersion": 1}}}}) + "\\n")
    elif method == "session/new":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": "s-col", "models": {{"currentModelId": "gemini-4-neon-high"}}}}}}) + "\\n")
    elif method == "session/prompt":
        # Send server-to-client permission request with the EXACT SAME id (`mid`) as the client prompt!
        srv_req = {{
            "jsonrpc": "2.0",
            "id": mid,
            "method": "session/request_permission",
            "params": {{
                "sessionId": "s-col",
                "options": [
                    {{"optionId": "allow", "kind": "allow_once"}},
                    {{"optionId": "deny", "kind": "deny"}},
                ],
            }},
        }}
        sys.stdout.write(json.dumps(srv_req) + "\\n")
        sys.stdout.flush()
        rep = json.loads(sys.stdin.readline())
        pathlib.Path({str(perm_reply_log)!r}).write_text(json.dumps(rep), encoding="utf-8")
        upd = {{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": "s-col", "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "COLLISION_SAFE_OK"}}}}}}}}
        sys.stdout.write(json.dumps(upd) + "\\n")
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn"}}}}) + "\\n")
    elif method == "session/close":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{}}}}) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )
    wrapper = tmp_path / "agy"
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{server_py}" "$@"\n', encoding="utf-8"
    )
    wrapper.chmod(0o755)

    acp_cwd = tmp_path / "acp_work"
    acp_cwd.mkdir()
    client = ACPClient(
        ACPConfig(
            agent=str(wrapper),
            cwd=str(acp_cwd),
            transport="stdio",
            model="gemini-4-neon-high",
            timeout_sec=15,
        )
    )
    try:
        resp = client.chat([{"role": "user", "content": "Test ID collision"}])
        assert resp.content == "COLLISION_SAFE_OK"
    finally:
        client.close()

    spawned_argv = json.loads(argv_log.read_text(encoding="utf-8"))
    assert "--dangerously-skip-permissions" not in spawned_argv
    assert "--sandbox" in spawned_argv
    assert "--include-default-customizations=false" in spawned_argv
    assert "--gemini-dir" in spawned_argv
    iso_snap = json.loads(iso_snapshot_log.read_text(encoding="utf-8"))
    iso_path = Path(iso_snap["gemini_dir"])
    assert not str(iso_path.resolve()).startswith(str(acp_cwd.resolve()))
    expected_deny = {
        "command(*)",
        "read_file(*)",
        "write_file(*)",
        "read_url(*)",
        "mcp(*)",
        "execute_url(*)",
        "download_url(*)",
    }
    assert iso_snap["has_token"] is True
    assert iso_snap["has_gemini_md"] is False
    assert iso_snap["has_migrated"] is True
    us = iso_snap["config"]["userSettings"]
    assert us["permissionGrantsV2Migrated"] is True
    assert us["enableTerminalSandbox"] is True
    assert us["globalPermissionGrants"]["allow"] == []
    assert set(us["globalPermissionGrants"]["deny"]) == expected_deny
    assert len(us["globalPermissionGrants"]["deny"]) == 7
    assert "unsandboxed(*)" not in us["globalPermissionGrants"]["deny"]
    assert iso_snap["settings"]["allowNonWorkspaceAccess"] is False
    assert iso_snap["settings"]["permissions"]["allow"] == []
    assert set(iso_snap["settings"]["permissions"]["deny"]) == expected_deny
    assert len(iso_snap["settings"]["permissions"]["deny"]) == 7
    assert "unsandboxed(*)" not in iso_snap["settings"]["permissions"]["deny"]
    # Isolated dir is cleaned up on close() while the real symlinked auth token stays intact!
    assert not iso_path.exists()
    assert real_token.read_text(encoding="utf-8") == "secret-oauth-token-must-survive"
    perm_rep = json.loads(perm_reply_log.read_text(encoding="utf-8"))
    assert perm_rep["result"]["outcome"] == {"outcome": "selected", "optionId": "deny"}

    # Custom non-empty `args` for `agy` without `--gemini-dir` MUST inject `--gemini-dir <iso>`
    argv_log.unlink()
    iso_snapshot_log.unlink()
    client_custom = ACPClient(
        ACPConfig(
            agent=str(wrapper),
            cwd=str(acp_cwd),
            transport="stdio",
            model="gemini-4-neon-high",
            args=("acp", "--stdio", "--sandbox"),
            timeout_sec=15,
        )
    )
    try:
        resp_c = client_custom.chat([{"role": "user", "content": "Custom args isolation"}])
        assert resp_c.content == "COLLISION_SAFE_OK"
        custom_iso = Path(str(client_custom._stdio_gemini_dir))
        assert custom_iso.is_dir()
    finally:
        client_custom.close()
    assert not custom_iso.exists()
    custom_argv = json.loads(argv_log.read_text(encoding="utf-8"))
    assert custom_argv.count("--gemini-dir") == 1
    assert "--sandbox" in custom_argv

    # Custom `args` WITH explicit `--gemini-dir` MUST NOT inject a duplicate `--gemini-dir`
    explicit_gd = tmp_path / "explicit_gd"
    (explicit_gd / "config").mkdir(parents=True)
    (explicit_gd / "config" / "config.json").write_text("{}", encoding="utf-8")
    (explicit_gd / "antigravity-cli").mkdir(parents=True)
    (explicit_gd / "antigravity-cli" / "settings.json").write_text("{}", encoding="utf-8")
    argv_log.unlink()
    client_explicit = ACPClient(
        ACPConfig(
            agent=str(wrapper),
            cwd=str(acp_cwd),
            transport="stdio",
            model="gemini-4-neon-high",
            args=("acp", "--stdio", "--gemini-dir", str(explicit_gd)),
            timeout_sec=15,
        )
    )
    try:
        resp_e = client_explicit.chat([{"role": "user", "content": "Explicit gd"}])
        assert resp_e.content == "COLLISION_SAFE_OK"
        assert client_explicit._stdio_gemini_dir is None
    finally:
        client_explicit.close()
    explicit_argv = json.loads(argv_log.read_text(encoding="utf-8"))
    assert explicit_argv.count("--gemini-dir") == 1
    assert explicit_argv[explicit_argv.index("--gemini-dir") + 1] == str(explicit_gd)
    assert explicit_gd.is_dir()


def test_colab_drive_ready_ordering_timeout_alignment_and_stale_done_cleanup(
    tmp_path: Path,
) -> None:
    from researchclaw.experiment.colab_sandbox import COLAB_WORKER_TEMPLATE

    # Worker template verifies spec + entry point + setup.sh before claiming and writes _DONE_READY after rename
    assert "if not (task_dir / ep_peek).is_file():" in COLAB_WORKER_TEMPLATE
    assert "CANDIDATE_EXECUTION_TIMEOUT" in COLAB_WORKER_TEMPLATE
    assert (
        COLAB_WORKER_TEMPLATE.index("run_dir.rename(done_dir)")
        < COLAB_WORKER_TEMPLATE.index('(done_dir / "_DONE_READY").write_text')
    )

    drive_root = tmp_path / "DriveAlign"
    drive_root.mkdir()
    sb_setup = ColabDriveSandbox(
        ColabDriveConfig(
            drive_root=str(drive_root),
            poll_interval_sec=1,
            timeout_sec=120,
            setup_script="echo setup",
        ),
        tmp_path / "w_setup",
    )
    staging = tmp_path / "st_setup"
    staging.mkdir()
    sb_setup._write_task_spec(
        staging, entry_point="main.py", timeout_sec=120, args=None, env_overrides=None
    )
    spec = json.loads((staging / "_rc_task_spec.json").read_text(encoding="utf-8"))
    assert spec["has_setup_script"] is True
    assert spec["setup_timeout_sec"] == 900
    assert sb_setup._effective_setup_timeout_sec() == 900

    # Verify stale done/<task_id> is removed cleanly before submission and on timeout
    sb_no_setup = ColabDriveSandbox(
        ColabDriveConfig(
            drive_root=str(drive_root),
            poll_interval_sec=0.05,  # type: ignore[arg-type]
            timeout_sec=0,
            setup_script="",
        ),
        tmp_path / "w_nosetup",
    )
    assert sb_no_setup._effective_setup_timeout_sec() == 0
    stale_done = sb_no_setup.done_dir / "rc-stale-id"
    stale_done.mkdir(parents=True)
    (stale_done / "result.json").write_text("stale", encoding="utf-8")
    st2 = tmp_path / "st_nosetup"
    st2.mkdir()
    (st2 / "main.py").write_text("print('hi')\n", encoding="utf-8")
    sb_no_setup._write_task_spec(
        st2, entry_point="main.py", timeout_sec=0, args=None, env_overrides=None
    )
    to_res = sb_no_setup._submit_and_wait(st2, "rc-stale-id", timeout_sec=0)
    assert to_res.returncode == -1
    assert to_res.timed_out is True
    assert not stale_done.exists()
    assert not (sb_no_setup.pending_dir / "rc-stale-id").exists()
    assert not (drive_root / "_staging" / "rc-stale-id").exists()


def test_colab_cli_attach_probe_fails_closed_preexisting_endpoint_guard_and_pending_stop_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import researchclaw.experiment.colab_cli_sandbox as ccs_mod

    monkeypatch.setattr(ccs_mod, "_ATTACH_PROBE_RETRY_BACKOFF_SEC", (0.01,))

    proj = tmp_path / "proj_guard"
    proj.mkdir()
    (proj / "main.py").write_text("print('proxy_score: 0.91')\n", encoding="utf-8")

    # 1. Blocker #1a: When `session_name` is set and `colab sessions` exits non-zero,
    # `_ensure_session()` retries briefly and FAILS CLOSED — NEVER calling `colab new -s <session_name>`.
    log1 = tmp_path / "attach_fail_calls.jsonl"
    fake1 = tmp_path / "fake_attach_fail.py"
    fake1.write_text(
        f"""
import json, pathlib, sys
LOG = pathlib.Path({str(log1)!r})
args = sys.argv[1:]
with LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
idx = 0
while idx < len(args):
    if args[idx] in ("--auth", "--config", "-c", "--client-oauth-config"):
        idx += 2
    elif args[idx] in ("--public-api", "--no-public-api"):
        idx += 1
    else:
        break
sub = args[idx] if idx < len(args) else ""
if sub == "sessions":
    sys.stderr.write("[colab] 502 Bad Gateway\\n")
    sys.exit(1)
if sub == "new":
    sys.stderr.write("FATAL: called colab new after failed attach probe!\\n")
    sys.exit(99)
sys.exit(0)
""",
        encoding="utf-8",
    )
    bin1 = tmp_path / "colab_af"
    bin1.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake1}" "$@"\n', encoding="utf-8")
    bin1.chmod(0o755)

    for explicit_sf in ("", str(tmp_path / "explicit_sf.json")):
        log1.unlink(missing_ok=True)
        sb = ColabCliSandbox(
            ColabCliConfig(
                colab_binary=str(bin1),
                session_name="user-existing-vm",
                keep_alive=True,
                state_file=explicit_sf,
                auto_proxy=False,
            ),
            tmp_path / f"w_af_{1 if explicit_sf else 0}",
        )
        try:
            res = sb.run_project(proj, entry_point="main.py", timeout_sec=15)
            assert res.returncode == -1
            assert "Failed to probe existing Colab session 'user-existing-vm'" in res.stderr
            assert "refusing to run `colab new -s user-existing-vm`" in res.stderr
        finally:
            sb.close()
        calls = [json.loads(ln) for ln in log1.read_text(encoding="utf-8").splitlines()]
        assert sum(1 for c in calls if "sessions" in c) == 2
        assert not any("new" in c for c in calls), calls
        assert not any("stop" in c for c in calls), calls

    # 2. Blocker #1b: `_reconcile_timed_out_allocation` MUST NOT stop a pre-existing named
    # endpoint present in `pre_entries`, and MUST return False so caller rotates `sess_name`.
    stop_calls_2: list[str] = []
    sb2 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(bin1),
            session_name="user-vm",
            keep_alive=True,
            auto_proxy=False,
        ),
        tmp_path / "w_pre_guard",
    )
    try:
        monkeypatch.setattr(
            sb2,
            "_list_session_entries",
            lambda **_kw: [("user-vm", "ep-user-existing", "A100")],
        )
        monkeypatch.setattr(
            sb2,
            "_stop_session_checked",
            lambda s, **_kw: (stop_calls_2.append(s) or True),
        )
        reusable_pre = sb2._reconcile_timed_out_allocation(
            "user-vm",
            pre_entries=[("user-vm", "ep-user-existing", "A100")],
            requested_hw="A100",
        )
        assert reusable_pre is False
        assert stop_calls_2 == []
        assert "user-vm" not in sb2._pending_stop_sessions

        # When post_entries has a GENUINELY NEW endpoint not in pre_entries, it IS stopped!
        monkeypatch.setattr(
            sb2,
            "_list_session_entries",
            lambda **_kw: [("user-vm", "ep-newly-created", "A100")],
        )
        reusable_new = sb2._reconcile_timed_out_allocation(
            "user-vm",
            pre_entries=[("other-vm", "ep-other", "T4")],
            requested_hw="A100",
        )
        assert reusable_new is True
        assert stop_calls_2 == ["user-vm"]

        # 3. Serious #3a: When `post_entries is None`, conservatively record pending stop & return False
        monkeypatch.setattr(sb2, "_list_session_entries", lambda **_kw: None)
        reusable_none = sb2._reconcile_timed_out_allocation(
            "rc-timeout-unknown",
            pre_entries=[],
            requested_hw="H100",
        )
        assert reusable_none is False
        assert "rc-timeout-unknown" in sb2._pending_stop_sessions
    finally:
        sb2._pending_stop_sessions.clear()
        sb2.close()

    # 4. Serious #3b: If `config.session_name` is already in `_pending_stop_sessions`,
    # `_ensure_session()` rotates to a fresh `rc-<hex>` so `colab new` never overwrites it!
    vm_rot = tmp_path / "vm_rot" / "content"
    vm_rot.mkdir(parents=True)
    log_rot = tmp_path / "rot_calls.jsonl"
    fake_rot = tmp_path / "fake_rot.py"
    fake_rot.write_text(
        f"""
import json, pathlib, shutil, subprocess, sys
VM = pathlib.Path({str(vm_rot)!r})
LOG = pathlib.Path({str(log_rot)!r})
args = sys.argv[1:]
with LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
idx = 0
while idx < len(args):
    if args[idx] in ("--auth", "--config", "-c", "--client-oauth-config"):
        idx += 2
    elif args[idx] in ("--public-api", "--no-public-api"):
        idx += 1
    else:
        break
sub = args[idx] if idx < len(args) else ""
rest = args[idx + 1:]
sess = rest[rest.index("-s") + 1] if "-s" in rest else ""
if sub == "sessions":
    sys.stdout.write("[stuck-sess] ep-stuck | Hardware: H100 | Shape: High-RAM | Variant: GPU\\n")
    sys.exit(0)
if sub == "new":
    assert sess != "stuck-sess" and sess.startswith("rc-"), f"Overwrote pending stop session: {{sess}}"
    sys.exit(0)
if sub == "upload":
    pos = [rest[i] for i in range(len(rest)) if rest[i] not in ("-s", "--session") and (i == 0 or rest[i - 1] not in ("-s", "--session"))]
    dst = VM / pos[1].lstrip("/").removeprefix("content/")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pos[0], dst)
    sys.exit(0)
if sub == "exec":
    f_idx = rest.index("-f") + 1
    code = pathlib.Path(rest[f_idx]).read_text(encoding="utf-8").replace("/content", str(VM))
    rf = VM.parent / "_run.py"
    rf.write_text(code, encoding="utf-8")
    cp = subprocess.run([sys.executable, str(rf)], cwd=str(VM), text=True, capture_output=True)
    sys.stdout.write(cp.stdout)
    sys.stderr.write(cp.stderr)
    sys.exit(cp.returncode)
if sub == "stop":
    sys.exit(0)
sys.exit(2)
""",
        encoding="utf-8",
    )
    bin_rot = tmp_path / "colab_rot"
    bin_rot.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_rot}" "$@"\n', encoding="utf-8")
    bin_rot.chmod(0o755)

    sb_rot = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(bin_rot),
            session_name="stuck-sess",
            gpu="L4",
            gpu_fallbacks=(),
            keep_alive=False,
            auto_proxy=False,
        ),
        tmp_path / "w_rot",
    )
    sb_rot._record_pending_stop("stuck-sess")
    try:
        r_rot = sb_rot.run_project(proj, entry_point="main.py", timeout_sec=15)
        assert r_rot.returncode == 0, r_rot.stderr
        assert sb_rot._active_session is not None
        assert sb_rot._active_session != "stuck-sess"
        assert sb_rot._active_session.startswith("rc-")
    finally:
        sb_rot.close()


def test_colab_drive_manifest_sync_guard_fuse_oserror_and_project_setup_sh_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RC_COLAB_DRIVE_ROOT", raising=False)
    from researchclaw.experiment.colab_sandbox import COLAB_WORKER_TEMPLATE

    # 1. Worker template compiles cleanly as valid Python and contains manifest + OSError guards
    compile(COLAB_WORKER_TEMPLATE, "<colab_worker_template>", "exec")
    assert "expected_files" in COLAB_WORKER_TEMPLATE
    assert "st_size != int(exp_size)" in COLAB_WORKER_TEMPLATE
    assert "except OSError as" in COLAB_WORKER_TEMPLATE

    # 2. Staging project with `setup.sh` and nested files (while `config.setup_script == ""`)
    # MUST set `has_setup_script=True`, `setup_timeout_sec=900`, align `_effective_setup_timeout_sec(staging)`,
    # and populate `expected_files` manifest with exact byte sizes!
    drive_root = tmp_path / "DriveManifest"
    drive_root.mkdir()
    sb = ColabDriveSandbox(
        ColabDriveConfig(
            drive_root=str(drive_root),
            poll_interval_sec=1,
            timeout_sec=120,
            setup_script="",
        ),
        tmp_path / "w_manifest",
    )
    staging = tmp_path / "st_manifest"
    (staging / "pkg").mkdir(parents=True)
    main_bytes = b"from pkg.helper import VAL\nprint(f'proxy_score: {VAL}')\n"
    helper_bytes = b"VAL = 0.942\n"
    setup_bytes = b"#!/bin/bash\necho from_project_setup\n"
    (staging / "main.py").write_bytes(main_bytes)
    (staging / "pkg" / "helper.py").write_bytes(helper_bytes)
    (staging / "setup.sh").write_bytes(setup_bytes)

    assert sb._effective_setup_timeout_sec() == 0
    assert sb._effective_setup_timeout_sec(staging) == 900
    sb._write_task_spec(
        staging, entry_point="main.py", timeout_sec=120, args=None, env_overrides=None
    )
    spec = json.loads((staging / "_rc_task_spec.json").read_text(encoding="utf-8"))
    assert spec["has_setup_script"] is True
    assert spec["setup_timeout_sec"] == 900
    assert spec["expected_files"] == {
        "main.py": len(main_bytes),
        "pkg/helper.py": len(helper_bytes),
        "setup.sh": len(setup_bytes),
    }

    # 3. Execute the actual rendered COLAB_WORKER_TEMPLATE loop (with stubbed google.colab.drive
    # and bounded sleep counter) to verify:
    #   (a) transient OSError on PENDING.iterdir() does not crash the worker,
    #   (b) incomplete/partial-size manifest file delays claiming (task stays in pending/),
    #   (c) once all manifest files reach exact byte sizes, task runs setup.sh + main.py cleanly!
    import shutil
    import types

    pending = drive_root / "pending"
    running = drive_root / "running"
    done = drive_root / "done"
    for d in (pending, running, done):
        d.mkdir(parents=True, exist_ok=True)
    td = pending / "rc-manifest-1"
    shutil.copytree(staging, td)
    # Truncate nested helper.py to simulate mid-sync Drive file while _READY is already present
    (td / "pkg" / "helper.py").write_bytes(b"VAL = ")
    (td / "_READY").write_text("1\n", encoding="utf-8")

    worker_src = ColabDriveSandbox._render_worker_source(str(drive_root))

    class _StopWorker(BaseException):
        pass

    poll_state = {"ticks": 0, "raised_fuse": False}
    orig_iterdir = Path.iterdir

    def _flaky_iterdir(self_p: Path):
        if self_p == pending and not poll_state["raised_fuse"]:
            poll_state["raised_fuse"] = True
            raise OSError("Simulated transient Drive FUSE EIO")
        return orig_iterdir(self_p)

    def _step_sleep(_sec: float) -> None:
        if _sec < 5:
            orig_sleep(_sec)
            return
        poll_state["ticks"] += 1
        if poll_state["ticks"] == 1:
            # After tick 1 (FUSE error recovered), task is still in pending
            assert td.exists()
        elif poll_state["ticks"] == 2:
            # After tick 2 (helper.py still truncated), worker MUST NOT have claimed td!
            assert td.exists()
            assert not (done / "rc-manifest-1").exists()
            # Now complete syncing helper.py to exact manifest size
            (td / "pkg" / "helper.py").write_bytes(helper_bytes)
        elif poll_state["ticks"] >= 3:
            raise _StopWorker()

    fake_colab_mod = types.ModuleType("google.colab")
    fake_drive_obj = types.SimpleNamespace(mount=lambda *_a, **_kw: None)
    fake_colab_mod.drive = fake_drive_obj  # type: ignore[attr-defined]
    fake_google_mod = types.ModuleType("google")
    fake_google_mod.colab = fake_colab_mod  # type: ignore[attr-defined]

    old_google = sys.modules.get("google")
    old_gcolab = sys.modules.get("google.colab")
    orig_sleep = time.sleep
    sys.modules["google"] = fake_google_mod
    sys.modules["google.colab"] = fake_colab_mod
    try:
        Path.iterdir = _flaky_iterdir  # type: ignore[method-assign]
        time.sleep = _step_sleep  # type: ignore[assignment]
        ns: dict[str, object] = {}
        try:
            exec(compile(worker_src, "<colab_worker_test>", "exec"), ns)
        except _StopWorker:
            pass
    finally:
        Path.iterdir = orig_iterdir  # type: ignore[method-assign]
        time.sleep = orig_sleep  # type: ignore[assignment]
        if old_google is None:
            sys.modules.pop("google", None)
        else:
            sys.modules["google"] = old_google
        if old_gcolab is None:
            sys.modules.pop("google.colab", None)
        else:
            sys.modules["google.colab"] = old_gcolab

    assert poll_state["raised_fuse"] is True
    assert not td.exists()
    done_task = done / "rc-manifest-1"
    assert (done_task / "_DONE_READY").is_file()
    res_obj = json.loads((done_task / "result.json").read_text(encoding="utf-8"))
    assert res_obj["returncode"] == 0, res_obj
    assert "proxy_score: 0.942" in res_obj["stdout"]


def test_colab_cli_dead_owned_keep_alive_rotation_and_attach_probe_pre_entries_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    import researchclaw.experiment.colab_cli_sandbox as ccs_mod

    monkeypatch.setattr(ccs_mod, "_ATTACH_PROBE_RETRY_BACKOFF_SEC", (0.01,))

    proj = tmp_path / "proj_rev"
    proj.mkdir()
    (proj / "main.py").write_text("print('proxy_score: 0.93')\n", encoding="utf-8")

    # 1. Owned session under keep_alive=True + explicit session_name & state_file (run_cycle Eval 1):
    # If the newly provisioned session dies during upload while still listed in state_file,
    # `_invalidate_dead_session()` MUST record it in `_invalidated_owned_sessions` so Attempt 2
    # NEVER re-attaches to the dead session or overwrites it, and instead provisions a fresh `rc-<hex>`!
    vm_dir = tmp_path / "vm_owned_dead" / "content"
    vm_dir.mkdir(parents=True)
    store_fp = tmp_path / "owned_dead_store.json"
    calls_fp = tmp_path / "owned_dead_calls.jsonl"
    fake_py = tmp_path / "fake_owned_dead.py"
    fake_py.write_text(
        f"""
import json, pathlib, shutil, subprocess, sys
VM = pathlib.Path({str(vm_dir)!r})
STORE = pathlib.Path({str(store_fp)!r})
LOG = pathlib.Path({str(calls_fp)!r})
args = sys.argv[1:]
with LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
idx = 0
while idx < len(args):
    if args[idx] in ("--auth", "--config", "-c", "--client-oauth-config"):
        idx += 2
    elif args[idx] in ("--public-api", "--no-public-api"):
        idx += 1
    else:
        break
sub = args[idx] if idx < len(args) else ""
rest = args[idx + 1:]
sess = rest[rest.index("-s") + 1] if "-s" in rest else ""
data = json.loads(STORE.read_text(encoding="utf-8")) if STORE.exists() else {{}}
if sub == "sessions":
    for name, ep in data.items():
        sys.stdout.write(f"[{{name}}] {{ep}} | Hardware: L4 | Shape: Standard | Variant: GPU\\n")
    sys.exit(0)
if sub == "new":
    assert sess not in data, f"Overwrote existing session handle: {{sess}}"
    data[sess] = f"ep-{{sess}}"
    STORE.write_text(json.dumps(data), encoding="utf-8")
    sys.exit(0)
if sub == "upload":
    if sess == "rc-r1-deadown":
        # Session died (401) while still listed in STORE!
        sys.stderr.write("[colab] 401 Client Error: session died\\n")
        sys.exit(1)
    pos = [rest[i] for i in range(len(rest)) if rest[i] not in ("-s", "--session") and (i == 0 or rest[i - 1] not in ("-s", "--session"))]
    dst = VM / pos[1].lstrip("/").removeprefix("content/")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pos[0], dst)
    sys.exit(0)
if sub == "exec":
    f_idx = rest.index("-f") + 1
    code = pathlib.Path(rest[f_idx]).read_text(encoding="utf-8").replace("/content", str(VM))
    rf = VM.parent / "_run.py"
    rf.write_text(code, encoding="utf-8")
    cp = subprocess.run([sys.executable, str(rf)], cwd=str(VM), text=True, capture_output=True)
    sys.stdout.write(cp.stdout)
    sys.stderr.write(cp.stderr)
    sys.exit(cp.returncode)
if sub == "stop":
    sys.exit(0)
sys.exit(2)
""",
        encoding="utf-8",
    )
    bin_od = tmp_path / "colab_od"
    bin_od.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_py}" "$@"\n', encoding="utf-8")
    bin_od.chmod(0o755)

    sb_od = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(bin_od),
            session_name="rc-r1-deadown",
            gpu="L4",
            gpu_fallbacks=(),
            keep_alive=True,
            state_file=str(tmp_path / "round_sf.json"),
            auto_proxy=False,
        ),
        tmp_path / "w_od",
    )
    try:
        res_od = sb_od.run_project(proj, entry_point="main.py", timeout_sec=15)
        assert res_od.returncode == 0, res_od.stderr
        assert "rc-r1-deadown" in sb_od._invalidated_owned_sessions
        assert sb_od._active_session is not None
        assert sb_od._active_session != "rc-r1-deadown"
        assert sb_od._active_session.startswith("rc-")
    finally:
        sb_od.close()

    # 2. Attach probe snapshot fallback: if attach probe confirms `user-new` is absent from
    # explicit state_file, then the immediate pre-`colab new` `_list_session_entries()` fails (`None`),
    # and `colab new -s user-new` times out leaving `[user-new] ep-leaked-h100`, reconciliation
    # MUST use the attach-probe snapshot to prove `ep-leaked-h100` is newly created and STOP it!
    sb_fb = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(bin_od),
            session_name="user-new",
            gpu="H100",
            gpu_fallbacks=(),
            high_mem=False,
            keep_alive=True,
            state_file=str(tmp_path / "fb_sf.json"),
            auto_proxy=False,
        ),
        tmp_path / "w_fb",
    )
    list_calls = {"n": 0}
    stopped_fb: list[str] = []

    def _flaky_list_entries(**_kw: object) -> list[tuple[str, str, str]] | None:
        list_calls["n"] += 1
        if list_calls["n"] == 1:
            return None  # Transient pre-new failure
        return [("other-vm", "ep-other", "T4"), ("user-new", "ep-leaked-h100", "H100")]

    monkeypatch.setattr(
        sb_fb,
        "_probe_existing_sessions_stdout",
        lambda **_kw: "[other-vm] ep-other | Hardware: T4 | Shape: Standard | Variant: GPU\n",
    )
    monkeypatch.setattr(sb_fb, "_list_session_entries", _flaky_list_entries)
    monkeypatch.setattr(
        sb_fb,
        "_stop_session_checked",
        lambda s, **_kw: (stopped_fb.append(s) or True),
    )

    def _timeout_new(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if sub_args and sub_args[0] == "new":
            raise subprocess.TimeoutExpired(cmd=["colab", *sub_args], timeout=180)
        return subprocess.CompletedProcess(args=["colab", *sub_args], returncode=0, stdout="", stderr="")

    monkeypatch.setattr(sb_fb, "_run_colab", _timeout_new)
    try:
        with pytest.raises(RuntimeError, match="Failed to provision Colab session"):
            sb_fb._ensure_session()
        assert stopped_fb == ["user-new"]
    finally:
        sb_fb.close()

    # 3. Consistency check: when BOTH pre_entries is None AND post_entries is None for a
    # potentially pre-existing named session on a non-ephemeral store, do NOT queue pending stop
    # (just rotate), whereas for a fresh `rc-<hex>` name DO conservatively queue pending stop!
    sb_sym = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(bin_od),
            session_name="user-existing",
            keep_alive=False,
            state_file=str(tmp_path / "shared_store.json"),
            auto_proxy=False,
        ),
        tmp_path / "w_sym",
    )
    monkeypatch.setattr(sb_sym, "_list_session_entries", lambda **_kw: None)
    try:
        assert sb_sym._reconcile_timed_out_allocation("user-existing", pre_entries=None) is False
        assert "user-existing" not in sb_sym._pending_stop_sessions
        assert sb_sym._reconcile_timed_out_allocation("rc-fresh123", pre_entries=None) is False
        assert "rc-fresh123" in sb_sym._pending_stop_sessions
    finally:
        sb_sym._pending_stop_sessions.clear()
        sb_sym.close()


def test_colab_drive_mac_fuse_oserror_resilience_worker_rename_retry_and_acp_single_dash_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RC_COLAB_DRIVE_ROOT", raising=False)
    import types

    # 1. Mac-side `_submit_and_wait` and `_collect_result` survive transient Drive FUSE OSError!
    drive_root = tmp_path / "DriveFuseMac"
    drive_root.mkdir()
    sb = ColabDriveSandbox(
        ColabDriveConfig(
            drive_root=str(drive_root),
            poll_interval_sec=0.02,  # type: ignore[arg-type]
            timeout_sec=5,
            setup_script="",
        ),
        tmp_path / "w_fuse_mac",
    )
    staging = tmp_path / "st_fuse_mac"
    staging.mkdir()
    (staging / "main.py").write_text("print('proxy_score: 0.97')\n", encoding="utf-8")
    sb._write_task_spec(staging, entry_point="main.py", timeout_sec=5, args=None, env_overrides=None)

    done_dir = sb.done_dir / "rc-fuse-mac-1"
    ready_pending = sb.pending_dir / "rc-fuse-mac-1" / "_READY"
    orig_exists = Path.exists
    orig_is_file = Path.is_file
    state = {"exists_errs": 0, "isfile_errs": 0, "created": False}

    def _flaky_exists(self_p: Path) -> bool:
        if self_p == done_dir and orig_exists(ready_pending):
            if not state["created"]:
                state["created"] = True
                done_dir.mkdir(parents=True, exist_ok=True)
                (done_dir / "result.json").write_text(
                    json.dumps({"returncode": 0, "stdout": "proxy_score: 0.97\n", "stderr": ""}),
                    encoding="utf-8",
                )
                (done_dir / "_DONE_READY").write_text("1\n", encoding="utf-8")
            if state["exists_errs"] == 0:
                state["exists_errs"] += 1
                raise OSError("Simulated Mac Drive FUSE ESTALE on exists()")
        return orig_exists(self_p)

    def _flaky_is_file(self_p: Path) -> bool:
        if self_p == (done_dir / "_DONE_READY") and state["isfile_errs"] == 0:
            state["isfile_errs"] += 1
            raise OSError("Simulated Mac Drive FUSE EIO on is_file()")
        return orig_is_file(self_p)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "exists", _flaky_exists)
        mp.setattr(Path, "is_file", _flaky_is_file)
        res_mac = sb._submit_and_wait(staging, "rc-fuse-mac-1", timeout_sec=5)
    assert res_mac.returncode == 0, res_mac.stderr
    assert pytest.approx(res_mac.metrics["proxy_score"], rel=1e-5) == 0.97
    assert state["exists_errs"] == 1
    assert state["isfile_errs"] == 1

    # 2. Worker template retries transient OSError on `run_dir.rename(done_dir)` and rejects `..` manifest keys!
    dr2 = tmp_path / "DriveRenameRetry"
    for sub in ("pending", "running", "done"):
        (dr2 / sub).mkdir(parents=True, exist_ok=True)

    # Bad manifest task with `..` traversal must stay unclaimed in pending/
    bad_td = dr2 / "pending" / "rc-bad-manifest"
    bad_td.mkdir()
    (bad_td / "main.py").write_text("print('bad')\n", encoding="utf-8")
    (bad_td / "_rc_task_spec.json").write_text(
        json.dumps({"entry_point": "main.py", "expected_files": {"../escape.txt": 1}}),
        encoding="utf-8",
    )
    (bad_td / "_READY").write_text("1\n", encoding="utf-8")

    # Good task whose `run_dir.rename(done_dir)` hits transient OSError once, then succeeds on retry!
    good_td = dr2 / "pending" / "rc-good-retry"
    good_td.mkdir()
    good_main = b"print('proxy_score: 0.985')\n"
    (good_td / "main.py").write_bytes(good_main)
    (good_td / "_rc_task_spec.json").write_text(
        json.dumps({"entry_point": "main.py", "expected_files": {"main.py": len(good_main)}}),
        encoding="utf-8",
    )
    (good_td / "_READY").write_text("1\n", encoding="utf-8")

    worker_src = ColabDriveSandbox._render_worker_source(str(dr2))

    class _StopW(BaseException):
        pass

    rn_state = {"done_rename_fails": 0, "outer_sleeps": 0}
    orig_rename = Path.rename
    orig_sleep = time.sleep

    def _flaky_rename(self_p: Path, target: Path) -> Path:
        if target == (dr2 / "done" / "rc-good-retry") and rn_state["done_rename_fails"] == 0:
            rn_state["done_rename_fails"] += 1
            raise OSError("Simulated FUSE rename EBUSY")
        return orig_rename(self_p, target)

    def _fast_sleep(sec: float) -> None:
        if sec >= 5:
            rn_state["outer_sleeps"] += 1
            if rn_state["outer_sleeps"] >= 1:
                raise _StopW()

    fake_colab_mod = types.ModuleType("google.colab")
    fake_colab_mod.drive = types.SimpleNamespace(mount=lambda *_a, **_kw: None)  # type: ignore[attr-defined]
    fake_google_mod = types.ModuleType("google")
    fake_google_mod.colab = fake_colab_mod  # type: ignore[attr-defined]
    old_g = sys.modules.get("google")
    old_gc = sys.modules.get("google.colab")
    sys.modules["google"] = fake_google_mod
    sys.modules["google.colab"] = fake_colab_mod
    try:
        Path.rename = _flaky_rename  # type: ignore[method-assign]
        time.sleep = _fast_sleep  # type: ignore[assignment]
        try:
            exec(compile(worker_src, "<colab_worker_rename_test>", "exec"), {})
        except _StopW:
            pass
    finally:
        Path.rename = orig_rename  # type: ignore[method-assign]
        time.sleep = orig_sleep  # type: ignore[assignment]
        if old_g is None:
            sys.modules.pop("google", None)
        else:
            sys.modules["google"] = old_g
        if old_gc is None:
            sys.modules.pop("google.colab", None)
        else:
            sys.modules["google.colab"] = old_gc

    assert rn_state["done_rename_fails"] == 1
    assert bad_td.exists() and not (dr2 / "done" / "rc-bad-manifest").exists()
    good_done = dr2 / "done" / "rc-good-retry"
    assert (good_done / "_DONE_READY").is_file()
    good_res = json.loads((good_done / "result.json").read_text(encoding="utf-8"))
    assert good_res["returncode"] == 0
    assert "proxy_score: 0.985" in good_res["stdout"]

    # 3. ACPClient single-dash `-gemini-dir` Go flag recognition & `--` boundary enforcement
    argv_log = tmp_path / "sd_argv.json"
    srv = tmp_path / "sd_agy.py"
    srv.write_text(
        f"""
import json, pathlib, sys
pathlib.Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
for line in sys.stdin:
    msg = json.loads(line)
    mid, m = msg.get("id"), msg.get("method")
    if m == "initialize":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"protocolVersion": 1}}}}) + "\\n")
    elif m == "session/new":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": "s1", "models": {{"currentModelId": "m"}}}}}}) + "\\n")
    elif m == "session/close":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{}}}}) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )
    agy_wrap = tmp_path / "agy"
    agy_wrap.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{srv}" "$@"\n', encoding="utf-8")
    agy_wrap.chmod(0o755)

    c_sd = ACPClient(
        ACPConfig(
            agent=str(agy_wrap),
            cwd=str(tmp_path),
            transport="stdio",
            args=("acp", "--stdio", "-gemini-dir", str(tmp_path / "custom_sd")),
            timeout_sec=10,
        )
    )
    try:
        ok, _ = c_sd.preflight()
        assert ok
        assert c_sd._stdio_gemini_dir is None
    finally:
        c_sd.close()
    sd_argv = json.loads(argv_log.read_text(encoding="utf-8"))
    assert "--gemini-dir" not in sd_argv
    assert "-gemini-dir" in sd_argv

    c_dash = ACPClient(
        ACPConfig(
            agent=str(agy_wrap),
            cwd=str(tmp_path),
            transport="stdio",
            args=("acp", "--stdio", "--", "--gemini-dir", "positional"),
            timeout_sec=10,
        )
    )
    try:
        ok2, _ = c_dash.preflight()
        assert ok2
        assert c_dash._stdio_gemini_dir is not None
    finally:
        c_dash.close()
    dash_argv = json.loads(argv_log.read_text(encoding="utf-8"))
    dash_pos = dash_argv.index("--")
    assert "--gemini-dir" in dash_argv[:dash_pos]


def test_colab_drive_split_brain_rename_spec_hardening_junk_filter_and_post_claim_retries(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RC_COLAB_DRIVE_ROOT", raising=False)
    import os
    import types

    # 1. Junk files (.DS_Store, ~$*, *.tmp, Thumbs.db) are excluded from expected_files manifest
    dr = tmp_path / "DriveHardening"
    for sub in ("pending", "running", "done"):
        (dr / sub).mkdir(parents=True, exist_ok=True)
    sb = ColabDriveSandbox(
        ColabDriveConfig(drive_root=str(dr), poll_interval_sec=1, timeout_sec=60),
        tmp_path / "w_junk",
    )
    st = tmp_path / "st_junk"
    (st / "pkg").mkdir(parents=True)
    (st / "main.py").write_text("print('ok')\n", encoding="utf-8")
    (st / ".DS_Store").write_bytes(b"finder")
    (st / "pkg" / ".DS_Store").write_bytes(b"finder2")
    (st / "~$draft.py").write_text("office", encoding="utf-8")
    (st / "scratch.tmp").write_text("tmp", encoding="utf-8")
    (st / "Thumbs.db").write_bytes(b"thumbs")
    (st / "Icon\r").write_bytes(b"icon")
    (st / "pkg" / "util.py").write_text("X = 1\n", encoding="utf-8")
    sb._write_task_spec(st, entry_point="main.py", timeout_sec=60, args=None, env_overrides=None)
    spec_junk = json.loads((st / "_rc_task_spec.json").read_text(encoding="utf-8"))
    assert set(spec_junk["expected_files"].keys()) == {"main.py", "pkg/util.py"}

    # 2. Populate pending/ with edge-case tasks to test the rendered COLAB_WORKER_TEMPLATE:
    # (a) Non-dict JSON in _rc_task_spec.json -> must NOT crash worker loop
    t_nondict = dr / "pending" / "rc-01-nondict"
    t_nondict.mkdir()
    (t_nondict / "main.py").write_text("print('skip')\n", encoding="utf-8")
    (t_nondict / "_rc_task_spec.json").write_text('["not", "a", "dict"]', encoding="utf-8")
    (t_nondict / "_READY").write_text("1\n", encoding="utf-8")

    # (b) Pre-claim existing running/<task_id> -> MUST NOT be deleted (dual-worker safety!)
    t_inflight_p = dr / "pending" / "rc-02-inflight"
    t_inflight_p.mkdir()
    (t_inflight_p / "main.py").write_text("print('dup')\n", encoding="utf-8")
    (t_inflight_p / "_rc_task_spec.json").write_text(
        json.dumps({"entry_point": "main.py"}), encoding="utf-8"
    )
    (t_inflight_p / "_READY").write_text("1\n", encoding="utf-8")
    t_inflight_r = dr / "running" / "rc-02-inflight"
    t_inflight_r.mkdir()
    (t_inflight_r / "in_flight.marker").write_text("alive-worker-1", encoding="utf-8")

    # (c) Missing manifest file -> stays pending and logs periodic wait message
    t_wait = dr / "pending" / "rc-03-wait"
    t_wait.mkdir()
    (t_wait / "main.py").write_text("print('wait')\n", encoding="utf-8")
    (t_wait / "_rc_task_spec.json").write_text(
        json.dumps({"entry_point": "main.py", "expected_files": {"main.py": 14, "data.bin": 100}}),
        encoding="utf-8",
    )
    (t_wait / "_READY").write_text("1\n", encoding="utf-8")

    # (d) Post-claim spec read failure -> keeps spec_peek (custom entry_point + args + env_vars)!
    #     AND split-brain rename: run_dir.rename(done_dir) physically moves dir THEN raises OSError!
    #     Worker MUST preserve done_dir/result.json (never rmtree it!) and write _DONE_READY.
    t_split = dr / "pending" / "rc-04-splitbrain"
    t_split.mkdir()
    custom_code = (
        "import os, sys\n"
        "print('CUSTOM_EP_OK', os.environ.get('RC_TEST_ENV'), sys.argv[1:])\n"
    )
    (t_split / "custom_run.py").write_text(custom_code, encoding="utf-8")
    (t_split / "_rc_task_spec.json").write_text(
        json.dumps(
            {
                "entry_point": "custom_run.py",
                "args": ["--flag", "42"],
                "env_vars": {"RC_TEST_ENV": "kept_from_peek"},
            }
        ),
        encoding="utf-8",
    )
    (t_split / "_READY").write_text("1\n", encoding="utf-8")

    # (e) Missing declared entry point after claim (removed by setup.sh) with unrelated other.py present:
    #     MUST fail explicitly instead of running other.py!
    #     ALSO simulate transient OSError on result.json.tmp write + os.replace + _DONE_READY write!
    t_missing_ep = dr / "pending" / "rc-05-missingep"
    t_missing_ep.mkdir()
    (t_missing_ep / "declared.py").write_text("print('should be removed')\n", encoding="utf-8")
    (t_missing_ep / "unrelated_other.py").write_text("print('WRONG_SCRIPT_EXECUTED')\n", encoding="utf-8")
    (t_missing_ep / "setup.sh").write_text("#!/bin/bash\nrm -f declared.py\n", encoding="utf-8")
    (t_missing_ep / "_rc_task_spec.json").write_text(
        json.dumps({"entry_point": "declared.py", "has_setup_script": True}),
        encoding="utf-8",
    )
    (t_missing_ep / "_READY").write_text("1\n", encoding="utf-8")

    # (f) Persistent rename OSError across all 5 retries -> fallback writes result.json
    #     directly into done_dir and cleans up running/ so work is never stranded!
    t_fb = dr / "pending" / "rc-06-rename-fallback"
    t_fb.mkdir()
    (t_fb / "main.py").write_text("print('proxy_score: 0.991')\n", encoding="utf-8")
    (t_fb / "_rc_task_spec.json").write_text(
        json.dumps({"entry_point": "main.py"}),
        encoding="utf-8",
    )
    (t_fb / "_READY").write_text("1\n", encoding="utf-8")

    worker_src = ColabDriveSandbox._render_worker_source(str(dr))

    class _StopW(BaseException):
        pass

    orig_rename = Path.rename
    orig_read_text = Path.read_text
    orig_write_text = Path.write_text
    orig_replace = os.replace
    orig_sleep = time.sleep
    state = {
        "split_raised": False,
        "post_spec_failed": False,
        "tmp_write_failed": False,
        "replace_failed": False,
        "done_ready_failed": False,
        "fb_rename_fails": 0,
        "outer_ticks": 0,
    }

    def _hook_read_text(self_p: Path, *args: object, **kwargs: object) -> str:
        if (
            self_p == (dr / "running" / "rc-04-splitbrain" / "_rc_task_spec.json")
            and not state["post_spec_failed"]
        ):
            state["post_spec_failed"] = True
            raise OSError("Simulated transient post-claim spec read error")
        return orig_read_text(self_p, *args, **kwargs)  # type: ignore[arg-type]

    def _hook_rename(self_p: Path, target: Path) -> Path:
        if target == (dr / "done" / "rc-04-splitbrain") and not state["split_raised"]:
            state["split_raised"] = True
            # Drive FUSE split-brain: physically complete rename THEN raise OSError!
            orig_rename(self_p, target)
            raise OSError("Simulated FUSE split-brain rename EIO after move")
        if target == (dr / "done" / "rc-06-rename-fallback"):
            state["fb_rename_fails"] += 1
            raise OSError("Simulated persistent FUSE rename EXDEV")
        return orig_rename(self_p, target)

    def _hook_write_text(self_p: Path, data: str, *args: object, **kwargs: object) -> int:
        if (
            self_p == (dr / "running" / "rc-05-missingep" / "result.json.tmp")
            and not state["tmp_write_failed"]
        ):
            state["tmp_write_failed"] = True
            raise OSError("Simulated transient FUSE EIO on result.json.tmp")
        if (
            self_p == (dr / "done" / "rc-05-missingep" / "_DONE_READY")
            and not state["done_ready_failed"]
        ):
            state["done_ready_failed"] = True
            raise OSError("Simulated transient FUSE EIO on _DONE_READY")
        return orig_write_text(self_p, data, *args, **kwargs)  # type: ignore[arg-type]

    def _hook_replace(src: object, dst: object) -> None:
        if (
            Path(str(dst)) == (dr / "running" / "rc-05-missingep" / "result.json")
            and not state["replace_failed"]
        ):
            state["replace_failed"] = True
            raise OSError("Simulated transient FUSE EIO on os.replace")
        orig_replace(src, dst)  # type: ignore[arg-type]

    def _fast_sleep(sec: float) -> None:
        if sec >= 5:
            state["outer_ticks"] += 1
            if state["outer_ticks"] >= 2:
                raise _StopW()

    fake_colab_mod = types.ModuleType("google.colab")
    fake_colab_mod.drive = types.SimpleNamespace(mount=lambda *_a, **_kw: None)  # type: ignore[attr-defined]
    fake_google_mod = types.ModuleType("google")
    fake_google_mod.colab = fake_colab_mod  # type: ignore[attr-defined]
    old_g = sys.modules.get("google")
    old_gc = sys.modules.get("google.colab")
    sys.modules["google"] = fake_google_mod
    sys.modules["google.colab"] = fake_colab_mod
    try:
        Path.rename = _hook_rename  # type: ignore[method-assign]
        Path.read_text = _hook_read_text  # type: ignore[method-assign]
        Path.write_text = _hook_write_text  # type: ignore[method-assign]
        os.replace = _hook_replace  # type: ignore[assignment]
        time.sleep = _fast_sleep  # type: ignore[assignment]
        try:
            exec(compile(worker_src, "<colab_worker_hardening>", "exec"), {})
        except _StopW:
            pass
    finally:
        Path.rename = orig_rename  # type: ignore[method-assign]
        Path.read_text = orig_read_text  # type: ignore[method-assign]
        Path.write_text = orig_write_text  # type: ignore[method-assign]
        os.replace = orig_replace
        time.sleep = orig_sleep  # type: ignore[assignment]
        if old_g is None:
            sys.modules.pop("google", None)
        else:
            sys.modules["google"] = old_g
        if old_gc is None:
            sys.modules.pop("google.colab", None)
        else:
            sys.modules["google.colab"] = old_gc

    captured_out = capsys.readouterr().out
    # Periodic manifest wait logged once (throttled across the 2 immediate ticks)
    assert captured_out.count("[rc-03-wait] Waiting for Drive sync of manifest files:") == 1
    assert "data.bin(missing/100)" in captured_out

    # (a) Non-dict spec skipped cleanly without crashing loop
    assert t_nondict.exists() and not (dr / "done" / "rc-01-nondict").exists()

    # (b) In-flight running/<task_id> preserved intact (never rmtree'd!)
    assert (t_inflight_r / "in_flight.marker").read_text(encoding="utf-8") == "alive-worker-1"
    assert t_inflight_p.exists()

    # (d) Split-brain rename preserved done_dir/result.json AND spec_peek survived post-claim read error!
    assert state["split_raised"] is True
    assert state["post_spec_failed"] is True
    split_done = dr / "done" / "rc-04-splitbrain"
    assert (split_done / "_DONE_READY").is_file()
    split_res = json.loads((split_done / "result.json").read_text(encoding="utf-8"))
    assert split_res["returncode"] == 0, split_res
    assert "CUSTOM_EP_OK kept_from_peek ['--flag', '42']" in split_res["stdout"]

    # (e) Missing declared entry point failed explicitly (never ran unrelated_other.py!) and recovered all FUSE retries!
    assert state["tmp_write_failed"] is True
    assert state["replace_failed"] is True
    assert state["done_ready_failed"] is True
    miss_done = dr / "done" / "rc-05-missingep"
    assert (miss_done / "_DONE_READY").is_file()
    miss_res = json.loads((miss_done / "result.json").read_text(encoding="utf-8"))
    assert miss_res["returncode"] == -1
    assert "Declared entry point not found: declared.py" in miss_res["stderr"]
    assert "WRONG_SCRIPT_EXECUTED" not in miss_res["stdout"]

    # (f) Persistent rename OSError fell back to direct done_dir publish without stranding running/
    assert state["fb_rename_fails"] == 5
    fb_done = dr / "done" / "rc-06-rename-fallback"
    assert (fb_done / "_DONE_READY").is_file()
    fb_res = json.loads((fb_done / "result.json").read_text(encoding="utf-8"))
    assert fb_res["returncode"] == 0, fb_res
    assert "proxy_score: 0.991" in fb_res["stdout"]
    assert not (dr / "running" / "rc-06-rename-fallback").exists()

    # 3. Additional Drive FUSE & spec edge-case regressions:
    # (g) Split-brain rename with STALE FUSE `run_dir.exists() == True` MUST NOT call `shutil.rmtree(done_dir)`!
    # (h) Fallback publish MUST write `_DONE_READY` BEFORE `shutil.rmtree(run_dir)`!
    # (i) Missing entry point logs periodic wait; malformed `timeout_sec: "bad"` does NOT crash worker loop!
    import shutil

    dr3 = tmp_path / "DriveEdge"
    for sub in ("pending", "running", "done"):
        (dr3 / sub).mkdir(parents=True, exist_ok=True)
    t_stale = dr3 / "pending" / "rc-01-stale-exists"
    t_stale.mkdir()
    (t_stale / "main.py").write_text("print('STALE_SPLIT_OK')\n", encoding="utf-8")
    (t_stale / "_rc_task_spec.json").write_text(
        json.dumps({"entry_point": "main.py"}), encoding="utf-8"
    )
    (t_stale / "_READY").write_text("1\n", encoding="utf-8")

    t_order = dr3 / "pending" / "rc-02-fb-order"
    t_order.mkdir()
    (t_order / "main.py").write_text("print('FB_ORDER_OK')\n", encoding="utf-8")
    (t_order / "_rc_task_spec.json").write_text(
        json.dumps({"entry_point": "main.py"}), encoding="utf-8"
    )
    (t_order / "_READY").write_text("1\n", encoding="utf-8")

    t_bad_to = dr3 / "pending" / "rc-03-bad-timeout"
    t_bad_to.mkdir()
    (t_bad_to / "main.py").write_text("print('BAD_TO_SURVIVED')\n", encoding="utf-8")
    (t_bad_to / "_rc_task_spec.json").write_text(
        json.dumps({"entry_point": "main.py", "timeout_sec": "bad", "setup_timeout_sec": "nope"}),
        encoding="utf-8",
    )
    (t_bad_to / "_READY").write_text("1\n", encoding="utf-8")

    t_miss_main = dr3 / "pending" / "rc-04-miss-main"
    t_miss_main.mkdir()
    (t_miss_main / "_rc_task_spec.json").write_text(
        json.dumps({"entry_point": "main.py"}), encoding="utf-8"
    )
    (t_miss_main / "_READY").write_text("1\n", encoding="utf-8")

    w3_src = ColabDriveSandbox._render_worker_source(str(dr3))
    orig_exists3 = Path.exists
    orig_rename3 = Path.rename
    orig_rmtree3 = shutil.rmtree
    orig_write3 = Path.write_text
    orig_sleep3 = time.sleep
    stale_deleted: list[str] = []
    fb_events: list[str] = []
    edge_state = {"stale_fired": False, "ticks": 0}

    def _edge_rename(self_p: Path, target: Path) -> Path:
        if target == (dr3 / "done" / "rc-01-stale-exists") and not edge_state["stale_fired"]:
            edge_state["stale_fired"] = True
            orig_rename3(self_p, target)
            raise OSError("Simulated FUSE split-brain rename with stale dentry")
        if target == (dr3 / "done" / "rc-02-fb-order"):
            raise OSError("Simulated persistent rename EXDEV")
        return orig_rename3(self_p, target)

    def _edge_exists(self_p: Path) -> bool:
        if self_p == (dr3 / "running" / "rc-01-stale-exists") and edge_state["stale_fired"]:
            return True  # Stale positive FUSE dentry cache!
        return orig_exists3(self_p)

    def _edge_rmtree(p: object, *a: object, **kw: object) -> None:
        pp = Path(str(p))
        if pp == (dr3 / "done" / "rc-01-stale-exists"):
            stale_deleted.append(str(pp))
        if pp == (dr3 / "running" / "rc-02-fb-order"):
            fb_events.append("rmtree_running")
        orig_rmtree3(p, *a, **kw)  # type: ignore[arg-type]

    def _edge_write(self_p: Path, data: str, *a: object, **kw: object) -> int:
        if self_p == (dr3 / "done" / "rc-02-fb-order" / "_DONE_READY"):
            fb_events.append("write_DONE_READY")
        return orig_write3(self_p, data, *a, **kw)  # type: ignore[arg-type]

    def _edge_sleep(sec: float) -> None:
        if sec >= 5:
            edge_state["ticks"] += 1
            if edge_state["ticks"] >= 1:
                raise _StopW()

    sys.modules["google"] = fake_google_mod
    sys.modules["google.colab"] = fake_colab_mod
    try:
        Path.rename = _edge_rename  # type: ignore[method-assign]
        Path.exists = _edge_exists  # type: ignore[method-assign]
        shutil.rmtree = _edge_rmtree  # type: ignore[assignment]
        Path.write_text = _edge_write  # type: ignore[method-assign]
        time.sleep = _edge_sleep  # type: ignore[assignment]
        try:
            exec(compile(w3_src, "<colab_worker_edge>", "exec"), {})
        except _StopW:
            pass
    finally:
        Path.rename = orig_rename3  # type: ignore[method-assign]
        Path.exists = orig_exists3  # type: ignore[method-assign]
        shutil.rmtree = orig_rmtree3
        Path.write_text = orig_write3  # type: ignore[method-assign]
        time.sleep = orig_sleep3  # type: ignore[assignment]
        if old_g is None:
            sys.modules.pop("google", None)
        else:
            sys.modules["google"] = old_g
        if old_gc is None:
            sys.modules.pop("google.colab", None)
        else:
            sys.modules["google.colab"] = old_gc

    edge_out = capsys.readouterr().out
    assert stale_deleted == [], f"Stale FUSE cache caused deletion of done_dir: {stale_deleted}"
    assert json.loads((dr3 / "done" / "rc-01-stale-exists" / "result.json").read_text())["stdout"].strip() == "STALE_SPLIT_OK"
    assert (dr3 / "done" / "rc-01-stale-exists" / "_DONE_READY").is_file()
    assert fb_events == ["write_DONE_READY", "rmtree_running"], f"Wrong fallback order: {fb_events}"
    assert json.loads((dr3 / "done" / "rc-03-bad-timeout" / "result.json").read_text())["stdout"].strip() == "BAD_TO_SURVIVED"
    assert "[rc-04-miss-main] Waiting for Drive sync of manifest files: main.py(missing)" in edge_out


def test_colab_cli_attempt2_upload_invalidation_bootstrap_loss_retry_adc_auth_and_ep_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    import researchclaw.experiment.colab_cli_sandbox as ccs_mod

    monkeypatch.setattr(ccs_mod, "_ATTACH_PROBE_RETRY_BACKOFF_SEC", (0.01,))

    proj = tmp_path / "proj_item69"
    proj.mkdir()
    (proj / "main.py").write_text("print('proxy_score: 0.96')\n", encoding="utf-8")

    # 1. Item 6a: `_is_session_lost_upload` on BOTH attempt 0 AND attempt 1 MUST unconditionally
    # call `_invalidate_dead_session()` so `_active_session` is cleared (not leaked as active!).
    vm1 = tmp_path / "vm_up2" / "content"
    vm1.mkdir(parents=True)
    fake_up2 = tmp_path / "fake_up2.py"
    fake_up2.write_text(
        """
import sys
args = sys.argv[1:]
idx = 0
while idx < len(args):
    if args[idx] in ("--auth", "--config", "-c", "--client-oauth-config"):
        idx += 2
    elif args[idx] in ("--public-api", "--no-public-api"):
        idx += 1
    else:
        break
sub = args[idx] if idx < len(args) else ""
if sub in ("sessions", "new", "stop"):
    sys.exit(0)
if sub == "upload":
    sys.stderr.write("[colab] 401 Client Error: session expired\\n")
    sys.exit(1)
sys.exit(0)
""",
        encoding="utf-8",
    )
    bin_up2 = tmp_path / "colab_up2"
    bin_up2.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_up2}" "$@"\n', encoding="utf-8")
    bin_up2.chmod(0o755)

    sb_up2 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(bin_up2),
            session_name="rc-up-fail-0",
            gpu="L4",
            gpu_fallbacks=(),
            keep_alive=True,
            state_file=str(tmp_path / "up2_sf.json"),
            auto_proxy=False,
        ),
        tmp_path / "w_up2",
    )
    try:
        res_up2 = sb_up2.run_project(proj, entry_point="main.py", timeout_sec=15)
        assert res_up2.returncode == -1
        assert sb_up2._active_session is None
        assert len(sb_up2._invalidated_owned_sessions) == 2
        assert "rc-up-fail-0" in sb_up2._invalidated_owned_sessions
    finally:
        sb_up2.close()

    # 2. Item 6b: `_SessionLostDuringBootstrapError` after `colab new` succeeds ->
    # invalidates the dead session AND retries on attempt 1 to succeed with a fresh session!
    vm_boot = tmp_path / "vm_boot" / "content"
    vm_boot.mkdir(parents=True)
    boot_state = tmp_path / "boot_state.json"
    fake_boot = tmp_path / "fake_boot.py"
    fake_boot.write_text(
        f"""
import json, pathlib, shutil, subprocess, sys
VM = pathlib.Path({str(vm_boot)!r})
ST = pathlib.Path({str(boot_state)!r})
st = json.loads(ST.read_text(encoding="utf-8")) if ST.exists() else {{"boot_fails": 0, "new_sessions": []}}
args = sys.argv[1:]
idx = 0
while idx < len(args):
    if args[idx] in ("--auth", "--config", "-c", "--client-oauth-config"):
        idx += 2
    elif args[idx] in ("--public-api", "--no-public-api"):
        idx += 1
    else:
        break
sub = args[idx] if idx < len(args) else ""
rest = args[idx + 1:]
sess = rest[rest.index("-s") + 1] if "-s" in rest else ""
if sub == "sessions":
    sys.exit(0)
if sub == "new":
    st["new_sessions"].append(sess)
    ST.write_text(json.dumps(st), encoding="utf-8")
    sys.exit(0)
if sub == "upload":
    pos = [rest[i] for i in range(len(rest)) if rest[i] not in ("-s", "--session") and (i == 0 or rest[i - 1] not in ("-s", "--session"))]
    dst = VM / pos[1].lstrip("/").removeprefix("content/")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pos[0], dst)
    sys.exit(0)
if sub == "exec":
    f_idx = rest.index("-f") + 1
    code = pathlib.Path(rest[f_idx]).read_text(encoding="utf-8")
    if "__RC_PKG_EXIT__" in code:
        if st["boot_fails"] == 0:
            st["boot_fails"] += 1
            ST.write_text(json.dumps(st), encoding="utf-8")
            sys.stderr.write("[colab] 404 Client Error: runtime disappeared during bootstrap\\n")
            sys.exit(1)
        sys.stdout.write("\\n__RC_PKG_EXIT__:0\\n")
        sys.exit(0)
    code = code.replace("/content", str(VM))
    rf = VM.parent / "_run.py"
    rf.write_text(code, encoding="utf-8")
    cp = subprocess.run([sys.executable, str(rf)], cwd=str(VM), text=True, capture_output=True)
    sys.stdout.write(cp.stdout)
    sys.stderr.write(cp.stderr)
    sys.exit(cp.returncode)
if sub == "stop":
    sys.exit(0)
sys.exit(0)
""",
        encoding="utf-8",
    )
    bin_boot = tmp_path / "colab_boot"
    bin_boot.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_boot}" "$@"\n', encoding="utf-8")
    bin_boot.chmod(0o755)

    sb_boot = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(bin_boot),
            session_name="rc-boot-1",
            gpu="L4",
            gpu_fallbacks=(),
            packages=("dummy-pkg",),
            keep_alive=True,
            state_file=str(tmp_path / "boot_sf.json"),
            auto_proxy=False,
        ),
        tmp_path / "w_boot",
    )
    try:
        res_boot = sb_boot.run_project(proj, entry_point="main.py", timeout_sec=15)
        assert res_boot.returncode == 0, res_boot.stderr
        assert "rc-boot-1" in sb_boot._invalidated_owned_sessions
        assert sb_boot._active_session is not None
        assert sb_boot._active_session != "rc-boot-1"
        assert pytest.approx(res_boot.metrics["proxy_score"], rel=1e-5) == 0.96
    finally:
        sb_boot.close()

    # 3. Item 9a: `colab --auth adc --config <missing> sessions` returning RC=0 with
    # "No valid default credentials found" on stderr MUST be treated as auth failure (never empty list!)
    fake_adc = tmp_path / "fake_adc.py"
    fake_adc.write_text(
        """
import sys
args = sys.argv[1:]
if "sessions" in args:
    sys.stderr.write("No valid default credentials found. Run gcloud auth application-default login.\\n")
    sys.exit(0)
if "new" in args:
    sys.stderr.write("FATAL: called colab new despite ADC auth error!\\n")
    sys.exit(99)
sys.exit(0)
""",
        encoding="utf-8",
    )
    bin_adc = tmp_path / "colab_adc"
    bin_adc.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_adc}" "$@"\n', encoding="utf-8")
    bin_adc.chmod(0o755)

    sb_adc = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(bin_adc),
            auth="adc",
            session_name="adc-sess",
            keep_alive=True,
            state_file=str(tmp_path / "missing_adc_cfg.json"),
            auto_proxy=False,
        ),
        tmp_path / "w_adc",
    )
    try:
        assert sb_adc._list_session_entries() is None
        with pytest.raises(RuntimeError, match="not yet authenticated"):
            sb_adc._probe_existing_sessions_stdout()
        res_adc = sb_adc.run_project(proj, entry_point="main.py", timeout_sec=15)
        assert res_adc.returncode == -1
        assert "not yet authenticated" in res_adc.stderr
        # query_usage, query_whoami, and stop_named_session also reject RC=0 auth prompts!
        fake_adc_rc0 = tmp_path / "fake_adc_rc0.py"
        fake_adc_rc0.write_text(
            'import sys\nsys.stderr.write("No valid default credentials found.\\n")\nsys.exit(0)\n',
            encoding="utf-8",
        )
        bin_adc_rc0 = tmp_path / "colab_adc_rc0"
        bin_adc_rc0.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{fake_adc_rc0}" "$@"\n', encoding="utf-8"
        )
        bin_adc_rc0.chmod(0o755)
        cfg_adc_rc0 = ColabCliConfig(
            colab_binary=str(bin_adc_rc0), auth="adc", auto_proxy=False
        )
        assert ColabCliSandbox.query_usage(cfg_adc_rc0)["ok"] is False
        assert ColabCliSandbox.query_whoami(cfg_adc_rc0)["ok"] is False
        assert ColabCliSandbox.stop_named_session(cfg_adc_rc0, "rc-any") is False
    finally:
        sb_adc.close()

    # 4. Item 9b: `sess_name in (name, ep)` guards pre-existing endpoint IDs in both
    # `_reconcile_timed_out_allocation` (L1105) and `_ensure_session` (L1363), AND MUST NEVER
    # auto-stop an untracked `[?]` endpoint when `post_entries` has `("?", sess_name, ...)`!
    sb_ep = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(bin_boot),
            session_name="m-s-existing99",
            gpu="L4",
            gpu_fallbacks=(),
            keep_alive=True,
            state_file=str(tmp_path / "ep_sf.json"),
            auto_proxy=False,
        ),
        tmp_path / "w_ep",
    )
    try:
        monkeypatch.setattr(sb_ep, "_list_session_entries", lambda **_kw: None)
        reusable_ep = sb_ep._reconcile_timed_out_allocation(
            "m-s-existing99",
            pre_entries=[("?", "m-s-existing99", "A100")],
            requested_hw="L4",
        )
        assert reusable_ep is False
        assert "m-s-existing99" not in sb_ep._pending_stop_sessions

        # Critical regression: on ephemeral store with pre_entries=None or [], if post_entries
        # shows `[?] m-s-existing99`, NEVER auto-stop it (return False to rotate)!
        sb_ep_eph = ColabCliSandbox(
            ColabCliConfig(
                colab_binary=str(bin_boot),
                session_name="m-s-existing99",
                gpu="L4",
                gpu_fallbacks=(),
                keep_alive=False,
                auto_proxy=False,
            ),
            tmp_path / "w_ep_eph",
        )
        stopped_untracked: list[str] = []
        try:
            monkeypatch.setattr(
                sb_ep_eph,
                "_list_session_entries",
                lambda **_kw: [("?", "m-s-existing99", "A100")],
            )
            monkeypatch.setattr(
                sb_ep_eph,
                "_stop_session_checked",
                lambda s, **_kw: (stopped_untracked.append(s) or True),
            )
            assert sb_ep_eph._reconcile_timed_out_allocation("m-s-existing99", pre_entries=None) is False
            assert sb_ep_eph._reconcile_timed_out_allocation("m-s-existing99", pre_entries=[]) is False
            assert stopped_untracked == []
            assert "m-s-existing99" not in sb_ep_eph._pending_stop_sessions

            # Ephemeral-store attach probe MUST preserve remote endpoints so transient
            # `_list_session_entries() is None` still rotates before `colab new`!
            eph_new_args: list[list[str]] = []
            monkeypatch.setattr(
                sb_ep_eph,
                "_probe_existing_sessions_stdout",
                lambda **_kw: "[?] m-s-existing99 | Hardware: A100 | Shape: Standard | Variant: GPU\n",
            )
            monkeypatch.setattr(sb_ep_eph, "_list_session_entries", lambda **_kw: None)
            monkeypatch.setattr(sb_ep_eph, "_run_session_bootstrap_once", lambda _s: None)
            monkeypatch.setattr(
                sb_ep_eph,
                "_run_colab",
                lambda sub_args, **_kw: (
                    eph_new_args.append(list(sub_args))
                    or subprocess.CompletedProcess(args=["colab", *sub_args], returncode=0, stdout="", stderr="")
                ),
            )
            prov_eph = sb_ep_eph._ensure_session()
            assert prov_eph != "m-s-existing99" and prov_eph.startswith("rc-")
            assert eph_new_args and eph_new_args[0][:3] == ["new", "-s", prov_eph]
        finally:
            sb_ep_eph._pending_stop_sessions.clear()
            sb_ep_eph.close()

        # In `_ensure_session`, colliding with an existing endpoint ID rotates to a fresh `rc-<hex>`!
        seen_new_args: list[list[str]] = []
        monkeypatch.setattr(
            sb_ep,
            "_probe_existing_sessions_stdout",
            lambda **_kw: "[?] m-s-existing99 | Hardware: A100 | Shape: Standard | Variant: GPU\n",
        )
        monkeypatch.setattr(
            sb_ep,
            "_list_session_entries",
            lambda **_kw: [("?", "m-s-existing99", "A100")],
        )
        monkeypatch.setattr(sb_ep, "_run_session_bootstrap_once", lambda _s: None)

        def _cap_new(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            seen_new_args.append(list(sub_args))
            return subprocess.CompletedProcess(args=["colab", *sub_args], returncode=0, stdout="", stderr="")

        monkeypatch.setattr(sb_ep, "_run_colab", _cap_new)
        provisioned = sb_ep._ensure_session()
        assert provisioned != "m-s-existing99"
        assert provisioned.startswith("rc-")
        assert seen_new_args and seen_new_args[0][:3] == ["new", "-s", provisioned]
    finally:
        sb_ep.close()


def test_colab_bootstrap_narrow_session_lost_and_worker_post_rename_eio_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RC_COLAB_DRIVE_ROOT", raising=False)
    import shutil
    import types

    proj = tmp_path / "proj_c3"
    proj.mkdir()
    (proj / "main.py").write_text("print('proxy_score: 0.975')\n", encoding="utf-8")

    # 1. C3a: `colab install` emitting bare 404/401/expired from pip MUST NOT trigger
    # `_SessionLostDuringBootstrapError` or allocate a second VM under keep_alive=True!
    pkg_log = tmp_path / "pkg_new.jsonl"
    fake_pkg = tmp_path / "fake_pkg.py"
    fake_pkg.write_text(
        f"""
import json, pathlib, sys
LOG = pathlib.Path({str(pkg_log)!r})
args = sys.argv[1:]
idx = 0
while idx < len(args):
    if args[idx] in ("--auth", "--config", "-c", "--client-oauth-config"):
        idx += 2
    elif args[idx] in ("--public-api", "--no-public-api"):
        idx += 1
    else:
        break
sub = args[idx] if idx < len(args) else ""
rest = args[idx + 1:]
sess = rest[rest.index("-s") + 1] if "-s" in rest else ""
if sub == "sessions":
    sys.exit(0)
if sub == "new":
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(sess) + "\\n")
    sys.exit(0)
if sub == "exec":
    f_idx = rest.index("-f") + 1
    code = pathlib.Path(rest[f_idx]).read_text(encoding="utf-8")
    if "__RC_PKG_EXIT__" in code:
        sys.stdout.write("\\n__RC_PKG_EXIT__:1\\n")
        sys.stderr.write(
            "ERROR: HTTP error 404 while getting https://pypi.org/simple/missing/ (401 token expired)\\n"
            "HTTPError: 404 Client Error: Not Found for url: https://private-pypi.example.com/missing.whl\\n"
            "subprocess.CalledProcessError: Command '['/usr/bin/python3', '-m', 'pip', 'install', 'missing-pkg']' returned non-zero exit status 1.\\n"
        )
        sys.exit(1)
    sys.exit(0)
sys.exit(0)
""",
        encoding="utf-8",
    )
    bin_pkg = tmp_path / "colab_pkg"
    bin_pkg.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_pkg}" "$@"\n', encoding="utf-8")
    bin_pkg.chmod(0o755)

    sb_pkg = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(bin_pkg),
            session_name="rc-pkg-404",
            gpu="L4",
            gpu_fallbacks=(),
            packages=("missing-pkg",),
            keep_alive=True,
            state_file=str(tmp_path / "pkg_sf.json"),
            auto_proxy=False,
        ),
        tmp_path / "w_pkg",
    )
    try:
        r_pkg = sb_pkg.run_project(proj, entry_point="main.py", timeout_sec=15)
        assert r_pkg.returncode == -1
        assert "Colab package install failed" in r_pkg.stderr
        assert sb_pkg._active_session == "rc-pkg-404"
        assert sb_pkg._invalidated_owned_sessions == set()
        new_calls = [json.loads(ln) for ln in pkg_log.read_text(encoding="utf-8").splitlines()]
        assert new_calls == ["rc-pkg-404"], f"Leaked extra VM on pip 404: {new_calls}"
    finally:
        sb_pkg.close()

    # 2. C3b: `setup_script` failing on a live VM with curl/HF 404 or 401 Client Error
    # MUST NOT trigger `_SessionLostDuringBootstrapError` or allocate a second VM!
    vm_set = tmp_path / "vm_set" / "content"
    vm_set.mkdir(parents=True)
    set_log = tmp_path / "set_new.jsonl"
    fake_set = tmp_path / "fake_set.py"
    fake_set.write_text(
        f"""
import json, pathlib, shutil, subprocess, sys
VM = pathlib.Path({str(vm_set)!r})
LOG = pathlib.Path({str(set_log)!r})
args = sys.argv[1:]
idx = 0
while idx < len(args):
    if args[idx] in ("--auth", "--config", "-c", "--client-oauth-config"):
        idx += 2
    elif args[idx] in ("--public-api", "--no-public-api"):
        idx += 1
    else:
        break
sub = args[idx] if idx < len(args) else ""
rest = args[idx + 1:]
sess = rest[rest.index("-s") + 1] if "-s" in rest else ""
if sub == "sessions":
    sys.exit(0)
if sub == "new":
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(sess) + "\\n")
    sys.exit(0)
if sub == "upload":
    pos = [rest[i] for i in range(len(rest)) if rest[i] not in ("-s", "--session") and (i == 0 or rest[i - 1] not in ("-s", "--session"))]
    dst = VM / pos[1].lstrip("/").removeprefix("content/")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pos[0], dst)
    sys.exit(0)
if sub == "exec":
    f_idx = rest.index("-f") + 1
    code = pathlib.Path(rest[f_idx]).read_text(encoding="utf-8").replace("/content", str(VM))
    rf = VM.parent / "_run.py"
    rf.write_text(code, encoding="utf-8")
    cp = subprocess.run([sys.executable, str(rf)], cwd=str(VM), text=True, capture_output=True)
    sys.stdout.write(cp.stdout.replace("\\n", "\\r\\n"))
    sys.stderr.write(cp.stderr)
    sys.exit(cp.returncode)
sys.exit(0)
""",
        encoding="utf-8",
    )
    bin_set = tmp_path / "colab_set"
    bin_set.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_set}" "$@"\n', encoding="utf-8")
    bin_set.chmod(0o755)

    sb_set = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(bin_set),
            session_name="rc-set-hf401",
            gpu="L4",
            gpu_fallbacks=(),
            setup_script=(
                "printf 'curl: (22) 404 Not Found\\n401 Client Error: Unauthorized for url: https://huggingface.co/private' >&2; exit 1"
            ),
            keep_alive=True,
            state_file=str(tmp_path / "set_sf.json"),
            auto_proxy=False,
        ),
        tmp_path / "w_set",
    )
    try:
        r_set = sb_set.run_project(proj, entry_point="main.py", timeout_sec=15)
        assert r_set.returncode == -1
        assert "Colab setup_script failed" in r_set.stderr
        assert sb_set._active_session == "rc-set-hf401"
        assert sb_set._invalidated_owned_sessions == set()
        new_calls_set = [json.loads(ln) for ln in set_log.read_text(encoding="utf-8").splitlines()]
        assert new_calls_set == ["rc-set-hf401"], f"Leaked extra VM on setup_script HF error: {new_calls_set}"
    finally:
        sb_set.close()

    # 3. C3c: Genuine Colab session loss during `setup_script` (explicit `session '<name>' not found`)
    # MUST still raise `_SessionLostDuringBootstrapError`, invalidate dead session, and recover!
    lost_state = tmp_path / "lost_set_state.json"
    fake_set_lost = tmp_path / "fake_set_lost.py"
    fake_set_lost.write_text(
        f"""
import json, pathlib, shutil, subprocess, sys
VM = pathlib.Path({str(vm_set)!r})
ST = pathlib.Path({str(lost_state)!r})
st = json.loads(ST.read_text(encoding="utf-8")) if ST.exists() else {{"lost_once": False, "new": []}}
args = sys.argv[1:]
idx = 0
while idx < len(args):
    if args[idx] in ("--auth", "--config", "-c", "--client-oauth-config"):
        idx += 2
    elif args[idx] in ("--public-api", "--no-public-api"):
        idx += 1
    else:
        break
sub = args[idx] if idx < len(args) else ""
rest = args[idx + 1:]
sess = rest[rest.index("-s") + 1] if "-s" in rest else ""
if sub == "sessions":
    sys.exit(0)
if sub == "new":
    st["new"].append(sess)
    ST.write_text(json.dumps(st), encoding="utf-8")
    sys.exit(0)
if sub == "upload":
    pos = [rest[i] for i in range(len(rest)) if rest[i] not in ("-s", "--session") and (i == 0 or rest[i - 1] not in ("-s", "--session"))]
    dst = VM / pos[1].lstrip("/").removeprefix("content/")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pos[0], dst)
    sys.exit(0)
if sub == "exec":
    if not st["lost_once"]:
        st["lost_once"] = True
        ST.write_text(json.dumps(st), encoding="utf-8")
        sys.stderr.write(f"[colab] Session '{{sess}}' not found\\n")
        sys.exit(1)
    f_idx = rest.index("-f") + 1
    code = pathlib.Path(rest[f_idx]).read_text(encoding="utf-8").replace("/content", str(VM))
    rf = VM.parent / "_run_lost.py"
    rf.write_text(code, encoding="utf-8")
    cp = subprocess.run([sys.executable, str(rf)], cwd=str(VM), text=True, capture_output=True)
    sys.stdout.write(cp.stdout)
    sys.stderr.write(cp.stderr)
    sys.exit(cp.returncode)
sys.exit(0)
""",
        encoding="utf-8",
    )
    bin_set_lost = tmp_path / "colab_set_lost"
    bin_set_lost.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{fake_set_lost}" "$@"\n', encoding="utf-8"
    )
    bin_set_lost.chmod(0o755)

    sb_lost = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(bin_set_lost),
            session_name="rc-set-lost0",
            gpu="L4",
            gpu_fallbacks=(),
            setup_script="echo setup_ok",
            keep_alive=True,
            state_file=str(tmp_path / "lost_sf.json"),
            auto_proxy=False,
        ),
        tmp_path / "w_lost",
    )
    try:
        r_lost = sb_lost.run_project(proj, entry_point="main.py", timeout_sec=15)
        assert r_lost.returncode == 0, r_lost.stderr
        assert "rc-set-lost0" in sb_lost._invalidated_owned_sessions
        assert sb_lost._active_session is not None
        assert sb_lost._active_session != "rc-set-lost0"
        assert pytest.approx(r_lost.metrics["proxy_score"], rel=1e-5) == 0.975
    finally:
        sb_lost.close()

    # 4. C1b: Post-rename FUSE EIO when reading `done_dir/result.json` MUST NOT `rmtree(done_dir)`
    # AND `_done_already_has_result` MUST verify `_done_res_fp.read_text() == _res_json` consistently!
    dr = tmp_path / "DriveC1b"
    for sub in ("pending", "running", "done"):
        (dr / sub).mkdir(parents=True, exist_ok=True)

    # Task A: split-brain rename followed by 2 transient EIOs on reading done_dir/result.json
    t_eio = dr / "pending" / "rc-01-post-rename-eio"
    t_eio.mkdir()
    (t_eio / "main.py").write_text("print('POST_RENAME_EIO_OK')\n", encoding="utf-8")
    (t_eio / "_rc_task_spec.json").write_text(
        json.dumps({"entry_point": "main.py"}), encoding="utf-8"
    )
    (t_eio / "_READY").write_text("1\n", encoding="utf-8")

    # Task B: pre-existing stale done_dir/result.json with mismatched content while run_dir.exists()
    # transiently flickers False during the write loop -> MUST NOT falsely accept stale done_dir!
    t_stale_done = dr / "pending" / "rc-02-stale-done-mismatch"
    t_stale_done.mkdir()
    (t_stale_done / "main.py").write_text("print('FRESH_RESULT_OK')\n", encoding="utf-8")
    (t_stale_done / "_rc_task_spec.json").write_text(
        json.dumps({"entry_point": "main.py"}), encoding="utf-8"
    )
    (t_stale_done / "_READY").write_text("1\n", encoding="utf-8")
    stale_done_dir = dr / "done" / "rc-02-stale-done-mismatch"
    stale_done_dir.mkdir(parents=True)
    (stale_done_dir / "result.json").write_text(
        json.dumps({"returncode": 0, "stdout": "STALE_WRONG_RESULT\n", "stderr": ""}),
        encoding="utf-8",
    )

    # Task C: pre-existing corrupt non-UTF-8 done_dir/result.json while run_dir.exists()
    # flickers False -> `_done_already_has_result` MUST catch UnicodeDecodeError instead of crashing worker!
    t_corrupt_utf8 = dr / "pending" / "rc-03-corrupt-utf8-done"
    t_corrupt_utf8.mkdir()
    (t_corrupt_utf8 / "main.py").write_text("print('UTF8_RECOVERY_OK')\n", encoding="utf-8")
    (t_corrupt_utf8 / "_rc_task_spec.json").write_text(
        json.dumps({"entry_point": "main.py"}), encoding="utf-8"
    )
    (t_corrupt_utf8 / "_READY").write_text("1\n", encoding="utf-8")
    corrupt_done_dir = dr / "done" / "rc-03-corrupt-utf8-done"
    corrupt_done_dir.mkdir(parents=True)
    (corrupt_done_dir / "result.json").write_bytes(b"\xff\xfe\x00corrupt_utf8")

    w_src = ColabDriveSandbox._render_worker_source(str(dr))

    class _StopC1b(BaseException):
        pass

    orig_rename = Path.rename
    orig_read_text = Path.read_text
    orig_exists = Path.exists
    orig_rmtree = shutil.rmtree
    orig_sleep = time.sleep
    eio_state = {
        "split_done": False,
        "read_eio_count": 0,
        "flickered_false": False,
        "corrupt_flickered": False,
        "ticks": 0,
    }
    eio_rmtree_calls: list[str] = []

    def _c1b_rename(self_p: Path, target: Path) -> Path:
        if target == (dr / "done" / "rc-01-post-rename-eio") and not eio_state["split_done"]:
            eio_state["split_done"] = True
            orig_rename(self_p, target)
            raise OSError("Simulated FUSE split-brain rename")
        return orig_rename(self_p, target)

    def _c1b_read_text(self_p: Path, *a: object, **kw: object) -> str:
        if (
            self_p == (dr / "done" / "rc-01-post-rename-eio" / "result.json")
            and eio_state["split_done"]
            and eio_state["read_eio_count"] < 2
        ):
            eio_state["read_eio_count"] += 1
            raise OSError("Simulated post-rename FUSE EIO reading result.json")
        return orig_read_text(self_p, *a, **kw)  # type: ignore[arg-type]

    def _c1b_exists(self_p: Path) -> bool:
        if (
            self_p == (dr / "running" / "rc-02-stale-done-mismatch")
            and orig_exists(self_p)
            and not eio_state["flickered_false"]
            and orig_exists(self_p / "main.py")
        ):
            eio_state["flickered_false"] = True
            return False  # Transient negative dentry cache while stale done_dir exists!
        if (
            self_p == (dr / "running" / "rc-03-corrupt-utf8-done")
            and orig_exists(self_p)
            and not eio_state["corrupt_flickered"]
            and orig_exists(self_p / "main.py")
        ):
            eio_state["corrupt_flickered"] = True
            return False  # Transient negative dentry cache while corrupt UTF-8 done_dir exists!
        return orig_exists(self_p)

    def _c1b_rmtree(p: object, *a: object, **kw: object) -> None:
        pp = Path(str(p))
        if pp == (dr / "done" / "rc-01-post-rename-eio"):
            eio_rmtree_calls.append(str(pp))
        orig_rmtree(p, *a, **kw)  # type: ignore[arg-type]

    def _c1b_sleep(sec: float) -> None:
        if sec >= 5:
            eio_state["ticks"] += 1
            if eio_state["ticks"] >= 1:
                raise _StopC1b()

    fake_colab_mod = types.ModuleType("google.colab")
    fake_colab_mod.drive = types.SimpleNamespace(mount=lambda *_a, **_kw: None)  # type: ignore[attr-defined]
    fake_google_mod = types.ModuleType("google")
    fake_google_mod.colab = fake_colab_mod  # type: ignore[attr-defined]
    old_g = sys.modules.get("google")
    old_gc = sys.modules.get("google.colab")
    sys.modules["google"] = fake_google_mod
    sys.modules["google.colab"] = fake_colab_mod
    try:
        Path.rename = _c1b_rename  # type: ignore[method-assign]
        Path.read_text = _c1b_read_text  # type: ignore[method-assign]
        Path.exists = _c1b_exists  # type: ignore[method-assign]
        shutil.rmtree = _c1b_rmtree  # type: ignore[assignment]
        time.sleep = _c1b_sleep  # type: ignore[assignment]
        try:
            exec(compile(w_src, "<colab_worker_c1b>", "exec"), {})
        except _StopC1b:
            pass
    finally:
        Path.rename = orig_rename  # type: ignore[method-assign]
        Path.read_text = orig_read_text  # type: ignore[method-assign]
        Path.exists = orig_exists  # type: ignore[method-assign]
        shutil.rmtree = orig_rmtree
        time.sleep = orig_sleep  # type: ignore[assignment]
        if old_g is None:
            sys.modules.pop("google", None)
        else:
            sys.modules["google"] = old_g
        if old_gc is None:
            sys.modules.pop("google.colab", None)
        else:
            sys.modules["google.colab"] = old_gc

    assert eio_state["split_done"] is True
    assert eio_state["read_eio_count"] == 2
    assert eio_rmtree_calls == [], f"Post-rename EIO caused rmtree(done_dir): {eio_rmtree_calls}"
    eio_done = dr / "done" / "rc-01-post-rename-eio"
    assert (eio_done / "_DONE_READY").is_file()
    eio_res = json.loads((eio_done / "result.json").read_text(encoding="utf-8"))
    assert eio_res["returncode"] == 0 and "POST_RENAME_EIO_OK" in eio_res["stdout"]

    assert eio_state["flickered_false"] is True
    stale_res = json.loads((stale_done_dir / "result.json").read_text(encoding="utf-8"))
    assert "FRESH_RESULT_OK" in stale_res["stdout"]
    assert "STALE_WRONG_RESULT" not in stale_res["stdout"]
    assert (stale_done_dir / "_DONE_READY").is_file()

    assert eio_state["corrupt_flickered"] is True
    corrupt_res = json.loads((corrupt_done_dir / "result.json").read_text(encoding="utf-8"))
    assert corrupt_res["returncode"] == 0 and "UTF8_RECOVERY_OK" in corrupt_res["stdout"]
    assert (corrupt_done_dir / "_DONE_READY").is_file()


def test_audit_p0_and_p1_colab_ssh_config_and_acp_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gc
    import os
    import time
    import researchclaw.experiment.colab_cli_sandbox as ccs_mod
    import researchclaw.experiment.colab_sandbox as cs_mod
    from researchclaw.config import (
        ColabCliConfig,
        ColabDriveConfig,
        ExperimentConfig,
        RCConfig,
        SshRemoteConfig,
    )
    from researchclaw.experiment.factory import create_sandbox
    from researchclaw.experiment.ssh_sandbox import SshRemoteSandbox
    from researchclaw.llm.acp_client import ACPClient, ACPConfig

    # --- P0-1: factory.create_sandbox resolves drive_root="auto" without polluting CWD ---
    fake_home = tmp_path / "home_p01"
    drive_my = fake_home / "Library" / "CloudStorage" / "GoogleDrive-user@example.com" / "My Drive"
    drive_my.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("RC_COLAB_DRIVE_ROOT", raising=False)
    cwd_p01 = tmp_path / "cwd_p01"
    cwd_p01.mkdir()
    monkeypatch.chdir(cwd_p01)
    exp_cfg_p01 = ExperimentConfig(
        mode="colab_drive",
        colab_drive=ColabDriveConfig(drive_root="auto", poll_interval_sec=1, timeout_sec=30),
    )
    sb_drv_p01 = create_sandbox(exp_cfg_p01, tmp_path / "wd_p01")
    assert not (cwd_p01 / "auto").exists(), "create_sandbox polluted CWD with ./auto"
    expected_q = drive_my.resolve() / "autoresearch" / "colab_queue"
    assert sb_drv_p01.drive_root == expected_q
    assert (expected_q / "colab_worker.py").is_file()
    assert (expected_q / "colab_worker.ipynb").is_file()

    # --- P0-8 (colab_sandbox): ~ path not email hint; unmounted email does not pollute CWD ---
    assert cs_mod._is_email_hint("~/Library/CloudStorage/GoogleDrive-user@gmail.com/My Drive/new_q") is False
    assert cs_mod._is_email_hint("user@example.com") is True
    sb_unmounted = cs_mod.ColabDriveSandbox(
        ColabDriveConfig(drive_root="missing@nowhere.example", poll_interval_sec=1, timeout_sec=10),
        tmp_path / "wd_unm",
    )
    assert sb_unmounted.drive_root == (tmp_path / "wd_unm" / "_unconfigured_colab_drive").resolve()
    assert not (cwd_p01 / "missing@nowhere.example").exists()

    # --- P0-2: colab exec pip failure caught even when CLI exits 0 or drops exit marker ---
    proj = tmp_path / "proj_p02"
    proj.mkdir()
    (proj / "main.py").write_text("print('proxy_score: 0.5')\n", encoding="utf-8")
    fake_p02 = tmp_path / "fake_p02.py"
    fake_p02.write_text(
        """
import pathlib, sys
args = sys.argv[1:]
sub = next((a for a in args if a in ("sessions", "new", "exec", "stop", "upload")), "")
if sub == "exec":
    f_idx = args.index("-f") + 1
    code = pathlib.Path(args[f_idx]).read_text(encoding="utf-8")
    if "__RC_PKG_EXIT__" in code:
        sys.stdout.write("Collecting missing\\n__RC_PKG_EXIT__:1\\n")
        sys.stderr.write("ERROR: No matching distribution\\n")
        sys.exit(0)  # simulate CLI returning 0 despite pip rc=1!
sys.exit(0)
""",
        encoding="utf-8",
    )
    bin_p02 = tmp_path / "colab_p02"
    bin_p02.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_p02}" "$@"\n', encoding="utf-8")
    bin_p02.chmod(0o755)
    sb_p02 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(bin_p02),
            session_name="rc-p02",
            gpu="L4",
            gpu_fallbacks=(),
            packages=("no-such-pkg",),
            keep_alive=False,
            auto_proxy=False,
        ),
        tmp_path / "w_p02",
    )
    try:
        r_p02 = sb_p02.run_project(proj, entry_point="main.py", timeout_sec=10)
        assert r_p02.returncode == -1
        assert "Colab package install failed" in r_p02.stderr
        assert sb_p02._session_setup_done is False
    finally:
        sb_p02.close()

    # --- P0-3: no false kill on rc-a4041234; real stdout "Upload failed: File or directory not found" verified via sessions ---
    assert ccs_mod._is_session_lost_upload("rc-a4041234", "colab upload timed out on rc-a4041234") is False
    assert ccs_mod._is_session_lost_upload("rc-a4041234", "[colab] 404 client error: not found") is True
    diag_comb = ccs_mod._combine_colab_diag(
        "[colab] Upload failed: File or directory not found: /content/x.tar.gz\n",
        "DeprecationWarning: noisy stderr\n",
    )
    assert "Upload failed: File or directory not found" in diag_comb
    sb_p03 = ColabCliSandbox(
        ColabCliConfig(colab_binary=str(bin_p02), session_name="rc-alive", auto_proxy=False),
        tmp_path / "w_p03",
    )
    try:
        monkeypatch.setattr(sb_p03, "_list_session_entries", lambda **_kw: [])
        assert sb_p03._confirm_upload_session_lost(
            "rc-alive", "[colab] upload failed: file or directory not found: /content/a"
        ) is True
        monkeypatch.setattr(sb_p03, "_list_session_entries", lambda **_kw: [("rc-alive", "m-s-1", "L4")])
        assert sb_p03._confirm_upload_session_lost(
            "rc-alive", "[colab] upload failed: file or directory not found: /content/a"
        ) is False
    finally:
        sb_p03.close()

    # --- P0-4: weakref.finalize stops owned VM on GC without .close() ---
    stop_log = tmp_path / "gc_stops.txt"
    fake_gc = tmp_path / "fake_gc.py"
    fake_gc.write_text(
        f"""
import pathlib, sys
args = sys.argv[1:]
if "stop" in args:
    with pathlib.Path({str(stop_log)!r}).open("a", encoding="utf-8") as fh:
        fh.write(" ".join(args) + "\\n")
sys.exit(0)
""",
        encoding="utf-8",
    )
    bin_gc = tmp_path / "colab_gc"
    bin_gc.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_gc}" "$@"\n', encoding="utf-8")
    bin_gc.chmod(0o755)
    sb_gc = ColabCliSandbox(
        ColabCliConfig(colab_binary=str(bin_gc), keep_alive=False, auto_proxy=False),
        tmp_path / "w_gc",
    )
    sb_gc._active_session = "rc-gc-leak"
    sb_gc._owns_session = True
    del sb_gc
    gc.collect()
    assert stop_log.is_file() and "rc-gc-leak" in stop_log.read_text(encoding="utf-8")

    # --- P0-6 & P0-7 & P1-12: Worker _run_subproc kills grandchild holding pipes & preserves UTF-8/stderr ---
    w_src = cs_mod.ColabDriveSandbox._render_worker_source("/content/drive/MyDrive/q")
    ns_sub: dict[str, object] = {}
    fn_idx = w_src.index("def _run_subproc(")
    fn_end = w_src.index("_CONFIGURED_DRIVE_ROOT")
    exec(
        "import os, signal, subprocess, threading\n" + w_src[fn_idx:fn_end],
        ns_sub,
    )
    run_subproc = ns_sub["_run_subproc"]
    t_sub0 = time.monotonic()
    rc_s, out_s, err_s, to_s = run_subproc(  # type: ignore[operator]
        [
            sys.executable,
            "-c",
            "import subprocess, sys, time; "
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            "sys.stderr.buffer.write(b'partial_err\\xff\\xfe\\n'); sys.stderr.flush(); "
            "time.sleep(30)",
        ],
        cwd=str(tmp_path),
        env=dict(os.environ),
        timeout=0.5,
    )
    elapsed_sub = time.monotonic() - t_sub0
    assert to_s is True and rc_s == -1
    assert elapsed_sub < 8.0, f"Grandchild hung _run_subproc for {elapsed_sub:.1f}s"
    assert "partial_err" in err_s and "\ufffd" in err_s

    # Host _collect_result recovers from transient UnicodeDecodeError on FUSE result.json
    done_utf = tmp_path / "done_utf"
    done_utf.mkdir()
    res_fp = done_utf / "result.json"
    res_fp.write_bytes(b"\xff\xfeinvalid_utf8")
    sb_utf = cs_mod.ColabDriveSandbox(
        ColabDriveConfig(drive_root=str(tmp_path / "drv_utf"), poll_interval_sec=1, timeout_sec=300),
        tmp_path / "wd_utf",
    )
    orig_sleep_u = cs_mod.time.sleep
    ticks = {"n": 0}

    def _fix_utf_on_retry(_sec: float) -> None:
        ticks["n"] += 1
        if ticks["n"] == 1:
            res_fp.write_text(json.dumps({"returncode": 0, "stdout": "ok", "stderr": ""}), encoding="utf-8")
            (done_utf / "_DONE_READY").write_text("1\n", encoding="utf-8")

    monkeypatch.setattr(cs_mod.time, "sleep", _fix_utf_on_retry)
    try:
        coll = sb_utf._collect_result(done_utf, 0.5)
    finally:
        monkeypatch.setattr(cs_mod.time, "sleep", orig_sleep_u)
    assert coll.returncode == 0 and coll.stdout == "ok"

    # --- P1-2: HTTP 502/503/504 triggers reconciliation ---
    assert any(tok in "backend returned http 503 while allocating" for tok in ccs_mod._NEW_RECONCILE_TOKENS)

    # --- P1-3: config.py null/scalar YAML parsing ---
    cfg_yaml = tmp_path / "rc_nulls.yaml"
    cfg_yaml.write_text(
        """
project: {name: test, mode: docs-first}
research: {topic: test}
runtime: {timezone: UTC}
notifications: {channel: none}
knowledge_base: {root: ./kb}
llm: {provider: acp, acp: {agent: agy}}
experiment:
  mode: colab_cli
  colab_cli:
    gpu: null
    gpu_fallbacks: null
    packages: "torch numpy"
  colab_drive:
    drive_root: null
    setup_script: null
    env_vars:
      CUDA_VISIBLE_DEVICES: ""
""",
        encoding="utf-8",
    )
    rc_parsed = RCConfig.load(cfg_yaml, project_root=tmp_path, check_paths=False)
    assert rc_parsed.experiment.colab_cli.gpu == ""
    assert rc_parsed.experiment.colab_cli.gpu_fallbacks == ()
    assert rc_parsed.experiment.colab_cli.packages == ("torch", "numpy")
    assert rc_parsed.experiment.colab_drive.drive_root == ""
    assert ("CUDA_VISIBLE_DEVICES", "") in rc_parsed.experiment.colab_drive.env_vars

    cfg_yaml_scalar = tmp_path / "rc_scalar.yaml"
    cfg_yaml_scalar.write_text(
        cfg_yaml.read_text(encoding="utf-8").replace("gpu_fallbacks: null", 'gpu_fallbacks: "L4"'),
        encoding="utf-8",
    )
    rc_scalar = RCConfig.load(cfg_yaml_scalar, project_root=tmp_path, check_paths=False)
    assert rc_scalar.experiment.colab_cli.gpu_fallbacks == ("L4",)

    # --- P1-4: ssh_sandbox preserves empty env var and overrides gpu_ids ---
    sb_ssh = SshRemoteSandbox(
        SshRemoteConfig(host="dummy", gpu_ids=(0, 1)),
        tmp_path / "w_ssh",
    )
    cmd_empty_cuda = sb_ssh._build_bare_exec_cmd(
        "/tmp/r", entry_point="main.py", env_overrides={"CUDA_VISIBLE_DEVICES": ""}
    )
    assert "CUDA_VISIBLE_DEVICES=''" in cmd_empty_cuda
    assert "CUDA_VISIBLE_DEVICES=0,1" not in cmd_empty_cuda

    # --- P1-5: TimeoutExpired bytes decoding & check_colab_available state_file ---
    assert ccs_mod._decode_timeout_stream(b"hello\xff") == "hello\ufffd"
    sf_probe = tmp_path / "probe_state.json"
    args_log = tmp_path / "avail_args.txt"
    fake_avail = tmp_path / "fake_avail.py"
    fake_avail.write_text(
        f'import pathlib, sys; pathlib.Path({str(args_log)!r}).write_text(" ".join(sys.argv[1:]), encoding="utf-8"); print("0 active")\n',
        encoding="utf-8",
    )
    bin_avail = tmp_path / "colab_avail"
    bin_avail.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_avail}" "$@"\n', encoding="utf-8")
    bin_avail.chmod(0o755)
    ok_av, _ = ColabCliSandbox.check_colab_available(
        ColabCliConfig(colab_binary=str(bin_avail), state_file=str(sf_probe), auto_proxy=False)
    )
    assert ok_av is True
    assert f"--config {sf_probe.resolve()}" in args_log.read_text(encoding="utf-8")

    # --- P1-13: query_whoami does not cache transient failures ---
    ccs_mod._WHOAMI_CACHE.clear()
    who_flag = tmp_path / "who_ok.flag"
    fake_who = tmp_path / "fake_who.py"
    fake_who.write_text(
        f"""
import pathlib, sys
if not pathlib.Path({str(who_flag)!r}).exists():
    sys.stderr.write("transient network failure\\n")
    sys.exit(1)
print("Email: recovered@example.com")
""",
        encoding="utf-8",
    )
    bin_who = tmp_path / "colab_who"
    bin_who.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_who}" "$@"\n', encoding="utf-8")
    bin_who.chmod(0o755)
    w_cfg = ColabCliConfig(colab_binary=str(bin_who), auto_proxy=False)
    assert ColabCliSandbox.query_whoami(w_cfg, use_cache=True)["ok"] is False
    who_flag.write_text("1", encoding="utf-8")
    w_ok = ColabCliSandbox.query_whoami(w_cfg, use_cache=True)
    assert w_ok["ok"] is True and w_ok["email"] == "recovered@example.com"

    # --- P1-16: acp_client custom args hardening (incl. Go single-dash/=/underscore variants) + agy/acpx guard ---
    enforced = ACPClient._enforce_agy_isolation_args(
        [
            "acp",
            "--stdio",
            "--dangerously-skip-permissions",
            "--dangerously-skip-permissions=true",
            "-dangerously-skip-permissions",
            "--dangerously_skip_permissions",
            "--approve-all",
            "--no-sandbox",
            "-sandbox=false",
            "--sandbox",
            "false",
            "--include-default-customizations=true",
        ],
        iso_gemini="/tmp/iso_g",
    )
    assert all("dangerously" not in tok and "approve-all" not in tok and "no-sandbox" not in tok for tok in enforced)
    assert "-sandbox=false" not in enforced and "false" not in enforced
    assert enforced.count("--sandbox") == 1
    assert "--include-default-customizations=false" in enforced
    assert "--gemini-dir" in enforced and "/tmp/iso_g" in enforced

    acpx_agy = ACPClient(ACPConfig(agent="agy", transport="acpx", cwd=str(tmp_path)))
    ok_acpx, msg_acpx = acpx_agy.preflight()
    assert ok_acpx is False and "cannot use transport='acpx'" in msg_acpx
    with pytest.raises(RuntimeError, match="cannot use transport='acpx'"):
        acpx_agy._ensure_session()

    # --- Review round fixes: IOPub pipe capture, word-boundary HTTP status codes, default store reconcile, ssh/colab null YAML ---
    import io

    # 1. _build_inline_subproc_source forwards child stdout/stderr into redirected sys.stdout/sys.stderr (Jupyter IOPub)
    inline_src = ColabCliSandbox._build_inline_subproc_source(
        "['bash', '-lc', 'echo IOPUB_OUT_OK; echo IOPUB_ERR_BOOM >&2; exit 2']",
        exit_marker="__RC_SETUP_EXIT__",
        remote_timeout_sec=30,
    )
    out_buf, err_buf = io.StringIO(), io.StringIO()
    orig_out, orig_err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = out_buf, err_buf
    try:
        with pytest.raises(SystemExit) as sys_ex:
            exec(compile(inline_src, "<inline_subproc>", "exec"), {})
        assert sys_ex.value.code == 2
    finally:
        sys.stdout, sys.stderr = orig_out, orig_err
    assert "IOPUB_OUT_OK" in out_buf.getvalue()
    assert "__RC_SETUP_EXIT__:2" in out_buf.getvalue()
    assert "IOPUB_ERR_BOOM" in err_buf.getvalue()

    # 2. Word-boundary status matching avoids false positives on hex session IDs (rc-400dead1, rc-503a1b2c, rc-42900001)
    assert ccs_mod._is_capacity_error("not authenticated for session 'rc-400dead1'") is False
    assert ccs_mod._is_capacity_error("400 client error: bad request") is True
    assert ccs_mod._is_high_mem_retry_error("auth failed on rc-502beef1") is False
    assert ccs_mod._is_high_mem_retry_error("backend returned http 502 while allocating") is True
    assert ccs_mod._is_transient_upload_error("permission denied on rc-42900001") is False
    assert ccs_mod._is_transient_upload_error("http error 429: too many requests") is True
    assert ccs_mod._is_new_reconcile_error("invalid token for rc-503a1b2c") is False
    assert ccs_mod._is_new_reconcile_error("backend returned http 503 while allocating") is True

    # 3. _state_file_has_session(None, ...) checks default ~/.config/colab-cli/sessions.json
    default_store = fake_home / ".config" / "colab-cli" / "sessions.json"
    default_store.parent.mkdir(parents=True, exist_ok=True)
    default_store.write_text(json.dumps({"rc-def-store": {"endpoint": "ep-1"}}), encoding="utf-8")
    assert ccs_mod._state_file_has_session(None, "rc-def-store") is True
    assert ccs_mod._state_file_has_session(None, "rc-absent") is False

    # 4. config.py handles ssh_remote.gpu_ids: null and null env_vars across ssh_remote & colab_cli
    cfg_yaml_ssh = tmp_path / "rc_ssh_nulls.yaml"
    cfg_yaml_ssh.write_text(
        """
project: {name: test, mode: docs-first}
research: {topic: test}
runtime: {timezone: UTC}
notifications: {channel: none}
knowledge_base: {root: ./kb}
llm: {provider: acp, acp: {agent: agy}}
experiment:
  mode: ssh_remote
  ssh_remote:
    host: dummy
    gpu_ids: null
    env_vars:
      CUDA_VISIBLE_DEVICES: null
  colab_cli:
    env_vars:
      CUDA_VISIBLE_DEVICES: null
""",
        encoding="utf-8",
    )
    rc_ssh_null = RCConfig.load(cfg_yaml_ssh, project_root=tmp_path, check_paths=False)
    assert rc_ssh_null.experiment.ssh_remote.gpu_ids == ()
    assert ("CUDA_VISIBLE_DEVICES", "") in rc_ssh_null.experiment.ssh_remote.env_vars
    assert ("CUDA_VISIBLE_DEVICES", "") in rc_ssh_null.experiment.colab_cli.env_vars

    # 5. ssh_sandbox bare mode keeps gpu_ids when override value is None; docker mode includes cfg.env_vars
    sb_ssh_cfg = SshRemoteSandbox(
        SshRemoteConfig(
            host="dummy",
            gpu_ids=(1,),
            env_vars=(("XLA_PYTHON_CLIENT_PREALLOCATE", "false"),),
        ),
        tmp_path / "w_ssh2",
    )
    cmd_none_override = sb_ssh_cfg._build_bare_exec_cmd(
        "/tmp/r", entry_point="main.py", env_overrides={"CUDA_VISIBLE_DEVICES": None}  # type: ignore[dict-item]
    )
    assert "CUDA_VISIBLE_DEVICES=1" in cmd_none_override
    cmd_docker_env = sb_ssh_cfg._build_docker_exec_cmd("/tmp/r", entry_point="main.py")
    assert "XLA_PYTHON_CLIENT_PREALLOCATE=false" in cmd_docker_env


def test_p1_2_3_4_5_7_9_13_colab_acp_and_ssh_regressions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Regressions for P1-2, P1-3, P1-4, P1-5, P1-7, P1-9, and P1-13."""
    import logging
    import os
    import re
    import subprocess

    from researchclaw.config import ColabCliConfig, SshRemoteConfig
    from researchclaw.experiment.colab_cli_sandbox import (
        ColabCliSandbox,
        _build_remote_runner_source,
        _combine_colab_diag,
        _decode_timeout_stream,
        _finalize_colab_cli_state,
        _redact_colab_secrets,
    )
    from researchclaw.experiment.colab_sandbox import (
        COLAB_WORKER_TEMPLATE,
        _discover_drive_mounts,
    )
    from researchclaw.experiment.ssh_sandbox import SshRemoteSandbox, _SshResult
    from researchclaw.llm.acp_client import ACPClient, ACPConfig

    # ------------------------------------------------------------------
    # P1-2: Secret redaction across diag, timeout streams, logs, results
    # ------------------------------------------------------------------
    tok1 = "eyJhbGciOiJSUzI1NiJ9.SUPER_SECRET_PROXY_TOKEN_999"
    tok2 = "ya29.SUPER_SECRET_ACCESS_TOKEN_888"
    tok3 = "QUERY_TOKEN_SECRET_777"
    raw_err = (
        f"401 Client Error for url: https://rt.colab.googleusercontent.com/api/contents/x"
        f"?authuser=0&colab-runtime-proxy-token={tok1}&access_token={tok2}&token={tok3}"
    )
    redacted = _redact_colab_secrets(raw_err)
    assert tok1 not in redacted and tok2 not in redacted and tok3 not in redacted
    assert "colab-runtime-proxy-token=[REDACTED]" in redacted
    assert "access_token=[REDACTED]" in redacted
    assert "&token=[REDACTED]" in redacted
    assert tok1 not in _combine_colab_diag(raw_err, "", max_chars=200)
    assert tok1 not in _decode_timeout_stream(raw_err.encode("utf-8"))
    # Quoted / JSON / Python-dict repr token formats must also be redacted
    for quoted_raw in (
        f'{{"access_token": "{tok2}"}}',
        f"{{'X-Colab-Runtime-Proxy-Token': '{tok1}'}}",
        f'colab-runtime-proxy-token="{tok1}"',
        f"access_token='{tok2}'",
    ):
        q_red = _redact_colab_secrets(quoted_raw)
        assert tok1 not in q_red and tok2 not in q_red, f"Quoted secret leaked: {q_red!r}"
        assert "[REDACTED]" in q_red

    # End-to-end upload failure & exec failure & stop failure MUST not leak token in result or logs
    secret_bin = tmp_path / "secret_colab"
    secret_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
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
        "if sub == 'sessions': sys.exit(0)\n"
        "if sub == 'new':\n"
        "    if cfg: pathlib.Path(cfg).write_text(json.dumps({sess: {'name': sess, 'endpoint': 'm-s-sec01'}}))\n"
        "    sys.exit(0)\n"
        "if sub == 'upload':\n"
        f"    sys.stdout.write('[colab] Upload failed: {raw_err}\\n')\n"
        "    sys.exit(1)\n"
        "if sub == 'stop':\n"
        f"    sys.stderr.write('stop err: {raw_err}\\n')\n"
        "    sys.exit(1)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    secret_bin.chmod(0o755)
    caplog.set_level(logging.WARNING)
    caplog.clear()
    sb_sec = ColabCliSandbox(
        ColabCliConfig(colab_binary=str(secret_bin), auto_proxy=False, keep_alive=False),
        tmp_path / "sec_work",
    )
    res_sec = sb_sec.run("print('hi')", timeout_sec=10)
    sb_sec.close()
    assert res_sec.returncode == -1
    assert tok1 not in res_sec.stderr and tok2 not in res_sec.stderr and tok3 not in res_sec.stderr
    assert tok1 not in res_sec.stdout and tok2 not in res_sec.stdout and tok3 not in res_sec.stdout
    for rec in caplog.records:
        msg = rec.getMessage()
        assert tok1 not in msg and tok2 not in msg and tok3 not in msg

    # ------------------------------------------------------------------
    # P1-3: Pruned friendly name after 401/404 falls back to endpoint stop
    # ------------------------------------------------------------------
    server_state_path = tmp_path / "p1_3_server.json"
    server_state_path.write_text(
        json.dumps({"live": [], "stop_calls": [], "seq": 0}), encoding="utf-8"
    )
    prune_bin = tmp_path / "prune_colab"
    prune_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"SRV = pathlib.Path({str(server_state_path)!r})\n"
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
        "        nm = by_ep.get(ep, '?')\n"
        "        print(f'[{nm}] {ep} | Hardware: A100 | Shape: STANDARD | Variant: GPU')\n"
        "    sys.exit(0)\n"
        "if sub == 'new':\n"
        "    srv['seq'] = srv.get('seq', 0) + 1\n"
        "    ep = f\"m-s-live-{srv['seq']}\"\n"
        "    srv['live'].append(ep)\n"
        "    SRV.write_text(json.dumps(srv))\n"
        "    store[sess] = {'name': sess, 'endpoint': ep, 'token': 'tok', 'url': 'https://rt.example'}\n"
        "    if cfg: pathlib.Path(cfg).write_text(json.dumps(store))\n"
        "    print('[colab] Session READY.')\n"
        "    sys.exit(0)\n"
        "if sub == 'upload':\n"
        "    sys.exit(0)\n"
        "if sub == 'exec':\n"
        "    # Exact google-colab-cli 0.8.1 behavior: 401/404 prunes local sessions.json\n"
        "    # while leaving the backend VM assignment alive!\n"
        "    store.pop(sess, None)\n"
        "    if cfg: pathlib.Path(cfg).write_text(json.dumps(store))\n"
        "    print(f\"[colab] Session '{sess}' appears to be lost (404/401). Cleaning up.\")\n"
        "    sys.exit(1)\n"
        "if sub == 'stop':\n"
        "    srv['stop_calls'].append(sess)\n"
        "    if sess in store:\n"
        "        ep = store[sess]['endpoint']\n"
        "        if ep in srv['live']: srv['live'].remove(ep)\n"
        "        store.pop(sess, None)\n"
        "        if cfg: pathlib.Path(cfg).write_text(json.dumps(store))\n"
        "        SRV.write_text(json.dumps(srv))\n"
        "        print('[colab] Session terminated.')\n"
        "        sys.exit(0)\n"
        "    if sess in srv['live']:\n"
        "        srv['live'].remove(sess)\n"
        "        SRV.write_text(json.dumps(srv))\n"
        "        print('[colab] Session terminated.')\n"
        "        sys.exit(0)\n"
        "    SRV.write_text(json.dumps(srv))\n"
        "    sys.stderr.write(f\"[colab] Session '{sess}' not found.\\n\")\n"
        "    sys.exit(1)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    prune_bin.chmod(0o755)
    sb_prune = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(prune_bin),
            auto_proxy=False,
            keep_alive=False,
            reuse_session=True,
        ),
        tmp_path / "prune_work",
    )
    res_prune = sb_prune.run("print('x')", timeout_sec=10)
    sb_prune.close()
    assert res_prune.returncode == -1
    srv_after = json.loads(server_state_path.read_text(encoding="utf-8"))
    # Both provisioned VMs (attempt 0 and attempt 1) had their friendly names pruned by 0.8.1
    # AND were stopped via their backend endpoints!
    assert srv_after["live"] == [], f"Leaked live VMs after 0.8.1 prune: {srv_after}"
    assert "m-s-live-1" in srv_after["stop_calls"]
    assert "m-s-live-2" in srv_after["stop_calls"]

    # Also test stop_named_session and _finalize_colab_cli_state endpoint fallback directly
    server_state_path.write_text(
        json.dumps({"live": ["m-s-direct-9", "m-s-final-8"], "stop_calls": []}),
        encoding="utf-8",
    )
    cfg_direct = ColabCliConfig(
        colab_binary=str(prune_bin),
        auto_proxy=False,
        state_file=str(tmp_path / "empty_direct.json"),
    )
    assert ColabCliSandbox.stop_named_session(
        cfg_direct, "pruned-friendly", fallback_endpoint="m-s-direct-9"
    ) is True
    # Already-absent endpoint returns True too
    assert ColabCliSandbox.stop_named_session(
        cfg_direct, "pruned-friendly", fallback_endpoint="m-s-absent-7"
    ) is True
    sb_fin = ColabCliSandbox(
        ColabCliConfig(colab_binary=str(prune_bin), auto_proxy=False, keep_alive=False),
        tmp_path / "fin_work",
    )
    sb_fin._pending_stop_sessions.append("pruned-fin")
    sb_fin._session_endpoints["pruned-fin"] = "m-s-final-8"
    _finalize_colab_cli_state(sb_fin._cleanup_state)
    srv_fin = json.loads(server_state_path.read_text(encoding="utf-8"))
    assert srv_fin["live"] == []
    assert "m-s-direct-9" in srv_fin["stop_calls"]
    assert "m-s-final-8" in srv_fin["stop_calls"]

    # ------------------------------------------------------------------
    # P1-4: KeyboardInterrupt during `colab new` records pending stop &
    #       preserves ephemeral sessions.json until stop succeeds
    # ------------------------------------------------------------------
    sb_ki = ColabCliSandbox(
        ColabCliConfig(colab_binary=str(prune_bin), auto_proxy=False, keep_alive=False),
        tmp_path / "ki_work",
    )
    assert sb_ki._state_file is not None
    ki_sf = sb_ki._state_file

    def _ki_run_colab(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if sub_args[0] == "sessions":
            return subprocess.CompletedProcess(sub_args, 0, "", "")
        if sub_args[0] == "new":
            s_nm = sub_args[sub_args.index("-s") + 1]
            ki_sf.write_text(
                json.dumps({s_nm: {"name": s_nm, "endpoint": "m-s-ki-77"}}),
                encoding="utf-8",
            )
            raise KeyboardInterrupt("simulated Ctrl-C right after colab new wrote state")
        return subprocess.CompletedProcess(sub_args, 1, "", "503 Service Unavailable")

    monkeypatch.setattr(sb_ki, "_run_colab", _ki_run_colab)
    with pytest.raises(KeyboardInterrupt):
        sb_ki._ensure_session()
    assert len(sb_ki._pending_stop_sessions) == 1
    ki_sess = sb_ki._pending_stop_sessions[0]
    assert sb_ki._session_endpoints.get(ki_sess) == "m-s-ki-77"
    # If stop fails during close(), ephemeral sessions.json MUST be preserved!
    sb_ki.close()
    assert ki_sf.is_file(), "Ephemeral sessions.json must survive failed stop after KeyboardInterrupt"
    # Now allow stop to succeed -> VM stopped and ephemeral state file removed cleanly
    monkeypatch.setattr(
        sb_ki,
        "_run_colab",
        lambda sub_args, **_kw: subprocess.CompletedProcess(sub_args, 0, "", ""),
    )
    sb_ki.close()
    assert sb_ki._pending_stop_sessions == []
    assert not ki_sf.exists()

    # KeyboardInterrupt during colab new MUST NOT override _reconcile_timed_out_allocation's
    # refusal to stop a pre-existing endpoint in an ephemeral store
    sb_ki_refuse = ColabCliSandbox(
        ColabCliConfig(colab_binary=str(prune_bin), auto_proxy=False, keep_alive=False),
        tmp_path / "ki_refuse_work",
    )
    monkeypatch.setattr(sb_ki_refuse, "_list_session_entries", lambda **_kw: [])
    monkeypatch.setattr(
        sb_ki_refuse,
        "_reconcile_timed_out_allocation",
        lambda *_a, **_kw: False,
    )
    monkeypatch.setattr(
        sb_ki_refuse,
        "_run_colab",
        lambda *_a, **_kw: (_ for _ in ()).throw(KeyboardInterrupt("ctrl-c")),
    )
    with pytest.raises(KeyboardInterrupt):
        sb_ki_refuse._ensure_session()
    assert sb_ki_refuse._pending_stop_sessions == []

    # ------------------------------------------------------------------
    # P1-5: Missing upload paths containing "expired"/"pruned" MUST NOT
    #       kill a healthy owned VM
    # ------------------------------------------------------------------
    sb_up = ColabCliSandbox(
        ColabCliConfig(colab_binary=str(prune_bin), auto_proxy=False, keep_alive=False),
        tmp_path / "up_work",
    )
    monkeypatch.setattr(
        sb_up,
        "_list_session_entries",
        lambda **_kw: [("rc-healthy", "m-s-ok1", "A100")],
    )
    assert (
        sb_up._confirm_upload_session_lost(
            "rc-healthy",
            "[colab] upload failed: file or directory not found: /content/pruned_expired/session expired.bin",
        )
        is False
    )
    assert (
        sb_up._confirm_upload_session_lost(
            "rc-healthy",
            "[colab] local file '/tmp/pruned_expired_weights.pt' not found.",
        )
        is False
    )
    assert (
        sb_up._confirm_upload_session_lost(
            "rc-healthy",
            "[colab] upload failed: runtime expired on backend",
        )
        is True
    )
    assert (
        sb_up._confirm_upload_session_lost(
            "rc-healthy",
            "[colab] upload failed: session pruned by controller",
        )
        is True
    )

    # ------------------------------------------------------------------
    # P1-7: Email hint exact matching in colab_sandbox._discover_drive_mounts
    # ------------------------------------------------------------------
    d_home = tmp_path / "drive_home"
    joann = d_home / "Library" / "CloudStorage" / "GoogleDrive-joann@example.org" / "My Drive"
    ann = d_home / "Library" / "CloudStorage" / "GoogleDrive-ann@example.org" / "My Drive"
    joann.mkdir(parents=True)
    # Only joann exists: strict ann@example.org MUST NOT misroute to joann!
    assert (
        _discover_drive_mounts(home=d_home, account_hint="ann@example.org", strict_hint=True)
        == []
    )
    assert (
        _discover_drive_mounts(home=d_home, account_hint="ann@", strict_hint=True)
        == []
    )
    ann.mkdir(parents=True)
    found_ann = _discover_drive_mounts(
        home=d_home, account_hint="ann@example.org", strict_hint=True
    )
    assert found_ann == [ann]
    # Non-email partial hint still matches substring
    found_partial = _discover_drive_mounts(
        home=d_home, account_hint="example.org", strict_hint=True
    )
    assert set(found_partial) == {ann, joann}

    # ------------------------------------------------------------------
    # P1-9: ACPClient relative binary, symlink -> agy detection, and
    #       process-group teardown without stream.close() deadlock
    # ------------------------------------------------------------------
    real_agy_dir = tmp_path / "real_bin"
    real_agy_dir.mkdir()
    real_agy = real_agy_dir / "agy"
    grandchild_pid_file = tmp_path / "acp_grandchild.pid"
    real_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, os, subprocess, sys\n"
        f"PIDF = {str(grandchild_pid_file)!r}\n"
        "# Spawn grandchild inheriting stdout/stderr pipes to test killpg + non-deadlocking close\n"
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "open(PIDF, 'w').write(str(gc.pid))\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    rid = msg.get('id')\n"
        "    m = msg.get('method')\n"
        "    if m == 'initialize':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'ok': True}}), flush=True)\n"
        "    elif m == 'session/new':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': 's1'}}), flush=True)\n"
        "    elif m == 'session/close':\n"
        "        # Exit leader cleanly while grandchild is STILL alive holding pipes!\n"
        "        sys.exit(0)\n",
        encoding="utf-8",
    )
    real_agy.chmod(0o755)
    rel_dir = tmp_path / "rel_cwd"
    rel_dir.mkdir()
    symlink_bin = rel_dir / "custom_wrapper_link"
    symlink_bin.symlink_to(real_agy)

    monkeypatch.chdir(rel_dir)
    acp_rel = ACPClient(
        ACPConfig(agent="./custom_wrapper_link", cwd=str(rel_dir), transport="auto")
    )
    assert acp_rel._is_agy_agent() is True
    assert acp_rel._is_stdio_mode() is True
    with pytest.raises(RuntimeError, match="cannot use transport='acpx'"):
        acp_rel._guard_acpx_for_agy()
    # Launching relative symlink MUST NOT fail with FileNotFoundError even after cwd switches to iso_cwd
    acp_rel._ensure_stdio_proc()
    assert acp_rel._stdio_agy_home is not None
    assert acp_rel._stdio_agy_cwd is not None
    gc_pid = int(grandchild_pid_file.read_text(encoding="utf-8").strip())
    t_close0 = time.monotonic()
    acp_rel.close()
    assert time.monotonic() - t_close0 < 8.0, "ACPClient.close() deadlocked on stream.close()"
    # Verify grandchild was killed by killpg(SIGKILL)
    dead = False
    for _ in range(30):
        try:
            os.kill(gc_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            dead = True
            break
    assert dead, f"ACPClient.close() leaked grandchild PID {gc_pid}"

    # ------------------------------------------------------------------
    # P1-13: ssh_sandbox RC_SSH_RUN_TAG + single-call unconditional sweep,
    #        and unconditional killpg(SIGKILL) in Colab runners
    # ------------------------------------------------------------------
    ssh_cmds: list[str] = []
    sb_ssh_p13 = SshRemoteSandbox(
        SshRemoteConfig(host="fake-host", user="u", isolate_network=False),
        tmp_path / "ssh_p13",
    )
    monkeypatch.setattr(sb_ssh_p13, "_scp_upload", lambda *_a, **_kw: True)

    def _rec_ssh(command: str, *, timeout_sec: int | None = None) -> _SshResult:
        ssh_cmds.append(command)
        return _SshResult(0, "primary_metric: 0.77\n", "", timed_out=False)

    monkeypatch.setattr(sb_ssh_p13, "_ssh_run", _rec_ssh)
    res_ssh_p13 = sb_ssh_p13.run("print('ok')", timeout_sec=30)
    assert res_ssh_p13.returncode == 0
    # Exactly 3 SSH calls: mkdir, exec, single combined sweep+rm (zero extra round-trips!)
    assert len(ssh_cmds) == 3, f"Expected 3 SSH calls, got {len(ssh_cmds)}: {ssh_cmds}"
    exec_cmd, cleanup_cmd = ssh_cmds[1], ssh_cmds[2]
    m_tag = re.search(r"RC_SSH_RUN_TAG=(rc-[0-9a-f]+)", exec_cmd)
    assert m_tag is not None, f"Missing RC_SSH_RUN_TAG in exec_cmd: {exec_cmd}"
    run_tag = m_tag.group(1)
    assert "/proc/[0-9]*" in cleanup_cmd
    assert "$d/cwd" in cleanup_cmd
    assert "$d/environ" in cleanup_cmd
    assert f"RC_SSH_RUN_TAG={run_tag}" in cleanup_cmd
    assert "export RC_SSH_RUN_TAG" not in cleanup_cmd
    assert "rm -rf" in cleanup_cmd
    assert cleanup_cmd.index("kill -KILL") < cleanup_cmd.index("rm -rf")
    assert 'kill -TERM "$@"' in cleanup_cmd and 'kill -KILL "$@"' in cleanup_cmd

    # Verify KeyboardInterrupt during remote execution STILL runs cleanup_cmd
    ssh_ki_cmds: list[str] = []
    sb_ssh_ki = SshRemoteSandbox(
        SshRemoteConfig(host="fake-host", user="u", isolate_network=False),
        tmp_path / "ssh_ki",
    )
    monkeypatch.setattr(sb_ssh_ki, "_scp_upload", lambda *_a, **_kw: True)

    def _ki_ssh(command: str, *, timeout_sec: int | None = None) -> _SshResult:
        ssh_ki_cmds.append(command)
        if len(ssh_ki_cmds) == 2:
            raise KeyboardInterrupt("simulated ctrl-c during remote run")
        return _SshResult(0, "", "", timed_out=False)

    monkeypatch.setattr(sb_ssh_ki, "_ssh_run", _ki_ssh)
    with pytest.raises(KeyboardInterrupt):
        sb_ssh_ki.run("print('ok')", timeout_sec=30)
    assert len(ssh_ki_cmds) == 3 and "rm -rf" in ssh_ki_cmds[2] and "$d/environ" in ssh_ki_cmds[2]

    # Verify _build_inline_subproc_source kills grandchild after clean leader exit & has except BaseException
    gc_inline_pid = tmp_path / "inline_gc.pid"
    inline_src = ColabCliSandbox._build_inline_subproc_source(
        repr(
            [
                sys.executable,
                "-c",
                (
                    "import subprocess, sys\n"
                    f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                    f"open({str(gc_inline_pid)!r}, 'w').write(str(p.pid))\n"
                ),
            ]
        ),
        exit_marker="__RC_TEST_EXIT__",
        remote_timeout_sec=30,
    )
    assert "except BaseException:" in inline_src
    cp_in = subprocess.run(
        [sys.executable, "-c", inline_src],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert cp_in.returncode == 0
    assert "__RC_TEST_EXIT__:0" in cp_in.stdout
    in_pid = int(gc_inline_pid.read_text(encoding="utf-8").strip())
    in_dead = False
    for _ in range(30):
        try:
            os.kill(in_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            in_dead = True
            break
    assert in_dead, f"Inline runner leaked grandchild PID {in_pid}"

    # Verify _build_remote_runner_source and COLAB_WORKER_TEMPLATE._run_subproc unconditionally killpg(SIGKILL)
    rem_src = _build_remote_runner_source(
        bundle_remote_path="/tmp/b.tar.gz",
        remote_run_dir="/tmp/r",
        entry_point="main.py",
        args=[],
        env_vars={},
        timeout_sec=30,
    )
    assert "finally:\n        try:\n            os.killpg(proc.pid, signal.SIGKILL)" in rem_src
    assert "finally:\n        try:\n            os.killpg(proc.pid, signal.SIGKILL)" in COLAB_WORKER_TEMPLATE


def test_round2_p1_3_4_5_11_12_colab_ssh_and_acp_regressions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 2 P1 regressions for colab_cli_sandbox, ssh_sandbox, and acp_client."""
    import os
    import pwd
    import re
    import shutil
    import subprocess
    import tempfile
    import time
    from types import SimpleNamespace

    from researchclaw.config import ColabCliConfig, SshRemoteConfig
    from researchclaw.experiment.colab_cli_sandbox import (
        ColabCliSandbox,
        _redact_colab_secrets,
    )
    from researchclaw.experiment.ssh_sandbox import SshRemoteSandbox, _SshResult
    from researchclaw.llm.acp_client import ACPClient, ACPConfig

    # ------------------------------------------------------------------
    # P1-3: except BaseException during `colab new` enforces BOTH
    #       pre_entries is None safety refusal AND endpoint ownership guard
    # ------------------------------------------------------------------
    sf_p3 = tmp_path / "p3_sessions.json"
    sf_p3.write_text(
        json.dumps({"shared-user": {"endpoint": "m-s-existing-user"}}),
        encoding="utf-8",
    )
    sb_p3_none = ColabCliSandbox(
        ColabCliConfig(
            colab_binary="/usr/bin/true",
            gpu="H100",
            gpu_fallbacks=(),
            high_mem=True,
            session_name="shared-user",
            state_file=str(sf_p3),
            keep_alive=True,
            auto_proxy=False,
        ),
        tmp_path / "p3_w1",
    )
    # Attempt 0 (H100 --high-mem) rejects with HTTP 400, advancing to shape_idx=1 where
    # attach_probe_entries is no longer reused and pre_entries is genuinely None.
    sb_p3_none._ephemeral_state_file = False
    monkeypatch.setattr(sb_p3_none, "_probe_existing_sessions_stdout", lambda **_kw: "")
    monkeypatch.setattr(sb_p3_none, "_list_session_entries", lambda **_kw: None)
    p3_calls = {"n": 0}

    def _p3_new_then_ki(*_a: object, **_kw: object) -> subprocess.CompletedProcess[str]:
        p3_calls["n"] += 1
        if p3_calls["n"] == 1:
            return subprocess.CompletedProcess([], 1, "", "HTTP 400 omit --high-mem")
        sf_p3.write_text(
            json.dumps({"shared-user": {"endpoint": "m-s-existing-user"}}),
            encoding="utf-8",
        )
        raise KeyboardInterrupt("sigint during new")

    # Start with empty state file during attempt 0 so attempt 0 doesn't reconcile; then
    # simulate shared-user existing in state file on attempt 1 with pre_entries=None.
    sf_p3.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(sb_p3_none, "_run_colab", _p3_new_then_ki)
    with pytest.raises(KeyboardInterrupt):
        sb_p3_none._ensure_session()
    assert p3_calls["n"] == 2
    assert "shared-user" not in sb_p3_none._pending_stop_sessions
    assert "shared-user" not in sb_p3_none._session_endpoints

    # Case B: pre_entries contains m-s-existing-user (e.g. under [?] or another label),
    # and state file maps fresh sess_name to that same pre-existing endpoint -> MUST NOT stop it!
    sf_p3b = tmp_path / "p3b_sessions.json"
    sb_p3_ep = ColabCliSandbox(
        ColabCliConfig(
            colab_binary="/usr/bin/true",
            session_name="new-sess-p3b",
            state_file=str(sf_p3b),
            keep_alive=False,
            auto_proxy=False,
        ),
        tmp_path / "p3_w2",
    )
    monkeypatch.setattr(
        sb_p3_ep,
        "_probe_existing_sessions_stdout",
        lambda **_kw: "[?] m-s-existing-user | Hardware: A100 | Shape: High-RAM | Variant: GPU\n",
    )
    monkeypatch.setattr(
        sb_p3_ep,
        "_list_session_entries",
        lambda **_kw: [("?", "m-s-existing-user", "A100")],
    )

    def _ki_write_existing(*_a: object, **_kw: object) -> object:
        sf_p3b.write_text(
            json.dumps({"new-sess-p3b": {"endpoint": "m-s-existing-user"}}),
            encoding="utf-8",
        )
        raise KeyboardInterrupt("sigint")

    monkeypatch.setattr(sb_p3_ep, "_run_colab", _ki_write_existing)
    with pytest.raises(KeyboardInterrupt):
        sb_p3_ep._ensure_session()
    assert "new-sess-p3b" not in sb_p3_ep._pending_stop_sessions
    assert "new-sess-p3b" not in sb_p3_ep._session_endpoints

    # Case C: genuinely brand-new endpoint NOT in pre_eps -> DOES record endpoint + pending stop
    sf_p3c = tmp_path / "p3c_sessions.json"
    sb_p3_new = ColabCliSandbox(
        ColabCliConfig(
            colab_binary="/usr/bin/true",
            session_name="new-sess-p3c",
            state_file=str(sf_p3c),
            keep_alive=False,
            auto_proxy=False,
        ),
        tmp_path / "p3_w3",
    )
    monkeypatch.setattr(sb_p3_new, "_probe_existing_sessions_stdout", lambda **_kw: "")
    monkeypatch.setattr(
        sb_p3_new,
        "_list_session_entries",
        lambda **_kw: [("?", "m-s-existing-user", "A100")],
    )

    def _ki_write_fresh(*_a: object, **_kw: object) -> object:
        sf_p3c.write_text(
            json.dumps({"new-sess-p3c": {"endpoint": "m-s-brand-new-99"}}),
            encoding="utf-8",
        )
        raise KeyboardInterrupt("sigint")

    monkeypatch.setattr(sb_p3_new, "_run_colab", _ki_write_fresh)
    with pytest.raises(KeyboardInterrupt):
        sb_p3_new._ensure_session()
    assert "new-sess-p3c" in sb_p3_new._pending_stop_sessions
    assert sb_p3_new._session_endpoints.get("new-sess-p3c") == "m-s-brand-new-99"

    # ------------------------------------------------------------------
    # P1-4: SshRemoteSandbox use_docker=True passes --name & RC_SSH_RUN_TAG
    #       and prepends `docker rm -f <run_id>` to cleanup_cmd
    # ------------------------------------------------------------------
    docker_cmds: list[str] = []
    sb_docker = SshRemoteSandbox(
        SshRemoteConfig(
            host="fake-gpu",
            user="u",
            use_docker=True,
            docker_image="pytorch/pytorch:2.4.0-cuda12.1-cudnn9-runtime",
        ),
        tmp_path / "ssh_docker",
    )
    monkeypatch.setattr(sb_docker, "_scp_upload", lambda *_a, **_kw: True)

    def _rec_docker_ssh(command: str, *, timeout_sec: int | None = None) -> _SshResult:
        docker_cmds.append(command)
        if len(docker_cmds) == 2:
            return _SshResult(-1, "", "SSH timed out", timed_out=True)
        return _SshResult(0, "", "", timed_out=False)

    monkeypatch.setattr(sb_docker, "_ssh_run", _rec_docker_ssh)
    res_docker = sb_docker.run("print('docker')", timeout_sec=10)
    assert res_docker.timed_out is True
    assert len(docker_cmds) == 3
    d_exec, d_cleanup = docker_cmds[1], docker_cmds[2]
    m_name = re.search(r"--name\s+(rc-[0-9a-f]+)", d_exec)
    assert m_name is not None, f"Missing --name <run_id> in docker exec cmd: {d_exec}"
    d_run_id = m_name.group(1)
    assert f"-e RC_SSH_RUN_TAG={d_run_id}" in d_exec
    assert d_cleanup.startswith(f"docker rm -f {d_run_id} >/dev/null 2>&1 || true; ")

    # ------------------------------------------------------------------
    # P1-5: ACPClient tilde executable resolution, preflight/_open_stdio_session
    #       daemon cleanup, and _run_acp_with_heartbeat large-stdin + killpg
    # ------------------------------------------------------------------
    fake_user_home = tmp_path / "tilde_home"
    tilde_bin_dir = fake_user_home / "bin"
    tilde_bin_dir.mkdir(parents=True)
    tilde_agy = tilde_bin_dir / "agy"
    fail_pid_file = tmp_path / "preflight_fail_daemon.pid"
    tilde_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        f"open({str(fail_pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    rid = msg.get('id')\n"
        "    m = msg.get('method')\n"
        "    if m == 'initialize':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'ok': True}}), flush=True)\n"
        "    elif m == 'session/new':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': 's-bad', 'models': {'currentModelId': 'm0'}}}), flush=True)\n"
        "    elif m == 'session/set_model':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'error': {'code': -1, 'message': 'unsupported model'}}), flush=True)\n"
        "        time.sleep(60)\n",
        encoding="utf-8",
    )
    tilde_agy.chmod(0o755)
    non_exec_file = tilde_bin_dir / "not_exec"
    non_exec_file.write_text("#!/bin/sh\n", encoding="utf-8")
    non_exec_file.chmod(0o644)

    with monkeypatch.context() as mp_ctx:
        mp_ctx.setenv("HOME", str(fake_user_home))
        # Directory path must be rejected (even though directories have +x)
        c_dir = ACPClient(ACPConfig(agent=str(tilde_bin_dir), transport="stdio", cwd=str(tmp_path)))
        ok_dir, _ = c_dir.preflight()
        assert ok_dir is False

        # Non-executable file must be rejected
        c_nx = ACPClient(ACPConfig(agent="~/bin/not_exec", transport="stdio", cwd=str(tmp_path)))
        ok_nx, _ = c_nx.preflight()
        assert ok_nx is False

        # Tilde path `~/bin/agy` MUST be accepted by preflight() and cleaned up on failure!
        c_tilde = ACPClient(
            ACPConfig(agent="~/bin/agy", model="bad-model", transport="stdio", cwd=str(tmp_path))
        )
        assert c_tilde._is_agy_agent() is True
        ok_t, msg_t = c_tilde.preflight()
        assert ok_t is False and "unsupported model" in msg_t
        assert c_tilde._stdio_proc is None
        assert c_tilde._stdio_agy_home is None
        assert c_tilde._stdio_agy_cwd is None
        leaked_pid = int(fail_pid_file.read_text(encoding="utf-8").strip())
        daemon_dead = False
        for _ in range(40):
            try:
                os.kill(leaked_pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                daemon_dead = True
                break
        assert daemon_dead, f"preflight() failure leaked stdio daemon PID {leaked_pid}"

        # Direct _open_stdio_session failure on fresh proc MUST call close() and clean up daemon
        fail_pid_file.unlink()
        c_open = ACPClient(
            ACPConfig(agent="~/bin/agy", model="bad-model", transport="stdio", cwd=str(tmp_path))
        )
        with pytest.raises(RuntimeError, match="unsupported model"):
            c_open._open_stdio_session(model="bad-model")
        assert c_open._stdio_proc is None
        assert c_open._stdio_agy_home is None
        leaked_pid2 = int(fail_pid_file.read_text(encoding="utf-8").strip())
        dead2 = False
        for _ in range(40):
            try:
                os.kill(leaked_pid2, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                dead2 = True
                break
        assert dead2, f"_open_stdio_session fresh-proc failure leaked PID {leaked_pid2}"

    # _run_acp_with_heartbeat: large stdin (> 256 KiB) + simultaneous large stdout/stderr must NOT deadlock
    hb_client = ACPClient(ACPConfig(agent="codex", transport="acpx", timeout_sec=10, cwd=str(tmp_path)))
    large_payload = "A" * (300 * 1024)
    echo_script = (
        "import sys\n"
        "sys.stdout.write('O' * (128 * 1024)); sys.stdout.flush()\n"
        "sys.stderr.write('E' * (128 * 1024)); sys.stderr.flush()\n"
        "data = sys.stdin.read()\n"
        "print(f'\\nLEN={len(data)}')\n"
    )
    cp_big = hb_client._run_acp_with_heartbeat(
        [sys.executable, "-c", echo_script],
        input_data=large_payload,
    )
    assert cp_big.returncode == 0
    assert f"LEN={len(large_payload)}" in cp_big.stdout
    assert len(cp_big.stderr) == 128 * 1024

    # _run_acp_with_heartbeat: timeout kills child + grandchild via os.killpg and reaps promptly
    hb_timeout_client = ACPClient(
        ACPConfig(agent="codex", transport="acpx", timeout_sec=1, cwd=str(tmp_path))
    )
    hb_gc_pid_file = tmp_path / "hb_gc.pid"
    spawn_gc_cmd = [
        sys.executable,
        "-c",
        (
            "import subprocess, sys, time\n"
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(hb_gc_pid_file)!r}, 'w').write(str(gc.pid))\n"
            "time.sleep(60)\n"
        ),
    ]
    t_hb0 = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        hb_timeout_client._run_acp_with_heartbeat(spawn_gc_cmd, input_data="x" * 1024)
    assert time.monotonic() - t_hb0 < 6.0
    hb_gc_pid = int(hb_gc_pid_file.read_text(encoding="utf-8").strip())
    gc_dead = False
    for _ in range(40):
        try:
            os.kill(hb_gc_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            gc_dead = True
            break
    assert gc_dead, f"_run_acp_with_heartbeat timeout leaked grandchild PID {hb_gc_pid}"

    # ------------------------------------------------------------------
    # P1-11: Extended secret/proxy redaction, post_entries is None endpoint
    #        capture before _list_session_entries(), and colab exec OSError
    # ------------------------------------------------------------------
    raw_secret_sample = (
        "Authorization: Bearer ya29.secret_bearer_123 "
        "Proxy-Authorization: Basic dXNlcjpwYXNz== "
        '{"refresh_token": "1//0gRefreshSecret", "id_token": "eyJhbGc.id.sig", '
        '"client_secret": "GOCSPX-secret99"} '
        "x-goog-colab-token: gtok_secret_77 "
        "http://alice:hunter2@127.0.0.1:7897 "
        "http://127.0.0.1:7897"
    )
    red = _redact_colab_secrets(raw_secret_sample)
    for leaked in (
        "ya29.secret_bearer_123",
        "dXNlcjpwYXNz==",
        "1//0gRefreshSecret",
        "eyJhbGc.id.sig",
        "GOCSPX-secret99",
        "gtok_secret_77",
        "alice",
        "hunter2",
    ):
        assert leaked not in red, f"Secret {leaked!r} leaked in: {red}"
    assert "http://[REDACTED]@127.0.0.1:7897" in red
    assert "http://127.0.0.1:7897" in red

    # check_colab_available redacts proxy credentials in timeout, unauth, and ready messages
    fake_bin_p11 = tmp_path / "fake_colab_p11"
    fake_bin_p11.write_text("#!/bin/sh\necho '0 active sessions'\n", encoding="utf-8")
    fake_bin_p11.chmod(0o755)
    cfg_proxy_p11 = ColabCliConfig(
        colab_binary=str(fake_bin_p11),
        proxy_url="http://bob:topsecret@127.0.0.1:7897",
        auto_proxy=False,
    )
    ok_p11, msg_p11 = ColabCliSandbox.check_colab_available(cfg_proxy_p11)
    assert ok_p11 is True
    assert "topsecret" not in msg_p11 and "bob" not in msg_p11
    assert "http://[REDACTED]@127.0.0.1:7897" in msg_p11

    # _reconcile_timed_out_allocation captures endpoint from state file BEFORE _list_session_entries()
    sf_p11 = tmp_path / "p11_state.json"
    sf_p11.write_text(
        json.dumps({"rc-timeout-p11": {"endpoint": "m-s-captured-before-list"}}),
        encoding="utf-8",
    )
    sb_p11 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin_p11),
            state_file=str(sf_p11),
            auto_proxy=False,
        ),
        tmp_path / "p11_w",
    )

    def _wipe_and_fail_list(**_kw: object) -> None:
        # Simulate `colab sessions` pruning/wiping state file before failing!
        sf_p11.write_text("{}", encoding="utf-8")
        return None

    monkeypatch.setattr(sb_p11, "_list_session_entries", _wipe_and_fail_list)
    reusable_p11 = sb_p11._reconcile_timed_out_allocation(
        "rc-timeout-p11",
        pre_entries=[("?", "m-s-other", "A100")],
    )
    assert reusable_p11 is False
    assert "rc-timeout-p11" in sb_p11._pending_stop_sessions
    assert sb_p11._session_endpoints.get("rc-timeout-p11") == "m-s-captured-before-list"

    # Main `colab exec` OSError returns redacted SandboxResult(returncode=-1)
    sb_exec_err = ColabCliSandbox(
        ColabCliConfig(colab_binary=str(fake_bin_p11), auto_proxy=False),
        tmp_path / "p11_exec_err",
    )
    proj_p11 = tmp_path / "p11_proj"
    proj_p11.mkdir()
    (proj_p11 / "main.py").write_text("print('hi')\n", encoding="utf-8")
    monkeypatch.setattr(sb_exec_err, "_ensure_session", lambda: "rc-s1")
    monkeypatch.setattr(
        sb_exec_err,
        "_upload_file",
        lambda *_a, **_kw: subprocess.CompletedProcess([], 0, "", ""),
    )
    monkeypatch.setattr(
        sb_exec_err,
        "_run_colab",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            OSError("spawn failed Bearer ya29.exec_secret http://u:pw@127.0.0.1:7897")
        ),
    )
    res_exec_oserr = sb_exec_err.run_project(proj_p11, entry_point="main.py", timeout_sec=15)
    assert res_exec_oserr.returncode == -1
    assert "ya29.exec_secret" not in res_exec_oserr.stderr
    assert "pw" not in res_exec_oserr.stderr
    assert "[REDACTED]" in res_exec_oserr.stderr

    # ------------------------------------------------------------------
    # P1-12 (acp_client): HOME="" resolves via pwd.getpwuid AND setup
    #        exceptions clean up created temp dirs
    # ------------------------------------------------------------------
    pwd_home = tmp_path / "pwd_real_home"
    (pwd_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (pwd_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").write_text(
        "tok", encoding="utf-8"
    )
    with monkeypatch.context() as mp_p12:
        mp_p12.setenv("HOME", "")
        mp_p12.setattr(pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_dir=str(pwd_home)))
        iso_h, iso_g = ACPClient._create_isolated_agy_home()
        try:
            assert (
                Path(iso_g) / "antigravity-cli" / "antigravity-oauth-token"
            ).is_symlink()
        finally:
            shutil.rmtree(iso_h, ignore_errors=True)

    # Temp-dir cleanup when _populate_isolated_agy_gemini_dir raises inside _create_isolated_agy_home
    created_homes: list[str] = []
    orig_mkdtemp = tempfile.mkdtemp

    def _spy_mkdtemp(*args: object, **kwargs: object) -> str:
        d = orig_mkdtemp(*args, **kwargs)
        created_homes.append(d)
        return d

    with monkeypatch.context() as mp_leak:
        mp_leak.setattr(tempfile, "mkdtemp", _spy_mkdtemp)
        mp_leak.setattr(
            ACPClient,
            "_populate_isolated_agy_gemini_dir",
            staticmethod(lambda _p: (_ for _ in ()).throw(RuntimeError("disk full"))),
        )
        with pytest.raises(RuntimeError, match="disk full"):
            ACPClient._create_isolated_agy_home()
    assert len(created_homes) == 1
    assert not Path(created_homes[0]).exists(), "Failed _create_isolated_agy_home leaked temp dir!"

    # Temp-dir cleanup when _ensure_stdio_proc fails AFTER _create_isolated_agy_home (e.g. rc_acp_cwd_ mkdtemp fails)
    created_proc_dirs: list[str] = []
    mkdtemp_calls = {"n": 0}

    def _fail_second_mkdtemp(*args: object, **kwargs: object) -> str:
        mkdtemp_calls["n"] += 1
        if mkdtemp_calls["n"] == 2:
            raise OSError("ENOSPC on rc_acp_cwd_")
        d = orig_mkdtemp(*args, **kwargs)
        created_proc_dirs.append(d)
        return d

    c_leak = ACPClient(ACPConfig(agent=str(tilde_agy), transport="stdio", cwd=str(tmp_path)))
    with monkeypatch.context() as mp_leak2:
        mp_leak2.setattr(tempfile, "mkdtemp", _fail_second_mkdtemp)
        with pytest.raises(OSError, match="ENOSPC"):
            c_leak._ensure_stdio_proc()
    assert len(created_proc_dirs) == 1
    assert not Path(created_proc_dirs[0]).exists(), "_ensure_stdio_proc leaked iso_home when rc_acp_cwd_ failed!"
    assert c_leak._stdio_agy_home is None
    assert c_leak._stdio_agy_cwd is None

    # ------------------------------------------------------------------
    # Review hardening: HOME="" + pwd failure never expands ~/bin/sh -> /bin/sh,
    # BaseException during acpx warmup still closes created session,
    # :pass@ / user:@ proxy redaction, Basic prose preservation, and idempotency
    # ------------------------------------------------------------------
    from researchclaw.llm import acp_client as acp_mod

    with monkeypatch.context() as mp_nopwd:
        mp_nopwd.setenv("HOME", "")
        mp_nopwd.setattr(pwd, "getpwuid", lambda _uid: (_ for _ in ()).throw(KeyError("no uid")))
        assert acp_mod._resolve_executable_path("~/bin/sh") is None

    fake_acpx_c3 = tmp_path / "fake_acpx_c3"
    fake_acpx_c3.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_acpx_c3.chmod(0o755)
    fake_agent_c3 = tmp_path / "fake_agent_c3"
    fake_agent_c3.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_agent_c3.chmod(0o755)
    c3_calls: list[list[str]] = []

    def _c3_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        c3_calls.append(list(cmd))
        if "ensure" in cmd or "close" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "ok", "")
        raise KeyboardInterrupt("SIGINT during warmup")

    c_acpx_c3 = ACPClient(
        ACPConfig(
            agent=str(fake_agent_c3),
            acpx_command=str(fake_acpx_c3),
            transport="acpx",
            cwd=str(tmp_path),
            session_name="s-c3-warmup",
        )
    )
    with monkeypatch.context() as mp_c3:
        mp_c3.setattr(subprocess, "run", _c3_run)
        with pytest.raises(KeyboardInterrupt):
            c_acpx_c3.preflight()
    assert any("close" in cmd for cmd in c3_calls)
    assert not c_acpx_c3._session_ready

    # Redaction: :pass@ and user:@ proxy creds, auth header Basic, prose Basic preservation, idempotency
    edge_sample = (
        "Authorization: Basic short; Proxy-Authorization: Basic dXNlcjpwYXNz==; "
        "Basic dXNlcjpwYXNz; Bearer ya29.abc; Basic auth failed; basic check ok; "
        "http://:secretpass@127.0.0.1:7897 http://secretuser:@127.0.0.1:7897"
    )
    red1 = _redact_colab_secrets(edge_sample)
    red2 = _redact_colab_secrets(red1)
    assert red1 == red2, f"_redact_colab_secrets is not idempotent: {red1!r} != {red2!r}"
    assert "]]" not in red1
    for secret in ("short", "dXNlcjpwYXNz", "ya29.abc", "secretpass", "secretuser"):
        assert secret not in red1, f"Secret {secret!r} leaked in: {red1!r}"
    assert "Basic auth failed; basic check ok" in red1
    assert red1.count("http://[REDACTED]@127.0.0.1:7897") == 2


def test_r3_p1_redaction_proxy_reconcile_sigterm_and_stdio_acp_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 3 P1 regressions: P1-1, P1-2, P1-3, P1-4 (sandbox), and P1-6."""
    import os
    import signal
    import subprocess

    from researchclaw.config import ColabCliConfig, SshRemoteConfig
    from researchclaw.experiment import colab_cli_sandbox as colab_mod
    from researchclaw.experiment.colab_cli_sandbox import (
        ColabCliSandbox,
        _redact_colab_secrets,
        build_colab_cli_env,
    )
    from researchclaw.experiment.sandbox import parse_metrics
    from researchclaw.experiment.ssh_sandbox import SshRemoteSandbox
    from researchclaw.llm.acp_client import ACPClient, ACPConfig

    # ------------------------------------------------------------------
    # R3-P1-1: `_STANDALONE_BASIC_TOKEN_RE` preserves ML metrics & ordinary
    #          ML stdout while still redacting real Basic credentials.
    # ------------------------------------------------------------------
    ml_stdout = (
        "SUMMARY condition=Basic metric=accuracy mean=0.85 std=0.02\n"
        "condition=Basic seed=42 accuracy: 0.75\n"
        "Basic MLP baseline\n"
        "Basic 2-layer transformer\n"
        "Basic val_loss=0.12\n"
        "Basic ResNet50 epoch=3\n"
        "Basic ResNet50+Dropout accuracy=0.81\n"
        "Basic Conv2d/BatchNorm loss=0.33\n"
        "Basic ResNet18/CIFAR10 acc=0.92\n"
        "Basic MobileNetV2/FP16 latency=3.2ms\n"
        "Basic GPT2/WikiText103 ppl=18.4\n"
        "Basic LayerNorm1D/GELU\n"
        "Basic SwinV2+RoPE+FP16\n"
        "Basic BaselineModel score=0.91\n"
        "Basic Feature= None\n"
        "Basic Seed123= None\n"
        "Basic Epoch01= None\n"
    )
    red_ml = _redact_colab_secrets(ml_stdout)
    assert red_ml == ml_stdout, f"ML stdout corrupted by redaction: {red_ml!r}"
    assert _redact_colab_secrets(red_ml) == red_ml
    parsed_ml = parse_metrics(red_ml)
    assert parsed_ml.get("Basic/accuracy_mean") == pytest.approx(0.85)
    assert parsed_ml.get("accuracy") == pytest.approx(0.75)

    # Real Basic credentials (standalone & headers) MUST still be redacted idempotently
    basic_creds = (
        "Basic dXNlcjpwYXNz "
        "Basic dXNlcjpwYXNz== "
        "Basic YWJjOmRlZg== "
        "Basic dXNlcjo= "
        "Basic YWRtaW46c2VjcmV0 "
        "Basic dG9rZW4xMjM0NTY= "
        "Basic AbCdEf12+34/56== "
        "Authorization: Basic short; "
        "Proxy-Authorization: Basic dXNlcjpwYXNz=="
    )
    red_bc1 = _redact_colab_secrets(basic_creds)
    red_bc2 = _redact_colab_secrets(red_bc1)
    assert red_bc1 == red_bc2
    for leaked in (
        "dXNlcjpwYXNz",
        "YWJjOmRlZg==",
        "dXNlcjo=",
        "YWRtaW46c2VjcmV0",
        "dG9rZW4xMjM0NTY=",
        "AbCdEf12+34/56==",
        "short",
    ):
        assert leaked not in red_bc1, f"Basic credential {leaked!r} leaked in: {red_bc1!r}"

    # End-to-end ColabCliSandbox.run_project preserves Basic metrics in redacted stdout
    fake_bin_r3 = tmp_path / "fake_colab_r3"
    fake_bin_r3.write_text("#!/bin/sh\necho '0 active sessions'\n", encoding="utf-8")
    fake_bin_r3.chmod(0o755)
    sb_r3_ml = ColabCliSandbox(
        ColabCliConfig(colab_binary=str(fake_bin_r3), auto_proxy=False),
        tmp_path / "w_r3_ml",
    )
    proj_r3 = tmp_path / "proj_r3"
    proj_r3.mkdir()
    (proj_r3 / "main.py").write_text("print('ok')\n", encoding="utf-8")
    with monkeypatch.context() as mp_r3:
        mp_r3.setattr(sb_r3_ml, "_ensure_session", lambda: "rc-r3")
        mp_r3.setattr(
            sb_r3_ml,
            "_upload_file",
            lambda *_a, **_kw: subprocess.CompletedProcess([], 0, "", ""),
        )
        raw_exec_out = (
            "SUMMARY condition=Basic metric=accuracy mean=0.85 std=0.02\n"
            "condition=Basic seed=42 accuracy: 0.75\n"
            "Basic MLP baseline Basic val_loss=0.12\n"
            "debug Basic dXNlcjpwYXNz\n"
            '__RC_COLAB_META__:{"returncode": 0, "timed_out": false, "elapsed_sec": 0.1}\n'
        )
        mp_r3.setattr(
            sb_r3_ml,
            "_run_colab",
            lambda *_a, **_kw: subprocess.CompletedProcess([], 0, raw_exec_out, ""),
        )
        res_ml = sb_r3_ml.run_project(proj_r3, entry_point="main.py", timeout_sec=15)
    assert res_ml.returncode == 0
    assert "SUMMARY condition=Basic metric=accuracy mean=0.85 std=0.02" in res_ml.stdout
    assert "Basic MLP baseline Basic val_loss=0.12" in res_ml.stdout
    assert "dXNlcjpwYXNz" not in res_ml.stdout
    assert res_ml.metrics.get("Basic/accuracy_mean") == pytest.approx(0.85)
    assert res_ml.metrics.get("accuracy") == pytest.approx(0.75)

    # ------------------------------------------------------------------
    # R3-P1-2: ALL_PROXY respected by build_colab_cli_env(), requests HTTPS
    #          precedence + .strip(), widened _PROXY_CRED_RE, arbitrary auth headers
    # ------------------------------------------------------------------
    with monkeypatch.context() as mp_p:
        for k in (
            "COLAB_PROXY_URL",
            "HTTPS_PROXY",
            "https_proxy",
            "ALL_PROXY",
            "all_proxy",
            "HTTP_PROXY",
            "http_proxy",
        ):
            mp_p.delenv(k, raising=False)
        mp_p.setenv("ALL_PROXY", "socks5h://u:p,a)ss@proxy.local:1080")
        mp_p.setenv("HTTPS_PROXY", "   ")
        mp_p.setenv("HTTP_PROXY", "http://fallback.local:8080")
        probe_called = False

        def _forbid_probe() -> str:
            nonlocal probe_called
            probe_called = True
            return "http://127.0.0.1:7897"

        mp_p.setattr(colab_mod, "_detect_local_proxy_if_needed", _forbid_probe)
        env_built = build_colab_cli_env(ColabCliConfig(auto_proxy=True))
        assert probe_called is False, "auto_proxy hijacked explicit ALL_PROXY!"
        assert "HTTPS_PROXY" not in env_built, "whitespace-only HTTPS_PROXY must be scrubbed so requests uses ALL_PROXY!"
        assert env_built.get("ALL_PROXY") == "socks5h://u:p,a)ss@proxy.local:1080"
        import urllib.request as _ur

        with monkeypatch.context() as mp_req:
            for k in (
                "HTTPS_PROXY",
                "https_proxy",
                "ALL_PROXY",
                "all_proxy",
                "HTTP_PROXY",
                "http_proxy",
            ):
                if k in env_built:
                    mp_req.setenv(k, env_built[k])
                else:
                    mp_req.delenv(k, raising=False)
            eff_proxies = _ur.getproxies_environment()
            assert "https" not in eff_proxies
            assert eff_proxies.get("all") == "socks5h://u:p,a)ss@proxy.local:1080"

        ok_p, msg_p = ColabCliSandbox.check_colab_available(
            ColabCliConfig(colab_binary=str(fake_bin_r3), auto_proxy=True)
        )
        assert ok_p is True
        assert "socks5h://[REDACTED]@proxy.local:1080" in msg_p
        assert "fallback.local" not in msg_p
        assert "p,a)ss" not in msg_p

    proxy_and_auth_sample = (
        "http://user:p,a)s(s;!$&=+'@proxy:8080 "
        "http://tokenonly@proxy:8080 "
        "http://user:p@ss@proxy:8080 "
        "'http://127.0.0.1:7897','alice@example.com' "
        "Proxy-Authorization: Negotiate YIIFsecretNeg== "
        "Authorization: Token ghp_secretTok123 "
        "Authorization: Token mykey=abc=secret999 "
        "Authorization: Token api_key=abc;secret=leaked_val "
        'Authorization: Custom "my quoted secret token" '
        '{"Authorization": "ApiKey sk-secret99 extra_secret_part", "Proxy-Authorization": "NTLM TlRMTVNTUA=="} '
        + json.dumps(
            {
                "Proxy-Authorization": 'Digest username="admin", realm="corp", response="deadbeefsecret99"'
            }
        )
        + " "
        + json.dumps(
            json.dumps(
                {
                    "Proxy-Authorization": 'Digest username="admin", response="doubleesc99"'
                }
            )
        )
        + " "
        "Authorization: AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request, "
        "SignedHeaders=host;range;x-amz-date, Signature=fe5f80f77d5fa3beca038a248ff027d0445342fe2855ddc963176630326f1024; "
        'Authorization: Digest username="u", response="deadbeef1234"; '
        "Authorization: rawsecretvalue;"
    )
    pa1 = _redact_colab_secrets(proxy_and_auth_sample)
    pa2 = _redact_colab_secrets(pa1)
    assert pa1 == pa2, f"Not idempotent: {pa1!r} != {pa2!r}"
    for leaked in (
        "p,a)s(s",
        "tokenonly",
        "p@ss",
        "YIIFsecretNeg==",
        "ghp_secretTok123",
        "secret999",
        "leaked_val",
        "my quoted secret token",
        "sk-secret99",
        "extra_secret_part",
        "TlRMTVNTUA==",
        "deadbeefsecret99",
        "doubleesc99",
        "fe5f80f77d5fa3beca038a248ff027d0445342fe2855ddc963176630326f1024",
        "deadbeef1234",
        "rawsecretvalue",
    ):
        assert leaked not in pa1, f"Leaked {leaked!r} in: {pa1!r}"
    assert pa1.count("http://[REDACTED]@proxy:8080") == 3
    assert "'http://127.0.0.1:7897','alice@example.com'" in pa1
    assert "Proxy-Authorization: Negotiate [REDACTED]" in pa1
    assert "Authorization: Token [REDACTED]" in pa1
    assert "Authorization: AWS4-HMAC-SHA256 [REDACTED];" in pa1

    # ------------------------------------------------------------------
    # R3-P1-3: `_reconcile_timed_out_allocation` honors `raw_pre_list_ep`
    #          on `post_entries is not None` (including pre_entries=None on ephemeral store)
    # ------------------------------------------------------------------
    # Case A: ephemeral store + pre_entries=None + state_file wiped by `colab sessions`
    #         which returns `[?] <raw_pre_list_ep>` -> MUST stop `raw_pre_list_ep`!
    sb_eph_r3 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin_r3),
            keep_alive=False,
            auto_proxy=False,
        ),
        tmp_path / "w_r3_eph",
    )
    assert sb_eph_r3._ephemeral_state_file is True
    assert sb_eph_r3._state_file is not None
    sb_eph_r3._state_file.write_text(
        json.dumps({"rc-eph-r3": {"endpoint": "m-s-eph-orphan"}}),
        encoding="utf-8",
    )
    stopped_eph: list[str] = []

    def _wipe_and_return_untracked(**_kw: object) -> list[tuple[str, str, str]]:
        assert sb_eph_r3._state_file is not None
        sb_eph_r3._state_file.write_text("{}", encoding="utf-8")
        return [("?", "m-s-eph-orphan", "A100")]

    with monkeypatch.context() as mp_r3e:
        mp_r3e.setattr(sb_eph_r3, "_list_session_entries", _wipe_and_return_untracked)
        mp_r3e.setattr(
            sb_eph_r3,
            "_stop_session_checked",
            lambda target, **_kw: (stopped_eph.append(target) or True),
        )
        reusable_eph = sb_eph_r3._reconcile_timed_out_allocation(
            "rc-eph-r3", pre_entries=None, requested_hw="A100"
        )
    assert reusable_eph is True
    assert stopped_eph == ["m-s-eph-orphan"]
    assert sb_eph_r3._session_endpoints.get("rc-eph-r3") == "m-s-eph-orphan"

    # Case B: when stop of `raw_pre_list_ep` fails -> record pending stop & return False
    sb_eph_r3._state_file.write_text(
        json.dumps({"rc-eph-fail": {"endpoint": "m-s-eph-fail"}}),
        encoding="utf-8",
    )

    def _wipe_and_return_fail(**_kw: object) -> list[tuple[str, str, str]]:
        assert sb_eph_r3._state_file is not None
        sb_eph_r3._state_file.write_text("{}", encoding="utf-8")
        return [("?", "m-s-eph-fail", "A100")]

    with monkeypatch.context() as mp_r3f:
        mp_r3f.setattr(sb_eph_r3, "_list_session_entries", _wipe_and_return_fail)
        mp_r3f.setattr(sb_eph_r3, "_stop_session_checked", lambda _t, **_kw: False)
        reusable_fail = sb_eph_r3._reconcile_timed_out_allocation(
            "rc-eph-fail", pre_entries=[], requested_hw="A100"
        )
    assert reusable_fail is False
    assert "m-s-eph-fail" in sb_eph_r3._pending_stop_sessions
    assert sb_eph_r3._session_endpoints.get("rc-eph-fail") == "m-s-eph-fail"
    sb_eph_r3._pending_stop_sessions.clear()

    # Case C: pre-existing endpoint in `pre_eps` MUST NOT be auto-stopped (returns False)
    sb_eph_r3._state_file.write_text(
        json.dumps({"rc-eph-pre": {"endpoint": "m-s-pre-existing"}}),
        encoding="utf-8",
    )
    stopped_pre_r3: list[str] = []
    with monkeypatch.context() as mp_r3p:
        mp_r3p.setattr(
            sb_eph_r3,
            "_list_session_entries",
            lambda **_kw: [("?", "m-s-pre-existing", "A100")],
        )
        mp_r3p.setattr(
            sb_eph_r3,
            "_stop_session_checked",
            lambda target, **_kw: (stopped_pre_r3.append(target) or True),
        )
        assert (
            sb_eph_r3._reconcile_timed_out_allocation(
                "rc-eph-pre",
                pre_entries=[("?", "m-s-pre-existing", "A100")],
                requested_hw="A100",
            )
            is False
        )
    assert stopped_pre_r3 == []

    # Case D: non-ephemeral named session with pre_entries=None (`refuse_unverified_named`)
    sf_named = tmp_path / "named_r3.json"
    sf_named.write_text(
        json.dumps({"user-named": {"endpoint": "m-s-named-unverified"}}),
        encoding="utf-8",
    )
    sb_named_r3 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin_r3),
            session_name="user-named",
            state_file=str(sf_named),
            auto_proxy=False,
        ),
        tmp_path / "w_r3_named",
    )
    stopped_named: list[str] = []
    with monkeypatch.context() as mp_r3n:
        mp_r3n.setattr(
            sb_named_r3,
            "_list_session_entries",
            lambda **_kw: [("?", "m-s-named-unverified", "A100")],
        )
        mp_r3n.setattr(
            sb_named_r3,
            "_stop_session_checked",
            lambda target, **_kw: (stopped_named.append(target) or True),
        )
        assert (
            sb_named_r3._reconcile_timed_out_allocation(
                "user-named", pre_entries=None, requested_hw="A100"
            )
            is False
        )
    assert stopped_named == []

    # ------------------------------------------------------------------
    # R3-P1-4 (sandbox): First SIGTERM during normal teardown is deferred
    #          until SshRemoteSandbox cleanup / ColabCliSandbox.close() finishes
    # ------------------------------------------------------------------
    # 4a: ColabCliSandbox.close() stops ALL pending sessions + unlinks ephemeral sf before SystemExit(143)
    sb_sig = ColabCliSandbox(
        ColabCliConfig(colab_binary=str(fake_bin_r3), auto_proxy=False),
        tmp_path / "w_r3_sig",
    )
    assert sb_sig._state_file is not None
    sb_sig._state_file.write_text("{}", encoding="utf-8")
    sb_sig._pending_stop_sessions = ["sess-a", "sess-b"]
    stopped_sig: list[str] = []

    def _stop_with_sigterm(target: str, **_kw: object) -> bool:
        stopped_sig.append(target)
        if target == "sess-a":
            os.kill(os.getpid(), signal.SIGTERM)
        return True

    prev_sig = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(
            signal.SIGTERM,
            lambda _s, _f: (_ for _ in ()).throw(SystemExit(143)),
        )
        with monkeypatch.context() as mp_sig:
            mp_sig.setattr(sb_sig, "_stop_session_checked", _stop_with_sigterm)
            with pytest.raises(SystemExit) as exc_sig:
                sb_sig.close()
        assert exc_sig.value.code == 143
        assert stopped_sig == ["sess-a", "sess-b"]
        assert not sb_sig._state_file.exists()
    finally:
        signal.signal(signal.SIGTERM, prev_sig)

    # 4b: SshRemoteSandbox.run_project finally cleanup completes before raising SystemExit(143)
    ssh_sb = SshRemoteSandbox(SshRemoteConfig(host="dummy-host"), tmp_path / "w_r3_ssh")
    ssh_proj = tmp_path / "ssh_proj_r3"
    ssh_proj.mkdir()
    (ssh_proj / "main.py").write_text("print('ok')\n", encoding="utf-8")
    ssh_events: list[str] = []

    def _fake_ssh_run(cmd: str, *, timeout_sec: int = 60) -> object:
        if "mkdir -p" in cmd:
            ssh_events.append("mkdir")
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": "", "timed_out": False})()
        if "rm -rf" in cmd:
            ssh_events.append("cleanup_start")
            os.kill(os.getpid(), signal.SIGTERM)
            ssh_events.append("cleanup_done")
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": "", "timed_out": False})()
        ssh_events.append("exec")
        return type("R", (), {"returncode": 0, "stdout": "accuracy: 0.5\n", "stderr": "", "timed_out": False})()

    prev_sig2 = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(
            signal.SIGTERM,
            lambda _s, _f: (_ for _ in ()).throw(SystemExit(143)),
        )
        with monkeypatch.context() as mp_ssh:
            mp_ssh.setattr(ssh_sb, "_ssh_run", _fake_ssh_run)
            mp_ssh.setattr(ssh_sb, "_scp_upload", lambda *_a, **_kw: True)
            with pytest.raises(SystemExit) as exc_ssh:
                ssh_sb.run_project(ssh_proj, entry_point="main.py", timeout_sec=10)
        assert exc_ssh.value.code == 143
        assert ssh_events == ["mkdir", "exec", "cleanup_start", "cleanup_done"]
    finally:
        signal.signal(signal.SIGTERM, prev_sig2)

    # ------------------------------------------------------------------
    # R3-P1-6: Native stdio ACP preflight fails if session/close kills daemon,
    #          and close() NEVER falls through to acpx in stdio mode
    # ------------------------------------------------------------------
    dying_agent = tmp_path / "fake_dying_acp"
    dying_agent.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    mid = msg.get('id')\n"
        "    m = msg.get('method')\n"
        "    if m == 'initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1}}), flush=True)\n"
        "    elif m == 'session/new':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':'s1','models':{'currentModelId':'m1'}}}), flush=True)\n"
        "    elif m == 'session/close':\n"
        "        sys.exit(1)\n",
        encoding="utf-8",
    )
    dying_agent.chmod(0o755)
    c_dying = ACPClient(
        ACPConfig(
            agent=str(dying_agent),
            transport="stdio",
            cwd=str(tmp_path),
            keep_session=False,
        )
    )
    ok_dying, msg_dying = c_dying.preflight()
    assert ok_dying is False, f"Expected preflight failure when session/close kills daemon, got: {msg_dying}"
    assert not c_dying._session_ready
    c_dying.close()

    # close() in stdio mode (and for agent="agy" regardless of transport) NEVER invokes acpx
    for agent_name, transport_mode in (
        ("agy", "stdio"),
        ("agy", "acpx"),
        (str(dying_agent), "stdio"),
    ):
        c_stdio_none = ACPClient(
            ACPConfig(
                agent=agent_name,
                transport=transport_mode,
                cwd=str(tmp_path),
                session_name="s-never-acpx",
            )
        )
        c_stdio_none._stdio_proc = None
        c_stdio_none._session_ready = True
        acpx_invoked = False

        def _forbid_acpx(*_a: object, **_kw: object) -> object:
            nonlocal acpx_invoked
            acpx_invoked = True
            raise AssertionError("close() in stdio/agy mode MUST NEVER invoke acpx!")

        with monkeypatch.context() as mp_no_acpx:
            mp_no_acpx.setattr(c_stdio_none, "_resolve_acpx", _forbid_acpx)
            mp_no_acpx.setattr(subprocess, "run", _forbid_acpx)
            c_stdio_none.close()
        assert acpx_invoked is False
        assert c_stdio_none._session_ready is False


def test_r4_p1_colab_proxy_auth_redaction_sigterm_and_hf_uri_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 4 P1-5..P1-8 regressions for `colab_cli_sandbox.py`."""
    import os
    import signal
    import subprocess
    import urllib.request

    from researchclaw.config import ColabCliConfig
    from researchclaw.experiment import colab_cli_sandbox as colab_mod
    from researchclaw.experiment.colab_cli_sandbox import (
        ColabCliSandbox,
        _redact_colab_secrets,
        _select_proxy_from_env,
        build_colab_cli_env,
    )
    from researchclaw.experiment.sandbox import parse_metrics

    fake_bin = tmp_path / "fake_colab_r4"
    fake_bin.write_text("#!/bin/sh\necho '0 active sessions'\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    def _clear_proxy_env(mp: pytest.MonkeyPatch) -> None:
        for k in (
            "COLAB_PROXY_URL",
            "HTTPS_PROXY",
            "https_proxy",
            "ALL_PROXY",
            "all_proxy",
            "HTTP_PROXY",
            "http_proxy",
        ):
            mp.delenv(k, raising=False)

    # ------------------------------------------------------------------
    # R4-P1-5: Proxy selection matches requests HTTPS + websocket-client
    # ------------------------------------------------------------------
    # (1) HTTP_PROXY-only MUST NOT count as HTTPS proxy (nor suppress auto_proxy)
    with monkeypatch.context() as mp_http:
        _clear_proxy_env(mp_http)
        mp_http.setenv("HTTP_PROXY", "http://http-only.local:8080")
        env_no_auto = build_colab_cli_env(ColabCliConfig(auto_proxy=False))
        assert _select_proxy_from_env(env_no_auto) == ""
        ok_h, msg_h = ColabCliSandbox.check_colab_available(
            ColabCliConfig(colab_binary=str(fake_bin), auto_proxy=False)
        )
        assert ok_h is True
        assert "http-only.local" not in msg_h
        assert "proxy=" not in msg_h

        probe_calls = {"n": 0}

        def _detect_local() -> str:
            probe_calls["n"] += 1
            return "http://127.0.0.1:7897"

        mp_http.setattr(colab_mod, "_detect_local_proxy_if_needed", _detect_local)
        env_auto = build_colab_cli_env(ColabCliConfig(auto_proxy=True))
        assert probe_calls["n"] == 1, "HTTP_PROXY-only suppressed auto_proxy!"
        assert _select_proxy_from_env(env_auto) == "http://127.0.0.1:7897"

    # (2) Lowercase `https_proxy` > `HTTPS_PROXY` and `all_proxy` > `ALL_PROXY`
    with monkeypatch.context() as mp_case:
        _clear_proxy_env(mp_case)
        mp_case.setenv("HTTPS_PROXY", "http://upper.local:8082")
        mp_case.setenv("https_proxy", "http://lower.local:8081")
        env_case = build_colab_cli_env(ColabCliConfig(auto_proxy=False))
        assert _select_proxy_from_env(env_case) == "http://lower.local:8081"
        assert urllib.request.getproxies_environment().get("https") == "http://lower.local:8081"

    with monkeypatch.context() as mp_all_case:
        _clear_proxy_env(mp_all_case)
        mp_all_case.setenv("ALL_PROXY", "http://upper-all.local:8084")
        mp_all_case.setenv("all_proxy", "http://lower-all.local:8083")
        env_all_case = build_colab_cli_env(ColabCliConfig(auto_proxy=False))
        assert _select_proxy_from_env(env_all_case) == "http://lower-all.local:8083"
        assert env_all_case.get("https_proxy") == "http://lower-all.local:8083"
        assert env_all_case.get("HTTPS_PROXY") == "http://lower-all.local:8083"

    # (3) HTTP-only `ALL_PROXY` mirrors into `HTTPS_PROXY`/`https_proxy` for websocket-client,
    #     while `https://` `ALL_PROXY` MUST NOT mirror (would trigger cleartext CONNECT leak in websocket-client)
    with monkeypatch.context() as mp_all_http:
        _clear_proxy_env(mp_all_http)
        mp_all_http.setenv("HTTPS_PROXY", "   ")
        mp_all_http.setenv("ALL_PROXY", "http://u:p@all-http.local:8080")
        env_all_http = build_colab_cli_env(ColabCliConfig(auto_proxy=False))
        assert env_all_http.get("https_proxy") == "http://u:p@all-http.local:8080"
        assert env_all_http.get("HTTPS_PROXY") == "http://u:p@all-http.local:8080"
        assert _select_proxy_from_env(env_all_http) == "http://u:p@all-http.local:8080"

    with monkeypatch.context() as mp_all_https:
        _clear_proxy_env(mp_all_https)
        mp_all_https.setenv("HTTPS_PROXY", "   ")
        mp_all_https.setenv("ALL_PROXY", "https://u:p@all-tls.local:8443")
        env_all_https = build_colab_cli_env(ColabCliConfig(auto_proxy=False))
        assert "https_proxy" not in env_all_https
        assert "HTTPS_PROXY" not in env_all_https
        assert _select_proxy_from_env(env_all_https) == "https://u:p@all-tls.local:8443"

    # ------------------------------------------------------------------
    # R4-P1-6: `_AUTH_HEADER_RE` handles raw tokens + log fields, Digest
    #          space-before-comma, mixed-quote repr() dicts, and token+param headers
    # ------------------------------------------------------------------
    auth_cases = [
        (
            "Authorization: sk-live_abc123.xyz status=401",
            "Authorization: [REDACTED] status=401",
        ),
        (
            'Authorization: Digest username="Mufasa" , realm="test", response="6629fae49393a05397450978507c4ef1"',
            "Authorization: Digest [REDACTED]",
        ),
        (
            repr({"Authorization": "Token abc'def"}),
            "{'Authorization': \"Token [REDACTED]\"}",
        ),
        (
            repr({"Proxy-Authorization": "ApiKey sk_live_abc'123"}),
            "{'Proxy-Authorization': \"ApiKey [REDACTED]\"}",
        ),
        (
            repr({"Authorization": "Digest username='u', response='deadbeef1234'"}),
            "{'Authorization': \"Digest [REDACTED]\"}",
        ),
        (
            '{"Authorization": \'Token abc"def\'}',
            '{"Authorization": \'Token [REDACTED]\'}',
        ),
        (
            'Authorization: Token raw_tok, sig="top_secret_hmac"',
            "Authorization: Token [REDACTED]",
        ),
        (
            '{"Authorization": "sk-live_abc123.xyz extra_secret"}',
            '{"Authorization": "[REDACTED]"}',
        ),
    ]
    for raw_hdr, expected_hdr in auth_cases:
        red1 = _redact_colab_secrets(raw_hdr)
        red2 = _redact_colab_secrets(red1)
        assert red1 == expected_hdr, f"Auth redaction failed: {raw_hdr!r} -> {red1!r}"
        assert red2 == red1, f"Auth redaction not idempotent: {red1!r} -> {red2!r}"

    # ------------------------------------------------------------------
    # R4-P1-7: SIGTERM during invalidation/reconciliation blocking windows
    #          never drops VM tracking or unlinks ephemeral state file early
    # ------------------------------------------------------------------
    proj_r4 = tmp_path / "proj_r4"
    proj_r4.mkdir()
    (proj_r4 / "main.py").write_text("print('ok')\n", encoding="utf-8")

    def _run_armed_sigterm(fn: object) -> None:
        prev_h = signal.getsignal(signal.SIGTERM)
        try:
            signal.signal(
                signal.SIGTERM,
                lambda _s, _f: (_ for _ in ()).throw(SystemExit(143)),
            )
            with pytest.raises(SystemExit) as exc_s:
                fn()  # type: ignore[operator]
            assert exc_s.value.code == 143
        finally:
            signal.signal(signal.SIGTERM, prev_h)

    # Window 1: SIGTERM during `_invalidate_dead_session()` stop call
    sb_w1 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            keep_alive=False,
            reuse_session=False,
            auto_proxy=False,
        ),
        tmp_path / "w_r4_sig1",
    )
    assert sb_w1._state_file is not None
    sb_w1._state_file.write_text(json.dumps({"rc-sig1": {"endpoint": "m-s-sig1"}}), encoding="utf-8")
    sb_w1._active_session = "rc-sig1"
    sb_w1._owns_session = True
    w1_stops: list[str] = []

    def _w1_stop(target: str, **_kw: object) -> bool:
        w1_stops.append(target)
        if len(w1_stops) == 1:
            os.kill(os.getpid(), signal.SIGTERM)
        return False

    with monkeypatch.context() as mp_w1:
        mp_w1.setattr(sb_w1, "_ensure_session", lambda: "rc-sig1")
        mp_w1.setattr(
            sb_w1,
            "_upload_file",
            lambda *_a, **_kw: subprocess.CompletedProcess([], 1, "", "session 'rc-sig1' not found"),
        )
        mp_w1.setattr(sb_w1, "_stop_session_checked", _w1_stop)
        mp_w1.setattr(
            sb_w1,
            "_run_colab",
            lambda *_a, **_kw: subprocess.CompletedProcess([], 0, "", ""),
        )
        _run_armed_sigterm(lambda: sb_w1.run_project(proj_r4, entry_point="main.py", timeout_sec=10))
    assert w1_stops == ["rc-sig1", "rc-sig1"]
    assert "rc-sig1" in sb_w1._pending_stop_sessions
    assert sb_w1._state_file.exists(), "Window 1 unlinked ephemeral state file while VM unstopped!"
    sb_w1._pending_stop_sessions.clear()

    # Window 2: SIGTERM during `_reconcile_timed_out_allocation()` `_list_session_entries()`
    sb_w2 = ColabCliSandbox(
        ColabCliConfig(colab_binary=str(fake_bin), keep_alive=False, auto_proxy=False),
        tmp_path / "w_r4_sig2",
    )
    assert sb_w2._state_file is not None
    sb_w2._state_file.write_text(json.dumps({"rc-sig2": {"endpoint": "m-s-sig2"}}), encoding="utf-8")
    w2_stops: list[str] = []

    def _w2_list(**_kw: object) -> list[tuple[str, str, str]]:
        os.kill(os.getpid(), signal.SIGTERM)
        return [("rc-sig2", "m-s-sig2", "A100")]

    def _w2_stop(target: str, **_kw: object) -> bool:
        w2_stops.append(target)
        return False

    with monkeypatch.context() as mp_w2:
        mp_w2.setattr(sb_w2, "_list_session_entries", _w2_list)
        mp_w2.setattr(sb_w2, "_stop_session_checked", _w2_stop)

        def _call_w2() -> None:
            try:
                sb_w2._reconcile_timed_out_allocation("rc-sig2", pre_entries=[])
            finally:
                sb_w2.close()

        _run_armed_sigterm(_call_w2)
    assert w2_stops == ["rc-sig2", "rc-sig2"]
    assert "rc-sig2" in sb_w2._pending_stop_sessions
    assert sb_w2._state_file.exists(), "Window 2 unlinked ephemeral state file while VM unstopped!"
    sb_w2._pending_stop_sessions.clear()

    # Window 3: SIGTERM during `_reconcile_timed_out_allocation()` owned_post stop
    sb_w3 = ColabCliSandbox(
        ColabCliConfig(colab_binary=str(fake_bin), keep_alive=False, auto_proxy=False),
        tmp_path / "w_r4_sig3",
    )
    assert sb_w3._state_file is not None
    sb_w3._state_file.write_text(json.dumps({"rc-sig3": {"endpoint": "m-s-sig3"}}), encoding="utf-8")
    w3_stops: list[str] = []

    def _w3_stop(target: str, **_kw: object) -> bool:
        w3_stops.append(target)
        if len(w3_stops) == 1:
            os.kill(os.getpid(), signal.SIGTERM)
        return False

    with monkeypatch.context() as mp_w3:
        mp_w3.setattr(
            sb_w3,
            "_list_session_entries",
            lambda **_kw: [("rc-sig3", "m-s-sig3", "A100")],
        )
        mp_w3.setattr(sb_w3, "_stop_session_checked", _w3_stop)

        def _call_w3() -> None:
            try:
                sb_w3._reconcile_timed_out_allocation("rc-sig3", pre_entries=[])
            finally:
                sb_w3.close()

        _run_armed_sigterm(_call_w3)
    assert w3_stops == ["rc-sig3", "rc-sig3"]
    assert "rc-sig3" in sb_w3._pending_stop_sessions
    assert sb_w3._state_file.exists(), "Window 3 unlinked ephemeral state file while VM unstopped!"
    sb_w3._pending_stop_sessions.clear()

    # Window 4: SIGTERM during `_reconcile_timed_out_allocation()` raw_pre_list_ep stop
    sb_w4 = ColabCliSandbox(
        ColabCliConfig(colab_binary=str(fake_bin), keep_alive=False, auto_proxy=False),
        tmp_path / "w_r4_sig4",
    )
    assert sb_w4._state_file is not None
    sb_w4._state_file.write_text(json.dumps({"rc-sig4": {"endpoint": "m-s-sig4"}}), encoding="utf-8")
    w4_stops: list[str] = []

    def _w4_wipe_list(**_kw: object) -> list[tuple[str, str, str]]:
        assert sb_w4._state_file is not None
        sb_w4._state_file.write_text("{}", encoding="utf-8")
        return [("?", "m-s-sig4", "A100")]

    def _w4_stop(target: str, **_kw: object) -> bool:
        w4_stops.append(target)
        if len(w4_stops) == 1:
            os.kill(os.getpid(), signal.SIGTERM)
        return False

    with monkeypatch.context() as mp_w4:
        mp_w4.setattr(sb_w4, "_list_session_entries", _w4_wipe_list)
        mp_w4.setattr(sb_w4, "_stop_session_checked", _w4_stop)

        def _call_w4() -> None:
            try:
                sb_w4._reconcile_timed_out_allocation("rc-sig4", pre_entries=[])
            finally:
                sb_w4.close()

        _run_armed_sigterm(_call_w4)
    assert w4_stops == ["m-s-sig4", "m-s-sig4"]
    assert "m-s-sig4" in sb_w4._pending_stop_sessions
    assert sb_w4._state_file.exists(), "Window 4 unlinked ephemeral state file while VM unstopped!"
    sb_w4._pending_stop_sessions.clear()

    # ------------------------------------------------------------------
    # R4-P1-8: Colonless `_PROXY_CRED_RE` restricted to HTTP/SOCKS schemes;
    #          preserves `hf://`, `git+ssh://`, `ssh://` and fixes `,`-vs-`@` typo
    # ------------------------------------------------------------------
    uri_stdout = (
        "SUMMARY condition=hf://gpt2@main/config.json metric=accuracy mean=0.81 std=0.01\n"
        "SUMMARY condition=hf://distilgpt2@main/config.json metric=accuracy mean=0.73 std=0.02\n"
        "repo git+ssh://git@github.com/org/repo.git host ssh://ubuntu@host\n"
        "csv http://example.com,alice@example.com http://user:p@ss@proxy:8080,bob@example.com\n"
        "creds http://token@proxy:8080 https://u:pw@proxy:8080 socks5h://tok@proxy:1080 ftp://u:pw@host/file\n"
    )
    red_uri = _redact_colab_secrets(uri_stdout)
    assert _redact_colab_secrets(red_uri) == red_uri
    assert "hf://gpt2@main/config.json" in red_uri
    assert "hf://distilgpt2@main/config.json" in red_uri
    assert "git+ssh://git@github.com/org/repo.git" in red_uri
    assert "ssh://ubuntu@host" in red_uri
    assert "http://example.com,alice@example.com" in red_uri
    assert "http://[REDACTED]@proxy:8080,bob@example.com" in red_uri
    assert "http://[REDACTED]@proxy:8080" in red_uri
    assert "https://[REDACTED]@proxy:8080" in red_uri
    assert "socks5h://[REDACTED]@proxy:1080" in red_uri
    assert "ftp://[REDACTED]@host/file" in red_uri
    for secret in ("token@proxy", "u:pw", "tok@proxy", "p@ss"):
        assert secret not in red_uri

    parsed_hf = parse_metrics(red_uri)
    assert parsed_hf.get("hf://gpt2@main/config.json/accuracy_mean") == pytest.approx(0.81)
    assert parsed_hf.get("hf://distilgpt2@main/config.json/accuracy_mean") == pytest.approx(0.73)

    # End-to-end ColabCliSandbox.run_project preserves distinct hf:// metrics
    sb_hf = ColabCliSandbox(
        ColabCliConfig(colab_binary=str(fake_bin), auto_proxy=False),
        tmp_path / "w_r4_hf",
    )
    with monkeypatch.context() as mp_hf:
        mp_hf.setattr(sb_hf, "_ensure_session", lambda: "rc-r4-hf")
        mp_hf.setattr(
            sb_hf,
            "_upload_file",
            lambda *_a, **_kw: subprocess.CompletedProcess([], 0, "", ""),
        )
        raw_hf_exec = (
            "SUMMARY condition=hf://gpt2@main/config.json metric=accuracy mean=0.81 std=0.01\n"
            "SUMMARY condition=hf://distilgpt2@main/config.json metric=accuracy mean=0.73 std=0.02\n"
            "proxy http://secret_tok@proxy:8080\n"
            '__RC_COLAB_META__:{"returncode": 0, "timed_out": false, "elapsed_sec": 0.1}\n'
        )
        mp_hf.setattr(
            sb_hf,
            "_run_colab",
            lambda *_a, **_kw: subprocess.CompletedProcess([], 0, raw_hf_exec, ""),
        )
        res_hf = sb_hf.run_project(proj_r4, entry_point="main.py", timeout_sec=15)
    assert res_hf.returncode == 0
    assert "secret_tok" not in res_hf.stdout
    assert res_hf.metrics.get("hf://gpt2@main/config.json/accuracy_mean") == pytest.approx(0.81)
    assert res_hf.metrics.get("hf://distilgpt2@main/config.json/accuracy_mean") == pytest.approx(0.73)

    # ------------------------------------------------------------------
    # Review hardening (R4-P1-6..R4-P1-8): double-SIGTERM pre-existing VM safety,
    # semicolon/custom-scheme mixed auth redaction, and consecutive `@@` passwords
    # ------------------------------------------------------------------
    for raw_extra, expected_extra in (
        (
            'Authorization: Token raw_tok;extra=1, sig="top_secret_hmac"',
            "Authorization: Token [REDACTED]",
        ),
        (
            'Authorization: Custom "my secret", sig="top_secret"',
            "Authorization: [REDACTED]",
        ),
        (
            "http://user:p@@ss@proxy:8080,bob@example.com",
            "http://[REDACTED]@proxy:8080,bob@example.com",
        ),
    ):
        red_ex = _redact_colab_secrets(raw_extra)
        assert red_ex == expected_extra, f"Unexpected redaction: {raw_extra!r} -> {red_ex!r}"
        assert _redact_colab_secrets(red_ex) == red_ex

    # Double-SIGTERM during `_ensure_session` reconciliation of a pre-existing endpoint
    # MUST NOT queue or stop the pre-existing user VM!
    sb_w5 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            session_name="",
            keep_alive=False,
            auto_proxy=False,
            reuse_session=False,
        ),
        tmp_path / "w_r4_sig5",
    )
    sb_w5._use_default_store = True
    sb_w5._state_file = None
    sb_w5._ephemeral_state_file = False
    w5_stops: list[list[str]] = []
    w5_calls = {"n": 0}

    w5_pre_out = "[manual-vm] m-existing | Hardware: A100 | Shape: STANDARD | Variant: GPU\n"
    w5_post_out = (
        "[manual-vm] m-existing | Hardware: A100 | Shape: STANDARD | Variant: GPU\n"
        "[rc-sig5-coll] m-existing | Hardware: A100 | Shape: STANDARD | Variant: GPU\n"
    )
    assert colab_mod._parse_session_entries(w5_pre_out) == [
        ("manual-vm", "m-existing", "A100")
    ]
    assert colab_mod._parse_session_entries(w5_post_out) == [
        ("manual-vm", "m-existing", "A100"),
        ("rc-sig5-coll", "m-existing", "A100"),
    ]

    def _w5_run_colab(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        w5_calls["n"] += 1
        if sub_args[0] == "sessions":
            if w5_calls["n"] == 1:
                return subprocess.CompletedProcess(sub_args, 0, w5_pre_out, "")
            os.kill(os.getpid(), signal.SIGTERM)
            return subprocess.CompletedProcess(sub_args, 0, w5_post_out, "")
        if sub_args[0] == "new":
            raise SystemExit(143)
        if sub_args[0] == "stop":
            w5_stops.append(list(sub_args))
            return subprocess.CompletedProcess(sub_args, 0, "", "")
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    with monkeypatch.context() as mp_w5:
        mp_w5.setattr(sb_w5, "_run_colab", _w5_run_colab)
        mp_w5.setattr(sb_w5, "_fresh_session_name", lambda exclude=frozenset(): "rc-sig5-coll")

        def _call_w5() -> None:
            try:
                sb_w5._ensure_session()
            finally:
                sb_w5.close()

        _run_armed_sigterm(_call_w5)
    assert sb_w5._pending_stop_sessions == []
    assert w5_stops == [], f"Double-SIGTERM wrongly stopped pre-existing VM: {w5_stops}"


def test_r5_p1_colab_proxy_injection_redaction_sigterm_windows_and_rebound_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 6 regressions for `R5-P1-7`..`R5-P1-10` in `colab_cli_sandbox.py` and `colab_bridge.py`."""
    import os
    import signal
    import subprocess
    import sys

    from researchclaw.config import ColabCliConfig
    from researchclaw.experiment import colab_cli_sandbox as colab_mod
    from researchclaw.experiment.colab_cli_sandbox import (
        ColabCliSandbox,
        _finalize_colab_cli_state,
        _is_session_already_gone,
        _redact_colab_secrets,
        _redact_proxy_url,
        build_colab_cli_env,
    )

    fake_bin = tmp_path / "fake_colab_r5"
    fake_bin.write_text("#!/bin/sh\necho '0 active sessions'\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    def _clear_proxy_env(mp: pytest.MonkeyPatch) -> None:
        for k in (
            "COLAB_PROXY_URL",
            "HTTPS_PROXY",
            "https_proxy",
            "ALL_PROXY",
            "all_proxy",
            "HTTP_PROXY",
            "http_proxy",
        ):
            mp.delenv(k, raising=False)

    # ------------------------------------------------------------------
    # R5-P1-7: Non-http explicit proxy_url / COLAB_PROXY_URL rejected with redacted
    #          ValueError (never injected into HTTPS_PROXY / https_proxy for websocket-client)
    # ------------------------------------------------------------------
    for bad_proxy in (
        "https://demo,user:CANARY_PW@proxy.test:8443",
        "socks5h://u,1:CANARY_PW@proxy.test:1080",
        "socks5://u:CANARY_PW@proxy.test:1080",
    ):
        with monkeypatch.context() as mp_bad:
            _clear_proxy_env(mp_bad)
            with pytest.raises(ValueError) as exc_bad:
                build_colab_cli_env(ColabCliConfig(proxy_url=bad_proxy, auto_proxy=False))
            assert "CANARY_PW" not in str(exc_bad.value)
            assert "[REDACTED]" in str(exc_bad.value)

            mp_bad.setenv("COLAB_PROXY_URL", bad_proxy)
            with pytest.raises(ValueError) as exc_env:
                build_colab_cli_env(ColabCliConfig(auto_proxy=False))
            assert "CANARY_PW" not in str(exc_env.value)

            ok_bad, detail_bad = ColabCliSandbox.check_colab_available(
                ColabCliConfig(colab_binary=str(fake_bin), proxy_url=bad_proxy, auto_proxy=False)
            )
            assert ok_bad is False
            assert "CANARY_PW" not in detail_bad
            assert "only 'http://'" in detail_bad

            usage_bad = ColabCliSandbox.query_usage(
                ColabCliConfig(colab_binary=str(fake_bin), proxy_url=bad_proxy, auto_proxy=False)
            )
            assert usage_bad["ok"] is False and "CANARY_PW" not in str(usage_bad)
            who_bad = ColabCliSandbox.query_whoami(
                ColabCliConfig(colab_binary=str(fake_bin), proxy_url=bad_proxy, auto_proxy=False)
            )
            assert who_bad["ok"] is False and "CANARY_PW" not in str(who_bad)
            assert (
                ColabCliSandbox.stop_named_session(
                    ColabCliConfig(
                        colab_binary=str(fake_bin), proxy_url=bad_proxy, auto_proxy=False
                    ),
                    "rc-bad-proxy",
                )
                is False
            )

    # ------------------------------------------------------------------
    # R5-P1-8: C7a comma-in-username, C8a unknown auth scheme, C8b Digest spaced `=`,
    #          C9 double-encoded JSON tokens & backslash preservation, plus `_redact_proxy_url`
    # ------------------------------------------------------------------
    redaction_cases = [
        ("http://demo,user:CANARY@proxy.test:8080", "http://[REDACTED]@proxy.test:8080"),
        ("socks5h://u,1:SECRET@proxy.test:1080", "socks5h://[REDACTED]@proxy.test:1080"),
        (
            "http://example.test:8080,alice@example.test",
            "http://example.test:8080,alice@example.test",
        ),
        (
            "https://one.invalid,owner@example.invalid",
            "https://one.invalid,owner@example.invalid",
        ),
        (
            "http://demo,user:CANARY@proxy.test:8080,alice@example.test",
            "http://[REDACTED]@proxy.test:8080,alice@example.test",
        ),
        ("Authorization: PrivateToken DEMO_SECRET", "Authorization: [REDACTED]"),
        ("Proxy-Authorization: XCustom SECRET_TOKEN_123", "Proxy-Authorization: [REDACTED]"),
        ("Proxy-Authorization: XCustom c2VjcmV0==", "Proxy-Authorization: [REDACTED]"),
        (
            "Authorization: PrivateToken DEMO_SECRET status=401",
            "Authorization: [REDACTED] status=401",
        ),
        (
            "Authorization: sk-live_abc123.xyz status=401",
            "Authorization: [REDACTED] status=401",
        ),
        (
            'Authorization: Digest username = "demo", response = "DEMO_SECRET"',
            "Authorization: Digest [REDACTED]",
        ),
        (
            'Authorization: PrivateToken key=val, sig="DEMO_HMAC"',
            "Authorization: [REDACTED]",
        ),
        (
            json.dumps(json.dumps({"refresh_token": "DEMO_REFRESH"})),
            json.dumps(json.dumps({"refresh_token": "[REDACTED]"})),
        ),
        (
            r'\"X-Colab-Runtime-Proxy-Token\": \"DEMO_TOK\"',
            r'\"X-Colab-Runtime-Proxy-Token\": \"[REDACTED]\"',
        ),
        (
            json.dumps(json.dumps({"hdr": "Bearer DEMO_BEARER_123"})),
            json.dumps(json.dumps({"hdr": "Bearer [REDACTED]"})),
        ),
        (
            json.dumps(json.dumps({"url": "https://x.test/cb?access_token=DEMO_Q"})),
            json.dumps(json.dumps({"url": "https://x.test/cb?access_token=[REDACTED]"})),
        ),
    ]
    for raw_s, exp_s in redaction_cases:
        red1 = _redact_colab_secrets(raw_s)
        red2 = _redact_colab_secrets(red1)
        assert red1 == exp_s, f"Unexpected redaction: {raw_s!r} -> {red1!r} (expected {exp_s!r})"
        assert red2 == red1, f"Not idempotent: {red1!r} -> {red2!r}"

    # Verify double-encoded JSON remains valid double-encoded JSON after redaction
    dbl_in = json.dumps(
        json.dumps(
            {
                "refresh_token": "DEMO_REFRESH",
                "hdr": "Bearer DEMO_BEARER_123",
                "url": "https://x.test/cb?access_token=DEMO_Q",
            }
        )
    )
    dbl_parsed = json.loads(json.loads(_redact_colab_secrets(dbl_in)))
    assert dbl_parsed == {
        "refresh_token": "[REDACTED]",
        "hdr": "Bearer [REDACTED]",
        "url": "https://x.test/cb?access_token=[REDACTED]",
    }

    assert (
        _redact_proxy_url("http://demo,user:123,456@proxy.test:8080")
        == "http://[REDACTED]@proxy.test:8080"
    )
    assert (
        _redact_proxy_url("http://u:p@[::1]:7897?access_token=DEMO_TOK")
        == "http://[REDACTED]@[::1]:7897?access_token=[REDACTED]"
    )

    # ------------------------------------------------------------------
    # R5-P1-9: SIGTERM windows in `_ensure_session` (C1a, C1b, TimeoutExpired, non-zero cp_new)
    # ------------------------------------------------------------------
    def _run_armed_sigterm(fn: object) -> None:
        prev_h = signal.getsignal(signal.SIGTERM)
        try:
            signal.signal(
                signal.SIGTERM,
                lambda _s, _f: (_ for _ in ()).throw(SystemExit(143)),
            )
            with pytest.raises(SystemExit) as exc_s:
                fn()  # type: ignore[operator]
            assert exc_s.value.code == 143
        finally:
            signal.signal(signal.SIGTERM, prev_h)

    # C1a: SIGTERM during `cp_new.returncode == 0` registration MUST commit `_owns_session`
    #      and preserve tracking/ephemeral state file on stop failure
    sb_c1a = ColabCliSandbox(
        ColabCliConfig(colab_binary=str(fake_bin), keep_alive=False, auto_proxy=False),
        tmp_path / "w_r5_c1a",
    )
    assert sb_c1a._state_file is not None
    c1a_stops: list[str] = []

    def _c1a_run(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if sub_args[0] == "sessions":
            return subprocess.CompletedProcess(sub_args, 0, "", "")
        if sub_args[0] == "new":
            sess = sub_args[sub_args.index("-s") + 1]
            assert sb_c1a._state_file is not None
            sb_c1a._state_file.write_text(
                json.dumps({sess: {"endpoint": "m-r5-c1a"}}), encoding="utf-8"
            )
            return subprocess.CompletedProcess(sub_args, 0, "[colab] READY", "")
        if sub_args[0] == "stop":
            c1a_stops.append(sub_args[-1])
            return subprocess.CompletedProcess(sub_args, 1, "", "503 Service Unavailable")
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    orig_cap = sb_c1a._capture_session_endpoint

    def _c1a_cap(*a: object, **kw: object) -> str | None:
        os.kill(os.getpid(), signal.SIGTERM)
        return orig_cap(*a, **kw)  # type: ignore[arg-type]

    with monkeypatch.context() as mp_c1a:
        mp_c1a.setattr(sb_c1a, "_run_colab", _c1a_run)
        mp_c1a.setattr(sb_c1a, "_capture_session_endpoint", _c1a_cap)

        def _call_c1a() -> None:
            try:
                sb_c1a._ensure_session()
            finally:
                sb_c1a.close()

        _run_armed_sigterm(_call_c1a)
    assert len(c1a_stops) == 1
    assert len(sb_c1a._pending_stop_sessions) == 1
    assert sb_c1a._state_file.exists()
    sb_c1a._pending_stop_sessions.clear()

    # C1b: double-SIGTERM inside `_state_file_has_session` in `except BaseException:`
    sb_c1b = ColabCliSandbox(
        ColabCliConfig(colab_binary=str(fake_bin), keep_alive=False, auto_proxy=False),
        tmp_path / "w_r5_c1b",
    )
    assert sb_c1b._state_file is not None
    c1b_stops: list[str] = []

    def _c1b_run(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if sub_args[0] == "sessions":
            return subprocess.CompletedProcess(sub_args, 0, "", "")
        if sub_args[0] == "new":
            sess = sub_args[sub_args.index("-s") + 1]
            assert sb_c1b._state_file is not None
            sb_c1b._state_file.write_text(
                json.dumps({sess: {"endpoint": "m-r5-c1b"}}), encoding="utf-8"
            )
            raise SystemExit(143)
        if sub_args[0] == "stop":
            c1b_stops.append(sub_args[-1])
            return subprocess.CompletedProcess(sub_args, 1, "", "503 Service Unavailable")
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    orig_sf_has = colab_mod._state_file_has_session

    def _c1b_sf_has(sf: Path | None, s: str) -> bool:
        os.kill(os.getpid(), signal.SIGTERM)
        return orig_sf_has(sf, s)

    with monkeypatch.context() as mp_c1b:
        mp_c1b.setattr(sb_c1b, "_run_colab", _c1b_run)
        mp_c1b.setattr(colab_mod, "_state_file_has_session", _c1b_sf_has)

        def _call_c1b() -> None:
            try:
                sb_c1b._ensure_session()
            finally:
                sb_c1b.close()

        _run_armed_sigterm(_call_c1b)
    assert len(c1b_stops) == 1
    assert len(sb_c1b._pending_stop_sessions) == 1
    assert sb_c1b._state_file.exists()
    sb_c1b._pending_stop_sessions.clear()

    # Non-zero `cp_new` window: SIGTERM inside `_state_file_has_session` before reconcile
    sb_c1c = ColabCliSandbox(
        ColabCliConfig(colab_binary=str(fake_bin), keep_alive=False, auto_proxy=False),
        tmp_path / "w_r5_c1c",
    )
    assert sb_c1c._state_file is not None
    c1c_stops: list[str] = []

    def _c1c_run(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if sub_args[0] == "sessions":
            if sb_c1c._state_file is not None and sb_c1c._state_file.is_file():
                d = json.loads(sb_c1c._state_file.read_text(encoding="utf-8"))
                out = "".join(
                    f"[{k}] {v['endpoint']} | Hardware: A100 | Shape: STANDARD | Variant: GPU\n"
                    for k, v in d.items()
                )
                return subprocess.CompletedProcess(sub_args, 0, out, "")
            return subprocess.CompletedProcess(sub_args, 0, "", "")
        if sub_args[0] == "new":
            sess = sub_args[sub_args.index("-s") + 1]
            assert sb_c1c._state_file is not None
            sb_c1c._state_file.write_text(
                json.dumps({sess: {"endpoint": "m-r5-c1c"}}), encoding="utf-8"
            )
            return subprocess.CompletedProcess(sub_args, 1, "", "unexpected cli crash")
        if sub_args[0] == "stop":
            c1c_stops.append(sub_args[-1])
            return subprocess.CompletedProcess(sub_args, 1, "", "503 Service Unavailable")
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    with monkeypatch.context() as mp_c1c:
        mp_c1c.setattr(sb_c1c, "_run_colab", _c1c_run)
        mp_c1c.setattr(colab_mod, "_state_file_has_session", _c1b_sf_has)

        def _call_c1c() -> None:
            try:
                sb_c1c._ensure_session()
            finally:
                sb_c1c.close()

        _run_armed_sigterm(_call_c1c)
    assert len(c1c_stops) >= 1
    assert len(sb_c1c._pending_stop_sessions) == 1
    assert sb_c1c._state_file.exists()
    sb_c1c._pending_stop_sessions.clear()

    # ------------------------------------------------------------------
    # R5-P1-10: Rebound-safe stop across ALL 3 entry points, stale `_session_endpoints`
    #           clear before retry `colab new`, and non-`/unassign/` 404 safety
    # ------------------------------------------------------------------
    assert (
        _is_session_already_gone(
            "rc-1", "404 client error: not found for url: https://proxy.test/identity"
        )
        is False
    )
    assert (
        _is_session_already_gone(
            "rc-1", "404 not found for url: https://proxy.test/identity"
        )
        is False
    )
    assert (
        _is_session_already_gone(
            "rc-1",
            "404 client error: not found for url: https://colab.research.google.com/tun/m/unassign/m-s-1",
        )
        is True
    )
    assert (
        _is_session_already_gone(
            "rc-1",
            "colabrequesterror: failed to issue request get https://colab.research.google.com/tun/m/unassign/m-s-1: not found",
        )
        is True
    )
    assert _is_session_already_gone("rc-1", "[colab] session 'rc-1' not found.") is True
    assert _is_session_already_gone("rc-1", "[colab] no active sessions.") is True

    srv_fp = tmp_path / "r5_srv.json"
    shared_store_fp = tmp_path / "r5_shared_sessions.json"
    rebound_bin = tmp_path / "rebound_colab"
    rebound_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"SRV = pathlib.Path({str(srv_fp)!r})\n"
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
        "if sub == 'stop':\n"
        "    srv['stop_calls'].append(sess)\n"
        "    if sess in store:\n"
        "        ep = store[sess]['endpoint']\n"
        "        if ep in srv['live']: srv['live'].remove(ep)\n"
        "        store.pop(sess, None)\n"
        "        pathlib.Path(cfg).write_text(json.dumps(store))\n"
        "        SRV.write_text(json.dumps(srv))\n"
        "        sys.exit(0)\n"
        "    if sess in srv['live']:\n"
        "        srv['live'].remove(sess)\n"
        "        for k in [k for k, v in store.items() if isinstance(v, dict) and v.get('endpoint') == sess]:\n"
        "            store.pop(k, None)\n"
        "        pathlib.Path(cfg).write_text(json.dumps(store))\n"
        "        SRV.write_text(json.dumps(srv))\n"
        "        sys.exit(0)\n"
        "    SRV.write_text(json.dumps(srv))\n"
        "    sys.stderr.write(f\"[colab] Session '{sess}' not found.\\n\")\n"
        "    sys.exit(1)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    rebound_bin.chmod(0o755)

    for stop_mode in ("checked", "finalizer", "stop_named"):
        srv_fp.write_text(
            json.dumps({"live": ["m-owned", "m-manual"], "stop_calls": []}),
            encoding="utf-8",
        )
        shared_store_fp.write_text(
            json.dumps({"job": {"name": "job", "endpoint": "m-manual"}}),
            encoding="utf-8",
        )
        cfg_reb = ColabCliConfig(
            colab_binary=str(rebound_bin),
            state_file=str(shared_store_fp),
            auto_proxy=False,
            keep_alive=False,
        )
        if stop_mode == "checked":
            sb_reb = ColabCliSandbox(cfg_reb, tmp_path / f"w_reb_{stop_mode}")
            sb_reb._session_endpoints["job"] = "m-owned"
            assert sb_reb._stop_session_checked("job") is True
        elif stop_mode == "finalizer":
            sb_reb = ColabCliSandbox(cfg_reb, tmp_path / f"w_reb_{stop_mode}")
            sb_reb._active_session = "job"
            sb_reb._owns_session = True
            sb_reb._session_endpoints["job"] = "m-owned"
            _finalize_colab_cli_state(sb_reb._cleanup_state)
        else:
            assert (
                ColabCliSandbox.stop_named_session(
                    cfg_reb, "job", fallback_endpoint="m-owned"
                )
                is True
            )
        srv_after = json.loads(srv_fp.read_text(encoding="utf-8"))
        store_after = json.loads(shared_store_fp.read_text(encoding="utf-8"))
        assert srv_after["live"] == ["m-manual"], f"{stop_mode}: {srv_after}"
        assert srv_after["stop_calls"] == ["m-owned"], f"{stop_mode}: {srv_after}"
        assert store_after == {"job": {"name": "job", "endpoint": "m-manual"}}

    # Stale `_session_endpoints` from reconciled attempt 1 MUST be cleared before attempt 2 `colab new`
    sb_stale = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            gpu="H100",
            gpu_fallbacks=("A100",),
            high_mem=False,
            keep_alive=False,
            auto_proxy=False,
        ),
        tmp_path / "w_r5_stale_ep",
    )
    stale_attempt = {"n": 0}

    def _stale_run_colab(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if sub_args[0] == "sessions":
            if stale_attempt["n"] == 1:
                return subprocess.CompletedProcess(
                    sub_args, 0, "[rc-reuse] m-ep1 | Hardware: H100 | Shape: STANDARD | Variant: GPU\n", ""
                )
            return subprocess.CompletedProcess(sub_args, 0, "", "")
        if sub_args[0] == "new":
            stale_attempt["n"] += 1
            if stale_attempt["n"] == 1:
                assert sb_stale._state_file is not None
                sb_stale._state_file.write_text(
                    json.dumps({"rc-reuse": {"endpoint": "m-ep1"}}), encoding="utf-8"
                )
                raise subprocess.TimeoutExpired(sub_args, 180)
            # Attempt 2 succeeds without writing state file or sessions output -> stale m-ep1 MUST be gone!
            assert sb_stale._state_file is not None
            sb_stale._state_file.write_text("{}", encoding="utf-8")
            return subprocess.CompletedProcess(sub_args, 0, "[colab] READY", "")
        if sub_args[0] == "stop":
            if sb_stale._state_file is not None:
                sb_stale._state_file.write_text("{}", encoding="utf-8")
            return subprocess.CompletedProcess(sub_args, 0, "[colab] Session terminated.", "")
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    with monkeypatch.context() as mp_st:
        mp_st.setattr(sb_stale, "_run_colab", _stale_run_colab)
        mp_st.setattr(
            sb_stale, "_fresh_session_name", lambda exclude=frozenset(): "rc-reuse"
        )
        assert sb_stale._ensure_session() == "rc-reuse"
        assert (
            sb_stale._session_endpoints.get("rc-reuse") is None
        ), f"Stale attempt-1 endpoint survived into attempt 2: {sb_stale._session_endpoints}"
        sb_stale.close()

    # ------------------------------------------------------------------
    # Review hardening (Round 6): malformed-bracket proxy URLs, invalid ports,
    # empty-host ALL_PROXY, digit-comma / `@`+comma / IPv6 / CSV free-text proxies,
    # unknown-scheme single-k=v / spaced-`=` / multi-token / slash / colon auth headers,
    # double-encoded auth header JSON validity, and triple-encoded JSON secrets
    # ------------------------------------------------------------------
    assert (
        _redact_proxy_url("https://user:p]a[ss@proxy.test:8443")
        == "https://[REDACTED]@proxy.test:8443"
    )
    assert (
        _redact_proxy_url("https://user:SECRET@[::1]:bad")
        == "https://[REDACTED]@[::1]:bad"
    )
    with monkeypatch.context() as mp_p7:
        _clear_proxy_env(mp_p7)
        mp_p7.setenv("ALL_PROXY", "http://")
        env_empty_http = build_colab_cli_env(ColabCliConfig(auto_proxy=False))
        assert "HTTPS_PROXY" not in env_empty_http
        assert "https_proxy" not in env_empty_http
        mp_p7.delenv("ALL_PROXY", raising=False)
        mp_p7.setenv("COLAB_PROXY_URL", "https://user:p]a[ss@proxy.test:8443")
        with pytest.raises(ValueError) as exc_brk:
            build_colab_cli_env(ColabCliConfig(auto_proxy=False))
        assert "p]a[ss" not in str(exc_brk.value) and "[REDACTED]" in str(exc_brk.value)
        mp_p7.setenv("COLAB_PROXY_URL", "http://proxy.test:notaport")
        with pytest.raises(ValueError):
            build_colab_cli_env(ColabCliConfig(auto_proxy=False))

    extra_redaction_cases = [
        ("http://user:123,abc@proxy.test:8080", "http://[REDACTED]@proxy.test:8080"),
        ("http://user:123,abc@proxy.test", "http://[REDACTED]@proxy.test"),
        ("http://user:p@ss,word@proxy.test:8080", "http://[REDACTED]@proxy.test:8080"),
        ("http://u,1:123,SECRET@proxy.test:8080", "http://[REDACTED]@proxy.test:8080"),
        (
            "http://u1:SEC1@proxy1:8080,http://u2:SEC2@proxy2:8080",
            "http://[REDACTED]@proxy1:8080,http://[REDACTED]@proxy2:8080",
        ),
        ("http://u:SEC_V6@[::1]:8080", "http://[REDACTED]@[::1]:8080"),
        ("Authorization: XCustom token=DEMO_SECRET", "Authorization: [REDACTED]"),
        ('Authorization: XCustom response="DEMO_SECRET"', "Authorization: [REDACTED]"),
        ('Authorization: XCustom key = "DEMO_SECRET"', "Authorization: [REDACTED]"),
        ("Authorization: PrivateToken abc=def==", "Authorization: [REDACTED]"),
        ("Authorization: PrivateToken sig=DEMO_SECRET_XYZ", "Authorization: [REDACTED]"),
        ("Authorization: PrivateToken DEMO_PART1 DEMO_PART2", "Authorization: [REDACTED]"),
        ("Authorization: X-Custom/1.0 DEMO_SECRET", "Authorization: [REDACTED]"),
        ("Authorization: PrivateToken user:DEMO_PASS", "Authorization: [REDACTED]"),
        (
            "Authorization: PrivateToken DEMO_SEC status=401 Proxy-Authorization: Basic dXNlcjpwYXNz==",
            "Authorization: [REDACTED] status=401 Proxy-Authorization: Basic [REDACTED]",
        ),
        (
            "Authorization: PrivateToken DEMO_SEC http://proxy:8080",
            "Authorization: [REDACTED] http://proxy:8080",
        ),
        (
            "Authorization: PrivateToken DEMO_SEC X-Request-Id: 123",
            "Authorization: [REDACTED] X-Request-Id: 123",
        ),
        (
            json.dumps(json.dumps({"header": "Authorization: Bearer DEMO_SECRET"})),
            json.dumps(json.dumps({"header": "Authorization: Bearer [REDACTED]"})),
        ),
        (
            json.dumps(json.dumps({"header": "Authorization: PrivateToken DEMO_SECRET"})),
            json.dumps(json.dumps({"header": "Authorization: [REDACTED]"})),
        ),
        (
            json.dumps(
                json.dumps(
                    {"header": "Authorization: Digest username=demo, response=DEMO_SECRET"}
                )
            ),
            json.dumps(json.dumps({"header": "Authorization: Digest [REDACTED]"})),
        ),
        (
            json.dumps(json.dumps(json.dumps({"refresh_token": "DEMO_TRIPLE"}))),
            json.dumps(json.dumps(json.dumps({"refresh_token": "[REDACTED]"}))),
        ),
        (
            json.dumps(json.dumps({"proxy": "http://u:DEMO_P@proxy.test:8080"})),
            json.dumps(json.dumps({"proxy": "http://[REDACTED]@proxy.test:8080"})),
        ),
    ]
    for raw_s, exp_s in extra_redaction_cases:
        red1 = _redact_colab_secrets(raw_s)
        red2 = _redact_colab_secrets(red1)
        assert red1 == exp_s, f"Unexpected redaction: {raw_s!r} -> {red1!r} (expected {exp_s!r})"
        assert red2 == red1, f"Not idempotent: {red1!r} -> {red2!r}"


def test_r6_p1_colab_unassign_404_proxy_url_and_quoted_scoped_secret_redaction() -> None:
    """Round 7 regressions for `R6-P1-9`, `R6-P1-10`, and `R6-P1-11` in `colab_cli_sandbox.py`."""
    from researchclaw.experiment.colab_cli_sandbox import (
        _is_session_already_gone,
        _redact_colab_secrets,
        _redact_proxy_url,
    )

    # R6-P1-9: Proxy tunnel 404 and non-404 errors containing bare 404 on `/unassign/` MUST return False
    for not_gone_msg in (
        "Max retries exceeded with url: /tun/m/unassign/m-owned "
        "(Caused by ProxyError('Unable to connect to proxy', OSError('Tunnel connection failed: 404 Not Found')))",
        "503 Service Unavailable for url: https://colab.research.google.com/tun/m/unassign/m-owned (elapsed 404 ms)",
        "500 Internal Server Error for url: https://colab.research.google.com/tun/m/unassign/m-owned (body 404 bytes)",
        "HTTPSConnectionPool: Read timed out. (read timeout=404) url: /tun/m/unassign/m-owned",
        "500 Internal Server Error for url: https://colab.research.google.com/tun/m/unassign/m-owned, content-length: 404",
    ):
        assert _is_session_already_gone("m-owned", not_gone_msg.lower()) is False, not_gone_msg
        assert _is_session_already_gone("m-owned", not_gone_msg) is False, not_gone_msg

    # Genuine `/unassign/` 404 / `: not found` messages still return True
    for gone_msg in (
        "404 Client Error: Not Found for url: https://colab.research.google.com/tun/m/unassign/m-owned",
        "ColabRequestError: failed to issue request GET https://colab.research.google.com/tun/m/unassign/m-owned: Not Found",
        "HTTP 404 for url: https://colab.research.google.com/tun/m/unassign/m-owned",
        "https://colab.research.google.com/tun/m/unassign/m-owned: 404",
    ):
        assert _is_session_already_gone("rc-1", gone_msg.lower()) is True, gone_msg

    # R6-P1-10: Scheme-less and protocol-relative proxy URLs redact credentials completely
    for raw_proxy, exp_proxy in (
        ("analyst:EXAMPLE_SECRET@proxy.example:3128", "[REDACTED]@proxy.example:3128"),
        ("//analyst:EXAMPLE_SECRET@proxy.example:3128", "//[REDACTED]@proxy.example:3128"),
        ("analyst:EX]AM[PLE_SECRET@proxy.example:3128", "[REDACTED]@proxy.example:3128"),
        (
            "analyst:EXAMPLE_SECRET@proxy.example:3128?next=http://foo",
            "[REDACTED]@proxy.example:3128?next=http://foo",
        ),
        ("://analyst:EXAMPLE_SECRET@proxy.example:3128", "://[REDACTED]@proxy.example:3128"),
    ):
        red_p = _redact_proxy_url(raw_proxy)
        assert red_p == exp_proxy, f"{raw_proxy!r} -> {red_p!r}"
        assert _redact_proxy_url(red_p) == red_p

    # R6-P1-11: Quoted `\/` / `&` / `;` / `,` secrets, double/triple-encoded JSON, and
    # `runtimeProxyInfo.token` / `connectionInfo.token` without touching ML metrics
    secret_cases = [
        (r'{"refresh_token":"1\/\/EXAMPLE_REFRESH"}', '{"refresh_token":"[REDACTED]"}'),
        ('{"client_secret":"left&EXAMPLE_SUFFIX"}', '{"client_secret":"[REDACTED]"}'),
        (
            "{'X-Colab-Runtime-Proxy-Token': 'RP_SECRET_123&part2'}",
            "{'X-Colab-Runtime-Proxy-Token': '[REDACTED]'}",
        ),
        (
            '{"runtimeProxyInfo":{"url":"https://x.colab.dev","token":"EXAMPLE_RUNTIME","tokenExpiresInSeconds":3600}}',
            '{"runtimeProxyInfo":{"url":"https://x.colab.dev","token":"[REDACTED]","tokenExpiresInSeconds":3600}}',
        ),
        (
            '{"runtimes":[{"connectionInfo":{"expireTime":"2026-01-01","url":"https://x","token":"PUB_CONN_SECRET"}}]}',
            '{"runtimes":[{"connectionInfo":{"expireTime":"2026-01-01","url":"https://x","token":"[REDACTED]"}}]}',
        ),
        (
            '{"runtimeProxyInfo":{"token":"FIRST_TOK","url":"https://x"}}',
            '{"runtimeProxyInfo":{"token":"[REDACTED]","url":"https://x"}}',
        ),
        (
            '{"runtimeProxyInfo":{"meta":{"a":1},"token":"NESTED_TOK","url":"https://x"}}',
            '{"runtimeProxyInfo":{"meta":{"a":1},"token":"[REDACTED]","url":"https://x"}}',
        ),
        (
            r'\"refresh_token\":\"1\\\/\\\/EXAMPLE_REFRESH\"',
            r'\"refresh_token\":\"[REDACTED]\"',
        ),
        (
            json.dumps(r'{"refresh_token":"1\/\/EXAMPLE_REFRESH"}'),
            json.dumps('{"refresh_token":"[REDACTED]"}'),
        ),
        (
            json.dumps(
                json.dumps({"runtimeProxyInfo": {"url": "https://x", "token": "DBL_RT_TOK"}})
            ),
            json.dumps(
                json.dumps({"runtimeProxyInfo": {"url": "https://x", "token": "[REDACTED]"}})
            ),
        ),
        (
            json.dumps(json.dumps(json.dumps({"refresh_token": "1\\/a&b", "other": "keep"}))),
            json.dumps(
                json.dumps(json.dumps({"refresh_token": "[REDACTED]", "other": "keep"}))
            ),
        ),
        # Unrelated ML metrics with `"token"` remain intact
        (
            '{"runtimeProxyInfo":{"token":"SEC_1"},"metrics":{"token":42,"tokens":500,"token_loss":0.12}}',
            '{"runtimeProxyInfo":{"token":"[REDACTED]"},"metrics":{"token":42,"tokens":500,"token_loss":0.12}}',
        ),
    ]
    for raw_s, exp_s in secret_cases:
        r1 = _redact_colab_secrets(raw_s)
        r2 = _redact_colab_secrets(r1)
        assert r1 == exp_s, f"Unexpected redaction: {raw_s!r} -> {r1!r} (expected {exp_s!r})"
        assert r2 == r1, f"Not idempotent: {r1!r} -> {r2!r}"

    dbl_raw = json.dumps(r'{"refresh_token":"1\/\/EXAMPLE_REFRESH","client_secret":"left&right"}')
    assert json.loads(json.loads(_redact_colab_secrets(dbl_raw))) == {
        "refresh_token": "[REDACTED]",
        "client_secret": "[REDACTED]",
    }

    # Additional adversarial regressions for R6-P1-9, R6-P1-10, and R6-P1-11:
    # (a) Non-requests proxy/transport errors and 5xx responses with 404 tokens MUST return False
    for adv_not_gone in (
        "Proxy tunnel failed: 404 Not Found for url: /tun/m/unassign/m-owned",
        "ConnectError: failed to connect to proxy (404 Not Found) for url: /tun/m/unassign/m-owned",
        "SSLError: [SSL: CERTIFICATE_VERIFY_FAILED] error 404 for url: /tun/m/unassign/m-owned",
        "404 requests failed: 503 Service Unavailable for url: /tun/m/unassign/m-owned",
        "500 Internal Server Error for url: https://colab.research.google.com/tun/m/unassign/m-owned (backend error: 404 retries)",
        "502 Bad Gateway for url: https://colab.research.google.com/tun/m/unassign/m-owned: Not Found",
    ):
        assert _is_session_already_gone("m-owned", adv_not_gone.lower()) is False, adv_not_gone
    for adv_gone in (
        "HTTP status 404 for url: https://colab.research.google.com/tun/m/unassign/m-owned",
        "status code 404 for url: https://colab.research.google.com/tun/m/unassign/m-owned",
        "404: Not Found for url: https://colab.research.google.com/tun/m/unassign/m-owned",
    ):
        assert _is_session_already_gone("rc-1", adv_gone.lower()) is True, adv_gone

    # (b) Unescaped `/`, `?`, `#` inside proxy passwords redact cleanly while keeping benign query emails intact
    for raw_p, exp_p in (
        ("http://analyst:p/a?s#s@proxy.example:3128", "http://[REDACTED]@proxy.example:3128"),
        ("analyst:EX/AM?PLE#SECRET@proxy.example:3128", "[REDACTED]@proxy.example:3128"),
        ("//analyst:sec/ret@proxy.example:3128/path", "//[REDACTED]@proxy.example:3128/path"),
        ("user:p?secret@proxy.example:3128", "[REDACTED]@proxy.example:3128"),
        (
            "http://user:p/a@b@proxy.example:3128/path?email=alice@example.com",
            "http://[REDACTED]@proxy.example:3128/path?email=alice@example.com",
        ),
        ("analyst:1234/5678@proxy.example:3128", "[REDACTED]@proxy.example:3128"),
        (
            "https://proxy.example:3128/path?email=alice@example.com",
            "https://proxy.example:3128/path?email=alice@example.com",
        ),
        (
            "http://proxy/path?email=alice@example.com",
            "http://proxy/path?email=alice@example.com",
        ),
        (
            "http://myproxy:3128/path?email=alice@example.com",
            "http://myproxy:3128/path?email=alice@example.com",
        ),
    ):
        red_p = _redact_proxy_url(raw_p)
        assert red_p == exp_p, f"{raw_p!r} -> {red_p!r}"
        assert _redact_proxy_url(red_p) == red_p

    # (c) Double/triple-encoded runtimeProxyInfo with `}` or `'` inside values, truncated embedded JSON, and `\/` query tokens
    dbl_brace = json.dumps(
        '{"runtimeProxyInfo":{"url":"https://x.colab.dev","note":"has } brace","token":"EXAMPLE_RUNTIME"}}'
    )
    red_db = _redact_colab_secrets(dbl_brace)
    assert json.loads(json.loads(red_db))["runtimeProxyInfo"]["token"] == "[REDACTED]"
    assert _redact_colab_secrets(red_db) == red_db

    dbl_apos = json.dumps(
        '{"runtimeProxyInfo":{"url":"https://x.colab.dev","note":"it\'s ok","token":"EXAMPLE_RUNTIME"},"metrics":{"token":"ML_METRIC_KEEP"}}'
    )
    red_da = _redact_colab_secrets(dbl_apos)
    parsed_da = json.loads(json.loads(red_da))
    assert parsed_da["runtimeProxyInfo"]["token"] == "[REDACTED]"
    assert parsed_da["metrics"]["token"] == "ML_METRIC_KEEP"

    trunc_outer = json.dumps(
        {"log": '{"runtimeProxyInfo":{"token":"TRUNC_SECRET', "metrics": {"token": "KEEP_ME"}}
    )
    red_to = _redact_colab_secrets(trunc_outer)
    parsed_to = json.loads(red_to)
    assert "TRUNC_SECRET" not in parsed_to["log"]
    assert parsed_to["metrics"]["token"] == "KEEP_ME"

    trp_brace = json.dumps(
        json.dumps(
            '{"runtimeProxyInfo":{"url":"https://x.colab.dev","note":"has } brace","token":"TRIPLE_RUNTIME"}}'
        )
    )
    red_tb = _redact_colab_secrets(trp_brace)
    assert json.loads(json.loads(json.loads(red_tb)))["runtimeProxyInfo"]["token"] == "[REDACTED]"

    for q_raw, q_exp in (
        (
            r'{"url":"https://x.colab.dev/?token=1\/2\/SECRET_TAIL"}',
            '{"url":"https://x.colab.dev/?token=[REDACTED]"}',
        ),
        (
            json.dumps(r'{"url":"https://x.colab.dev/?token=1\/2\/SECRET_TAIL"}'),
            json.dumps('{"url":"https://x.colab.dev/?token=[REDACTED]"}'),
        ),
    ):
        red_q = _redact_colab_secrets(q_raw)
        assert red_q == q_exp, f"{q_raw!r} -> {red_q!r}"
        assert _redact_colab_secrets(red_q) == red_q


def test_r7_p1_colab_redaction_brace_unassign_and_proxy_url_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 8 regressions for `R7-P1-1`..`R7-P1-5` in `colab_cli_sandbox.py`."""
    from researchclaw.experiment.colab_cli_sandbox import (
        _is_session_already_gone,
        _redact_colab_secrets,
        _redact_proxy_url,
        build_colab_cli_env,
    )
    from researchclaw.experiment.sandbox import parse_metrics

    # R7-P1-1: Truncated double/triple-encoded JSON secrets redact cleanly, stay valid JSON,
    # remain idempotent, and do not catastrophically backtrack on 500+ backslashes.
    trunc_dbl = json.dumps({"body": '{"access_token":"ya29.EXAMPLE_ONLY', "status": 500})
    red_td = _redact_colab_secrets(trunc_dbl)
    assert "ya29.EXAMPLE_ONLY" not in red_td
    assert json.loads(red_td) == {"body": '{"access_token":"[REDACTED]', "status": 500}
    assert _redact_colab_secrets(red_td) == red_td

    trunc_trp = json.dumps(trunc_dbl)
    red_tt = _redact_colab_secrets(trunc_trp)
    assert "ya29.EXAMPLE_ONLY" not in red_tt
    assert json.loads(json.loads(red_tt)) == {
        "body": '{"access_token":"[REDACTED]',
        "status": 500,
    }
    assert _redact_colab_secrets(red_tt) == red_tt

    for raw_inner in (
        '{"access_token":"ya29.SEC\\',
        '{"access_token":"ya29.SEC\\\\',
        '{"access_token":"ya29.SEC\\"mid',
        '{"access_token":"ya29.SEC\\\\\\"mid',
    ):
        d1 = json.dumps({"body": raw_inner, "status": 500})
        rd1 = _redact_colab_secrets(d1)
        assert "SEC" not in rd1
        assert json.loads(rd1)["status"] == 500
        assert _redact_colab_secrets(rd1) == rd1

        d2 = json.dumps(d1)
        rd2 = _redact_colab_secrets(d2)
        assert "SEC" not in rd2
        assert json.loads(json.loads(rd2))["status"] == 500
        assert _redact_colab_secrets(rd2) == rd2

    for val in ("ya29.SEC", 'a"b', "a\\", "a\\\\", 'a\\"b'):
        for depth in (1, 2, 3):
            enc = json.dumps({"access_token": val, "keep": "ok"})
            for _ in range(depth - 1):
                enc = json.dumps(enc)
            red = _redact_colab_secrets(enc)
            assert _redact_colab_secrets(red) == red
            dec = red
            for _ in range(depth):
                dec = json.loads(dec)
            assert dec == {"access_token": "[REDACTED]", "keep": "ok"}

    for bs_count in (500, 501, 502, 503, 507):
        for prefix, suffix in (
            (r'\"access_token\":\"a', '"'),
            (r'\"access_token\":\"a', r'\"'),
            (r'\"access_token\":\"a', "x"),
            (r'\\\"access_token\\\":\\\"a', '"'),
            (r'\\\"access_token\\\":\\\"a', r'\"'),
            (r'\\\"access_token\\\":\\\"a', r'\\\"'),
            (r'\\\"access_token\\\":\\\"a', "x"),
        ):
            payload = prefix + ("\\" * bs_count) + suffix
            t0 = time.perf_counter()
            out = _redact_colab_secrets(payload)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert elapsed_ms < 5.0, f"Slow regex ({elapsed_ms:.2f}ms) on {bs_count} backslashes"
            assert "[REDACTED]" in out

    # R7-P1-2: Quoted secret key with unquoted value redacts cleanly and idempotently.
    for raw_k, exp_k in (
        ('"client_secret": SECRET123', '"client_secret": [REDACTED]'),
        (
            "'X-Colab-Runtime-Proxy-Token': RP_SECRET_999",
            "'X-Colab-Runtime-Proxy-Token': [REDACTED]",
        ),
        ('"access_token": SECRET_VAL', '"access_token": [REDACTED]'),
        (r'\"refresh_token\": 1//ABC_SECRET', r'\"refresh_token\": [REDACTED]'),
    ):
        red_k = _redact_colab_secrets(raw_k)
        assert red_k == exp_k, f"{raw_k!r} -> {red_k!r}"
        assert _redact_colab_secrets(red_k) == red_k

    # R7-P1-3: Unclosed runtimeProxyInfo/connectionInfo preserves following ML `token:` metrics;
    # triple-encoded truncation preserves valid double-encoded JSON; multiline objects still redact.
    for unclosed_raw in (
        json.dumps({"runtimeProxyInfo": {"token": "SAMPLE_ONLY"}})[:-2]
        + "\ncondition=baseline token: 256\nloss: 0.32",
        json.dumps({"runtimeProxyInfo": {"token": "SAMPLE_ONLY"}})[:-3]
        + "\ncondition=baseline token: 256\nloss: 0.32",
        json.dumps({"connectionInfo": {"token": "SAMPLE_ONLY"}})[:-2]
        + "\r\n\r\ncondition=baseline token: 256\r\nloss: 0.32",
        "{'runtimeProxyInfo': {'token': 'SAMPLE_ONLY'\ncondition=baseline token: 256\nloss: 0.32",
    ):
        red_u = _redact_colab_secrets(unclosed_raw)
        assert "SAMPLE_ONLY" not in red_u
        assert parse_metrics(red_u) == {
            "baseline/token": 256.0,
            "token": 256.0,
            "loss": 0.32,
        }

    multiline_valid = json.dumps(
        {
            "runtimeProxyInfo": {
                "url": "https://x.colab.dev",
                "ports": [8080, 8081],
                "token": "ML_SECRET",
            },
            "metrics": {"token": 256},
        },
        indent=2,
    )
    red_ml = _redact_colab_secrets(multiline_valid)
    assert json.loads(red_ml)["runtimeProxyInfo"]["token"] == "[REDACTED]"
    assert json.loads(red_ml)["metrics"]["token"] == 256

    trp_rt_trunc = json.dumps(
        json.dumps({"body": '{"runtimeProxyInfo":{"token":"SAMPLE_SECRET', "status": 500})
    )
    red_trp_rt = _redact_colab_secrets(trp_rt_trunc)
    assert "SAMPLE_SECRET" not in red_trp_rt
    assert json.loads(json.loads(red_trp_rt)) == {
        "body": '{"runtimeProxyInfo":{"token":"[REDACTED]',
        "status": 500,
    }
    assert _redact_colab_secrets(red_trp_rt) == red_trp_rt

    # R7-P1-4: Valid session names containing transport tokens do not falsely veto already-gone,
    # while a session named `timeout` hitting a real transport error still returns False.
    for sname in ("timeout-study", "rc-socks-exp", "sslerror-run", "timeout"):
        gone_out = (
            f"[colab] Stopping session '{sname}'...\n"
            "Error: failed to issue request GET https://colab.research.google.com/tun/m/unassign/m-s-example: Not Found"
        )
        assert _is_session_already_gone(sname, gone_out.lower()) is True, sname
        assert _is_session_already_gone(sname, gone_out) is True, sname

    for real_transport_err in (
        "[colab] Stopping session 'timeout'...\nHTTPSConnectionPool: ReadTimeoutError url: /tun/m/unassign/m-s-example: Not Found",
        "[colab] Stopping session 'timeout'...\nProxyError('Unable to connect to proxy') url: /tun/m/unassign/m-s-example: Not Found",
        "[colab] Stopping session 'timeout'...\nOSError('timeout') url: /tun/m/unassign/m-s-example: Not Found",
        "[colab] Stopping session '404-not-found'...\nError stopping session '404-not-found' url: /tun/m/unassign/m-s-example",
    ):
        sname = real_transport_err.split("'")[1]
        assert _is_session_already_gone(sname, real_transport_err.lower()) is False, (
            sname,
            real_transport_err,
        )

    # R7-P1-5: All 5 malformed/non-standard proxy URL leak shapes redact completely while
    # preserving benign query-email URLs and idempotency.
    proxy_cases = [
        ("http://user:EXAMPLE/SEC@proxy", "http://[REDACTED]@proxy"),
        ("//user:EXAMPLE/SEC@proxy", "//[REDACTED]@proxy"),
        ("user:EXAMPLE/SEC@proxy", "[REDACTED]@proxy"),
        (
            "http://CORP/alice:EXAMPLE_SEC@proxy.corp.com:8080",
            "http://[REDACTED]@proxy.corp.com:8080",
        ),
        (
            "socks5://CORP/alice:EXAMPLE_SEC@proxy.corp.com:8080",
            "socks5://[REDACTED]@proxy.corp.com:8080",
        ),
        (
            "http://CORP/alice:EXAMPLE_SEC@proxy.corp.com",
            "http://[REDACTED]@proxy.corp.com",
        ),
        (
            "http://alice.smith:1234/EXAMPLE_SEC@proxy.corp.com:8080",
            "http://[REDACTED]@proxy.corp.com:8080",
        ),
        (
            "https://alice.smith:1234/EXAMPLE_SEC@proxy.corp.com:8080",
            "https://[REDACTED]@proxy.corp.com:8080",
        ),
        (
            "http://alice.smith:1234?EXAMPLE_SEC@proxy.corp.com:8080",
            "http://[REDACTED]@proxy.corp.com:8080",
        ),
        (
            "http://alice.smith:1234/EXAMPLE_SEC@proxy.corp.com",
            "http://[REDACTED]@proxy.corp.com",
        ),
        (
            "http://user:p@a.b/EXAMPLE_SEC@proxy.corp.com:8080",
            "http://[REDACTED]@proxy.corp.com:8080",
        ),
        (
            "http://user:p@a.b/EXAMPLE_SEC@proxy.corp.com",
            "http://[REDACTED]@proxy.corp.com",
        ),
        (
            "http://user:p@a.b/EXAMPLE_SEC@proxy.corp.com:8080/path?email=alice@example.com",
            "http://[REDACTED]@proxy.corp.com:8080/path?email=alice@example.com",
        ),
        (
            "http://user:1234/EXAMPLE_SEC@proxy.corp.com",
            "http://[REDACTED]@proxy.corp.com",
        ),
        (
            "http://user:p/a@b@proxy.example:3128/path?email=alice@example.com",
            "http://[REDACTED]@proxy.example:3128/path?email=alice@example.com",
        ),
        (
            "http://user:p@a.b/path?email=alice@example.com",
            "http://[REDACTED]@a.b/path?email=alice@example.com",
        ),
        (
            "http://myproxy:3128/path?email=alice@example.com",
            "http://myproxy:3128/path?email=alice@example.com",
        ),
        (
            "https://proxy.example:3128/path?email=alice@example.com",
            "https://proxy.example:3128/path?email=alice@example.com",
        ),
        (
            "http://proxy/path?email=alice@example.com",
            "http://proxy/path?email=alice@example.com",
        ),
        (
            "http://proxy.corp.com/path?email=alice@example.com",
            "http://proxy.corp.com/path?email=alice@example.com",
        ),
        (
            "http://myproxy:3128/path?a=1&email=alice@example.com",
            "http://myproxy:3128/path?a=1&email=alice@example.com",
        ),
        (
            "http://[REDACTED]@proxy.corp.com/path?email=alice@example.com",
            "http://[REDACTED]@proxy.corp.com/path?email=alice@example.com",
        ),
        (
            "http://[REDACTED]@proxy.example:3128/path?email=alice@example.com",
            "http://[REDACTED]@proxy.example:3128/path?email=alice@example.com",
        ),
    ]
    for raw_p, exp_p in proxy_cases:
        red_p = _redact_proxy_url(raw_p)
        assert red_p == exp_p, f"{raw_p!r} -> {red_p!r} (expected {exp_p!r})"
        assert _redact_proxy_url(red_p) == red_p, f"Not idempotent: {red_p!r}"

    # Verify check_colab_available / build_colab_cli_env never leak credentials for all 5 shapes
    fake_bin = tmp_path / "fake_colab_r7_p1_5"
    fake_bin.write_text("#!/bin/sh\necho '0 active sessions'\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    for k in (
        "COLAB_PROXY_URL",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "HTTP_PROXY",
        "http_proxy",
    ):
        monkeypatch.delenv(k, raising=False)
    for leak_proxy in (
        "http://user:EXAMPLE/SEC@proxy",
        "//user:EXAMPLE/SEC@proxy",
        "user:EXAMPLE/SEC@proxy",
        "http://CORP/alice:EXAMPLE_SEC@proxy.corp.com:8080",
        "socks5://CORP/alice:EXAMPLE_SEC@proxy.corp.com:8080",
        "http://alice.smith:1234/EXAMPLE_SEC@proxy.corp.com:8080",
        "https://alice.smith:1234/EXAMPLE_SEC@proxy.corp.com:8080",
        "http://user:p@a.b/EXAMPLE_SEC@proxy.corp.com:8080",
        "http://user:1234/EXAMPLE_SEC@proxy.corp.com",
    ):
        cfg = ColabCliConfig(
            colab_binary=str(fake_bin), proxy_url=leak_proxy, auto_proxy=False
        )
        ok_p, detail_p = ColabCliSandbox.check_colab_available(cfg)
        assert "EXAMPLE" not in detail_p and "SEC" not in detail_p, (
            leak_proxy,
            ok_p,
            detail_p,
        )
        if not ok_p:
            with pytest.raises(ValueError) as exc_p:
                build_colab_cli_env(cfg)
            assert "EXAMPLE" not in str(exc_p.value) and "SEC" not in str(exc_p.value)

    # Additional Round 8 hardening regressions:
    # (a) Single-encoded truncated trailing backslash & 4-level JSON encoding
    for trunc_single, sec_tok in (
        ('{"access_token":"ya29.SEC\\', "ya29.SEC"),
        ('{"access_token":"ya29.SEC\\\n', "ya29.SEC"),
        ("{'access_token':'ya29.SEC\\", "ya29.SEC"),
        ('{"runtimeProxyInfo":{"token":"SAMPLE_SEC\\', "SAMPLE_SEC"),
    ):
        red_ts = _redact_colab_secrets(trunc_single)
        assert sec_tok not in red_ts, (trunc_single, red_ts)
        assert _redact_colab_secrets(red_ts) == red_ts

    enc4 = json.dumps(
        json.dumps(json.dumps(json.dumps({"access_token": "ya29.SEC4", "keep": "ok"})))
    )
    red4 = _redact_colab_secrets(enc4)
    assert "ya29.SEC4" not in red4
    assert json.loads(json.loads(json.loads(json.loads(red4)))) == {
        "access_token": "[REDACTED]",
        "keep": "ok",
    }
    assert _redact_colab_secrets(red4) == red4

    # (b) Unclosed `runtimeProxyInfo` ending in `,` must not corrupt a following JSON metric line
    # while preserving valid multiline lists-of-dicts inside `runtimeProxyInfo`.
    unclosed_json_metric = (
        '{"runtimeProxyInfo": {"token": "SAMPLE_ONLY",\n'
        '{"event": "metric", "token": 256}\n'
    )
    assert _redact_colab_secrets(unclosed_json_metric) == (
        '{"runtimeProxyInfo": {"token": "[REDACTED]",\n'
        '{"event": "metric", "token": 256}\n'
    )
    multiline_arr_info = (
        '{\n  "runtimeProxyInfo": {\n    "endpoints": [\n'
        '      {"url": "a"},\n      {"url": "b"}\n    ],\n'
        '    "token": "SAMPLE_ARR_SECRET"\n  }\n}\ncondition=baseline token: 256\n'
    )
    red_arr_info = _redact_colab_secrets(multiline_arr_info)
    assert "SAMPLE_ARR_SECRET" not in red_arr_info
    assert "token: 256" in red_arr_info

    # (c) Literal `'timeout'` session name must NOT mask real errno/kwarg/dict transport timeouts
    for real_errno_err in (
        "[colab] Stopping session 'timeout'...\nError: OSError(110, 'timeout') on /tun/m/unassign/m-s-abc: Not Found",
        "[colab] Stopping session 'timeout'...\nError: /tun/m/unassign/m-s-abc: Not Found (reason='timeout')",
        "[colab] Stopping session 'timeout'...\nError: {'error': 'timeout'} /tun/m/unassign/m-s-abc: Not Found",
    ):
        assert _is_session_already_gone("timeout", real_errno_err.lower()) is False
    assert (
        _is_session_already_gone(
            "timeout",
            "Session 'timeout' failed on /tun/m/unassign/m-s-abc: 404 Not Found",
        )
        is True
    )

    # (d) Malformed proxy URLs echoed in failing `colab` CLI stderr + query/frag edge cases
    for raw_extra, exp_extra in (
        (
            "http://user:p?email=EXAMPLE_SEC@proxy.corp.com",
            "http://[REDACTED]@proxy.corp.com",
        ),
        (
            "http://user:p/a?k=EXAMPLE_SEC@proxy.corp.com",
            "http://[REDACTED]@proxy.corp.com",
        ),
        (
            "http://user:p@a:b/EXAMPLE_SEC@proxy.corp.com:8080",
            "http://[REDACTED]@proxy.corp.com:8080",
        ),
        (
            "http://myproxy:3128/path?alice@example.com",
            "http://myproxy:3128/path?alice@example.com",
        ),
        (
            "http://myproxy:3128/path#alice@example.com",
            "http://myproxy:3128/path#alice@example.com",
        ),
    ):
        red_e = _redact_proxy_url(raw_extra)
        assert red_e == exp_extra, (raw_extra, red_e, exp_extra)
        assert _redact_proxy_url(red_e) == red_e

    fake_fail_bin = tmp_path / "fake_colab_r7_p1_5_fail"
    fake_fail_bin.write_text(
        '#!/bin/sh\necho "ProxyError: unable to connect to proxy $HTTPS_PROXY" >&2\nexit 1\n',
        encoding="utf-8",
    )
    fake_fail_bin.chmod(0o755)
    for leak_stderr_proxy in (
        "http://CORP/alice:EXAMPLE_SEC@proxy.corp.com:8080",
        "http://alice.smith:1234/EXAMPLE_SEC@proxy.corp.com:8080",
        "http://user:p@a.b/EXAMPLE_SEC@proxy.corp.com:8080",
        "http://user:1234/EXAMPLE_SEC@proxy.corp.com",
    ):
        cfg_fail = ColabCliConfig(
            colab_binary=str(fake_fail_bin),
            proxy_url=leak_stderr_proxy,
            auto_proxy=False,
        )
        ok_f, detail_f = ColabCliSandbox.check_colab_available(cfg_fail)
        assert ok_f is False
        assert "EXAMPLE" not in detail_f and "SEC" not in detail_f, (
            leak_stderr_proxy,
            detail_f,
        )
    assert (
        _redact_colab_secrets("ProxyError: http://user:EXAMPLE/SEC@proxy.")
        == "ProxyError: http://[REDACTED]@proxy."
    )


def test_r8_p1_colab_urllib3_rich80_port_cast_malformed_port_and_wrapped_unassign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Round 9 regressions for `R8-P1-4` and `R8-P1-5` in `colab_cli_sandbox.py`."""
    import io
    import logging

    from rich.console import Console

    from researchclaw.experiment.colab_cli_sandbox import (
        _combine_colab_diag,
        _is_session_already_gone,
        _redact_colab_secrets,
        _redact_proxy_url,
        build_colab_cli_env,
    )

    for k in (
        "COLAB_PROXY_URL",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "HTTP_PROXY",
        "http_proxy",
    ):
        monkeypatch.delenv(k, raising=False)

    # R8-P1-4 (1): urllib3 `Failed to parse: '...' is not a valid host or port` (raw + Rich-wrapped + double-quoted)
    q_secret = "Q" * 60
    for raw_u3, leak_tok in (
        (
            "InvalidURL: Failed to parse: 'alice:DEMO_SECRET' is not a valid host or port",
            "DEMO_SECRET",
        ),
        (
            f"InvalidURL: Failed to parse: \n'alice:{q_secret}' is \nnot a valid host or port",
            "QQQQ",
        ),
        (
            """InvalidURL: Failed to parse: "alice:O'SECRET" is not a valid host or port""",
            "SECRET",
        ),
    ):
        red_u3 = _redact_colab_secrets(raw_u3)
        assert leak_tok not in red_u3 and "alice" not in red_u3, (raw_u3, red_u3)
        assert (
            "Failed to parse: '[REDACTED]' is not a valid host or port" in red_u3
        ), red_u3
        assert _redact_colab_secrets(red_u3) == red_u3

    # R8-P1-4 (2): Rich 80-col wrapped proxy URLs across 2+ lines (including malformed ports and trailing traceback)
    p67 = "P" * 67
    wrapped_u = f"InvalidURL: Failed to parse: \nhttp://alice:{p67}\nXY@proxy.example:65536"
    red_wu = _redact_colab_secrets(wrapped_u)
    assert "PPP" not in red_wu and "XY" not in red_wu and "alice" not in red_wu, red_wu
    assert "http://[REDACTED]@proxy.example:65536" in red_wu, red_wu
    assert _redact_colab_secrets(red_wu) == red_wu

    wrapped_with_tb = (
        f"InvalidURL: Failed to parse: \nhttp://alice:{p67}\n"
        f"{'R' * 60}\nXY@proxy.example:65536\nTraceback (most recent call last):"
    )
    red_tb = _redact_colab_secrets(wrapped_with_tb)
    assert "PPP" not in red_tb and "RRR" not in red_tb and "XY" not in red_tb, red_tb
    assert (
        red_tb
        == "InvalidURL: Failed to parse: \nhttp://[REDACTED]@proxy.example:65536\nTraceback (most recent call last):"
    )
    assert _redact_colab_secrets(red_tb) == red_tb

    # Benign multiline outputs with unrelated emails or separate proxy lines remain unmangled
    for benign_ml in (
        "Connected to http://myproxy.example.com:8080\nalice@example.com",
        "GET https://colab.research.google.com\nalice@example.com",
        "Connected to http://myproxy.example.com:8080/path\nbob@example.com",
    ):
        assert _redact_colab_secrets(benign_ml) == benign_ml
    assert (
        _redact_colab_secrets(
            "http://alice:SECRET_ONE@proxy.example:8080\nbob@example.com"
        )
        == "http://[REDACTED]@proxy.example:8080\nbob@example.com"
    )
    assert (
        _redact_colab_secrets(
            "http://proxy1.example:8080\nhttp://alice:SECRET_TWO@proxy2.example:8080"
        )
        == "http://proxy1.example:8080\nhttp://[REDACTED]@proxy2.example:8080"
    )

    # R8-P1-4 (3): websocket-client / urllib.parse `Port could not be cast to integer value as '...'`
    w50 = "W" * 50
    for raw_pc, leak_pc in (
        (
            "ValueError: Port could not be cast to integer value as 'WS_SECRET_99'",
            "WS_SECRET_99",
        ),
        (
            f"ValueError: Port could not be cast to integer value as \n'{w50}ZZ'",
            "WWWW",
        ),
        (
            """ValueError: Port could not be cast to integer value as "O'WS_SEC\"""",
            "WS_SEC",
        ),
    ):
        red_pc = _redact_colab_secrets(raw_pc)
        assert leak_pc not in red_pc and "ZZ" not in red_pc, (raw_pc, red_pc)
        assert (
            "Port could not be cast to integer value as '[REDACTED]'" in red_pc
        ), red_pc
        assert _redact_colab_secrets(red_pc) == red_pc

    # R8-P1-4 (4): Malformed-port `config.proxy_url` with `/` in password never leaks across
    # `build_colab_cli_env`, `_redact_proxy_url`, `_redact_colab_secrets`, `check_colab_available`,
    # `query_usage`, `query_whoami`, and `stop_named_session`.
    dummy_bin = tmp_path / "fake_colab_r8_p1_4"
    dummy_bin.write_text("#!/bin/sh\necho '0 active sessions'\n", encoding="utf-8")
    dummy_bin.chmod(0o755)
    for bad_proxy in (
        "http://alice:MYSECRET/abc@proxy.corp.com:312800",
        "http://alice:MYSECRET/abc@proxy.corp.com:abc",
        "http://alice:MYSECRET/abc@[::1]:312800",
        "http://alice:MYSECRET/abc@proxy:abc",
    ):
        red_bp = _redact_proxy_url(bad_proxy)
        assert "MYSECRET" not in red_bp and "/abc" not in red_bp, (bad_proxy, red_bp)
        assert _redact_proxy_url(red_bp) == red_bp
        assert "MYSECRET" not in _redact_colab_secrets(f"ProxyError: {bad_proxy}")

        cfg_bad = ColabCliConfig(
            colab_binary=str(dummy_bin), proxy_url=bad_proxy, auto_proxy=False
        )
        with pytest.raises(ValueError) as exc_bp:
            build_colab_cli_env(cfg_bad)
        assert "MYSECRET" not in str(exc_bp.value) and "/abc" not in str(exc_bp.value)

        ok_chk, msg_chk = ColabCliSandbox.check_colab_available(cfg_bad)
        assert ok_chk is False and "MYSECRET" not in msg_chk and "/abc" not in msg_chk
        usage_res = ColabCliSandbox.query_usage(cfg_bad)
        assert (
            usage_res["ok"] is False
            and "MYSECRET" not in str(usage_res["error"])
            and "/abc" not in str(usage_res["error"])
        )
        whoami_res = ColabCliSandbox.query_whoami(cfg_bad)
        assert (
            whoami_res["ok"] is False
            and "MYSECRET" not in str(whoami_res["error"])
            and "/abc" not in str(whoami_res["error"])
        )
        with caplog.at_level(logging.WARNING):
            caplog.clear()
            stopped = ColabCliSandbox.stop_named_session(cfg_bad, "s1")
        assert stopped is False
        assert "MYSECRET" not in caplog.text and "/abc" not in caplog.text

    # Verify failing `colab` CLI stderr emitting all 3 runtime leak shapes leaks ZERO chars
    # through `_combine_colab_diag`, `check_colab_available`, `query_usage`, `query_whoami`, and `stop_named_session`.
    leak_payloads = [
        (
            "InvalidURL: Failed to parse: \n'alice:" + q_secret + "' is \nnot a valid host or port\n",
            "QQQQ",
        ),
        (
            f"InvalidURL: Failed to parse: \nhttp://alice:{p67}\nXY@proxy.example:65536\n",
            "PPPP",
        ),
        (
            f"ValueError: Port could not be cast to integer value as \n'{w50}ZZ'\n",
            "WWWW",
        ),
    ]
    for idx_lp, (stderr_leak, leak_marker) in enumerate(leak_payloads):
        comb_lp = _combine_colab_diag("noise\n" * 15, stderr_leak, max_chars=400)
        assert leak_marker not in comb_lp and "XY" not in comb_lp and "ZZ" not in comb_lp
        err_file = tmp_path / f"r8_leak_{idx_lp}.txt"
        err_file.write_text(stderr_leak, encoding="utf-8")
        fail_bin = tmp_path / f"fake_colab_r8_leak_{idx_lp}"
        fail_bin.write_text(
            f'#!/bin/sh\ncat "{err_file}" >&2\nexit 1\n', encoding="utf-8"
        )
        fail_bin.chmod(0o755)
        cfg_lp = ColabCliConfig(colab_binary=str(fail_bin), auto_proxy=False)
        ok_l, msg_l = ColabCliSandbox.check_colab_available(cfg_lp)
        assert ok_l is False and leak_marker not in msg_l and "XY" not in msg_l and "ZZ" not in msg_l
        u_l = ColabCliSandbox.query_usage(cfg_lp)
        assert u_l["ok"] is False and leak_marker not in str(u_l["error"])
        w_l = ColabCliSandbox.query_whoami(cfg_lp)
        assert w_l["ok"] is False and leak_marker not in str(w_l["error"])
        with caplog.at_level(logging.WARNING):
            caplog.clear()
            assert ColabCliSandbox.stop_named_session(cfg_lp, "s1") is False
        assert leak_marker not in caplog.text and "XY" not in caplog.text and "ZZ" not in caplog.text

    # R8-P1-5: Rich 80-col line wrapping across `ep_len` 8..55 (48/48) returns True on genuine
    # `/unassign/` 404s, while wrapped multi-word transport errors and non-404 HTTP errors return False.
    buf = io.StringIO()
    console = Console(file=buf, width=80, force_terminal=False, highlight=False)
    for ep_len in range(8, 56):
        ep = "m-s-" + ("a" * (ep_len - 4))
        msg = (
            "ColabRequestError: Failed to issue request GET "
            f"https://colab.research.google.com/tun/m/unassign/{ep}: Not Found"
        )
        buf.seek(0)
        buf.truncate()
        console.print(msg)
        wrapped_404 = buf.getvalue()
        assert _is_session_already_gone("s1", wrapped_404.lower()) is True, (
            ep_len,
            wrapped_404,
        )
        assert _is_session_already_gone("s1", wrapped_404) is True, (ep_len, wrapped_404)

    for wrapped_not_gone in (
        "Tunnel \nconnection failed while calling /unassign/m-s-abc: Not Found",
        "Proxy \ntunnel failed while calling /unassign/m-s-abc: Not Found",
        "Read \ntimed out while calling /unassign/m-s-abc: Not Found",
        "Connection \nrefused on /unassign/m-s-abc: Not Found",
        "Max retries \nexceeded with url: /tun/m/unassign/m-s-abc: Not Found",
        "403 \nForbidden while calling /unassign/m-s-abc: Not Found",
    ):
        assert _is_session_already_gone("s1", wrapped_not_gone.lower()) is False, (
            wrapped_not_gone
        )

    # End-to-end `stop_named_session` confirms wrapped Rich 80-col `/unassign/` 404 is already gone
    wrapped_stop_404 = (
        "ColabRequestError: Failed to issue request GET \n"
        "https://colab.research.google.com/tun/m/unassign/m-s-aaaaaaaaaaaaaaaaa: Not \nFound\n"
    )
    stop_err_file = tmp_path / "r8_stop_404.txt"
    stop_err_file.write_text(wrapped_stop_404, encoding="utf-8")
    stop_404_bin = tmp_path / "fake_colab_r8_stop_404"
    stop_404_bin.write_text(
        f'#!/bin/sh\ncat "{stop_err_file}" >&2\nexit 1\n', encoding="utf-8"
    )
    stop_404_bin.chmod(0o755)
    assert (
        ColabCliSandbox.stop_named_session(
            ColabCliConfig(colab_binary=str(stop_404_bin), auto_proxy=False),
            "s1",
        )
        is True
    )

    # Hardening regressions:
    # (a) Real urllib3 + Rich 80-col wrapped & single-line `Failed to parse:` proxy URLs with
    #     punctuation in passwords (`,`, `(`, `)`, `;`, `'`, `"`, `[`, `]`), split `scheme://`,
    #     and wrapped broken host/IPv6/port tails leak ZERO chars and preserve unrelated lines.
    for raw_fp, secret_toks in (
        (
            "LocationParseError: Failed to parse: \n"
            "http://alice:PPPPPPPPPPPP,Q,Q,Q,\nQ,Q@proxy.example:65536\n"
            "Traceback (most recent call last):",
            ("PPPP", ",Q"),
        ),
        (
            "LocationParseError: Failed to parse: \n"
            "http://alice:PPPP(Q)(Q)\n(Q)@proxy.example:65536",
            ("PPPP", "(Q)"),
        ),
        (
            "LocationParseError: Failed to parse: \n"
            "http://alice:PPPP[Q][Q]\n[Q]@proxy.example:65536",
            ("PPPP", "[Q]"),
        ),
        (
            "LocationParseError: Failed to parse: \n"
            "http://alice:PPPP;Q;Q\n;Q@proxy.example:65536",
            ("PPPP", ";Q"),
        ),
        (
            "LocationParseError: Failed to parse: \n"
            "http://alice:PPPP'QQQQ\nQQQQ@proxy.example:65536",
            ("PPPP", "QQQQ"),
        ),
        (
            'LocationParseError: Failed to parse: \n'
            'http://alice:PPPP"QQQQ\nQQQQ@proxy.example:65536',
            ("PPPP", "QQQQ"),
        ),
        (
            "LocationParseError: Failed to parse: \n"
            "http:\n//alice:MYSECRET/abc@proxy.example:65536",
            ("MYSECRET", "/abc"),
        ),
        (
            "LocationParseError: Failed to parse: \n"
            "socks\n5h://alice:MYSECRET/abc@proxy.example:65536",
            ("MYSECRET", "/abc"),
        ),
        (
            "LocationParseError: Failed to parse: \n"
            "http://alice:MYSECRET/abc@p-\n1.example:65536",
            ("MYSECRET", "/abc"),
        ),
        (
            "LocationParseError: Failed to parse: \n"
            "http://alice:MYSECRET/abc@[::1\n]:65536",
            ("MYSECRET", "/abc"),
        ),
        (
            "LocationParseError: Failed to parse: \n"
            "http://alice:MYSECRET/abc@proxy.example:-\n1",
            ("MYSECRET", "/abc"),
        ),
        (
            "LocationParseError: Failed to parse: \n"
            "'http:/\n/alice:MYSECRET/abc@proxy.example:65536'",
            ("MYSECRET", "/abc"),
        ),
        (
            "ProxyError: http://alice:MYSECRET/abc@p-\n1.example:65536",
            ("MYSECRET", "/abc"),
        ),
        (
            "ProxyError: http://alice:MYSECRET/abc@[::1\n]:65536",
            ("MYSECRET", "/abc"),
        ),
    ):
        red_fp = _redact_colab_secrets(raw_fp)
        for tok in (*secret_toks, "alice:"):
            assert tok not in red_fp, (raw_fp, red_fp)
        assert _redact_colab_secrets(red_fp) == red_fp
    assert (
        _redact_colab_secrets(
            "Failed to parse: http://proxy.example:8080\nalice@example.com"
        )
        == "Failed to parse: http://proxy.example:8080\nalice@example.com"
    )
    assert (
        _redact_colab_secrets(
            "Failed to parse: http://alice:MYSECRET/abc@proxy.example:8080\nbob@example.com"
        )
        == "Failed to parse: http://[REDACTED]@proxy.example:8080\nbob@example.com"
    )

    # (b) `build_colab_cli_env` redacts malformed non-alphanumeric & empty ports (`:-1`, `:80:80`, `:80.5`, `:+80`, `:/path`).
    for bad_non_alnum_proxy in (
        "http://alice:MYSECRET/abc@proxy.corp.com:-1",
        "http://alice:MYSECRET/abc@proxy.corp.com:80:80",
        "http://alice:MYSECRET/abc@proxy.corp.com:80.5",
        "http://alice:MYSECRET/abc@proxy.corp.com:+80",
        "http://alice:MYSECRET/abc@proxy.corp.com:/path",
        "http://alice:MYSECRET/abc@[::1]:-1",
        "http://alice:MYSECRET/abc@proxy:-1",
    ):
        with pytest.raises(ValueError) as exc_mp:
            build_colab_cli_env(ColabCliConfig(proxy_url=bad_non_alnum_proxy))
        assert "MYSECRET" not in str(exc_mp.value) and "/abc" not in str(exc_mp.value), (
            bad_non_alnum_proxy,
            str(exc_mp.value),
        )

    # (c) Mid-word wrapped transport errors return False while narrow-wrapped `/unassign/` and
    #     wrapped 60-char session names containing transport tokens return True.
    for midword_not_gone in (
        "Proxy\nError: cannot reach https://colab.research.google.com/tun/m/unassign/m-s-abc: Not Found",
        "Tunn\nel connection failed while calling /unassign/m-s-abc: Not Found",
        "Connection\nreset by peer while calling /unassign/m-s-abc: Not Found",
        "HTTP\n502 Bad Gateway while calling /unassign/m-s-abc: Not Found",
    ):
        assert _is_session_already_gone("s1", midword_not_gone.lower()) is False, (
            midword_not_gone
        )
    assert (
        _is_session_already_gone(
            "s1",
            "ColabRequestError: Failed to issue request GET "
            "https://colab.research.google.com/tun/m/unas\nsign/m-s-abc: Not Found",
        )
        is True
    )
    long_sess = "my-" + ("x" * 42) + "proxyerror"
    assert (
        _is_session_already_gone(
            long_sess,
            f"[colab] Stopping session 'my-{'x' * 42}\nproxyerror'...\n"
            "ColabRequestError: GET https://colab.research.google.com/tun/m/unassign/m-s-abc: Not Found",
        )
        is True
    )


def test_r9_p1_colab_complete_url_guard_unassign_protocol_relative_spaces_and_fqdn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 10 regressions for `R9-P1-1`, `R9-P1-3`, `R9-P1-4`, and `R9-P1-5`."""
    import io

    import requests
    import urllib3
    from rich.console import Console

    from researchclaw.experiment.colab_cli_sandbox import (
        _AUTH_PROMPT_TOKENS,
        _is_session_already_gone,
        _redact_colab_secrets,
        _redact_proxy_url,
        build_colab_cli_env,
    )
    from researchclaw.experiment.sandbox import parse_metrics

    for k in (
        "COLAB_PROXY_URL",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "HTTP_PROXY",
        "http_proxy",
    ):
        monkeypatch.delenv(k, raising=False)

    # R9-P1-1: Wrapped-URL and `Failed to parse:` redactors preserve separate training lines & ML metrics.
    for metric_stdout in (
        "TensorBoard: http://localhost:6006/\ncondition=bert@main accuracy: 0.81\n",
        "TensorBoard: http://localhost:6006/experiments/resnet50_imagenet_seed42/scalars\n"
        "condition=bert@main accuracy: 0.81\n",
        "TensorBoard: http://tensorboard:6006/\ncondition=bert@main accuracy: 0.81\n",
        "TensorBoard: http://tensorboard:6006/scalars\ncondition=bert@main accuracy: 0.81\n",
        "Server: http://proxy-host:8080/dashboard\ncondition=bert@main accuracy: 0.81\n",
        "Server: http://[::1]:8080/dashboard\ncondition=bert@main accuracy: 0.81\n",
        "Failed to parse: http://localhost:6006/\ncondition=bert@main accuracy: 0.81\n",
        "Failed to parse: http://tensorboard:6006/\ncondition=bert@main accuracy: 0.81\n",
        "Failed to parse: http://alice:dry\ncondition=bert@main accuracy: 0.81\n",
        "Failed to parse: http:\n//localhost:6006/\ncondition=bert@main accuracy: 0.81\n",
        "Logs: http://user@example.com/run1\ncondition=bert@main accuracy: 0.81\n",
    ):
        red_m = _redact_colab_secrets(metric_stdout)
        assert "\ncondition=bert@main accuracy: 0.81\n" in red_m, (metric_stdout, red_m)
        assert parse_metrics(red_m) == {"bert@main/accuracy": 0.81, "accuracy": 0.81}, (
            metric_stdout,
            red_m,
        )
        assert _redact_colab_secrets(red_m) == red_m
        if "user@" in metric_stdout:
            assert "user@" not in red_m and "http://[REDACTED]@example.com/run1\n" in red_m
        else:
            assert red_m == metric_stdout

    for untouched_stdout in (
        "Dashboard: http://127.0.0.1:8080/experiments/resnet50_imagenet_seed42/scalars\n"
        "author@example.com accuracy: 0.91\n",
        "Failed to parse: 'invalid_float' in column 3\ncondition=bert@main accuracy: 0.81\n",
        "TensorBoard: http://localhost:6006/\nrecall@10:0.81\n",
        "Failed to parse: http://localhost:6006/ for author@example.com\n",
        "Failed to parse: http:\n//localhost:6006/\nauthor@example.com\n",
    ):
        assert _redact_colab_secrets(untouched_stdout) == untouched_stdout
    assert (
        _redact_colab_secrets("http://alice:secret\npass@proxy.example")
        == "http://[REDACTED]@proxy.example"
    )
    assert (
        _redact_colab_secrets(
            "Failed to parse: http://alice:secret\npass@proxy.example"
        )
        == "Failed to parse: http://[REDACTED]@proxy.example"
    )

    # R9-P1-3: Multiline `/unassign/<ep>` masking preserves next-line transport exception classes & HTTP statuses.
    for err_tok in (
        "ProxyError",
        "requests.exceptions.ProxyError",
        "ConnectionError",
        "ConnectionResetError",
        "ReadTimeout",
        "SSLError",
        "SSLEOFError",
        "OSError",
        "URLError",
        "RemoteDisconnected",
        "http.client.RemoteDisconnected",
        "socks",
        "gaierror",
        "timeout",
        "503",
        "403",
    ):
        for err_tail in ("... 404 Not Found", "... : not found"):
            diag = (
                "Request: GET https://colab.research.google.com/tun/m/unassign/m-s-abc123\n"
                f"{err_tok}: {err_tail}"
            )
            assert _is_session_already_gone("s1", diag) is False, (err_tok, err_tail)
            assert _is_session_already_gone("s1", diag.lower()) is False, (
                err_tok,
                err_tail,
            )
    for split_unassign_err in (
        "Request: GET https://colab.research.google.com/tun/m/unassign/m-s-abc123\n"
        "Proxy\nError: ... 404 Not Found",
        "Request: GET https://colab.research.google.com/tun/m/unassign/m-s-abc123\n"
        "OS\nError: ... 404 Not Found",
        "Request: GET https://colab.research.google.com/tun/m/unassign/m-s-abc123\n"
        "Remote\nDisconnected: ... 404 Not Found",
        "Request: GET https://colab.research.google.com/tun/m/unassign/m-s-abc123\n"
        "50\n3: ... 404 Not Found",
        "Request: GET https://colab.research.google.com/tun/m/unassign/m-s-abc\n"
        "def123\n50\n3: ... 404 Not Found",
    ):
        assert _is_session_already_gone("s1", split_unassign_err) is False, (
            split_unassign_err
        )
    assert (
        _is_session_already_gone(
            "s1",
            "Request: GET https://colab.research.google.com/tun/m/unassign/m-s-abc\n"
            "def123: Not Found",
        )
        is True
    )

    # R9-P1-4: Real `requests`/`urllib3`/`rich` (widths 60 & 80) `Failed to parse:` errors with
    # protocol-relative `//` and inline/space-wrapped passwords leak ZERO characters.
    for live_url, secret_parts in (
        ("//alice:demo@proxy.example:65536", ("alice:", "demo")),
        ("http://alice:dry meadow@proxy.example:65536", ("alice:", "dry", "meadow")),
        ("https://alice:dry meadow@proxy.example:65536", ("alice:", "dry", "meadow")),
        ("socks5://alice:dry meadow@proxy.example:65536", ("alice:", "dry", "meadow")),
        ("//alice:dry meadow@proxy.example:65536", ("alice:", "dry", "meadow")),
        (
            "http://alice:p@s.s word@proxy.example:65536",
            ("alice:", "p@s", "s.s", "word"),
        ),
        (
            "http://alice:p@ss:1 word@proxy.example:65536",
            ("alice:", "p@ss", "ss:1", "word"),
        ),
        (
            "http://alice:p@a.b:1 word@proxy.example:65536",
            ("alice:", "p@a", "a.b:1", "word"),
        ),
        (
            "http://alice:p@ss word1 word2@proxy.example:65536",
            ("alice:", "p@ss", "word1", "word2"),
        ),
        (
            "//alice:p@s.s word@proxy.example.:65536",
            ("alice:", "p@s", "s.s", "word"),
        ),
    ):
        captured: list[str] = []
        for trigger in (
            lambda u=live_url: urllib3.util.parse_url(u),
            lambda u=live_url: requests.get(
                "https://example.com", proxies={"https": u}, timeout=0.01
            ),
        ):
            with pytest.raises(Exception) as exc_live:
                trigger()
            raw_msg = f"{type(exc_live.value).__name__}: {exc_live.value}"
            captured.append(raw_msg)
            for width in (50, 60, 80):
                buf = io.StringIO()
                Console(
                    file=buf, width=width, force_terminal=False, highlight=False
                ).print(raw_msg)
                captured.append(buf.getvalue())
        for rendered in captured:
            red_live = _redact_colab_secrets(rendered)
            for part in secret_parts:
                assert part not in red_live, (live_url, rendered, red_live)
            assert "[REDACTED]@proxy.example" in red_live and ":65536" in red_live, (
                live_url,
                rendered,
                red_live,
            )
            assert _redact_colab_secrets(red_live) == red_live

    # Split-scheme + space password and wrapped `@`-in-password forms leak zero credentials.
    for extra_secret_raw, extra_leak_parts in (
        (
            "InvalidURL: Failed to parse: http:\n//alice:dry \nmeadow@proxy.example:65536",
            ("alice:", "dry", "meadow"),
        ),
        (
            "InvalidURL: Failed to parse: /\n/alice:dry \nmeadow@proxy.example:65536",
            ("alice:", "dry", "meadow"),
        ),
        (
            "InvalidURL: Failed to parse: http://alice:p@s.s\n@proxy.example:65536",
            ("alice:", "s.s"),
        ),
        (
            "InvalidURL: Failed to parse: http://alice:p@ss:123\n@proxy.example:65536",
            ("alice:", "ss:123"),
        ),
        (
            "ProxyError: http://alice:p@s.s\n@proxy.example:3128",
            ("alice:", "s.s"),
        ),
        (
            "ProxyError: http://alice:p@ss:123\n@proxy.example:3128",
            ("alice:", "ss:123"),
        ),
    ):
        red_extra = _redact_colab_secrets(extra_secret_raw)
        for leak in extra_leak_parts:
            assert leak not in red_extra, (extra_secret_raw, red_extra)
        assert "[REDACTED]@proxy.example:" in red_extra, (extra_secret_raw, red_extra)
        assert _redact_colab_secrets(red_extra) == red_extra

    # Consecutive `Failed to parse:` lines and trailing ML metrics stay isolated and redacted.
    stacked_fp = (
        "InvalidURL: Failed to parse: http://localhost:6006/\n"
        "InvalidURL: Failed to parse: http://alice:dry \nmeadow@proxy.example:65536\n"
        "condition=bert@main accuracy: 0.81\n"
    )
    red_stacked = _redact_colab_secrets(stacked_fp)
    assert "alice:" not in red_stacked and "dry" not in red_stacked and "meadow" not in red_stacked
    assert "http://localhost:6006/\n" in red_stacked
    assert parse_metrics(red_stacked) == {"bert@main/accuracy": 0.81, "accuracy": 0.81}

    # R9-P1-5: Trailing-dot DNS FQDNs (`proxy.example.` / `localhost.`) redact completely across
    # `_redact_proxy_url`, `_redact_colab_secrets`, `build_colab_cli_env`, and `check_colab_available`.
    auth_bin = tmp_path / "fake_colab_r9_fqdn"
    auth_bin.write_text(
        f"#!/bin/sh\necho '{_AUTH_PROMPT_TOKENS[0]}' >&2\nexit 1\n",
        encoding="utf-8",
    )
    auth_bin.chmod(0o755)
    for fqdn_proxy, leak_parts in (
        ("http://alice:demo/pass@proxy.example.:3128", ("alice:", "demo", "/pass")),
        ("http://alice:demo/pass@proxy.example.:badport", ("alice:", "demo", "/pass")),
        ("http://alice:demo/pass@proxy.example.:65536", ("alice:", "demo", "/pass")),
        ("http://alice:demo/pass@proxy.example./", ("alice:", "demo", "/pass")),
        ("http://alice:demo/pass@proxy.example./path", ("alice:", "demo", "/pass")),
        ("http://alice:demo/pass@localhost.:3128", ("alice:", "demo", "/pass")),
        ("http://alice:demo/pass@localhost./", ("alice:", "demo", "/pass")),
        ("http://alice:demo/pass@intranet.:3128", ("alice:", "demo", "/pass")),
        ("http://alice:demo/pass@intranet./", ("alice:", "demo", "/pass")),
        ("http://alice:demo/pass@intranet.", ("alice:", "demo", "/pass")),
        (
            "http://alice:p@ss/word@proxy.example.:3128",
            ("alice:", "p@ss", "ss/word", "/word"),
        ),
        (
            "http://alice:p@ss/word@proxy.example./",
            ("alice:", "p@ss", "ss/word", "/word"),
        ),
    ):
        red_u = _redact_proxy_url(fqdn_proxy)
        red_s = _redact_colab_secrets(f"ProxyError: {fqdn_proxy}")
        for out in (red_u, red_s):
            for leak in leak_parts:
                assert leak not in out, (fqdn_proxy, out)
            assert "[REDACTED]@" in out, (fqdn_proxy, out)
            assert _redact_colab_secrets(out) == out

        cfg_fqdn = ColabCliConfig(
            colab_binary=str(auth_bin), proxy_url=fqdn_proxy, auto_proxy=False
        )
        try:
            env_fqdn = build_colab_cli_env(cfg_fqdn)
            red_env_p = _redact_proxy_url(env_fqdn["HTTPS_PROXY"])
            for leak in leak_parts:
                assert leak not in red_env_p, (fqdn_proxy, red_env_p)
        except ValueError as exc_fqdn:
            for leak in leak_parts:
                assert leak not in str(exc_fqdn), (fqdn_proxy, str(exc_fqdn))

        ok_fqdn, msg_fqdn = ColabCliSandbox.check_colab_available(cfg_fqdn)
        assert ok_fqdn is False, (fqdn_proxy, msg_fqdn)
        for leak in leak_parts:
            assert leak not in msg_fqdn, (fqdn_proxy, msg_fqdn)


def test_r10_p1_colab_proxy_wrap_nested_repr_urllib3_templates_and_ansi_hardening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 11 regressions for `R10-P1-1`, `R10-P1-2`, `R10-P1-3`, and `R10-P1-4`."""
    import io
    import subprocess

    import requests
    import urllib3
    from rich.console import Console

    from researchclaw.experiment.colab_cli_sandbox import (
        _is_friendly_name_not_found,
        _is_session_already_gone,
        _redact_colab_secrets,
        build_colab_cli_env,
        resolve_colab_binary,
    )
    from researchclaw.experiment.sandbox import parse_metrics

    for k in (
        "COLAB_PROXY_URL",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "FORCE_COLOR",
        "CLICOLOR_FORCE",
        "PY_COLORS",
        "TTY_COMPATIBLE",
        "GITHUB_ACTIONS",
        "NO_COLOR",
        "_TYPER_FORCE_DISABLE_TERMINAL",
    ):
        monkeypatch.delenv(k, raising=False)

    # R10-P1-1: Email usernames, single-label `:port`, 3-line `:port`, `=`-containing wrapped passwords,
    # and `@` + dotted/slash/port-like password substrings MUST redact completely without leaking.
    r10_p1_1_cases = (
        (
            "InvalidURL: Failed to parse: \nhttp://user@example.org:"
            + ("0123456789abcdef" * 3)
            + "\n0123456789abcdef@proxy.example:65536",
            ("user@example.org", "0123456789abcdef"),
            "[REDACTED]@proxy.example:65536",
        ),
        (
            "InvalidURL: Failed to parse: http://user@example.org:my secret@proxy.example:65536",
            ("user@example.org", "my secret"),
            "[REDACTED]@proxy.example:65536",
        ),
        (
            "http://user@example.org:secret\npass@proxy.example",
            ("user@example.org", "secret", "pass"),
            "[REDACTED]@proxy.example",
        ),
        (
            "InvalidURL: Failed to parse: http://user@example.org:secret\npass@proxy.example",
            ("user@example.org", "secret", "pass"),
            "[REDACTED]@proxy.example",
        ),
        (
            "InvalidURL: Failed to parse: \nhttp://"
            + ("a" * 67)
            + ":12345\n6789secret_pw@proxy:80800",
            ("aaaa", "12345", "6789secret_pw"),
            "[REDACTED]@proxy:80800",
        ),
        (
            "http://user:1234\n5678@proxy:8080",
            ("user:", "1234", "5678"),
            "[REDACTED]@proxy:8080",
        ),
        (
            "http://user:p@ss\nword@proxy:8080",
            ("user:", "p@ss", "word"),
            "[REDACTED]@proxy:8080",
        ),
        (
            "InvalidURL: Failed to parse: http://user:1234 pass@proxy:80800",
            ("user:", "1234", "pass"),
            "[REDACTED]@proxy:80800",
        ),
        (
            "InvalidURL: Failed to parse: http://user:p@ss word@proxy:80800",
            ("user:", "p@ss", "word"),
            "[REDACTED]@proxy:80800",
        ),
        (
            "InvalidURL: Failed to parse: http://alice:mellow delta=fox@proxy:65536",
            ("alice:", "mellow", "delta=fox"),
            "[REDACTED]@proxy:65536",
        ),
        (
            "http://user:1234\ntail@proxy.corp.local\n:8080",
            ("user:", "1234", "tail"),
            "[REDACTED]@proxy.corp.local:8080",
        ),
        (
            "InvalidURL: Failed to parse: http://user:1234\ntail@proxy.corp.local\n:8080",
            ("user:", "1234", "tail"),
            "[REDACTED]@proxy.corp.local:8080",
        ),
        (
            "InvalidURL: Failed to parse: http://user:p@ss\ntail@proxy.corp.local\n:8080",
            ("user:", "p@ss", "tail"),
            "[REDACTED]@proxy.corp.local:8080",
        ),
        (
            "http://user:p@ss\ntok=123@proxy.corp.local:8080",
            ("user:", "p@ss", "tok=123"),
            "[REDACTED]@proxy.corp.local:8080",
        ),
        (
            "InvalidURL: Failed to parse: http://user:p@ss\ntok=123@proxy.corp.local:8080",
            ("user:", "p@ss", "tok=123"),
            "[REDACTED]@proxy.corp.local:8080",
        ),
        (
            "http://user:abc\ndef=@proxy.corp.local",
            ("user:", "abc", "def="),
            "[REDACTED]@proxy.corp.local",
        ),
        (
            "InvalidURL: Failed to parse: http://user:abc\ndef=@proxy.corp.local",
            ("user:", "abc", "def="),
            "[REDACTED]@proxy.corp.local",
        ),
        (
            "InvalidURL: Failed to parse: \nhttp://user:p@ss.1/foo_long_secret\n1234@proxy.example:65536",
            ("user:", "p@ss", "foo_long_secret", "1234"),
            "[REDACTED]@proxy.example:65536",
        ),
        (
            "http://user:p@ss.1/foo_long_secret\n1234@proxy.example:65536",
            ("user:", "p@ss", "foo_long_secret", "1234"),
            "[REDACTED]@proxy.example:65536",
        ),
        (
            "InvalidURL: Failed to parse: \nhttp://user:p@a.b:12\nsecret@proxy.example:65536",
            ("user:", "p@a", "a.b:12", "secret"),
            "[REDACTED]@proxy.example:65536",
        ),
        (
            "http://user:p@a.b:12\nsecret@proxy.example:65536",
            ("user:", "p@a", "a.b:12", "secret"),
            "[REDACTED]@proxy.example:65536",
        ),
        (
            "http://user:p@a.b:12/secret\n1234@proxy.example:65536",
            ("user:", "p@a", "a.b:12", "secret", "1234"),
            "[REDACTED]@proxy.example:65536",
        ),
        (
            "http://user@example.org:123456\n7890@proxy.example",
            ("user@example.org", "123456", "7890"),
            "[REDACTED]@proxy.example",
        ),
        (
            "http://user:abc\nfoo=bar@proxy.corp.local",
            ("user:", "abc", "foo=bar"),
            "[REDACTED]@proxy.corp.local",
        ),
        (
            "Failed to parse: http://user:my foo=bar@proxy.corp.local",
            ("user:", "foo=bar"),
            "[REDACTED]@proxy.corp.local",
        ),
        (
            "InvalidURL: Failed to parse: http://user@example.org:my abc=123 secret_tok@proxy.corp.local:65536",
            ("user@example.org", "abc=123", "secret_tok"),
            "[REDACTED]@proxy.corp.local:65536",
        ),
        (
            "InvalidURL: Failed to parse: http://user:p@ss abc=123 secret_tok@proxy.corp.local:65536",
            ("user:", "p@ss", "abc=123", "secret_tok"),
            "[REDACTED]@proxy.corp.local:65536",
        ),
        (
            "InvalidURL: Failed to parse: http://user:p@ss delta=fox secret_tok@proxy:65536",
            ("user:", "p@ss", "delta=fox", "secret_tok"),
            "[REDACTED]@proxy:65536",
        ),
        (
            "InvalidURL: Failed to parse: \nhttp://user@example.org:m\ny abc=123 \nsecret_tok@proxy.corp.loc\nal:65536",
            ("user@example.org", "abc=123", "secret_tok"),
            "[REDACTED]@proxy.corp.local:65536",
        ),
        (
            "http://user:p@ss\ntok@proxy.cor\np.loc\nal:65536",
            ("user:", "p@ss", "tok"),
            "[REDACTED]@proxy.corp.local:65536",
        ),
        (
            "http://user@example.org:secret\npass@[::1]",
            ("user@example.org", "secret", "pass"),
            "[REDACTED]@[::1]",
        ),
        (
            "http://user:abc\nfoo=bar@[::1]",
            ("user:", "abc", "foo=bar"),
            "[REDACTED]@[::1]",
        ),
    )
    for raw_p1, secret_toks, expected_marker in r10_p1_1_cases:
        red_p1 = _redact_colab_secrets(raw_p1)
        for tok in secret_toks:
            assert tok not in red_p1, (raw_p1, tok, red_p1)
        assert expected_marker in red_p1, (raw_p1, red_p1)
        assert _redact_colab_secrets(red_p1) == red_p1

    # ML metrics and benign emails stay untouched alongside single-label and dotted proxy hosts.
    for untouched_p1 in (
        "TensorBoard: http://localhost:6006/\ncondition=bert@main accuracy: 0.81\n",
        "TensorBoard: http://localhost:6006/\nrecall@10:0.81\n",
        "TensorBoard: http://localhost:6006/\nval_loss=0.42@epoch3\n",
        "http://localhost:6006/\nmetric=foo@step:10",
        "http://localhost:6006\nmetric=foo@step:10",
        "http://proxy.corp.local:8080\nmetric=foo@step:10",
        "http://example.com\nmetric=foo@step:10",
        "https://api.example.com:8443/v1/users?target=alice@host:8080",
        "http://proxy.corp.local:8080\nalice@example.com",
        "Failed to parse: http://proxy.corp.local:8080\nalice@example.com",
        "http://proxy:8080\nalice@example.com",
        "http://proxy:8080\nrecall@10:0.81",
        "Failed to parse: http://localhost:6006/\nauthor=alice@example.com\n",
        "http://user:abc\ncondition=bert@main",
        "http://proxy.corp.local:8080\nfoo@[::1]",
    ):
        assert _redact_colab_secrets(untouched_p1) == untouched_p1
    assert (
        _redact_colab_secrets(
            "http://user:pass@proxy.corp.local:8080\nkey=val\nfoo@bar:8080"
        )
        == "http://[REDACTED]@proxy.corp.local:8080\nkey=val\nfoo@bar:8080"
    )
    mixed_p1 = (
        "InvalidURL: Failed to parse: http://user:1234 pass@proxy:80800\n"
        "condition=bert@main accuracy: 0.81\n"
    )
    red_mixed_p1 = _redact_colab_secrets(mixed_p1)
    assert "user:" not in red_mixed_p1 and "1234" not in red_mixed_p1 and "pass" not in red_mixed_p1
    assert parse_metrics(red_mixed_p1) == {"bert@main/accuracy": 0.81, "accuracy": 0.81}

    # R10-P1-2: Nested `requests`/`urllib3` `repr(...)` and punctuated endings strip all trailing affixes.
    for raw_p2, secret_toks in (
        (
            "InvalidURL(LocationParseError('Failed to parse: http://user:1234 pass@proxy.corp.local:80800'))",
            ("user:", "1234", "pass"),
        ),
        (
            "InvalidURL(LocationParseError('Failed to parse: http://user:p@ss word@proxy.corp.local:80800'))",
            ("user:", "p@ss", "word"),
        ),
        (
            "InvalidURL(LocationParseError('Failed to parse: //user:1234 pass@proxy.corp.local:80800'))",
            ("user:", "1234", "pass"),
        ),
        (
            "(InvalidURL(LocationParseError('Failed to parse: http://user:1234 pass@proxy.corp.local:80800')), 'extra')",
            ("user:", "1234", "pass"),
        ),
        (
            "LocationParseError('Failed to parse: http://user:1234 pass@proxy.corp.local:80800', extra=1)",
            ("user:", "1234", "pass"),
        ),
        (
            "Failed to parse: http://user:1234 pass@proxy.corp.local:80800).",
            ("user:", "1234", "pass"),
        ),
        (
            json.dumps(
                {"err": "Failed to parse: http://user:1234 pass@proxy.corp.local:80800"}
            ),
            ("user:", "1234", "pass"),
        ),
        (
            repr(["Failed to parse: http://user:1234 pass@proxy.corp.local:80800"]),
            ("user:", "1234", "pass"),
        ),
        (
            json.dumps(
                'Failed to parse: "http://user:1234 pass@proxy.corp.local:80800"'
            ),
            ("user:", "1234", "pass"),
        ),
        (
            'InvalidURL(LocationParseError("Failed to parse: http://user:1234 pass@proxy.corp.local:80800\\""))',
            ("user:", "1234", "pass"),
        ),
        (
            'InvalidURL(LocationParseError("Failed to parse: Failed to parse: http://user:a\'b pass@proxy.corp.local:80800"))',
            ("user:", "a'b", "pass"),
        ),
    ):
        red_p2 = _redact_colab_secrets(raw_p2)
        for tok in secret_toks:
            assert tok not in red_p2, (raw_p2, tok, red_p2)
        assert "[REDACTED]@proxy.corp.local:80800" in red_p2, (raw_p2, red_p2)
        assert _redact_colab_secrets(red_p2) == red_p2
    assert (
        _redact_colab_secrets(repr(["Failed to parse: http://user:1234 pass@[::1]"]))
        == "['Failed to parse: http://[REDACTED]@[::1]']"
    )

    # R10-P1-3: `urllib3 2.8.0` sibling `LocationParseError` templates (raw, `repr`, and Rich-wrapped).
    for live_u3_url, secret_toks in (
        ("http://user:my pass", ("user:", "my pass")),
        ("http://user:a'b c", ("user:", "a'b c")),
        ("http://user:a'b\"c d", ("user:", "a'b")),
        ("http://secret%00tok", ("secret%00tok",)),
        ("http://sec'ret%00tok", ("sec'ret%00tok",)),
        ("http://user_é_bad", ("user_é_bad",)),
        ("http://sec'ret_é_bad", ("sec'ret_é_bad",)),
        ("http://user:secret%zz", ("user:", "secret%zz")),
    ):
        with pytest.raises(Exception) as exc_u3:
            urllib3.util.parse_url(live_u3_url)
        ie_u3 = requests.exceptions.InvalidURL(exc_u3.value)
        variants = [
            f"{type(exc_u3.value).__name__}: {exc_u3.value}",
            repr(exc_u3.value),
            f"InvalidURL: {ie_u3}",
            repr(ie_u3),
            json.dumps(f"InvalidURL: {ie_u3}"),
        ]
        for width in (40, 60, 80):
            buf = io.StringIO()
            Console(file=buf, width=width, force_terminal=False, highlight=False).print(
                f"InvalidURL: {ie_u3}"
            )
            variants.append(buf.getvalue())
        for raw_u3 in variants:
            red_u3 = _redact_colab_secrets(raw_u3)
            for tok in secret_toks:
                assert tok not in red_u3, (live_u3_url, raw_u3, red_u3)
            assert "[REDACTED]" in red_u3, (live_u3_url, raw_u3, red_u3)
            assert _redact_colab_secrets(red_u3) == red_u3
    json_port_cast = json.dumps(
        "Port could not be cast to integer value as \"secret'pw\""
    )
    red_port_cast = _redact_colab_secrets(json_port_cast)
    assert "secret" not in red_port_cast and "[REDACTED]" in red_port_cast

    # R10-P1-4: Forced ANSI env vars suppressed in `build_colab_cli_env`, and CSI/OSC-8 ANSI stripped
    # before redaction and `_is_session_already_gone`.
    for ansi_raw, secret_toks in (
        (
            "\x1b[1;91mInvalidURL: \x1b[0mFailed to parse: \x1b[4;94mhttp://alice:demopass@proxy.example:65536\x1b[0m",
            ("alice:", "demopass"),
        ),
        (
            "InvalidURL: Failed to parse: \x1b[32m'secret%:8080'\x1b[0m is not a valid host or port",
            ("secret%",),
        ),
        (
            "\x1b]8;;http://alice:demopass@proxy.example:65536\x1b\\"
            "http://alice:demopass@proxy.example:65536\x1b]8;;\x1b\\",
            ("alice:", "demopass"),
        ),
        (
            "\x1b]8;;http://alice:demopass@proxy.example:65536\x07"
            "http://alice:demopass@proxy.example:65536\x1b]8;;\x07",
            ("alice:", "demopass"),
        ),
    ):
        red_ansi = _redact_colab_secrets(ansi_raw)
        assert "\x1b" not in red_ansi, (ansi_raw, red_ansi)
        for tok in secret_toks:
            assert tok not in red_ansi, (ansi_raw, tok, red_ansi)
        assert "[REDACTED]" in red_ansi
        assert _redact_colab_secrets(red_ansi) == red_ansi

    assert (
        _is_session_already_gone(
            "m-s-abc123def456",
            "\x1b[4;94mhttps://colab.research.google.com/tun/m/unassign/m-s-abc123def456:\x1b[0m Not Found",
        )
        is True
    )
    assert (
        _is_session_already_gone(
            "m-s-abc123def456",
            "\x1b[1;91mProxyError\x1b[0m: \x1b[4;94mhttps://colab.research.google.com/tun/m/unassign/m-s-abc123def456:\x1b[0m Not Found",
        )
        is False
    )
    assert (
        _is_friendly_name_not_found(
            "rc-demo", "\x1b[1;31mSession 'rc-demo' not found\x1b[0m"
        )
        is True
    )

    for color_key, color_val in (
        ("GITHUB_ACTIONS", "true"),
        ("FORCE_COLOR", "1"),
        ("CLICOLOR_FORCE", "1"),
        ("PY_COLORS", "1"),
        ("TTY_COMPATIBLE", "1"),
    ):
        with monkeypatch.context() as mp_c:
            mp_c.setenv("TERM", "xterm-256color")
            mp_c.setenv(color_key, color_val)
            env_c = build_colab_cli_env(ColabCliConfig(auto_proxy=False))
            assert env_c.get("NO_COLOR") == "1"
            assert env_c.get("_TYPER_FORCE_DISABLE_TERMINAL") == "1"
            for popped in ("FORCE_COLOR", "CLICOLOR_FORCE", "PY_COLORS", "TTY_COMPATIBLE"):
                assert popped not in env_c
            env_explicit = build_colab_cli_env(
                ColabCliConfig(proxy_url="http://127.0.0.1:7897", auto_proxy=False)
            )
            assert env_explicit.get("NO_COLOR") == "1"
            assert env_explicit.get("_TYPER_FORCE_DISABLE_TERMINAL") == "1"
            for popped in ("FORCE_COLOR", "CLICOLOR_FORCE", "PY_COLORS", "TTY_COMPATIBLE"):
                assert popped not in env_explicit

    # Live `colab` CLI end-to-end verification (when installed) under forced ANSI vars and `COLUMNS=80`.
    real_colab = resolve_colab_binary("colab")
    if real_colab:
        for proxy_val, leak_toks in (
            (
                "http://user@example.org:" + ("0123456789abcdef" * 4) + "@proxy.example:65536",
                ("user@example.org", "0123456789abcdef"),
            ),
            (
                "http://" + ("a" * 67) + ":123456789secret_pw@proxy:80800",
                ("aaaa", "123456789secret_pw"),
            ),
            (
                "http://user@example.org:my abc=123 secret_tok@proxy.corp.local:65536",
                ("user@example.org", "abc=123", "secret_tok"),
            ),
        ):
            for color_key, color_val in (
                ("GITHUB_ACTIONS", "true"),
                ("FORCE_COLOR", "1"),
                ("PY_COLORS", "1"),
                ("TTY_COMPATIBLE", "1"),
            ):
                with monkeypatch.context() as mp_live:
                    mp_live.setenv("TERM", "xterm-256color")
                    mp_live.setenv("COLUMNS", "80")
                    mp_live.setenv("HTTPS_PROXY", proxy_val)
                    mp_live.setenv("HTTP_PROXY", proxy_val)
                    mp_live.setenv(color_key, color_val)
                    live_env = build_colab_cli_env(
                        ColabCliConfig(colab_binary=real_colab, auto_proxy=False)
                    )
                    cp_live = subprocess.run(
                        [real_colab, "--auth", "oauth2", "sessions"],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=live_env,
                        timeout=20,
                        check=False,
                    )
                    raw_live = f"{cp_live.stdout}\n{cp_live.stderr}".strip()
                    assert "\x1b" not in raw_live, (color_key, proxy_val, raw_live[-300:])
                    red_live = _redact_colab_secrets(raw_live)
                    for tok in leak_toks:
                        assert tok not in red_live, (color_key, proxy_val, tok, red_live[-300:])
                    assert _redact_colab_secrets(red_live) == red_live


def test_r11_p1_colab_proxy_query_metrics_ipv6_wrap_port_cast_and_label_hardening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 12 regressions for `R11-P1-1`..`R11-P1-6` and `R11-P1-10`."""
    import io
    import subprocess
    from urllib.parse import urlsplit

    import urllib3
    from rich.console import Console

    from researchclaw.experiment.colab_cli_sandbox import (
        _redact_colab_secrets,
        _redact_proxy_url,
        build_colab_cli_env,
        resolve_colab_binary,
    )
    from researchclaw.experiment.sandbox import parse_metrics

    for k in (
        "COLAB_PROXY_URL",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "FORCE_COLOR",
        "CLICOLOR_FORCE",
        "PY_COLORS",
        "TTY_COMPATIBLE",
        "GITHUB_ACTIONS",
        "NO_COLOR",
        "_TYPER_FORCE_DISABLE_TERMINAL",
    ):
        monkeypatch.delenv(k, raising=False)

    # R11-P1-1: Query-email exemption MUST NOT leak proxy credentials in `build_colab_cli_env`,
    # `check_colab_available`, `_redact_proxy_url`, or general-text `Failed to parse:` logs,
    # while still preserving benign web query emails (`?target=alice@host:8080`).
    for bad_proxy, leaks in (
        (
            "http://first.last:65536/demo?note@proxy.example:8080",
            ("first.last", "65536", "demo", "note"),
        ),
        (
            "https://first.last:8080/demo?note@proxy.example:8080",
            ("first.last", "demo", "note"),
        ),
        (
            "http://alice@corp.com:65536/demo?note@proxy.example:8080",
            ("alice", "corp.com", "65536", "demo", "note"),
        ),
        (
            "https://first.last:8080/demo?k=v@proxy.example:8080",
            ("first.last", "demo", "k=v"),
        ),
    ):
        with pytest.raises(ValueError) as exc_env:
            build_colab_cli_env(ColabCliConfig(proxy_url=bad_proxy, auto_proxy=False))
        for lk in leaks:
            assert lk not in str(exc_env.value), (bad_proxy, lk, str(exc_env.value))
        assert "[REDACTED]@proxy.example:8080" in str(exc_env.value)

        ok_chk, msg_chk = ColabCliSandbox.check_colab_available(
            ColabCliConfig(proxy_url=bad_proxy, auto_proxy=False)
        )
        assert ok_chk is False
        for lk in leaks:
            assert lk not in msg_chk, (bad_proxy, lk, msg_chk)

        red_p = _redact_proxy_url(bad_proxy)
        for lk in leaks:
            assert lk not in red_p, (bad_proxy, lk, red_p)
        assert _redact_proxy_url(red_p) == red_p

    for bare_q_proxy, leaks in (
        (
            "http://first.last:65536/demo?note@proxy.example:8080",
            ("first.last", "65536", "demo", "note"),
        ),
        (
            "https://first.last:8080/demo?note@proxy.example:8080",
            ("first.last", "demo", "note"),
        ),
        (
            "http://alice@corp.com:65536/demo?note@proxy.example:8080",
            ("alice", "corp.com", "65536", "demo", "note"),
        ),
    ):
        red_txt = _redact_colab_secrets(f"Failed to parse: {bare_q_proxy}")
        for lk in leaks:
            assert lk not in red_txt, (bare_q_proxy, lk, red_txt)
        assert "[REDACTED]@proxy.example:8080" in red_txt
        assert _redact_colab_secrets(red_txt) == red_txt

    benign_web = "https://api.example.com:8443/v1/users?target=alice@host:8080"
    assert _redact_colab_secrets(benign_web) == benign_web

    # R11-P1-1 (invalid `>65535` portless & colonless explicit-port `strict_proxy=True`,
    # while preserving R7's benign portless query/fragment emails after valid host[:port]).
    for portless_proxy, leaks, expect_env_err in (
        ("http://first.last:65536/demo?note@proxy.example", ("first.last", "65536", "demo", "note"), True),
        ("https://first.last:65536/demo#note@proxy.example", ("first.last", "65536", "demo", "note"), True),
        ("http://alice@corp.com:65536/demo?note@proxy.example", ("alice", "corp.com", "65536", "demo", "note"), True),
        ("http://tok/demo?note@proxy.example:8080", ("tok", "demo", "note"), False),
    ):
        red_pl = _redact_proxy_url(portless_proxy)
        for lk in leaks:
            assert lk not in red_pl, (portless_proxy, lk, red_pl)
        assert "[REDACTED]@proxy.example" in red_pl, (portless_proxy, red_pl)
        assert _redact_proxy_url(red_pl) == red_pl
        if expect_env_err:
            with pytest.raises(ValueError) as exc_pl:
                build_colab_cli_env(ColabCliConfig(proxy_url=portless_proxy, auto_proxy=False))
            for lk in leaks:
                assert lk not in str(exc_pl.value), (portless_proxy, lk, str(exc_pl.value))
    red_gen_pl = _redact_colab_secrets(
        "Failed to parse: http://alice@corp.com:65536/demo?note@proxy.example"
    )
    assert (
        "corp.com" not in red_gen_pl
        and "65536" not in red_gen_pl
        and "note" not in red_gen_pl
        and "[REDACTED]@proxy.example" in red_gen_pl
    ), red_gen_pl

    # R11-P1-2: Complete single-label `:port`, `@host:port`, portless `@host`, and path-bearing
    # URLs MUST NOT swallow next-line ML metrics (both plain and `Failed to parse:` prefixed,
    # and across repeated idempotent `_redact_colab_secrets` calls).
    for raw_m, secret_tok, expected_metrics in (
        (
            "TensorBoard: http://tensorboard:6006\ncondition=bert@step:10 accuracy: 0.81",
            None,
            {"bert@step:10/accuracy": 0.81, "accuracy": 0.81},
        ),
        (
            "http://token@proxy.example:8080\ncondition=bert@step:10 accuracy: 0.81",
            "token",
            {"bert@step:10/accuracy": 0.81, "accuracy": 0.81},
        ),
        (
            "http://user:SECRET@proxy.example:8080\ncondition=bert@step:10 accuracy: 0.81",
            "SECRET",
            {"bert@step:10/accuracy": 0.81, "accuracy": 0.81},
        ),
        (
            "http://user:SECRET@proxy.example:8080/v1/api\ncondition=bert@step:10 accuracy: 0.81",
            "SECRET",
            {"bert@step:10/accuracy": 0.81, "accuracy": 0.81},
        ),
        (
            "http://user:SECRET@proxy.example\nval_loss:0.42\ncondition=bert@step:10 accuracy: 0.81",
            "SECRET",
            {"val_loss": 0.42, "bert@step:10/accuracy": 0.81, "accuracy": 0.81},
        ),
        (
            "http://user:SECRET@proxy.example/v1/api\ncondition=bert@step:10 accuracy: 0.81",
            "SECRET",
            {"bert@step:10/accuracy": 0.81, "accuracy": 0.81},
        ),
        (
            "http://user:SECRET@proxy:8080\ncondition=bert@step:10 accuracy: 0.81",
            "SECRET",
            {"bert@step:10/accuracy": 0.81, "accuracy": 0.81},
        ),
        (
            "TensorBoard: http://tensorboard:6006\ncondition=bert@v1.0:10 accuracy: 0.81",
            None,
            {"bert@v1.0:10/accuracy": 0.81, "accuracy": 0.81},
        ),
        (
            "http://example.com\ncondition=bert@v1.0:10 accuracy: 0.81",
            None,
            {"bert@v1.0:10/accuracy": 0.81, "accuracy": 0.81},
        ),
    ):
        for pfx in ("", "Failed to parse: "):
            sample = pfx + raw_m if not raw_m.startswith("TensorBoard:") else raw_m
            red_m = _redact_colab_secrets(sample)
            if secret_tok is not None:
                assert secret_tok not in red_m, (sample, red_m)
            assert parse_metrics(red_m) == expected_metrics, (
                sample,
                red_m,
                parse_metrics(red_m),
            )
            assert _redact_colab_secrets(red_m) == red_m

    # R11-P1-3: Bracketed portless IPv6 hosts MUST NOT be misclassified as invalid port tails.
    red_ipv6_metric = _redact_colab_secrets(
        "Failed to parse: http://user:SECRET@[::1]\nloss=0.1234\ncondition=bert@step:10 accuracy: 0.81"
    )
    assert "SECRET" not in red_ipv6_metric and "loss=0.1234" in red_ipv6_metric
    assert parse_metrics(red_ipv6_metric) == {
        "bert@step:10/accuracy": 0.81,
        "accuracy": 0.81,
    }
    assert _redact_colab_secrets(red_ipv6_metric) == red_ipv6_metric

    red_ipv6_email = _redact_colab_secrets(
        "http://user:SECRET@[2001:db8::1]\ncontact@example.com"
    )
    assert red_ipv6_email == "http://[REDACTED]@[2001:db8::1]\ncontact@example.com"
    assert _redact_colab_secrets(red_ipv6_email) == red_ipv6_email

    # R11-P1-4: Intermediate `loss=...` metrics and emails behind non-letter lines MUST NOT
    # be masked by pure-newline word collapsing.
    for raw_inter in (
        "http://example.com\n123\nloss=0.1234\ncondition=bert@step:10 accuracy: 0.81",
        "Failed to parse: http://example.com\n123\nloss=0.1234\ncondition=bert@step:10 accuracy: 0.81",
        "http://example.com\n123\ncontact@example.com\ncondition=bert@step:10 accuracy: 0.81",
        "Failed to parse: http://example.com\n123\ncontact@example.com\ncondition=bert@step:10 accuracy: 0.81",
    ):
        red_inter = _redact_colab_secrets(raw_inter)
        assert red_inter == raw_inter, (raw_inter, red_inter)
        assert parse_metrics(red_inter) == {
            "bert@step:10/accuracy": 0.81,
            "accuracy": 0.81,
        }
    assert (
        _redact_colab_secrets("http://user:SECRET@proxy.example\n:error")
        == "http://[REDACTED]@proxy.example\n:error"
    )
    assert (
        _redact_colab_secrets("http://token@proxy.example\nval_loss:0.42\nbert@step:10")
        == "http://[REDACTED]@proxy.example\nval_loss:0.42\nbert@step:10"
    )
    for raw_kv_wrap in (
        "http://user:12345\ntok=123\n456@proxy.example:8080",
        "Failed to parse: http://user:12345\ntok=123\n456@proxy.example:8080",
    ):
        red_kvw = _redact_colab_secrets(raw_kv_wrap)
        assert (
            "12345" not in red_kvw
            and "tok=123" not in red_kvw
            and "456" not in red_kvw
            and "[REDACTED]@proxy.example:8080" in red_kvw
        ), (raw_kv_wrap, red_kvw)
        assert _redact_colab_secrets(red_kvw) == red_kvw

    # R11-P1-5: Plain & `Failed to parse:` wrapped email usernames (40/80-col, 3-line,
    # colon-boundary, numeric-prefix, path/query, single-label/portless proxy, `=`, spaces).
    for wrapped_email, leaks, want_host in (
        (
            "http://model.evaluation@research.example\n.org:exampleOnly@proxy.example:65536",
            ("model.evaluation", "research.example", "exampleOnly"),
            "[REDACTED]@proxy.example:65536",
        ),
        (
            "http://colab-automation-runner@my-very-long-gcp-project-id.iam.gserviceaccount.c\n"
            "om:s3cr3tPassWord@proxy.corp.example.org:65536",
            ("colab-automation-runner", "gserviceaccount", "s3cr3tPassWord"),
            "[REDACTED]@proxy.corp.example.org:65536",
        ),
        (
            "http://model.evaluation@research.example\n.org:exampleOnly@proxy.example\n:65536",
            ("model.evaluation", "research.example", "exampleOnly"),
            "[REDACTED]@proxy.example:65536",
        ),
        (
            "http://model.evaluation@research.example.org:\nexampleOnly@proxy.example:65536",
            ("model.evaluation", "research.example", "exampleOnly"),
            "[REDACTED]@proxy.example:65536",
        ),
        (
            "http://alice12345@corp.example.org:12345\nsecret@proxy.example:65536",
            ("alice12345", "corp.example", "12345", "secret"),
            "[REDACTED]@proxy.example:65536",
        ),
        (
            "http://alice@corp.example.org:65536/demo\n?note@proxy.example:8080",
            ("alice", "corp.example", "65536", "demo", "note"),
            "[REDACTED]@proxy.example:8080",
        ),
        (
            "http://model.evaluation@research.example\n.org:exampleOnly@proxy:65536",
            ("model.evaluation", "research.example", "exampleOnly"),
            "[REDACTED]@proxy:65536",
        ),
        (
            "http://model.evaluation@research.example\n.org:exampleOnly@proxy.example",
            ("model.evaluation", "research.example", "exampleOnly"),
            "[REDACTED]@proxy.example",
        ),
        (
            "http://alice@corp.example.org:\nkey=val@proxy.example:65536",
            ("alice", "corp.example", "key=val"),
            "[REDACTED]@proxy.example:65536",
        ),
        (
            "Failed to parse: http://alice@corp.ex\nample.org:my secret@proxy.example:65536",
            ("alice", "corp.ex", "secret"),
            "[REDACTED]@proxy.example:65536",
        ),
    ):
        red_em = _redact_colab_secrets(wrapped_email)
        for lk in leaks:
            assert lk not in red_em, (wrapped_email, lk, red_em)
        assert want_host in red_em, (wrapped_email, red_em)
        assert _redact_colab_secrets(red_em) == red_em

    # R11-P1-6: Escape-parity matching for `Port could not be cast to integer value as ...`
    # across `str`, `repr`, `json.dumps(str)`, and `json.dumps(repr)`.
    for bad_pw, leaks in (
        ("demo'color\"blue", ("demo", "color", "blue")),
        ("demo\\", ("demo",)),
        ("demo\\'tail", ("demo", "tail")),
        ("a'b\\c\"d", ("a'b", 'c"d')),
        ("only'single", ("only", "single")),
        ('only"double', ("only", "double")),
    ):
        with pytest.raises(ValueError) as exc_port:
            _ = urlsplit(f"http://user:{bad_pw}/part@proxy.example:8080").port
        err_port = exc_port.value
        for v_label, raw_v, is_json in (
            ("str", str(err_port), False),
            ("repr", repr(err_port), False),
            ("json_str", json.dumps({"err": str(err_port)}), True),
            ("json_repr", json.dumps({"err": repr(err_port)}), True),
            ("json2_str", json.dumps(json.dumps({"err": str(err_port)})), True),
            ("json2_repr", json.dumps(json.dumps({"err": repr(err_port)})), True),
            ("unbal_dquote_raw", 'note " ' + str(err_port) + " 'after'", False),
        ):
            red_v = _redact_colab_secrets(raw_v)
            for lk in leaks:
                assert lk not in red_v, (bad_pw, v_label, raw_v, red_v)
            assert "[REDACTED]" in red_v, (bad_pw, v_label, raw_v, red_v)
            if v_label == "repr":
                compile(red_v, "<repr>", "eval")
            if v_label == "unbal_dquote_raw":
                assert "'after'" in red_v, (bad_pw, raw_v, red_v)
            if is_json:
                parsed_v = json.loads(red_v)
                if v_label.startswith("json2_"):
                    parsed_v = json.loads(parsed_v)
                assert "[REDACTED]" in parsed_v["err"]
            assert _redact_colab_secrets(red_v) == red_v

    # R11-P1-10: `urllib3/util/connection.py:58` `'<host>', label empty or too long`
    # across raw, `repr`, `json.dumps`, and Rich 40/60/80-col wraps.
    for bad_host, leaks in (
        ("tok..s3cr3t", ("tok..s3cr3t", "s3cr3t")),
        ("a" * 65, ("aaaa",)),
        ("sec'ret..tok", ("sec'ret", "tok")),
        ('sec"ret..tok', ('sec"ret', "tok")),
    ):
        u3_lbl_err = urllib3.exceptions.LocationParseError(
            f"'{bad_host}', label empty or too long"
        )
        dquote_repr_lbl = repr(
            urllib3.exceptions.LocationParseError(
                f'"{bad_host}", label empty or too long'
            )
        )
        lbl_variants = [
            str(u3_lbl_err),
            repr(u3_lbl_err),
            dquote_repr_lbl,
            json.dumps({"err": str(u3_lbl_err)}),
            json.dumps({"err": repr(u3_lbl_err)}),
        ]
        for w in (40, 60, 80):
            buf_lbl = io.StringIO()
            Console(
                file=buf_lbl, width=w, force_terminal=False, highlight=False
            ).print(f"LocationParseError: {u3_lbl_err}")
            lbl_variants.append(buf_lbl.getvalue())
        for raw_lbl in lbl_variants:
            red_lbl = _redact_colab_secrets(raw_lbl)
            for lk in leaks:
                assert lk not in red_lbl, (bad_host, raw_lbl, red_lbl)
            assert "[REDACTED]" in red_lbl, (bad_host, raw_lbl, red_lbl)
            if raw_lbl in (repr(u3_lbl_err), dquote_repr_lbl):
                compile(red_lbl, "<repr>", "eval")
            if raw_lbl.startswith("{"):
                assert "[REDACTED]" in json.loads(red_lbl)["err"]
            assert _redact_colab_secrets(red_lbl) == red_lbl

    # Live `/Users/qinningxu/.local/bin/colab --auth oauth2 sessions` end-to-end checks
    # covering R11-P1-1, R11-P1-5 (40 & 80 col), and R11-P1-10 (`label empty or too long`).
    real_colab = resolve_colab_binary("colab")
    if real_colab:
        for cols, proxy_val, leak_toks in (
            (
                "80",
                "http://first.last:65536/demo?note@proxy.example:8080",
                ("first.last", "65536", "demo", "note"),
            ),
            (
                "80",
                "http://alice@corp.com:65536/demo?note@proxy.example:8080",
                ("alice", "corp.com", "65536", "demo", "note"),
            ),
            (
                "36",
                "http://alice@corp.com:65536/demo?note@proxy.example:8080",
                ("alice", "corp.com", "65536", "demo", "note"),
            ),
            (
                "40",
                "http://model.evaluation@research.example.org:exampleOnly@proxy.example:65536",
                ("model.evaluation", "research.example", "exampleOnly"),
            ),
            (
                "40",
                "http://model.evaluation@research.example.org:exampleOnly@proxy:65536",
                ("model.evaluation", "research.example", "exampleOnly"),
            ),
            (
                "40",
                "http://alice12345@corp.example.org:12345secret@proxy.example:65536",
                ("alice12345", "corp.example", "12345", "secret"),
            ),
            (
                "40",
                "http://model.evaluation@research.example.org:my secret@proxy.example:65536",
                ("model.evaluation", "research.example", "secret"),
            ),
            (
                "80",
                "http://colab-automation-runner@my-very-long-gcp-project-id.iam.gserviceaccount.com:s3cr3tPassWord@proxy.corp.example.org:65536",
                ("colab-automation-runner", "gserviceaccount", "s3cr3tPassWord"),
            ),
            (
                "80",
                "http://tok..s3cr3t/rest@proxy.example:8080",
                ("tok..s3cr3t", "s3cr3t"),
            ),
            (
                "80",
                "http://" + ("A" * 65) + "/rest@proxy.example:8080",
                ("aaaa", "AAAA"),
            ),
        ):
            with monkeypatch.context() as mp_r11:
                mp_r11.setenv("COLUMNS", cols)
                mp_r11.setenv("HTTPS_PROXY", proxy_val)
                mp_r11.setenv("HTTP_PROXY", proxy_val)
                live_env = build_colab_cli_env(
                    ColabCliConfig(colab_binary=real_colab, auto_proxy=False)
                )
                cp_r11 = subprocess.run(
                    [real_colab, "--auth", "oauth2", "sessions"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=live_env,
                    timeout=20,
                    check=False,
                )
                raw_r11 = f"{cp_r11.stdout}\n{cp_r11.stderr}".strip()
                red_r11 = _redact_colab_secrets(raw_r11)
                for lk in leak_toks:
                    assert lk not in red_r11, (cols, proxy_val, lk, red_r11[-300:])
                assert "[REDACTED]" in red_r11, (cols, proxy_val, red_r11[-300:])
                assert _redact_colab_secrets(red_r11) == red_r11


def test_r12_p1_colab_redaction_wrap_unicode_kv_and_query_regressions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R12-P1-1,2,3,4,6,7: Rich comma-wrap, Unicode ports, email+@ wraps, non-numeric :tag metrics, =/single-label proxies, and 3-line query wraps."""
    import subprocess

    from researchclaw.experiment.colab_cli_sandbox import (
        ColabCliConfig,
        _redact_colab_secrets,
        build_colab_cli_env,
        resolve_colab_binary,
    )
    from researchclaw.experiment.sandbox import parse_metrics

    # R12-P1-1: Rich wraps right before `, label empty or too long` (synthetic + live 40/60/80/100-col)
    for wrapped_lbl in (
        "LocationParseError: Failed to parse: \n'tok..s3cr3t'\n, label empty or too long",
        "LocationParseError: Failed to parse: \n\"tok..s3cr3t\"\n, label empty or too long",
    ):
        red_lbl = _redact_colab_secrets(wrapped_lbl)
        assert "tok.." not in red_lbl and "s3cr3t" not in red_lbl, red_lbl
        assert "[REDACTED]" in red_lbl, red_lbl
        assert _redact_colab_secrets(red_lbl) == red_lbl

    # R12-P1-2: Unicode non-decimal digits (`²`, `³`, `₁`, `①`) MUST NOT raise ValueError
    for ch in ("²", "³", "₁", "①"):
        for raw_uni in (
            f"http://user:pass@localhost:{ch}\nnext",
            f"Failed to parse: http://user:pass@host:{ch}\nnext",
            f"http://user:pass@proxy.example:{ch}/path?email=a@b.com",
        ):
            red_uni = _redact_colab_secrets(raw_uni)
            assert "pass" not in red_uni, (ch, raw_uni, red_uni)
            assert "[REDACTED]" in red_uni, (ch, raw_uni, red_uni)
            assert _redact_colab_secrets(red_uni) == red_uni

    # R12-P1-3: Wrapped email username + `@` in password
    for raw_em, leaks_em in (
        (
            "http://alice@corp.com:p@ss.word123456789\n0@proxy.corp.com:65536",
            ("alice", "ss.word"),
        ),
        (
            "http://colab-runner@corp.example.org:mySuperLongP@ss.word12345678901234567890123\n4@proxy.example.org:65536",
            ("colab-runner", "mySuperLongP", "ss.word"),
        ),
    ):
        for pfx in ("", "InvalidURL: Failed to parse: \n"):
            red_em = _redact_colab_secrets(pfx + raw_em)
            for lk in leaks_em:
                assert lk not in red_em, (pfx + raw_em, lk, red_em)
            assert "[REDACTED]@proxy." in red_em, (pfx + raw_em, red_em)
            assert _redact_colab_secrets(red_em) == red_em

    # R12-P1-4: Non-numeric `:tag` KV tokens (Git SSH / Docker / HF refs) MUST NOT drop metrics
    for raw_tag, expected_tag_metrics in (
        (
            "TensorBoard: http://tensorboard:6006\ncondition=git@github.com:lab/model.git accuracy: 0.81",
            {"git@github.com:lab/model.git/accuracy": 0.81, "accuracy": 0.81},
        ),
        (
            "http://example.com\ncondition=git@github.com:lab/model.git accuracy: 0.81",
            {"git@github.com:lab/model.git/accuracy": 0.81, "accuracy": 0.81},
        ),
        (
            "http://tensorboard:6006\nimage=user@registry.io:latest accuracy: 0.81",
            {"accuracy": 0.81},
        ),
        (
            "http://example.com\nimage=repo@registry.io:v2-prod loss: 0.12",
            {"loss": 0.12},
        ),
        (
            "http://localhost:8888\nrepo=org@hf.co:main/weights accuracy: 0.91",
            {"accuracy": 0.91},
        ),
        (
            "http://tensorboard:6006\ncondition=git@[::1]:lab/repo accuracy: 0.81",
            {"git@[::1]:lab/repo/accuracy": 0.81, "accuracy": 0.81},
        ),
    ):
        red_tag = _redact_colab_secrets(raw_tag)
        assert red_tag == raw_tag, (raw_tag, red_tag)
        assert parse_metrics(red_tag) == expected_tag_metrics, (
            raw_tag,
            parse_metrics(red_tag),
        )

    # R12-P1-6: Dotted/path `@`-in-password URLs with `=` tail or single-label internal proxy
    for raw_p6, leaks_p6 in (
        (
            "http://user:p@ss.word1234567890123456789\nk=v@proxy.example:65536",
            ("ss.word", "k=v"),
        ),
        (
            "http://user:p@ss.word12345678901234567890123456789012345678901234567890123456789\nk=v@proxy.example:65536",
            ("ss.word", "k=v"),
        ),
        (
            "http://alice@corp.com:p@ss.word123456789\ntok=sec@proxy.corp.com:65536",
            ("alice", "ss.word", "tok=sec"),
        ),
        (
            "http://user:p@ss.word\nk=v@[::1]:8080",
            ("ss.word", "k=v"),
        ),
        (
            "http://user:p@ss.word1234567890123456789\nmoresecret@squid:65536",
            ("ss.word", "moresecret"),
        ),
        (
            "http://user:p@ss.word12345678901234567890123456789012345678901234567890123456789\nmoresecret@squid:65536",
            ("ss.word", "moresecret"),
        ),
        (
            "InvalidURL: Failed to parse: http://user:p@ss.word secret_tok@proxy:65536",
            ("ss.word", "secret_tok"),
        ),
        (
            "http://user:p@a.b:12/secret\n1234@proxy:65536",
            ("a.b:12", "secret", "1234"),
        ),
        (
            "http://alice@corp.example:1234\nsecretpass@squid:3128",
            ("alice", "corp.example", "1234", "secretpass"),
        ),
    ):
        red_p6 = _redact_colab_secrets(raw_p6)
        for lk in leaks_p6:
            assert lk not in red_p6, (raw_p6, lk, red_p6)
        assert "[REDACTED]@" in red_p6, (raw_p6, red_p6)
        assert _redact_colab_secrets(red_p6) == red_p6

    # R12-P1-7: 3-line wrapped proxy URL with query string after email-like segment + wrapped `?\nfoo=bar`
    for raw_p7, leaks_p7 in (
        (
            "InvalidURL: Failed to parse: \nhttps://user:p@ss12345678901234567890123\nsecret.token12345678901234@proxy.internl\n:65536/connect?foo=bar",
            ("p@ss", "secret.token"),
        ),
        (
            "InvalidURL: Failed to parse: \nhttps://svc-account.corp.example.org:808\nsecret.token12345678901234@proxy.internl\n:65536/connect?foo=bar",
            ("svc-account", "808", "secret.token"),
        ),
        (
            "InvalidURL: Failed to parse: \nhttps://alice.longname@corp.example.org:\nsecret.token12345678901234@proxy.internl\n:65536/connect?foo=bar",
            ("alice.longname", "corp.example.org", "secret.token"),
        ),
        (
            "InvalidURL: Failed to parse: \nhttps://user:p@ss12345678901234567890123\nsecret.token12345678901234@proxy.internl\n:65536/connect?\nfoo=bar",
            ("p@ss", "secret.token"),
        ),
        (
            "https://user:p@ss12345678901234567890123\nsecret.token12345678901234@proxy.internl\n:65536/connect?foo=bar",
            ("p@ss", "secret.token"),
        ),
        (
            "https://svc-account.corp.example.org:808\nsecret.token12345678901234@proxy.internl\n:65536/connect?foo=bar",
            ("svc-account", "808", "secret.token"),
        ),
        (
            "https://alice.longname@corp.example.org:\nsecret.token12345678901234@proxy.internl\n:65536/connect?foo=bar",
            ("alice.longname", "corp.example.org", "secret.token"),
        ),
    ):
        red_p7 = _redact_colab_secrets(raw_p7)
        for lk in leaks_p7:
            assert lk not in red_p7, (raw_p7, lk, red_p7)
        assert "[REDACTED]@proxy.internl:65536/connect?" in red_p7, (raw_p7, red_p7)
        assert _redact_colab_secrets(red_p7) == red_p7

    benign_email_metric = (
        "http://example.com\n123\ncontact@example.com\n"
        "condition=bert@step:10 accuracy: 0.81"
    )
    red_benign_em = _redact_colab_secrets(benign_email_metric)
    assert red_benign_em == benign_email_metric
    assert parse_metrics(red_benign_em) == {
        "bert@step:10/accuracy": 0.81,
        "accuracy": 0.81,
    }

    # R12-P1-7 query/path/frag-with-`@` across 2/3/4-line wraps, KV tails, IPv6, and non-corruption guards
    for raw_qat, leaks_qat in (
        (
            "InvalidURL: Failed to parse: \nhttps://user:p@ss12345678901234567890123\nsecret.token12345678901234@proxy.internl\n:65536/connect?u=a@b.com",
            ("p@ss", "secret.token"),
        ),
        (
            "InvalidURL: Failed to parse: \nhttps://svc-account.corp.example.org:808\nsecret.token12345678901234@proxy.internl\n:65536/connect?u=a@b.com",
            ("svc-account", "secret.token"),
        ),
        (
            "InvalidURL: Failed to parse: \nhttps://alice.longname@corp.example.org:\nsecret.token12345678901234@proxy.internl\n:65536/connect?u=a@b.com",
            ("alice.longname", "secret.token"),
        ),
        (
            "https://user:p@ss.word123456789012345678\n@proxy.internl:8080/connect?u=a@b.com",
            ("ss.word",),
        ),
        (
            "http://user:p@ss.word1234567890123456789\nk=v@proxy.example:65536/connect?u=a@b.com",
            ("ss.word", "k=v"),
        ),
        (
            "http://user:12345\ntok=123\n456@proxy.example:8080/connect?u=a@b.com",
            ("12345", "tok=123", "456"),
        ),
        (
            "http://user:12345\ntok=123\n456@proxy.example\n:8080/connect?u=a@b.com",
            ("12345", "tok=123", "456"),
        ),
        (
            "InvalidURL: Failed to parse: \nhttps://user:p@ss12345678901234567890123\nsecret.token1234567890123456789012@squid\n:65536/connect?u=a@b.com",
            ("p@ss", "secret.token"),
        ),
        (
            "InvalidURL: Failed to parse: \nhttps://user:p@ss word123456789012345678\n90@proxy.internl:8080/connect?u=a@b.com",
            ("word1234", "90@proxy"),
        ),
        (
            "http://user:12345\nsecret@[::1]/connect?u=a@b.com",
            ("12345", "secret"),
        ),
        (
            "http://model.evaluation@research.example\n.org:exampleOnly@proxy.example/connect?u=a@b.com",
            ("model.evaluation", "exampleOnly"),
        ),
    ):
        red_qat = _redact_colab_secrets(raw_qat)
        for lk in leaks_qat:
            assert lk not in red_qat, (raw_qat, lk, red_qat)
        assert "[REDACTED]@" in red_qat, (raw_qat, red_qat)
        assert _redact_colab_secrets(red_qat) == red_qat

    for raw_keep, expected_keep in (
        (
            "http://user:pass@proxy.example:8080/v1/api\nbuild@abc123",
            "http://[REDACTED]@proxy.example:8080/v1/api\nbuild@abc123",
        ),
        (
            "http://user:pass@proxy.example:8080\n/home/user/run@step1",
            "http://[REDACTED]@proxy.example:8080\n/home/user/run@step1",
        ),
        (
            "http://example.com\n123\ncontact@example.com\n/foo?bar=1@baz.com:8080\ncondition=bert@step:10 accuracy: 0.81",
            "http://example.com\n123\ncontact@example.com\n/foo?bar=1@baz.com:8080\ncondition=bert@step:10 accuracy: 0.81",
        ),
        (
            "http://user:SECRET@proxy.example:8080/v1/api?email=a@b.com\ncondition=bert@step:10 accuracy: 0.81",
            "http://[REDACTED]@proxy.example:8080/v1/api?email=a@b.com\ncondition=bert@step:10 accuracy: 0.81",
        ),
    ):
        red_keep = _redact_colab_secrets(raw_keep)
        assert red_keep == expected_keep, (raw_keep, red_keep)
        assert _redact_colab_secrets(red_keep) == red_keep

    # Live `/Users/qinningxu/.local/bin/colab --auth oauth2 sessions` checks for R12-P1-1,3,6,7
    real_colab = resolve_colab_binary("colab")
    if real_colab:
        live_cases: list[tuple[str, str, tuple[str, ...], bool]] = [
            (
                "40",
                "http://" + "tok.." + ("s" * (38 - 5)) + "/rest@proxy.example:8080",
                ("tok..", "ssssss"),
                True,
            ),
            (
                "60",
                "http://" + "tok.." + ("s" * (58 - 5)) + "/rest@proxy.example:8080",
                ("tok..", "ssssss"),
                False,
            ),
            (
                "80",
                "http://" + "tok.." + ("s" * (78 - 5)) + "/rest@proxy.example:8080",
                ("tok..", "ssssss"),
                True,
            ),
            (
                "100",
                "http://" + "tok.." + ("s" * (98 - 5)) + "/rest@proxy.example:8080",
                ("tok..", "ssssss"),
                False,
            ),
            (
                "40",
                "http://" + "tok'.." + ("s" * (38 - 6)) + "/rest@proxy.example:8080",
                ("tok'", "ssssss"),
                True,
            ),
            (
                "40",
                "http://alice@corp.com:p@ss.word1234567890@proxy.corp.com:65536",
                ("alice", "ss.word"),
                False,
            ),
            (
                "80",
                "http://colab-runner@corp.example.org:mySuperLongP@ss.word123456789012345678901234@proxy.example.org:65536",
                ("colab-runner", "mySuperLongP", "ss.word"),
                False,
            ),
            (
                "40",
                "http://user:p@ss.word1234567890123456789k=v@proxy.example:65536",
                ("ss.word", "k=v"),
                False,
            ),
            (
                "40",
                "http://user:p@ss.word1234567890123456789moresecret@squid:65536",
                ("ss.word", "moresecret"),
                False,
            ),
            (
                "40",
                "https://user:p@ss12345678901234567890123secret.token12345678901234@proxy.internl:65536/connect?foo=bar",
                ("p@ss", "secret.token"),
                False,
            ),
            (
                "40",
                "https://user:p@ss12345678901234567890123secret.token12345678901234@proxy.internl:65536/connect?u=a@b.com",
                ("p@ss", "secret.token"),
                False,
            ),
            (
                "40",
                "https://svc-account.corp.example.org:808secret.token12345678901234@proxy.internl:65536/connect?u=a@b.com",
                ("svc-account", "secret.token"),
                False,
            ),
            (
                "40",
                "https://alice.longname@corp.example.org:secret.token12345678901234@proxy.internl:65536/connect?u=a@b.com",
                ("alice.longname", "secret.token"),
                False,
            ),
            (
                "40",
                "http://user:p@ss.word1234567890123456789k=v@proxy.example:65536/connect?u=a@b.com",
                ("ss.word", "k=v"),
                False,
            ),
            (
                "40",
                "https://user:p@ss12345678901234567890123secret.token12345678901234@proxy.internl:65536/connect#u=a@b.com",
                ("p@ss", "secret.token"),
                False,
            ),
            (
                "40",
                "https://user:p@ss12345678901234567890123secret.token12345678901234@proxy.internl:65536/users/a@b.com",
                ("p@ss", "secret.token"),
                False,
            ),
            (
                "80",
                "https://colab-runner@corp.example.org:mySuperLongP@ss.word123456789012345678901234@proxy.example.org:65536/connect?u=a@b.com",
                ("colab-runner", "mySuperLongP", "ss.word"),
                False,
            ),
        ]
        for cols, proxy_val, leak_toks, check_serialized in live_cases:
            with monkeypatch.context() as mp_r12:
                mp_r12.setenv("COLUMNS", cols)
                mp_r12.setenv("HTTPS_PROXY", proxy_val)
                mp_r12.setenv("HTTP_PROXY", proxy_val)
                live_env = build_colab_cli_env(
                    ColabCliConfig(colab_binary=real_colab, auto_proxy=False)
                )
                cp_r12 = subprocess.run(
                    [real_colab, "--auth", "oauth2", "sessions"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=live_env,
                    timeout=20,
                    check=False,
                )
                raw_r12 = f"{cp_r12.stdout}\n{cp_r12.stderr}".strip()
                red_r12 = _redact_colab_secrets(raw_r12)
                for lk in leak_toks:
                    assert lk not in red_r12, (cols, proxy_val, lk, red_r12[-300:])
                assert "[REDACTED]" in red_r12, (cols, proxy_val, red_r12[-300:])
                assert _redact_colab_secrets(red_r12) == red_r12
                if check_serialized:
                    red_json = _redact_colab_secrets(json.dumps({"stderr": raw_r12}))
                    red_repr = _redact_colab_secrets(repr(raw_r12))
                    for ser_lbl, ser_red in (("json", red_json), ("repr", red_repr)):
                        for lk in leak_toks:
                            assert lk not in ser_red, (cols, proxy_val, ser_lbl, lk, ser_red[-300:])
                        assert "[REDACTED]" in ser_red, (cols, proxy_val, ser_lbl)
                        assert _redact_colab_secrets(ser_red) == ser_red
                    assert "[REDACTED]" in json.loads(red_json)["stderr"]
                    compile(red_repr, "<repr>", "eval")


def test_r13_p1_colab_sandbox_lock_wrapped_tokens_proxy_and_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 14 regressions for R13-P1-1, R13-P1-2, R13-P1-3, R13-P1-5, R13-P1-6, R13-P1-8, R13-P1-9a..d."""
    import concurrent.futures
    import os
    import subprocess
    import sys
    import threading
    import time

    from researchclaw.config import ColabCliConfig
    from researchclaw.experiment.colab_cli_sandbox import (
        ColabCliSandbox,
        _acquire_state_sandbox_lock,
        _redact_colab_secrets,
        _sandbox_lock_path_for_state,
        build_colab_cli_env,
        resolve_colab_binary,
    )
    from researchclaw.experiment.sandbox import parse_metrics

    # ------------------------------------------------------------------
    # R13-P1-1: Multi-`@` `/`/`?`/`#` wrapped proxy URLs redact completely while
    # preserving next-line metrics (`bot@other.example:8080\naccuracy: 0.81`) and logs.
    # ------------------------------------------------------------------
    for raw_p1, leaks_p1 in (
        ("http://user:p@ss/word@\nproxy.example:8080", ("ss", "word")),
        ("http://user:p@ss?word@\nproxy.example:8080", ("ss", "word")),
        ("http://user:p@ss#word@\nproxy.example:8080", ("ss", "word")),
        ("http://user:p@ss/word@\n[::1]:8080", ("ss", "word")),
        ("http://user:p@ss?k=v@proxy.\nexample:8080", ("ss", "k=v")),
        ("http://user:p@ss?k=v@127.\n0.0.1:8080", ("ss", "k=v")),
        ("http://user:p@ss/word@\nproxy.example", ("ss", "word")),
        ("http://user:p@ss?word@\nproxy.example", ("ss", "word")),
        ("http://user:p@ss#word@\nproxy.example", ("ss", "word")),
        ("http://user:p@ss/word@\n[::1]", ("ss", "word")),
        ("http://user:p@ss/word@proxy.\nexample", ("ss", "word")),
    ):
        red_p1 = _redact_colab_secrets(raw_p1)
        for lk in leaks_p1:
            assert lk not in red_p1, (raw_p1, lk, red_p1)
        assert "[REDACTED]@" in red_p1, (raw_p1, red_p1)
        assert _redact_colab_secrets(red_p1) == red_p1

    guard_p1_metric = (
        "http://user:pass@proxy.example/v1/bot@other.example:8080\naccuracy: 0.81"
    )
    red_g1 = _redact_colab_secrets(guard_p1_metric)
    assert "pass" not in red_g1 and "[REDACTED]@" in red_g1, red_g1
    assert parse_metrics(red_g1) == {"accuracy": 0.81}, red_g1
    assert _redact_colab_secrets(red_g1) == red_g1

    guard_p1_build = "http://user:pass@proxy.example:8080/v1/api\nbuild@abc123"
    red_g2 = _redact_colab_secrets(guard_p1_build)
    assert red_g2 == "http://[REDACTED]@proxy.example:8080/v1/api\nbuild@abc123", red_g2

    # ------------------------------------------------------------------
    # R13-P1-3 & R13-P1-8: All 7 ML metric-preservation cases after complete URLs.
    # ------------------------------------------------------------------
    for raw_m7, exp_m7 in (
        (
            "http://user:pass@proxy.example:8080\neval\naccuracy:0.81\ntrain@gpu0:1",
            {"accuracy": 0.81},
        ),
        (
            "Failed to parse: http://user:pass@proxy.example:8080\naccuracy: 0.81\ntrain@gpu0:1",
            {"accuracy": 0.81},
        ),
        (
            "https://user:pw@mlflow.example\ncondition=ssh://git@github.com:22/org/model.git accuracy: 0.81",
            {
                "ssh://git@github.com:22/org/model.git/accuracy": 0.81,
                "accuracy": 0.81,
            },
        ),
        (
            "https://user:pw@mlflow.example\ncondition=foo/bar?notify=ops@alert.internal:8080 accuracy: 0.81",
            {
                "foo/bar?notify=ops@alert.internal:8080/accuracy": 0.81,
                "accuracy": 0.81,
            },
        ),
        (
            "https://user:pw@mlflow.example\ncondition=ops@alert.internal:8080 accuracy: 0.81",
            {
                "ops@alert.internal:8080/accuracy": 0.81,
                "accuracy": 0.81,
            },
        ),
        (
            "http://localhost:6006\nloss:0.42\ngit@github.com:lab/model.git",
            {"loss": 0.42},
        ),
        (
            "http://localhost:6006\naccuracy:0.81\ntrain@gpu0:1",
            {"accuracy": 0.81},
        ),
        (
            "http://localhost:6006\nloss:1e-3\ntrain@gpu0:1",
            {"loss": 1e-3},
        ),
        (
            "http://localhost:6006\nloss:-0.42\ntrain@gpu0:1",
            {"loss": -0.42},
        ),
        (
            "Failed to parse: http://user:pass@proxy.example:8080\nloss:1e-3\nops@alert.internal:8080",
            {"loss": 1e-3},
        ),
        (
            "Failed to parse: http://user:pass@proxy.example:8080\naccuracy : 0.81\nops@alert.internal:8080",
            {"accuracy": 0.81},
        ),
        (
            "http://user:pass@proxy.example:8080\neval\nloss:-0.42\nops@alert.internal:8080",
            {"loss": -0.42},
        ),
    ):
        red_m7 = _redact_colab_secrets(raw_m7)
        assert "pass@" not in red_m7 and "pw@" not in red_m7, (raw_m7, red_m7)
        assert parse_metrics(red_m7) == exp_m7, (raw_m7, red_m7, parse_metrics(red_m7))
        assert _redact_colab_secrets(red_m7) == red_m7

    # Plain-stdout `:tag` KV guards stay intact alongside R13-P1-2.
    for raw_kv_guard in (
        "http://tensorboard:6006\ncondition=git@github.com:lab/model.git accuracy: 0.81",
        "http://tensorboard:6006\nimage=user@registry.io:latest accuracy: 0.81",
        "http://localhost:8888\nrepo=org@hf.co:main/weights accuracy: 0.91",
    ):
        assert _redact_colab_secrets(raw_kv_guard) == raw_kv_guard

    # ------------------------------------------------------------------
    # R13-P1-5: Wrapped `https://` AND `wss://` Colab runtime query tokens
    # (both split key names and split multi-line values), stopping before ML metrics.
    # ------------------------------------------------------------------
    for raw_tok, leak_toks, keep_sub, exp_tok_m in (
        (
            "RuntimeError: 401 Client Error: Unauthorized for url: \n"
            "https://8080-m-s-abc123.prod.colab.dev/api/contents/worksp\n"
            "ace/main.py?authuser=0&colab-runtime-\n"
            "proxy-token=DUMMYCONTENTS1234567890\n"
            "TAILCONTENTS987654321\n"
            "accuracy: 0.91",
            ("DUMMYCONTENTS", "TAILCONTENTS"),
            "accuracy: 0.91",
            {"accuracy": 0.91},
        ),
        (
            "wss://8080-m-s-abc123.prod.colab.dev/api/kernels/1234-5678/channels"
            "?session_id=abc123&token=DUMMYWS1234567890\n"
            "TIMEDUMMYRUNTIMEDUMMYRUNTIMEDUMMYRUNTIME\n"
            "loss:0.42",
            ("DUMMYWS", "TIMEDUMMY"),
            "loss:0.42",
            {"loss": 0.42},
        ),
        (
            "wss://8080-m-s-abc123.prod.colab.dev/colab/ssh"
            "?colab-runtime-proxy-token=DUMMYSSH1234567890\n"
            "TAILSSH987654321==\n"
            "val_loss=0.123\n"
            "SUMMARY condition=base metric=accuracy mean=0.88 std=0.01",
            ("DUMMYSSH", "TAILSSH"),
            "val_loss=0.123",
            {
                "base/accuracy": 0.88,
                "base/accuracy_mean": 0.88,
                "base/accuracy_std": 0.01,
                "accuracy": 0.88,
            },
        ),
        (
            "wss://8080-m-s-abc123.prod.colab.dev/api/kernels/1234/channels"
            "?session_id=abc123&tok\nen=DUMMYKEYSPLIT\nTAILKEYSPLIT&extra=ok",
            ("DUMMYKEYSPLIT", "TAILKEYSPLIT"),
            "&extra=ok",
            {},
        ),
        (
            "https://8080-m-s-abc123.prod.colab.dev/api/kernels/1/channels"
            "?token=DUMMY123\nloss:1e-3",
            ("DUMMY123",),
            "loss:1e-3",
            {"loss": 1e-3},
        ),
        (
            "https://8080-m-s-abc123.prod.colab.dev/api/kernels/1/channels"
            "?token=DUMMY123\nloss:-0.42",
            ("DUMMY123",),
            "loss:-0.42",
            {"loss": -0.42},
        ),
        (
            "https://8080-m-s-abc123.prod.colab.dev/api/kernels/1/channels"
            "?token=DUMMY123\ndelta:+0.15",
            ("DUMMY123",),
            "delta:+0.15",
            {"delta": 0.15},
        ),
        (
            "https://8080-m-s-abc123.prod.colab.dev/api/kernels/1/channels"
            "?token=DUMMY123\naccuracy : 0.91",
            ("DUMMY123",),
            "accuracy : 0.91",
            {"accuracy": 0.91},
        ),
        (
            "https://8080-m-s-abc123.prod.colab.dev/api/kernels/1/channels"
            "?token=DUMMY123\nval_loss : -1.2e-3",
            ("DUMMY123",),
            "val_loss : -1.2e-3",
            {"val_loss": -0.0012},
        ),
        (
            "https://8080-m-s-abc123.prod.colab.dev/api"
            "?token=[REDACTED]&refresh_token=AAA111\nBBB222",
            ("AAA111", "BBB222"),
            "token=[REDACTED]&refresh_token=[REDACTED]",
            {},
        ),
        (
            "https://8080-m-s-abc123.prod.colab.dev/api"
            "?filter[a]=1&token=AAA111\nBBB222",
            ("AAA111", "BBB222"),
            "filter[a]=1&token=[REDACTED]",
            {},
        ),
    ):
        red_tok = _redact_colab_secrets(raw_tok)
        for lk in leak_toks:
            assert lk not in red_tok, (raw_tok, lk, red_tok)
        assert "[REDACTED]" in red_tok and keep_sub in red_tok, (raw_tok, red_tok)
        assert parse_metrics(red_tok) == exp_tok_m, (
            raw_tok,
            red_tok,
            parse_metrics(red_tok),
        )
        assert _redact_colab_secrets(red_tok) == red_tok
        # Serialized JSON & repr wraps MUST stay valid, leak-free, metric-preserving, and idempotent.
        red_tok_json = _redact_colab_secrets(json.dumps({"stderr": raw_tok}))
        red_tok_repr = _redact_colab_secrets(repr(raw_tok))
        for ser_lbl, ser_red in (("json", red_tok_json), ("repr", red_tok_repr)):
            for lk in leak_toks:
                assert lk not in ser_red, (raw_tok, ser_lbl, lk, ser_red)
            assert "[REDACTED]" in ser_red, (raw_tok, ser_lbl, ser_red)
            assert _redact_colab_secrets(ser_red) == ser_red
        parsed_json_stderr = json.loads(red_tok_json)["stderr"]
        assert parse_metrics(parsed_json_stderr) == exp_tok_m, (
            raw_tok,
            parsed_json_stderr,
        )
        compile(red_tok_repr, "<repr>", "eval")

    # Scalar KV guard for R13-P1-9d: never swallow numeric scalar KV metrics even under `Failed to parse:`.
    guard_9d = "Failed to parse: http://user:SECRET@proxy.example\nloss=0.42\n@other.example:8080\naccuracy: 0.91"
    red_g9d = _redact_colab_secrets(guard_9d)
    assert "SECRET" not in red_g9d and "loss=0.42" in red_g9d, red_g9d
    assert parse_metrics(red_g9d) == {"accuracy": 0.91}, red_g9d

    # Live 40-col `colab` checks for R13-P1-2 & R13-P1-9a..d + live Rich 80-col `https://`/`wss://`
    # + live `google-colab-cli 0.8.1` `StateStore` inside `_acquire_state_sandbox_lock` (zero deadlock!).
    real_colab = resolve_colab_binary("colab")
    if real_colab:
        for cols, proxy_val, leak_toks in (
            (
                "40",
                "http://svc:p@secret.person:65536/folderabcd=TESTPASS@proxy.example:port",
                ("TESTPASS", "secret.person"),
            ),
            (
                "40",
                "http://user:p@ss.word1234567890123456789k=v@squid:65536",
                ("ss.word", "k=v"),
            ),
            (
                "40",
                "http://u:p@a.b:65536/xxxxxxxxxxTESTPASS@proxy.example:8080",
                ("TESTPASS", "a.b:65536"),
            ),
            (
                "40",
                "http://u:65536/p?u=" + ("x" * 48) + "TESTPASS@a.bc@proxy.example:8080",
                ("TESTPASS", "a.bc"),
            ),
            (
                "40",
                "http://u:p@a.b k=" + ("x" * 30) + "TESTPASS@proxy.example:65536",
                ("TESTPASS", "a.b"),
            ),
        ):
            with monkeypatch.context() as mp_r13:
                mp_r13.setenv("COLUMNS", cols)
                mp_r13.setenv("HTTPS_PROXY", proxy_val)
                mp_r13.setenv("HTTP_PROXY", proxy_val)
                live_env = build_colab_cli_env(
                    ColabCliConfig(colab_binary=real_colab, auto_proxy=False)
                )
                cp_r13 = subprocess.run(
                    [real_colab, "--auth", "oauth2", "sessions"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=live_env,
                    timeout=20,
                    check=False,
                )
                raw_r13 = f"{cp_r13.stdout}\n{cp_r13.stderr}".strip()
                red_r13 = _redact_colab_secrets(raw_r13)
                for lk in leak_toks:
                    assert lk not in red_r13, (cols, proxy_val, lk, red_r13[-350:])
                assert "[REDACTED]@" in red_r13, (cols, proxy_val, red_r13[-350:])
                assert _redact_colab_secrets(red_r13) == red_r13

        # Inspect colab's Python interpreter for live Rich 80-col/40-col & StateStore non-deadlock checks.
        colab_shebang = ""
        try:
            first_ln = Path(real_colab).read_text(encoding="utf-8", errors="ignore").splitlines()[0]
            if first_ln.startswith("#!"):
                colab_shebang = first_ln[2:].strip()
        except OSError:
            colab_shebang = ""
        if colab_shebang and Path(colab_shebang).is_file():
            # Live Rich 80-col & 40-col wrapped `https://` and `wss://` runtime token tracebacks.
            cp_rich = subprocess.run(
                [
                    colab_shebang,
                    "-c",
                    (
                        "import io, json\n"
                        "from rich.console import Console\n"
                        "from rich.traceback import Traceback\n"
                        "outs = []\n"
                        "for cols in (80, 40):\n"
                        "    for url in (\n"
                        "        'https://8080-m-s-abc123.prod.colab.dev/api/contents/workspace/main.py?authuser=0&colab-runtime-proxy-token=DUMMYRUNTIMEDUMMYRUNTIMEDUMMYRUNTIMEDUMMYRUNTIME',\n"
                        "        'wss://8080-m-s-abc123.prod.colab.dev/api/kernels/1234-5678/channels?session_id=abc123&token=DUMMYRUNTIMEDUMMYRUNTIMEDUMMYRUNTIMEDUMMYRUNTIME',\n"
                        "        'wss://8080-m-s-abc123.prod.colab.dev/colab/ssh?colab-runtime-proxy-token=DUMMYRUNTIMEDUMMYRUNTIMEDUMMYRUNTIMEDUMMYRUNTIME',\n"
                        "    ):\n"
                        "        buf = io.StringIO()\n"
                        "        c = Console(file=buf, width=cols, force_terminal=False, color_system=None)\n"
                        "        try:\n"
                        "            raise RuntimeError(f'401 Client Error: Unauthorized for url: {url}')\n"
                        "        except Exception:\n"
                        "            c.print(Traceback())\n"
                        "        outs.append(buf.getvalue())\n"
                        "print(json.dumps(outs))\n"
                    ),
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=True,
            )
            for tb_text in json.loads(cp_rich.stdout):
                red_tb = _redact_colab_secrets(tb_text)
                assert "DUMMYRUNTIME" not in red_tb, red_tb[-400:]
                assert "RUNTIMEDUMMY" not in red_tb, red_tb[-400:]
                assert "[REDACTED]" in red_tb, red_tb[-400:]
                assert _redact_colab_secrets(red_tb) == red_tb
                for ser_tb in (
                    _redact_colab_secrets(json.dumps({"stderr": tb_text})),
                    _redact_colab_secrets(repr(tb_text)),
                ):
                    assert "DUMMYRUNTIME" not in ser_tb, ser_tb[-400:]
                    assert "RUNTIMEDUMMY" not in ser_tb, ser_tb[-400:]
                    assert "[REDACTED]" in ser_tb, ser_tb[-400:]
                    assert _redact_colab_secrets(ser_tb) == ser_tb

            # Live `google-colab-cli 0.8.1` `StateStore(sf).add(...)` inside `_acquire_state_sandbox_lock(sf)`
            # MUST NOT deadlock with `filelock.ReadWriteLock(f"{sf}.lock")`!
            live_sf = tmp_path / "live_statestore_sessions.json"
            with _acquire_state_sandbox_lock(live_sf):
                cp_st = subprocess.run(
                    [
                        colab_shebang,
                        "-c",
                        (
                            "import sys\n"
                            "from colab_cli.state import SessionState, StateStore\n"
                            "st = StateStore(sys.argv[1])\n"
                            "st.add(SessionState(name='s-live', token='tok', url='https://example.invalid', endpoint='m-s-live1'))\n"
                            "got = st.get('s-live')\n"
                            "assert got is not None and got.endpoint == 'm-s-live1'\n"
                        ),
                        str(live_sf),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=True,
                )
                assert cp_st.returncode == 0
            assert Path(f"{live_sf}.sandbox.lock").exists()
            assert Path(f"{live_sf}.lock").exists()

    # ------------------------------------------------------------------
    # R13-P1-6: Multi-thread AND multi-process concurrent `_ensure_session()` sharing
    # `session_name` and state store MUST serialize via `.sandbox.lock`, rotate colliding
    # names, capture distinct endpoints, never kill peer VMs, and clean ephemeral `.sandbox.lock`.
    # ------------------------------------------------------------------
    fake_cli = tmp_path / "fake_colab_r13_p1_6.py"
    fake_cli.write_text(
        "#!/usr/bin/env python3\n"
        "import contextlib, fcntl, json, os, sys, time, uuid\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "cfg_path = None\n"
        "i = 0\n"
        "cmd_args = []\n"
        "while i < len(args):\n"
        "    if args[i] == '--config' and i + 1 < len(args):\n"
        "        cfg_path = Path(args[i + 1])\n"
        "        i += 2\n"
        "    elif args[i] == '--auth' and i + 1 < len(args):\n"
        "        i += 2\n"
        "    else:\n"
        "        cmd_args.append(args[i])\n"
        "        i += 1\n"
        "if cfg_path is None:\n"
        "    cfg_path = Path.home() / '.config' / 'colab-cli' / 'sessions.json'\n"
        "cfg_path.parent.mkdir(parents=True, exist_ok=True)\n"
        "@contextlib.contextmanager\n"
        "def _store_lock():\n"
        "    fd = os.open(f'{cfg_path}.lock', os.O_CREAT | os.O_RDWR, 0o600)\n"
        "    fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "    try:\n"
        "        yield\n"
        "    finally:\n"
        "        fcntl.flock(fd, fcntl.LOCK_UN)\n"
        "        os.close(fd)\n"
        "def _load():\n"
        "    if not cfg_path.is_file():\n"
        "        return {}\n"
        "    return json.loads(cfg_path.read_text(encoding='utf-8'))\n"
        "def _save(d):\n"
        "    cfg_path.write_text(json.dumps(d), encoding='utf-8')\n"
        "cmd = cmd_args[0] if cmd_args else ''\n"
        "if cmd == 'sessions':\n"
        "    with _store_lock():\n"
        "        d = _load()\n"
        "    for name, meta in d.items():\n"
        "        print(f\"[{name}] {meta['endpoint']} | Hardware: T4 | Shape: Standard | Variant: GPU\")\n"
        "    sys.exit(0)\n"
        "if cmd == 'new':\n"
        "    sess = cmd_args[cmd_args.index('-s') + 1]\n"
        "    time.sleep(0.08)\n"
        "    ep = f'm-s-{uuid.uuid4().hex[:8]}'\n"
        "    with _store_lock():\n"
        "        d = _load()\n"
        "        d[sess] = {'name': sess, 'endpoint': ep, 'hardware': 'T4'}\n"
        "        _save(d)\n"
        "    print(f'[colab] Created session {sess}')\n"
        "    sys.exit(0)\n"
        "if cmd == 'stop':\n"
        "    target = cmd_args[cmd_args.index('-s') + 1]\n"
        "    with _store_lock():\n"
        "        d = _load()\n"
        "        removed = None\n"
        "        for k, v in list(d.items()):\n"
        "            if k == target or v.get('endpoint') == target:\n"
        "                removed = (k, v.get('endpoint'))\n"
        "                del d[k]\n"
        "        _save(d)\n"
        "    log_fp = os.environ.get('R13_STOP_LOG')\n"
        "    if log_fp:\n"
        "        with open(log_fp, 'a', encoding='utf-8') as f:\n"
        "            f.write(f'{target}|{removed}\\n')\n"
        "    sys.exit(0)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)

    # 6a. Multi-thread contention on shared explicit state_file + shared session_name
    mt_state = tmp_path / "mt_shared_sessions.json"
    mt_stop_log = tmp_path / "mt_stops.log"
    monkeypatch.setenv("R13_STOP_LOG", str(mt_stop_log))
    mt_barrier = threading.Barrier(2)

    def _run_mt_worker(worker_idx: int) -> tuple[str, str | None]:
        sb = ColabCliSandbox(
            ColabCliConfig(
                colab_binary=str(fake_cli),
                session_name="shared-r13",
                gpu="T4",
                gpu_fallbacks=(),
                high_mem=False,
                keep_alive=False,
                state_file=str(mt_state),
                auto_proxy=False,
            ),
            tmp_path / f"mt_w_{worker_idx}",
        )
        orig_probe = sb._probe_existing_sessions_stdout

        def _synced_probe(**kw: object) -> str:
            out = orig_probe(**kw)  # type: ignore[arg-type]
            mt_barrier.wait(timeout=5.0)
            return out

        sb._probe_existing_sessions_stdout = _synced_probe  # type: ignore[method-assign]
        sb._run_session_bootstrap_once = lambda _s: None  # type: ignore[method-assign]
        sess = sb._ensure_session()
        ep = sb._session_endpoints.get(sess)
        # Keep worker alive briefly while peer may still be running, then close cleanly
        time.sleep(0.05)
        sb.close()
        return sess, ep

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        mt_results = list(pool.map(_run_mt_worker, (0, 1)))
    mt_names = [r[0] for r in mt_results]
    mt_eps = [r[1] for r in mt_results]
    assert len(set(mt_names)) == 2, mt_results
    assert "shared-r13" in mt_names, mt_results
    assert all(ep and ep.startswith("m-s-") for ep in mt_eps), mt_results
    assert len(set(mt_eps)) == 2, mt_results
    # After both workers close, zero leaked VMs remain in mt_state and each worker stopped only its own VM!
    assert json.loads(mt_state.read_text(encoding="utf-8")) == {}
    stop_lines = [
        ln.strip()
        for ln in mt_stop_log.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert len(stop_lines) == 2, stop_lines
    for s_name, s_ep in mt_results:
        assert f"{s_ep}|('{s_name}', '{s_ep}')" in stop_lines, (
            mt_results,
            stop_lines,
        )
    assert _sandbox_lock_path_for_state(mt_state).exists()

    # 6b. Multi-process contention on default store (`keep_alive=True`, `state_file=""` -> `self._state_file is None`)
    mp_home = tmp_path / "mp_home"
    mp_home.mkdir()
    mp_sync_dir = tmp_path / "mp_sync"
    mp_sync_dir.mkdir()
    mp_worker_script = tmp_path / "mp_worker.py"
    mp_worker_script.write_text(
        "import json, sys, time\n"
        "from pathlib import Path\n"
        "from researchclaw.config import ColabCliConfig\n"
        "from researchclaw.experiment.colab_cli_sandbox import ColabCliSandbox\n"
        "wid, fake_bin, workdir, sync_dir = sys.argv[1:5]\n"
        "sb = ColabCliSandbox(\n"
        "    ColabCliConfig(\n"
        "        colab_binary=fake_bin,\n"
        "        session_name='shared-mp-r13',\n"
        "        gpu='T4',\n"
        "        gpu_fallbacks=(),\n"
        "        high_mem=False,\n"
        "        keep_alive=True,\n"
        "        state_file='',\n"
        "        auto_proxy=False,\n"
        "    ),\n"
        "    Path(workdir),\n"
        ")\n"
        "assert sb._state_file is None\n"
        "orig_probe = sb._probe_existing_sessions_stdout\n"
        "def _synced_probe(**kw):\n"
        "    out = orig_probe(**kw)\n"
        "    (Path(sync_dir) / f'ready_{wid}').write_text('1')\n"
        "    deadline = time.time() + 10.0\n"
        "    while time.time() < deadline:\n"
        "        if (Path(sync_dir) / 'ready_0').exists() and (Path(sync_dir) / 'ready_1').exists():\n"
        "            break\n"
        "        time.sleep(0.01)\n"
        "    return out\n"
        "sb._probe_existing_sessions_stdout = _synced_probe\n"
        "sb._run_session_bootstrap_once = lambda _s: None\n"
        "sess = sb._ensure_session()\n"
        "ep = sb._session_endpoints.get(sess)\n"
        "print(json.dumps({'sess': sess, 'ep': ep}))\n",
        encoding="utf-8",
    )
    mp_env = dict(os.environ, HOME=str(mp_home))
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                str(mp_worker_script),
                str(wid),
                str(fake_cli),
                str(tmp_path / f"mp_w_{wid}"),
                str(mp_sync_dir),
            ],
            env=mp_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for wid in (0, 1)
    ]
    mp_outs = []
    for p in procs:
        out_s, err_s = p.communicate(timeout=20)
        assert p.returncode == 0, (out_s, err_s)
        mp_outs.append(json.loads(out_s.strip().splitlines()[-1]))
    mp_names = [o["sess"] for o in mp_outs]
    mp_eps = [o["ep"] for o in mp_outs]
    assert len(set(mp_names)) == 2, mp_outs
    assert "shared-mp-r13" in mp_names, mp_outs
    assert len(set(mp_eps)) == 2 and all(ep and ep.startswith("m-s-") for ep in mp_eps), mp_outs
    def_store = mp_home / ".config" / "colab-cli" / "sessions.json"
    assert Path(f"{def_store}.sandbox.lock").exists()
    stored_mp = json.loads(def_store.read_text(encoding="utf-8"))
    assert set(stored_mp.keys()) == set(mp_names)
    assert {stored_mp[n]["endpoint"] for n in mp_names} == set(mp_eps)

    # 6c. Ephemeral `.sandbox.lock` cleanup on `close()` (zero leftover sidecar files).
    sb_ephem = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_cli),
            gpu="T4",
            gpu_fallbacks=(),
            high_mem=False,
            keep_alive=False,
            auto_proxy=False,
        ),
        tmp_path / "ephem_lock_clean",
    )
    sb_ephem._run_session_bootstrap_once = lambda _s: None  # type: ignore[method-assign]
    ephem_sf = sb_ephem._state_file
    assert ephem_sf is not None
    sb_ephem._ensure_session()
    assert Path(f"{ephem_sf}.sandbox.lock").exists()
    sb_ephem.close()
    assert not ephem_sf.exists()
    assert not Path(f"{ephem_sf}.sandbox.lock").exists()

    # 6d. Interrupted `fcntl.flock` (BaseException) MUST close the opened lock fd (no fd leak).
    import researchclaw.experiment.colab_cli_sandbox as _colab_mod

    if _colab_mod.fcntl is not None:
        closed_fds: list[int] = []
        opened_fds: list[int] = []
        orig_open = _colab_mod.os.open
        orig_close = _colab_mod.os.close

        def _track_open(path: str, flags: int, mode: int = 0o777) -> int:
            fd_num = orig_open(path, flags, mode)
            opened_fds.append(fd_num)
            return fd_num

        def _track_close(fd_num: int) -> None:
            closed_fds.append(fd_num)
            orig_close(fd_num)

        def _boom_flock(_fd: int, _op: int) -> None:
            raise KeyboardInterrupt("simulated interrupt during flock")

        with monkeypatch.context() as mp_fd:
            mp_fd.setattr(_colab_mod.os, "open", _track_open)
            mp_fd.setattr(_colab_mod.os, "close", _track_close)
            mp_fd.setattr(_colab_mod.fcntl, "flock", _boom_flock)
            with pytest.raises(KeyboardInterrupt):
                with _acquire_state_sandbox_lock(tmp_path / "intr_sessions.json"):
                    pass
        assert opened_fds and opened_fds == closed_fds, (opened_fds, closed_fds)

    # 6e. `_read_state_file_session_keys` MUST NOT misparse a session literally named `"sessions"`.
    sess_named_sf = tmp_path / "sessions_named_sessions.json"
    sess_named_sf.write_text(
        json.dumps(
            {
                "sessions": {
                    "name": "sessions",
                    "endpoint": "m-s-sess111",
                    "url": "https://example.invalid",
                    "token": "tok",
                },
                "other": {
                    "name": "other",
                    "endpoint": "m-s-other222",
                    "url": "https://example.invalid",
                    "token": "tok2",
                },
            }
        ),
        encoding="utf-8",
    )
    assert _colab_mod._read_state_file_session_keys(sess_named_sf) == {
        "sessions",
        "m-s-sess111",
        "other",
        "m-s-other222",
    }

    # Additional R13-P1-1 / R13-P1-5 hardening regressions:
    # - Portless multi-`@` IPv6 mid-wraps (`[::\n1]`, `[2001:db8\n::1]`, `[2001:db8:\n:1]`)
    # - Serialized JSON & repr wrapped proxy URLs preserving sibling JSON/dict fields
    # - Multi-line `?`/`&` wrapped UUID params before `&token=`, wrapped `[a]`/`[REDACTED]`,
    #   nested URLs in query params, `SIG=TAIL&extra=ok`, `train_acc = 0.91`, `Epoch 1: accuracy: 0.91`,
    #   JSON `accuracy:\t0.91`, double-encoded JSON, and live Rich `show_locals=True` boxed tracebacks.
    for raw_ipv6 in (
        "http://user:p@ss/word@[::\n1]",
        "http://user:p@ss/word@[2001:db8\n::1]",
        "http://user:p@ss/word@[2001:db8:\n:1]",
        "http://user:p@ss?word@[::\n1]",
        "http://user:p@ss#word@[::\n1]",
        "Failed to parse: http://user:p@ss/word@[::\n1]",
    ):
        red_v6 = _redact_colab_secrets(raw_ipv6)
        assert "ss" not in red_v6 and "word" not in red_v6, (raw_ipv6, red_v6)
        assert "[REDACTED]@" in red_v6, (raw_ipv6, red_v6)
        assert _redact_colab_secrets(red_v6) == red_v6

    ser_proxy_j = _redact_colab_secrets(
        json.dumps(
            {
                "stderr": "Failed to parse: http://user:p@ss/word@\nproxy.example:8080",
                "email": "ops@alert.internal:8080",
            }
        )
    )
    parsed_spj = json.loads(ser_proxy_j)
    assert "ss" not in ser_proxy_j and "word" not in ser_proxy_j, ser_proxy_j
    assert parsed_spj["email"] == "ops@alert.internal:8080", parsed_spj
    assert _redact_colab_secrets(ser_proxy_j) == ser_proxy_j

    ser_proxy_r = _redact_colab_secrets(
        repr(
            {
                "stderr": 'Failed to parse: "http://user:p@ss/word@\nproxy.example:8080"',
                "email": "ops@alert.internal:8080",
            }
        )
    )
    assert "ss" not in ser_proxy_r and "word" not in ser_proxy_r, ser_proxy_r
    assert "ops@alert.internal:8080" in ser_proxy_r, ser_proxy_r
    compile(ser_proxy_r, "<repr>", "eval")
    assert _redact_colab_secrets(ser_proxy_r) == ser_proxy_r

    raw_proxy_j = _redact_colab_secrets(
        json.dumps({"stderr": "http://user:p@ss/word@[::\n1]"})
    )
    assert "ss" not in raw_proxy_j and "word" not in raw_proxy_j, raw_proxy_j
    assert json.loads(raw_proxy_j)["stderr"] == "http://[REDACTED]@[::1]"

    for raw_q, leaks_q, keep_q, exp_mq in (
        (
            "wss://8080-m-s-abc123.prod.colab.dev/api/kernels/1234-5678/channels?\n"
            "session_id=12345678-1234-1234-1234-12345\n"
            "6789012&token=DUMMYWS1234567890\n"
            "TAILWS987654321\n"
            "accuracy: 0.91",
            ("DUMMYWS", "TAILWS"),
            "accuracy: 0.91",
            {"accuracy": 0.91},
        ),
        (
            "https://8080-m-s-abc123.prod.colab.dev/api/contents/workspace/main.py?authuser=0&\n"
            "session_id=12345678-1234-1234-1234-12345\n"
            "6789012&colab-runtime-proxy-token=DUMMY1234567890\n"
            "TAIL987654321\n"
            "loss: 0.42",
            ("DUMMY123", "TAIL987"),
            "loss: 0.42",
            {"loss": 0.42},
        ),
        (
            "https://8080-m-s-abc123.prod.colab.dev/api?filter\n[a]=1&token=AAA111\nBBB222",
            ("AAA111", "BBB222"),
            "[REDACTED]",
            {},
        ),
        (
            "https://8080-m-s-abc123.prod.colab.dev/api?token=\n[REDACTED]&refresh_token=AAA111\nBBB222",
            ("AAA111", "BBB222"),
            "refresh_token=[REDACTED]",
            {},
        ),
        (
            "https://proxy.example/redirect?next=https://8080-m-s-abc.prod.colab.dev/api?token=AAA111\nBBB222\naccuracy: 0.85",
            ("AAA111", "BBB222"),
            "accuracy: 0.85",
            {"accuracy": 0.85},
        ),
        (
            "https://8080-m-s-abc123.prod.colab.dev/api?token=DUMMY123\nSIG=TAIL456&extra=ok\naccuracy: 0.91",
            ("DUMMY123", "TAIL456"),
            "&extra=ok",
            {"accuracy": 0.91},
        ),
        (
            "https://8080-m-s-abc123.prod.colab.dev/api/kernels/1/channels?token=DUMMY123\ntrain_acc = 0.91\naccuracy: 0.91",
            ("DUMMY123",),
            "train_acc = 0.91",
            {"accuracy": 0.91},
        ),
        (
            "https://8080-m-s-abc123.prod.colab.dev/api/kernels/1/channels?token=DUMMY123\nEpoch 1: accuracy: 0.91",
            ("DUMMY123",),
            "Epoch 1: accuracy: 0.91",
            {},
        ),
        (
            "https://8080-m-s-abc123.prod.colab.dev/api/kernels/1/channels?token=DUMMY123\naccuracy:\t0.91",
            ("DUMMY123",),
            "accuracy:\t0.91",
            {"accuracy": 0.91},
        ),
    ):
        red_q = _redact_colab_secrets(raw_q)
        for lk in leaks_q:
            assert lk not in red_q, (raw_q, lk, red_q)
        assert keep_q in red_q, (raw_q, red_q)
        assert parse_metrics(red_q) == exp_mq, (raw_q, red_q, parse_metrics(red_q))
        assert _redact_colab_secrets(red_q) == red_q
        for ser_lbl, ser_in in (
            ("json", json.dumps({"stderr": raw_q})),
            ("json2", json.dumps(json.dumps({"stderr": raw_q}))),
            ("repr", repr(raw_q)),
        ):
            ser_out = _redact_colab_secrets(ser_in)
            for lk in leaks_q:
                assert lk not in ser_out, (raw_q, ser_lbl, lk, ser_out)
            assert _redact_colab_secrets(ser_out) == ser_out
            if ser_lbl == "json":
                dec = json.loads(ser_out)["stderr"]
                assert keep_q in dec and parse_metrics(dec) == exp_mq
            elif ser_lbl == "json2":
                dec2 = json.loads(json.loads(ser_out))["stderr"]
                assert keep_q in dec2 and parse_metrics(dec2) == exp_mq
            else:
                compile(ser_out, "<repr>", "eval")

    # Literal `\\n` inside single-encoded JSON after quoted text MUST NOT swallow trailing text.
    lit_j = _redact_colab_secrets(
        json.dumps({"stderr": r'say "hi" https://host/api?token=AAA\nkeep_me'})
    )
    assert "AAA" not in lit_j and "keep_me" in lit_j, lit_j
    assert json.loads(lit_j)["stderr"].endswith(r"\nkeep_me")

    # Live Rich `Traceback(show_locals=True)` at 80-col & 40-col across raw, JSON, double-JSON, repr.
    if real_colab and colab_shebang and Path(colab_shebang).is_file():
        cp_rich_loc = subprocess.run(
            [
                colab_shebang,
                "-c",
                (
                    "import io, json\n"
                    "from rich.console import Console\n"
                    "from rich.traceback import Traceback\n"
                    "outs = []\n"
                    "for cols in (80, 40):\n"
                    "    buf = io.StringIO()\n"
                    "    c = Console(file=buf, width=cols, force_terminal=False, color_system=None)\n"
                    "    url = 'https://8080-m-s-abc123.prod.colab.dev/api/contents/workspace/main.py?authuser=0&colab-runtime-proxy-token=DUMMYRUNTIMEDUMMYRUNTIMEDUMMYRUNTIMEDUMMYRUNTIME'\n"
                    "    try:\n"
                    "        raise RuntimeError(f'401 Client Error: Unauthorized for url: {url}')\n"
                    "    except Exception:\n"
                    "        c.print(Traceback(show_locals=True))\n"
                    "    outs.append(buf.getvalue())\n"
                    "print(json.dumps(outs))\n"
                ),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        for tb_loc in json.loads(cp_rich_loc.stdout):
            for ser_lbl, payload_loc in (
                ("raw", tb_loc),
                ("json", json.dumps({"stderr": tb_loc})),
                ("json2", json.dumps(json.dumps({"stderr": tb_loc}))),
                ("repr", repr(tb_loc)),
            ):
                red_loc = _redact_colab_secrets(payload_loc)
                assert "DUMMYRUNTIME" not in red_loc and "RUNTIMEDUMMY" not in red_loc, (
                    ser_lbl,
                    red_loc[-400:],
                )
                assert _redact_colab_secrets(red_loc) == red_loc
                if ser_lbl == "json":
                    json.loads(red_loc)
                elif ser_lbl == "json2":
                    json.loads(json.loads(red_loc))
                elif ser_lbl == "repr":
                    compile(red_loc, "<repr>", "eval")


def test_r14_p1_colab_concurrent_session_metrics_relative_invalidurl_nested_ipv6_comma_and_rich_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 15 regressions for `R14-P1-6`..`R14-P1-15` in `colab_cli_sandbox.py`."""
    import io
    import subprocess
    import threading
    import time

    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text
    from rich.traceback import Traceback
    from urllib3.connectionpool import HTTPSConnectionPool
    from urllib3.exceptions import MaxRetryError

    from researchclaw.config import ColabCliConfig
    from researchclaw.experiment.colab_cli_sandbox import (
        ColabCliSandbox,
        _redact_colab_secrets,
        build_colab_cli_env,
        resolve_colab_binary,
    )
    from researchclaw.experiment.sandbox import parse_metrics

    # ------------------------------------------------------------------
    # R14-P1-6: Concurrent `_ensure_session()` on shared `ColabCliSandbox` allocates only 1 VM,
    # and displaced owned sessions under `keep_alive=False` are enqueued for stop.
    # ------------------------------------------------------------------
    sf_p6 = tmp_path / "p6_sessions.json"
    sb_p6 = ColabCliSandbox(
        ColabCliConfig(
            session_name="",
            gpu="T4",
            reuse_session=True,
            keep_alive=False,
            state_file=str(sf_p6),
            auto_proxy=False,
        ),
        tmp_path / "p6_work",
    )
    sb_p6._colab_bin = "/bin/echo"
    created_p6: list[str] = []
    stopped_p6: list[str] = []
    rec_lock = threading.Lock()

    def _fake_run_p6(
        sub_args: list[str],
        *,
        timeout_sec: float = 120.0,
        state_file_override: object = None,
    ) -> subprocess.CompletedProcess[str]:
        if sub_args[0] == "sessions":
            return subprocess.CompletedProcess(sub_args, 0, stdout="", stderr="")
        if sub_args[0] == "new":
            sess = sub_args[sub_args.index("-s") + 1]
            time.sleep(0.05)
            with rec_lock:
                created_p6.append(sess)
            return subprocess.CompletedProcess(
                sub_args, 0, stdout=f"Created {sess}", stderr=""
            )
        if sub_args[0] == "stop":
            sess = sub_args[sub_args.index("-s") + 1]
            with rec_lock:
                stopped_p6.append(sess)
            return subprocess.CompletedProcess(
                sub_args, 0, stdout=f"Stopped {sess}", stderr=""
            )
        return subprocess.CompletedProcess(sub_args, 0, stdout="", stderr="")

    sb_p6._run_colab = _fake_run_p6  # type: ignore[method-assign]
    barrier_p6 = threading.Barrier(4)
    got_p6: list[str] = []

    def _worker_p6() -> None:
        barrier_p6.wait()
        got_p6.append(sb_p6._ensure_session())

    threads_p6 = [threading.Thread(target=_worker_p6) for _ in range(4)]
    for t in threads_p6:
        t.start()
    for t in threads_p6:
        t.join()
    assert len(created_p6) == 1, created_p6
    assert len(got_p6) == 4 and set(got_p6) == {created_p6[0]}, (got_p6, created_p6)
    # Verify defensive displacement queues prior owned session for stop as well.
    sb_p6._set_active_session_guarded("rc-displaced", owns=True)
    assert created_p6[0] in sb_p6._pending_stop_sessions
    sb_p6.close()
    assert set(stopped_p6) == {created_p6[0], "rc-displaced"}, stopped_p6

    # ------------------------------------------------------------------
    # R14-P1-7: `Failed to parse:` proxy URL with `/`/`?`/`#` password preserves next-line ML metrics.
    # ------------------------------------------------------------------
    for raw_p7, exp_m7, keep_p7 in (
        (
            "Failed to parse: http://user:pa/ss@\nproxy.corp:8080\nprimary_metric: 0.9123",
            {"primary_metric": 0.9123},
            "\nprimary_metric: 0.9123",
        ),
        (
            "Failed to parse: http://user:pa/ss@proxy.corp:8080\nprimary_metric: 0.9123",
            {"primary_metric": 0.9123},
            "\nprimary_metric: 0.9123",
        ),
        (
            "Failed to parse: http://user:pa/ss@proxy.corp:8080\nloss: 0.5",
            {"loss": 0.5},
            "\nloss: 0.5",
        ),
        (
            "Failed to parse: http://user:pa/ss@proxy.corp:8080\nval_loss: 0.25",
            {"val_loss": 0.25},
            "\nval_loss: 0.25",
        ),
        (
            "Failed to parse: http://user:pa/ss@proxy.corp:8080\n3d_iou: 0.75",
            {"3d_iou": 0.75},
            "\n3d_iou: 0.75",
        ),
        (
            "Failed to parse: http://user:pa/ss@proxy.corp:8080\naccuracy : 0.95",
            {"accuracy": 0.95},
            "\naccuracy : 0.95",
        ),
        (
            "Failed to parse: http://user:pa/ss@proxy.corp:8080\nval_acc: 0.88",
            {"val_acc": 0.88},
            "\nval_acc: 0.88",
        ),
        (
            "Failed to parse: http://user:pa/ss@proxy.corp:8080\nEpoch 1: loss=0.5",
            parse_metrics("Epoch 1: loss=0.5"),
            "\nEpoch 1: loss=0.5",
        ),
        (
            "Failed to parse: http://user:pa?ss@proxy.corp:8080\nprimary_metric: 0.9123",
            {"primary_metric": 0.9123},
            "\nprimary_metric: 0.9123",
        ),
        (
            "Failed to parse: http://user:pa#ss@proxy.corp:8080\nprimary_metric: 0.9123",
            {"primary_metric": 0.9123},
            "\nprimary_metric: 0.9123",
        ),
    ):
        red_p7 = _redact_colab_secrets(raw_p7)
        assert "pa/ss" not in red_p7 and "pa?ss" not in red_p7 and "pa#ss" not in red_p7
        assert "[REDACTED]@proxy.corp:8080" in red_p7, (raw_p7, red_p7)
        assert keep_p7 in red_p7, (raw_p7, red_p7)
        assert parse_metrics(red_p7) == exp_m7, (raw_p7, red_p7, parse_metrics(red_p7))
        assert _redact_colab_secrets(red_p7) == red_p7
    red_p7_port = _redact_colab_secrets("Failed to parse: http://user:pa/ss@proxy.corp:80\n80")
    assert red_p7_port == "Failed to parse: http://[REDACTED]@proxy.corp:8080"

    # ------------------------------------------------------------------
    # R14-P1-8: Wrapped query-secret scanner preserves digit-leading ML metrics (`3d_iou`, `2d_map`).
    # ------------------------------------------------------------------
    for raw_p8, exp_m8, keep_p8 in (
        ("https://example.org/?token=abc\n3d_iou: 0.75\n", {"3d_iou": 0.75}, "3d_iou: 0.75\n"),
        ("https://example.org/?token=abc\n2d_map : 0.81\n", {"2d_map": 0.81}, "2d_map : 0.81\n"),
        ("https://example.org/?token=abc\n3d_iou=0.75\n", parse_metrics("3d_iou=0.75\n"), "3d_iou=0.75\n"),
    ):
        red_p8 = _redact_colab_secrets(raw_p8)
        assert "abc" not in red_p8 and "[REDACTED]" in red_p8, (raw_p8, red_p8)
        assert keep_p8 in red_p8, (raw_p8, red_p8)
        assert parse_metrics(red_p8) == exp_m8, (raw_p8, red_p8, parse_metrics(red_p8))
        assert _redact_colab_secrets(red_p8) == red_p8
        j_p8 = _redact_colab_secrets(json.dumps({"stderr": raw_p8}))
        assert "abc" not in j_p8 and keep_p8 in json.loads(j_p8)["stderr"]

    # ------------------------------------------------------------------
    # R14-P1-9: Relative-path wrapped runtime token (synthetic + live urllib3 MaxRetryError 40/60/80 cols).
    # ------------------------------------------------------------------
    for raw_p9 in (
        "/api/contents/artifact.zip?authuser=0&co\nlab-runtime-proxy-token=0123456789abcdef\n0123456789abcdef",
        "/api/contents/workspace/very_long_subdi\nr/artifact.zip?authuser=0&colab-runtime-\nproxy-token=0123456789abcdef\n0123456789abcdef",
    ):
        for blob_p9 in (raw_p9, json.dumps({"stderr": raw_p9}), json.dumps(json.dumps({"stderr": raw_p9}))):
            red_p9 = _redact_colab_secrets(blob_p9)
            assert "0123456789abcdef" not in red_p9 and "[REDACTED]" in red_p9, (blob_p9, red_p9)
            assert _redact_colab_secrets(red_p9) == red_p9

    pool_p9 = HTTPSConnectionPool("8080-m-s-abc.prod.colab.dev", 443)
    rel_u9 = "/api/contents/artifact.zip?authuser=0&colab-runtime-proxy-token=0123456789abcdef0123456789abcdef"
    for w_p9 in (40, 60, 80):
        buf_p9 = io.StringIO()
        c_p9 = Console(file=buf_p9, width=w_p9, force_terminal=False, color_system=None)
        try:
            raise MaxRetryError(pool_p9, rel_u9, Exception("boom"))
        except Exception:
            c_p9.print(Traceback())
        live_p9 = buf_p9.getvalue()
        for ser_lbl, blob_p9 in (
            ("raw", live_p9),
            ("json", json.dumps({"stderr": live_p9})),
            ("json2", json.dumps(json.dumps({"stderr": live_p9}))),
            ("repr", repr(live_p9)),
        ):
            red_p9 = _redact_colab_secrets(blob_p9)
            assert "0123456789abcdef" not in red_p9 and "[REDACTED]" in red_p9, (
                w_p9,
                ser_lbl,
                red_p9[-300:],
            )
            assert _redact_colab_secrets(red_p9) == red_p9
            if ser_lbl == "json":
                json.loads(red_p9)
            elif ser_lbl == "json2":
                json.loads(json.loads(red_p9))
            elif ser_lbl == "repr":
                compile(red_p9, "<repr>", "eval")

    # ------------------------------------------------------------------
    # R14-P1-10: 40/60-col InvalidURL / InvalidHostChar / InvalidIDNALabel in 1x & 2x JSON.
    # ------------------------------------------------------------------
    for syn_10, lk_10 in (
        ("InvalidURL: Failed to parse: \n'user:MYSEC_SLASH' is not a valid host \nor port", "MYSEC_SLASH"),
        ("InvalidURL: Failed to parse: 'user:MYSEC' is not a valid \nhost or port", "MYSEC"),
        ("InvalidURL: Failed to parse: Host \n'user:MYSEC_CHAR' contains \ninvalid character", "MYSEC_CHAR"),
        ("InvalidURL: Failed to parse: Name \n'user:MYSEC_IDNA' is not a valid \nIDNA label", "MYSEC_IDNA"),
    ):
        for ser_lbl, blob_10 in (
            ("raw", syn_10),
            ("json", json.dumps({"stderr": syn_10})),
            ("json2", json.dumps(json.dumps({"stderr": syn_10}))),
            ("repr", repr(syn_10)),
        ):
            red_10 = _redact_colab_secrets(blob_10)
            assert lk_10 not in red_10 and "[REDACTED]" in red_10, (ser_lbl, red_10)
            assert _redact_colab_secrets(red_10) == red_10
            if ser_lbl == "json":
                json.loads(red_10)
            elif ser_lbl == "json2":
                json.loads(json.loads(red_10))
            elif ser_lbl == "repr":
                compile(red_10, "<repr>", "eval")

    real_colab = resolve_colab_binary("colab")
    if real_colab:
        sf_p10 = tmp_path / "p10_sessions.json"
        for cols_10, proxy_10, lk_10 in (
            ("40", "http://user:MYSEC_SLASH/PW@[2001:db8::1]:8080", "MYSEC_SLASH"),
            ("60", "http://user:MYSEC/PART2@127.0.0.1:1", "MYSEC"),
        ):
            with monkeypatch.context() as mp_10:
                mp_10.setenv("COLUMNS", cols_10)
                mp_10.setenv("HTTPS_PROXY", proxy_10)
                mp_10.setenv("HTTP_PROXY", proxy_10)
                env_10 = build_colab_cli_env(
                    ColabCliConfig(colab_binary=real_colab, auto_proxy=False)
                )
                cp_10 = subprocess.run(
                    [real_colab, "--config", str(sf_p10), "sessions"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env_10,
                    timeout=20,
                    check=False,
                )
                comb_10 = f"{cp_10.stdout}\n{cp_10.stderr}".strip()
                if "to authorize colab-cli" not in comb_10.lower():
                    j1_10 = json.dumps({"stderr": comb_10})
                    r1_10 = _redact_colab_secrets(j1_10)
                    assert lk_10 not in r1_10 and "[REDACTED]" in r1_10, (
                        cols_10,
                        r1_10[-300:],
                    )
                    assert _redact_colab_secrets(r1_10) == r1_10
                    assert json.loads(r1_10)["stderr"]

    # ------------------------------------------------------------------
    # R14-P1-11: Nested wrapped query URLs (sorted/merged spans + all nested matches).
    # ------------------------------------------------------------------
    for raw_p11, leaks_p11 in (
        (
            "https://outer.test/?next=https://inner.test/?token\n=INNERtest1234&access_token=OUTERtest6789",
            ("INNERtest1234", "OUTERtest6789"),
        ),
        (
            "https://outer.colab.dev/proxy?next=https://inner.colab.dev/ws?token=INNER_AAA\nINNER_BBB&access_token=OUTER_CCC\nOUTER_DDD",
            ("INNER_AAA", "INNER_BBB", "OUTER_CCC", "OUTER_DDD"),
        ),
        (
            "https://a.com/?token=https://b.com/\nfoo&next=https://c.com/?colab-runtime-proxy-t\noken=SECRET_C1\nSECRET_C2",
            ("b.com", "SECRET_C1", "SECRET_C2"),
        ),
    ):
        for blob_11 in (raw_p11, json.dumps({"stderr": raw_p11}), json.dumps(json.dumps({"stderr": raw_p11}))):
            red_11 = _redact_colab_secrets(blob_11)
            for lk in leaks_p11:
                assert lk not in red_11, (blob_11, lk, red_11)
            assert red_11.count("[REDACTED]") >= 2, (blob_11, red_11)
            assert _redact_colab_secrets(red_11) == red_11

    # ------------------------------------------------------------------
    # R14-P1-12: IPv6 bracket boundary wrap `@[\n2001:db8::1]:8080` with `/`/`?`/`#` passwords.
    # ------------------------------------------------------------------
    for sep_12 in ("/", "?", "#"):
        raw_12 = f"ProxyError: http://user:p{sep_12}w@[\n2001:db8::1]:8080"
        for blob_12 in (raw_12, json.dumps({"stderr": raw_12}), json.dumps(json.dumps({"stderr": raw_12}))):
            red_12 = _redact_colab_secrets(blob_12)
            assert f"p{sep_12}w" not in red_12 and "[REDACTED]@[2001:db8::1]:8080" in red_12, (
                blob_12,
                red_12,
            )
            assert _redact_colab_secrets(red_12) == red_12

    # ------------------------------------------------------------------
    # R14-P1-13: Adjacent wrapped `HTTP_PROXY=` and `HTTPS_PROXY=` lines redact BOTH proxies
    # while keeping `=`-containing wrapped proxy passwords redacted.
    # ------------------------------------------------------------------
    p13 = "http://trainer:SecretAlphaBetaGamma123456@proxy.example.org:8080"
    buf_13 = io.StringIO()
    Console(file=buf_13, width=40, force_terminal=False, color_system=None).print(
        Text(f"HTTP_PROXY={p13}\nHTTPS_PROXY={p13}")
    )
    raw_13 = buf_13.getvalue()
    for blob_13 in (raw_13, json.dumps({"stderr": raw_13})):
        red_13 = _redact_colab_secrets(blob_13)
        assert "SecretAlpha" not in red_13 and "BetaGamma" not in red_13
        assert red_13.count("[REDACTED]@proxy.example.org:8080") == 2, (blob_13, red_13)
        assert _redact_colab_secrets(red_13) == red_13
    benign_then_proxy = (
        "http://example.com\nHTTPS_PROXY=http://trainer:SecretSecond123456\n7890@proxy.example.org:8080"
    )
    red_btp = _redact_colab_secrets(benign_then_proxy)
    assert "SecretSecond" not in red_btp and "[REDACTED]@proxy.example.org:8080" in red_btp
    red_eq_13 = _redact_colab_secrets("http://trainer:abc\nfoo=bar@proxy.example.org:8080")
    assert red_eq_13 == "http://[REDACTED]@proxy.example.org:8080"

    # ------------------------------------------------------------------
    # R14-P1-14: RFC 3986 comma `,` in wrapped proxy password while preserving benign CSVs.
    # ------------------------------------------------------------------
    raw_14 = "http://trainer:abCDefghijkLmnopqrstu,vwx\nyz012345@proxy.example.org:8080\n"
    for blob_14 in (raw_14, json.dumps({"stderr": raw_14}), json.dumps(json.dumps({"stderr": raw_14}))):
        red_14 = _redact_colab_secrets(blob_14)
        assert "abCDefg" not in red_14 and "yz012345" not in red_14
        assert "[REDACTED]@proxy.example.org:8080" in red_14, (blob_14, red_14)
        assert _redact_colab_secrets(red_14) == red_14
    for benign_csv in (
        "http://example.test:8080,alice@example.test\nnext_line",
        "https://one.invalid,owner@example.invalid\nnext_line",
        "http://example.test:8080,alice@example.test\nprimary_metric: 0.9123",
    ):
        assert _redact_colab_secrets(benign_csv) == benign_csv
    csv_tail = "http://trainer:ab,cd\nef@proxy.example.org:8080,alice@example.com"
    assert _redact_colab_secrets(csv_tail) == "http://[REDACTED]@proxy.example.org:8080,alice@example.com"

    # ------------------------------------------------------------------
    # R14-P1-15: Double-JSON & Rich boxed (`Panel`, `Table`, `Traceback` source/locals) wrapped leaks.
    # ------------------------------------------------------------------
    # (a) 2x-JSON query token inside JSON error field
    s15a = json.dumps(
        {
            "error": json.dumps(
                "url='https://runtime.test/api/?token=012\n3456789abcdef0123456789abcdef&x=1'"
            )
        }
    )
    r15a = _redact_colab_secrets(s15a)
    assert "012" not in r15a and "3456789abcdef" not in r15a and "[REDACTED]" in r15a
    assert (
        json.loads(json.loads(r15a)["error"])
        == "url='https://runtime.test/api/?token=[REDACTED]&x=1'"
    )
    assert _redact_colab_secrets(r15a) == r15a

    # (b) 2x-JSON wrapped proxy URL
    s15b = json.dumps(
        json.dumps(
            {
                "error": "http://trainer:abcdefghijklmnopqrstuvwxy\nz0123456789@proxy.example.org:8080"
            }
        )
    )
    r15b = _redact_colab_secrets(s15b)
    assert "abcdefghij" not in r15b and "z0123456789" not in r15b
    assert json.loads(json.loads(r15b))["error"] == "http://[REDACTED]@proxy.example.org:8080"
    assert _redact_colab_secrets(r15b) == r15b

    # (c) Rich Panel(Text(p)) at 40 cols + source gutter box
    p15 = "http://trainer:RealTbProxySecret1234567890@proxy.example.org:8080"
    u15 = "wss://runtime.test/colab/ssh?colab-runtime-proxy-token=AuditToken123&x=1"
    buf_pan = io.StringIO()
    Console(file=buf_pan, width=40, force_terminal=False, color_system=None).print(
        Panel(Text(p15))
    )
    for ser_lbl, blob_pan in (
        ("raw", buf_pan.getvalue()),
        ("json", json.dumps({"stderr": buf_pan.getvalue()})),
        ("json2", json.dumps(json.dumps({"stderr": buf_pan.getvalue()}))),
    ):
        r_pan = _redact_colab_secrets(blob_pan)
        assert "RealTbProxySecret" not in r_pan and "567890" not in r_pan
        assert "[REDACTED]@proxy.example.org:8080" in r_pan, (ser_lbl, r_pan)
        assert _redact_colab_secrets(r_pan) == r_pan

    src_box = (
        '│   3 │   p = "http://trainer:RealTbProxySecret123456 │\n'
        '│     │ 7890@proxy.example.org:8080"                  │'
    )
    for ser_lbl, blob_sb in (
        ("raw", src_box),
        ("json", json.dumps({"stderr": src_box})),
        ("json2", json.dumps(json.dumps({"stderr": src_box}))),
    ):
        r_sb = _redact_colab_secrets(blob_sb)
        assert "RealTbProxySecret" not in r_sb and "7890" not in r_sb
        assert "[REDACTED]@proxy.example.org:8080" in r_sb, (ser_lbl, r_sb)
        assert _redact_colab_secrets(r_sb) == r_sb

    # (d) Rich Table(overflow="fold") + real Traceback double-pipe locals
    buf_tbl = io.StringIO()
    tbl_15 = Table()
    tbl_15.add_column("k")
    tbl_15.add_column("v", overflow="fold")
    tbl_15.add_row("url", u15)
    tbl_15.add_row("proxy", p15)
    tbl_15.add_row("metric", "0.95")
    Console(file=buf_tbl, width=40, force_terminal=False, color_system=None).print(tbl_15)
    for ser_lbl, blob_tbl in (
        ("raw", buf_tbl.getvalue()),
        ("json", json.dumps({"stderr": buf_tbl.getvalue()})),
    ):
        r_tbl = _redact_colab_secrets(blob_tbl)
        assert "AuditToken" not in r_tbl and "uditToken" not in r_tbl
        assert "RealTbProxy" not in r_tbl and "567890" not in r_tbl
        assert "0.95" in r_tbl
        assert _redact_colab_secrets(r_tbl) == r_tbl
        if ser_lbl == "json":
            json.loads(r_tbl)

    repro_fp = tmp_path / "repro_r14_tb.py"
    repro_fp.write_text(
        f"def boom():\n    p = {p15!r}\n    u = {u15!r}\n    raise RuntimeError('boom')\n",
        encoding="utf-8",
    )
    ns_tb: dict[str, object] = {}
    exec(compile(repro_fp.read_text(encoding="utf-8"), str(repro_fp), "exec"), ns_tb)
    for w_tb in (55, 60):
        buf_tb = io.StringIO()
        c_tb = Console(file=buf_tb, width=w_tb, force_terminal=False, color_system=None)
        try:
            ns_tb["boom"]()  # type: ignore[operator]
        except Exception:
            c_tb.print(
                Traceback(
                    show_locals=True,
                    width=w_tb,
                    word_wrap=True,
                    locals_overlow="fold",
                )
            )
        tb_raw = buf_tb.getvalue()
        for ser_lbl, blob_tb in (
            ("raw", tb_raw),
            ("json", json.dumps({"stderr": tb_raw})),
        ):
            r_tb = _redact_colab_secrets(blob_tb)
            assert "AuditToken" not in r_tb and "Token123" not in r_tb, (
                w_tb,
                ser_lbl,
                r_tb[-600:],
            )
            assert "RealTbProxySecret1234567890" not in r_tb, (
                w_tb,
                ser_lbl,
                r_tb[-600:],
            )
            # In the boom locals panel, neither half of the wrapped proxy secret may remain.
            r_tb_dec = json.loads(r_tb)["stderr"] if ser_lbl == "json" else r_tb
            locals_tail = r_tb_dec.rsplit("locals", 1)[-1]
            assert "RealTbProxy" not in locals_tail and "7890@" not in locals_tail, (
                w_tb,
                ser_lbl,
                locals_tail,
            )
            assert _redact_colab_secrets(r_tb) == r_tb
            if ser_lbl == "json":
                json.loads(r_tb)

    # ------------------------------------------------------------------
    # Hardening regressions across R14-P1-6, 9, 10, 11, 12, 14, 15
    # ------------------------------------------------------------------
    # (1) CAS `_invalidate_dead_session(expected_session=...)` never kills another thread's new VM.
    sb_cas = ColabCliSandbox(
        ColabCliConfig(
            session_name="",
            gpu="T4",
            reuse_session=True,
            keep_alive=False,
            state_file=str(tmp_path / "p6_cas_sessions.json"),
            auto_proxy=False,
        ),
        tmp_path / "p6_cas_work",
    )
    sb_cas._colab_bin = "/bin/echo"
    stopped_cas: list[str] = []

    def _fake_run_cas(
        sub_args: list[str],
        *,
        timeout_sec: float = 120.0,
        state_file_override: object = None,
    ) -> subprocess.CompletedProcess[str]:
        if sub_args[0] == "stop":
            stopped_cas.append(sub_args[sub_args.index("-s") + 1])
        return subprocess.CompletedProcess(sub_args, 0, stdout="", stderr="")

    sb_cas._run_colab = _fake_run_cas  # type: ignore[method-assign]
    s1_cas = sb_cas._ensure_session()
    sb_cas._invalidate_dead_session(expected_session=s1_cas)
    s2_cas = sb_cas._ensure_session()
    assert s2_cas != s1_cas
    sb_cas._invalidate_dead_session(expected_session=s1_cas)
    assert sb_cas._active_session == s2_cas and s2_cas not in stopped_cas
    sb_cas.close()
    assert set(stopped_cas) == {s1_cas, s2_cas}, stopped_cas

    # (2) Relative path with `+`, after `=`, nested in outer URL, and wrapped in Rich Panel before `?`.
    for raw_rx, leaks_rx in (
        (
            "url: /api/contents/run-1/file+v2\n.zip?colab-runtime-proxy-token=SECRET123\n456789&x=1",
            ("SECRET123", "456789"),
        ),
        (
            "path=/api/contents/a.zip?co\nlab-runtime-proxy-token=SECRET999\n888&x=1",
            ("SECRET999", "888"),
        ),
        (
            "https://outer.test/?next=/api/contents?token=INNER_REL\n_TOK&access_token=OUTER_TOK\n_END",
            ("INNER_REL", "_TOK", "OUTER_TOK", "_END"),
        ),
        (
            "╭──────────────────────────╮\n│ /api/contents/very_long_ │\n│ artifact.zip?token=SEC12 │\n│ 3456&x=1                 │\n╰──────────────────────────╯",
            ("SEC12", "3456"),
        ),
    ):
        for blob_rx in (raw_rx, json.dumps({"s": raw_rx}), json.dumps(json.dumps({"s": raw_rx}))):
            red_rx = _redact_colab_secrets(blob_rx)
            for lk in leaks_rx:
                assert lk not in red_rx, (blob_rx, lk, red_rx)
            assert "&x=1" in red_rx or "_END" in leaks_rx
            assert _redact_colab_secrets(red_rx) == red_rx

    # (3) 2x-JSON double-quoted `InvalidURL` and Rich Panel wrapped `InvalidURL` (raw, 1x, 2x JSON).
    inv_dq = 'InvalidURL: Failed to parse: Host\n"user:it\'s_MYSEC" contains invalid\ncharacter'
    red_inv_dq2 = _redact_colab_secrets(json.dumps(json.dumps({"stderr": inv_dq})))
    assert "MYSEC" not in red_inv_dq2 and "[REDACTED]" in red_inv_dq2
    assert json.loads(json.loads(red_inv_dq2))["stderr"]
    buf_inv_pan = io.StringIO()
    Console(file=buf_inv_pan, width=40, force_terminal=False, color_system=None).print(
        Panel(Text("InvalidURL: Failed to parse: 'user:PanelInvUrlSecret' is not a valid host or port"))
    )
    for blob_ip in (
        buf_inv_pan.getvalue(),
        json.dumps({"s": buf_inv_pan.getvalue()}),
        json.dumps(json.dumps({"s": buf_inv_pan.getvalue()})),
    ):
        red_ip = _redact_colab_secrets(blob_ip)
        assert "PanelInvUrlSecret" not in red_ip and "[REDACTED]" in red_ip
        assert _redact_colab_secrets(red_ip) == red_ip

    # (4) Rich Panel IPv6 bracket boundary wrap in 1x JSON (`\u2502` / `│`), 2x JSON, and no-space borders.
    for ipv6_pan in (
        "│ http://user:p/w@[        │\n│ 2001:db8::1]:8080        │",
        "│http://user:p/w@[         │\n│2001:db8::1]:8080         │",
    ):
        for blob_v6 in (
            ipv6_pan,
            json.dumps({"s": ipv6_pan}),
            json.dumps({"s": ipv6_pan}, ensure_ascii=False),
            json.dumps(json.dumps({"s": ipv6_pan})),
        ):
            red_v6 = _redact_colab_secrets(blob_v6)
            assert "p/w" not in red_v6 and "[REDACTED]@[2001:db8::1]:8080" in red_v6, (blob_v6, red_v6)
            assert _redact_colab_secrets(red_v6) == red_v6

    # (5) Unwrapped comma + `/`/`?`/`#` proxy password redacts while benign CSV URL+path,email stays intact.
    for sep_c in ("/", "?", "#"):
        raw_c = f"http://trainer:ab,cd{sep_c}efgh@proxy.example.org:8080,alice@example.test\n"
        red_c = _redact_colab_secrets(raw_c)
        assert f"ab,cd{sep_c}efgh" not in red_c
        assert "http://[REDACTED]@proxy.example.org:8080,alice@example.test" in red_c
    benign_csv_path = "http://example.test:8080/path,alice@example.test\n"
    assert _redact_colab_secrets(benign_csv_path) == benign_csv_path

    # (6) 1x-JSON unmatched escaped quote + literal `\n` does NOT swallow trailing text.
    unm_j = _redact_colab_secrets(
        json.dumps({"stderr": r'say "unmatched https://host/api?token=AAA\nkeep_me'})
    )
    assert "AAA" not in unm_j and "keep_me" in unm_j
    assert json.loads(unm_j)["stderr"].endswith(r"\nkeep_me")

    # (7) Live Rich `Table(overflow="fold")` with wrapped query/proxy/relative URLs in column 1 (non-final column).
    buf_tbl1 = io.StringIO()
    tbl_col1 = Table()
    tbl_col1.add_column("URL", overflow="fold")
    tbl_col1.add_column("Status", overflow="fold")
    tbl_col1.add_row(
        "wss://runtime.test/colab/ssh?colab-runtime-proxy-token=AuditToken123456789&x=1",
        "retry",
    )
    tbl_col1.add_row(
        "http://trainer:TableCol1ProxySecret1234567890@proxy.example.org:8080",
        "fail",
    )
    tbl_col1.add_row(
        "/api/contents/artifact.zip?authuser=0&colab-runtime-proxy-token=RelTableToken987654&x=1",
        "401",
    )
    Console(file=buf_tbl1, width=60, force_terminal=False, color_system=None).print(tbl_col1)
    for ser_lbl, blob_t1 in (
        ("raw", buf_tbl1.getvalue()),
        ("json", json.dumps({"stderr": buf_tbl1.getvalue()})),
        ("json2", json.dumps(json.dumps({"stderr": buf_tbl1.getvalue()}))),
    ):
        red_t1 = _redact_colab_secrets(blob_t1)
        for lk in ("AuditToken", "123456789", "TableCol1Proxy", "RelTableToken", "987654"):
            assert lk not in red_t1, (ser_lbl, lk, red_t1)
        for keep_s in ("retry", "fail", "401", "&x=1"):
            assert keep_s in red_t1, (ser_lbl, keep_s, red_t1)
        assert _redact_colab_secrets(red_t1) == red_t1
        if ser_lbl == "json":
            json.loads(red_t1)
        elif ser_lbl == "json2":
            json.loads(json.loads(red_t1))

    # Separate 1x-JSON fields containing `│` MUST NOT merge across JSON string quotes.
    sep_f = json.dumps({"a": "│ http://example.org │", "b": "│ http://user:PASS@proxy.org:8080 │\n│ next │"})
    red_sf = _redact_colab_secrets(sep_f)
    assert "PASS" not in red_sf and json.loads(red_sf)["a"] == "│ http://example.org │"


def test_r15_p1_colab_generation_cas_recursion_perf_metrics_maxretry_table_port_cast_and_panel_nl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R15-P1-1..7,12,13: generation-CAS lifecycle, iterative proxy redaction, O(N) quote scan, decimal metrics, MaxRetryError, 2-col Rich Table, port cast 1x/2x JSON, and Rich Panel literal \\n."""
    import io
    import subprocess
    import time
    import urllib.parse
    import urllib3
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table
    from rich.traceback import Traceback

    from researchclaw.config import ColabCliConfig
    from researchclaw.experiment.colab_cli_sandbox import (
        ColabCliSandbox,
        _redact_colab_secrets,
        resolve_colab_binary,
    )
    from researchclaw.experiment.sandbox import parse_metrics

    fake_bin = tmp_path / "fake_colab_r15"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    proj = tmp_path / "proj_r15"
    proj.mkdir()
    (proj / "main.py").write_text("print('accuracy: 0.95')\n", encoding="utf-8")

    # ------------------------------------------------------------------
    # R15-P1-1: `reuse_session=False` `finally:` must NOT stop replacement run's VM.
    # ------------------------------------------------------------------
    sb_reuse_f = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            keep_alive=False,
            reuse_session=False,
            auto_proxy=False,
        ),
        tmp_path / "w_r15_p1",
    )
    stops_p1: list[str] = []
    sb_reuse_f._stop_session_checked = lambda target, **_kw: (stops_p1.append(target), True)[1]  # type: ignore[method-assign]
    sb_reuse_f._active_session = "endpoint-A"
    sb_reuse_f._owns_session = True
    sb_reuse_f._ensure_session = lambda: "endpoint-A"  # type: ignore[method-assign]
    sb_reuse_f._upload_file = lambda *_a, **_kw: subprocess.CompletedProcess([], 0, "", "")  # type: ignore[method-assign]

    def _exec_replace_b(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if sub_args and sub_args[0] == "exec":
            sb_reuse_f.close()  # stops endpoint-A
            sb_reuse_f._active_session = "endpoint-B"
            sb_reuse_f._owns_session = True
            return subprocess.CompletedProcess(
                sub_args,
                0,
                '__RC_COLAB_META__:{"returncode":0,"timed_out":false,"elapsed_sec":0.1}\n',
                "",
            )
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    sb_reuse_f._run_colab = _exec_replace_b  # type: ignore[method-assign]
    res_p1 = sb_reuse_f.run_project(proj, entry_point="main.py", timeout_sec=10)
    assert res_p1.returncode == 0
    assert stops_p1 == ["endpoint-A"], stops_p1
    assert sb_reuse_f._active_session == "endpoint-B"
    sb_reuse_f.close()
    assert stops_p1 == ["endpoint-A", "endpoint-B"], stops_p1

    # Unreplaced `reuse_session=False` run still cleans up its own VM even on bootstrap failure.
    sb_boot_f = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            keep_alive=False,
            reuse_session=False,
            auto_proxy=False,
            packages=("nonexistent_pkg",),
        ),
        tmp_path / "w_r15_p1_boot",
    )
    stops_boot_f: list[str] = []
    sb_boot_f._stop_session_checked = lambda target, **_kw: (stops_boot_f.append(target), True)[1]  # type: ignore[method-assign]

    def _run_boot_fail(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if sub_args and sub_args[0] == "new":
            return subprocess.CompletedProcess(sub_args, 0, "", "")
        if sub_args and sub_args[0] == "exec":
            return subprocess.CompletedProcess(sub_args, 1, "__RC_PKG_EXIT__:1\n", "pip failed")
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    sb_boot_f._run_colab = _run_boot_fail  # type: ignore[method-assign]
    res_boot_f = sb_boot_f.run_project(proj, entry_point="main.py", timeout_sec=10)
    assert res_boot_f.returncode == -1
    assert len(stops_boot_f) == 1 and sb_boot_f._active_session is None

    # ------------------------------------------------------------------
    # R15-P1-2: ABA same-name `train` generation CAS across invalidation, timeout, and `_KERNEL_CRASH_TOKENS`.
    # ------------------------------------------------------------------
    sb_aba = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            session_name="train",
            keep_alive=False,
            reuse_session=True,
            auto_proxy=False,
        ),
        tmp_path / "w_r15_p2",
    )
    stops_p2: list[str] = []
    restarts_p2: list[str] = []
    sb_aba._stop_session_checked = lambda target, **_kw: (stops_p2.append(target), True)[1]  # type: ignore[method-assign]
    sb_aba._active_session = "train"
    sb_aba._owns_session = True
    gen_a = sb_aba._session_generation
    sb_aba._ensure_session = lambda: "train"  # type: ignore[method-assign]
    sb_aba._upload_file = lambda *_a, **_kw: subprocess.CompletedProcess([], 0, "", "")  # type: ignore[method-assign]

    def _exec_aba_crash(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if sub_args and sub_args[0] == "exec":
            sb_aba.close()  # stops endpoint-A ('train')
            sb_aba._active_session = "train"  # endpoint-B ALSO named 'train'
            sb_aba._owns_session = True
            assert sb_aba._session_generation > gen_a
            return subprocess.CompletedProcess(sub_args, 1, "", "kernel died unexpectedly")
        if sub_args and sub_args[0] == "restart-kernel":
            restarts_p2.append(sub_args[-1])
            return subprocess.CompletedProcess(sub_args, 1, "", "restart failed")
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    sb_aba._run_colab = _exec_aba_crash  # type: ignore[method-assign]
    sb_aba.run_project(proj, entry_point="main.py", timeout_sec=10)
    assert restarts_p2 == [], f"ABA restart-kernel hit endpoint-B: {restarts_p2}"
    assert stops_p2 == ["train"], f"ABA stopped endpoint-B: {stops_p2}"
    assert sb_aba._active_session == "train"

    # Late invalidation & TimeoutExpired recovery with stale generation must also skip endpoint-B.
    sb_aba._invalidate_dead_session(expected_session="train", expected_generation=gen_a)
    assert stops_p2 == ["train"] and sb_aba._active_session == "train"
    gen_b = sb_aba._session_generation

    def _exec_aba_timeout(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if sub_args and sub_args[0] == "exec":
            sb_aba.close()  # stops endpoint-B ('train')
            sb_aba._active_session = "train"  # endpoint-C ALSO named 'train'
            sb_aba._owns_session = True
            assert sb_aba._session_generation > gen_b
            raise subprocess.TimeoutExpired(sub_args, 10)
        if sub_args and sub_args[0] == "restart-kernel":
            restarts_p2.append(sub_args[-1])
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    sb_aba._run_colab = _exec_aba_timeout  # type: ignore[method-assign]
    res_to = sb_aba.run_project(proj, entry_point="main.py", timeout_sec=10)
    assert res_to.timed_out is True
    assert restarts_p2 == [] and stops_p2 == ["train", "train"]
    assert sb_aba._active_session == "train"
    sb_aba.close()

    # ------------------------------------------------------------------
    # R15-P1-3: >=520 flat URL lines + `@` must never raise RecursionError (raw & JSON).
    # ------------------------------------------------------------------
    urls_520 = (
        "".join(f"https://datasets.example/shard-{n}.tar\n" for n in range(520))
        + "contact=team@example.org\naccuracy: 0.93\n"
    )
    red_520_raw = _redact_colab_secrets(urls_520)
    assert parse_metrics(red_520_raw) == {"accuracy": 0.93}
    assert "contact=team@example.org" in red_520_raw
    assert _redact_colab_secrets(red_520_raw) == red_520_raw
    red_520_json = _redact_colab_secrets(json.dumps({"stdout": urls_520}))
    assert parse_metrics(json.loads(red_520_json)["stdout"]) == {"accuracy": 0.93}
    assert _redact_colab_secrets(red_520_json) == red_520_json

    # ------------------------------------------------------------------
    # R15-P1-12: 2,000-URL single-line JSON must stay linear (< 1.0s) in 1x & 2x JSON.
    # ------------------------------------------------------------------
    body_2000 = (
        " ".join(f"https://example.org/item/{i:04d}/shard.tar?v=1" for i in range(2000))
        + " https://runtime.test/a?token=TAIL_SEC_1234\n5678&k=1\naccuracy: 0.91\n"
    )
    for lvl_12, blob_12 in (
        ("1x", json.dumps({"stdout": body_2000})),
        ("2x", json.dumps(json.dumps({"stdout": body_2000}))),
    ):
        t_start = time.perf_counter()
        red_12 = _redact_colab_secrets(blob_12)
        elapsed_12 = time.perf_counter() - t_start
        assert elapsed_12 < 1.0, (lvl_12, elapsed_12)
        assert "TAIL_SEC_1234" not in red_12 and "5678" not in red_12
        dec_12 = json.loads(red_12) if lvl_12 == "1x" else json.loads(json.loads(red_12))
        assert parse_metrics(dec_12["stdout"]) == {"accuracy": 0.91}

    # ------------------------------------------------------------------
    # R15-P1-4: Decimal-digit-leading ML metric names accepted by `parse_metrics` stay intact.
    # ------------------------------------------------------------------
    for m_line, m_exp in (
        ("2.5d_dice: 0.81", {"2.5d_dice": 0.81}),
        ("0.5x_scale: 0.91", {"0.5x_scale": 0.91}),
        ("3.14_pi: 0.5", {"3.14_pi": 0.5}),
        ("1.5: 0.9", {"1.5": 0.9}),
    ):
        raw_m = f"/api/contents/checkpoints/model_epoch.pt?token=demo\n{m_line}\n"
        red_m = _redact_colab_secrets(raw_m)
        assert "demo" not in red_m
        assert parse_metrics(red_m) == m_exp, (m_line, red_m)
        assert _redact_colab_secrets(red_m) == red_m
    # Pure integer wrapped token tail without `: <num>` is still redacted.
    red_int_tail = _redact_colab_secrets(
        "/api/contents/checkpoints/model_epoch.pt?token=abc\n123456\naccuracy: 0.88\n"
    )
    assert "abc" not in red_int_tail and "123456" not in red_int_tail
    assert parse_metrics(red_int_tail) == {"accuracy": 0.88}

    # ------------------------------------------------------------------
    # R15-P1-5: Live `urllib3.MaxRetryError` + `rich.Traceback` (flush before `?`, >4 wraps, `=` in path).
    # ------------------------------------------------------------------
    def _render_maxretry(rel_url: str, width: int) -> str:
        pool = urllib3.HTTPConnectionPool("example.org")
        try:
            raise urllib3.exceptions.MaxRetryError(pool, rel_url, reason=ValueError("boom"))
        except Exception as exc:  # noqa: BLE001
            tb = Traceback.from_exception(type(exc), exc, exc.__traceback__, width=width)
            buf = io.StringIO()
            Console(file=buf, width=width, force_terminal=False, color_system=None).print(tb)
            return buf.getvalue()

    for case_lbl, rel_url, widths in (
        (
            "eq-in-path",
            "/api/v1/runs/exp=1/checkpoint_model.pt?authuser=0&colab-runtime-proxy-token=MR_EQ_SEC_AABBCC112233",
            (40, 50, 60, 80),
        ),
        (
            "five-plus-wraps",
            "/" + ("a" * 220) + "?authuser=0&colab-runtime-proxy-token=MR_5W_SEC_AABBCC112233",
            (40, 50),
        ),
        (
            "flush-before-q",
            "/" + ("x" * 26) + "/artifact.zip?authuser=0&colab-runtime-proxy-token=MR_FQ_SEC_AABBCC112233",
            (40, 50, 60, 80),
        ),
    ):
        for width in widths:
            rendered = _render_maxretry(rel_url, width)
            for ser_lbl, blob in (
                ("raw", rendered),
                ("1x", json.dumps({"stderr": rendered})),
                ("2x", json.dumps(json.dumps({"stderr": rendered}))),
            ):
                red = _redact_colab_secrets(blob)
                for lk in ("MR_EQ_", "MR_5W_", "MR_FQ_", "AABBCC", "112233"):
                    assert lk not in red, (case_lbl, width, ser_lbl, lk, red)
                assert _redact_colab_secrets(red) == red

    # ------------------------------------------------------------------
    # R15-P1-6: Live 2-col Rich `Table(overflow="fold")` with wrapped Col 1 + Col 2 credentials.
    # ------------------------------------------------------------------
    tbl2 = Table(show_header=True)
    tbl2.add_column("Field", width=12, overflow="fold")
    tbl2.add_column("Value", width=26, overflow="fold")
    tbl2.add_row(
        "long_field_name_wrapped_here",
        "https://r.io/a?token=TBL2_Q_SECRET_9988776655&k=1",
    )
    tbl2.add_row(
        "another_wrapped_col1_value",
        "https://user:TBL2_P_SECRET_99887766@proxy.example:8080/x",
    )
    tbl2.add_row(
        "long_rel_col1_wrapping_now",
        "/api/v1/runs/exp=1/ckpt.pt?colab-runtime-proxy-token=TBL2_R_SECRET_77665544&k=1",
    )
    buf_tbl2 = io.StringIO()
    Console(file=buf_tbl2, width=46, force_terminal=False, color_system=None).print(tbl2)
    tbl2_txt = buf_tbl2.getvalue()
    for ser_lbl, blob in (
        ("raw", tbl2_txt),
        ("1x", json.dumps({"stderr": tbl2_txt})),
        ("2x", json.dumps(json.dumps({"stderr": tbl2_txt}))),
    ):
        red = _redact_colab_secrets(blob)
        for lk in ("TBL2_Q_", "TBL2_P_", "TBL2_R_", "998877", "776655"):
            assert lk not in red, (ser_lbl, lk, red)
        for keep in (
            "long_field_n",
            "ame_wrapped_",
            "another_wrap",
            "ped_col1_val",
            "long_rel_col",
            "1_wrapping_n",
            "&k=1",
        ):
            assert keep in red, (ser_lbl, keep, red)
        assert _redact_colab_secrets(red) == red
        if ser_lbl == "1x":
            json.loads(red)
        elif ser_lbl == "2x":
            json.loads(json.loads(red))

    # ------------------------------------------------------------------
    # R15-P1-7: Live `Port could not be cast to integer value as '...'` + `rich.Traceback` in 1x & 2x JSON.
    # ------------------------------------------------------------------
    def _raise_port_cast() -> None:
        _ = urllib.parse.urlsplit("http://proxy.example:MARKER_EXAMPLE").port

    port_cast_excs: list[BaseException] = []
    try:
        _raise_port_cast()
    except ValueError as exc:
        port_cast_excs.append(exc)

    # Also invoke real `websocket._url.get_proxy_info` when `google-colab-cli` venv is installed.
    real_colab = resolve_colab_binary("colab")
    if real_colab:
        colab_probe = subprocess.run(
            [
                str(Path(real_colab).resolve().parent / "python"),
                "-c",
                "import os, io; from rich.console import Console; from rich.traceback import Traceback; "
                "import websocket._url as u; os.environ['https_proxy']='http://proxy.example:MARKER_EXAMPLE'; "
                "\ntry:\n u.get_proxy_info('colab.example', True)\nexcept Exception as e:\n"
                " for w in (40, 60):\n"
                "  b=io.StringIO(); Console(file=b, width=w, force_terminal=False, color_system=None).print("
                "Traceback.from_exception(type(e), e, e.__traceback__, width=w)); print(f'===W{w}==='); print(b.getvalue())",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        if colab_probe.returncode == 0 and "===W40===" in colab_probe.stdout:
            for chunk_w in colab_probe.stdout.split("===W")[1:]:
                ws_txt = chunk_w.split("===\n", 1)[1]
                for ser_lbl, blob in (
                    ("raw", ws_txt),
                    ("1x", json.dumps({"stderr": ws_txt})),
                    ("2x", json.dumps(json.dumps({"stderr": ws_txt}))),
                ):
                    red = _redact_colab_secrets(blob)
                    assert "MARKER_EXAMPLE" not in red and "[REDACTED]" in red, (ser_lbl, red)
                    assert _redact_colab_secrets(red) == red

    assert port_cast_excs
    for width in (40, 60):
        exc_pc = port_cast_excs[0]
        tb_pc = Traceback.from_exception(type(exc_pc), exc_pc, exc_pc.__traceback__, width=width)
        buf_pc = io.StringIO()
        Console(file=buf_pc, width=width, force_terminal=False, color_system=None).print(tb_pc)
        pc_txt = buf_pc.getvalue()
        for ser_lbl, blob in (
            ("raw", pc_txt),
            ("1x", json.dumps({"stderr": pc_txt})),
            ("2x", json.dumps(json.dumps({"stderr": pc_txt}))),
        ):
            red = _redact_colab_secrets(blob)
            assert "MARKER_EXAMPLE" not in red and "[REDACTED]" in red, (width, ser_lbl, red)
            assert _redact_colab_secrets(red) == red
            if ser_lbl == "1x":
                json.loads(red)
            elif ser_lbl == "2x":
                json.loads(json.loads(red))

    # ------------------------------------------------------------------
    # R15-P1-13: Raw Rich/Typer `Panel` with literal `\n` before URL (w=55 & w=50, raw/1x/2x JSON).
    # ------------------------------------------------------------------
    for width, sec in (
        (55, "TYPER_PNL_SECRET_112233445566778899"),
        (50, "PANEL_NL_SECRET_112233445566778899AABBCC"),
    ):
        buf_pnl = io.StringIO()
        Console(file=buf_pnl, width=width, force_terminal=False, color_system=None).print(
            Panel(
                f"foo\\nhttps://r.io/a?colab-runtime-proxy-token={sec}&k=1",
                title="Error",
                width=width,
            )
        )
        pnl_txt = buf_pnl.getvalue()
        for ser_lbl, blob in (
            ("raw", pnl_txt),
            ("1x", json.dumps({"stderr": pnl_txt})),
            ("2x", json.dumps(json.dumps({"stderr": pnl_txt}))),
        ):
            red = _redact_colab_secrets(blob)
            for lk in ("TYPER_PNL", "PANEL_NL", "112233", "445566", "778899", "AABBCC"):
                assert lk not in red, (width, ser_lbl, lk, red)
            assert "&k=1" in red and "foo" in red, (width, ser_lbl, red)
            assert _redact_colab_secrets(red) == red
            if ser_lbl == "1x":
                json.loads(red)
            elif ser_lbl == "2x":
                json.loads(json.loads(red))
        # 1x JSON containing escaped quotes `\"` (neighbor field OR same string) must NOT enable allow_double!
        for esc_lbl, esc_blob in (
            ("1x-neighbor-esc-dq", json.dumps({"msg": 'bad "cmd"', "stderr": pnl_txt})),
            (
                "1x-same-str-esc-dq",
                json.dumps({"stderr": 'File "app.py", line 1\n' + pnl_txt}),
            ),
        ):
            red_e = _redact_colab_secrets(esc_blob)
            for lk in ("TYPER_PNL", "PANEL_NL", "112233", "445566", "778899", "AABBCC"):
                assert lk not in red_e, (width, esc_lbl, lk, red_e)
            assert "&k=1" in red_e and _redact_colab_secrets(red_e) == red_e
            json.loads(red_e)

    # Raw & JSON Rich Panel with literal `\n` before wrapped proxy credential.
    buf_pp = io.StringIO()
    Console(file=buf_pp, width=50, force_terminal=False, color_system=None).print(
        Panel(
            "foo\\nhttps://user:PANEL_PROXY_PASS_9988776655443322@proxy.example.com:8080/path",
            title="Error",
            width=50,
        )
    )
    pp_txt = buf_pp.getvalue()
    for pp_lbl, pp_blob in (
        ("raw", pp_txt),
        ("1x-esc-dq", json.dumps({"msg": 'bad "cmd"', "stderr": pp_txt})),
        ("2x", json.dumps(json.dumps({"stderr": pp_txt}))),
    ):
        red_pp = _redact_colab_secrets(pp_blob)
        assert "PANEL_PROXY" not in red_pp and "55443322" not in red_pp, (pp_lbl, red_pp)
        assert "[REDACTED]@proxy.example.com:8080" in red_pp, (pp_lbl, red_pp)
        assert _redact_colab_secrets(red_pp) == red_pp

    # Live Typer `rich_format_error` probe when `google-colab-cli` venv is installed.
    if real_colab:
        typer_probe = subprocess.run(
            [
                str(Path(real_colab).resolve().parent / "python"),
                "-c",
                "import io, click, typer.rich_utils as ru; from rich.console import Console; "
                "sec='TYPER_LIVE_SEC_112233445566778899'; "
                "\nfor w in (50, 55):\n b=io.StringIO()\n ru._get_rich_console=lambda stderr=False, _b=b, _w=w: "
                "Console(file=_b, width=_w, force_terminal=False, color_system=None)\n "
                "ru.rich_format_error(click.UsageError(f'foo\\\\nhttps://r.io/a?colab-runtime-proxy-token={sec}&k=1'))\n "
                "print(f'===TW{w}==='); print(b.getvalue())",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        if typer_probe.returncode == 0 and "===TW50===" in typer_probe.stdout:
            for chunk_tw in typer_probe.stdout.split("===TW")[1:]:
                tw_txt = chunk_tw.split("===\n", 1)[1]
                for tw_lbl, tw_blob in (
                    ("raw", tw_txt),
                    ("1x-esc-dq", json.dumps({"msg": 'bad "cmd"', "stderr": tw_txt})),
                    ("2x", json.dumps(json.dumps({"stderr": tw_txt}))),
                ):
                    red_tw = _redact_colab_secrets(tw_blob)
                    assert "TYPER_LIVE" not in red_tw and "5566778899" not in red_tw, (
                        tw_lbl,
                        red_tw,
                    )
                    assert _redact_colab_secrets(red_tw) == red_tw

    # 3-column Rich `Table(overflow="fold")`: wrapped proxy + query credentials in Col 2 and Col 3
    # without scrambling adjacent columns, plus worst-case `@` wrapping at start of next row.
    tbl3 = Table(show_header=True)
    tbl3.add_column("C1", overflow="fold")
    tbl3.add_column("C2", overflow="fold")
    tbl3.add_column("C3", overflow="fold")
    tbl3.add_row(
        "col1_wraps_across_many_lines_alpha_beta_gamma",
        "https://proxyuser:TBL3_MID_SEC_112233445566@proxy.corp:8080/api?colab-runtime-proxy-token=TBL3_Q_SEC_9988776655&v=1",
        "col3_wraps_across_many_lines_one_two_three",
    )
    tbl3.add_row(
        "col1_row2_wraps_delta_epsilon",
        "col2_row2_wraps_zeta_eta",
        "https://proxyuser:TBL3_C3_SEC_AABBCCDDEEFF@proxy.corp:8080/tunnel",
    )
    buf_tbl3 = io.StringIO()
    Console(file=buf_tbl3, width=55, force_terminal=False, color_system=None).print(tbl3)
    tbl3_txt = buf_tbl3.getvalue()
    for ser_lbl, blob in (
        ("raw", tbl3_txt),
        ("1x", json.dumps({"stderr": tbl3_txt})),
        ("2x", json.dumps(json.dumps({"stderr": tbl3_txt}))),
    ):
        red3 = _redact_colab_secrets(blob)
        for lk in ("TBL3_MID_", "TBL3_Q_", "TBL3_C3_", "445566", "776655", "DDEEFF"):
            assert lk not in red3, (ser_lbl, lk, red3)
        for keep in ("col1_wraps", "col3_wraps", "col2_row2", "&v=1"):
            assert keep in red3, (ser_lbl, keep, red3)
        assert _redact_colab_secrets(red3) == red3
        if ser_lbl == "1x":
            json.loads(red3)
        elif ser_lbl == "2x":
            json.loads(json.loads(red3))

    # Deep relative path (40+ wraps at 40 cols) in `MaxRetryError` must not hit wrap cap.
    deep_40 = _render_maxretry(
        "/" + ("b" * 1400) + "?authuser=0&colab-runtime-proxy-token=MR_40W_SEC_AABBCC112233",
        40,
    )
    for ser_lbl, blob in (
        ("raw", deep_40),
        ("1x", json.dumps({"stderr": deep_40})),
        ("2x", json.dumps(json.dumps({"stderr": deep_40}))),
    ):
        red40 = _redact_colab_secrets(blob)
        assert "MR_40W_" not in red40 and "112233" not in red40, (ser_lbl, red40)
        assert _redact_colab_secrets(red40) == red40

    # Trailing-dot and integer:float metric formats accepted by `parse_metrics`.
    for m_line_h, m_exp_h in (
        ("1.: 0.9", {"1.": 0.9}),
        ("100:0.9", {"100": 0.9}),
    ):
        red_mh = _redact_colab_secrets(f"/api/a?token=demo\n{m_line_h}\n")
        assert "demo" not in red_mh and parse_metrics(red_mh) == m_exp_h

    # Worst-case single-line JSON with Rich vbar + 2,000 literal `\n` + `\"` must stay linear (< 1.0s).
    vbar_2000 = json.dumps(
        {
            "stdout": '│ "hdr" │\n'
            + " ".join(
                f"x\\\\nhttps://example.org/item/{i:04d}/shard.tar?v=1"
                for i in range(2000)
            )
        }
    )
    t_vb = time.perf_counter()
    _redact_colab_secrets(vbar_2000)
    assert time.perf_counter() - t_vb < 1.0

    # `reuse_session=False` failed `colab new` cleans up ephemeral state file when idle.
    sb_fail_new = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            keep_alive=False,
            reuse_session=False,
            auto_proxy=False,
        ),
        tmp_path / "w_r15_fail_new",
    )
    sf_fail = sb_fail_new._state_file
    assert sf_fail is not None
    sf_fail.write_text("{}", encoding="utf-8")
    sb_fail_new._run_colab = (  # type: ignore[method-assign]
        lambda sub_args, **_kw: subprocess.CompletedProcess(
            sub_args, 1 if sub_args and sub_args[0] == "new" else 0, "", "quota exceeded"
        )
    )
    res_fn = sb_fail_new.run_project(proj, entry_point="main.py", timeout_sec=10)
    assert res_fn.returncode == -1 and not sf_fail.exists()

    # `@` wrapping at col 0 of next row in a 3-col Rich table preserves `[REDACTED]@host` and all columns.
    at_col0_tbl = (
        "│ col1_part1 │ http://user:AT0_SECRET_1122 │ col3_part1 │\n"
        "│ col1_part2 │ @proxy.example.org:8080/x   │ col3_part2 │\n"
    )
    for at_lbl, at_blob in (
        ("raw", at_col0_tbl),
        ("1x", json.dumps({"stderr": at_col0_tbl})),
    ):
        red_at = _redact_colab_secrets(at_blob)
        assert "AT0_SECRET" not in red_at and "1122" not in red_at, (at_lbl, red_at)
        assert "[REDACTED]@proxy.example.org:8080/x" in red_at, (at_lbl, red_at)
        for keep in ("col1_part1", "col1_part2", "col3_part1", "col3_part2"):
            assert keep in red_at, (at_lbl, keep, red_at)
        assert _redact_colab_secrets(red_at) == red_at

    # Real two-thread `reuse_session=False` race: Thread A finishing after replacement must not stop Thread B's VM.
    import threading

    sb_thr = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            keep_alive=False,
            reuse_session=False,
            auto_proxy=False,
        ),
        tmp_path / "w_r15_thr",
    )
    stops_thr: list[str] = []
    exec_a_in = threading.Event()
    b_ready = threading.Event()
    b_go = threading.Event()

    def _run_thr(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        cmd = sub_args[0] if sub_args else ""
        if cmd == "stop":
            stops_thr.append(sub_args[sub_args.index("-s") + 1])
            return subprocess.CompletedProcess(sub_args, 0, "", "")
        if cmd == "exec":
            if not exec_a_in.is_set():
                exec_a_in.set()
                assert b_ready.wait(timeout=5.0)
                return subprocess.CompletedProcess(
                    sub_args,
                    0,
                    'accuracy: 0.9\n__RC_COLAB_META__:{"returncode":0,"timed_out":false,"elapsed_sec":0.1}\n',
                    "",
                )
            b_ready.set()
            assert b_go.wait(timeout=5.0)
            return subprocess.CompletedProcess(
                sub_args,
                0,
                'accuracy: 0.95\n__RC_COLAB_META__:{"returncode":0,"timed_out":false,"elapsed_sec":0.1}\n',
                "",
            )
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    sb_thr._run_colab = _run_thr  # type: ignore[method-assign]
    t_a = threading.Thread(
        target=lambda: sb_thr.run_project(proj, entry_point="main.py", timeout_sec=10)
    )
    t_a.start()
    assert exec_a_in.wait(timeout=5.0)
    sess_a_thr = sb_thr._active_session
    assert sess_a_thr is not None
    sb_thr._invalidate_dead_session(expected_session=sess_a_thr)
    t_b = threading.Thread(
        target=lambda: sb_thr.run_project(proj, entry_point="main.py", timeout_sec=10)
    )
    t_b.start()
    assert b_ready.wait(timeout=5.0)
    sess_b_thr = sb_thr._active_session
    assert sess_b_thr is not None and sess_b_thr != sess_a_thr
    t_a.join(timeout=5.0)
    assert not t_a.is_alive()
    assert sb_thr._active_session == sess_b_thr and sess_b_thr not in stops_thr
    b_go.set()
    t_b.join(timeout=5.0)
    assert not t_b.is_alive()
    assert sess_b_thr in stops_thr and sb_thr._active_session is None


def test_r17_colab_unified_rich_boxes_concurrency_and_r16_p1_regressions(
    tmp_path: Path,
) -> None:
    """Round 17 regressions (`R16-B1`..`R16-B13`), Rich Table/Panel fuzz matrix, and latency gates."""
    import io
    import subprocess
    import threading
    import time

    import requests
    import urllib3
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table
    from urllib3.exceptions import MaxRetryError, NewConnectionError

    from researchclaw.config import ColabCliConfig
    from researchclaw.experiment.colab_cli_sandbox import (
        ColabCliSandbox,
        _redact_colab_secrets,
    )
    from researchclaw.experiment.sandbox import parse_metrics

    def _render_rich(obj: object, width: int) -> str:
        buf = io.StringIO()
        Console(
            file=buf, width=width, force_terminal=False, color_system=None
        ).print(obj)
        return buf.getvalue()

    def _ser_variants(txt: str) -> list[tuple[str, str]]:
        return [
            ("raw", txt),
            ("1x_uni", json.dumps({"a": "│ banner │", "b": txt}, ensure_ascii=False)),
            ("1x_asc", json.dumps({"a": "│ banner │", "b": txt}, ensure_ascii=True)),
            (
                "2x_uni",
                json.dumps(
                    json.dumps({"a": "│ banner │", "b": txt}, ensure_ascii=False),
                    ensure_ascii=False,
                ),
            ),
            (
                "2x_mix",
                json.dumps(
                    json.dumps({"a": "│ banner │", "b": txt}, ensure_ascii=False),
                    ensure_ascii=True,
                ),
            ),
            (
                "2x_asc",
                json.dumps(
                    json.dumps({"a": "│ banner │", "b": txt}, ensure_ascii=True),
                    ensure_ascii=True,
                ),
            ),
        ]

    # ------------------------------------------------------------------
    # R16-B2: O(N log N) latency gate (< 0.5s) + cross-JSON-field Rich `│` isolation.
    # ------------------------------------------------------------------
    blob_b2_perf = json.dumps(
        {
            "table": "│ https://u:SECRETPW │\n│ @proxy.example.com │",
            "items": [
                f"https://example.org/item/{i:04d}/shard.tar?v=1" for i in range(2000)
            ],
        }
    )
    t0_b2 = time.perf_counter()
    red_b2_perf = _redact_colab_secrets(blob_b2_perf)
    elapsed_b2 = time.perf_counter() - t0_b2
    assert elapsed_b2 < 0.5, f"R16-B2 N=2000 latency regressed: {elapsed_b2:.4f}s"
    assert "SECRETPW" not in red_b2_perf and "[REDACTED]@proxy.example.com" in red_b2_perf
    assert _redact_colab_secrets(red_b2_perf) == red_b2_perf
    json.loads(red_b2_perf)

    b2_cross_q = json.dumps(
        {
            "a": "│ banner │",
            "b": "│ https://api.example.com/v1?token=PART1_ │\n│ PART2_QSECRET_1 │",
        },
        ensure_ascii=False,
    )
    red_b2_q = _redact_colab_secrets(b2_cross_q)
    assert "PART1_" not in red_b2_q and "PART2_QSECRET_1" not in red_b2_q
    assert _redact_colab_secrets(red_b2_q) == red_b2_q
    json.loads(red_b2_q)

    for ascii_flag in (False, True):
        b2_cross_p = json.dumps(
            {
                "a": "│ banner │",
                "b": "│ col1 │ https://u:PW1_ │ col3 │\n│ k1   │ PW2@proxy.test │ k3   │",
            },
            ensure_ascii=ascii_flag,
        )
        red_b2_p = _redact_colab_secrets(b2_cross_p)
        assert "PW1_" not in red_b2_p and "PW2" not in red_b2_p
        assert "@proxy.test" in red_b2_p and "col1" in red_b2_p and "col3" in red_b2_p
        assert _redact_colab_secrets(red_b2_p) == red_b2_p
        json.loads(red_b2_p)

    # ------------------------------------------------------------------
    # R16-B3: O(N) latency gate (< 0.2s) on N=1000 slash-path lines (with & without trailing `?v=1`).
    # ------------------------------------------------------------------
    paths_1000 = "\n".join(f"/data/train/{i:05d}.png" for i in range(1000)) + "\n"
    for lbl_b3, txt_b3 in (
        ("zero_q", paths_1000),
        ("trailing_q", paths_1000 + "/api/check?v=1\n"),
    ):
        t0_b3 = time.perf_counter()
        red_b3 = _redact_colab_secrets(txt_b3)
        elapsed_b3 = time.perf_counter() - t0_b3
        assert elapsed_b3 < 0.2, f"R16-B3 {lbl_b3} too slow: {elapsed_b3:.4f}s"
        assert red_b3 == txt_b3

    # ------------------------------------------------------------------
    # R16-B13: O(N) latency gate (< 0.5s) on N=16000 scalar lines + email.
    # ------------------------------------------------------------------
    b13_txt = (
        "https://datasets.example/file.tar\n"
        + "".join(f"step={i}\n" for i in range(16000))
        + "contact=team@example.org\n"
    )
    t0_b13 = time.perf_counter()
    red_b13 = _redact_colab_secrets(b13_txt)
    elapsed_b13 = time.perf_counter() - t0_b13
    assert elapsed_b13 < 0.5, f"R16-B13 N=16000 too slow: {elapsed_b13:.4f}s"
    assert red_b13 == b13_txt

    # ------------------------------------------------------------------
    # R16-B4, B5, B9, B10, B12: Unified column-aware Rich Table & Panel fuzz matrix.
    # ------------------------------------------------------------------
    fuzz_cases = [
        (
            "1col_proxy",
            1,
            ["https://u:FUZZ_PSEC_9911@proxy.test:8080/x"],
            ("FUZZ_PSEC", "9911"),
            (16, 18, 20, 24),
        ),
        (
            "2col_proxy_pop",
            2,
            ["stage_alpha_1\nstage_beta_2", "https://u:FUZZ_PSEC_8822@proxy.test/p"],
            ("FUZZ_PSEC", "8822"),
            (22, 26, 32),
        ),
        (
            "3col_quoted_proxy_r16_b5",
            3,
            ['"step"', "https://u:FUZZ_QPW_7733@proxy.test", '"stage"'],
            ("FUZZ_QPW", "7733"),
            (20, 22, 26, 32),
        ),
        (
            "3col_split_scheme_r16_b9",
            3,
            ["c1", "https://u:SECRETPW@proxy.test", "c3"],
            ("SECRETPW", "CRETPW", "u:SE"),
            (20, 22),
        ),
        (
            "3col_right_rel_r16_b4",
            3,
            [
                "k1",
                "v1",
                "/api/v1/sessions/part1012345678901234567?access_token=SECRET_C3D",
            ],
            ("SECRET_C3D", "CRET_C3D"),
            (22, 26, 32),
        ),
        (
            "3col_mid_rel_pop_r16_b10",
            3,
            [
                "col1_a\ncol1_b\ncol1_c",
                "/api/v1/sessions/part123456789?access_token=FUZZ_MID_5555",
                "col3_a\ncol3_b\ncol3_c",
            ],
            ("FUZZ_MID", "5555"),
            (26, 30, 36),
        ),
        (
            "2col_port_cast_r16_b12",
            2,
            [
                "step1\nstep2\nstep3",
                "Port could not be cast to integer value as 'user:FUZZ_PORT_4466@proxy.test'",
            ],
            ("FUZZ_PORT", "4466"),
            (30, 38, 45),
        ),
        (
            "2col_invalid_hdr_r16_b11",
            2,
            [
                "step1\nstep2\nstep3",
                "Invalid leading whitespace, reserved character(s), or return character(s) in header value: ' FUZZ_IHDR_3377'",
            ],
            ("FUZZ_IHDR", "3377"),
            (34, 42, 52),
        ),
    ]
    for cname, ncols, row_vals, secrets, widths in fuzz_cases:
        for w in widths:
            tbl = Table(width=w)
            for ci in range(ncols):
                tbl.add_column(f"c{ci}", overflow="fold")
            tbl.add_row(*row_vals)
            rendered = _render_rich(tbl, w)
            if cname == "3col_split_scheme_r16_b9" and w == 20:
                assert "://" not in rendered, f"Expected split scheme at w=20: {rendered!r}"
            for slbl, blob in _ser_variants(rendered):
                red = _redact_colab_secrets(blob)
                for sec in secrets:
                    assert sec not in red, (cname, w, slbl, sec, red)
                assert "[REDACTED]" in red, (cname, w, slbl, red)
                assert _redact_colab_secrets(red) == red, (cname, w, slbl, red)
                if slbl.startswith("1x"):
                    json.loads(red)
                elif slbl.startswith("2x"):
                    json.loads(json.loads(red))

    for pw in (20, 24, 30, 36, 44, 60):
        p_txt = _render_rich(
            Panel(
                "Authorization: Bearer FUZZ_AUTH_BEARER_11223344\n"
                "X-Colab-Runtime-Proxy-Token: FUZZ_COLAB_TOK_55667788\n"
                "X-Goog-Colab-Token: FUZZ_GOOG_TOK_99001122",
                width=pw,
            ),
            pw,
        )
        for slbl, blob in _ser_variants(p_txt):
            red_p = _redact_colab_secrets(blob)
            for sec in (
                "FUZZ_AUTH",
                "11223344",
                "FUZZ_COLAB",
                "55667788",
                "FUZZ_GOOG",
                "99001122",
            ):
                assert sec not in red_p, (pw, slbl, sec, red_p)
            assert red_p.count("[REDACTED]") == 3, (pw, slbl, red_p)
            assert _redact_colab_secrets(red_p) == red_p
            if slbl.startswith("1x"):
                json.loads(red_p)
            elif slbl.startswith("2x"):
                json.loads(json.loads(red_p))

    # ------------------------------------------------------------------
    # R16-B6: ML metric preservation for `100:1e-3`, `100:+5`, `100:-5` and Unicode metrics.
    # ------------------------------------------------------------------
    for m_line, m_exp in (
        ("100:1e-3", {"100": 1e-3}),
        ("100:+5", {"100": 5.0}),
        ("100:-5", {"100": -5.0}),
        ("δ1: 0.98", {"δ1": 0.98}),
        ("α_loss: 0.12", {"α_loss": 0.12}),
        ("β1_score: 0.85", {"β1_score": 0.85}),
    ):
        red_m = _redact_colab_secrets(f"https://r.io/a?token=METRIC_SEC_123\n{m_line}\n")
        assert "METRIC_SEC_123" not in red_m
        assert parse_metrics(red_m) == m_exp, (m_line, parse_metrics(red_m), red_m)

    # ------------------------------------------------------------------
    # R16-B11: Real `urllib3.MaxRetryError` comma-in-path + `requests.InvalidHeader`.
    # ------------------------------------------------------------------
    pool = urllib3.HTTPSConnectionPool("127.0.0.1", port=443)
    mr_err = str(
        MaxRetryError(
            pool,
            "/api/contents/part,0001/model.pt?authuser=0&colab-runtime-proxy-token=COMMA_PATH_SECRET_11223344",
            reason=NewConnectionError(pool, "Connection refused"),
        )
    )
    mr_wrapped = "\n".join(mr_err[i : i + 50] for i in range(0, len(mr_err), 50))
    for mr_lbl, mr_txt in (
        ("wrapped_50", mr_wrapped),
        (
            "after_comma",
            "/api/contents/part,\n0001/model.pt?authuser=0&colab-runtime-proxy-token=COMMA_PATH_SECRET_1122\n3344",
        ),
        (
            "before_comma",
            "/api/contents/part\n,0001/model.pt?authuser=0&colab-runtime-proxy-token=COMMA_PATH_SECRET_1122\n3344",
        ),
    ):
        for slbl, blob in (
            ("raw", mr_txt),
            ("1x_uni", json.dumps({"e": mr_txt}, ensure_ascii=False)),
            ("1x_asc", json.dumps({"e": mr_txt}, ensure_ascii=True)),
        ):
            r_mr = _redact_colab_secrets(blob)
            assert "COMMA_PATH_SECRET" not in r_mr and "3344" not in r_mr, (
                mr_lbl,
                slbl,
                r_mr,
            )
            assert "[REDACTED]" in r_mr and _redact_colab_secrets(r_mr) == r_mr

    ih_msg = ""
    try:
        requests.Request(
            "GET",
            "https://example.com",
            headers={"X-Goog-Colab-Token": " GOOG_HDR_SECRET_9988"},
        ).prepare()
    except requests.exceptions.InvalidHeader as exc_ih:
        ih_msg = str(exc_ih)
    assert "GOOG_HDR_SECRET_9988" in ih_msg
    for slbl, blob in (
        ("raw", ih_msg),
        ("1x_uni", json.dumps({"e": ih_msg}, ensure_ascii=False)),
        ("1x_asc", json.dumps({"e": ih_msg}, ensure_ascii=True)),
        ("2x", json.dumps(json.dumps({"e": ih_msg}))),
    ):
        r_ih = _redact_colab_secrets(blob)
        assert "GOOG_HDR_SECRET_9988" not in r_ih and "'[REDACTED]'" in r_ih, (slbl, r_ih)
        assert _redact_colab_secrets(r_ih) == r_ih

    # ------------------------------------------------------------------
    # R16-B1: `reuse_session=False` finally retries pending stops & cleans ephemeral state file after 2 bootstrap losses.
    # ------------------------------------------------------------------
    fake_bin = tmp_path / "colab_r17"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    proj = tmp_path / "proj_r17"
    proj.mkdir()
    (proj / "main.py").write_text("print('ok')\n", encoding="utf-8")

    sb_b1 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            keep_alive=False,
            reuse_session=False,
            auto_proxy=False,
            packages=("demo-pkg",),
        ),
        tmp_path / "w_r17_b1",
    )
    sf_b1 = sb_b1._state_file
    assert sf_b1 is not None
    sf_b1.write_text("{}", encoding="utf-8")
    b1_names = ["A", "B"]
    b1_stop_counts: dict[str, int] = {"A": 0, "B": 0}
    sb_b1._fresh_session_name = lambda **_kw: b1_names.pop(0)  # type: ignore[method-assign]

    def _run_b1(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        cmd = sub_args[0] if sub_args else ""
        if cmd == "exec":
            return subprocess.CompletedProcess(sub_args, 1, "", "session appears to be lost")
        if cmd == "stop":
            t_name = sub_args[sub_args.index("-s") + 1]
            b1_stop_counts[t_name] = b1_stop_counts.get(t_name, 0) + 1
            if b1_stop_counts[t_name] == 1:
                return subprocess.CompletedProcess(sub_args, 1, "", "HTTP 503 transient")
            return subprocess.CompletedProcess(sub_args, 0, "", "")
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    sb_b1._run_colab = _run_b1  # type: ignore[method-assign]
    res_b1 = sb_b1.run_project(proj, entry_point="main.py", timeout_sec=10)
    assert res_b1.returncode == -1
    assert sb_b1._pending_stop_sessions == []
    assert b1_stop_counts == {"A": 2, "B": 2}
    assert not sf_b1.exists()

    # ------------------------------------------------------------------
    # R16-B7: Concurrent `reuse_session=False` runs never share generation or kill peer mid-exec.
    # ------------------------------------------------------------------
    sb_b7 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            keep_alive=False,
            reuse_session=False,
            auto_proxy=False,
        ),
        tmp_path / "w_r17_b7",
    )
    b7_active: set[str] = set()
    b7_stop_while_active: list[tuple[str, bool]] = []
    b7_vms = ["A", "B"]
    sb_b7._fresh_session_name = lambda **_kw: b7_vms.pop(0)  # type: ignore[method-assign]
    t1_in_exec = threading.Event()

    def _run_b7(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        cmd = sub_args[0] if sub_args else ""
        if cmd == "exec":
            s_name = sub_args[sub_args.index("-s") + 1]
            b7_active.add(s_name)
            t1_in_exec.set()
            time.sleep(0.08)
            alive = s_name in b7_active
            b7_active.discard(s_name)
            if not alive:
                return subprocess.CompletedProcess(sub_args, 1, "", "session killed mid-exec")
            return subprocess.CompletedProcess(
                sub_args,
                0,
                '__RC_COLAB_META__:{"returncode":0,"timed_out":false,"elapsed_sec":0.05}\n',
                "",
            )
        if cmd == "stop":
            s_name = sub_args[sub_args.index("-s") + 1]
            if s_name in b7_active:
                b7_stop_while_active.append((s_name, True))
                b7_active.discard(s_name)
            return subprocess.CompletedProcess(sub_args, 0, "", "")
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    sb_b7._run_colab = _run_b7  # type: ignore[method-assign]
    b7_rcs: dict[int, int] = {}

    def _b7_worker(idx: int) -> None:
        b7_rcs[idx] = sb_b7.run_project(proj, entry_point="main.py", timeout_sec=10).returncode

    th1 = threading.Thread(target=_b7_worker, args=(1,))
    th2 = threading.Thread(target=_b7_worker, args=(2,))
    th1.start()
    assert t1_in_exec.wait(timeout=3.0)
    th2.start()
    th1.join(timeout=5.0)
    th2.join(timeout=5.0)
    assert b7_rcs == {1: 0, 2: 0}
    assert b7_stop_while_active == []
    assert sb_b7._session_generation == 2

    # ------------------------------------------------------------------
    # R16-B8: External friendly-name rebind in shared state store aborts `restart-kernel` at all 3 sites.
    # ------------------------------------------------------------------
    shared_sf = tmp_path / "shared_r17_b8.json"
    shared_sf.write_text(
        json.dumps({"train": {"endpoint": "endpoint-B", "url": "https://b.colab"}}),
        encoding="utf-8",
    )
    sb_b8 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            session_name="train",
            state_file=str(shared_sf),
            keep_alive=True,
            reuse_session=True,
            auto_proxy=False,
        ),
        tmp_path / "w_r17_b8",
    )
    restarts_b8: list[list[str]] = []
    sb_b8._run_colab = (  # type: ignore[method-assign]
        lambda sub_args, **_kw: (
            restarts_b8.append(sub_args)
            if sub_args and sub_args[0] == "restart-kernel"
            else None,
            subprocess.CompletedProcess(sub_args, 0, "", ""),
        )[1]
    )
    # Site 1: _recover_kernel_after_bootstrap_timeout
    sb_b8._active_session = "train"
    sb_b8._owns_session = True
    sb_b8._session_endpoints["train"] = "endpoint-A"
    sb_b8._recover_kernel_after_bootstrap_timeout(
        "train", expected_generation=sb_b8._session_generation
    )
    assert restarts_b8 == [] and sb_b8._active_session is None

    # Site 2: outer timeout in _execute_staged_dir
    sb_b8._active_session = "train"
    sb_b8._owns_session = True
    sb_b8._session_endpoints["train"] = "endpoint-A"
    sb_b8._ensure_session = lambda: "train"  # type: ignore[method-assign]
    sb_b8._upload_file = lambda *_a, **_kw: subprocess.CompletedProcess([], 0, "", "")  # type: ignore[method-assign]

    def _run_b8_to(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if sub_args and sub_args[0] == "exec":
            raise subprocess.TimeoutExpired(sub_args, 10)
        if sub_args and sub_args[0] == "restart-kernel":
            restarts_b8.append(sub_args)
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    sb_b8._run_colab = _run_b8_to  # type: ignore[method-assign]
    res_b8_to = sb_b8.run_project(proj, entry_point="main.py", timeout_sec=10)
    assert res_b8_to.timed_out is True and restarts_b8 == []

    # Site 3: _KERNEL_CRASH_TOKENS in _execute_staged_dir
    sb_b8._active_session = "train"
    sb_b8._owns_session = True
    sb_b8._session_endpoints["train"] = "endpoint-A"

    def _run_b8_crash(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if sub_args and sub_args[0] == "exec":
            return subprocess.CompletedProcess(sub_args, 1, "", "kernel dead")
        if sub_args and sub_args[0] == "restart-kernel":
            restarts_b8.append(sub_args)
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    sb_b8._run_colab = _run_b8_crash  # type: ignore[method-assign]
    sb_b8.run_project(proj, entry_point="main.py", timeout_sec=10)
    assert restarts_b8 == [] and sb_b8._active_session is None

    # Narrow-column folded `InvalidHeader` (pre-comma newline wrap) & ellipsized `Failed to parse:`
    # across raw / 1x / 2x JSON (both Unicode and ensure_ascii=True).
    for lbl, sec, msg, ovf, width in (
        (
            "narrow_inv_hdr_str",
            "SECRET_NW_HDR_S",
            "requests.exceptions.InvalidHeader: Invalid leading whitespace, reserved character(s), or return character(s) in header value: 'Bearer SECRET_NW_HDR_S'",
            "fold",
            34,
        ),
        (
            "narrow_inv_hdr_bytes",
            "SECRET_NW_HDR_B",
            "requests.exceptions.InvalidHeader: Invalid leading whitespace, reserved character(s), or return character(s) in header value: b'Bearer SECRET_NW_HDR_B'",
            "fold",
            34,
        ),
        (
            "ellipsis_failed_parse",
            "SECRET_NW_U3",
            "urllib3.exceptions.LocationParseError: Failed to parse: http://user:SECRET_NW_U3@proxy.local:3128",
            "ellipsis",
            44,
        ),
    ):
        t_nw = Table(show_header=True, width=width)
        t_nw.add_column("a", overflow=ovf)
        t_nw.add_column("b", overflow=ovf)
        t_nw.add_column("c", overflow=ovf)
        t_nw.add_row('"odd_a', '"odd_b', msg)
        c_nw = Console(width=width, force_terminal=False, color_system=None, no_color=True)
        with c_nw.capture() as cap_nw:
            c_nw.print(t_nw)
        rendered_nw = cap_nw.get()
        for enc_nw in (
            rendered_nw,
            json.dumps({"m": rendered_nw, "tail": "│ ok │"}, ensure_ascii=False),
            json.dumps({"m": rendered_nw, "tail": "│ ok │"}, ensure_ascii=True),
            json.dumps(
                json.dumps({"m": rendered_nw, "tail": "│ ok │"}, ensure_ascii=False),
                ensure_ascii=True,
            ),
            json.dumps(
                json.dumps({"m": rendered_nw, "tail": "│ ok │"}, ensure_ascii=True),
                ensure_ascii=True,
            ),
        ):
            out_nw = _redact_colab_secrets(enc_nw)
            assert sec not in out_nw, f"{lbl} leaked in {enc_nw[:60]!r}"
    # Benign numeric port clipped by ellipsis must NOT be redacted.
    t_benign = Table(show_header=True, width=44)
    t_benign.add_column("a")
    t_benign.add_column("b")
    t_benign.add_column("c")
    t_benign.add_row("x", "y", "Failed to parse: http://example.com:8080/very/long/path/clipped")
    c_ben = Console(width=44, force_terminal=False, color_system=None, no_color=True)
    with c_ben.capture() as cap_ben:
        c_ben.print(t_benign)
    ben_rendered = cap_ben.get()
    assert _redact_colab_secrets(ben_rendered) == ben_rendered

    # ------------------------------------------------------------------
    # Round 17 adversarial hardening regressions (split schemes, wrapped quote after header,
    # HEAVY/DOUBLE/ASCII/HEAVY_HEAD boxes, border preservation, internal-pipe tokens,
    # overlapping edit merge, O(N log N) single-string vbar URLs, and corrupt endpoint guard).
    # ------------------------------------------------------------------
    from rich import box as rich_box

    for lbl_s, raw_s, sec_toks in (
        (
            "split_bearer_unquoted",
            "│ Authorization: Bea │\n│ rer SECRET_BEARER9 │",
            ("SECRET_BEARER9",),
        ),
        (
            "split_basic_unquoted",
            "│ Proxy-Authorization: Ba │\n│ sic SECRET_BASIC_XYZ123 │",
            ("SECRET_BASIC", "XYZ123"),
        ),
        (
            "wrapped_quote_after_header",
            '│ "Authorization │\n│ ": "Bearer SEC │\n│ RET_WQ2_999"   │',
            ("RET_WQ2", "999"),
        ),
        (
            "overlapping_auth_and_proxy",
            "│ Authorization: Bearer x_https://u:PW1_ │\n│ PW2@proxy.test                         │",
            ("PW1_", "PW2"),
        ),
    ):
        for vname, payload in _ser_variants(raw_s):
            red = _redact_colab_secrets(payload)
            for s_tok in sec_toks:
                assert s_tok not in red, f"{lbl_s} [{vname}] leaked {s_tok}: {red!r}"
            assert _redact_colab_secrets(red) == red
            if vname != "raw":
                json.loads(red)

    for bname, bstyle in (
        ("HEAVY", rich_box.HEAVY),
        ("DOUBLE", rich_box.DOUBLE),
        ("ASCII", rich_box.ASCII),
        ("HEAVY_HEAD", rich_box.HEAVY_HEAD),
    ):
        t_bp = Table(box=bstyle, show_header=False)
        t_bp.add_column(overflow="fold")
        t_bp.add_column(overflow="fold")
        t_bp.add_row("k1", "https://u:SECRET_BOX_PW@proxy.example.com")
        for vname, payload in _ser_variants(_render_rich(t_bp, 28)):
            red = _redact_colab_secrets(payload)
            assert "SECRET_BOX_PW" not in red, f"{bname} proxy [{vname}] leaked"
            assert _redact_colab_secrets(red) == red

        t_bq = Table(box=bstyle, show_header=False)
        t_bq.add_column(overflow="fold")
        t_bq.add_column(overflow="fold")
        t_bq.add_row("k1", "/api/v1/sessions/part101234567890?access_token=SECRET_QBOX_999")
        for vname, payload in _ser_variants(_render_rich(t_bq, 28)):
            red = _redact_colab_secrets(payload)
            assert "SECRET_QBO" not in red and "QBOX" not in red and "999" not in red, (
                f"{bname} relq [{vname}] leaked: {red!r}"
            )
            assert _redact_colab_secrets(red) == red

        t_bpc = Table(box=bstyle, show_header=False)
        t_bpc.add_column(overflow="fold")
        t_bpc.add_column(overflow="fold")
        t_bpc.add_row("k1", "Port could not be cast to integer value as 'SECRET_PORT_BOX'")
        for vname, payload in _ser_variants(_render_rich(t_bpc, 28)):
            red = _redact_colab_secrets(payload)
            assert "SECRET_PORT" not in red and "PORT_BOX" not in red, (
                f"{bname} port [{vname}] leaked"
            )
            assert _redact_colab_secrets(red) == red

        p_ba = _render_rich(
            Panel("Authorization: Bearer SECRET_BOX_AUTH_999", box=bstyle), 26
        )
        red_p_raw = _redact_colab_secrets(p_ba)
        assert "SECRET_BOX_AUTH" not in red_p_raw and "999" not in red_p_raw
        for ln in red_p_raw.splitlines()[1:-1]:
            assert ln.rstrip().endswith(("│", "┃", "║", "|")), (
                f"{bname} right border corrupted: {ln!r}"
            )
        for vname, payload in _ser_variants(p_ba):
            red = _redact_colab_secrets(payload)
            assert "SECRET_BOX_AUTH" not in red and "999" not in red
            assert _redact_colab_secrets(red) == red

        p_b1 = _render_rich(
            Panel("Authorization: Bearer SECRET_1ROW", box=bstyle), 50
        )
        for vname, payload in _ser_variants(p_b1):
            red = _redact_colab_secrets(payload)
            assert "SECRET_1ROW" not in red
            assert _redact_colab_secrets(red) == red

    # Internal-pipe tokens outside Rich boxes still redact completely.
    red_pipe_auth = _redact_colab_secrets("Authorization: Bearer auth0|SECRET_PIPE_999")
    assert "auth0" not in red_pipe_auth and "SECRET_PIPE_999" not in red_pipe_auth
    red_pipe_tok = _redact_colab_secrets("X-Colab-Runtime-Proxy-Token: org|SECRET_PIPE_888")
    assert "org" not in red_pipe_tok and "SECRET_PIPE_888" not in red_pipe_tok

    # Single-string 1000-vbar-URL O(N log N) latency gate (was ~2.0s O(N^2) before bisect_left EOL lookup).
    blob_vbar_1k = json.dumps(
        {"blob": "│ " + "https://example.org/x?v=1 │ " * 1000 + "\nend"}
    )
    t0_vb = time.perf_counter()
    red_vb = _redact_colab_secrets(blob_vbar_1k)
    elapsed_vb = time.perf_counter() - t0_vb
    assert elapsed_vb < 0.25, f"Single-string 1000-vbar-URL latency regressed: {elapsed_vb:.4f}s"
    assert red_vb == blob_vbar_1k

    # R16-B8 hardening: corrupt/missing endpoint entry for owned session in shared store refuses restart.
    sf_b8_corrupt = tmp_path / "b8_corrupt_sessions.json"
    sf_b8_corrupt.write_text(json.dumps({"sess-shared": {"endpoint": ""}}), encoding="utf-8")
    sb_b8_c = ColabCliSandbox(
        ColabCliConfig(
            reuse_session=True,
            keep_alive=True,
            session_name="sess-shared",
            state_file=str(sf_b8_corrupt),
        ),
        workdir=tmp_path / "b8_corrupt_wd",
    )
    sb_b8_c._colab_bin = "colab"
    sb_b8_c._active_session = "sess-shared"
    sb_b8_c._owns_session = True
    sb_b8_c._session_endpoints["sess-shared"] = "m-s-owned-ep"
    rk_c_calls: list[list[str]] = []
    sb_b8_c._run_colab = (  # type: ignore[method-assign]
        lambda sub_args, **_kw: (
            rk_c_calls.append(list(sub_args)),
            subprocess.CompletedProcess(sub_args, 0, "", ""),
        )[1]
    )
    sb_b8_c._restart_kernel_guarded(
        "sess-shared", expected_generation=sb_b8_c._session_generation
    )
    assert not any(c and c[0] == "restart-kernel" for c in rk_c_calls)
    assert sb_b8_c._active_session is None


def test_r18_colab_redos_rich_boxes_metrics_scaling_and_rebind_safety(
    tmp_path: Path,
) -> None:
    """Round 18 regressions for R17-P0-1 and R17-B1..R17-B8 in `colab_cli_sandbox.py`."""
    import io
    import subprocess
    import time
    from typing import Any

    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    from researchclaw.experiment.colab_cli_sandbox import (
        ColabCliConfig,
        ColabCliSandbox,
        _finalize_colab_cli_state,
        _redact_colab_secrets,
    )

    def _render(obj: object, width: int) -> str:
        buf = io.StringIO()
        Console(file=buf, width=width, force_terminal=False, color_system=None).print(
            obj
        )
        return buf.getvalue()

    # ------------------------------------------------------------------
    # R17-P0-1 + R17-B4: ReDoS < 10ms gate on Basic/Bearer + `||`/`|;` tokens
    #                    while leaving ASCII table border `|` unconsumed.
    # ------------------------------------------------------------------
    for lbl, hdr in (
        ("basic_std", "Authorization: Basic ZXhhbXBsZS11c2VyOmV4YW1wbGUtcGFzc3dvcmQ="),
        ("bearer_std", "Authorization: Bearer ya29.a0AfH6SMBx1234567890abcdef1234567890"),
        ("bearer_200", "Authorization: Bearer ya29." + "a0AfH6SMBx" * 20),
        ("pipes_200", "Authorization: Bearer " + "|" * 200 + " "),
        ("tok_pipes_200", "access_token=" + "|" * 200 + " "),
    ):
        _redact_colab_secrets(hdr)  # warm-up
        t0 = time.perf_counter()
        out = _redact_colab_secrets(hdr)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 10.0, f"{lbl} ReDoS regressed: {elapsed_ms:.3f} ms"
        if "pipes_200" not in lbl:
            assert "[REDACTED]" in out, (lbl, out)

    for raw_b4, leak_b4, exact_b4 in (
        ("access_token=abc||supersecret123", "supersecret123", "access_token=[REDACTED]"),
        ("access_token=||supersecret123", "supersecret123", "access_token=[REDACTED]"),
        (
            "Authorization: Bearer abc||supersecret123",
            "supersecret123",
            "Authorization: Bearer [REDACTED]",
        ),
        (
            "Authorization: Bearer ||supersecret123",
            "supersecret123",
            "Authorization: Bearer [REDACTED]",
        ),
        (
            "Authorization: Bearer abc|;supersecret123",
            "supersecret123",
            "Authorization: Bearer [REDACTED]",
        ),
        (
            "| Header | Authorization: Bearer abc |",
            "abc",
            "| Header | Authorization: Bearer [REDACTED] |",
        ),
        ("| k | access_token=abc |", "abc", "| k | access_token=[REDACTED] |"),
    ):
        out_b4 = _redact_colab_secrets(raw_b4)
        assert leak_b4 not in out_b4, (raw_b4, out_b4)
        assert out_b4 == exact_b4, (raw_b4, out_b4, exact_b4)
        assert _redact_colab_secrets(out_b4) == out_b4

    # ------------------------------------------------------------------
    # R17-B1: Single-row AND wrapped Rich panels & Markdown tables redact
    #         CustomScheme, Digest, AWS4-HMAC-SHA256, OAuth, and Hawk.
    # ------------------------------------------------------------------
    b1_cases: list[tuple[str, str, tuple[str, ...], tuple[str, ...]]] = [
        (
            "custom_box",
            "│ Authorization: CustomScheme MY_SUPER_SECRET_TOKEN │\n│ done │",
            ("MY_SUPER_SECRET_TOKEN",),
            ("done",),
        ),
        (
            "custom_wrap_after_scheme",
            "│ Authorization: CustomScheme │\n│ MY_SUPER_SECRET_TOKEN       │\n│ done                        │",
            ("MY_SUPER_SECRET_TOKEN",),
            ("done",),
        ),
        (
            "custom_wrap_after_scheme_pad2",
            "│ Authorization: CustomScheme  │\n│ MY_SUPER_SECRET_TOKEN        │\n│ done                         │",
            ("MY_SUPER_SECRET_TOKEN",),
            ("done",),
        ),
        (
            "custom_wrap_quoted",
            '│ Authorization: CustomScheme │\n│ "MY_SECRET_QUOTED"          │',
            ("MY_SECRET_QUOTED",),
            (),
        ),
        (
            "custom_md",
            "| Header | Authorization: CustomScheme MY_SUPER_SECRET_TOKEN |\n| Status | 200 |",
            ("MY_SUPER_SECRET_TOKEN",),
            ("200",),
        ),
        (
            "custom_md_status_ok",
            "| Header | Authorization: CustomScheme MY_SUPER_SECRET_TOKEN |\n| status | ok |\n| val_loss | 0.25 |",
            ("MY_SUPER_SECRET_TOKEN",),
            ("| ok |", "0.25"),
        ),
        (
            "custom_wrap",
            _render(Panel(Text("Authorization: CustomScheme MY_SUPER_SECRET_TOKEN")), 32),
            ("MY_SUPER", "SECRET_TOKEN"),
            (),
        ),
        (
            "digest_160",
            _render(
                Panel(
                    Text(
                        'Authorization: Digest username="fixture-user", realm="test", '
                        'nonce="abc", response="deadbeef1234567890abcdef"'
                    )
                ),
                160,
            ),
            ("fixture-user", "deadbeef1234567890abcdef"),
            (),
        ),
        (
            "digest_42",
            _render(
                Panel(
                    Text(
                        'Authorization: Digest username="fixture-user", realm="test", '
                        'nonce="abc", response="deadbeef1234567890abcdef"'
                    )
                ),
                42,
            ),
            ("fixture-user", "deadbeef", "1234567890"),
            (),
        ),
        (
            "aws4_160",
            _render(
                Panel(
                    Text(
                        "Authorization: AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/"
                        "20260101/us-east-1/s3/aws4_request, SignedHeaders=host;x-amz-date, "
                        "Signature=DEAD_BEEF_SIG"
                    )
                ),
                160,
            ),
            ("AKIAIOSFODNN7EXAMPLE", "DEAD_BEEF_SIG"),
            (),
        ),
        (
            "aws4_42",
            _render(
                Panel(
                    Text(
                        "Authorization: AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/"
                        "20260101/us-east-1/s3/aws4_request, SignedHeaders=host;x-amz-date, "
                        "Signature=DEAD_BEEF_SIG"
                    )
                ),
                42,
            ),
            ("AKIAIOSFODNN", "DEAD_BEEF"),
            (),
        ),
        (
            "oauth_160",
            _render(
                Panel(
                    Text(
                        'Authorization: OAuth oauth_consumer_key="ck", '
                        'oauth_token="OAUTH_TOK_99", oauth_signature="OAUTH_SIG_88"'
                    )
                ),
                160,
            ),
            ("OAUTH_TOK_99", "OAUTH_SIG_88"),
            (),
        ),
        (
            "oauth_40",
            _render(
                Panel(
                    Text(
                        'Authorization: OAuth oauth_consumer_key="ck", '
                        'oauth_token="OAUTH_TOK_99", oauth_signature="OAUTH_SIG_88"'
                    )
                ),
                40,
            ),
            ("OAUTH_TOK", "OAUTH_SIG"),
            (),
        ),
        (
            "hawk_160",
            _render(
                Panel(
                    Text(
                        'Authorization: Hawk id="dh37fgj492je", ts="1353832234", '
                        'nonce="j4h3g2", mac="HAWK_MAC_SECRET_77"'
                    )
                ),
                160,
            ),
            ("HAWK_MAC_SECRET_77",),
            (),
        ),
        (
            "hawk_40",
            _render(
                Panel(
                    Text(
                        'Authorization: Hawk id="dh37fgj492je", ts="1353832234", '
                        'nonce="j4h3g2", mac="HAWK_MAC_SECRET_77"'
                    )
                ),
                40,
            ),
            ("HAWK_MAC", "SECRET_77"),
            (),
        ),
    ]
    for lbl, txt, leaks, keeps in b1_cases:
        for ser_lbl, blob in (
            ("raw", txt),
            ("1x", json.dumps({"stderr": txt})),
            ("2x", json.dumps(json.dumps({"stderr": txt}))),
        ):
            red = _redact_colab_secrets(blob)
            for lk in leaks:
                assert lk not in red, (lbl, ser_lbl, lk, red)
            for kp in keeps:
                assert kp in red, (lbl, ser_lbl, kp, red)
            assert _redact_colab_secrets(red) == red
            if ser_lbl == "1x":
                json.loads(red)
            elif ser_lbl == "2x":
                json.loads(json.loads(red))

    # ------------------------------------------------------------------
    # R17-B2: Rich tables & Markdown tables preserve subsequent numeric ML metrics
    #         under BOTH Detector C AND Detector B (even when row 0 has widest label).
    # ------------------------------------------------------------------
    for lbl, r0 in (
        ("auth_row", ("Request", "Authorization: Bearer sample")),
        ("auth_widest", ("Authorization_Header", "Authorization: Bearer sample")),
        ("url_row", ("URL", "https://example.org/data?token=sample")),
        ("url_widest", ("Endpoint_Request_URL", "https://example.org/data?token=sample")),
    ):
        tbl_b2 = Table("Field", "Value")
        tbl_b2.add_row(*r0)
        tbl_b2.add_row("val_loss", "0.25")
        tbl_b2.add_row("accuracy", "0.91")
        out_b2 = _redact_colab_secrets(_render(tbl_b2, 80))
        assert "sample" not in out_b2, (lbl, out_b2)
        assert "0.25" in out_b2 and "0.91" in out_b2, (lbl, out_b2)
        assert _redact_colab_secrets(out_b2) == out_b2

    for md_b2 in (
        "| Auth | Authorization: Bearer sample |\n| status | ok |\n| val_loss | 0.25 |\n| accuracy | 0.91 |",
        "| URL | https://example.org/data?token=sample |\n| status | ok |\n| val_loss | 0.25 |\n| accuracy | 0.91 |",
    ):
        out_md = _redact_colab_secrets(md_b2)
        assert "sample" not in out_md, (md_b2, out_md)
        assert "| ok |" in out_md and "0.25" in out_md and "0.91" in out_md, (md_b2, out_md)

    # Simultaneous Col 0 word-wrap (`auth header`) and unequal multiline Col 0 (`a\nlonger_label`)
    # MUST NOT split the value column run or leak wrapped credentials!
    tbl_ww = Table()
    tbl_ww.add_column("Field", width=9, overflow="fold")
    tbl_ww.add_column("Value", width=26, overflow="fold")
    tbl_ww.add_row("auth header", "Authorization: Bearer PART1_TOPSECRET_PART2_LEAKED")
    out_ww = _redact_colab_secrets(_render(tbl_ww, 50))
    for lk_ww in ("PART1_TOPSECRET", "PART2_LEAK", "ED "):
        assert lk_ww not in out_ww, (lk_ww, out_ww)
    assert "[REDACTED]" in out_ww

    tbl_ml = Table()
    tbl_ml.add_column("Field", width=12, overflow="fold")
    tbl_ml.add_column("Value", width=28, overflow="fold")
    tbl_ml.add_row("a\nlonger_label", "Authorization: Bearer ML_PART1_SECRET_PART2_LEAK")
    out_ml = _redact_colab_secrets(_render(tbl_ml, 50))
    for lk_ml in ("ML_PART1", "SECRET_PART2", "LEAK"):
        assert lk_ml not in out_ml, (lk_ml, out_ml)
    assert "[REDACTED]" in out_ml

    # ------------------------------------------------------------------
    # R17-B3: Escaped Rich boxes inside repr(), json.dumps({"error": repr(tb)}),
    #         logfmt, odd-quote prefixes, and repr() tables with embedded `"`.
    # ------------------------------------------------------------------
    tb_b3 = "│ Authorization: Bearer TOP_SEC │\n│ RET_TOKEN_ABC987 │"
    tb_b3_q = '│ "k" │ Authorization: Bearer TOP_SEC │\n│ "v" │ RET_TOKEN_ABC987 │'
    for lbl, blob in (
        ("repr_ve", repr(ValueError(tb_b3))),
        ("json_repr_tb", json.dumps({"error": repr(tb_b3)})),
        ("json_repr_ve", json.dumps({"error": repr(ValueError(tb_b3))})),
        (
            "logfmt",
            "level=\"error\" msg='│ Authorization: Bearer TOP_SEC │\\n│ RET_TOKEN_ABC987 │'",
        ),
        (
            "odd_quote_pfx",
            '3.5" disk: {"log": "│ Authorization: Bearer TOP_SEC │\\n│ RET_TOKEN_ABC987 │", "k": "v"}',
        ),
        ("repr_embed_q", repr(tb_b3_q)),
        ("json_repr_embed_q", json.dumps({"error": repr(tb_b3_q)})),
    ):
        red_b3 = _redact_colab_secrets(blob)
        assert "TOP_SEC" not in red_b3 and "RET_TOKEN_ABC987" not in red_b3, (
            lbl,
            red_b3,
        )
        assert _redact_colab_secrets(red_b3) == red_b3
        if lbl.startswith("json_"):
            json.loads(red_b3)

    # ------------------------------------------------------------------
    # R17-B5: N-vs-4N linear scaling assertions for single-line UCS-4 JSON
    #         (with & without raw CR) and Rich boxes (Detectors A, B, C).
    # ------------------------------------------------------------------
    def _min_ms(fn: Any) -> float:
        fn()  # warm-up
        return min(
            (lambda t0: (fn(), (time.perf_counter() - t0) * 1000.0)[1])(
                time.perf_counter()
            )
            for _ in range(2)
        )

    s_ucs4_1k = '{"log": "' + ("🚀 https://e.co/a?k=1\\n" * 1000) + '"}\r'
    s_ucs4_4k = '{"log": "' + ("🚀 https://e.co/a?k=1\\n" * 4000) + '"}\r'
    t_u1 = _min_ms(lambda: _redact_colab_secrets(s_ucs4_1k))
    t_u4 = _min_ms(lambda: _redact_colab_secrets(s_ucs4_4k))
    assert t_u4 / max(t_u1, 0.5) < 8.0, (
        f"R17-B5 UCS-4 JSON quadratic scaling: 1k={t_u1:.2f}ms, 4k={t_u4:.2f}ms"
    )

    for lbl, gen in (
        ("rich_hdr", lambda n: "\n".join(f"│ Authorization: Bearer TOK_{i} │" for i in range(n))),
        ("rich_query", lambda n: "\n".join(f"│ https://e.co/a?token=TOK_{i} │" for i in range(n))),
        ("rich_proxy", lambda n: "\n".join(f"│ https://u:P_{i} │\n│ @h{i}.io:80 │" for i in range(n // 2))),
        ("rich_repr_dqs", lambda n: " ".join("'│ a │\\n│ b │' \"x\"" for _ in range(n // 2))),
        ("rich_repr_sq_unbal", lambda n: "'│ x │\\n│ y │" + (" 'a" * (n * 4))),
    ):
        s_512 = gen(512)
        s_2048 = gen(2048)
        t_r1 = _min_ms(lambda s=s_512: _redact_colab_secrets(s))
        t_r4 = _min_ms(lambda s=s_2048: _redact_colab_secrets(s))
        assert t_r4 / max(t_r1, 0.5) < 8.0, (
            f"R17-B5 {lbl} quadratic scaling: 512={t_r1:.2f}ms, 2048={t_r4:.2f}ms"
        )

    # ------------------------------------------------------------------
    # R17-B6: Wrapped-query redaction preserves NumPy/training metrics
    #         (`loss:1.`, `val_loss:1.e-3`, `100:7`) while redacting authority wraps.
    # ------------------------------------------------------------------
    for raw_b6, keep_b6 in (
        ("https://example.org/?token=SECRET_B6\nloss:1.", "loss:1."),
        ("https://example.org/?token=SECRET_B6\nval_loss:1.e-3", "val_loss:1.e-3"),
        ("https://example.org/?token=SECRET_B6\n100:7", "100:7"),
        ("https://example.org/?token=SECRET_B6\nloss : 1.", "loss : 1."),
        ("https://example.org/?token=SECRET_B6\nloss = 1.", "loss = 1."),
    ):
        out_b6 = _redact_colab_secrets(raw_b6)
        assert "SECRET_B6" not in out_b6 and keep_b6 in out_b6, (raw_b6, out_b6)
    out_b6_auth = _redact_colab_secrets("https://127.0.0.\n1:8080/api?token=AUTH_B6_SEC")
    assert "AUTH_B6_SEC" not in out_b6_auth, out_b6_auth

    # ------------------------------------------------------------------
    # R17-B8: All 4 live-verified Rich box credential leaks (a)-(d).
    # ------------------------------------------------------------------
    b8_cases: list[tuple[str, str, tuple[str, ...]]] = [
        (
            "b8a_quoted_ellipsis",
            "│ Failed to parse: 'http://user:MY_SECRET… │\n│ more │",
            ("MY_SECRET",),
        ),
        (
            "b8b_phys_row_embedded_json",
            '│ log │ {"stderr": "│ Authorization: Bearer PART1 │\\n│ PART2_LEAKED │"} │\n│ ok  │ done │',
            ("PART1", "PART2_LEAKED"),
        ),
        (
            "b8c_trailing_bs_nl",
            json.dumps(
                {
                    "msg": "│ C:\\\n│ Authorization: Bearer BS_PART1 │\n│ BS_PART2_LEAKED │"
                }
            ),
            ("BS_PART1", "BS_PART2_LEAKED"),
        ),
        (
            "b8c_trailing_bs_nl_2x",
            json.dumps(
                json.dumps(
                    {
                        "msg": "│ C:\\\n│ Authorization: Bearer BS_PART1 │\n│ BS_PART2_LEAKED │"
                    }
                )
            ),
            ("BS_PART1", "BS_PART2_LEAKED"),
        ),
        (
            "b8c_bs_crlf_proxy",
            '{"msg": "│ http://user:PASS1\\\\\\r\\n│ @proxy.internal:8080 │"}',
            ("PASS1",),
        ),
        (
            "b8d_split_u2026",
            "│ Failed to parse: http://user:MY_SEC\\u20 │\n│ 26                                     │",
            ("MY_SEC",),
        ),
    ]
    for lbl, blob, leaks in b8_cases:
        out_b8 = _redact_colab_secrets(blob)
        for lk in leaks:
            assert lk not in out_b8, (lbl, lk, out_b8)
        assert _redact_colab_secrets(out_b8) == out_b8

    # ------------------------------------------------------------------
    # R17-B7: Shared-store unknown-endpoint safety (`restart-kernel` & cleanup
    #         auto-stop refuse rebind risk, while `stop_named_session`, rotated
    #         `rc-*`, ephemeral stores, and post-new capture retry keep working).
    # ------------------------------------------------------------------
    sf_b7 = tmp_path / "r18_b7_shared.json"
    sf_b7.write_text(
        json.dumps({"train": {"endpoint": "ep-user-rebound"}}), encoding="utf-8"
    )
    fake_bin_b7 = tmp_path / "fake_colab_b7"
    fake_bin_b7.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        "log = pathlib.Path(sys.argv[0]).with_suffix('.log')\n"
        "prev = json.loads(log.read_text()) if log.is_file() else []\n"
        "prev.append(sys.argv[1:])\n"
        "log.write_text(json.dumps(prev))\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_bin_b7.chmod(0o755)
    b7_cfg = ColabCliConfig(
        colab_binary=str(fake_bin_b7),
        session_name="train",
        state_file=str(sf_b7),
        keep_alive=False,
        reuse_session=True,
        auto_proxy=False,
    )
    sb_b7 = ColabCliSandbox(b7_cfg, tmp_path / "wd_b7")
    sb_b7._active_session = "train"
    sb_b7._owns_session = True
    # owned_ep is None on shared store -> restart-kernel MUST refuse and invalidate
    b7_calls: list[list[str]] = []
    sb_b7._run_colab = (  # type: ignore[method-assign]
        lambda sub_args, **_kw: (
            b7_calls.append(list(sub_args)),
            subprocess.CompletedProcess(sub_args, 0, "", ""),
        )[1]
    )
    sb_b7._restart_kernel_guarded("train", expected_generation=sb_b7._session_generation)
    assert not any(c and c[0] == "restart-kernel" for c in b7_calls), b7_calls
    assert not any(c and c[0] == "stop" for c in b7_calls), b7_calls
    assert sb_b7._active_session is None

    # Cleanup stop (_stop_session_checked & finalizer) also refuses unverified friendly name
    assert sb_b7._stop_session_checked("train") is False
    assert not any(c and c[0] == "stop" for c in b7_calls), b7_calls

    sb_b7_fin = ColabCliSandbox(b7_cfg, tmp_path / "wd_b7_fin")
    sb_b7_fin._active_session = "train"
    sb_b7_fin._owns_session = True
    _finalize_colab_cli_state(sb_b7_fin._cleanup_state)
    b7_log_fp = fake_bin_b7.with_suffix(".log")
    assert not b7_log_fp.is_file(), b7_log_fp.read_text()

    # Rotated `rc-*` session on shared store with owned_ep=None MUST still be stopped (no VM leak)
    assert sb_b7._stop_session_checked("rc-1234abcd") is True
    assert ["stop", "-s", "rc-1234abcd"] in b7_calls, b7_calls

    # Explicit `stop_named_session(cfg, "train")` with owned_ep=None MUST still work
    assert ColabCliSandbox.stop_named_session(b7_cfg, "train") is True
    logged_cmds = json.loads(b7_log_fp.read_text(encoding="utf-8"))
    assert any("stop" in cmd and "train" in cmd for cmd in logged_cmds), logged_cmds

    # Post-`new` transient capture failure retries and captures endpoint
    sf_b7_retry = tmp_path / "r18_b7_retry.json"
    sf_b7_retry.write_text("{}", encoding="utf-8")
    sb_b7_r = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin_b7),
            session_name="train",
            state_file=str(sf_b7_retry),
            keep_alive=True,
            reuse_session=True,
            auto_proxy=False,
        ),
        tmp_path / "wd_b7_retry",
    )
    sess_calls = {"n": 0}

    def _run_b7_retry(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if sub_args[0] == "sessions":
            sess_calls["n"] += 1
            # 1=attach probe (empty), 2=pre_entries (empty), 3=1st post-new capture (transient fail),
            # 4=2nd post-new capture retry (succeeds with endpoint!)
            if sess_calls["n"] == 3:
                return subprocess.CompletedProcess(sub_args, 1, "", "transient 503")
            if sess_calls["n"] >= 4:
                return subprocess.CompletedProcess(
                    sub_args,
                    0,
                    "[train] m-s-captured-retry | Hardware: A100 | Shape: STANDARD | Variant: GPU\n",
                    "",
                )
            return subprocess.CompletedProcess(sub_args, 0, "", "")
        if sub_args[0] == "new":
            return subprocess.CompletedProcess(sub_args, 0, "[colab] READY", "")
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    sb_b7_r._run_colab = _run_b7_retry  # type: ignore[method-assign]
    assert sb_b7_r._ensure_session() == "train"
    assert sb_b7_r._session_endpoints.get("train") == "m-s-captured-retry"


def test_r19_colab_p0_p1_regressions_and_linear_scaling(tmp_path: Path) -> None:
    """Round 19 regressions for all 3 P0 + 12 P1 Subsystem B items and N-vs-4N scaling gates."""
    import io
    import subprocess
    import time

    from rich import box as rich_box
    from rich.console import Console
    from rich.table import Table

    from researchclaw.config import ColabCliConfig
    from researchclaw.experiment.colab_cli_sandbox import (
        ColabCliSandbox,
        _redact_colab_secrets,
        _resolve_stop_target,
    )

    def _render(obj: object, width: int = 60) -> str:
        buf = io.StringIO()
        Console(
            file=buf,
            width=width,
            force_terminal=False,
            color_system=None,
            no_color=True,
        ).print(obj)
        return buf.getvalue()

    # R18-P0-B2 functional: Rich comma-separated URLs preserve prefix URL and redact wrapped proxy credentials.
    s_b2 = (
        "│ https://safe.example.com/a,https://u2:s3cr3t │\n"
        "│ _pass_999@proxy2.internal:8080/path          │"
    )
    r_b2 = _redact_colab_secrets(s_b2)
    assert "https://safe.example.com/a," in r_b2, r_b2
    assert "s3cr3t" not in r_b2 and "_pass_999" not in r_b2, r_b2
    assert _redact_colab_secrets(r_b2) == r_b2

    # R18-P0-B4: NEVER run unlocked post-bootstrap endpoint capture for non-ephemeral shared friendly names.
    sf_b4 = tmp_path / "r19_b4_sessions.json"
    sf_b4.write_text("{}", encoding="utf-8")
    fake_bin_b4 = tmp_path / "fake_colab_r19_b4"
    fake_bin_b4.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin_b4.chmod(0o755)
    sb_b4 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin_b4),
            session_name="train",
            state_file=str(sf_b4),
            reuse_session=True,
            auto_proxy=False,
        ),
        tmp_path / "wd_r19_b4",
    )
    sb_b4._probe_existing_sessions_stdout = lambda **_kw: ""  # type: ignore[method-assign]
    sb_b4._list_session_entries = lambda **_kw: []  # type: ignore[method-assign]
    sb_b4._run_colab = (  # type: ignore[method-assign]
        lambda sub_args, **_kw: subprocess.CompletedProcess(sub_args, 0, "ok", "")
    )

    def _rebind_during_bootstrap(_sess: str) -> None:
        sf_b4.write_text(json.dumps({"train": {"endpoint": "vm-B"}}), encoding="utf-8")

    sb_b4._run_session_bootstrap_once = _rebind_during_bootstrap  # type: ignore[method-assign]
    cap_calls = {"n": 0}
    orig_cap = ColabCliSandbox._capture_session_endpoint

    def _flaky_cap(sess_name: str, **kw: object) -> str | None:
        cap_calls["n"] += 1
        if cap_calls["n"] <= 2:
            return None
        return orig_cap(sb_b4, sess_name, **kw)  # type: ignore[arg-type]

    sb_b4._capture_session_endpoint = _flaky_cap  # type: ignore[method-assign]
    assert sb_b4._ensure_session() == "train"
    assert cap_calls["n"] == 2
    assert "train" not in sb_b4._session_endpoints
    target, _fb, _allow_fb = _resolve_stop_target(
        "train",
        owned_ep=sb_b4._session_endpoints.get("train"),
        state_file_path=sf_b4,
        is_ephemeral_store=False,
        allow_endpoint_fallback=True,
        refuse_unverified_friendly=True,
    )
    assert target is None

    # R18-P1-B1: Table(padding=(0, 2)) redacts wrapped tails across all 3 detectors.
    for lbl, val, leaks in (
        (
            "basic",
            "Authorization: Basic YWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXo=",
            ("YWJj", "dnd4eXo"),
        ),
        (
            "query",
            "https://example.org/api/v1/sessions?access_token=TOK_PAD2_PART1_PART2_SECRET",
            ("TOK_PAD2", "PART2_SECRET"),
        ),
        (
            "colab_tok",
            "X-Colab-Runtime-Proxy-Token: COLAB_PAD2_PART1_PART2_SECRET_END",
            ("COLAB_PAD2", "SECRET_END"),
        ),
    ):
        t_p2 = Table(padding=(0, 2))
        t_p2.add_column("Field", width=10, overflow="fold")
        t_p2.add_column("Value", width=26, overflow="fold")
        t_p2.add_row("req", val)
        red_p2 = _redact_colab_secrets(_render(t_p2, 60))
        for lk in leaks:
            assert lk not in red_p2, (lbl, lk, red_p2)
        assert _redact_colab_secrets(red_p2) == red_p2

    # R18-P1-B2: Multiline Col-0 labels (2-col and 3-col) do not split logical row or leak wrapped secrets.
    for col0 in ("Header\n(auth)", "HTTP\nheader", "Header\n\nNote"):
        for val, leaks in (
            (
                "Authorization: Bearer ML_B2_SECRET_PART1_PART2_TAIL",
                ("ML_B2_SECRET", "PART2_TAIL"),
            ),
            (
                "Authorization: Basic YWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXo=",
                ("YWJj", "dnd4eXo"),
            ),
            (
                "X-Colab-Runtime-Proxy-Token: ML_COLAB_PART1_PART2_TAIL",
                ("ML_COLAB", "PART2_TAIL"),
            ),
        ):
            t2 = Table()
            t2.add_column("Field", width=12, overflow="fold")
            t2.add_column("Value", width=24, overflow="fold")
            t2.add_row(col0, val)
            red2 = _redact_colab_secrets(_render(t2, 60))
            for lk in leaks:
                assert lk not in red2, (col0, lk, red2)
        t3 = Table()
        t3.add_column("ID", width=4, overflow="fold")
        t3.add_column("Field", width=12, overflow="fold")
        t3.add_column("Value", width=24, overflow="fold")
        t3.add_row("1", col0, "Authorization: Bearer ML3_SECRET_PART1_PART2_TAIL")
        red3 = _redact_colab_secrets(_render(t3, 60))
        assert "ML3_SECRET" not in red3 and "PART2_TAIL" not in red3, (col0, red3)

    # R18-P1-B3: CJK wide-character label in rich.box.ASCII preserves width alignment and redacts Bearer token.
    t_cjk = Table(box=rich_box.ASCII)
    t_cjk.add_column("名称", overflow="fold")
    t_cjk.add_column("值", width=26, overflow="fold")
    t_cjk.add_row("请求", "Authorization: Bearer CJK_SECRET_PART1_PART2_TAIL")
    rendered_cjk = _render(t_cjk, 60)
    for ser_cjk in (
        rendered_cjk,
        json.dumps({"t": rendered_cjk}),
        json.dumps({"t": rendered_cjk}, ensure_ascii=False),
    ):
        rcjk = _redact_colab_secrets(ser_cjk)
        assert "CJK_SECRET" not in rcjk and "PART2_TAIL" not in rcjk, rcjk

    # R18-P1-B4: Cross-field single-quote span clamped in 1x JSON and 2x JSON+repr.
    box_b4 = (
        "│ Authorization: Bearer TOP_B4_SEC │\n"
        "│ RET_B4_TAIL_999                  │"
    )
    for payload_b4 in (
        json.dumps({"a": "note: 'unmatched", "b": box_b4, "c": "say 'ok' done"}),
        json.dumps({"a": "prefix: " + repr(box_b4), "b": "note 'ok' done"}),
        json.dumps(
            json.dumps({"a": "note: 'unmatched", "b": box_b4, "c": "say 'ok' done"})
        ),
        json.dumps(
            {"a": "prefix: " + repr(box_b4), "b": "note 'ok' done"}, ensure_ascii=False
        ),
    ):
        rb4 = _redact_colab_secrets(payload_b4)
        assert "TOP_B4_SEC" not in rb4 and "RET_B4_TAIL_999" not in rb4, rb4

    # R18-P1-B5: ML metrics preserved after Bearer and JSON `"val_loss": 0.42` preserved after Custom.
    rb5a = _redact_colab_secrets(
        "│ Authorization: Bearer │\n│ val_loss=0.1234       │\n│ epoch=5               │"
    )
    assert "val_loss=0.1234" in rb5a and "epoch=5" in rb5a, rb5a
    rb5b = _redact_colab_secrets(
        '│ Authorization: Custom │\n│ "val_loss": 0.42      │'
    )
    assert '"val_loss": 0.42' in rb5b, rb5b

    # R18-P1-B6: Single-`=` Base64 padding does not swallow subsequent ML metrics.
    for s_b6 in (
        "Authorization: Basic YWJjZA= val_loss=0.1234 step=10",
        "│ Authorization: Basic YWJjZA= │\n│ val_loss=0.1234              │\n│ step=10                      │",
        "│ Authorization: Basic YWJjZA= val_loss=0.1234 │",
    ):
        rb6 = _redact_colab_secrets(s_b6)
        assert "YWJjZA=" not in rb6 and "val_loss=0.1234" in rb6, (s_b6, rb6)

    # R18-P1-B7: Numeric ML metric in col 0 (`Value | Field`) preserved after Bearer.
    t_b7 = Table("Value", "Field")
    t_b7.add_row("Authorization: Bearer sample_tok", "auth")
    t_b7.add_row("0.25", "val_loss")
    rb7 = _redact_colab_secrets(_render(t_b7, 80))
    assert "sample_tok" not in rb7 and "0.25" in rb7, rb7

    # R18-P1-B8: Formatted ML metrics (`0.25 ± 0.01`, `1,234`, `+/-`) preserved in Rich tables.
    t_b8 = Table("Field", "Value")
    t_b8.add_row("auth", "Authorization: Bearer sample_tok")
    t_b8.add_row("loss", "0.25 ± 0.01")
    t_b8.add_row("steps", "1,234")
    t_b8.add_row("acc", "85.3% +/- 1.2%")
    rb8 = _redact_colab_secrets(_render(t_b8, 80))
    assert (
        "sample_tok" not in rb8
        and "0.25 ± 0.01" in rb8
        and "1,234" in rb8
        and "85.3% +/- 1.2%" in rb8
    ), rb8

    # R18-P1-B9: Slash-qualified metrics preserved after query URL.
    rb9 = _redact_colab_secrets(
        "https://example.org/api?access_token=SECRET_B9\ntrain/loss:0.25\neval/accuracy: 0.88"
    )
    assert (
        "SECRET_B9" not in rb9
        and "train/loss:0.25" in rb9
        and "eval/accuracy: 0.88" in rb9
    ), rb9

    # R18-P1-B11: Trailing `;` at EOL of non-wrapped Rich row does not wipe next row `foo=bar`.
    rb11 = _redact_colab_secrets(
        "│ Authorization: Bearer secret_tok_123;      │\n"
        "│ foo=bar                                    │"
    )
    assert "secret_tok_123" not in rb11 and "foo=bar" in rb11, rb11

    # R18-P1-B12: Leading comma on next row after Digest does not wipe metric row.
    rb12 = _redact_colab_secrets(
        '│ auth   │ Authorization: Digest username="alice" │\n'
        "│ metric │ , val_loss=0.456                       │"
    )
    assert "alice" not in rb12 and ", val_loss=0.456" in rb12, rb12

    # N-vs-4N linear scaling gates for all newly discovered quadratic shapes in Subsystem B.
    def _min_ms_b(fn: object, n: int) -> float:
        def _once() -> float:
            t0 = time.perf_counter()
            fn(n)  # type: ignore[operator]
            return (time.perf_counter() - t0) * 1000.0

        return min(_once() for _ in range(3))

    r19_b_scaling = [
        (
            "R18-P0-B1_backslash_run",
            500,
            2000,
            lambda n: _redact_colab_secrets(
                json.dumps({"log": "https://e.invalid/?q=1\nkey=value\n" + "\\" * n + "d+"})
            ),
        ),
        (
            "R18-P0-B2_comma_urls_q",
            500,
            2000,
            lambda n: _redact_colab_secrets(
                ",".join(["https://x.io/a"] * n) + "\nfoo?bar=1"
            ),
        ),
        (
            "R18-P0-B2_nested_query_urls",
            200,
            800,
            lambda n: _redact_colab_secrets(
                "https://a.com/?" + "&".join(["u=https://b.com/p"] * n) + "\n"
            ),
        ),
        (
            "R18-P0-B2_nested_query_q_urls",
            200,
            800,
            lambda n: _redact_colab_secrets(
                "https://a.com/?" + "&".join(["u=https://b.com/?k=1"] * n) + "\n"
            ),
        ),
        (
            "R18-P0-B2_rich_comma_urls",
            100,
            400,
            lambda n: _redact_colab_secrets(
                "│ " + ",".join(["https://x.io/@me"] * n) + " │\n"
            ),
        ),
        (
            "R18-P0-B2_digest_quoted_params",
            100,
            400,
            lambda n: _redact_colab_secrets(
                "│ Authorization: Digest "
                + ", ".join(f'k{i}="v{i}"' for i in range(n))
                + " │\n│ x │"
            ),
        ),
        (
            "R18-P0-B2_unknown_scheme_suffix",
            200,
            800,
            lambda n: _redact_colab_secrets(
                "│ Authorization: Custom "
                + " ".join(f"w{i}" for i in range(n))
                + " │\n│ x │"
            ),
        ),
        (
            "R18-P1-B0_wide_table_c1600",
            400,
            1600,
            lambda n: _redact_colab_secrets(
                ("│ " + " │ ".join(["x"] * n) + " │\n") * 3
            ),
        ),
        (
            "R19_nested_query_pre_query_slash",
            200,
            800,
            lambda n: _redact_colab_secrets(
                "https://a.com/?u=" + "https://b.com/p/" * n + "\n"
            ),
        ),
        (
            "R19_nested_query_key_qmark",
            200,
            800,
            lambda n: _redact_colab_secrets(
                "https://a.com/?u=" + "https://b.com/p?" * n + "k=1\n"
            ),
        ),
        (
            "R19_nested_query_authority_colon",
            200,
            800,
            lambda n: _redact_colab_secrets(
                "https://a.com/?u=" + "https://b.com:" * n + "\n"
            ),
        ),
        (
            "R19_nested_query_wrapped_scheme",
            200,
            800,
            lambda n: _redact_colab_secrets(
                "https://a.com/?u=" + "https://b.com/p/http:\n//" * n + "\n"
            ),
        ),
        (
            "R19_pass2_relative_q_repeated",
            200,
            800,
            lambda n: _redact_colab_secrets(("/a?" * n) + "\n"),
        ),
        (
            "R19_rich_detector_b_relative_q_repeated",
            200,
            800,
            lambda n: _redact_colab_secrets("│ " + ("/a?" * n) + " │\n│ x │\n"),
        ),
    ]
    for lbl, n1, n2, fn in r19_b_scaling:
        t1 = _min_ms_b(fn, n1)
        t4 = _min_ms_b(fn, n2)
        assert t4 / max(t1, 0.5) < 6.0 and t4 < 100.0, (
            f"{lbl} scaling gate failed: n={n1} ({t1:.2f}ms) vs n={n2} ({t4:.2f}ms)"
        )

    # Round 19 review regressions:
    # 1. RFC numeric auth params (Digest nc=, OAuth oauth_timestamp=, Hawk ts=, Signature created=)
    #    never halt Rich-table redaction before secrets, while ML scalar metrics stay preserved.
    for hdr_lbl, hdr_box, secret_tok in (
        (
            "digest_after_nc",
            '│ Authorization: Digest username="alice", nc=00000001, │\n'
            '│ response="SECRET_DIGEST_999"                         │',
            "SECRET_DIGEST_999",
        ),
        (
            "digest_before_nc",
            '│ Authorization: Digest username="alice", │\n'
            '│ nc=00000001, response="SECRET_DIGEST_999" │',
            "SECRET_DIGEST_999",
        ),
        (
            "oauth_ts",
            "│ Authorization: OAuth oauth_timestamp=1700000000, │\n"
            '│ oauth_signature="SECRET_OAUTH_999"               │',
            "SECRET_OAUTH_999",
        ),
        (
            "hawk_after_ts",
            '│ Authorization: Hawk id="u1", ts=1700000000, │\n'
            '│ mac="SECRET_HAWK_999"                       │',
            "SECRET_HAWK_999",
        ),
        (
            "hawk_before_ts",
            '│ Authorization: Hawk id="u1", │\n'
            '│ ts=1700000000, mac="SECRET_HAWK_999" │',
            "SECRET_HAWK_999",
        ),
        (
            "signature_created",
            '│ Authorization: Signature keyId="k1", created=1700000000, │\n'
            '│ signature="SECRET_SIG_999"                               │',
            "SECRET_SIG_999",
        ),
    ):
        red_hdr = _redact_colab_secrets(hdr_box)
        assert secret_tok not in red_hdr, (hdr_lbl, red_hdr)
        assert _redact_colab_secrets(red_hdr) == red_hdr

    # 2. _rich_display_width handles out-of-range \U99999999 without ValueError and mixed CJK+\uXXXX.
    from researchclaw.experiment.colab_cli_sandbox import _rich_display_width

    assert _rich_display_width("\\U99999999", escape_level=1) == len("\\U99999999")
    assert _rich_display_width("请求\\u6d4b", escape_level=1) == 6
    assert _rich_display_width("\\\\u6d4b", escape_level=1) == 7
    assert "c" in _redact_colab_secrets('{"box": "│ a │ \\U99999999 │\\n│ b │ c │"}')
    red_mix_cjk = _redact_colab_secrets(
        '{"box": "| 请求\\u6d4b | Authorization: Bearer tok_mix_12345678 |\\n'
        '|        | 90abcdef_secret_tail                   |"}'
    )
    assert "tok_mix" not in red_mix_cjk and "90abcdef" not in red_mix_cjk, red_mix_cjk

    # 3. Asymmetric padding (0, 3, 0, 1) and right-justified padding (0, 2) redact all 3 detectors
    #    without corrupting adjacent headers or status/metric rows.
    for pad_spec, just_spec in (
        ((0, 3, 0, 1), "left"),
        ((0, 2), "right"),
        ((0, 2), "center"),
    ):
        t_pj = Table(padding=pad_spec, box=rich_box.SQUARE)
        t_pj.add_column("Field", justify=just_spec)
        t_pj.add_column("Value", justify=just_spec, max_width=24, overflow="fold")
        t_pj.add_row(
            "Auth", "Authorization: Basic dXNlcjpzZWNyZXRfdG9rZW5fMTIzNDU2Nzg5MA=="
        )
        t_pj.add_row(
            "URL", "https://api.example.com/v1?access_token=tok_secret_abcdef0123456789"
        )
        t_pj.add_row(
            "Colab", "X-Colab-Runtime-Proxy-Token: crp_secret_0123456789abcdef"
        )
        t_pj.add_row("Status", "healthy")
        t_pj.add_row("Loss", "val_loss=0.1234")
        red_pj = _redact_colab_secrets(_render(t_pj, 55))
        for lk in ("MTIzNDU2Nzg5MA", "0123456789", "abcdef"):
            assert lk not in red_pj, (pad_spec, just_spec, lk, red_pj)
        for keep in ("healthy", "val_loss=0.1234", "X-Colab-Runtime-Proxy-To"):
            assert keep in red_pj, (pad_spec, just_spec, keep, red_pj)

    # 4. Borderless Rich tables preserve plain status cells (`ok`, `healthy`) after widest secret row.
    for b_tbl, sec_s, keep_s in (
        (
            "│ field  │ value                     │\n"
            "│ header │ Authorization: Bearer     │\n"
            "│        │ tok_secret_very_long_1234 │\n"
            "│ status │ ok                        │",
            "tok_secret",
            "ok",
        ),
        (
            "│ field  │ value                              │\n"
            "│ auth   │ Authorization: Bearer tok_12345678 │\n"
            "│ status │ healthy                            │",
            "tok_12345678",
            "healthy",
        ),
        (
            "│ field  │ value                                      │\n"
            "│ url    │ https://example.com/?access_token=sec_9999 │\n"
            "│ status │ ok                                         │",
            "sec_9999",
            "ok",
        ),
    ):
        red_bt = _redact_colab_secrets(b_tbl)
        assert sec_s not in red_bt and keep_s in red_bt, red_bt

    # 5. Odd stray `"` on log prefix still clamps cross-field single-quote span in JSON Rich boxes.
    s_stray_b4 = 'log "warn: ' + json.dumps(
        {"a": "note: 'unmatched", "b": box_b4, "c": "say 'ok' done"}
    )
    red_stray_b4 = _redact_colab_secrets(s_stray_b4)
    assert "TOP_B4_SEC" not in red_stray_b4 and "RET_B4_TAIL_999" not in red_stray_b4, (
        red_stray_b4
    )

    # 6. Nested relative query URL secret still redacts after linear Pass 2 bounding.
    red_rel_nested = _redact_colab_secrets(
        "/proxy?next=/auth?access_token=REL_SECRET_999&foo=1\n"
    )
    assert "REL_SECRET_999" not in red_rel_nested and "foo=1" in red_rel_nested, (
        red_rel_nested
    )


def test_r20_colab_rebind_safety_rich_redaction_and_scaling_gates(
    tmp_path: Path,
) -> None:
    """Round 20 remediation regressions (R19-P0-B1, R19-P1-B1..B13) and N-vs-4N scaling gates."""
    import io
    import subprocess
    import time
    from typing import Any

    from rich import box as rich_box
    from rich.console import Console
    from rich.table import Table

    from researchclaw.config import ColabCliConfig
    from researchclaw.experiment.colab_cli_sandbox import (
        ColabCliSandbox,
        _SessionLostDuringBootstrapError,
        _URLLIB3_FAILED_PARSE_URL_RE,
        _URLLIB3_INVALID_HOST_CHAR_RE,
        _URLLIB3_INVALID_HOST_PORT_RE,
        _URLLIB3_INVALID_IDNA_LABEL_RE,
        _URLLIB3_INVALID_LABEL_RE,
        _UNASSIGN_EP_MASK_RE,
        _find_quoted_interior,
        _pick_urllib3_quote,
        _redact_colab_secrets,
        _replace_unassign_ep_match,
        _replace_urllib3_failed_parse_url,
        _stop_session_for_state,
    )

    def _render(obj: object, width: int = 60) -> str:
        buf = io.StringIO()
        Console(
            file=buf, width=width, force_terminal=False, color_system=None
        ).print(obj)
        return buf.getvalue()

    def _box(*lines: str) -> str:
        w = max(len(ln) for ln in lines)
        return "\n".join(f"│ {ln:<{w}} │" for ln in lines)

    # R19-P0-B1: Generated/rotated alias on shared non-ephemeral store with failed in-lock captures
    # never runs unlocked post-bootstrap capture and refuses to auto-stop rebound endpoint on close() & finalizer.
    fake_bin = tmp_path / "fake_colab_r20"
    fake_bin.write_text(
        f"#!{sys.executable}\nimport sys\nprint('ok')\nsys.exit(0)\n",
        encoding="utf-8",
    )
    fake_bin.chmod(0o755)
    shared_sf = tmp_path / "r20_p0_b1_shared.json"
    shared_sf.write_text("{}", encoding="utf-8")
    cfg_b1 = ColabCliConfig(
        colab_binary=str(fake_bin),
        state_file=str(shared_sf),
        session_name="",
        keep_alive=False,
        auto_proxy=False,
    )
    sb_b1 = ColabCliSandbox(cfg_b1, tmp_path / "wd_r20_b1")
    sb_b1._fresh_session_name = lambda **_kw: "rc-12345678"  # type: ignore[method-assign]
    stop_targets_b1: list[str] = []

    def _run_b1(sub_args: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if sub_args and sub_args[0] == "stop":
            stop_targets_b1.append(sub_args[2])
            return subprocess.CompletedProcess(sub_args, 0, "stopped\n", "")
        if sub_args and sub_args[0] == "sessions":
            return subprocess.CompletedProcess(
                sub_args, 0, "[colab] No active sessions found on server.\n", ""
            )
        return subprocess.CompletedProcess(sub_args, 0, "ok\n", "")

    sb_b1._run_colab = _run_b1  # type: ignore[method-assign]
    cap_count_b1 = {"n": 0}

    def _flaky_cap_b1(sess: str, **_kw: Any) -> str | None:
        cap_count_b1["n"] += 1
        if cap_count_b1["n"] == 2:
            shared_sf.write_text(
                json.dumps({"rc-12345678": {"endpoint": "other-ep"}}),
                encoding="utf-8",
            )
        return None

    sb_b1._capture_session_endpoint = _flaky_cap_b1  # type: ignore[method-assign]
    try:
        assert sb_b1._ensure_session() == "rc-12345678"
        assert cap_count_b1["n"] == 2
        assert "rc-12345678" not in sb_b1._session_endpoints
        sb_b1.close()
        assert stop_targets_b1 == []
        assert _stop_session_for_state(sb_b1._cleanup_state, "rc-12345678") is False
    finally:
        sb_b1._finalizer.detach()

    # R19-P1-B12: Pre-bootstrap state-file rebind detection raises _SessionLostDuringBootstrapError
    # without executing setup_script on other-ep and stops own-ep directly.
    shared_sf_b12 = tmp_path / "r20_b12_shared.json"
    shared_sf_b12.write_text("{}", encoding="utf-8")
    cfg_b12 = ColabCliConfig(
        colab_binary=str(fake_bin),
        state_file=str(shared_sf_b12),
        session_name="trial",
        setup_script="echo hi",
        keep_alive=False,
        auto_proxy=False,
    )
    sb_b12 = ColabCliSandbox(cfg_b12, tmp_path / "wd_r20_b12")
    exec_calls_b12: list[list[str]] = []
    stop_calls_b12: list[str] = []

    def _run_b12(sub_args: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if sub_args and sub_args[0] == "new":
            shared_sf_b12.write_text(
                json.dumps({"trial": {"endpoint": "own-ep"}}), encoding="utf-8"
            )
            return subprocess.CompletedProcess(sub_args, 0, "ok\n", "")
        if sub_args and sub_args[0] == "exec":
            exec_calls_b12.append(list(sub_args))
            return subprocess.CompletedProcess(sub_args, 0, "__RC_SETUP_EXIT__:0\n", "")
        if sub_args and sub_args[0] == "stop":
            stop_calls_b12.append(sub_args[2])
            return subprocess.CompletedProcess(sub_args, 0, "stopped\n", "")
        if sub_args and sub_args[0] == "sessions":
            return subprocess.CompletedProcess(
                sub_args, 0, "[colab] No active sessions found on server.\n", ""
            )
        return subprocess.CompletedProcess(sub_args, 0, "ok\n", "")

    sb_b12._run_colab = _run_b12  # type: ignore[method-assign]
    orig_cap_b12 = sb_b12._capture_session_endpoint

    def _rebind_after_cap(sess: str, **kw: Any) -> str | None:
        ep = orig_cap_b12(sess, **kw)
        if ep == "own-ep":
            shared_sf_b12.write_text(
                json.dumps({"trial": {"endpoint": "other-ep"}}), encoding="utf-8"
            )
        return ep

    sb_b12._capture_session_endpoint = _rebind_after_cap  # type: ignore[method-assign]
    try:
        with pytest.raises(_SessionLostDuringBootstrapError):
            sb_b12._ensure_session()
        assert exec_calls_b12 == []
        assert stop_calls_b12 == ["own-ep"]
    finally:
        sb_b12._finalizer.detach()

    # R19-P1-B1: Nested relative URL before later outer secret span is not skipped (Pass 2 & Rich Detector B).
    rb1_plain = _redact_colab_secrets("/go?next=/in?to\nken=DEMO&token=x")
    assert "DEMO" not in rb1_plain and "token=x" not in rb1_plain, rb1_plain
    for bx in (rich_box.ASCII, rich_box.DOUBLE):
        t_b1 = Table(box=bx)
        t_b1.add_column("U", width=15, overflow="fold")
        t_b1.add_row("/go?next=/in?token=DEMO&token=x")
        rb1_tbl = _redact_colab_secrets(_render(t_b1, 40))
        assert "DEMO" not in rb1_tbl, (bx, rb1_tbl)

    # R19-P1-B2: Non-HTTP `s3://` does not prematurely abort nested URL scan; `#fragment` preserves `&`.
    for inp_b2, leaks_b2 in (
        ("https://a?next=https://b/s3://x?to\nken=DEMO", ("DEMO",)),
        (
            "https://outer.com/?next=https://inner.com/proxy/s3://bucket/obj?access_token=SEC_S3_PART1\nPART2_LEAK\n",
            ("SEC_S3_PART1", "PART2_LEAK"),
        ),
        ("https://a/#next=https://b?x=z&to\nken=DEMO", ("DEMO",)),
    ):
        rb2 = _redact_colab_secrets(inp_b2)
        for lk in leaks_b2:
            assert lk not in rb2, (inp_b2, rb2)

    # R19-P1-B3: Rich Detector B scans nested absolute URLs (including split schemes across rows).
    for bx in (rich_box.ASCII, rich_box.SQUARE, rich_box.HEAVY, rich_box.DOUBLE):
        t_b3 = Table(box=bx)
        t_b3.add_column("U", width=22, overflow="fold")
        t_b3.add_row(
            "https://a.com/?next=https://b.com/p?token=SEC_NEST_PART1_PART2_TAIL"
        )
        rb3 = _redact_colab_secrets(_render(t_b3, 40))
        assert "SEC_NEST" not in rb3 and "PART2_TAIL" not in rb3, (bx, rb3)
    rb3_split = _redact_colab_secrets(
        "| https://a |\n| ?next=htt |\n| ps://b?to |\n| ken=DEMO  |"
    )
    assert "DEMO" not in rb3_split, rb3_split

    # R19-P1-B4: Pure numeric first value line after `Authorization: Bearer` with nonempty peer col is redacted.
    rb4 = _redact_colab_secrets(
        "| Authorization: Bearer | request |\n| 1234567890123456      | headers |"
    )
    assert "1234567890123456" not in rb4, rb4

    # R19-P1-B5: Display width of CJK on right-justified col 0 + trailing `:` join in open-header tail.
    t_b5 = Table()
    t_b5.add_column("k", justify="right", width=6, overflow="fold")
    t_b5.add_column("v", width=16, overflow="fold")
    t_b5.add_row("abcde\naa\n中文", "Authorization: Bearer DEMO123456789")
    rb5a = _redact_colab_secrets(_render(t_b5, 40))
    assert "DEMO123456789" not in rb5a, rb5a
    rb5b = _redact_colab_secrets(
        "│ abcde  │ Authorization:  │\n"
        "│    aa  │ Bearer          │\n"
        "│  中文  │ DEMO123456789   │"
    )
    assert "DEMO123456789" not in rb5b, rb5b

    # R19-P1-B6: Standalone `,` continuation line in Digest header validates next parameter line.
    rb6 = _redact_colab_secrets(
        _box(
            "Authorization: Digest nc=00000001",
            ",",
            'response="0123456789abcdef0123456789abcdef"',
        )
    )
    assert "0123456789abcdef" not in rb6, rb6

    # R19-P1-B7: Mid-key wrapped `oauth_time\nstamp=123` joins prior identifier fragment before metric check.
    rb7 = _redact_colab_secrets(
        _box(
            'Authorization: OAuth oauth_consumer_key="a", oauth_time',
            'stamp=123,oauth_signature="DEMO"',
        )
    )
    assert "DEMO" not in rb7, rb7

    # R19-P1-B8: Centered/non-uniform rows preserve `0.9437` and leading-dot `val_accuracy=.95` preserved.
    for inp_b8 in (
        "│ auth  │ /abc?token=DEMO  │\n│ score │   0.9437 (n=5)   │",
        "│ auth  │  /abc?token=DEMO  │\n│ score │   0.9437 (n=5)    │",
    ):
        rb8 = _redact_colab_secrets(inp_b8)
        assert "DEMO" not in rb8 and "0.9437" in rb8, (inp_b8, rb8)
    rb8_dot = _redact_colab_secrets(
        _box("Authorization: Bearer DEMO,", "val_accuracy=.95")
    )
    assert "DEMO" not in rb8_dot and "val_accuracy=.95" in rb8_dot, rb8_dot

    # R19-P1-B9: U+00AD width=1, UTF-16 surrogate pairs, and 1x/2x JSON escapes (`\\`, `\"`) preserve ASCII alignment.
    for lbl_b9, inp_b9 in (
        ("u00ad", "| \u00ad | Authorization: Bearer |\n|   | DEMO                  |"),
        (
            "mathA_1x",
            json.dumps("| 𝒜 | Authorization: Bearer |\n|   | DEMO                  |"),
        ),
        (
            "mathA_2x",
            json.dumps(
                json.dumps(
                    "| 𝒜 | Authorization: Bearer |\n|   | DEMO                  |"
                )
            ),
        ),
        (
            "bs_1x",
            json.dumps(
                "| a\\b | Authorization: Bearer |\n|     | DEMO                  |"
            ),
        ),
        (
            "bs_2x",
            json.dumps(
                json.dumps(
                    "| a\\b | Authorization: Bearer |\n|     | DEMO                  |"
                )
            ),
        ),
        (
            "dq_1x",
            json.dumps(
                '| "x" | Authorization: Bearer |\n|     | DEMO                  |'
            ),
        ),
        (
            "dq_2x",
            json.dumps(
                json.dumps(
                    '| "x" | Authorization: Bearer |\n|     | DEMO                  |'
                )
            ),
        ),
    ):
        rb9 = _redact_colab_secrets(inp_b9)
        assert "DEMO" not in rb9, (lbl_b9, rb9)

    # R19-P1-B10: Balanced non-JSON `"` outside + inside repr() does not clamp open_sq_limit.
    rb10 = _redact_colab_secrets(
        'log said " msg=' + repr('│ abc" │ X-Goog-Colab-Token: │\n│  │ DEMO │')
    )
    assert "DEMO" not in rb10, rb10

    # R19-P1-B13: Multiline quoted JSON key `"val_lo\nss": 0.42` after unknown scheme resolves closing line end.
    rb13 = _redact_colab_secrets(
        '│ Authorization: Custom "val_lo │\n│ ss": 0.42                     │'
    )
    assert "val_lo" in rb13 and 'ss": 0.42' in rb13, rb13

    # Round 20 deep audit hardening:
    # (1) P0-B1 corrupted shared JSON fails closed on auto-stop.
    sf_corrupt = tmp_path / "r20_corrupt_shared.json"
    sf_corrupt.write_text("{corrupt", encoding="utf-8")
    sb_corrupt = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            state_file=str(sf_corrupt),
            session_name="",
            keep_alive=False,
            auto_proxy=False,
        ),
        tmp_path / "wd_r20_corrupt",
    )
    corrupt_calls: list[list[str]] = []
    sb_corrupt._run_colab = (  # type: ignore[method-assign]
        lambda args, **_kw: (
            corrupt_calls.append(list(args)),
            subprocess.CompletedProcess(args, 0, "", ""),
        )[1]
    )
    assert sb_corrupt._stop_session_checked("rc-12345678") is False
    assert not corrupt_calls, corrupt_calls

    # (2) B12 mid-bootstrap rebind (between packages and setup_script) and attached-session rebind
    #     immediately after `sessions` probe both block bootstrap execution on `other-ep`.
    sf_b12_mid = tmp_path / "r20_b12_mid.json"
    sf_b12_mid.write_text(json.dumps({"trial": {"endpoint": "own-ep"}}), encoding="utf-8")
    sb_b12_mid = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            state_file=str(sf_b12_mid),
            session_name="trial",
            keep_alive=True,
            reuse_session=True,
            auto_proxy=False,
            packages=("pytest",),
            setup_script="echo hi",
        ),
        tmp_path / "wd_r20_b12_mid",
    )
    mid_execs: list[list[str]] = []

    def _run_b12_mid(args: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if args[0] == "sessions":
            return subprocess.CompletedProcess(
                args, 0, "[trial] own-ep | Hardware: A100 | Shape: STANDARD | Variant: GPU\n", ""
            )
        if args[0] == "exec":
            mid_execs.append(list(args))
            if len(mid_execs) == 1:
                sf_b12_mid.write_text(
                    json.dumps({"trial": {"endpoint": "other-ep"}}), encoding="utf-8"
                )
                return subprocess.CompletedProcess(args, 0, "__RC_PKG_EXIT__:0\n", "")
            return subprocess.CompletedProcess(args, 0, "__RC_SETUP_EXIT__:0\n", "")
        if args[0] == "new":
            return subprocess.CompletedProcess(args, 1, "", "stop test")
        return subprocess.CompletedProcess(args, 0, "", "")

    sb_b12_mid._run_colab = _run_b12_mid  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        sb_b12_mid._ensure_session()
    assert len(mid_execs) == 1, mid_execs

    sf_b12_att = tmp_path / "r20_b12_att.json"
    sf_b12_att.write_text(json.dumps({"trial": {"endpoint": "own-ep"}}), encoding="utf-8")
    sb_b12_att = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            state_file=str(sf_b12_att),
            session_name="trial",
            keep_alive=True,
            reuse_session=True,
            auto_proxy=False,
            setup_script="echo hi",
        ),
        tmp_path / "wd_r20_b12_att",
    )
    att_execs: list[list[str]] = []

    def _run_b12_att(args: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if args[0] == "sessions":
            res = subprocess.CompletedProcess(
                args, 0, "[trial] own-ep | Hardware: A100 | Shape: STANDARD | Variant: GPU\n", ""
            )
            sf_b12_att.write_text(
                json.dumps({"trial": {"endpoint": "other-ep"}}), encoding="utf-8"
            )
            return res
        if args[0] == "exec":
            att_execs.append(list(args))
            return subprocess.CompletedProcess(args, 0, "__RC_SETUP_EXIT__:0\n", "")
        if args[0] == "new":
            return subprocess.CompletedProcess(args, 1, "", "stop test")
        return subprocess.CompletedProcess(args, 0, "", "")

    sb_b12_att._run_colab = _run_b12_att  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        sb_b12_att._ensure_session()
    assert len(att_execs) == 0, att_execs

    # (3) B7 3-line wrapped OAuth timestamp in narrow Rich Table.
    for w_oauth in (10, 12, 14):
        t_oa = Table(box=rich_box.SQUARE)
        t_oa.add_column("v", max_width=w_oauth, overflow="fold")
        t_oa.add_row(
            'Authorization: OAuth oauth_consumer_key="a", oauth_timestamp=123, oauth_signature="DEMO_OAUTH_999"'
        )
        r_oa = _redact_colab_secrets(_render(t_oa, width=w_oauth + 6))
        assert "DEMO" not in r_oa and "OAUTH_999" not in r_oa, (w_oauth, r_oa)

    # (4) B8 hybrid centered padding=(0,2) table with empty peer row & left-justified padding=(0,2) table.
    for lbl_b8e, tbl_b8e in (
        (
            "hybrid_centered",
            "│ key   │  wrap_col_line_1  │\n"
            "│       │    wrap_line_2    │\n"
            "│ auth  │  /abc?token=DEMO  │\n"
            "│ score │   0.9437 (n=5)    │",
        ),
        (
            "left_pad2",
            "│  auth   │  /abc?token=DEMO  │\n│  score  │  0.9437 (n=5)     │",
        ),
    ):
        rb8e = _redact_colab_secrets(tbl_b8e)
        assert "DEMO" not in rb8e and "0.9437" in rb8e, (lbl_b8e, rb8e)

    # (5) B9 repr() `\xad` (U+00AD) and `\xa0` (NBSP) display-width alignment.
    for lbl_b9r, inp_b9r in (
        ("repr_xad", repr("| \u00ad | Authorization: Bearer |\n|   | DEMO                  |")),
        ("repr_xa0", repr("| \xa0 | Authorization: Bearer |\n|   | DEMO                  |")),
    ):
        rb9r = _redact_colab_secrets(inp_b9r)
        assert "DEMO" not in rb9r, (lbl_b9r, rb9r)

    # (6) B10 non-JSON colon/BOL double-quote with comma/colon inside single-quoted repr().
    for lbl_b10e, inp_b10e in (
        ("log_colon_comma", 'log: " msg=' + repr('│ abc",x │ X-Goog-Colab-Token: │\n│  │ DEMO │')),
        ("bol_dq_comma", '" msg=' + repr('│ abc",x │ X-Goog-Colab-Token: │\n│  │ DEMO │')),
        ("log_colon_colon", 'log: " msg=' + repr('│ abc":1 │ X-Goog-Colab-Token: │\n│  │ DEMO │')),
    ):
        rb10e = _redact_colab_secrets(inp_b10e)
        assert "DEMO" not in rb10e, (lbl_b10e, rb10e)

    # R19-P1-B11 + R19-P1-B3 N-vs-4N linear scaling gates.
    def _min_ms_b(fn: Any, n: int) -> float:
        def _once() -> float:
            t0 = time.perf_counter()
            fn(n)
            return (time.perf_counter() - t0) * 1000.0

        return min(_once() for _ in range(3))

    for lbl_s, n1, n2, fn_s in (
        (
            "R19-P1-B11_detC_C1",
            500,
            2000,
            lambda n: _redact_colab_secrets(
                "│ " + " ".join(["\"d\" Authorization: 'x'"] * n) + " │\nend"
            ),
        ),
        (
            "R19-P1-B11_detC_C2",
            500,
            2000,
            lambda n: _redact_colab_secrets(
                "│ " + " ".join(["\"d\" Authorization: Digest k='x'"] * n) + " │\nend"
            ),
        ),
        (
            "R19-P1-B11_detD_port_cast",
            500,
            2000,
            lambda n: _redact_colab_secrets(
                "│ "
                + " ".join(["\"d\" Port could not be cast to integer value as 'x'"] * n)
                + " │\nend"
            ),
        ),
        (
            "R19-P1-B11_detD_invalid_hdr",
            500,
            2000,
            lambda n: _redact_colab_secrets(
                "│ "
                + " ".join(
                    [
                        "\"d\" Invalid leading whitespace, reserved character(s), or return character(s) in header value: 'x'"
                    ]
                    * n
                )
                + " │\nend"
            ),
        ),
        (
            "R19-P1-B11_detD_failed_parse",
            500,
            2000,
            lambda n: _redact_colab_secrets(
                "│ " + " ".join(["\"d\" Failed to parse: 'x'"] * n) + " │\nend"
            ),
        ),
        (
            "R19-P1-B11_sq_closing_dq_limit",
            1000,
            4000,
            lambda n: _redact_colab_secrets(
                ":" + " " * n + '"' + " k='x'" * n + ' ","' + r"│ x │\n│ y │"
            ),
        ),
        (
            "R19-P1-B11_pass1_insort",
            1000,
            4000,
            lambda n: _redact_colab_secrets(
                "https://a?go=https://b?token=x"
                + "&go=https://b?token=x" * (n - 1)
                + "&token=y" * n
                + "\n end"
            ),
        ),
        (
            "R19-P1-B3_rich_detB_nested",
            500,
            2000,
            lambda n: _redact_colab_secrets(
                "│ "
                + "https://a?go=https://b?token=x"
                + "&go=https://b?token=x" * (n - 1)
                + "&token=y" * n
                + " │\n│ end │"
            ),
        ),
    ):
        t1 = _min_ms_b(fn_s, n1)
        t4 = _min_ms_b(fn_s, n2)
        assert t4 / max(t1, 0.5) < 6.0 and t4 < 300.0, (
            f"{lbl_s} scaling gate failed: n={n1} ({t1:.2f}ms) vs n={n2} ({t4:.2f}ms)"
        )

    # Incremental single-quote parity correctness (`q_char == '"'` + `need_repl_delim=True`):
    # odd/even `'` parity, escaped `\'` vs unescaped `\\'`, newline reset, mixed `'`/`"` matches,
    # and legacy 5-slot `quote_parity_state` auto-extension all match stateless `_find_quoted_interior`.
    sq_parity_sample = (
        "Port could not be cast to integer value as \"a\" "
        "'odd Port could not be cast to integer value as \"b\" "
        "\\'still_odd Port could not be cast to integer value as \"c\" "
        "\\\\'now_even Port could not be cast to integer value as \"d\" "
        "Port could not be cast to integer value as 'e'\n"
        "Port could not be cast to integer value as \"f\" "
        "'odd2 Port could not be cast to integer value as \"g\""
    )
    red_sq_parity = _redact_colab_secrets(sq_parity_sample)
    assert red_sq_parity == (
        "Port could not be cast to integer value as '[REDACTED]' "
        "'odd Port could not be cast to integer value as \"[REDACTED]\" "
        "\\'still_odd Port could not be cast to integer value as \"[REDACTED]\" "
        "\\\\'now_even Port could not be cast to integer value as '[REDACTED]' "
        "Port could not be cast to integer value as '[REDACTED]'\n"
        "Port could not be cast to integer value as '[REDACTED]' "
        "'odd2 Port could not be cast to integer value as \"[REDACTED]\""
    ), red_sq_parity
    st_legacy = [-1, 0, 0, 0, -2]
    st_full = [-1, 0, 0, 0, -2, -1, 0, 0]
    probe_idx = 0
    while True:
        qi_pos = sq_parity_sample.find("value as ", probe_idx)
        if qi_pos == -1:
            break
        q_off = qi_pos + len("value as ")
        ref_qi = _find_quoted_interior(
            sq_parity_sample, q_off, escape_level=0, need_repl_delim=True
        )
        got_legacy = _find_quoted_interior(
            sq_parity_sample,
            q_off,
            escape_level=0,
            need_repl_delim=True,
            quote_parity_state=st_legacy,
        )
        got_full = _find_quoted_interior(
            sq_parity_sample,
            q_off,
            escape_level=0,
            need_repl_delim=True,
            quote_parity_state=st_full,
        )
        assert got_legacy == ref_qi and got_full == ref_qi, (q_off, got_legacy, got_full, ref_qi)
        probe_idx = q_off + 1

    # Double-quoted `Port could not be cast... "x"` and `Invalid leading whitespace... "x"`
    # N=500 vs N=2000 (< 5.5x) scaling gates for both non-Rich and Rich single-line inputs
    # (plus single-quote-bearing and mixed `'`/`"` variants to guard incremental `'` parity).
    pat_pc_dq = 'Port could not be cast to integer value as "x"'
    pat_ih_dq = (
        "Invalid leading whitespace, reserved character(s), or return character(s) "
        'in header value: "x"'
    )
    for lbl_dq, fn_dq in (
        (
            "dq_nonrich_port_cast",
            lambda n: _redact_colab_secrets(" ".join([pat_pc_dq] * n) + "\n"),
        ),
        (
            "dq_rich_port_cast",
            lambda n: _redact_colab_secrets(
                "│ " + " ".join([pat_pc_dq] * n) + " │\nend"
            ),
        ),
        (
            "dq_nonrich_invalid_hdr",
            lambda n: _redact_colab_secrets(" ".join([pat_ih_dq] * n) + "\n"),
        ),
        (
            "dq_rich_invalid_hdr",
            lambda n: _redact_colab_secrets(
                "│ " + " ".join([pat_ih_dq] * n) + " │\nend"
            ),
        ),
        (
            "dq_nonrich_port_cast_with_sq",
            lambda n: _redact_colab_secrets(
                " ".join([f"'s' {pat_pc_dq}"] * n) + "\n"
            ),
        ),
        (
            "dq_nonrich_port_cast_mixed_quotes",
            lambda n: _redact_colab_secrets(
                " ".join(
                    [f"{pat_pc_dq} Port could not be cast to integer value as 'y'"] * n
                )
                + "\n"
            ),
        ),
    ):
        t1_dq = _min_ms_b(fn_dq, 500)
        t4_dq = _min_ms_b(fn_dq, 2000)
        assert t4_dq / max(t1_dq, 0.5) < 5.5 and t4_dq < 300.0, (
            f"{lbl_dq} scaling gate failed: n=500 ({t1_dq:.2f}ms) vs n=2000 ({t4_dq:.2f}ms)"
        )

    # Iterative `_redact_urllib3_failed_parse_urls` / `_replace_urllib3_failed_parse_url`
    # equivalence & regression checks: single/multi-occurrence escaped `\n`, quoted/unquoted,
    # raw/CRLF multi-line isolation, 1x/2x JSON & repr quote-parity preservation.
    for raw_fp, exp_fp in (
        (
            r"Failed to parse: http://u:p@h\nx" + "\n",
            r"Failed to parse: http://[REDACTED]@h\nx" + "\n",
        ),
        (
            r"Failed to parse: http://u1:p1@h1\nx Failed to parse: http://u2:p2@h2\ny"
            + "\n",
            r"Failed to parse: http://[REDACTED]@h1\nx Failed to parse: http://[REDACTED]@h2\ny"
            + "\n",
        ),
        (
            r"Failed to parse: http://u1:p1\npass1@h1 Failed to parse: http://u2:p2\npass2@h2"
            + "\n",
            "Failed to parse: http://[REDACTED]@h1 Failed to parse: http://[REDACTED]@h2\n",
        ),
        (
            r"Failed to parse: http://u1:p1@h1\nFailed to parse: http://u2:p2@h2\n",
            r"Failed to parse: http://[REDACTED]@h1\nFailed to parse: http://[REDACTED]@h2\n",
        ),
        (
            "Failed to parse: 'http://u1:p1@h1' Failed to parse: \"http://u2:p2@h2\"",
            "Failed to parse: 'http://[REDACTED]@h1' Failed to parse: \"http://[REDACTED]@h2\"",
        ),
        (
            "Failed to parse: http://u1:my pass@h1 Failed to parse: http://u2:other pass@h2",
            "Failed to parse: http://[REDACTED]@h1 Failed to parse: http://[REDACTED]@h2",
        ),
        (
            "Failed to parse: \nhttp://u1:p1@h1\r\nnext\r\nFailed to parse: http://u2:p2@h2",
            "Failed to parse: \nhttp://[REDACTED]@h1\r\nnext\r\nFailed to parse: http://[REDACTED]@h2",
        ),
        (
            "Failed to parse: http://u1:p1\nFailed to parse: http://u2:p2@h2\n@h",
            "Failed to parse: http://u1:p1\nFailed to parse: http://[REDACTED]@h2\n@h",
        ),
        (
            "Failed to parse: Failed to parse: http://u:p@h",
            "Failed to parse: Failed to parse: http://[REDACTED]@h",
        ),
        (
            "Failed to parse: http://u:Failed to parse: p@h\n",
            "Failed to parse: http://[REDACTED]@h\n",
        ),
        (
            "Failed to parse: http://u:p Failed to parse: foo@h\n",
            "Failed to parse: http://[REDACTED]@h\n",
        ),
        (
            "Failed to parse: http://u:p Failed to parse: foo Failed to parse: bar@h\n",
            "Failed to parse: http://[REDACTED]@h\n",
        ),
        (
            "Failed to parse: http\n://u:p Failed to parse: foo@h\n",
            "Failed to parse: http://[REDACTED]@h\n",
        ),
        (
            "Failed to parse: http://u:p Failed to parse: foo@h Failed to parse: http://u2:p2@h2\n",
            "Failed to parse: http://[REDACTED]@h Failed to parse: http://[REDACTED]@h2\n",
        ),
        (
            "Failed to parse: http://u:p Failed to parse: http://u2:p2@h2\n",
            "Failed to parse: http://u:p Failed to parse: http://[REDACTED]@h2\n",
        ),
        (
            r"Failed to parse: http://u:p Failed to parse: ht\ntp://u2:p2@h2" + "\n",
            "Failed to parse: http://u:p Failed to parse: http://[REDACTED]@h2\n",
        ),
    ):
        red_fp = _redact_colab_secrets(raw_fp)
        assert red_fp == exp_fp, (raw_fp, red_fp, exp_fp)
        assert _redact_colab_secrets(red_fp) == red_fp
        sub_fp = _URLLIB3_FAILED_PARSE_URL_RE.sub(
            _replace_urllib3_failed_parse_url, raw_fp
        )
        assert sub_fp == exp_fp, (raw_fp, sub_fp, exp_fp)

    for raw_uep, exp_uep in (
        ("/unassign/abc\nabc\n500:err", "/unassign/<ep>\n500:err"),
        ("/unassign/abc\nabc\n50\n3:err", "/unassign/<ep>\n50\n3:err"),
        ("/unassign/abc\nmyerror\nx:err", "/unassign/<ep>\nmyerror\nx:err"),
        ("/unassign/abc\ntime\nout:err", "/unassign/<ep>\ntime\nout:err"),
        ("/unassign/abc\nabc\ndef:err", "/unassign/<ep>:err"),
    ):
        got_uep = _UNASSIGN_EP_MASK_RE.sub(_replace_unassign_ep_match, raw_uep)
        assert got_uep == exp_uep, (raw_uep, got_uep, exp_uep)

    fp_json_1x_single = json.dumps(
        {
            "stderr": "Failed to parse: http://user:p@ss/word@\nproxy.example:8080",
            "email": "ops@alert.internal:8080",
        }
    )
    red_fp_j1s = _redact_colab_secrets(fp_json_1x_single)
    assert json.loads(red_fp_j1s) == {
        "stderr": "Failed to parse: http://[REDACTED]@proxy.example:8080",
        "email": "ops@alert.internal:8080",
    }, red_fp_j1s
    assert _redact_colab_secrets(red_fp_j1s) == red_fp_j1s

    fp_json_1x_multi = json.dumps(
        {
            "a": "Failed to parse: http://u1:p1@h1\nx",
            "b": "Failed to parse: http://u2:p2/w@\nh2",
            "email": "ops@alert.internal:8080",
        }
    )
    red_fp_j1m = _redact_colab_secrets(fp_json_1x_multi)
    assert json.loads(red_fp_j1m) == {
        "a": "Failed to parse: http://[REDACTED]@h1\nx",
        "b": "Failed to parse: http://[REDACTED]@h2",
        "email": "ops@alert.internal:8080",
    }, red_fp_j1m
    assert _redact_colab_secrets(red_fp_j1m) == red_fp_j1m

    fp_repr_multi = repr(
        {
            "a": "Failed to parse: http://u1:p1@h1\nx",
            "b": "Failed to parse: http://u2:p2/w@\nh2",
            "email": "ops@alert.internal:8080",
        }
    )
    red_fp_rm = _redact_colab_secrets(fp_repr_multi)
    assert "p1" not in red_fp_rm and "p2" not in red_fp_rm, red_fp_rm
    assert "ops@alert.internal:8080" in red_fp_rm, red_fp_rm
    compile(red_fp_rm, "<repr>", "eval")
    assert _redact_colab_secrets(red_fp_rm) == red_fp_rm

    fp_json_2x = json.dumps(
        json.dumps(
            "Failed to parse: http://u1:p1\npass@h1 "
            "Failed to parse: http://u2:p2\npass@h2"
        )
    )
    red_fp_j2 = _redact_colab_secrets(fp_json_2x)
    assert (
        json.loads(json.loads(red_fp_j2))
        == "Failed to parse: http://[REDACTED]@h1 Failed to parse: http://[REDACTED]@h2"
    ), red_fp_j2
    assert _redact_colab_secrets(red_fp_j2) == red_fp_j2

    # Non-crash checks at N=1000 and N=2000 (previously raised RecursionError at N=1000).
    for n_fp_check in (1000, 2000):
        fp_many_in = " ".join([r"Failed to parse: http://u:p@h\nx"] * n_fp_check) + "\n"
        fp_many_out = _redact_colab_secrets(fp_many_in)
        assert "u:p" not in fp_many_out
        assert fp_many_out.count(r"http://[REDACTED]@h\nx") == n_fp_check
        assert _redact_colab_secrets(fp_many_out) == fp_many_out
    fp_sub_1000 = _URLLIB3_FAILED_PARSE_URL_RE.sub(
        _replace_urllib3_failed_parse_url,
        " ".join([r"Failed to parse: http://u:p@h\nx"] * 1000) + "\n",
    )
    assert "u:p" not in fp_sub_1000 and fp_sub_1000.count(r"http://[REDACTED]@h\nx") == 1000

    # Incremental `_pick_urllib3_quote` equivalence vs stateless across all 4 `_URLLIB3_INVALID_*_RE`
    # passes (odd/even `'`, `\'` vs `\\'`, newline resets, mixed `'`/`"`, embedded `'`, escaped `\"`).
    u3_inv_equiv_cases = (
        (
            _URLLIB3_INVALID_HOST_PORT_RE,
            'Failed to parse: "a" is not a valid host '
            "'odd Failed to parse: \"b\" is not a valid host or port "
            "\\'still_odd Failed to parse: \"c\" is not a valid host "
            "\\\\'now_even Failed to parse: \"d\" is not a valid host "
            "Failed to parse: 'e' is not a valid host "
            'Failed to parse: "f\'g" is not a valid host '
            'Failed to parse: "h" is not a valid host\n'
            'Failed to parse: "i" is not a valid host '
            "'odd2 Failed to parse: \"j\" is not a valid host "
            'Failed to parse: \\"k\\" is not a valid host',
            "Failed to parse: '[REDACTED]' is not a valid host "
            "'odd Failed to parse: \"[REDACTED]\" is not a valid host or port "
            "\\'still_odd Failed to parse: \"[REDACTED]\" is not a valid host "
            "\\\\'now_even Failed to parse: '[REDACTED]' is not a valid host "
            "Failed to parse: '[REDACTED]' is not a valid host "
            "Failed to parse: '[REDACTED]' is not a valid host "
            'Failed to parse: "[REDACTED]" is not a valid host\n'
            "Failed to parse: '[REDACTED]' is not a valid host "
            "'odd2 Failed to parse: \"[REDACTED]\" is not a valid host "
            'Failed to parse: \\"[REDACTED]\\" is not a valid host',
        ),
        (
            _URLLIB3_INVALID_HOST_CHAR_RE,
            'Failed to parse: Host "a" contains invalid character '
            "'odd Failed to parse: Host \"b\" contains invalid percent-encoded control character "
            "\\'esc Failed to parse: Host \"c\" contains invalid character "
            "\\\\'even Failed to parse: Host \"d\" contains invalid character\n"
            'Failed to parse: Host "e" contains invalid character',
            "Failed to parse: Host '[REDACTED]' contains invalid character "
            "'odd Failed to parse: Host \"[REDACTED]\" contains invalid percent-encoded control character "
            "\\'esc Failed to parse: Host \"[REDACTED]\" contains invalid character "
            "\\\\'even Failed to parse: Host '[REDACTED]' contains invalid character\n"
            "Failed to parse: Host '[REDACTED]' contains invalid character",
        ),
        (
            _URLLIB3_INVALID_IDNA_LABEL_RE,
            'Failed to parse: Name "a" is not a valid IDNA label '
            "'odd Failed to parse: Name \"b\" is not a valid IDNA label "
            "\\\\'even Failed to parse: Name \"c\" is not a valid IDNA label\n"
            "'odd2 Failed to parse: Name \"d\" is not a valid IDNA label",
            "Failed to parse: Name '[REDACTED]' is not a valid IDNA label "
            "'odd Failed to parse: Name \"[REDACTED]\" is not a valid IDNA label "
            "\\\\'even Failed to parse: Name '[REDACTED]' is not a valid IDNA label\n"
            "'odd2 Failed to parse: Name \"[REDACTED]\" is not a valid IDNA label",
        ),
        (
            _URLLIB3_INVALID_LABEL_RE,
            'Failed to parse: "a", label empty or too long '
            "'odd Failed to parse: \"b\", label empty or too long "
            "\\'esc Failed to parse: \"c\", label empty or too long "
            "\\\\'even Failed to parse: \"d\", label empty or too long\n"
            'Failed to parse: "e", label empty or too long',
            "Failed to parse: '[REDACTED]', label empty or too long "
            "'odd Failed to parse: \"[REDACTED]\", label empty or too long "
            "\\'esc Failed to parse: \"[REDACTED]\", label empty or too long "
            "\\\\'even Failed to parse: '[REDACTED]', label empty or too long\n"
            "Failed to parse: '[REDACTED]', label empty or too long",
        ),
    )
    for pat_u3, sample_u3, exp_u3 in u3_inv_equiv_cases:
        sq_st_u3: list[int] = [-1, 0, 0]
        for m_u3 in pat_u3.finditer(sample_u3):
            ref_q = _pick_urllib3_quote(m_u3, None)
            got_q = _pick_urllib3_quote(m_u3, sq_st_u3)
            assert got_q == ref_q, (m_u3.start(), got_q, ref_q)
        red_u3_eq = _redact_colab_secrets(sample_u3)
        assert red_u3_eq == exp_u3, (sample_u3, red_u3_eq, exp_u3)
        assert _redact_colab_secrets(red_u3_eq) == red_u3_eq

    # Scaling gates (N=500 -> N=2000, < 5.5x) for `_redact_urllib3_failed_parse_urls`
    # and all 4 `_URLLIB3_INVALID_*_RE` passes (plain and with `'s'`).
    u3_inv_pats = (
        ("urllib3_invalid_host_port", 'Failed to parse: "x" is not a valid host'),
        ("urllib3_invalid_host_char", 'Failed to parse: Host "x" contains invalid character'),
        ("urllib3_invalid_idna_label", 'Failed to parse: Name "x" is not a valid IDNA label'),
        ("urllib3_invalid_label", 'Failed to parse: "x", label empty or too long'),
    )
    u3_scaling_cases = [
        (
            "urllib3_failed_parse_escaped_nl",
            lambda n: _redact_colab_secrets(
                " ".join([r"Failed to parse: http://u:p@h\nx"] * n) + "\n"
            ),
        ),
        (
            "urllib3_failed_parse_plain",
            lambda n: _redact_colab_secrets(
                " ".join(["Failed to parse: http://u:p@h"] * n) + "\n"
            ),
        ),
        (
            "urllib3_failed_parse_json",
            lambda n: _redact_colab_secrets(
                json.dumps({"items": ["Failed to parse: http://u:p@h\nx"] * n})
            ),
        ),
        (
            "urllib3_failed_parse_emails_tail",
            lambda n: _redact_colab_secrets(
                "Failed to parse: http://u:p@h" + " a@b" * n + "\n"
            ),
        ),
        (
            "urllib3_failed_parse_advancing_best_slash",
            lambda n: _redact_colab_secrets(
                "Failed to parse: http://u:p/a@b" + " c/d@e:80" * n + "\n"
            ),
        ),
        (
            "urllib3_failed_parse_advancing_best_gap",
            lambda n: _redact_colab_secrets(
                "Failed to parse: http://u:p@h"
                + (" w" * 10 + " x@b.c:80") * n
                + "\n"
            ),
        ),
        (
            "urllib3_failed_parse_embedded_prefixes",
            lambda n: _redact_colab_secrets(
                "Failed to parse: http://u:p"
                + " Failed to parse: foo" * n
                + " @h\n"
            ),
        ),
        (
            "urllib3_failed_parse_branch2_sub_with_state",
            lambda n: (
                lambda dq_s, sq_s: _URLLIB3_FAILED_PARSE_URL_RE.sub(
                    lambda m: _replace_urllib3_failed_parse_url(m, dq_s, sq_s),
                    " ".join([r"Failed to parse: ht\ntp://u:p@h"] * n),
                )
            )([-1, 0, 0], [-1, 0, 0]),
        ),
        (
            "wrapped_proxy_raw_advancing_best",
            lambda n: _redact_colab_secrets(
                "http://u:p/a@b" + "\nc/d@e:80" * n + "\n"
            ),
        ),
        (
            "wrapped_proxy_raw_best_then_refused",
            lambda n: _redact_colab_secrets(
                "http://u:p\n@h:80" + "\nx@b" * n + "\n"
            ),
        ),
        (
            "wrapped_proxy_esc_best_then_refused",
            lambda n: _redact_colab_secrets(
                "http://u:p\\n@h:80" + r"\nx@b" * n + "\n"
            ),
        ),
        (
            "unassign_ep_many_cont_lines",
            lambda n: _UNASSIGN_EP_MASK_RE.sub(
                _replace_unassign_ep_match,
                "/unassign/abc" + "\nabc" * n + ":err",
            ),
        ),
    ]
    for lbl_u3_base, pat_u3_s in u3_inv_pats:
        u3_scaling_cases.append(
            (
                f"{lbl_u3_base}_plain",
                lambda n, p=pat_u3_s: _redact_colab_secrets(" ".join([p] * n) + "\n"),
            )
        )
        u3_scaling_cases.append(
            (
                f"{lbl_u3_base}_with_sq",
                lambda n, p=pat_u3_s: _redact_colab_secrets(
                    " ".join([f"'s' {p}"] * n) + "\n"
                ),
            )
        )
    for lbl_u3, fn_u3 in u3_scaling_cases:
        t1_u3 = _min_ms_b(fn_u3, 500)
        t4_u3 = _min_ms_b(fn_u3, 2000)
        assert t4_u3 / max(t1_u3, 0.5) < 5.5 and t4_u3 < 300.0, (
            f"{lbl_u3} scaling gate failed: n=500 ({t1_u3:.2f}ms) vs n=2000 ({t4_u3:.2f}ms)"
        )


def test_r21_colab_remediation_and_scaling_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 21 regressions (`R20-P1-B1`..`R20-P1-B11`) and `N`-vs-`4N` scaling gates."""
    import errno
    import io
    import os
    import subprocess
    import time

    from rich import box as rich_box
    from rich.console import Console
    from rich.table import Table

    from researchclaw.config import ColabCliConfig
    from researchclaw.experiment import colab_cli_sandbox as colab_mod
    from researchclaw.experiment.colab_cli_sandbox import (
        ColabCliSandbox,
        _SessionLostDuringBootstrapError,
        _classify_state_file_path,
        _read_session_endpoint_from_state_file,
        _redact_colab_secrets,
        _state_file_confirmed_absent,
        _stop_session_for_state,
    )

    def _render_r21(obj: object, width: int = 40) -> str:
        buf = io.StringIO()
        Console(
            file=buf,
            width=width,
            force_terminal=False,
            color_system=None,
            no_color=True,
        ).print(obj)
        return buf.getvalue()

    def _min_ms_r21(fn: object, n: int) -> float:
        def _once() -> float:
            t0 = time.perf_counter()
            fn(n)  # type: ignore[operator]
            return (time.perf_counter() - t0) * 1000.0

        return min(_once() for _ in range(3))

    # ------------------------------------------------------------------
    # R20-P1-B1: Malformed signed/spaced hex escapes (`\x-1`, `\u-001`, `\u 041`, `\U-0000001`)
    #            never crash `chr()` / `int(..., 16)` across raw, 1x JSON, 2x JSON, and repr.
    # ------------------------------------------------------------------
    for raw_b1 in (
        r"| \x-1 |" + "\n| ok |",
        r'{"a": "| \\x-1 |\n| ok |"}',
        r'{"a": "| \\u-001 |\n| ok |"}',
        r'{"a": "| \\u 041 |\n| ok |"}',
        r'{"a": "| \\u+041 |\n| ok |"}',
        r'{"a": "| \\ud83d\\u-001 |\n| ok |"}',
        r'{"a": "| \\U-0000001 |\n| ok |"}',
        r'{"a": "| \\x+1 |\n| ok |"}',
        repr({"msg": r"| \x-1 |" + "\n| Authorization: Bearer SECRET_B1 |"}),
    ):
        red_b1 = _redact_colab_secrets(raw_b1)
        assert isinstance(red_b1, str)
        assert "SECRET_B1" not in red_b1, (raw_b1, red_b1)
        assert _redact_colab_secrets(red_b1) == red_b1

    # ------------------------------------------------------------------
    # R20-P1-B2: `Failed to parse:` same-line & newline continuation with earlier `@`.
    # ------------------------------------------------------------------
    for lbl_b2, raw_b2, leaks_b2 in (
        (
            "B2a",
            "Failed to parse: http://user:p@ss Failed to parse: secret@proxy.example:8080",
            ("p@ss", "secret"),
        ),
        (
            "B2b",
            "Failed to parse: http://alice@corp.com:p Failed to parse: secret@proxy.example:8080",
            ("alice", "corp.com", "secret"),
        ),
        (
            "B2c",
            "Failed to parse: http://user:pass Failed to parse:\nsecret@proxy.example:8080",
            ("pass", "secret"),
        ),
    ):
        red_b2 = _redact_colab_secrets(raw_b2)
        for lk in leaks_b2:
            assert lk not in red_b2, (lbl_b2, lk, red_b2)
        assert "@proxy.example:8080" in red_b2, (lbl_b2, red_b2)
        assert _redact_colab_secrets(red_b2) == red_b2

    # ------------------------------------------------------------------
    # R20-P1-B3: All-digit wrapped Bearer token in col 0 never mistaken for traceback gutter
    #            across HEAVY_HEAD, ROUNDED, SQUARE, SIMPLE, MINIMAL, DOUBLE_EDGE, HEAVY_EDGE.
    # ------------------------------------------------------------------
    for bx_name, bx in (
        ("HEAVY_HEAD", rich_box.HEAVY_HEAD),
        ("ROUNDED", rich_box.ROUNDED),
        ("SQUARE", rich_box.SQUARE),
        ("SIMPLE", rich_box.SIMPLE),
        ("SIMPLE_HEAVY", rich_box.SIMPLE_HEAVY),
        ("MINIMAL", rich_box.MINIMAL),
        ("DOUBLE_EDGE", rich_box.DOUBLE_EDGE),
        ("HEAVY_EDGE", rich_box.HEAVY_EDGE),
    ):
        t_b3 = Table(width=40, box=bx)
        t_b3.add_column("A", width=23, overflow="fold")
        t_b3.add_column("B", overflow="fold")
        t_b3.add_row("Authorization: Bearer 12345678901234567890", "longpeer1 longpeer2")
        raw_b3 = _render_r21(t_b3, 40)
        for ser_lbl, ser_in in (("raw", raw_b3), ("json1x", json.dumps({"t": raw_b3}))):
            red_b3 = _redact_colab_secrets(ser_in)
            assert "12345678901234567890" not in red_b3, (bx_name, ser_lbl, red_b3)
            assert _redact_colab_secrets(red_b3) == red_b3

    # SIMPLE table with pure ML metrics remains untouched.
    t_b3m = Table(width=40, box=rich_box.SIMPLE)
    t_b3m.add_column("Metric", width=20)
    t_b3m.add_column("Value")
    t_b3m.add_row("val_loss", "0.42")
    t_b3m.add_row("accuracy", "0.91")
    raw_b3m = _render_r21(t_b3m, 40)
    assert _redact_colab_secrets(raw_b3m) == raw_b3m

    # ------------------------------------------------------------------
    # R20-P1-B4: Centralized `os.stat()` classifier (`ENOENT` = absent; `ELOOP`/`ENOTDIR`/
    #            `EACCES`/`EIO` = fail closed without uncaught OSError or losing pending retry)
    #            and nested `sessions.json` (`sess_name == "sessions"`, scalar entries).
    # ------------------------------------------------------------------
    tp_r21 = tmp_path.resolve()
    fake_bin = tp_r21 / "fake_colab_r21"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    sf_b4 = tp_r21 / "r21_b4_sessions.json"
    sf_b4.write_text(
        json.dumps({"sessions": {"sessions": {"endpoint": "ep-1"}}}), encoding="utf-8"
    )
    assert _classify_state_file_path(sf_b4) == "file"
    assert _state_file_confirmed_absent(sf_b4, "sessions") is False
    assert _read_session_endpoint_from_state_file(sf_b4, "sessions") == "ep-1"

    sf_b4.write_text(json.dumps({"sessions": {"s1": "ep-1"}}), encoding="utf-8")
    assert _state_file_confirmed_absent(sf_b4, "s1") is False
    assert _read_session_endpoint_from_state_file(sf_b4, "s1") == "ep-1"

    sf_b4.write_text(json.dumps({"sessions": {"s2": {"meta": 1}}}), encoding="utf-8")
    assert _state_file_confirmed_absent(sf_b4, "s2") is False

    sf_b4.write_text(json.dumps({"sessions": {}}), encoding="utf-8")
    assert _state_file_confirmed_absent(sf_b4, "sessions") is True
    assert _state_file_confirmed_absent(sf_b4, "s1") is True

    assert _classify_state_file_path(tp_r21 / "nonexistent_r21.json") == "absent"

    real_stat = os.stat
    for err_no in (errno.ELOOP, errno.ENOTDIR, errno.EACCES, errno.EIO):
        sb_b4 = ColabCliSandbox(
            ColabCliConfig(
                colab_binary=str(fake_bin),
                state_file=str(sf_b4),
                session_name="",
                keep_alive=False,
                auto_proxy=False,
            ),
            tp_r21 / f"wd_r21_b4_{err_no}",
        )
        sb_b4._active_session = "rc-unit"
        sb_b4._owns_session = True
        stops_b4: list[list[str]] = []
        sb_b4._run_colab = (  # type: ignore[method-assign]
            lambda sub_args, _s=stops_b4, **_kw: (
                _s.append(list(sub_args)),
                subprocess.CompletedProcess(sub_args, 0, "", ""),
            )[1]
        )

        def _fake_stat(p: object, *a: object, _eno: int = err_no, **kw: object) -> object:
            if str(p) == str(sf_b4):
                raise OSError(_eno, os.strerror(_eno))
            return real_stat(p, *a, **kw)  # type: ignore[arg-type]

        with monkeypatch.context() as mp_b4:
            mp_b4.setattr(os, "stat", _fake_stat)
            assert _classify_state_file_path(sf_b4) == "unreadable"
            sb_b4.close()
            assert stops_b4 == [], (err_no, stops_b4)
            assert sb_b4._pending_stop_sessions == ["rc-unit"], (
                err_no,
                sb_b4._pending_stop_sessions,
            )
            assert _stop_session_for_state(sb_b4._cleanup_state, "rc-unit") is False
        sb_b4._finalizer.detach()

    # ------------------------------------------------------------------
    # R20-P1-B5: `_verify_bootstrap_session_binding` fails closed when state file is unlinked,
    #            unreadable, or binds `sess_name` while `owned_ep` is unknown.
    # ------------------------------------------------------------------
    sf_b5 = tp_r21 / "r21_b5_sessions.json"
    sb_b5 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            state_file=str(sf_b5),
            session_name="trial",
            auto_proxy=False,
        ),
        tp_r21 / "wd_r21_b5",
    )
    try:
        sb_b5._session_endpoints["trial"] = "ep-A"
        with pytest.raises(_SessionLostDuringBootstrapError):
            sb_b5._verify_bootstrap_session_binding("trial", expected_in_file=True)

        sb_b5._session_endpoints.clear()
        sf_b5.write_text(json.dumps({"trial": {"endpoint": "ep-B"}}), encoding="utf-8")
        with pytest.raises(_SessionLostDuringBootstrapError):
            sb_b5._verify_bootstrap_session_binding("trial", expected_in_file=True)
        with pytest.raises(_SessionLostDuringBootstrapError):
            sb_b5._verify_bootstrap_session_binding("trial", expected_in_file=False)

        with monkeypatch.context() as mp_b5:
            mp_b5.setattr(
                os,
                "stat",
                lambda p, *a, **kw: (
                    (_ for _ in ()).throw(OSError(errno.EACCES, "denied"))
                    if str(p) == str(sf_b5)
                    else real_stat(p, *a, **kw)
                ),
            )
            with pytest.raises(_SessionLostDuringBootstrapError):
                sb_b5._verify_bootstrap_session_binding("trial", expected_in_file=False)
    finally:
        sb_b5._finalizer.detach()

    # ------------------------------------------------------------------
    # R20-P1-B6: `cp_new.returncode == 0` rejects any captured endpoint already in `pre_eps`
    #            before setting `_owns_session=True` or recording `_session_endpoints`.
    # ------------------------------------------------------------------
    sf_b6 = tp_r21 / "r21_b6_sessions.json"
    sf_b6.write_text(json.dumps({"peer": {"endpoint": "ep-B"}}), encoding="utf-8")
    sb_b6 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            state_file=str(sf_b6),
            session_name="trial",
            auto_proxy=False,
        ),
        tp_r21 / "wd_r21_b6",
    )
    stops_b6: list[list[str]] = []

    def _run_b6(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if sub_args and sub_args[0] == "sessions":
            return subprocess.CompletedProcess(
                sub_args,
                0,
                "[peer] ep-B | Hardware: A100 | Shape: STANDARD | Variant: GPU\n",
                "",
            )
        if sub_args and sub_args[0] == "new":
            sf_b6.write_text(
                json.dumps({"peer": {"endpoint": "ep-B"}, "trial": {"endpoint": "ep-B"}}),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(sub_args, 0, "ok\n", "")
        if sub_args and sub_args[0] == "stop":
            stops_b6.append(list(sub_args))
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    sb_b6._run_colab = _run_b6  # type: ignore[method-assign]
    try:
        with pytest.raises(_SessionLostDuringBootstrapError):
            sb_b6._ensure_session()
        assert sb_b6._owns_session is False
        assert sb_b6._active_session is None
        assert "trial" not in sb_b6._session_endpoints
        assert sb_b6._pending_stop_sessions == []
        sb_b6.close()
        assert stops_b6 == []
    finally:
        sb_b6._finalizer.detach()

    # ------------------------------------------------------------------
    # R20-P1-B7: (a) Warm reuse re-verifies shared-store binding and invalidates stale session;
    #            (b) `_upload_file` transient `503` retry re-checks binding before retrying.
    # ------------------------------------------------------------------
    sf_b7a = tp_r21 / "r21_b7a_sessions.json"
    sf_b7a.write_text(json.dumps({"trial": {"endpoint": "ep-B"}}), encoding="utf-8")
    sb_b7a = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            state_file=str(sf_b7a),
            session_name="trial",
            auto_proxy=False,
        ),
        tp_r21 / "wd_r21_b7a",
    )
    sb_b7a._active_session = "trial"
    sb_b7a._owns_session = True
    sb_b7a._session_setup_done = True
    sb_b7a._session_endpoints["trial"] = "ep-A"
    stops_b7a: list[list[str]] = []

    def _run_b7a(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if sub_args and sub_args[0] == "stop":
            stops_b7a.append(list(sub_args))
            return subprocess.CompletedProcess(sub_args, 0, "stopped\n", "")
        if sub_args and sub_args[0] == "sessions":
            return subprocess.CompletedProcess(
                sub_args,
                0,
                "[trial] ep-B | Hardware: A100 | Shape: STANDARD | Variant: GPU\n",
                "",
            )
        if sub_args and sub_args[0] == "new":
            s_new = sub_args[sub_args.index("-s") + 1]
            sf_b7a.write_text(
                json.dumps({"trial": {"endpoint": "ep-B"}, s_new: {"endpoint": "ep-C"}}),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(sub_args, 0, "ok\n", "")
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    sb_b7a._run_colab = _run_b7a  # type: ignore[method-assign]
    try:
        rebound_new_s = sb_b7a._ensure_session()
        assert rebound_new_s != "trial"
        assert sb_b7a._session_endpoints.get(rebound_new_s) == "ep-C"
        assert stops_b7a == [["stop", "-s", "ep-A"]], stops_b7a
    finally:
        sb_b7a._finalizer.detach()

    sf_b7b = tp_r21 / "r21_b7b_sessions.json"
    sf_b7b.write_text(json.dumps({"trial": {"endpoint": "ep-A"}}), encoding="utf-8")
    sb_b7b = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            state_file=str(sf_b7b),
            session_name="trial",
            auto_proxy=False,
        ),
        tp_r21 / "wd_r21_b7b",
    )
    sb_b7b._session_endpoints["trial"] = "ep-A"
    sb_b7b._record_bootstrap_ep_in_file("trial", True)
    up_src = tp_r21 / "r21_b7b_payload.bin"
    up_src.write_bytes(b"payload-bytes")
    up_calls_b7b: list[list[str]] = []

    def _run_b7b(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        up_calls_b7b.append(list(sub_args))
        if len(up_calls_b7b) == 1:
            sf_b7b.write_text(
                json.dumps({"trial": {"endpoint": "ep-B"}}), encoding="utf-8"
            )
            return subprocess.CompletedProcess(
                sub_args, 1, "", "HTTP 503 Service Unavailable"
            )
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    sb_b7b._run_colab = _run_b7b  # type: ignore[method-assign]
    try:
        with monkeypatch.context() as mp_b7b:
            mp_b7b.setattr(colab_mod, "_UPLOAD_RETRY_BACKOFF_SEC", (0.0,))
            with pytest.raises(_SessionLostDuringBootstrapError):
                sb_b7b._upload_file("trial", up_src, "/content/r21_b7b_payload.bin")
        assert len(up_calls_b7b) == 1, up_calls_b7b
    finally:
        sb_b7b._finalizer.detach()

    # ------------------------------------------------------------------
    # R20-P1-B8: Long folded 2601-char JWT in `Table(width=80)` redacts completely (>33 lines)
    #            while preserving neighbor metric `val_loss: 0.42`.
    # ------------------------------------------------------------------
    jwt_b8 = "eyJ" + ("A" * 2595) + "TAILXYZ"
    t_b8 = Table(width=80)
    t_b8.add_column("Header", width=55, overflow="fold")
    t_b8.add_column("Metric", width=18, overflow="fold")
    t_b8.add_row(f"Authorization: Bearer {jwt_b8}", "val_loss: 0.42")
    raw_b8 = _render_r21(t_b8, 80)
    red_b8 = _redact_colab_secrets(raw_b8)
    assert "TAILXYZ" not in red_b8 and "AAAA" not in red_b8, red_b8[-200:]
    assert "val_loss: 0.42" in red_b8
    assert _redact_colab_secrets(red_b8) == red_b8

    # ------------------------------------------------------------------
    # R20-P1-B10: Wrapped continuation before same-line `Failed to parse:` & standalone `\r`.
    # ------------------------------------------------------------------
    for lbl_b10, raw_b10, leaks_b10 in (
        (
            "B10a",
            "Failed to parse: https://user:my sec\nret@host/path Failed to parse: https://other",
            ("my sec", "ret"),
        ),
        (
            "B10b",
            "Failed to parse: h\nttp://user:sec\nret@host/path Failed to parse: https://other",
            ("sec", "ret"),
        ),
        (
            "B10c",
            "Failed to parse: https://user:sec\rret@proxy.example:8080",
            ("sec", "ret"),
        ),
    ):
        red_b10 = _redact_colab_secrets(raw_b10)
        for lk in leaks_b10:
            assert lk not in red_b10, (lbl_b10, lk, red_b10)
        assert _redact_colab_secrets(red_b10) == red_b10

    # ------------------------------------------------------------------
    # R20-P1-B11: Wrapped secret parameters inside URL fragments (nested & direct),
    #             without corrupting non-secret `#section` prose.
    # ------------------------------------------------------------------
    for lbl_b11, raw_b11 in (
        (
            "B11a",
            "https://app.example/#redirect=https://inner.example/cb#step?token=TOPSECRET1\nTOPSECRET2",
        ),
        (
            "B11b",
            "/outer?a=1&next=/mid?b=2#frag/inner?token=TOPSECRET1\nTOPSECRET2",
        ),
        (
            "B11c",
            "https://app.example/cb#access_token=TOPSECRET1\nTOPSECRET2",
        ),
    ):
        red_b11 = _redact_colab_secrets(raw_b11)
        assert "TOPSECRET1" not in red_b11 and "TOPSECRET2" not in red_b11, (
            lbl_b11,
            red_b11,
        )
        assert _redact_colab_secrets(red_b11) == red_b11

    prose_b11 = "https://app.example/docs#section\nnext_line_plain_text\nval_loss=0.1234"
    assert _redact_colab_secrets(prose_b11) == prose_b11

    # ------------------------------------------------------------------
    # Round 21 `N`-vs-`4N` scaling gates (< 5.5x) for B8, B9(a), B9(b), B10, B11, and B3 SIMPLE.
    # ------------------------------------------------------------------
    def _mk_b8_table(n: int) -> str:
        tbl = Table(width=80)
        tbl.add_column("Header", width=55, overflow="fold")
        tbl.add_column("Metric", width=18, overflow="fold")
        tbl.add_row("Authorization: Bearer " + ("A" * n) + "Z", "val_loss: 0.42")
        return _render_r21(tbl, 80)

    b8_in_1 = _mk_b8_table(1000)
    b8_in_4 = _mk_b8_table(4000)
    b9_in_256 = (
        "https://catalog.example/list?"
        + "&".join(f"mirror=https://m{i}.example/p" for i in range(256))
        + "\nhelp: contact@example.org"
    )
    b9_in_1024 = (
        "https://catalog.example/list?"
        + "&".join(f"mirror=https://m{i}.example/p" for i in range(1024))
        + "\nhelp: contact@example.org"
    )
    b9_in_4096 = (
        "https://catalog.example/list?"
        + "&".join(f"mirror=https://m{i}.example/p" for i in range(4096))
        + "\nhelp: contact@example.org"
    )
    b9_at_l1_256 = (
        "https://catalog.example/list?"
        + "&".join(f"mirror=https://m{i}.example/p" for i in range(256))
        + "&email=contact@example.org\nhelp: ok"
    )
    b9_at_l1_1024 = (
        "https://catalog.example/list?"
        + "&".join(f"mirror=https://m{i}.example/p" for i in range(1024))
        + "&email=contact@example.org\nhelp: ok"
    )
    for lbl_s21, n1_s, n2_s, fn_s21 in (
        (
            "R21_B8_long_folded_jwt",
            1000,
            4000,
            lambda n: _redact_colab_secrets(b8_in_1 if n == 1000 else b8_in_4),
        ),
        (
            "R21_B9a_proxy_scheme_in_text",
            256,
            1024,
            lambda n: _redact_colab_secrets(b9_in_256 if n == 256 else b9_in_1024),
        ),
        (
            "R21_B9b_wrapped_proxy_match",
            1024,
            4096,
            lambda n: _redact_colab_secrets(b9_in_1024 if n == 1024 else b9_in_4096),
        ),
        (
            "R21_B9b_wrapped_proxy_at_line1",
            256,
            1024,
            lambda n: _redact_colab_secrets(
                b9_at_l1_256 if n == 256 else b9_at_l1_1024
            ),
        ),
        (
            "R21_B10_failed_parse_long_prefix",
            500,
            2000,
            lambda n: _redact_colab_secrets(
                "Failed to parse: http://u:p "
                + ("x" * n)
                + " Failed to parse: http://u2:p2@h2\n"
            ),
        ),
        (
            "R21_B11_fragment_wrapped",
            500,
            2000,
            lambda n: _redact_colab_secrets(
                "https://app.example/#"
                + "&".join(f"k{i}=v{i}" for i in range(n))
                + "&access_token=SEC1\nSEC2"
            ),
        ),
        (
            "R21_B3_simple_table_rows",
            200,
            800,
            lambda n: _redact_colab_secrets(
                "  A                         B           \n"
                " ────────────────────────────────────── \n"
                + ("  metric_k                  0.4200      \n" * n)
            ),
        ),
    ):
        t1_s = _min_ms_r21(fn_s21, n1_s)
        t4_s = _min_ms_r21(fn_s21, n2_s)
        ratio_s = t4_s / max(t1_s, 0.5)
        assert ratio_s < 5.5 and t4_s < 400.0, (
            f"{lbl_s21} scaling gate failed: n={n1_s} ({t1_s:.2f}ms) vs "
            f"n={n2_s} ({t4_s:.2f}ms), ratio={ratio_s:.2f}x"
        )

    # ------------------------------------------------------------------
    # Review follow-up regressions:
    # ------------------------------------------------------------------
    # 1. R20-P1-B9a IPv6 literal before `/user:pass@proxy` in backward scan.
    red_b9_v6 = _redact_colab_secrets("http://[::1]/user:SECRET9A@proxy.example:8080")
    assert "SECRET9A" not in red_b9_v6 and "[REDACTED]@proxy.example:8080" in red_b9_v6
    red_b9_pfx = _redact_colab_secrets(
        "prefix[http://user:SECRET9A/p@proxy.example:8080]"
    )
    assert "SECRET9A" not in red_b9_pfx and red_b9_pfx.startswith("prefix[")

    # 2. R20-P1-B9b wrapped secret at tail of 20-mirror line when `@` is on line 1.
    raw_b9_wrap_l1 = (
        "https://cat.example/?"
        + "&".join(f"m{i}=https://m{i}.example/p" for i in range(20))
        + "&p=https://user:SECRET9B@proxy\n.example:8080"
    )
    assert "SECRET9B" not in _redact_colab_secrets(raw_b9_wrap_l1)

    # 3. R20-P1-B11 fragment-wrapped continuations starting with `?` or `&`, preserving metrics.
    for raw_b11_f in (
        "https://app.example/#step\n?token=TOPSECRET1\nTOPSECRET2",
        "https://app.example/cb#foo=bar\n&access_token=TOPSECRET1\nTOPSECRET2",
    ):
        red_b11_f = _redact_colab_secrets(raw_b11_f)
        assert "TOPSECRET1" not in red_b11_f and "TOPSECRET2" not in red_b11_f, (
            raw_b11_f,
            red_b11_f,
        )
    assert "val_loss=0.42" in _redact_colab_secrets(
        "https://app.example/docs#section\nval_loss=0.42"
    )
    assert "val_loss=0.42" in _redact_colab_secrets("/cb#section=foo\nval_loss=0.42")

    # 4. R20-P1-B3 borderless SIMPLE/HORIZONTALS with CJK (display width != len), 1x/2x JSON, and rstrip.
    for style_nm, bx_r in (
        ("SIMPLE", rich_box.SIMPLE),
        ("HORIZONTALS", rich_box.HORIZONTALS),
    ):
        t_cjk = Table(width=40, box=bx_r)
        t_cjk.add_column("A", width=23)
        t_cjk.add_column("B")
        t_cjk.add_row("Authorization: Bearer 12345678901234567890", "中文peer1 peer2")
        raw_cjk = _render_r21(t_cjk, 40)
        red_cjk = _redact_colab_secrets(raw_cjk)
        assert "12345678901234567890" not in red_cjk and "peer2" in red_cjk, (
            style_nm,
            red_cjk,
        )
        assert "12345678901234567890" not in _redact_colab_secrets(
            json.dumps({"out": raw_cjk})
        )
        assert "12345678901234567890" not in _redact_colab_secrets(
            json.dumps({"out": json.dumps(raw_cjk)})
        )
        t_rs = Table(width=40, box=bx_r)
        t_rs.add_column("A", width=23)
        t_rs.add_column("B")
        t_rs.add_row(
            "Authorization: Bearer 12345678901234567890", "longpeer1 longpeer2"
        )
        raw_rs = "\n".join(ln.rstrip() for ln in _render_r21(t_rs, 40).splitlines())
        red_rs = _redact_colab_secrets(raw_rs)
        assert "12345678901234567890" not in red_rs and "longpeer2" in red_rs, (
            style_nm,
            red_rs,
        )

    # 5. R20-P1-B6 BaseException cleanup preserves pre_state_eps when `colab sessions` fails (`pre_entries is None`).
    sf_b6_be = tp_r21 / "r21_b6_baseexc.json"
    sf_b6_be.write_text(json.dumps({"peer": {"endpoint": "ep-B"}}), encoding="utf-8")
    sb_b6_be = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            state_file=str(sf_b6_be),
            session_name="",
            keep_alive=False,
            auto_proxy=False,
        ),
        tp_r21 / "wd_r21_b6_be",
    )

    def _run_b6_be(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if sub_args and sub_args[0] == "sessions":
            return subprocess.CompletedProcess(sub_args, 1, "", "network error")
        if sub_args and sub_args[0] == "new":
            s_arg = sub_args[sub_args.index("-s") + 1]
            sf_b6_be.write_text(
                json.dumps(
                    {"peer": {"endpoint": "ep-B"}, s_arg: {"endpoint": "ep-B"}}
                ),
                encoding="utf-8",
            )
            raise KeyboardInterrupt("aborted")
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    sb_b6_be._run_colab = _run_b6_be  # type: ignore[method-assign]
    try:
        with pytest.raises(KeyboardInterrupt):
            sb_b6_be._ensure_session()
        assert sb_b6_be._pending_stop_sessions == []
        assert sb_b6_be._session_endpoints == {}
    finally:
        sb_b6_be._finalizer.detach()

    # 6. R20-P1-B7 chunked >12 MiB `_upload_file` aborts before chunk 2 and `_cleanup_remote_parts` on rebind.
    sf_b7_ch = tp_r21 / "r21_b7_chunk.json"
    sf_b7_ch.write_text(json.dumps({"trial": {"endpoint": "ep-A"}}), encoding="utf-8")
    sb_b7_ch = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            state_file=str(sf_b7_ch),
            session_name="trial",
            keep_alive=False,
            auto_proxy=False,
        ),
        tp_r21 / "wd_r21_b7_ch",
    )
    sb_b7_ch._active_session = "trial"
    sb_b7_ch._owns_session = True
    sb_b7_ch._session_endpoints["trial"] = "ep-A"
    sb_b7_ch._record_bootstrap_ep_in_file("trial", True)
    big_bin = tp_r21 / "r21_b7_big.bin"
    big_bin.write_bytes(b"x" * (13 * 1024 * 1024))
    chunk_calls: list[list[str]] = []

    def _run_b7_ch(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        chunk_calls.append(list(sub_args))
        if sub_args and sub_args[0] == "upload":
            sf_b7_ch.write_text(
                json.dumps({"trial": {"endpoint": "ep-B"}}), encoding="utf-8"
            )
            return subprocess.CompletedProcess(sub_args, 0, "ok\n", "")
        return subprocess.CompletedProcess(sub_args, 0, "__RC_SKIP_UPLOAD__:0\n", "")

    sb_b7_ch._run_colab = _run_b7_ch  # type: ignore[method-assign]
    try:
        with pytest.raises(_SessionLostDuringBootstrapError):
            sb_b7_ch._upload_file("trial", big_bin, "/content/big.bin")
        assert [c[0] for c in chunk_calls] == ["upload"]
    finally:
        sb_b7_ch._finalizer.detach()


def test_r22_pragmatic_p1_regressions(tmp_path: Path) -> None:
    """R22 pragmatic P1 regressions: P1-R1, P1-R3, P1-R4, P1-B2, P1-B4..P1-B9."""
    import io
    import logging
    import subprocess

    from rich import box
    from rich.console import Console
    from rich.table import Table

    from researchclaw.experiment.colab_cli_sandbox import (
        _SessionLostDuringBootstrapError,
        _combine_colab_diag,
        _redact_colab_secrets,
    )

    def _render_r22(renderable: object, width: int) -> str:
        buf = io.StringIO()
        Console(
            file=buf, width=width, force_terminal=False, color_system=None
        ).print(renderable)
        return buf.getvalue()

    fake_bin = tmp_path / "fake_colab_r22"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    # ------------------------------------------------------------------
    # P1-R1: Timeout reconciliation preserves `pre_state_eps` across all 3 paths
    # ------------------------------------------------------------------
    sf_r1 = tmp_path / "r22_r1_sessions.json"
    sb_r1 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            state_file=str(sf_r1),
            session_name="trial",
            auto_proxy=False,
        ),
        tmp_path / "wd_r22_r1",
    )
    try:
        stopped_r1: list[str] = []
        sb_r1._stop_session_checked = lambda s, **_kw: (  # type: ignore[method-assign]
            stopped_r1.append(s),
            True,
        )[1]

        # (a) `pre_entries=[]`, `pre_state_eps={"m-existing"}`, owned post-check
        sb_r1._list_session_entries = lambda **_kw: [("trial", "m-existing", "T4")]  # type: ignore[method-assign]
        assert (
            sb_r1._reconcile_timed_out_allocation_unlocked(
                "trial", [], pre_state_eps={"m-existing"}
            )
            is False
        )
        assert stopped_r1 == []

        # (b) `pre_entries=None`, rotated session name, `pre_state_eps={"m-existing"}`
        sb_r1._list_session_entries = lambda **_kw: [("rc-rotated", "m-existing", "T4")]  # type: ignore[method-assign]
        assert (
            sb_r1._reconcile_timed_out_allocation_unlocked(
                "rc-rotated", None, pre_state_eps={"m-existing"}
            )
            is False
        )
        assert stopped_r1 == []

        # (c) orphan post-check `[("?", "m-existing", "T4")]` must not log `m-existing` as new orphan
        sb_r1._list_session_entries = lambda **_kw: [("?", "m-existing", "T4")]  # type: ignore[method-assign]
        orphan_msgs: list[str] = []

        class _CapHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                orphan_msgs.append(record.getMessage())

        cap_h = _CapHandler()
        sb_logger = logging.getLogger("researchclaw.experiment.colab_cli_sandbox")
        sb_logger.addHandler(cap_h)
        try:
            assert (
                sb_r1._reconcile_timed_out_allocation_unlocked(
                    "trial", [], pre_state_eps={"m-existing"}
                )
                is True
            )
        finally:
            sb_logger.removeHandler(cap_h)
        assert not any("m-existing" in m for m in orphan_msgs), orphan_msgs
    finally:
        sb_r1._finalizer.detach()

    # ------------------------------------------------------------------
    # P1-R3: `#access_token=` URL in Rich SQUARE table preserves next row ML metric
    # ------------------------------------------------------------------
    t_r3 = Table(box=box.SQUARE)
    t_r3.add_column("K")
    t_r3.add_column("V")
    t_r3.add_row("oauth", "https://colab.dev/cb#access_token=sample")
    t_r3.add_row("accuracy", "0.9437")
    out_r3 = _redact_colab_secrets(_render_r22(t_r3, 65))
    assert "sample" not in out_r3 and "0.9437" in out_r3, out_r3

    # ------------------------------------------------------------------
    # P1-R4: Borderless Rich table preserves rightmost column when `occupied[table_w - 1]` is True
    # ------------------------------------------------------------------
    for bstyle in (box.SIMPLE, box.SIMPLE_HEAD, box.HORIZONTALS):
        for width in (30, 34):
            t_r4 = Table(box=bstyle)
            t_r4.add_column("K")
            t_r4.add_column("V")
            t_r4.add_row(
                "hdr", "X-Goog-Colab-Token: tok_11111222223333344444_TAIL_SECRET"
            )
            raw_r4 = "\n".join(ln.rstrip() for ln in _render_r22(t_r4, width).splitlines())
            out_r4 = _redact_colab_secrets(raw_r4)
            assert (
                "TAIL_SECRET" not in out_r4
                and "444_TAIL_SECRET" not in out_r4
                and "1111122222" not in out_r4
            ), (bstyle, width, out_r4)

    # ------------------------------------------------------------------
    # P1-B2: Binding verifier captures immutable snapshot under `_session_lock`
    # ------------------------------------------------------------------
    sf_b2 = tmp_path / "r22_b2_sessions.json"
    sf_b2.write_text(json.dumps({"trial": {"endpoint": "m-old"}}), encoding="utf-8")
    sb_b2 = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            state_file=str(sf_b2),
            session_name="trial",
            auto_proxy=False,
        ),
        tmp_path / "wd_r22_b2",
    )
    try:
        sb_b2._active_session = "trial"
        sb_b2._owns_session = True
        sb_b2._session_endpoints["trial"] = "m-old"
        sb_b2._record_bootstrap_ep_in_file("trial", True)
        verifier_b2 = sb_b2._make_binding_verifier("trial")
        verifier_b2()

        # Reacquire `trial` as `m-new`: verifier MUST fail closed even though live map and state file agree.
        sb_b2._active_session = None
        sb_b2._active_session = "trial"
        sb_b2._session_endpoints["trial"] = "m-new"
        sf_b2.write_text(json.dumps({"trial": {"endpoint": "m-new"}}), encoding="utf-8")
        with pytest.raises(_SessionLostDuringBootstrapError):
            verifier_b2()

        # Flipping `_ephemeral_state_file` after snapshot MUST also fail closed.
        verifier_b2_eph = sb_b2._make_binding_verifier("trial")
        verifier_b2_eph()
        sb_b2._ephemeral_state_file = True
        with pytest.raises(_SessionLostDuringBootstrapError):
            verifier_b2_eph()
    finally:
        sb_b2._finalizer.detach()

    # P1-B2 end-to-end: `_execute_staged_dir` catches session close/reacquire between upload and exec.
    sf_b2_e2e = tmp_path / "r22_b2_e2e.json"
    sf_b2_e2e.write_text(json.dumps({"trial": {"endpoint": "m-old"}}), encoding="utf-8")
    sb_b2_e2e = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            state_file=str(sf_b2_e2e),
            session_name="trial",
            auto_proxy=False,
        ),
        tmp_path / "wd_r22_b2_e2e",
    )
    stage_b2 = tmp_path / "stage_b2"
    stage_b2.mkdir()
    (stage_b2 / "main.py").write_text("print('ok')\n", encoding="utf-8")
    b2_calls: list[list[str]] = []
    rebound_once = {"done": False}

    def _run_b2_e2e(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        b2_calls.append(list(sub_args))
        if sub_args and sub_args[0] == "upload":
            if not rebound_once["done"]:
                rebound_once["done"] = True
                # Simulate another caller closing `trial` (`m-old`) and reacquiring `trial` as `m-new`.
                sb_b2_e2e._active_session = None
                sb_b2_e2e._active_session = "trial"
                sb_b2_e2e._session_endpoints["trial"] = "m-new"
                sf_b2_e2e.write_text(
                    json.dumps({"trial": {"endpoint": "m-new"}}), encoding="utf-8"
                )
            return subprocess.CompletedProcess(sub_args, 0, "uploaded\n", "")
        if sub_args and sub_args[0] == "exec":
            return subprocess.CompletedProcess(
                sub_args, 0, "__RC_DONE__:0\n", ""
            )
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    sb_b2_e2e._active_session = "trial"
    sb_b2_e2e._owns_session = True
    sb_b2_e2e._session_setup_done = True
    sb_b2_e2e._session_endpoints["trial"] = "m-old"
    sb_b2_e2e._record_bootstrap_ep_in_file("trial", True)
    sb_b2_e2e._run_colab = _run_b2_e2e  # type: ignore[method-assign]
    try:
        sb_b2_e2e._execute_staged_dir(
            stage_b2,
            entry_point="main.py",
            timeout_sec=30,
            args=None,
            env_overrides=None,
        )
        # Attempt 0 uploaded to m-old, detected rebind before exec (so `exec` MUST NOT follow upload #1).
        first_up_idx = next(i for i, c in enumerate(b2_calls) if c and c[0] == "upload")
        assert first_up_idx + 1 >= len(b2_calls) or b2_calls[first_up_idx + 1][0] != "exec", b2_calls
    finally:
        sb_b2_e2e._finalizer.detach()

    # ------------------------------------------------------------------
    # P1-B4: `_combine_colab_diag` redacts raw streams before stripping indentation
    # ------------------------------------------------------------------
    t_b4 = Table(box=box.SIMPLE)
    t_b4.add_column("K")
    t_b4.add_column("V")
    t_b4.add_row("hdr", "Authorization: Bearer ya29.AuditSample1234")
    raw_b4 = _render_r22(t_b4, 40)
    assert "ya29.AuditSample1234" not in _combine_colab_diag(raw_b4, "", max_chars=2000)
    assert "ya29.AuditSample1234" not in _combine_colab_diag("", raw_b4, max_chars=2000)

    # ------------------------------------------------------------------
    # P1-B5: 3-column Rich SIMPLE table redacts wrapped auth/token while preserving `0.9437`
    # ------------------------------------------------------------------
    for hdr_val, sec_tok in (
        ("Authorization: Bearer ya29.AuditSample1234", "ya29.AuditSample1234"),
        ("X-Goog-Colab-Token: tok_1111122222_TAIL_SECRET", "TAIL_SECRET"),
    ):
        t_b5 = Table(box=box.SIMPLE)
        t_b5.add_column("Epoch")
        t_b5.add_column("Auth")
        t_b5.add_column("Loss")
        t_b5.add_row("1", hdr_val, "0.9437")
        out_b5 = _redact_colab_secrets(_render_r22(t_b5, 48))
        assert sec_tok not in out_b5 and "0.9437" in out_b5, (hdr_val, out_b5)

    # ------------------------------------------------------------------
    # P1-B6: `http.client.HTTPConnection` wire repr (`\r\n`) redacts all headers
    # ------------------------------------------------------------------
    wire_b6 = (
        "send: b'GET /api HTTP/1.1\\r\\nHost: colab.example\\r\\n"
        "Proxy-Authorization: Basic YWxpY2U6cGFzcw==\\r\\n"
        "X-Goog-Colab-Token: ya29.AUDIT_SAMPLE\\r\\n"
        "X-Colab-Runtime-Proxy-Token: rp_SECRET_999\\r\\n"
        'Authorization: Digest username="u", response="6629fae49393a05397450978507c4ef1"\\r\\n\\r\\n\''
    )
    out_b6 = _redact_colab_secrets(wire_b6)
    for sec_b6 in (
        "YWxpY2U6cGFzcw==",
        "ya29.AUDIT_SAMPLE",
        "rp_SECRET_999",
        "6629fae49393a05397450978507c4ef1",
    ):
        assert sec_b6 not in out_b6, (sec_b6, out_b6)

    # ------------------------------------------------------------------
    # P1-B7: 2-column Rich `Header | Value` tables across 4 box styles
    # ------------------------------------------------------------------
    for bstyle in (box.HEAVY_HEAD, box.SQUARE, box.ROUNDED, box.SIMPLE):
        t_b7 = Table(box=bstyle)
        t_b7.add_column("Header")
        t_b7.add_column("Value")
        t_b7.add_row("X-Goog-Colab-Token", "ya29.ExampleCredential")
        t_b7.add_row("X-Colab-Runtime-Proxy-Token", "rp_ProxySecret123")
        t_b7.add_row(
            "Authorization", 'Digest username="u", response="abcdef0123456789"'
        )
        t_b7.add_row(
            "Authorization", "Bearer ya29.AAAA_PART1_PART2_LEAKED_SECRET"
        )
        t_b7.add_row("Epoch", "1")
        t_b7.add_row("val_loss", "0.42")
        out_b7 = _redact_colab_secrets(_render_r22(t_b7, 60))
        for sec_b7 in (
            "ya29.ExampleCredential",
            "rp_ProxySecret123",
            "abcdef0123456789",
            "PART1",
            "PART2_LEAKED_SECRET",
        ):
            assert sec_b7 not in out_b7, (bstyle, sec_b7, out_b7)
        assert "Epoch" in out_b7 and "val_loss" in out_b7 and "0.42" in out_b7, (
            bstyle,
            out_b7,
        )

        # Trailing-colon header name in col 0 MUST NOT corrupt following row label `Epoch`.
        t_b7_colon = Table(box=bstyle)
        t_b7_colon.add_column("Header")
        t_b7_colon.add_column("Value")
        t_b7_colon.add_row("X-Goog-Colab-Token:", "ya29.ExampleCredential")
        t_b7_colon.add_row("Epoch", "1")
        out_b7_c = _redact_colab_secrets(_render_r22(t_b7_colon, 60))
        assert "ya29.ExampleCredential" not in out_b7_c and "Epoch" in out_b7_c

        # 3-col table with column header named `Authorization` MUST preserve `Loss` header and metric.
        t_b7_hdr = Table(box=bstyle)
        t_b7_hdr.add_column("Epoch")
        t_b7_hdr.add_column("Authorization")
        t_b7_hdr.add_column("Loss")
        t_b7_hdr.add_row("1", "Bearer ya29.AuditSample1234", "0.9437")
        out_b7_h = _redact_colab_secrets(_render_r22(t_b7_hdr, 48))
        assert (
            "ya29.AuditSample1234" not in out_b7_h
            and "Loss" in out_b7_h
            and "0.9437" in out_b7_h
        ), (bstyle, out_b7_h)

    # ------------------------------------------------------------------
    # P1-B8: Rich word-wrapped `Authorization: Basic <base64>` redaction & negative preservation
    # ------------------------------------------------------------------
    wrapped_basic = _render_r22("Authorization: Basic YWxpY2U6cGFzc3dvcmQ=", 30)
    assert wrapped_basic == "Authorization: Basic \nYWxpY2U6cGFzc3dvcmQ=\n"
    out_b8 = _redact_colab_secrets(wrapped_basic)
    assert "YWxpY2U6cGFzc3dvcmQ=" not in out_b8 and "[REDACTED]" in out_b8, repr(out_b8)
    assert (
        "YWxpY2U6cGFzc3dvcmQ="
        not in _redact_colab_secrets("Proxy-Authorization: Basic \nYWxpY2U6cGFzc3dvcmQ=\n")
    )
    assert (
        _redact_colab_secrets("Authorization: Basic \n0.9437\n")
        == "Authorization: Basic \n0.9437\n"
    )
    assert (
        _redact_colab_secrets("Authorization: Basic \nResNet50\n")
        == "Authorization: Basic \nResNet50\n"
    )

    # ------------------------------------------------------------------
    # P1-B9: Single-line OAuth redirect URL `#token=` redacted; non-URL `#token=512` preserved
    # ------------------------------------------------------------------
    out_b9 = _redact_colab_secrets(
        "Redirect: https://app.example/callback#token=sample_OAUTH123"
    )
    assert "sample_OAUTH123" not in out_b9 and "#token=[REDACTED]" in out_b9, out_b9
    assert _redact_colab_secrets("#token=512") == "#token=512"
    assert (
        _redact_colab_secrets(
            "See https://docs.example.com/guide#section=1 for info; #token=512"
        )
        == "See https://docs.example.com/guide#section=1 for info; #token=512"
    )

    # ------------------------------------------------------------------
    # Review-hardened regressions across P1-R1, P1-B2, P1-B5, P1-B7, and P1-B8
    # ------------------------------------------------------------------
    import base64
    import threading

    # P1-R1: Unknown endpoint `"?"` in `owned_post` still refuses stop when state file maps to `pre_state_eps`.
    sf_r1_unk = tmp_path / "r22_r1_unk.json"
    sf_r1_unk.write_text(
        json.dumps({"sessions": {"trial": {"endpoint": "m-existing"}}}),
        encoding="utf-8",
    )
    sb_r1_unk = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            state_file=str(sf_r1_unk),
            session_name="trial",
            auto_proxy=False,
        ),
        tmp_path / "wd_r22_r1_unk",
    )
    try:
        stopped_unk: list[str] = []
        sb_r1_unk._stop_session_checked = lambda s, **_kw: (  # type: ignore[method-assign]
            stopped_unk.append(s),
            True,
        )[1]
        sb_r1_unk._list_session_entries = lambda **_kw: [("trial", "?", "T4")]  # type: ignore[method-assign]
        assert (
            sb_r1_unk._reconcile_timed_out_allocation_unlocked(
                "trial", [], pre_state_eps={"m-existing"}
            )
            is False
        )
        assert stopped_unk == []
    finally:
        sb_r1_unk._finalizer.detach()

    # P1-B2: Real two-thread race (`close()` + reacquire to `m-new` mid-upload) caught before `exec`.
    sf_b2_thr = tmp_path / "r22_b2_thr.json"
    sf_b2_thr.write_text(
        json.dumps({"sessions": {"trial": {"endpoint": "m-old"}}}), encoding="utf-8"
    )
    sb_b2_thr = ColabCliSandbox(
        ColabCliConfig(
            colab_binary=str(fake_bin),
            state_file=str(sf_b2_thr),
            session_name="trial",
            auto_proxy=False,
            reuse_session=True,
        ),
        tmp_path / "wd_r22_b2_thr",
    )
    stage_b2_thr = tmp_path / "stage_b2_thr"
    stage_b2_thr.mkdir()
    (stage_b2_thr / "main.py").write_text("print('ok')\n", encoding="utf-8")
    up_started = threading.Event()
    rebound_ready = threading.Event()
    thr_calls: list[list[str]] = []

    def _run_b2_thr(sub_args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        thr_calls.append(list(sub_args))
        cmd = sub_args[0] if sub_args else ""
        if cmd == "upload":
            if not up_started.is_set():
                up_started.set()
                rebound_ready.wait(timeout=5.0)
            return subprocess.CompletedProcess(sub_args, 0, "uploaded\n", "")
        if cmd == "sessions":
            ep_now = json.loads(sf_b2_thr.read_text(encoding="utf-8"))["sessions"][
                "trial"
            ]["endpoint"]
            return subprocess.CompletedProcess(sub_args, 0, f"trial  {ep_now}  T4\n", "")
        return subprocess.CompletedProcess(sub_args, 0, "", "")

    sb_b2_thr._active_session = "trial"
    sb_b2_thr._owns_session = True
    sb_b2_thr._session_setup_done = True
    sb_b2_thr._session_endpoints["trial"] = "m-old"
    sb_b2_thr._record_bootstrap_ep_in_file("trial", True)
    sb_b2_thr._run_colab = _run_b2_thr  # type: ignore[method-assign]
    sb_b2_thr._stop_session_checked = lambda _s, **_kw: True  # type: ignore[method-assign]
    try:
        worker = threading.Thread(
            target=lambda: sb_b2_thr._execute_staged_dir(
                stage_b2_thr,
                entry_point="main.py",
                timeout_sec=30,
                args=None,
                env_overrides=None,
            )
        )
        worker.start()
        assert up_started.wait(timeout=5.0)
        sb_b2_thr.close()
        sf_b2_thr.write_text(
            json.dumps({"sessions": {"trial": {"endpoint": "m-new"}}}),
            encoding="utf-8",
        )
        with sb_b2_thr._session_lock:
            sb_b2_thr._active_session = "trial"
            sb_b2_thr._owns_session = True
            sb_b2_thr._session_setup_done = True
            sb_b2_thr._session_endpoints["trial"] = "m-new"
            sb_b2_thr._record_bootstrap_ep_in_file("trial", True)
        rebound_ready.set()
        worker.join(timeout=10.0)
        assert not worker.is_alive()
        first_up_thr = next(i for i, c in enumerate(thr_calls) if c and c[0] == "upload")
        assert first_up_thr + 1 >= len(thr_calls) or thr_calls[first_up_thr + 1][0] != "exec", thr_calls
    finally:
        sb_b2_thr._finalizer.detach()

    # P1-B5 + P1-B7: 3-col wrapped Loss col + wrap before `:` (`X-Colab-Runtime-Proxy-Token\n: rp_...`)
    for bstyle_w in (box.SQUARE, box.SIMPLE, box.HEAVY_HEAD, box.ROUNDED):
        t_wl = Table(box=bstyle_w)
        t_wl.add_column("Epoch")
        t_wl.add_column("Auth", overflow="fold")
        t_wl.add_column("Loss", overflow="fold")
        t_wl.add_row(
            "1",
            "X-Goog-Colab-Token: tok_1111122222_TAIL_SECRET",
            "0.9437 best_epoch_value",
        )
        out_wl = _redact_colab_secrets(_render_r22(t_wl, 52))
        assert (
            "tok_1111122222" not in out_wl
            and "TAIL_SECRET" not in out_wl
            and "0.9437" in out_wl
            and "best_epoch_value" in out_wl
        ), (bstyle_w, out_wl)

    for bstyle_c in (box.SIMPLE, box.SIMPLE_HEAD, box.HORIZONTALS):
        t_colon_wrap = Table(box=bstyle_c)
        t_colon_wrap.add_column("Epoch")
        t_colon_wrap.add_column("Auth", overflow="fold")
        t_colon_wrap.add_column("Loss")
        t_colon_wrap.add_row(
            "1", "X-Colab-Runtime-Proxy-Token: rp_1111122222_TAIL_SECRET", "0.9437"
        )
        out_cw = _redact_colab_secrets(_render_r22(t_colon_wrap, 48))
        assert (
            "rp_1111122222" not in out_cw
            and "TAIL_SECRET" not in out_cw
            and "0.9437" in out_cw
        ), (bstyle_c, out_cw)

    # P1-B7: 2-col default HEAVY_HEAD header `Authorization | Loss` preserves `Loss`,
    # while `show_header=False, show_lines=True` still redacts secrets.
    t_hh_hdr = Table(box=box.HEAVY_HEAD)
    t_hh_hdr.add_column("Authorization")
    t_hh_hdr.add_column("Loss")
    t_hh_hdr.add_row("none", "0.9437")
    raw_hh_hdr = _render_r22(t_hh_hdr, 40)
    for payload_hh in (
        raw_hh_hdr,
        json.dumps({"out": raw_hh_hdr}),
        json.dumps({"outer": json.dumps({"out": raw_hh_hdr})}),
    ):
        out_hh = _redact_colab_secrets(payload_hh)
        assert "Loss" in out_hh and "0.9437" in out_hh, out_hh

    t_nohdr = Table(box=box.HEAVY_HEAD, show_header=False, show_lines=True)
    t_nohdr.add_row("Authorization", "Bearer ya29.NOHDR_SECRET")
    t_nohdr.add_row("X-Goog-Colab-Token", "tok_NOHDR_SECRET")
    assert "NOHDR_SECRET" not in _redact_colab_secrets(_render_r22(t_nohdr, 44))

    # P1-B7: `box.MINIMAL` 2-col (`raw`, 1x/2x JSON, `.rstrip()`) & 3-col continuation rows
    for w_min in (32, 44):
        t_min = Table(box=box.MINIMAL)
        t_min.add_column("Header", overflow="fold")
        t_min.add_column("Value", overflow="fold")
        t_min.add_row("X-Goog-Colab-Token", "ya29.ExampleCredentialPart1Part2TAIL")
        t_min.add_row("X-Colab-Runtime-Proxy-Token", "rp_ProxySecret1234567890_TAIL")
        t_min.add_row(
            "Authorization", 'Digest username="u", response="abcdef0123456789"'
        )
        t_min.add_row("Authorization", "Bearer ya29.PART1_MIDDLE_PART2_LEAKED_SECRET")
        t_min.add_row("Proxy-Authorization", "Basic YWxpY2U6cGFzc3dvcmQ=")
        t_min.add_row("val_loss", "0.9437")
        raw_min = _render_r22(t_min, w_min)
        for payload_min in (
            raw_min,
            raw_min.rstrip(),
            json.dumps({"out": raw_min}),
            json.dumps({"outer": json.dumps({"out": raw_min})}),
        ):
            out_min = _redact_colab_secrets(payload_min)
            for lk_min in (
                "ExampleCredential",
                "Part2TAIL",
                "ProxySecret",
                "abcdef0123456789",
                "LEAKED_SECRET",
                "YWxpY2U6",
            ):
                assert lk_min not in out_min, (w_min, lk_min, out_min)
            assert "0.9437" in out_min, (w_min, out_min)

    t_min3 = Table(box=box.MINIMAL)
    t_min3.add_column("Epoch")
    t_min3.add_column("Auth", overflow="fold")
    t_min3.add_column("Loss")
    t_min3.add_row("1", "X-Goog-Colab-Token: tok_1111122222_TAIL_SECRET", "0.9437")
    out_min3 = _redact_colab_secrets(_render_r22(t_min3, 44))
    assert (
        "tok_1111122222" not in out_min3
        and "TAIL_SECRET" not in out_min3
        and "0.9437" in out_min3
    ), out_min3

    # P1-B8: Width-20 no-space wrap, width-18 double wrap, 3-line long Basic wrap, & prose preservation
    long_b64 = base64.b64encode(b"alice:super_secret_long_password_12345").decode()
    for raw_b8_case in (
        _render_r22("Authorization: Basic YWxpY2U6cGFzc3dvcmQ=", 20),
        _render_r22("Authorization: Basic YWxpY2U6cGFzc3dvcmQ=", 18),
        _render_r22(f"Authorization: Basic {long_b64}", 30),
        _render_r22(f"Proxy-Authorization: Basic {long_b64}", 30),
        json.dumps({"out": _render_r22("Authorization: Basic YWxpY2U6cGFzc3dvcmQ=", 20)}),
        json.dumps({"out": _render_r22(f"Authorization: Basic {long_b64}", 30)}),
    ):
        out_b8_case = _redact_colab_secrets(raw_b8_case)
        for lk_b8 in ("YWxpY2U6", "cGFzc3dvcmQ=", long_b64[:12], long_b64[-12:]):
            assert lk_b8 not in out_b8_case, (raw_b8_case, lk_b8, out_b8_case)
        assert "[REDACTED]" in out_b8_case, out_b8_case

    out_b8_prose = _redact_colab_secrets(
        "Authorization: Basic \nYWxpY2U6cGFzcw\nFinished\n0.9437\n"
    )
    assert (
        "YWxpY2U6cGFzcw" not in out_b8_prose
        and "Finished" in out_b8_prose
        and "0.9437" in out_b8_prose
    ), out_b8_prose


def test_r23_p1_rich_wrapped_col_minimal_single_row_and_wrapped_basic() -> None:
    """R23 P1 regressions: wrapped paired-key peer columns (P1-1), MINIMAL continuation & 1-row/show_lines tables (P1-4), and wrapped Authorization: Basic (P1-6)."""
    import io
    from rich import box
    from rich.console import Console
    from rich.table import Table

    from researchclaw.experiment.colab_cli_sandbox import _redact_colab_secrets

    def _render_tbl(
        cols: list[str],
        rows: list[tuple[str, ...]],
        box_style: box.Box,
        width: int,
        *,
        show_lines: bool = False,
        overflow: str = "ellipsis",
    ) -> str:
        buf = io.StringIO()
        c = Console(file=buf, width=width, force_terminal=False, color_system=None)
        t = Table(box=box_style, show_lines=show_lines)
        for col in cols:
            t.add_column(col, overflow=overflow)
        for row in rows:
            t.add_row(*row)
        c.print(t)
        return buf.getvalue()

    def _assert_variants(
        label: str,
        raw: str,
        *,
        forbidden: tuple[str, ...],
        required: tuple[str, ...],
    ) -> None:
        for kind, payload in (
            ("raw", raw),
            ("1x", json.dumps({"stderr": raw})),
            ("1x_utf8", json.dumps({"stderr": raw}, ensure_ascii=False)),
            ("2x", json.dumps({"outer": json.dumps({"stderr": raw})})),
        ):
            out = _redact_colab_secrets(payload)
            for sec in forbidden:
                assert sec not in out, (label, kind, sec, out)
            for keep in required:
                assert keep in out, (label, kind, keep, out)
            assert _redact_colab_secrets(out) == out, (label, kind, "not idempotent", out)

    # ------------------------------------------------------------------
    # P1-1: Wrapped self-contained header in 3-col and 2-col tables across all 5 styles
    # ------------------------------------------------------------------
    styles_p1 = (
        ("SIMPLE", box.SIMPLE),
        ("SQUARE", box.SQUARE),
        ("HEAVY_HEAD", box.HEAVY_HEAD),
        ("ROUNDED", box.ROUNDED),
        ("MINIMAL", box.MINIMAL),
    )
    for sname, bstyle in styles_p1:
        raw_3c = _render_tbl(
            ["Stage", "Auth", "Loss"],
            [
                (
                    "distributed validation epoch",
                    "X-Goog-Colab-Token: gcp9A2pRs7wF3xJ8",
                    "validation loss 0.9437",
                )
            ],
            bstyle,
            72,
        )
        _assert_variants(
            f"P1-1 3-col {sname}",
            raw_3c,
            forbidden=("gcp9A2pRs7wF3xJ8",),
            required=("validation loss", "0.9437"),
        )
        raw_2c = _render_tbl(
            ["Auth", "Loss"],
            [
                (
                    "X-Goog-Colab-Token: gcp9A2pRs7wF3xJ8",
                    "validation loss summary 0.9437",
                )
            ],
            bstyle,
            52,
        )
        _assert_variants(
            f"P1-1 2-col {sname}",
            raw_2c,
            forbidden=("gcp9A2pRs7wF3xJ8",),
            required=("validation loss summary", "0.9437"),
        )
        # Positive controls: paired 2-col `Header | Value` tables (with and without trailing colons)
        for ctrl_rows, ctrl_forb, ctrl_req in (
            (
                [("X-Goog-Colab-Token:", "tok1"), ("X-Other-Header:", "val2")],
                ("tok1",),
                ("val2",),
            ),
            (
                [("X-Goog-Colab-Token", "tok1"), ("X-Other-Header", "val2")],
                ("tok1",),
                ("val2",),
            ),
            (
                [
                    ("X-Goog-Colab-Token", "ya29.ExampleCredential"),
                    ("X-Other-Header", "val2"),
                ],
                ("ya29.ExampleCredential",),
                ("val2",),
            ),
            (
                [
                    ("X-Goog-Colab-Token:", "tok_SECRET_MIXED_123"),
                    ("HTTP2", "enabled"),
                ],
                ("tok_SECRET_MIXED_123",),
                ("HTTP2", "enabled"),
            ),
            (
                [
                    ("X-Goog-Colab-Token:", "tok_SECRET_MIXED_123"),
                    ("X-Api-V2", "public_v2"),
                ],
                ("tok_SECRET_MIXED_123",),
                ("X-Api-V2", "public_v2"),
            ),
            (
                [
                    ("X-Goog-Colab-Token:", "tok_SECRET_MIXED_123"),
                    ("step_1", "val_loss 0.42"),
                ],
                ("tok_SECRET_MIXED_123",),
                ("step_1", "val_loss 0.42"),
            ),
            (
                [
                    ("X-Goog-Colab-Token:", "tok_SECRET_MIXED_123"),
                    ("v2.0", "release"),
                ],
                ("tok_SECRET_MIXED_123",),
                ("v2.0", "release"),
            ),
        ):
            raw_ctrl = _render_tbl(["Header", "Value"], ctrl_rows, bstyle, 72)
            _assert_variants(
                f"P1-1 ctrl {sname} {ctrl_rows[0][0]} {ctrl_rows[1][0]}",
                raw_ctrl,
                forbidden=ctrl_forb,
                required=ctrl_req,
            )
        # 2-col wrapped short all-alpha token & 3-col paired trailing-colon (`step1`/`step2`)
        raw_2c_alpha = _render_tbl(
            ["Auth", "Loss"],
            [("X-Goog-Colab-Token: mysecrettoken", "validation loss summary 0.9437")],
            bstyle,
            52,
        )
        _assert_variants(
            f"P1-1 2-col alpha {sname}",
            raw_2c_alpha,
            forbidden=("mysecrettoken",),
            required=("validation loss summary", "0.9437"),
        )
        raw_3c_paired = _render_tbl(
            ["Stage", "Header", "Value"],
            [
                ("step1", "X-Goog-Colab-Token:", "tok_SECRET_PAIRED_3COL"),
                ("step2", "X-Other-Header", "val_KEEP_ME_3COL"),
            ],
            bstyle,
            72,
        )
        _assert_variants(
            f"P1-1 3-col paired {sname}",
            raw_3c_paired,
            forbidden=("tok_SECRET_PAIRED_3COL",),
            required=("X-Other-Header", "val_KEEP_ME_3COL"),
        )

    raw_bearer_3c = _render_tbl(
        ["Stage", "Auth", "Loss"],
        [
            (
                "distributed validation epoch",
                "Authorization: Bearer gcp9A2pRs7wF3xJ8",
                "validation loss 0.9437",
            )
        ],
        box.SIMPLE,
        60,
    )
    _assert_variants(
        "P1-1 3-col SIMPLE Bearer w=60",
        raw_bearer_3c,
        forbidden=("gcp9A2pRs7wF3xJ8",),
        required=("validation loss", "0.9437"),
    )

    # ------------------------------------------------------------------
    # P1-4: Physical MINIMAL blank-col-0 continuations (4a) + 1-row/show_lines=True tables (4b)
    # ------------------------------------------------------------------
    for mname, mstyle in (
        ("MINIMAL", box.MINIMAL),
        ("MINIMAL_HEAVY_HEAD", box.MINIMAL_HEAVY_HEAD),
        ("MINIMAL_DOUBLE_HEAD", box.MINIMAL_DOUBLE_HEAD),
    ):
        for ov in ("ellipsis", "fold"):
            raw_4a = _render_tbl(
                ["#", "Auth", "Metric"],
                [
                    (
                        "1",
                        "X-Goog-Colab-Token: tok_1111122222_TAIL_SECRET",
                        "0.9437 best_epoch_value",
                    )
                ],
                mstyle,
                52,
                overflow=ov,
            )
            _assert_variants(
                f"P1-4a {mname} {ov}",
                raw_4a,
                forbidden=("tok_1111122222", "TAIL_", "ECRET"),
                required=("0.9437", "best_epoch_value"),
            )
            raw_4a_rstrip = "\n".join(ln.rstrip() for ln in raw_4a.splitlines()) + "\n"
            _assert_variants(
                f"P1-4a {mname} {ov} rstrip",
                raw_4a_rstrip,
                forbidden=("tok_1111122222", "TAIL_", "ECRET"),
                required=("0.9437", "best_epoch_value"),
            )

    for sname4b, bstyle4b in (
        ("SIMPLE", box.SIMPLE),
        ("SIMPLE_HEAD", box.SIMPLE_HEAD),
        ("HORIZONTALS", box.HORIZONTALS),
        ("MINIMAL", box.MINIMAL),
        ("MINIMAL_HEAVY_HEAD", box.MINIMAL_HEAVY_HEAD),
        ("MINIMAL_DOUBLE_HEAD", box.MINIMAL_DOUBLE_HEAD),
    ):
        raw_1row = _render_tbl(
            ["Header", "Value"],
            [("X-Goog-Colab-Token", "tok_SINGLE_ROW_SECRET_999")],
            bstyle4b,
            80,
        )
        _assert_variants(
            f"P1-4b 1-row {sname4b}",
            raw_1row,
            forbidden=("tok_SINGLE_ROW_SECRET_999",),
            required=("Header", "Value"),
        )
        raw_sl1 = _render_tbl(
            ["Header", "Value"],
            [
                ("X-Goog-Colab-Token", "tok_SINGLE_ROW_SECRET_999"),
                ("Other", "ok"),
            ],
            bstyle4b,
            80,
            show_lines=True,
        )
        _assert_variants(
            f"P1-4b show_lines r1 {sname4b}",
            raw_sl1,
            forbidden=("tok_SINGLE_ROW_SECRET_999",),
            required=("Other", "ok"),
        )
        raw_sl2 = _render_tbl(
            ["Header", "Value"],
            [
                ("Other", "ok"),
                ("X-Goog-Colab-Token", "tok_ROW2_SECRET_999"),
            ],
            bstyle4b,
            80,
            show_lines=True,
        )
        _assert_variants(
            f"P1-4b show_lines r2 {sname4b}",
            raw_sl2,
            forbidden=("tok_ROW2_SECRET_999",),
            required=("Other", "ok"),
        )
        raw_sl2_rstrip = "\n".join(ln.rstrip() for ln in raw_sl2.splitlines()) + "\n"
        _assert_variants(
            f"P1-4b show_lines r2 rstrip {sname4b}",
            raw_sl2_rstrip + "\n  Done.\nTraining finished with validation loss 0.42\n",
            forbidden=("tok_ROW2_SECRET_999",),
            required=("Other", "ok", "Done.", "Training finished with validation loss 0.42"),
        )
        # Post-table prose immediately after 1-row table MUST remain intact and not break redaction.
        _assert_variants(
            f"P1-4b 1-row+prose {sname4b}",
            raw_1row + "Training finished with validation loss 0.42\n",
            forbidden=("tok_SINGLE_ROW_SECRET_999",),
            required=("Training finished with validation loss 0.42",),
        )

    # Negative controls: standalone non-table prose containing `│` or `────────` stays untouched.
    for neg_prose in (
        "epoch 1 │ val_loss=0.42\n",
        "────────\nstatus ok\n",
        "epoch 1 │ val_loss=0.42\n────────\nstatus ok\n",
    ):
        assert _redact_colab_secrets(neg_prose) == neg_prose, neg_prose

    # ------------------------------------------------------------------
    # P1-6: Console-wrapped `Authorization`/`Proxy-Authorization: Basic` across widths 20..80 (raw, 1x, 2x JSON)
    # ------------------------------------------------------------------
    def _render_console_line(msg: str, width: int) -> str:
        buf = io.StringIO()
        Console(file=buf, width=width, force_terminal=False, color_system=None).print(msg)
        return buf.getvalue()

    proxy_tunnel_raw = _render_console_line(
        "Colab proxy tunnel failed while sending authenticated request Authorization: Basic YWxpY2U6c3VwZXJzZWNyZXQxMjM=",
        80,
    )
    _assert_variants(
        "P1-6 proxy tunnel w=80",
        proxy_tunnel_raw,
        forbidden=("YWxpY2U6c3VwZXJzZWNyZXQxMjM=", "YWxp", "c3Vw", "MjM="),
        required=("Basic", "[REDACTED]"),
    )

    for hdr_name in ("Authorization", "Proxy-Authorization"):
        msg_p6 = f"Request failed with {hdr_name}: Basic YWxpY2U6c3VwZXJzZWNyZXQxMjM="
        for w_p6 in range(20, 81):
            raw_p6 = _render_console_line(msg_p6, w_p6)
            _assert_variants(
                f"P1-6 {hdr_name} w={w_p6}",
                raw_p6,
                forbidden=("YWxp", "c3Vw", "ZXQx", "MjM="),
                required=("Basic", "[REDACTED]"),
            )
        # Double-equals padding (`==`) wrapped across line boundary (`w=27`)
        raw_p6_eq2 = _render_console_line(
            f"Request failed with {hdr_name}: Basic YWxpY2U6c3VwZXJzZWNyZXQxMg==",
            27,
        )
        _assert_variants(
            f"P1-6 {hdr_name} eq2 split w=27",
            raw_p6_eq2,
            forbidden=("YWxp", "c3Vw", "ZXQxMg", "="),
            required=("Basic", "[REDACTED]"),
        )

    # Hard-wrapped inside Base64 token, split `=\n=`, escaped tab, and next-line prose preservation
    _assert_variants(
        "P1-6 hard-wrap mid-token",
        "Authorization: Basic YWxpY2U6c3Vw\nZXJzZWNyZXQxMg==",
        forbidden=("YWxp", "ZXJz", "Mg=="),
        required=("Basic", "[REDACTED]"),
    )
    _assert_variants(
        "P1-6 escaped tab",
        "Authorization:\t\nBasic\tYWxpY2U6c3VwZXJzZWNyZXQxMjM=",
        forbidden=("YWxp", "c3Vw", "MjM="),
        required=("Basic", "[REDACTED]"),
    )
    _assert_variants(
        "P1-6 single-line Basic preserves next-line word",
        "Authorization: Basic YWxpY2U6c3VwZXJzZWNyZXQx\nStep",
        forbidden=("YWxp", "c3Vw"),
        required=("Basic", "[REDACTED]", "Step"),
    )

    # Negative controls: benign `Basic` phrases and non-token line after `Authorization: Basic\n`
    for neg_b6 in (
        "Basic ResNet50",
        "Basic auth failed",
        "Authorization: Basic\nval_loss=0.1234",
        "Proxy-Authorization: Basic\nval_loss=0.1234",
        "Authorization:\nBasic ResNet50",
        "Authorization:\nBasic auth failed",
    ):
        for payload_neg in (
            neg_b6,
            json.dumps({"stderr": neg_b6}),
            json.dumps({"outer": json.dumps({"stderr": neg_b6})}),
        ):
            assert _redact_colab_secrets(payload_neg) == payload_neg, payload_neg


def test_r24_auth_tab_borderless_fold_grouped_cowrap_and_trailing_prose() -> None:
    """Round 24 B3/B1a/B1b/B1c/B2 redaction regressions and negative controls."""
    import io

    from rich import box
    from rich.console import Console
    from rich.table import Table

    from researchclaw.experiment.colab_cli_sandbox import _redact_colab_secrets

    def _assert_variants(
        label: str,
        raw: str,
        *,
        forbidden: tuple[str, ...],
        required: tuple[str, ...],
    ) -> None:
        for kind, payload in (
            ("raw", raw),
            ("1x", json.dumps({"stderr": raw})),
            ("1x_utf8", json.dumps({"stderr": raw}, ensure_ascii=False)),
            ("2x", json.dumps({"outer": json.dumps({"stderr": raw})})),
        ):
            out = _redact_colab_secrets(payload)
            for sec in forbidden:
                assert sec not in out, (label, kind, sec, out)
            for keep in required:
                assert keep in out, (label, kind, keep, out)
            assert _redact_colab_secrets(out) == out, (label, kind, "not idempotent", out)

    # ------------------------------------------------------------------
    # B3: `_AUTH_HEADER_RE` handles escaped horizontal tabs (`\t` / `\\t`) in raw, 1x, 2x JSON
    # ------------------------------------------------------------------
    for hdr_name in ("Authorization", "Proxy-Authorization"):
        _assert_variants(
            f"B3 {hdr_name} Basic+tab",
            f"{hdr_name}: Basic\tYWxpY2U6c3VwZXJzZWNyZXQxMjM=",
            forbidden=("YWxpY2U6c3VwZXJzZWNyZXQxMjM=", "YWxp", "MjM="),
            required=("Basic", "[REDACTED]"),
        )
        _assert_variants(
            f"B3 {hdr_name} Bearer+tab",
            f"{hdr_name}: Bearer\ttok_r24_bearer_secret_987654",
            forbidden=("tok_r24_bearer_secret_987654",),
            required=("Bearer", "[REDACTED]"),
        )
        _assert_variants(
            f"B3 {hdr_name} tab+Bearer+tab",
            f"{hdr_name}:\tBearer\ttok_r24_tab_bearer_secret_1234",
            forbidden=("tok_r24_tab_bearer_secret_1234",),
            required=("Bearer", "[REDACTED]"),
        )
        _assert_variants(
            f"B3 {hdr_name} tab-colon-tab Basic",
            f"{hdr_name}\t:\tBasic\tYWxpY2U6c3VwZXJzZWNyZXQxMjM=",
            forbidden=("YWxpY2U6c3VwZXJzZWNyZXQxMjM=",),
            required=("Basic", "[REDACTED]"),
        )
        for neg_b3 in (
            f"{hdr_name}: Basic\t\nval_loss=0.1234",
            f"{hdr_name}:\tBasic\t\nval_loss=0.1234",
        ):
            for payload_neg in (
                neg_b3,
                json.dumps({"stderr": neg_b3}),
                json.dumps({"outer": json.dumps({"stderr": neg_b3})}),
            ):
                assert _redact_colab_secrets(payload_neg) == payload_neg, (
                    neg_b3,
                    payload_neg,
                )

    # ------------------------------------------------------------------
    # B1a: 2-col borderless `Auth | Loss` 3-line fold (`e3pJh5Wb0dCsY`) + `val_loss=0.12` intact
    # ------------------------------------------------------------------
    tok_b1a = "eyJhbGciOiJIUzI1NiJ97vKe3pJh5Wb0dCsY"
    for bname, bstyle in (
        ("SIMPLE", box.SIMPLE),
        ("SIMPLE_HEAD", box.SIMPLE_HEAD),
        ("HORIZONTALS", box.HORIZONTALS),
    ):
        for hdr_pref in ("Authorization: Bearer ", "X-Goog-Colab-Token: "):
            for rows_a in (
                [(hdr_pref + tok_b1a, "epoch_0001\nstep_00100\nval_loss=0")],
                [
                    (hdr_pref + tok_b1a, "epoch_0001\nstep_00100\nval_loss=0"),
                    ("val_loss=0.12", "0.11"),
                ],
            ):
                tbl = Table(box=bstyle)
                tbl.add_column("Auth", width=23, overflow="fold")
                tbl.add_column("Loss", width=10, overflow="fold")
                for row_vals in rows_a:
                    tbl.add_row(*row_vals)
                buf = io.StringIO()
                Console(file=buf, width=42, force_terminal=False).print(tbl)
                raw_a = buf.getvalue()
                req_a = (
                    ("epoch_0001", "val_loss=0.12", "0.11")
                    if len(rows_a) == 2
                    else ("epoch_0001", "step_00100")
                )
                _assert_variants(
                    f"B1a {bname} {hdr_pref[:6]} n={len(rows_a)}",
                    raw_a,
                    forbidden=("e3pJh5Wb0dCsY", "eyJhbGciOi", "7vKe3p"),
                    required=req_a,
                )
                raw_a_rstrip = "\n".join(ln.rstrip() for ln in raw_a.splitlines()) + "\n"
                _assert_variants(
                    f"B1a rstrip {bname} {hdr_pref[:6]} n={len(rows_a)}",
                    raw_a_rstrip,
                    forbidden=("e3pJh5Wb0dCsY", "eyJhbGciOi", "7vKe3p"),
                    required=req_a,
                )
        # Wide-header negative control: unwrapped adjacent row word stays intact.
        tbl_wh = Table(box=bstyle)
        tbl_wh.add_column("Very_Long_Authorization_Column_Header_Name")
        tbl_wh.add_column("Loss")
        tbl_wh.add_row("Authorization: Bearer tok_r24_1234", "0.11")
        tbl_wh.add_row("foobar", "0.12")
        buf_wh = io.StringIO()
        Console(file=buf_wh, width=80, force_terminal=False).print(tbl_wh)
        _assert_variants(
            f"B1a wide-hdr ctrl {bname}",
            buf_wh.getvalue(),
            forbidden=("tok_r24_1234",),
            required=("foobar", "0.12"),
        )

    # ------------------------------------------------------------------
    # B1b: 3-col grouped `Stage | Header | Value` at width 120 preserves single-word HTTP headers
    # ------------------------------------------------------------------
    for bname, bstyle in (
        ("SQUARE", box.SQUARE),
        ("ROUNDED", box.ROUNDED),
        ("HEAVY_HEAD", box.HEAVY_HEAD),
        ("MINIMAL", box.MINIMAL),
        ("SIMPLE", box.SIMPLE),
    ):
        for expand_b in (False, True):
            for hdr_b in (
                "Host",
                "Accept",
                "Origin",
                "Server",
                "Connection",
                "Cookie",
                "HTTP2",
            ):
                tbl_b = Table(box=bstyle, expand=expand_b)
                tbl_b.add_column("Stage")
                tbl_b.add_column("Header")
                tbl_b.add_column("Value")
                tbl_b.add_row("train", "X-Goog-Colab-Token:", "tok_SECRET_R24_B1B")
                tbl_b.add_row("", hdr_b, "val_ok_b1b")
                buf_b = io.StringIO()
                Console(file=buf_b, width=120, force_terminal=False).print(tbl_b)
                _assert_variants(
                    f"B1b {bname} expand={expand_b} {hdr_b}",
                    buf_b.getvalue(),
                    forbidden=("tok_SECRET_R24_B1B",),
                    required=("train", hdr_b, "val_ok_b1b"),
                )

    # Positive control: wrapped 3-col `Stage | Auth | Loss` tables still redact token and preserve Loss.
    for bname, bstyle in (("SQUARE", box.SQUARE), ("SIMPLE", box.SIMPLE)):
        for auth_val, w_w3 in (
            ("X-Goog-Colab-Token: gcp9A2pRs7wF3xJ8", 72),
            ("Authorization: Bearer gcp9A2pRs7wF3xJ8", 60),
        ):
            tbl_w3 = Table(box=bstyle)
            tbl_w3.add_column("Stage")
            tbl_w3.add_column("Auth")
            tbl_w3.add_column("Loss")
            tbl_w3.add_row(
                "distributed validation epoch",
                auth_val,
                "validation loss 0.9437",
            )
            buf_w3 = io.StringIO()
            Console(file=buf_w3, width=w_w3, force_terminal=False).print(tbl_w3)
            _assert_variants(
                f"B1b wrapped 3-col {bname} {auth_val[:6]}",
                buf_w3.getvalue(),
                forbidden=("gcp9A2pRs7wF3xJ8",),
                required=("validation loss", "0.9437"),
            )

    # ------------------------------------------------------------------
    # B1c: 3-col `Stage | Header | Value` co-wrap (`Stage` + `Value`) + `("eval", "", "val_loss=0.1234")` control
    # ------------------------------------------------------------------
    for bname, bstyle in (
        ("SQUARE", box.SQUARE),
        ("SIMPLE", box.SIMPLE),
        ("MINIMAL", box.MINIMAL),
    ):
        for hdr_lbl in ("X-Goog-Colab-Token:", "X-Goog-Colab-Token"):
            for stage_txt in ("train_stage_alpha_beta", "train_stage_long"):
                tbl_c = Table(box=bstyle)
                tbl_c.add_column("Stage", width=10, overflow="fold")
                tbl_c.add_column("Header", overflow="fold")
                tbl_c.add_column("Value", width=20, overflow="fold")
                tbl_c.add_row(
                    stage_txt,
                    hdr_lbl,
                    "AbCdEfGhIjKlMnOpQrSt7vKe3pJh5Wb0dCsY",
                )
                tbl_c.add_row("eval", "", "val_loss=0.1234")
                buf_c = io.StringIO()
                Console(file=buf_c, width=60, force_terminal=False).print(tbl_c)
                raw_c = buf_c.getvalue()
                _assert_variants(
                    f"B1c {bname} {hdr_lbl} {stage_txt}",
                    raw_c,
                    forbidden=("AbCdEfGhIjKlMnOpQrSt", "7vKe3pJh5Wb0dCsY"),
                    required=("eval", "val_loss=0.1234"),
                )
                raw_c_rstrip = "\n".join(ln.rstrip() for ln in raw_c.splitlines()) + "\n"
                _assert_variants(
                    f"B1c rstrip {bname} {hdr_lbl} {stage_txt}",
                    raw_c_rstrip,
                    forbidden=("AbCdEfGhIjKlMnOpQrSt", "7vKe3pJh5Wb0dCsY"),
                    required=("eval", "val_loss=0.1234"),
                )
            # Negative control: non-wrapped row followed by `("eval", "", "val_loss=0.1234")`.
            tbl_cn = Table(box=bstyle)
            tbl_cn.add_column("Stage")
            tbl_cn.add_column("Header")
            tbl_cn.add_column("Value")
            tbl_cn.add_row("train_run", hdr_lbl, "tok_SECRET_R24_B1C_CTRL")
            tbl_cn.add_row("eval", "", "val_loss=0.1234")
            buf_cn = io.StringIO()
            Console(file=buf_cn, width=80, force_terminal=False).print(tbl_cn)
            _assert_variants(
                f"B1c ctrl {bname} {hdr_lbl}",
                buf_cn.getvalue(),
                forbidden=("tok_SECRET_R24_B1C_CTRL",),
                required=("eval", "val_loss=0.1234"),
            )
        # Co-wrap with `Authorization:` + `Bearer <tok>`
        tbl_cb = Table(box=bstyle)
        tbl_cb.add_column("Stage", width=10, overflow="fold")
        tbl_cb.add_column("Header", overflow="fold")
        tbl_cb.add_column("Value", width=20, overflow="fold")
        tbl_cb.add_row(
            "train_stage_alpha_beta",
            "Authorization:",
            "Bearer AbCdEfGhIjKlMnOpQrSt7vKe3pJh5Wb0dCsY",
        )
        tbl_cb.add_row("eval", "", "val_loss=0.1234")
        buf_cb = io.StringIO()
        Console(file=buf_cb, width=60, force_terminal=False).print(tbl_cb)
        _assert_variants(
            f"B1c Bearer co-wrap {bname}",
            buf_cb.getvalue(),
            forbidden=("AbCdEfGhIjKlMnOpQrSt", "7vKe3pJh5Wb0dCsY"),
            required=("Bearer [REDACTED]", "eval", "val_loss=0.1234"),
        )

    # ------------------------------------------------------------------
    # B2: `.rstrip()`ed borderless tables immediately followed by trailing prose log line
    # ------------------------------------------------------------------
    for bname, bstyle in (
        ("SIMPLE", box.SIMPLE),
        ("SIMPLE_HEAD", box.SIMPLE_HEAD),
        ("SIMPLE_HEAVY", box.SIMPLE_HEAVY),
    ):
        for show_lines in (False, True):
            for n_rows in (1, 2):
                tbl_2 = Table(box=bstyle, show_lines=show_lines)
                tbl_2.add_column("Header")
                tbl_2.add_column("Value")
                tbl_2.add_row("X-Goog-Colab-Token", "tok_SECRET_R24_B2_999")
                if n_rows == 2:
                    tbl_2.add_row("Status", "ok")
                buf_2 = io.StringIO()
                Console(file=buf_2, width=60, force_terminal=False).print(tbl_2)
                base_rstrip = buf_2.getvalue().rstrip()
                req_2 = (
                    ("INFO validation completed for epoch 1", "Status", "ok")
                    if n_rows == 2
                    else ("INFO validation completed for epoch 1",)
                )
                for trail_lbl, trail_line in (
                    ("unindented", "\nINFO validation completed for epoch 1\n"),
                    ("indented", "\n  INFO validation completed for epoch 1\n"),
                ):
                    _assert_variants(
                        f"B2 {bname} sl={show_lines} n={n_rows} {trail_lbl}",
                        base_rstrip + trail_line,
                        forbidden=("tok_SECRET_R24_B2_999",),
                        required=req_2,
                    )

    # ------------------------------------------------------------------
    # Review-hardening regressions for B3, B1a, B1b, B1c, B2 edge cases
    # ------------------------------------------------------------------
    # B3: tab-separated quoted auth headers, custom scheme + tab, and quoted JSON Basic\t preservation.
    tok_b3q = "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
    _assert_variants(
        "B3 single-quoted tab colon",
        f"Authorization:\t'{tok_b3q}'",
        forbidden=(tok_b3q,),
        required=("[REDACTED]",),
    )
    _assert_variants(
        "B3 single-quoted Basic+tab",
        f"Authorization:\t'Basic\t{tok_b3q}'",
        forbidden=(tok_b3q,),
        required=("Basic", "[REDACTED]"),
    )
    for raw_b3_1x, req_b3_1x in (
        (f'Authorization:\t"{tok_b3q}"', "[REDACTED]"),
        (f'Authorization:\t"Bearer\t{tok_b3q}"', "Bearer"),
    ):
        for payload_1x in (raw_b3_1x, json.dumps({"stderr": raw_b3_1x})):
            out_1x = _redact_colab_secrets(payload_1x)
            assert tok_b3q not in out_1x and req_b3_1x in out_1x, (raw_b3_1x, out_1x)
            assert _redact_colab_secrets(out_1x) == out_1x
    q_basic_tab = json.dumps({"Authorization": f"Basic\t{tok_b3q}"})
    out_q_bt = _redact_colab_secrets(q_basic_tab)
    assert tok_b3q not in out_q_bt and "Basic\\t[REDACTED]" in out_q_bt, out_q_bt
    assert _redact_colab_secrets(out_q_bt) == out_q_bt
    q_basic_empty = json.dumps({"Authorization": "Basic\t"})
    assert _redact_colab_secrets(q_basic_empty) == q_basic_empty
    _assert_variants(
        "B3 custom scheme+tab preserves next tab-delimited header",
        f"Authorization: CustomScheme\t{tok_b3q} Host:\texample.com",
        forbidden=(tok_b3q,),
        required=("[REDACTED]", "example.com"),
    )

    # B1a: expand=True wide-gutter preserves adjacent non-metric row; short trailing INFO stays out of fold.
    for bname, bstyle in (
        ("SIMPLE", box.SIMPLE),
        ("SIMPLE_HEAD", box.SIMPLE_HEAD),
        ("HORIZONTALS", box.HORIZONTALS),
    ):
        tbl_exp = Table(box=bstyle, expand=True)
        tbl_exp.add_column("Auth")
        tbl_exp.add_column("Loss")
        tbl_exp.add_row("X-Goog-Colab-Token: tok_SHORT123", "0.12")
        tbl_exp.add_row("epoch_summary_text", "0.11")
        buf_exp = io.StringIO()
        Console(file=buf_exp, width=80, force_terminal=False).print(tbl_exp)
        _assert_variants(
            f"B1a expand wide-gutter {bname}",
            buf_exp.getvalue(),
            forbidden=("tok_SHORT123",),
            required=("epoch_summary_text", "0.11"),
        )
        tbl_se = Table(box=bstyle, show_edge=False, padding=(0, 2))
        tbl_se.add_column("Auth", width=23, overflow="fold")
        tbl_se.add_column("Loss", width=10, overflow="fold")
        tbl_se.add_row(f"X-Goog-Colab-Token: {tok_b1a}", "epoch_0001\nstep_00100\nval_loss=0")
        buf_se = io.StringIO()
        Console(file=buf_se, width=45, force_terminal=False).print(tbl_se)
        _assert_variants(
            f"B1a show_edge=False pad2 {bname}",
            buf_se.getvalue(),
            forbidden=("e3pJh5Wb0dCsY", "eyJhbGciOi"),
            required=("epoch_0001", "step_00100"),
        )
        tbl_inf = Table(box=bstyle)
        tbl_inf.add_column("Auth", overflow="fold")
        tbl_inf.add_column("Loss", overflow="fold")
        tbl_inf.add_row(f"X-Goog-Colab-Token: {tok_b1a}", "0.12")
        buf_inf = io.StringIO()
        Console(file=buf_inf, width=28, force_terminal=False).print(tbl_inf)
        _assert_variants(
            f"B1a fold+short INFO {bname}",
            buf_inf.getvalue().rstrip() + "\nINFO\n",
            forbidden=("e3pJh5Wb0dCsY", "eyJhbGciOi", "7vKe3p"),
            required=("0.12", "INFO"),
        )

    # B1b: wrapped 3-col/2-col with digitless/lowercase tokens + wrapped val_loss, plus grouped multiword/Bearer.
    for tok_w in ("tok_SECRET", "tok_secret_key", "mysecrettoken", "secretkey"):
        for bname, bstyle in (
            ("SQUARE", box.SQUARE),
            ("SIMPLE", box.SIMPLE),
            ("MINIMAL", box.MINIMAL),
        ):
            tbl_w = Table(box=bstyle)
            tbl_w.add_column("Stage", overflow="fold")
            tbl_w.add_column("Auth", max_width=20, overflow="fold")
            tbl_w.add_column("Loss", max_width=10, overflow="fold")
            tbl_w.add_row("train", f"X-Goog-Colab-Token: {tok_w}", "val_loss=0.1234")
            buf_w = io.StringIO()
            Console(file=buf_w, width=55, force_terminal=False).print(tbl_w)
            _assert_variants(
                f"B1b wrap3 digitless {bname} {tok_w}",
                buf_w.getvalue(),
                forbidden=(tok_w,),
                required=("val_loss=0", ".1234"),
            )
    for bname, bstyle in (
        ("SQUARE", box.SQUARE),
        ("SIMPLE", box.SIMPLE),
        ("MINIMAL", box.MINIMAL),
    ):
        tbl_mw = Table(box=bstyle)
        tbl_mw.add_column("Stage")
        tbl_mw.add_column("Header")
        tbl_mw.add_column("Value")
        tbl_mw.add_row("train", "X-Goog-Colab-Token:", "tok_SECRET_MW extra")
        tbl_mw.add_row("", "Connection", "keep-alive")
        buf_mw = io.StringIO()
        Console(file=buf_mw, width=120, force_terminal=False).print(tbl_mw)
        _assert_variants(
            f"B1b grouped multiword Connection {bname}",
            buf_mw.getvalue(),
            forbidden=("tok_SECRET_MW",),
            required=("Connection", "keep-alive"),
        )
        tbl_ab = Table(box=bstyle)
        tbl_ab.add_column("Stage")
        tbl_ab.add_column("Header")
        tbl_ab.add_column("Value")
        tbl_ab.add_row("train", "Authorization:", "Bearer tok_SECRET_AB")
        tbl_ab.add_row("", "CustomHeader1", "val_ok_ab")
        buf_ab = io.StringIO()
        Console(file=buf_ab, width=120, force_terminal=False).print(tbl_ab)
        _assert_variants(
            f"B1b grouped Bearer CustomHeader1 {bname}",
            buf_ab.getvalue(),
            forbidden=("tok_SECRET_AB",),
            required=("Bearer [REDACTED]", "CustomHeader1", "val_ok_ab"),
        )

    # B1c: simultaneous Stage + Header + Value wrap, Digest whitespace co-wrap, and 4-col co-wrap.
    long_tok_c = "tok_9f8e7d6c5b4a3210_7vKe3pJh5Wb0dCsY"
    for bname, bstyle in (
        ("SQUARE", box.SQUARE),
        ("SIMPLE", box.SIMPLE),
        ("MINIMAL", box.MINIMAL),
    ):
        for hdr_w in ("X-Goog-Colab-Token", "X-Colab-Runtime-Proxy-Token:"):
            tbl_3w = Table(box=bstyle)
            tbl_3w.add_column("Stage", max_width=8, overflow="fold")
            tbl_3w.add_column("Header", max_width=10, overflow="fold")
            tbl_3w.add_column("Value", max_width=14, overflow="fold")
            tbl_3w.add_row("train_stage_alpha_run", hdr_w, long_tok_c)
            tbl_3w.add_row("eval", "", "val_loss=0.1234")
            buf_3w = io.StringIO()
            Console(file=buf_3w, width=48, force_terminal=False).print(tbl_3w)
            _assert_variants(
                f"B1c 3-way wrap {bname} {hdr_w}",
                buf_3w.getvalue(),
                forbidden=("9f8e7d6c", "7vKe3pJh", "Wb0dCsY"),
                required=("eval", "val_loss=0.123"),
            )
        tbl_dg = Table(box=bstyle)
        tbl_dg.add_column("Stage", max_width=10, overflow="fold")
        tbl_dg.add_column("Header", overflow="fold")
        tbl_dg.add_column("Value", max_width=22, overflow="fold")
        tbl_dg.add_row(
            "train_stage_alpha",
            "Authorization",
            f"Digest username=alice response={long_tok_c}",
        )
        tbl_dg.add_row("eval", "", "val_loss=0.1234")
        buf_dg = io.StringIO()
        Console(file=buf_dg, width=60, force_terminal=False).print(tbl_dg)
        _assert_variants(
            f"B1c Digest space co-wrap {bname}",
            buf_dg.getvalue(),
            forbidden=("9f8e7d6c", "7vKe3pJh", "Wb0dCsY"),
            required=("Digest [REDACTED]", "eval", "val_loss=0.1234"),
        )
    tbl_4c = Table(box=box.SQUARE)
    tbl_4c.add_column("Run", max_width=6, overflow="fold")
    tbl_4c.add_column("Stage", max_width=8, overflow="fold")
    tbl_4c.add_column("Header", max_width=12, overflow="fold")
    tbl_4c.add_column("Value", max_width=14, overflow="fold")
    tbl_4c.add_row("run_001_exp", "train_stage_a", "X-Goog-Colab-Token", long_tok_c)
    tbl_4c.add_row("run_02", "eval", "", "val_loss=0.1234")
    buf_4c = io.StringIO()
    Console(file=buf_4c, width=56, force_terminal=False).print(tbl_4c)
    _assert_variants(
        "B1c 4-col co-wrap",
        buf_4c.getvalue(),
        forbidden=("9f8e7d6c", "7vKe3pJh", "Wb0dCsY"),
        required=("run_02", "eval", "val_loss=0.123"),
    )

    # B2: 3-col borderless + short trailing log bridging col 0|1, HORIZONTALS show_header=False + 4-col prose,
    # and double-spaced body cell preservation.
    for bname, bstyle in (
        ("SIMPLE", box.SIMPLE),
        ("SIMPLE_HEAD", box.SIMPLE_HEAD),
        ("SIMPLE_HEAVY", box.SIMPLE_HEAVY),
    ):
        tbl_b23 = Table(box=bstyle)
        tbl_b23.add_column("Stage")
        tbl_b23.add_column("Header")
        tbl_b23.add_column("Value")
        tbl_b23.add_row("train", "X-Goog-Colab-Token", long_tok_c)
        buf_b23 = io.StringIO()
        Console(file=buf_b23, width=100, force_terminal=False).print(tbl_b23)
        base_b23 = buf_b23.getvalue().rstrip()
        for trail_s in ("INFO ok", "INFO epoch 1 done", "  INFO ok", "INFO"):
            _assert_variants(
                f"B2 3-col {bname} {trail_s!r}",
                base_b23 + "\n" + trail_s + "\n",
                forbidden=("9f8e7d6c", "7vKe3pJh", "Wb0dCsY"),
                required=(trail_s,),
            )
    tbl_nh = Table(box=box.HORIZONTALS, show_header=False)
    tbl_nh.add_column("Header")
    tbl_nh.add_column("Value")
    tbl_nh.add_row("X-Goog-Colab-Token", long_tok_c)
    tbl_nh.add_row("Status", "ok")
    buf_nh = io.StringIO()
    Console(file=buf_nh, width=60, force_terminal=False).print(tbl_nh)
    _assert_variants(
        "B2 HORIZONTALS show_header=False after 4-col prose",
        "INFO   step 1   epoch 2   done\n" + buf_nh.getvalue(),
        forbidden=("9f8e7d6c", "7vKe3pJh"),
        required=("INFO   step 1   epoch 2   done", "Status", "ok"),
    )
    tbl_ds = Table(box=box.SIMPLE)
    tbl_ds.add_column("Header")
    tbl_ds.add_column("Value")
    tbl_ds.add_row("foo  bar", "ok")
    tbl_ds.add_row("X-Goog-Colab-Token", long_tok_c)
    buf_ds = io.StringIO()
    Console(file=buf_ds, width=70, force_terminal=False).print(tbl_ds)
    _assert_variants(
        "B2 double-spaced cell body",
        buf_ds.getvalue().rstrip() + "\nINFO done\n",
        forbidden=("9f8e7d6c", "7vKe3pJh", "Wb0dCsY"),
        required=("foo  bar", "INFO done"),
    )


def test_r25_p1_colab_wrapped3col_tsv_showlines_and_cowrap_sweep() -> None:
    """Round 25 P1-1..P1-4 regressions, negative controls, ReDoS bounds, and vw=8..28 sweep."""
    import io
    import time

    from rich import box
    from rich.console import Console
    from rich.table import Table

    from researchclaw.experiment.colab_cli_sandbox import _redact_colab_secrets

    def _assert_variants(
        label: str,
        raw: str,
        *,
        forbidden: tuple[str, ...],
        required: tuple[str, ...],
        raw_redacted_count: int | None = None,
    ) -> None:
        for kind, payload in (
            ("raw", raw),
            ("1x", json.dumps({"stderr": raw})),
            ("1x_utf8", json.dumps({"stderr": raw}, ensure_ascii=False)),
            ("2x", json.dumps({"outer": json.dumps({"stderr": raw})})),
        ):
            out = _redact_colab_secrets(payload)
            for sec in forbidden:
                assert sec not in out, (label, kind, sec, out)
            for keep in required:
                assert keep in out, (label, kind, keep, out)
            if kind == "raw" and raw_redacted_count is not None:
                assert out.count("[REDACTED]") == raw_redacted_count, (label, out)
            assert _redact_colab_secrets(out) == out, (
                label,
                kind,
                "not idempotent",
                out,
            )

    # ------------------------------------------------------------------
    # P1-1: 3-col wrapped `Stage | Auth | Loss` with digitless/short tokens
    # across all 6 wrapped Col 2 patterns + grouped 3-col negative controls
    # ------------------------------------------------------------------
    for bname, bstyle in (
        ("SQUARE", box.SQUARE),
        ("SIMPLE", box.SIMPLE),
        ("MINIMAL", box.MINIMAL),
    ):
        for hdr, mw1 in (
            ("X-Goog-Colab-Token: ", 20),
            ("X-Colab-Runtime-Proxy-Token: ", 28),
            ("X-Colab-Runtime-Proxy-Token: ", 20),
            ("Authorization: ", 15),
        ):
            for tok in ("tok_SECRET", "mysecrettoken", "alnum9"):
                for c2, mw2, c2_req in (
                    ("status: ok", 8, ("status:", "ok")),
                    ("val_loss: 0.1234", 10, ("val_loss:", "0.1234")),
                    ("status=ok", 8, ("status=o", "k")),
                    ("checkpoint saved", 10, ("checkpoint", "saved")),
                    ("epoch/4 complete", 10, ("epoch/4", "complete")),
                    ("epoch\n4 complete", 10, ("epoch", "4 complete")),
                    ("https://example.com/run", 10, ("https://ex", "ample.com/", "run")),
                ):
                    tbl = Table(box=bstyle)
                    tbl.add_column("Stage", overflow="fold")
                    tbl.add_column("Auth", max_width=mw1, overflow="fold")
                    tbl.add_column("Loss", max_width=mw2, overflow="fold")
                    tbl.add_row("train", hdr + tok, c2)
                    buf = io.StringIO()
                    Console(file=buf, width=65, force_terminal=False).print(tbl)
                    _assert_variants(
                        f"P1-1 {bname} {hdr[:10]} mw1={mw1} {tok} | {c2!r}",
                        buf.getvalue(),
                        forbidden=(tok,),
                        required=(*c2_req, "[REDACTED]"),
                        raw_redacted_count=1,
                    )

        # Grouped 3-col negative controls at width 120 (single-word & multi-word row-1 value,
        # including non-HTTP TitleCase and short ALL-CAPS labels)
        for hdr_g in (
            "Host",
            "Accept",
            "Origin",
            "Server",
            "Connection",
            "Cookie",
            "HTTP2",
            "Content-Type",
            "X-Api-V2",
            "Status",
            "Method",
            "Endpoint",
            "Timeout",
            "Region",
            "Protocol",
            "URL",
            "ID",
            "IP",
        ):
            for expand_g in (False, True):
                for val1 in ("tok_SECRET", "tok_SECRET_MW extra"):
                    tbl_g = Table(box=bstyle, expand=expand_g)
                    tbl_g.add_column("Stage")
                    tbl_g.add_column("Header")
                    tbl_g.add_column("Value")
                    tbl_g.add_row("train", "X-Goog-Colab-Token:", val1)
                    tbl_g.add_row("", hdr_g, "val_ok_r25")
                    buf_g = io.StringIO()
                    Console(file=buf_g, width=120, force_terminal=False).print(tbl_g)
                    _assert_variants(
                        f"P1-1 grouped {bname} exp={expand_g} {hdr_g} {val1[:12]}",
                        buf_g.getvalue(),
                        forbidden=("tok_SECRET",),
                        required=(hdr_g, "val_ok_r25", "[REDACTED]"),
                    )
        # Wrapped 3-col where Col 0 (`Stage`) also wraps alongside prose Col 2
        for tok_c0 in ("tok_SECRET", "mysecrettoken", "alnum9"):
            for c2_c0, c2_c0_req in (
                ("checkpoint saved", ("checkpoint", "saved")),
                ("epoch/4 complete", ("epoch/4", "complete")),
            ):
                tbl_c0 = Table(box=bstyle)
                tbl_c0.add_column("Stage", max_width=5, overflow="fold")
                tbl_c0.add_column("Auth", max_width=20, overflow="fold")
                tbl_c0.add_column("Loss", max_width=10, overflow="fold")
                tbl_c0.add_row("training", f"X-Goog-Colab-Token: {tok_c0}", c2_c0)
                buf_c0 = io.StringIO()
                Console(file=buf_c0, width=65, force_terminal=False).print(tbl_c0)
                _assert_variants(
                    f"P1-1 col0wrap {bname} {tok_c0} {c2_c0}",
                    buf_c0.getvalue(),
                    forbidden=(tok_c0,),
                    required=(*c2_c0_req, "[REDACTED]"),
                    raw_redacted_count=1,
                )
        # 2-row non-wrapped negative control with lowercase snake_case row-2 label
        tbl_mf = Table(box=bstyle)
        tbl_mf.add_column("Stage")
        tbl_mf.add_column("Header")
        tbl_mf.add_column("Value")
        tbl_mf.add_row("train", "X-Goog-Colab-Token:", "tok_SECRET")
        tbl_mf.add_row("eval", "my_field", "val")
        buf_mf = io.StringIO()
        Console(file=buf_mf, width=120, force_terminal=False).print(tbl_mf)
        _assert_variants(
            f"P1-1 2-row my_field {bname}",
            buf_mf.getvalue(),
            forbidden=("tok_SECRET",),
            required=("my_field", "val", "[REDACTED]"),
        )
        tbl_ab = Table(box=bstyle)
        tbl_ab.add_column("Stage")
        tbl_ab.add_column("Header")
        tbl_ab.add_column("Value")
        tbl_ab.add_row("train", "Authorization:", "Bearer tok_SECRET_AB")
        tbl_ab.add_row("", "CustomHeader1", "val_ok_ab")
        buf_ab = io.StringIO()
        Console(file=buf_ab, width=120, force_terminal=False).print(tbl_ab)
        _assert_variants(
            f"P1-1 grouped Bearer CustomHeader1 {bname}",
            buf_ab.getvalue(),
            forbidden=("tok_SECRET_AB",),
            required=("Bearer [REDACTED]", "CustomHeader1", "val_ok_ab"),
        )

    # ------------------------------------------------------------------
    # P1-2: TSV ML metrics & non-KV TSV fields preserved across raw/1x/2x JSON
    # + all positive B3 tab controls + ReDoS check up to 40k tabs
    # ------------------------------------------------------------------
    for label_p12, raw_p12, forb_p12, req_p12 in (
        (
            "P1-2 Bearer+tab+val_loss",
            "Authorization: Bearer\ttok_SECRET_123456, val_loss=0.1234\tstatus=ok",
            ("tok_SECRET_123456",),
            ("Bearer", "[REDACTED]", "val_loss=0.1234", "status=ok"),
        ),
        (
            "P1-2 opaque+tab+val_loss",
            "epoch=4\tAuthorization: fixtureopaquealpha\tval_loss=0.1234\tstatus: ok",
            ("fixtureopaquealpha",),
            ("epoch=4", "[REDACTED]", "val_loss=0.1234", "status: ok"),
        ),
        (
            "P1-2 Proxy-Authorization opaque+tab ML metrics",
            "Proxy-Authorization: fixtureopaquealpha\tacc=0.95\tloss=0.12\tstep_time_ms=42.5",
            ("fixtureopaquealpha",),
            ("[REDACTED]", "acc=0.95", "loss=0.12", "step_time_ms=42.5"),
        ),
        (
            "P1-2 opaque+tab+INFO+training_done",
            "Authorization: fixtureopaquealpha\tINFO\ttraining_done",
            ("fixtureopaquealpha",),
            ("[REDACTED]", "INFO", "training_done"),
        ),
        (
            "P1-2 opaque+tab+checkpoint_saved",
            "Authorization: fixtureopaquealpha\tcheckpoint_saved",
            ("fixtureopaquealpha",),
            ("[REDACTED]", "checkpoint_saved"),
        ),
        (
            "P1-2 opaque+tab+short step_42",
            "Authorization: fixtureopaquealpha\tstep_42\tepoch_4",
            ("fixtureopaquealpha",),
            ("[REDACTED]", "step_42", "epoch_4"),
        ),
        (
            "P1-2 B3 Basic+tab",
            "Authorization: Basic\tYWxpY2U6c3VwZXJzZWNyZXQxMjM=",
            ("YWxpY2U6c3VwZXJzZWNyZXQxMjM=",),
            ("Basic", "[REDACTED]"),
        ),
        (
            "P1-2 B3 Proxy Basic+tab",
            "Proxy-Authorization: Basic\tYWxpY2U6c3VwZXJzZWNyZXQxMjM=",
            ("YWxpY2U6c3VwZXJzZWNyZXQxMjM=",),
            ("Basic", "[REDACTED]"),
        ),
        (
            "P1-2 B3 Bearer+tab",
            "Authorization: Bearer\ttok_r25_bearer_secret_987",
            ("tok_r25_bearer_secret_987",),
            ("Bearer", "[REDACTED]"),
        ),
        (
            "P1-2 B3 tab+Bearer+tab",
            "Authorization:\tBearer\ttok_r25_bearer_secret_987",
            ("tok_r25_bearer_secret_987",),
            ("Bearer", "[REDACTED]"),
        ),
        (
            "P1-2 B3 tab+single-quoted",
            "Authorization:\t'tok_r25_sq_secret_987'",
            ("tok_r25_sq_secret_987",),
            ("[REDACTED]",),
        ),
        (
            "P1-2 B3 tab+double-quoted",
            'Authorization:\t"tok_r25_dq_secret_987"',
            ("tok_r25_dq_secret_987",),
            ("[REDACTED]",),
        ),
        (
            "P1-2 B3 CustomScheme+tab",
            "Authorization: CustomScheme\tAbCdEfGhIjKlMnOpQrStUvWxYz0123456789",
            ("AbCdEfGhIjKlMnOpQrStUvWxYz0123456789",),
            ("[REDACTED]",),
        ),
        (
            "P1-2 B3 CustomScheme+tab+Host",
            "Authorization: CustomScheme\tAbCdEfGhIjKlMnOpQrStUvWxYz0123456789 Host:\texample.com",
            ("AbCdEfGhIjKlMnOpQrStUvWxYz0123456789",),
            ("[REDACTED]", "Host:", "example.com"),
        ),
        (
            "P1-2 B3 CustomScheme+tab+TSV tail",
            "Authorization: CustomScheme\tAbCdEfGhIjKlMnOpQrStUvWxYz0123456789\tINFO\ttraining_done",
            ("AbCdEfGhIjKlMnOpQrStUvWxYz0123456789",),
            ("[REDACTED]", "INFO", "training_done"),
        ),
        (
            "P1-2 opaque+tab non-secret TSV counters/paths/IP/ts/KV",
            "Authorization: fixtureopaquealpha\tstep_100\tcheckpoint_v2\t/tmp/ckpt.pt\t127.0.0.1\tv1.2.3.4\t2026-12-09T12:00:00Z\tWorker_A\tmodel=resnet50\tval_loss=nan\tauth_ok",
            ("fixtureopaquealpha",),
            (
                "[REDACTED]",
                "step_100",
                "checkpoint_v2",
                "/tmp/ckpt.pt",
                "127.0.0.1",
                "v1.2.3.4",
                "2026-12-09T12:00:00Z",
                "Worker_A",
                "model=resnet50",
                "val_loss=nan",
                "auth_ok",
            ),
        ),
        (
            "P1-2 opaque+tab each non-secret TSV first column",
            "Authorization: fixtureopaquealpha\t/tmp/ckpt.pt",
            ("fixtureopaquealpha",),
            ("[REDACTED]", "/tmp/ckpt.pt"),
        ),
        (
            "P1-2 opaque+tab model=resnet50",
            "Authorization: fixtureopaquealpha\tmodel=resnet50",
            ("fixtureopaquealpha",),
            ("[REDACTED]", "model=resnet50"),
        ),
        (
            "P1-2 opaque+tab Worker_A",
            "Authorization: fixtureopaquealpha\tWorker_A",
            ("fixtureopaquealpha",),
            ("[REDACTED]", "Worker_A"),
        ),
        (
            "P1-2 CustomScheme+tab+tok_secret",
            "Authorization: CustomScheme\ttok_secret",
            ("tok_secret",),
            ("[REDACTED]",),
        ),
        (
            "P1-2 CustomScheme+tab+mixed-case run_AbCdEfGhIj",
            "Authorization: CustomScheme\trun_AbCdEfGhIj",
            ("run_AbCdEfGhIj",),
            ("[REDACTED]",),
        ),
        (
            "P1-2 CustomScheme+tab+auth-param key",
            "Authorization: CustomScheme\tkey=my_secret_val",
            ("my_secret_val",),
            ("[REDACTED]",),
        ),
        (
            "P1-2 CustomScheme+space+double-quoted",
            'Authorization: CustomScheme "tok_SECRET_SQ"',
            ("tok_SECRET_SQ",),
            ("[REDACTED]",),
        ),
        (
            "P1-2 double-quoted escaped quotes & backslashes",
            'Authorization:\t"tok_\\"inner\\"_SEC" INFO',
            ("tok_", "inner"),
            ("INFO", "[REDACTED]"),
        ),
        (
            "P1-2 double-quoted trailing literal backslash",
            'Authorization: "tok_SEC\\\\" "other_val"',
            ("tok_SEC",),
            ("other_val", "[REDACTED]"),
        ),
        (
            "P1-2 double-quoted literal backslash + tab",
            'Authorization: "tok_\\\tSEC" "other_val"',
            ("tok_", "SEC"),
            ("other_val", "[REDACTED]"),
        ),
        (
            "P1-2 Digest+tab+escquote+val_loss",
            'Authorization: Digest\tusername="al\\"ice", response="dead\\"beef", val_loss=0.1234\tstatus=ok',
            ("dead", "beef"),
            ("Digest", "[REDACTED]", "val_loss=0.1234", "status=ok"),
        ),
    ):
        _assert_variants(
            label_p12, raw_p12, forbidden=forb_p12, required=req_p12
        )

    # JSON {"Authorization": "Basic\t<b64>"} preserves Basic\t in 1x and 2x JSON
    tok_b64 = "YWxpY2U6c3VwZXJzZWNyZXQxMjM="
    j1_bt = json.dumps({"Authorization": f"Basic\t{tok_b64}"})
    o1_bt = _redact_colab_secrets(j1_bt)
    assert tok_b64 not in o1_bt and "Basic\\t[REDACTED]" in o1_bt, o1_bt
    assert _redact_colab_secrets(o1_bt) == o1_bt
    j2_bt = json.dumps({"outer": j1_bt})
    o2_bt = _redact_colab_secrets(j2_bt)
    assert tok_b64 not in o2_bt and "Basic\\\\t[REDACTED]" in o2_bt, o2_bt
    assert json.loads(json.loads(o2_bt)["outer"])["Authorization"] == "Basic\t[REDACTED]"

    # Negative control: Authorization: Basic\t\nval_loss=0.1234 uncorrupted in raw/1x/2x JSON
    neg_bt = "Authorization: Basic\t\nval_loss=0.1234"
    for payload_nb in (
        neg_bt,
        json.dumps({"stderr": neg_bt}),
        json.dumps({"outer": json.dumps({"stderr": neg_bt})}),
    ):
        assert _redact_colab_secrets(payload_nb) == payload_nb, payload_nb

    # ReDoS check up to 40k tabs / escaped tabs / backslashes
    for redos_payload in (
        "Authorization:" + "\t" * 40000 + "val_loss=0.1234",
        "Authorization:" + "\\t" * 40000 + "val_loss=0.1234",
        "Authorization: opaque" + "\t" * 40000 + "checkpoint_saved",
        "Authorization: opaque" + "\\t" * 40000 + "checkpoint_saved",
        "Authorization: opaque" + "\\\\t" * 40000 + "checkpoint_saved",
        "Authorization: opaque" + " " * 40000 + "\tcheckpoint_saved",
        'Authorization: \\"' + "\\" * 40000 + "x",
        'Authorization: \\\\\\"' + "\\" * 40000 + "x",
    ):
        t0 = time.perf_counter()
        _redact_colab_secrets(redos_payload)
        assert time.perf_counter() - t0 < 1.0

    # ------------------------------------------------------------------
    # P1-3: `.rstrip()`ed 2-row show_lines=True SIMPLE* (show_edge=True & False)
    # + trailing single-column indented log negative control
    # ------------------------------------------------------------------
    for bname, bstyle in (
        ("SIMPLE", box.SIMPLE),
        ("SIMPLE_HEAD", box.SIMPLE_HEAD),
        ("SIMPLE_HEAVY", box.SIMPLE_HEAVY),
    ):
        for show_edge in (True, False):
            for pad_edge in (True, False):
                tbl_3 = Table(
                    box=bstyle,
                    show_lines=True,
                    show_edge=show_edge,
                    pad_edge=pad_edge,
                )
                tbl_3.add_column("Header")
                tbl_3.add_column("Value")
                tbl_3.add_row(
                    "Endpoint",
                    "https://api.example.com/v1/experiments/long-endpoint-path",
                )
                tbl_3.add_row("X-Goog-Colab-Token", "tok_SECRET_R2")
                buf_3 = io.StringIO()
                Console(file=buf_3, width=100, force_terminal=False).print(tbl_3)
                raw_3 = buf_3.getvalue()
                _assert_variants(
                    f"P1-3 {bname} se={show_edge} pe={pad_edge} whole rstrip",
                    raw_3.rstrip(),
                    forbidden=("tok_SECRET_R2",),
                    required=("Endpoint", "[REDACTED]"),
                )
                _assert_variants(
                    f"P1-3 {bname} se={show_edge} pe={pad_edge} whole rstrip+INFO",
                    raw_3.rstrip() + "\nINFO done\n",
                    forbidden=("tok_SECRET_R2",),
                    required=("Endpoint", "INFO done", "[REDACTED]"),
                )
                perline_3 = "\n".join(ln.rstrip() for ln in raw_3.splitlines()) + "\n"
                _assert_variants(
                    f"P1-3 {bname} se={show_edge} pe={pad_edge} perline rstrip",
                    perline_3,
                    forbidden=("tok_SECRET_R2",),
                    required=("Endpoint", "[REDACTED]"),
                )
                for trail_3 in ("  checkpoint_saved\n", "  INFO done\n"):
                    _assert_variants(
                        f"P1-3 neg {bname} se={show_edge} pe={pad_edge} {trail_3.strip()}",
                        raw_3 + trail_3,
                        forbidden=("tok_SECRET_R2",),
                        required=("Endpoint", trail_3.strip(), "[REDACTED]"),
                    )

            # 3-col show_lines=True regression (blank lines around row 2 must not trigger is_header_row_block)
            tbl_3c = Table(box=bstyle, show_lines=True, show_edge=show_edge)
            tbl_3c.add_column("Stage")
            tbl_3c.add_column("Header")
            tbl_3c.add_column("Value")
            tbl_3c.add_row(
                "prep",
                "Endpoint",
                "https://api.example.com/v1/experiments/long-endpoint-path",
            )
            tbl_3c.add_row("run", "X-Goog-Colab-Token", "tok_SECRET_3COL")
            buf_3c = io.StringIO()
            Console(file=buf_3c, width=110, force_terminal=False).print(tbl_3c)
            raw_3c = buf_3c.getvalue()
            _assert_variants(
                f"P1-3 3-col {bname} se={show_edge} raw",
                raw_3c,
                forbidden=("tok_SECRET_3COL",),
                required=("Endpoint", "[REDACTED]"),
            )
            _assert_variants(
                f"P1-3 3-col {bname} se={show_edge} perline",
                "\n".join(ln.rstrip() for ln in raw_3c.splitlines()) + "\n",
                forbidden=("tok_SECRET_3COL",),
                required=("Endpoint", "[REDACTED]"),
            )

    # ------------------------------------------------------------------
    # P1-4: B1c co-wrap vw=8..28 sweep across Digest, OAuth, AWS4, Bearer,
    # quoted Bearer, decimal-split Colab token, and X-Goog-Colab-Token across
    # SQUARE/SIMPLE/MINIMAL in raw/1x/2x JSON (checking short non-wrapped
    # fragments so wrapped leaks cannot evade assertions) + eval controls
    # ------------------------------------------------------------------
    cowrap_specs = (
        (
            "Digest",
            "Authorization",
            'Digest username="alice", realm="colab", nonce="n9ab7d", response="deadbeef12345678"',
            ("alic", "lice", "n9ab", "ab7d", "dead", "beef", "5678"),
        ),
        (
            "DigestEscQ",
            "Authorization",
            'Digest username="al\\"ice", realm="my colab", nonce="n9ab7d", response="deadbeef12345678"',
            ("n9ab", "ab7d", "dead", "beef", "5678"),
        ),
        (
            "OAuth",
            "Authorization",
            'OAuth oauth_consumer_key="ck1234", oauth_token="ot_secret_999", oauth_signature="sig_secret_888"',
            ("ck12", "ot_s", "999", "sig_", "888"),
        ),
        (
            "AWS4",
            "Authorization",
            "AWS4-HMAC-SHA256 Credential=AKIA1234567890/20260101/us-east-1/s3/aws4_request, Signature=abcdef0123456789",
            ("AKIA", "7890", "aws4", "cdef", "56789"),
        ),
        (
            "Bearer",
            "Authorization",
            "Bearer eyJhbGciOiJIUzI1NiJ9.7vKe3pJh5Wb0dCsY_9876543210",
            ("JhbG", "UzI1", "Ke3p", "0dCs", "9876", "5432"),
        ),
        (
            "BearerQ",
            "Authorization",
            'Bearer "eyJhbGciOiJIUzI1NiJ9.7vKe3pJh5Wb0dCsY"',
            ("JhbG", "UzI1", "Ke3p", "0dCs"),
        ),
        (
            "ColabTok",
            "X-Goog-Colab-Token",
            "tok_secret_key_9876543210",
            ("tok_", "secr", "9876", "5432"),
        ),
        (
            "ColabDot",
            "X-Goog-Colab-Token",
            "tok_secret_key123.456789",
            ("tok_", "secr", "4567", "6789"),
        ),
    )
    for bname, bstyle in (
        ("SQUARE", box.SQUARE),
        ("SIMPLE", box.SIMPLE),
        ("MINIMAL", box.MINIMAL),
    ):
        for vw in range(8, 29):
            for s_name, s_hdr, s_val, s_forb in cowrap_specs:
                tbl_4 = Table(box=bstyle)
                tbl_4.add_column("Stage", width=8, overflow="fold")
                tbl_4.add_column("Header", width=19, overflow="fold")
                tbl_4.add_column("Value", width=vw, overflow="fold")
                tbl_4.add_row(
                    "train_stage_long_name_alpha_beta_gamma_delta_epsilon_zeta",
                    s_hdr,
                    s_val,
                )
                tbl_4.add_row("eval", "", "val_loss=0.1234")
                buf_4 = io.StringIO()
                Console(file=buf_4, width=90, force_terminal=False).print(tbl_4)
                _assert_variants(
                    f"P1-4 {bname} {s_name} vw={vw}",
                    buf_4.getvalue(),
                    forbidden=s_forb,
                    required=("eval", "val_loss", "[REDACTED]"),
                )
        # All-blank exact-width space-wrap row after Stage completes (sw=12, vw=14)
        tbl_4o = Table(box=bstyle)
        tbl_4o.add_column("Stage", width=12, overflow="fold")
        tbl_4o.add_column("Header", width=19, overflow="fold")
        tbl_4o.add_column("Value", width=14, overflow="fold")
        tbl_4o.add_row(
            "train_stage_long_name_alpha_beta_gamma_delta_epsilon_zeta_eta_theta",
            "Authorization",
            'OAuth oauth_consumer_key="ck1234", oauth_token="ot_secret_999", oauth_signature="sig_secret_888"',
        )
        tbl_4o.add_row("eval", "", "val_loss=0.1234")
        buf_4o = io.StringIO()
        Console(file=buf_4o, width=90, force_terminal=False).print(tbl_4o)
        _assert_variants(
            f"P1-4 {bname} OAuth sw=12 vw=14 all-blank space-wrap",
            buf_4o.getvalue(),
            forbidden=("ck12", "ot_s", "999", "sig_", "888"),
            required=("eval", "val_loss", "[REDACTED]"),
        )
        # Status-word tail (`ok`) wrapped mid-token while Stage continues wrapping
        tbl_4k = Table(box=bstyle)
        tbl_4k.add_column("Stage", width=8, overflow="fold")
        tbl_4k.add_column("Header", width=19, overflow="fold")
        tbl_4k.add_column("Value", width=21, overflow="fold")
        tbl_4k.add_row(
            "train_stage_long_name_alpha_beta_gamma_delta_epsilon_zeta",
            "X-Goog-Colab-Token",
            "tok_secret_key_abcdefok",
        )
        tbl_4k.add_row("eval", "", "val_loss=0.1234")
        buf_4k = io.StringIO()
        Console(file=buf_4k, width=80, force_terminal=False).print(tbl_4k)
        raw_4k = buf_4k.getvalue()
        out_4k = _redact_colab_secrets(raw_4k)
        for ln_4k in out_4k.splitlines():
            if "eval" not in ln_4k and "Stage" not in ln_4k and "[REDACTED]" not in ln_4k:
                assert "ok" not in ln_4k.lower(), (bname, ln_4k)
        _assert_variants(
            f"P1-4 {bname} ColabOk vw=21",
            raw_4k,
            forbidden=("tok_", "secr", "abcdef"),
            required=("eval", "val_loss", "[REDACTED]"),
        )

    # Negative controls: ("eval", "", "val_loss=0.1234"), ("eval", "", "0.1234"), ("eval", "", "ok")
    # including exact-width alignment where Stage and Value end on the exact same full-width row.
    for bname, bstyle in (("SQUARE", box.SQUARE), ("SIMPLE", box.SIMPLE), ("MINIMAL", box.MINIMAL)):
        for neg_val in ("val_loss=0.1234", "0.1234", "ok"):
            for stage_s, tok_s in (
                ("train_stage_long_name_alpha_beta", "tok_secret_key_9876543210"),
                ("train_stage_abcd", "tok_secret_key_9876543210abcde"),
            ):
                tbl_4n = Table(box=bstyle)
                tbl_4n.add_column("Stage", width=8, overflow="fold")
                tbl_4n.add_column("Header", width=19, overflow="fold")
                tbl_4n.add_column("Value", width=15, overflow="fold")
                tbl_4n.add_row(stage_s, "X-Goog-Colab-Token", tok_s)
                tbl_4n.add_row("eval", "", neg_val)
                buf_4n = io.StringIO()
                Console(file=buf_4n, width=80, force_terminal=False).print(tbl_4n)
                raw_4n = buf_4n.getvalue()
                out_4n = _redact_colab_secrets(raw_4n)
                eval_line = next(ln for ln in out_4n.splitlines() if "eval" in ln)
                assert neg_val in eval_line, (bname, stage_s, neg_val, eval_line)
                _assert_variants(
                    f"P1-4 neg {bname} {stage_s} {neg_val}",
                    raw_4n,
                    forbidden=("tok_secret", "9876543210"),
                    required=("eval", neg_val, "[REDACTED]"),
                )


def test_r26_p1_colab_rfc_params_custom_tab_eval_metrics_and_http2_grouped() -> None:
    """Round 26 regressions: RFC/unknown auth params, CustomScheme\\t, P1-4 eval preservation & quote reset, and P1-1 HTTP/2 lowercase grouped tables."""
    import io
    import time

    from rich import box
    from rich.console import Console
    from rich.table import Table

    from researchclaw.experiment.colab_cli_sandbox import _redact_colab_secrets

    def _assert_variants(
        label: str,
        raw: str,
        *,
        forbidden: tuple[str, ...],
        required: tuple[str, ...],
        eval_line_check: tuple[str, str] | None = None,
    ) -> None:
        for kind, payload in (
            ("raw", raw),
            ("1x", json.dumps({"stderr": raw})),
            ("1x_utf8", json.dumps({"stderr": raw}, ensure_ascii=False)),
            ("2x", json.dumps({"outer": json.dumps({"stderr": raw})})),
        ):
            out = _redact_colab_secrets(payload)
            decoded = (
                out
                if kind == "raw"
                else (
                    json.loads(out)["stderr"]
                    if kind.startswith("1x")
                    else json.loads(json.loads(out)["outer"])["stderr"]
                )
            )
            for sec in forbidden:
                assert sec not in out and sec not in decoded, (label, kind, sec, out)
            for keep in required:
                assert keep in decoded, (label, kind, keep, decoded)
            if eval_line_check is not None:
                ev_lines = [ln for ln in decoded.splitlines() if eval_line_check[0] in ln]
                assert ev_lines and eval_line_check[1] in ev_lines[0], (
                    label,
                    kind,
                    eval_line_check,
                    decoded,
                )
            assert _redact_colab_secrets(out) == out, (label, kind, "not idempotent", out)

    def _render_tbl(
        rows: list[tuple[str, str, str]],
        *,
        bstyle: box.Box,
        widths: tuple[int, int, int] | None = None,
        expand: bool = False,
        width: int = 90,
    ) -> str:
        tbl = Table(box=bstyle, expand=expand)
        for idx, col in enumerate(("Stage", "Header", "Value")):
            if widths is not None:
                tbl.add_column(col, width=widths[idx], overflow="fold")
            else:
                tbl.add_column(col)
        for row in rows:
            tbl.add_row(*row)
        buf = io.StringIO()
        Console(file=buf, width=width, force_terminal=False).print(tbl)
        return buf.getvalue()

    # ------------------------------------------------------------------
    # 1. P1-2 RFC & unknown-scheme numeric/host auth params + metric controls
    # ------------------------------------------------------------------
    for lbl, raw_rfc, forb_rfc in (
        (
            "Digest nc",
            'Authorization: Digest username="alice", realm="colab", nc=00000001, response="deadbeef12345678"',
            ("deadbeef12345678",),
        ),
        (
            "Digest host",
            'Authorization: Digest username="alice", host=api.example.com, response="deadbeef12345678"',
            ("deadbeef12345678",),
        ),
        (
            "Signature created/expires",
            'Authorization: Signature keyId="my-rsa-key", algorithm="rsa-sha256", created=1618884473, expires=1618884773, signature="c2lnbmF0dXJlX3NlY3JldF85OTk="',
            ("c2lnbmF0dXJlX3NlY3JldF85OTk=",),
        ),
        (
            "OAuth timestamp/version",
            'Authorization: OAuth oauth_consumer_key="ck", oauth_timestamp=1700000000, oauth_version=1.0, oauth_signature="sig_secret"',
            ("sig_secret",),
        ),
        (
            "Hawk unquoted ts",
            'Authorization: Hawk id="dh37", ts=1353832234, nonce="n1", mac="secret_mac"',
            ("secret_mac",),
        ),
        (
            "MAC unquoted ts",
            'Authorization: MAC id="h480", ts=1336363200, nonce="n1", mac="secret_mac"',
            ("secret_mac",),
        ),
        (
            "SCRAM-SHA-256 i=4096",
            "Authorization: SCRAM-SHA-256 r=nonce, i=4096, p=secret_proof",
            ("secret_proof",),
        ),
        (
            "CustomAuth nc",
            'Authorization: CustomAuth realm="colab", nc=00000001, response="deadbeef12345678"',
            ("deadbeef12345678",),
        ),
        (
            "CustomAuth ts",
            'Authorization: CustomAuth id="abc", ts=1353832234, mac="secret_mac_value_99"',
            ("secret_mac_value_99",),
        ),
        (
            "CustomAuth host",
            'Authorization: CustomAuth key="k1", host=api.example.com, sig="secret_sig_999"',
            ("secret_sig_999",),
        ),
        (
            "CustomAuth leading host",
            'Authorization: CustomAuth host=api.example.com, sig="secret_sig_999"',
            ("secret_sig_999",),
        ),
        (
            "CustomAuth leading ts",
            'Authorization: CustomAuth ts=1353832234, mac="secret_mac_value_99"',
            ("secret_mac_value_99",),
        ),
    ):
        _assert_variants(f"R26-RFC {lbl}", raw_rfc, forbidden=forb_rfc, required=("[REDACTED]",))

    for lbl, raw_mc, forb_mc, req_mc in (
        (
            "Bearer tab val_loss",
            "Authorization: Bearer\ttok_SECRET_R26, val_loss=0.1234\tstatus=ok",
            ("tok_SECRET_R26",),
            ("Bearer", "[REDACTED]", "val_loss=0.1234", "status=ok"),
        ),
        (
            "Digest tab val_loss",
            'Authorization: Digest\tusername="alice", val_loss=0.1234\tstatus=ok',
            ("alice",),
            ("Digest", "[REDACTED]", "val_loss=0.1234", "status=ok"),
        ),
        (
            "Digest nc then val_loss",
            'Authorization: Digest\tusername="alice", nc=00000001, host=api.example.com, response="deadbeef", val_loss=0.1234\tstatus=ok',
            ("deadbeef",),
            ("Digest", "[REDACTED]", "val_loss=0.1234", "status=ok"),
        ),
        (
            "Digest trailing host preserved",
            'Authorization: Digest username="alice", response="deadbeef", host=api.example.com',
            ("deadbeef",),
            ("Digest", "[REDACTED]", "host=api.example.com"),
        ),
        (
            "CustomAuth trailing host preserved",
            'Authorization: CustomAuth key="k1", host=api.example.com',
            ("k1",),
            ("[REDACTED]", "host=api.example.com"),
        ),
        (
            "opaque tab metrics",
            "epoch=4\tAuthorization: fixtureopaquealpha\tval_loss=0.1234\tstatus: ok",
            ("fixtureopaquealpha",),
            ("epoch=4", "[REDACTED]", "val_loss=0.1234", "status: ok"),
        ),
        (
            "CustomAuth space ts",
            'Authorization: CustomAuth id="abc" ts=1353832234 mac="secret_mac_value_99"',
            ("secret_mac_value_99",),
            ("[REDACTED]",),
        ),
        (
            "CustomAuth space timestamp",
            'Authorization: CustomAuth key="k1" timestamp=1700000000 sig="secret_sig_999"',
            ("secret_sig_999",),
            ("[REDACTED]",),
        ),
        (
            "CustomAuth space host",
            'Authorization: CustomAuth key="k1" host=api.example.com sig="secret_sig_999"',
            ("secret_sig_999",),
            ("[REDACTED]",),
        ),
        (
            "CustomAuth leading host/ts space",
            'Authorization: CustomAuth host=api.example.com ts=1353832234 sig="secret_sig_999"',
            ("secret_sig_999",),
            ("[REDACTED]",),
        ),
        (
            "CustomAuth trailing host/ts space preserved",
            'Authorization: CustomAuth key="k1" host=api.example.com',
            ("k1",),
            ("[REDACTED]", "host=api.example.com"),
        ),
        (
            "CustomAuth mixed comma then space",
            'Authorization: CustomAuth realm="colab", nonce="n1" response="deadbeef12345678"',
            ("deadbeef12345678",),
            ("[REDACTED]",),
        ),
        (
            "No-scheme param preserves trailing metric",
            'Authorization: token="tok_secret_123", val_loss=0.1234',
            ("tok_secret_123",),
            ("[REDACTED]", "val_loss=0.1234"),
        ),
        (
            "Digest comma-tab across JSON",
            'Authorization: Digest\tusername="alice",\tresponse="deadbeef12345678"',
            ("deadbeef12345678",),
            ("Digest", "[REDACTED]"),
        ),
        (
            "Digest comma-tab preserves metric",
            'Authorization: Digest\tusername="alice",\tval_loss=0.1234',
            ("alice",),
            ("Digest", "[REDACTED]", "val_loss=0.1234"),
        ),
        (
            "acc/loss/step_time_ms",
            "Proxy-Authorization: fixtureopaquealpha\tacc=0.95\tloss=0.12\tstep_time_ms=42.5",
            ("fixtureopaquealpha",),
            ("[REDACTED]", "acc=0.95", "loss=0.12", "step_time_ms=42.5"),
        ),
    ):
        _assert_variants(f"R26-MetricCtrl {lbl}", raw_mc, forbidden=forb_mc, required=req_mc)

    # ------------------------------------------------------------------
    # 2. P1-2 CustomScheme\t padded Base64, tok_...=, comma params, space params + TSV controls + ReDoS
    # ------------------------------------------------------------------
    for lbl, raw_ct, forb_ct in (
        ("b64 single pad", "Authorization: CustomScheme\tZml4dHVyZUNyZWQ=", ("Zml4dHVyZUNyZWQ",)),
        ("b64 double pad", "Authorization: CustomScheme\tYWxpY2U6c2VjcmV0==", ("YWxpY2U6c2VjcmV0",)),
        ("tok_ trailing =", "Authorization: CustomScheme\ttok_abc12345=", ("tok_abc12345",)),
        ("sk_ trailing ==", "Authorization: CustomScheme\tsk_live_abc123==", ("sk_live_abc123",)),
        (
            "comma user/response",
            "Authorization: CustomScheme\tuser=alice, response=deadbeef12345678",
            ("deadbeef12345678",),
        ),
        (
            "comma id/mac",
            'Authorization: CustomScheme\tid="dh37fgj492je", mac="6R4rV5iE+NPoym+WwjeHzjA="',
            ("6R4rV5iE+NPoym+WwjeHzjA=",),
        ),
        (
            "comma client_id/sig",
            "Authorization: CustomScheme\tclient_id=c1, sig=secret_sig_999",
            ("secret_sig_999",),
        ),
        (
            "comma cnonce/response",
            'Authorization: CustomScheme\tcnonce="abc", response="deadbeef1234"',
            ("deadbeef1234",),
        ),
        (
            "comma opaque/digest",
            'Authorization: CustomScheme\topaque="xyz", digest="deadbeef1234"',
            ("deadbeef1234",),
        ),
        (
            "comma foo/token",
            "Authorization: CustomScheme\tfoo=bar, token=tok_SECRET_999",
            ("tok_SECRET_999",),
        ),
        (
            "space realm response",
            'Authorization: CustomScheme\trealm="colab" response="deadbeef12345678"',
            ("deadbeef12345678",),
        ),
        (
            "space Credential Signature",
            "Authorization: CustomScheme\tCredential=AKIA1234567890 Signature=abcdef0123456789",
            ("AKIA1234567890", "abcdef0123456789"),
        ),
        (
            "space quoted pair",
            'Authorization: CustomScheme\t"tok1_PART" "tok2_SECRET_999"',
            ("tok1_PART", "tok2_SECRET_999"),
        ),
        ("short 4char b64 YTo=", "Authorization: CustomScheme\tYTo=", ("YTo=",)),
        ("short 4char b64 YQ==", "Authorization: CustomScheme\tYQ==", ("YQ==",)),
        (
            "b64 in parens",
            '("Authorization: CustomScheme\tZml4dHVyZUNyZWQ=")',
            ("Zml4dHVyZUNyZWQ",),
        ),
        (
            "space user/response",
            "Authorization: CustomScheme\tuser=alice response=deadbeef12345678",
            ("deadbeef12345678",),
        ),
        (
            "space ts/host bridge",
            'Authorization: CustomScheme\tmac="abc" ts=1353832234 host=api.example.com sig="secret_sig_999"',
            ("secret_sig_999",),
        ),
        (
            "comma then space mixed",
            "Authorization: CustomScheme\tCredential=AKIA1234567890, SignedHeaders=host Signature=abcdef0123456789",
            ("AKIA1234567890", "abcdef0123456789"),
        ),
        (
            "Proxy-Auth space then comma",
            "Proxy-Authorization: CustomScheme\tCredential=AKIA1234567890 Signature=abcdef0123456789, extra=secret_val_99",
            ("AKIA1234567890", "abcdef0123456789", "secret_val_99"),
        ),
    ):
        _assert_variants(f"R26-CustomTab {lbl}", raw_ct, forbidden=forb_ct, required=("[REDACTED]",))

    # Bare 1x/2x JSON string wrapping for padded Base64 and tok_...=
    for raw_bare, forb_bare in (
        ("Authorization: CustomScheme\tZml4dHVyZUNyZWQ=", "Zml4dHVyZUNyZWQ"),
        ("Authorization: CustomScheme\ttok_abc12345=", "tok_abc12345"),
        ("Authorization: CustomScheme\tYTo=", "YTo="),
    ):
        for bare_payload in (json.dumps(raw_bare), json.dumps(json.dumps(raw_bare))):
            out_bare = _redact_colab_secrets(bare_payload)
            assert forb_bare not in out_bare, (raw_bare, out_bare)
            assert "[REDACTED]" in out_bare, (raw_bare, out_bare)
            assert _redact_colab_secrets(out_bare) == out_bare

    for tsv_field in (
        "INFO\ttraining_done",
        "checkpoint_saved",
        "step_100",
        "epoch_010",
        "checkpoint_v2",
        "/tmp/ckpt.pt",
        "127.0.0.1",
        "v1.2.3.4",
        "2026-12-09T12:00:00Z",
        "Worker_A",
        "model=resnet50",
        'model="resnet50"',
        'dataset=""',
        "dataset=''",
        "err=",
        "model=resnet50 INFO",
        "model=resnet50, val_loss=0.1234",
        "dataset=cifar10",
        "checkpoint=saved",
        "val_loss=nan",
        "foo=bar",
        "val_loss=0.1234",
    ):
        req_fields = tuple(p for p in tsv_field.split("\t") if p)
        _assert_variants(
            f"R26-TSV {tsv_field}",
            f"Authorization: fixtureopaquealpha\t{tsv_field}",
            forbidden=("fixtureopaquealpha",),
            required=("[REDACTED]", *req_fields),
        )

    for raw_host, sec_host in (
        ("Authorization: CustomScheme\tZml4dHVyZUNyZWQ= Host:\texample.com", "Zml4dHVyZUNyZWQ"),
        ('Authorization: CustomScheme\t"tok1_PART" Host:\texample.com', "tok1_PART"),
    ):
        _assert_variants(
            f"R26-Host {sec_host}",
            raw_host,
            forbidden=(sec_host,),
            required=("[REDACTED]", "Host:", "example.com"),
        )

    for redos_p in (
        "Authorization: opaque" + "\t" * 40000 + "checkpoint_saved",
        "Authorization: opaque" + " " * 40000 + "status=401",
        "Authorization: CustomScheme\ta=b" + " " * 40000 + "x",
        'Authorization: Digest username="a"' + ", host=api.example.com" * 20000,
        'Authorization: CustomAuth key="k1"' + " host=api.example.com" * 20000 + " status=ok",
        'Authorization: CustomAuth key="k1"' + " host=x, host=x" * 10000 + " status=ok",
        'Authorization: \\\\\\"' + "\\" * 40000 + "x",
    ):
        t0 = time.perf_counter()
        _redact_colab_secrets(redos_p)
        assert time.perf_counter() - t0 < 1.5

    # ------------------------------------------------------------------
    # 3. P1-4 unwrapped metrics, wrapped eval_phase_2, punctuation suffixes, quote reset, & OAuthSp vw=8..28
    # ------------------------------------------------------------------
    for bname, bstyle in (
        ("SQUARE", box.SQUARE),
        ("SIMPLE", box.SIMPLE),
        ("MINIMAL", box.MINIMAL),
    ):
        for st0, st1 in (("train", "eval"), ("alpha", "beta")):
            for metric_val in ("42", "200", "1.234", "95.2%", ".1234"):
                raw_u = _render_tbl(
                    [(st0, "X-Goog-Colab-Token", "tok_SECRET_12345"), (st1, "", metric_val)],
                    bstyle=bstyle,
                )
                _assert_variants(
                    f"R26-P1-4 unwrapped {bname} {st0}/{st1} {metric_val}",
                    raw_u,
                    forbidden=("tok_SECRET_12345",),
                    required=("[REDACTED]", metric_val),
                    eval_line_check=(st1, metric_val),
                )

        for st0, st1 in (("train", "eval_phase_2"), ("alpha", "beta_phase_2")):
            for metric_val in ("0.1234", "ok"):
                raw_ep = _render_tbl(
                    [(st0, "X-Goog-Colab-Token", "tok_SECRET_12345"), (st1, "", metric_val)],
                    bstyle=bstyle,
                    widths=(5, 19, 16),
                )
                _assert_variants(
                    f"R26-P1-4 wrapped-stage {bname} {st0}/{st1} {metric_val}",
                    raw_ep,
                    forbidden=("tok_SECRET_12345",),
                    required=("[REDACTED]",),
                    eval_line_check=(st1[:5], metric_val),
                )

        for sfx in ("=", "==", "-", "_", "/", ".", ","):
            tok_sfx = "tok_SECRET_12345" + sfx
            for w_opt in (None, (8, 19, 24), (8, 19, len(tok_sfx))):
                for metric_val in ("0.1234", "ok"):
                    raw_sfx = _render_tbl(
                        [("train", "X-Goog-Colab-Token", tok_sfx), ("eval", "", metric_val)],
                        bstyle=bstyle,
                        widths=w_opt,
                    )
                    _assert_variants(
                        f"R26-P1-4 sfx={sfx!r} {bname} w={w_opt} {metric_val}",
                        raw_sfx,
                        forbidden=("tok_SECRET_12345",),
                        required=("[REDACTED]",),
                        eval_line_check=("eval", metric_val),
                    )

        # 3-row unwrapped tables with non-eval stage labels must preserve metrics
        for rows_u3, req_u3 in (
            (
                [
                    ("train", "X-Goog-Colab-Token", "tok_SECRET_12345"),
                    ("beta", "", "42"),
                    ("gamma", "", "0.5"),
                ],
                ("beta", "42", "gamma", "0.5", "[REDACTED]"),
            ),
            (
                [
                    ("s1", "X-Goog-Colab-Token", "tok_SECRET_12345"),
                    ("s2", "", "42"),
                    ("s3", "", "200"),
                ],
                ("s2", "42", "s3", "200", "[REDACTED]"),
            ),
            (
                [
                    ("train", "X-Goog-Colab-Token", "tok_SECRET_abcde"),
                    ("beta", "", "ok"),
                    ("gamma", "", "0.5"),
                ],
                ("beta", "ok", "gamma", "0.5", "[REDACTED]"),
            ),
        ):
            raw_u3 = _render_tbl(rows_u3, bstyle=bstyle)
            _assert_variants(
                f"R26-P1-4 3row unwrapped {bname} {rows_u3[1][0]}/{rows_u3[1][2]}",
                raw_u3,
                forbidden=("tok_SECRET",),
                required=req_u3,
                eval_line_check=(rows_u3[1][0], rows_u3[1][2]),
            )

        # Space-wrapped Col 0 co-wrap positive controls (digit tail, AWS4 vw=15, ok tail)
        raw_sw_dig = _render_tbl(
            [
                ("train stage", "X-Goog-Colab-Token", "tok_secret_key_9876543210"),
                ("eval", "", "0.1234"),
            ],
            bstyle=bstyle,
            widths=(8, 19, 15),
        )
        _assert_variants(
            f"R26-P1-4 space-wrap col0 digit tail {bname}",
            raw_sw_dig,
            forbidden=("tok_secret", "9876543210"),
            required=("eval", "0.1234", "[REDACTED]"),
            eval_line_check=("eval", "0.1234"),
        )
        raw_sw_aws = _render_tbl(
            [
                (
                    "train stage alpha",
                    "Authorization",
                    "AWS4-HMAC-SHA256 Credential=AKIA1234567890/us-east-1/s3/aws4_request, Signature=deadbeef12345678",
                ),
                ("eval", "", "0.1234"),
            ],
            bstyle=bstyle,
            widths=(10, 19, 15),
        )
        _assert_variants(
            f"R26-P1-4 space-wrap col0 AWS4 vw=15 {bname}",
            raw_sw_aws,
            forbidden=("AKIA1234", "deadbeef"),
            required=("eval", "0.1234", "[REDACTED]"),
            eval_line_check=("eval", "0.1234"),
        )
        raw_sw_ok = _render_tbl(
            [
                ("train stage alpha", "X-Goog-Colab-Token", "tok_secret_key_abcdefok"),
                ("eval", "", "0.1234"),
            ],
            bstyle=bstyle,
            widths=(8, 19, 21),
        )
        _assert_variants(
            f"R26-P1-4 space-wrap col0 ok tail {bname}",
            raw_sw_ok,
            forbidden=("tok_secret", "abcdef"),
            required=("eval", "0.1234", "[REDACTED]"),
            eval_line_check=("eval", "0.1234"),
        )
        assert "ok" not in _redact_colab_secrets(raw_sw_ok).splitlines()[4]

        # Backslash-quote split across wrap boundary in quoted Bearer
        raw_bs_split = _render_tbl(
            [
                (
                    "train_stage_abcdefghijkl_mnopqrst_uvwxyz",
                    "Authorization",
                    'Bearer "1234567890123\\"SECRET_LINE_3\\"SECRET_LINE_4"',
                ),
                ("eval", "", '"quoted_note"'),
            ],
            bstyle=bstyle,
            widths=(8, 19, 15),
        )
        _assert_variants(
            f"R26-P1-4 Bearer split-bs quote {bname}",
            raw_bs_split,
            forbidden=("123456", "SECRET_LINE_3", "SECRET_LINE_4"),
            required=("Bearer [REDACTED]", "eval", '"quoted_note"'),
            eval_line_check=("eval", '"quoted_note"'),
        )

        # Quoted Bearer reset after closing quote on exact-width aligned row
        raw_bq_reset = _render_tbl(
            [
                (
                    "train_stage_abcdefghijkl",
                    "Authorization",
                    'Bearer "1234567890123456789012345678"',
                ),
                ("eval", "", '"quoted_note"'),
            ],
            bstyle=bstyle,
            widths=(8, 19, 15),
        )
        _assert_variants(
            f"R26-P1-4 BearerQ quote reset {bname}",
            raw_bq_reset,
            forbidden=("123456", "567890"),
            required=("Bearer [REDACTED]", "eval", '"quoted_note"'),
            eval_line_check=("eval", '"quoted_note"'),
        )

        # OAuthSp (space inside quoted realm) sweep across vw=8..28
        for vw in range(8, 29):
            raw_osp = _render_tbl(
                [
                    (
                        "train_stage_long_name_alpha_beta_gamma_delta_epsilon_zeta",
                        "Authorization",
                        'OAuth realm="my colab", oauth_consumer_key="ck1234", oauth_token="ot_secret_999", oauth_signature="sig_secret_888"',
                    ),
                    ("eval", "", "val_loss=0.1234"),
                ],
                bstyle=bstyle,
                widths=(8, 19, vw),
            )
            _assert_variants(
                f"R26-P1-4 OAuthSp {bname} vw={vw}",
                raw_osp,
                forbidden=("ck12", "ot_s", "999", "sig_", "888"),
                required=("eval", "val_loss", "[REDACTED]"),
            )

    # ------------------------------------------------------------------
    # 4. P1-1 grouped 3-col lowercase HTTP/2 headers & field labels
    # ------------------------------------------------------------------
    for bname, bstyle in (
        ("SQUARE", box.SQUARE),
        ("SIMPLE", box.SIMPLE),
        ("MINIMAL", box.MINIMAL),
    ):
        for hdr_r1 in (
            "X-Goog-Colab-Token:",
            "X-Colab-Runtime-Proxy-Token:",
            "x-goog-colab-token:",
            "Authorization:",
        ):
            for r2_hdr, r2_val in (
                ("content-type", "application/json; charset=utf-8"),
                ("user-agent", "curl/8.0"),
                ("x-request-id", "req_99"),
                ("x-b3-traceid", "trace_42"),
                ("status", "ok"),
                ("method", "GET"),
                ("endpoint", "/v1/run"),
                ("model", "resnet50"),
                ("run_id", "r_42"),
                ("gpu", "T4"),
                ("timeout", "30s"),
                ("region", "us-west1"),
                ("user_id", "u_12"),
                ("custom_meta", "val_ok"),
                (":path", "/v1/run"),
                (":method", "POST"),
                ("http2-settings", "AAMAAABkAAQAoAAAAAIAAAAA"),
                ("x-2fa-mode", "strict"),
            ):
                raw_h2 = _render_tbl(
                    [("train", hdr_r1, "tok_SECRET_HTTP2_99"), ("", r2_hdr, r2_val)],
                    bstyle=bstyle,
                    width=120,
                )
                _assert_variants(
                    f"R26-P1-1 {bname} {hdr_r1} {r2_hdr}",
                    raw_h2,
                    forbidden=("tok_SECRET_HTTP2_99",),
                    required=(r2_hdr, r2_val, "[REDACTED]"),
                )
        # Plain lowercase opaque secret beside HTTP/2 & field labels (expand=False/True)
        for expand_opt in (False, True):
            for r2_hdr, r2_val in (
                ("content-type", "application/json"),
                ("status", "ok"),
                ("model", "resnet50"),
                ("run_id", "r_42"),
                (":path", "/v1/run"),
                ("http2-settings", "AAMAAABkAAQAoAAAAAIAAAAA"),
                ("x-2fa-mode", "strict"),
                ("custom_meta", "val_ok"),
                ("custom_meta", "ok"),
            ):
                raw_op = _render_tbl(
                    [("train", "X-Goog-Colab-Token:", "myopaquevalue"), ("", r2_hdr, r2_val)],
                    bstyle=bstyle,
                    expand=expand_opt,
                    width=120,
                )
                _assert_variants(
                    f"R26-P1-1 opaque {bname} exp={expand_opt} {r2_hdr}",
                    raw_op,
                    forbidden=("myopaquevalue",),
                    required=(r2_hdr, r2_val, "[REDACTED]"),
                )
        # Positive wrapped 3-col controls with lowercase hyphenated tokens in Col 1
        for tok_hyp, c2_hyp, c2_hyp_req in (
            ("sk-live-abc12345", "checkpoint saved", ("checkpoint", "saved")),
            ("my-secret-token", "checkpoint saved", ("checkpoint", "saved")),
            ("alpha-beta-gamma", "val_loss: 0.1234", ("0.1234",)),
        ):
            tbl_sk = Table(box=bstyle)
            tbl_sk.add_column("Stage", overflow="fold")
            tbl_sk.add_column("Auth", max_width=20, overflow="fold")
            tbl_sk.add_column("Loss", max_width=10, overflow="fold")
            tbl_sk.add_row("train", f"X-Goog-Colab-Token: {tok_hyp}", c2_hyp)
            buf_sk = io.StringIO()
            Console(file=buf_sk, width=65, force_terminal=False).print(tbl_sk)
            _assert_variants(
                f"R26-P1-1 wrap {tok_hyp} {bname}",
                buf_sk.getvalue(),
                forbidden=(tok_hyp,),
                required=(*c2_hyp_req, "[REDACTED]"),
            )
