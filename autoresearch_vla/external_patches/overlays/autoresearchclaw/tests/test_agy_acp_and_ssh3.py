"""Tests for native stdio ACP (`agy acp --stdio`), SshRemoteSandbox ssh3 flags, and Stage 15 stop."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from researchclaw.config import RCConfig, SshRemoteConfig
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
            # Simulate server-to-client permission request before emitting text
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
        r1 = client.chat([{"role": "user", "content": "Hello VLA"}])
        assert "ECHO(gemini-4-neon-medium):" in r1.content
        assert "Hello VLA" in r1.content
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


def test_rc_config_loads_acp_stdio_and_stop_after_stage(tmp_path: Path) -> None:
    kb = tmp_path / "kb"
    kb.mkdir()
    cfg = RCConfig.from_dict(
        {
            "project": {"name": "vla-mem", "mode": "full-auto"},
            "research": {"topic": "Episodic memory for RoboMME VLA"},
            "runtime": {"timezone": "Asia/Shanghai", "stop_after_stage": 15},
            "notifications": {"channel": "console"},
            "knowledge_base": {"backend": "markdown", "root": "kb"},
            "llm": {
                "provider": "acp",
                "primary_model": "gemini-4-neon-high",
                "acp": {"agent": "agy", "transport": "stdio"},
            },
            "experiment": {
                "mode": "ssh_remote",
                "metric_key": "proxy_score",
                "metric_direction": "maximize",
                "ssh_remote": {
                    "host": "ssh3",
                    "remote_workdir": "/mnt/bigdata/qinning/autoresearch/rc_runs",
                    "isolate_network": False,
                    "override_home": False,
                    "env_vars": {"HF_ENDPOINT": "https://hf-mirror.com"},
                },
            },
        },
        project_root=tmp_path,
    )
    assert cfg.runtime.stop_after_stage == 15
    assert cfg.llm.acp.transport == "stdio"
    assert cfg.llm.acp.model == "gemini-4-neon-high"
    assert cfg.experiment.ssh_remote.isolate_network is False
    assert cfg.experiment.ssh_remote.override_home is False
    assert dict(cfg.experiment.ssh_remote.env_vars) == {"HF_ENDPOINT": "https://hf-mirror.com"}
