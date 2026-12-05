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
