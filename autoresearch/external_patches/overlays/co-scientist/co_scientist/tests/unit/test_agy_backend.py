"""Unit tests for the Agy CLI backend (`agy_cli`) and PriorIdeasSearchTool."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import pytest

from co_scientist.config import Config
from co_scientist.llm.budgets import TokenBudget
from co_scientist.llm.cli_backend.agy import AgyCliProvider, sanitize_gemini_schema
from co_scientist.llm.provider import check_backend, get_provider
from co_scientist.llm.routing import route
from co_scientist.llm.tool_loop import run_tool_loop
from co_scientist.llm.types import AgentCallSpec, CachedBlock, CallContext
from co_scientist.tools.base import ToolCtx, ToolResult
from co_scientist.tools.registry import ToolRegistry


def _make_fake_agy(tmp_path: Path, script_body: str) -> Path:
    py_script = tmp_path / "fake_agy.py"
    py_script.write_text(script_body, encoding="utf-8")
    launcher = tmp_path / "fake-agy"
    launcher.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{py_script}" "$@"\n',
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    return launcher


async def _session(conn, cfg: Config, sid: str) -> TokenBudget:
    from co_scientist.models import ResearchPlan, Session
    from co_scientist.storage.repos import sessions as sess_repo

    now = datetime.now(UTC)
    await sess_repo.insert(
        conn,
        Session(
            id=sid,
            created_at=now,
            updated_at=now,
            status="running",
            research_goal="embodied VLA memory",
            research_plan=ResearchPlan(objective="embodied VLA memory"),
            config_snapshot={},
            budget_tokens=1_000_000,
            budget_usd=10.0,
            wall_deadline=now + timedelta(hours=1),
        ),
    )
    return TokenBudget(cfg=cfg, budget_tokens=1_000_000, budget_usd=10.0)


def test_agy_check_backend_rejects_old_version_and_accepts_modern(tmp_path: Path) -> None:
    old_bin = _make_fake_agy(
        tmp_path / "old",
        'import os, sys\n'
        'os.makedirs(os.path.dirname(__file__), exist_ok=True)\n'
        'if "--version" in sys.argv: print("1.0.6"); sys.exit(0)\n',
    ) if False else None
    old_dir = tmp_path / "old_dir"
    old_dir.mkdir()
    old_bin = _make_fake_agy(
        old_dir,
        'import sys\nif "--version" in sys.argv:\n    print("1.0.6")\n    sys.exit(0)\n',
    )
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(old_bin)
    st_old = check_backend(cfg)
    assert not st_old.ok
    assert not st_old.supported

    ok_dir = tmp_path / "ok_dir"
    ok_dir.mkdir()
    ok_bin = _make_fake_agy(
        ok_dir,
        'import os, sys\n'
        'if os.environ.get("GEMINI_API_KEY"):\n    sys.exit(9)\n'
        'if "--version" in sys.argv:\n    print("1.5.24")\n    sys.exit(0)\n'
        'if "models" in sys.argv:\n    print("gemini-4-neon-high\\tNeon High")\n    sys.exit(0)\n',
    )
    cfg.llm.agy_cli.binary = str(ok_bin)
    st_ok = check_backend(cfg)
    assert st_ok.ok
    assert st_ok.version == "1.5.24"


def test_agy_routing_preserves_thinking_budget_and_schema_sanitizer() -> None:
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.models.generation = "gemini-4-neon-xhigh"
    r = route(cfg, "generation", "literature")
    assert r.model == "gemini-4-neon-xhigh"
    assert r.thinking_tokens == cfg.thinking.generation_literature

    cleaned = sanitize_gemini_schema(
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": "TopSchema",
            "type": "object",
            "additionalProperties": False,
            "$defs": {
                "NestedItem": {
                    "title": "NestedItem",
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "version": {"type": "integer", "enum": [1], "default": 1},
                    },
                }
            },
            "properties": {
                "schema_version": {"type": "integer", "enum": [1], "default": 1},
                "literal_int": {"const": 3},
                "literal_str": {"const": "fixed_mode"},
                "choice": {
                    "anyOf": [
                        {"$ref": "#/$defs/NestedItem"},
                        {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "rank": {"type": "integer", "enum": [2], "default": 2}
                            },
                        },
                    ]
                },
            },
        }
    )
    assert "additionalProperties" not in cleaned
    assert "title" not in cleaned
    assert "$schema" not in cleaned
    assert cleaned["properties"]["schema_version"] == {
        "type": "integer",
        "minimum": 1,
        "maximum": 1,
    }
    assert cleaned["properties"]["literal_int"] == {
        "type": "integer",
        "minimum": 3,
        "maximum": 3,
    }
    assert cleaned["properties"]["literal_str"] == {
        "type": "string",
        "enum": ["fixed_mode"],
    }
    nested_def = cleaned["$defs"]["NestedItem"]
    assert "additionalProperties" not in nested_def
    assert "title" not in nested_def
    assert nested_def["properties"]["version"] == {
        "type": "integer",
        "minimum": 1,
        "maximum": 1,
    }
    ref_branch, inline_branch = cleaned["properties"]["choice"]["anyOf"]
    assert ref_branch == {"$ref": "#/$defs/NestedItem"}
    assert "additionalProperties" not in inline_branch
    assert inline_branch["properties"]["rank"] == {
        "type": "integer",
        "minimum": 2,
        "maximum": 2,
    }


def test_sanitize_gemini_schema_non_int_str_const_and_multi_element_numeric_enum() -> None:
    cleaned = sanitize_gemini_schema(
        {
            "type": "object",
            "properties": {
                "bool_const_bare": {"const": True},
                "bool_const_typed": {"type": "boolean", "const": False},
                "float_const": {"const": 0.25},
                "none_const_bare": {"const": None},
                "none_const_typed": {"type": "null", "const": None},
                "nullable_union": {"anyOf": [{"type": "string"}, {"const": None}]},
                "int_multi_enum_typed": {"type": "integer", "enum": [1, 2, 4, 8]},
                "int_multi_enum_bare": {"enum": [5, 2, 3]},
                "float_multi_enum": {"type": "number", "enum": [0.1, 0.5, 1.0]},
                "mixed_num_enum": {"enum": [1, 2.5]},
                "bool_enum": {"enum": [True, False]},
                "str_enum": {"type": "string", "enum": ["fast", "accurate"]},
                "nullable_str_enum": {"enum": ["fast", "accurate", None]},
                "nullable_int_enum": {"enum": [1, 2, None]},
                "null_only_enum": {"enum": [None]},
                "empty_enum": {"enum": []},
                "hetero_enum": {"enum": [1, "two"]},
                "nonfinite_num_enum": {"enum": [1.0, float("inf"), float("nan")]},
                "order_min_before_enum": {"minimum": 5, "enum": [2, 4, 6]},
                "order_enum_before_min": {"enum": [2, 4, 6], "minimum": 5},
            },
        }
    )
    props = cleaned["properties"]
    assert props["bool_const_bare"] == {"type": "boolean"}
    assert props["bool_const_typed"] == {"type": "boolean"}
    assert props["float_const"] == {"type": "number", "minimum": 0.25, "maximum": 0.25}
    assert props["none_const_bare"] == {}
    assert props["none_const_typed"] == {"type": "null"}
    assert props["nullable_union"] == {"anyOf": [{"type": "string"}, {}]}
    assert props["int_multi_enum_typed"] == {"type": "integer", "minimum": 1, "maximum": 8}
    assert props["int_multi_enum_bare"] == {"type": "integer", "minimum": 2, "maximum": 5}
    assert props["float_multi_enum"] == {"type": "number", "minimum": 0.1, "maximum": 1.0}
    assert props["mixed_num_enum"] == {"type": "number", "minimum": 1, "maximum": 2.5}
    assert props["bool_enum"] == {"type": "boolean"}
    assert props["str_enum"] == {"type": "string", "enum": ["fast", "accurate"]}
    assert props["nullable_str_enum"] == {"type": "string", "enum": ["fast", "accurate"]}
    assert props["nullable_int_enum"] == {"type": "integer", "minimum": 1, "maximum": 2}
    assert props["null_only_enum"] == {}
    assert props["empty_enum"] == {}
    assert props["hetero_enum"] == {}
    assert props["nonfinite_num_enum"] == {"type": "number", "minimum": 1.0, "maximum": 1.0}
    assert props["order_min_before_enum"] == {"type": "integer", "minimum": 5, "maximum": 6}
    assert props["order_enum_before_min"] == {"type": "integer", "minimum": 5, "maximum": 6}
    json.dumps(cleaned, allow_nan=False)


def test_agy_omits_conflicting_effort_flag_when_model_id_has_tier_suffix(tmp_path: Path) -> None:
    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.24')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    cfg.models.generation = "gemini-4-neon-medium"
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)

    cap = tmp_path / "cap"
    cap.mkdir()
    spec = AgentCallSpec(
        route=route(cfg, "generation", "literature"),
        system_blocks=[],
        user_blocks=[CachedBlock("hi")],
        tools=[],
        max_output_tokens=256,
    )
    inv = provider.build_invocation(
        spec,
        CallContext(session_id="s", task_id=None, agent="generation", action="a"),
        cap,
    )
    assert "--effort" not in inv.argv

    cfg.models.generation = "gemini-pro-orchestrator"
    spec_orch = AgentCallSpec(
        route=route(cfg, "generation", "literature"),
        system_blocks=[],
        user_blocks=[CachedBlock("hi")],
        tools=[],
        max_output_tokens=256,
    )
    inv_orch = provider.build_invocation(
        spec_orch,
        CallContext(session_id="s", task_id=None, agent="generation", action="a"),
        cap,
    )
    assert "--effort" not in inv_orch.argv

    cfg.models.generation = "gemini-4-neon"
    spec_base = AgentCallSpec(
        route=route(cfg, "generation", "literature"),
        system_blocks=[],
        user_blocks=[CachedBlock("hi")],
        tools=[],
        max_output_tokens=256,
    )
    inv_base = provider.build_invocation(
        spec_base,
        CallContext(session_id="s", task_id=None, agent="generation", action="a"),
        cap,
    )
    assert "--effort" in inv_base.argv


def test_agy_build_invocation_hardens_sandbox_and_settings_deny_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import co_scientist.llm.cli_backend.agy as agy_mod

    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.25')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    cfg.models.generation = "gemini-4-neon-high"
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)

    from co_scientist.llm.cli_backend.agy import _AGY_DENY_RULES

    expected_deny = {
        "command(*)",
        "read_file(*)",
        "write_file(*)",
        "read_url(*)",
        "mcp(*)",
        "execute_url(*)",
        "download_url(*)",
    }
    assert set(_AGY_DENY_RULES) == expected_deny
    assert len(_AGY_DENY_RULES) == 7
    assert "unsandboxed(*)" not in _AGY_DENY_RULES

    # 1. Normal inline prompt: NO --dangerously-skip-permissions, YES --sandbox & exact 7 active deny rules
    cap_inline = tmp_path / "cap_inline"
    cap_inline.mkdir()
    spec_inline = AgentCallSpec(
        route=route(cfg, "generation", "literature"),
        system_blocks=[CachedBlock("sys")],
        user_blocks=[CachedBlock("propose idea")],
        tools=[],
        max_output_tokens=256,
    )
    inv_inline = provider.build_invocation(
        spec_inline,
        CallContext(session_id="s", task_id=None, agent="generation", action="a"),
        cap_inline,
    )
    assert "--dangerously-skip-permissions" not in inv_inline.argv
    assert "--sandbox" in inv_inline.argv
    assert "--disable-slash-commands" in inv_inline.argv
    assert "--settings" in inv_inline.argv
    settings_path = Path(inv_inline.argv[inv_inline.argv.index("--settings") + 1])
    assert settings_path.is_file()
    settings_inline = json.loads(settings_path.read_text(encoding="utf-8"))
    assert settings_inline["allowNonWorkspaceAccess"] is False
    assert settings_inline["permissions"]["allow"] == []
    assert set(settings_inline["permissions"]["deny"]) == expected_deny
    assert len(settings_inline["permissions"]["deny"]) == 7
    mode_inline = json.loads((cap_inline / "_agy_mode.json").read_text(encoding="utf-8"))
    assert not mode_inline.get("stream_json")

    # 2. Prompt exceeding threshold uses `--input-format stream-json --output-format stream-json`
    # over stdin instead of `request_prompt.md`, records `"stream_json": True`, and keeps all 7 deny rules!
    monkeypatch.setattr(agy_mod, "_PROMPT_FILE_THRESHOLD_BYTES", 32)
    cap_stream = tmp_path / "cap_stream"
    cap_stream.mkdir()
    inv_stream = provider.build_invocation(
        spec_inline,
        CallContext(session_id="s", task_id=None, agent="generation", action="a"),
        cap_stream,
    )
    assert "--dangerously-skip-permissions" not in inv_stream.argv
    assert "--input-format" in inv_stream.argv
    assert inv_stream.argv[inv_stream.argv.index("--input-format") + 1] == "stream-json"
    assert inv_stream.argv[inv_stream.argv.index("--output-format") + 1] == "stream-json"
    assert "-p" not in inv_stream.argv
    assert not (cap_stream / "request_prompt.md").exists()
    mode_stream = json.loads((cap_stream / "_agy_mode.json").read_text(encoding="utf-8"))
    assert mode_stream.get("stream_json") is True
    stdin_msg = json.loads(inv_stream.stdin.strip())
    assert stdin_msg["event"] == "user"
    assert stdin_msg["message"]["role"] == "user"
    assert "propose idea" in stdin_msg["message"]["content"]
    settings_stream = json.loads(
        Path(inv_stream.argv[inv_stream.argv.index("--settings") + 1]).read_text(encoding="utf-8")
    )
    assert settings_stream["allowNonWorkspaceAccess"] is False
    assert set(settings_stream["permissions"]["deny"]) == expected_deny
    assert len(settings_stream["permissions"]["deny"]) == 7

    # 3. `parse_outcome` parses NDJSON `stream-json` result envelopes identically to `--output-format json`
    stream_stdout = "\n".join(
        [
            json.dumps({"event": "init", "init": {"model": "gemini-4-neon-high"}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response"}}),
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": "STREAM_PARSED_OK",
                        "num_turns": 1,
                        "usage": {"input_tokens": 50, "output_tokens": 12, "cache_read_tokens": 3},
                    },
                }
            ),
        ]
    ) + "\n"
    out_stream = provider.parse_outcome(
        stdout=stream_stdout, stderr="", returncode=0, capture_dir=cap_stream
    )
    assert out_stream.text == "STREAM_PARSED_OK"
    assert out_stream.input_tokens == 50
    assert out_stream.output_tokens == 12
    assert out_stream.cache_read == 3

    # 4. In stream-json mode, truncated output missing `event == "result"` or empty `status` MUST fail closed!
    from co_scientist.llm.retry import CliBackendError

    truncated_stdout = "\n".join(
        [
            json.dumps({"event": "init", "init": {"model": "gemini-4-neon-high"}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response"}}),
        ]
    ) + "\n"
    with pytest.raises(CliBackendError, match="stream-json result event"):
        provider.parse_outcome(
            stdout=truncated_stdout, stderr="", returncode=0, capture_dir=cap_stream
        )

    empty_status_stdout = json.dumps(
        {"event": "result", "result": {"status": "", "response": "PARTIAL"}}
    ) + "\n"
    with pytest.raises(CliBackendError, match="agy failed"):
        provider.parse_outcome(
            stdout=empty_status_stdout, stderr="", returncode=0, capture_dir=cap_stream
        )


@pytest.mark.asyncio
async def test_agy_driven_multi_turn_tool_loop_and_env_scrubbing(
    tmp_cfg: Config, conn, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_file = tmp_path / "turn_count.txt"
    fake_bin = _make_fake_agy(
        tmp_path,
        f"""
import json, os, pathlib, sys
if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
    sys.stderr.write("metered key leaked\\n")
    sys.exit(99)
sf = pathlib.Path({str(state_file)!r})
turn = int(sf.read_text()) + 1 if sf.exists() else 1
sf.write_text(str(turn))
if turn == 1:
    out = {{"tool_calls": [{{"tool_name": "arxiv_search", "arxiv_search": {{"query": "robomme memory"}}}}]}}
else:
    out = {{"tool_calls": [{{"tool_name": "record_hypothesis", "record_hypothesis": {{"title": "Gated Episodic VLA Memory"}}}}]}}
print(json.dumps({{
    "status": "SUCCESS",
    "response": json.dumps(out),
    "structured_output": out,
    "num_turns": 1,
    "usage": {{"input_tokens": 120, "output_tokens": 40, "cache_read_tokens": 0}},
}}))
""",
    )
    monkeypatch.setenv("GEMINI_API_KEY", "should-be-scrubbed")
    monkeypatch.setenv("GOOGLE_API_KEY", "should-be-scrubbed")
    tmp_cfg.llm.provider = "agy_cli"
    tmp_cfg.llm.agy_cli.binary = str(fake_bin)
    tmp_cfg.models.generation = "gemini-4-neon-high"

    budget = await _session(conn, tmp_cfg, "ses_agy")
    client = get_provider(tmp_cfg, db=conn, budget=budget)
    assert isinstance(client, AgyCliProvider)
    assert client.runs_own_loop is False

    class StubArxivTool:
        name = "arxiv_search"
        description = "search arxiv"
        input_schema: ClassVar[dict[str, Any]] = {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        }

        async def call(self, args: dict, ctx: ToolCtx) -> ToolResult:
            return ToolResult(content={"results": [{"url": "https://arxiv.org/abs/2605.00001"}]})

    reg = ToolRegistry(tmp_cfg)
    reg._register(StubArxivTool())  # type: ignore[arg-type]

    spec = AgentCallSpec(
        route=route(tmp_cfg, "generation", "literature"),
        system_blocks=[CachedBlock("sys")],
        user_blocks=[CachedBlock("propose robomme memory improvement")],
        tools=[
            {"name": "arxiv_search", "description": "search", "input_schema": StubArxivTool.input_schema},
            {
                "name": "record_hypothesis",
                "description": "record",
                "input_schema": {
                    "type": "object",
                    "properties": {"title": {"type": "string"}},
                    "required": ["title"],
                },
            },
        ],
        max_output_tokens=512,
    )
    res = await run_tool_loop(
        client,
        spec=spec,
        ctx=CallContext(session_id="ses_agy", task_id=None, agent="generation", action="gen"),
        registry=reg,
        max_iters=4,
        force_terminal_tool="record_hypothesis",
    )
    assert res.iterations == 2
    assert res.seen_urls == {"https://arxiv.org/abs/2605.00001"}
    assert [t["name"] for t in res.tool_calls] == ["arxiv_search", "record_hypothesis"]
    assert res.tool_calls[-1]["args"] == {"title": "Gated Episodic VLA Memory"}


def test_agy_parse_outcome_rejects_print_timeout_payload_error_and_validates_multi_tool_names(
    tmp_path: Path,
) -> None:
    from co_scientist.llm.retry import CliBackendError, CliRetryableError

    fake_bin = _make_fake_agy(tmp_path, "print('1.5.25')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    cfg.models.generation = "gemini-4-neon-high"
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)

    cap_stream = tmp_path / "cap_stream_timeout"
    cap_stream.mkdir()
    (cap_stream / "_agy_mode.json").write_text(
        json.dumps({"mode": "text", "stream_json": True}), encoding="utf-8"
    )

    # 1. Live-reproduced agy 1.5.25 stream-json print_timeout returns RC=0 + status=SUCCESS + empty response
    #    with retryable=false; MUST fail as terminal CliBackendError (never amplify 6x retry!).
    timeout_stdout = (
        json.dumps(
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": "",
                    "finished_reason": "print_timeout",
                },
            }
        )
        + "\n"
    )
    timeout_stderr = 'AGY_ERROR: {"status":"DEADLINE_EXCEEDED","reason":"print_timeout","retryable":false}\n'
    with pytest.raises(CliBackendError, match="timed out") as pt_exc:
        provider.parse_outcome(
            stdout=timeout_stdout,
            stderr=timeout_stderr,
            returncode=0,
            capture_dir=cap_stream,
        )
    assert not isinstance(pt_exc.value, CliRetryableError)

    # 1b. print_timeout with partial non-empty response MUST still reject as terminal CliBackendError
    # and preserve AGY_ERROR / DEADLINE_EXCEEDED stderr diagnostics!
    partial_timeout_stdout = (
        json.dumps(
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": "Truncated partial answer...",
                    "finished_reason": "print_timeout",
                },
            }
        )
        + "\n"
    )
    with pytest.raises(CliBackendError, match="DEADLINE_EXCEEDED") as pt_partial_exc:
        provider.parse_outcome(
            stdout=partial_timeout_stdout,
            stderr=timeout_stderr,
            returncode=0,
            capture_dir=cap_stream,
        )
    assert not isinstance(pt_partial_exc.value, CliRetryableError)

    # 2. Non-empty payload.error must be rejected even when status=SUCCESS and RC=0
    err_stdout = (
        json.dumps(
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": "",
                    "error": "upstream backend failure",
                },
            }
        )
        + "\n"
    )
    with pytest.raises(CliBackendError, match="upstream backend failure"):
        provider.parse_outcome(
            stdout=err_stdout,
            stderr="",
            returncode=0,
            capture_dir=cap_stream,
        )

    # 3. Empty response with DEADLINE_EXCEEDED in stderr (even without finished_reason) must fail
    empty_deadline_stdout = (
        json.dumps(
            {
                "event": "result",
                "result": {"status": "SUCCESS", "response": ""},
            }
        )
        + "\n"
    )
    with pytest.raises(CliRetryableError, match="timed out"):
        provider.parse_outcome(
            stdout=empty_deadline_stdout,
            stderr='AGY_ERROR: {"status":"DEADLINE_EXCEEDED"}\n',
            returncode=0,
            capture_dir=cap_stream,
        )

    # 4. Non-empty response with a benign DEADLINE_EXCEEDED stderr warning still succeeds
    ok_stdout = (
        json.dumps(
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": "VALID_ANSWER",
                    "finished_reason": "stop",
                },
            }
        )
        + "\n"
    )
    ok_out = provider.parse_outcome(
        stdout=ok_stdout,
        stderr="transient warning: DEADLINE_EXCEEDED on attempt 1\n",
        returncode=0,
        capture_dir=cap_stream,
    )
    assert ok_out.text == "VALID_ANSWER"

    # 5. multi_tool response_text fallback validates tool_name against mode_meta["tool_names"]
    cap_mt = tmp_path / "cap_multi_tool"
    cap_mt.mkdir()
    (cap_mt / "_agy_mode.json").write_text(
        json.dumps({"mode": "multi_tool", "tool_names": ["arxiv_search"]}),
        encoding="utf-8",
    )
    fallback_payload = {
        "status": "SUCCESS",
        "response": json.dumps(
            {
                "tool_calls": [
                    {"tool_name": "hallucinated_shell", "hallucinated_shell": {"cmd": "rm -rf /"}},
                    {"tool_name": "arxiv_search", "arxiv_search": {"query": "vla memory"}},
                ],
                "final_response": "",
            }
        ),
    }
    mt_out = provider.parse_outcome(
        stdout=json.dumps(fallback_payload),
        stderr="",
        returncode=0,
        capture_dir=cap_mt,
    )
    assert mt_out.stop_reason == "tool_use"
    assert mt_out.raw["tool_uses"] == [
        {"name": "arxiv_search", "input": {"query": "vla memory"}}
    ]

    # Only undeclared tool in response_text fallback -> ignored, stop_reason remains end_turn
    bad_only_payload = {
        "status": "SUCCESS",
        "response": json.dumps(
            {
                "tool_calls": [
                    {"tool_name": "undeclared_tool", "undeclared_tool": {"x": 1}},
                ],
                "final_response": "Fallback prose.",
            }
        ),
    }
    mt_bad = provider.parse_outcome(
        stdout=json.dumps(bad_only_payload),
        stderr="",
        returncode=0,
        capture_dir=cap_mt,
    )
    assert mt_bad.stop_reason == "end_turn"
    assert mt_bad.raw["tool_uses"] == []
    assert mt_bad.text == "Fallback prose."

    # 6. When returncode != 0 or status_bad, distinct stderr (e.g. HTTP 429 / RESOURCE_EXHAUSTED
    #    AGY_ERROR) is appended to raw_error so classify_failure() classifies it as retryable!
    rc_err_stdout = (
        json.dumps(
            {
                "event": "result",
                "result": {
                    "status": "ERROR",
                    "error": "generic model invocation failure",
                    "response": "",
                },
            }
        )
        + "\n"
    )
    long_prefix = "INFO noisy startup line\n" * 40
    stderr_429 = (
        long_prefix
        + 'AGY_ERROR: {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded"}\n'
    )
    with pytest.raises(CliRetryableError) as exc_info:
        provider.parse_outcome(
            stdout=rc_err_stdout,
            stderr=stderr_429,
            returncode=1,
            capture_dir=cap_stream,
        )
    msg_429 = str(exc_info.value)
    assert "generic model invocation failure" in msg_429
    assert "429" in msg_429
    assert "RESOURCE_EXHAUSTED" in msg_429

    # Also applies when returncode == 0 but status_bad is True (status="ERROR")
    with pytest.raises(CliRetryableError) as exc_info_sb:
        provider.parse_outcome(
            stdout=rc_err_stdout,
            stderr='AGY_ERROR: {"code": 429, "status": "RESOURCE_EXHAUSTED"}\n',
            returncode=0,
            capture_dir=cap_stream,
        )
    assert "generic model invocation failure" in str(exc_info_sb.value)
    assert "429" in str(exc_info_sb.value)

    # When raw_error is empty so stderr IS primary, do not duplicate stderr
    no_raw_err_stdout = (
        json.dumps(
            {
                "event": "result",
                "result": {"status": "ERROR", "response": ""},
            }
        )
        + "\n"
    )
    with pytest.raises(CliRetryableError) as exc_info_nodup:
        provider.parse_outcome(
            stdout=no_raw_err_stdout,
            stderr='AGY_ERROR: {"code": 429, "status": "RESOURCE_EXHAUSTED"}\n',
            returncode=1,
            capture_dir=cap_stream,
        )
    assert "| stderr:" not in str(exc_info_nodup.value)

    # AGY_ERROR 429 at start of stderr followed by >600 chars of trailing stack trace
    # MUST NOT be dropped by tail-only truncation!
    from co_scientist.llm.retry import (
        RATE_LIMIT_BASE_MS,
        CliRetryPolicy,
        backoff_seconds,
        is_rate_limit,
    )

    stderr_head_trace = (
        'AGY_ERROR: {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded"}\n'
        + ("    at stackFrame (/opt/agy/dist/cli.js:123:45)\n" * 15)
    )
    with pytest.raises(CliRetryableError) as exc_info_head:
        provider.parse_outcome(
            stdout=rc_err_stdout,
            stderr=stderr_head_trace,
            returncode=1,
            capture_dir=cap_stream,
        )
    assert "429" in str(exc_info_head.value)
    assert is_rate_limit(str(exc_info_head.value))

    # RESOURCE_EXHAUSTED without literal 429 or "quota exceeded" MUST still classify as rate-limit retryable!
    with pytest.raises(CliRetryableError) as exc_info_re:
        provider.parse_outcome(
            stdout=rc_err_stdout,
            stderr='AGY_ERROR: {"status": "RESOURCE_EXHAUSTED", "message": "Model capacity exhausted"}\n',
            returncode=1,
            capture_dir=cap_stream,
        )
    assert is_rate_limit(str(exc_info_re.value))
    assert (
        backoff_seconds(1, str(exc_info_re.value), CliRetryPolicy(), jitter=1.0)
        >= RATE_LIMIT_BASE_MS / 1000.0
    )

    # When payload is None and stderr has >800 chars of prefix before AGY_ERROR 429,
    # excerpt extraction MUST preserve the rate-limit signal instead of truncating [:800]!
    with pytest.raises(CliRetryableError) as exc_info_nopayload:
        provider.parse_outcome(
            stdout="",
            stderr=("INFO verbose startup line\n" * 45)
            + 'AGY_ERROR: {"code": 429, "status": "RESOURCE_EXHAUSTED"}\n',
            returncode=1,
            capture_dir=cap_stream,
        )
    assert is_rate_limit(str(exc_info_nopayload.value))


@pytest.mark.asyncio
async def test_agy_isolated_home_print_timeout_headroom_and_openalex_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    import httpx

    from co_scientist.llm.retry import CliBackendError
    from co_scientist.tools.builtins.openalex import OpenAlexSearchTool

    # 1. Create a fake host HOME containing OAuth token AND host hooks/GEMINI.md/plugins
    fake_host_home = tmp_path / "host_home"
    (fake_host_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (fake_host_home / ".gemini" / "config").mkdir(parents=True)
    (fake_host_home / ".gemini" / "plugins").mkdir(parents=True)
    (fake_host_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").write_text(
        "tok", encoding="utf-8"
    )
    (fake_host_home / ".gemini" / "GEMINI.md").write_text("HOST INSTRUCTIONS", encoding="utf-8")
    (fake_host_home / ".gemini" / "config" / "hooks.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_host_home))

    seen_home_file = tmp_path / "seen_home.json"
    fake_bin = _make_fake_agy(
        tmp_path,
        f"""
import json, os, pathlib, sys
if "--version" in sys.argv:
    print("1.5.25")
    sys.exit(0)
home = pathlib.Path(os.environ.get("HOME", ""))
info = {{
    "home": str(home),
    "has_oauth": (home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").is_symlink(),
    "has_gemini_md": (home / ".gemini" / "GEMINI.md").exists(),
    "has_hooks_json": (home / ".gemini" / "config" / "hooks.json").exists(),
    "has_plugins": (home / ".gemini" / "plugins").exists(),
    "argv": sys.argv[1:],
}}
pathlib.Path({str(seen_home_file)!r}).write_text(json.dumps(info), encoding="utf-8")
print(json.dumps({{"status": "SUCCESS", "response": "ISO_OK"}}))
""",
    )
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    cfg.llm.agy_cli.timeout_seconds = 600
    cfg.models.generation = "gemini-4-neon-high"
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)

    spec = AgentCallSpec(
        route=route(cfg, "generation", "literature"),
        system_blocks=[CachedBlock("sys")],
        user_blocks=[CachedBlock("hi")],
        tools=[],
        max_output_tokens=256,
    )
    ctx = CallContext(session_id="s1", task_id="t1", agent="generation", action="gen")
    cap_dir = tmp_path / "cap_iso"
    cap_dir.mkdir()
    inv = provider.build_invocation(spec, ctx, cap_dir)
    pt_idx = inv.argv.index("--print-timeout")
    assert inv.argv[pt_idx + 1] == "580s"
    iso_home = Path(inv.env["HOME"])
    assert iso_home.is_dir() and iso_home != fake_host_home
    _stdout, _stderr, rc = await provider._spawn(inv)
    assert rc == 0
    assert not iso_home.exists(), "Isolated HOME must be removed after _spawn()"
    seen = json.loads(seen_home_file.read_text(encoding="utf-8"))
    assert seen["has_oauth"] is True
    assert seen["has_gemini_md"] is False
    assert seen["has_hooks_json"] is False
    assert seen["has_plugins"] is False

    # 2. Explicitly non-retryable AGY_ERROR raises terminal CliBackendError (NOT CliRetryableError)
    #    even on payload=None or payload.error containing "print_timeout: timed out", and does NOT retry 6x!
    from co_scientist.llm.retry import CliRetryableError

    with pytest.raises(CliBackendError) as err_nopayload:
        provider.parse_outcome(
            stdout="",
            stderr='AGY_ERROR: {"status":"DEADLINE_EXCEEDED","reason":"print_timeout","retryable":false}\n',
            returncode=1,
            capture_dir=cap_dir,
        )
    assert not isinstance(err_nopayload.value, CliRetryableError)

    with pytest.raises(CliBackendError) as err_payload_pt:
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":"print_timeout: timed out after 580s"}',
            stderr="",
            returncode=1,
            capture_dir=cap_dir,
        )
    assert not isinstance(err_payload_pt.value, CliRetryableError)

    # Small timeout_seconds (<= 30s) still leaves headroom so --print-timeout < timeout_seconds
    cfg_small = Config()
    cfg_small.llm.provider = "agy_cli"
    cfg_small.llm.agy_cli.binary = str(fake_bin)
    cfg_small.llm.agy_cli.timeout_seconds = 25
    prov_small = AgyCliProvider(cfg_small, db=None, budget=budget)
    inv_small = prov_small.build_invocation(spec, ctx, cap_dir)
    small_pt = int(inv_small.argv[inv_small.argv.index("--print-timeout") + 1].rstrip("s"))
    shutil.rmtree(inv_small.env["HOME"], ignore_errors=True)
    assert 1 <= small_pt < 25, f"expected --print-timeout < 25s, got {small_pt}s"

    # End-to-end retry guard: _run_with_retry MUST abort on attempt 1 (never 6x) on print_timeout
    spawn_calls = {"n": 0}

    async def _fake_timeout_spawn(inv_obj: object) -> tuple[str, str, int]:
        spawn_calls["n"] += 1
        iso_h = getattr(inv_obj, "env", {}).get("HOME", "")
        if iso_h:
            shutil.rmtree(iso_h, ignore_errors=True)
        return (
            "",
            'AGY_ERROR: {"status":"DEADLINE_EXCEEDED","reason":"print_timeout","retryable":false}\n',
            1,
        )

    monkeypatch.setattr(provider, "_spawn", _fake_timeout_spawn)
    with pytest.raises(CliBackendError) as retry_exc:
        await provider._run_with_retry(spec, ctx, tmp_path / "retry_cap")
    assert not isinstance(retry_exc.value, CliRetryableError)
    assert spawn_calls["n"] == 1, f"print_timeout retried {spawn_calls['n']} times!"

    # 3. OpenAlex tool redacts OPENALEX_API_KEY on both HTTPStatusError and generic RequestError
    secret_key = "SUPER_SECRET_OPENALEX_KEY_999"
    monkeypatch.setenv("OPENALEX_API_KEY", secret_key)
    tool = OpenAlexSearchTool()
    tctx = ToolCtx(cfg=cfg, session_id="s1")

    async def _raise_http_err(*_a: object, **_kw: object) -> object:
        req = httpx.Request("GET", f"https://api.openalex.org/works?api_key={secret_key}&search=test")
        resp = httpx.Response(503, request=req)
        raise httpx.HTTPStatusError(
            f"Server error for url https://api.openalex.org/works?api_key={secret_key}",
            request=req,
            response=resp,
        )

    monkeypatch.setattr("co_scientist.tools.builtins.openalex.get_with_retry", _raise_http_err)
    res_http = await tool.call({"query": "test"}, tctx)
    assert res_http.is_error is True
    assert secret_key not in (res_http.error_message or "")
    assert "HTTP 503" in (res_http.error_message or "")

    async def _raise_generic_err(*_a: object, **_kw: object) -> object:
        raise RuntimeError(f"boom https://api.openalex.org/works?api_key={secret_key}&q=1")

    monkeypatch.setattr("co_scientist.tools.builtins.openalex.get_with_retry", _raise_generic_err)
    res_gen = await tool.call({"query": "test"}, tctx)
    assert res_gen.is_error is True
    assert secret_key not in (res_gen.error_message or "")
    assert "api_key=[redacted]" in (res_gen.error_message or "")


def test_agy_parse_outcome_honors_explicit_retryable_true_and_http_504(tmp_path: Path) -> None:
    """P1-11: explicit AGY_ERROR retryable=true raises CliRetryableError on all 3 branches; 504 is transient."""
    from co_scientist.llm.retry import (
        CliBackendError,
        CliRetryableError,
        classify_failure,
        is_transient,
    )

    assert is_transient("HTTP 504 Gateway Timeout") is True
    assert isinstance(classify_failure("backend failed with 504"), CliRetryableError)

    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.25')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)

    cap = tmp_path / "cap_retry"
    cap.mkdir()
    (cap / "_agy_mode.json").write_text(json.dumps({"mode": "text"}), encoding="utf-8")

    # Branch 1 (payload is None): AGY_ERROR retryable=true on UNAVAILABLE / gateway error -> CliRetryableError
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout="",
            stderr='AGY_ERROR: {"status":"UNAVAILABLE","reason":"upstream_504","retryable":true}\n',
            returncode=1,
            capture_dir=cap,
        )

    # Branch 1 (payload is None): print_timeout with explicit retryable=true -> CliRetryableError
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout="",
            stderr='AGY_ERROR: {"status":"DEADLINE_EXCEEDED","reason":"print_timeout","retryable":true}\n',
            returncode=1,
            capture_dir=cap,
        )

    # Branch 2 (is_timeout_reason): timeout payload with explicit retryable=true -> CliRetryableError
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=json.dumps({"status": "ERROR", "finished_reason": "timeout", "error": "upstream stall"}),
            stderr='AGY_ERROR: {"status":"UNAVAILABLE","reason":"gateway_stall","retryable":true}\n',
            returncode=1,
            capture_dir=cap,
        )

    # Branch 3 (general failure): non-transient message text with explicit retryable=true -> CliRetryableError
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=json.dumps({"status": "ERROR", "error": "UNAVAILABLE: backend hiccup"}),
            stderr='AGY_ERROR: {"status":"UNAVAILABLE","retryable":true}\n',
            returncode=1,
            capture_dir=cap,
        )

    # Branch 3 with empty stderr and JSON-escaped AGY_ERROR inside payload["error"] -> CliRetryableError
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=json.dumps(
                {"status": "ERROR", "error": 'AGY_ERROR: {"status":"UNAVAILABLE","retryable":true}'}
            ),
            stderr="",
            returncode=1,
            capture_dir=cap,
        )

    # Branch 3 with structured dict payload["error"] containing retryable=true -> CliRetryableError
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=json.dumps(
                {"status": "ERROR", "error": {"status": "UNAVAILABLE", "retryable": True}}
            ),
            stderr="",
            returncode=1,
            capture_dir=cap,
        )

    # Non-retryable explicit false remains non-retryable CliBackendError
    with pytest.raises(CliBackendError) as non_ret:
        provider.parse_outcome(
            stdout=json.dumps({"status": "ERROR", "error": "HTTP 504"}),
            stderr='AGY_ERROR: {"status":"INVALID_ARGUMENT","retryable":false}\n',
            returncode=1,
            capture_dir=cap,
        )
    assert not isinstance(non_ret.value, CliRetryableError)

    # Exit 0 with status="SUCCESS" MUST NOT be gated on noisy stderr containing retryable=false
    ok_out = provider.parse_outcome(
        stdout=json.dumps({"status": "SUCCESS", "response": "GOOD_OUTPUT", "num_turns": 1}),
        stderr='AGY_ERROR: {"status":"WARNING","retryable":false}\n',
        returncode=0,
        capture_dir=cap,
    )
    assert ok_out.text == "GOOD_OUTPUT"


def test_round2_p1_6_and_p1_12_agy_parse_outcome_and_empty_home_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-6 & P1-12: AGY_ERROR stdout exclusion, payload.error priority, consistent print_timeout without response prose false positives, and HOME='' + temp-dir cleanup."""
    import pwd
    import shutil
    import tempfile
    from types import SimpleNamespace

    from co_scientist.llm.cli_backend import agy as agy_mod
    from co_scientist.llm.retry import CliBackendError, CliRetryableError

    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.25')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)

    cap = tmp_path / "cap_p16"
    cap.mkdir()
    (cap / "_agy_mode.json").write_text(json.dumps({"mode": "text"}), encoding="utf-8")

    # 1. AGY_ERROR:-prefixed JSON on stdout with rc=0 MUST NOT return empty CliOutcome(text="")!
    with pytest.raises(CliRetryableError, match="Service unavailable"):
        provider.parse_outcome(
            stdout='AGY_ERROR: {"code": 503, "message": "Service unavailable"}\n',
            stderr="",
            returncode=0,
            capture_dir=cap,
        )

    # 2. AGY_ERROR:-prefixed JSON on stdout with rc=1 MUST NOT drop message into "unknown agy error"!
    with pytest.raises(CliBackendError) as err_stdout_rc1:
        provider.parse_outcome(
            stdout='AGY_ERROR: {"code": 400, "message": "invalid schema parameter"}\n',
            stderr="",
            returncode=1,
            capture_dir=cap,
        )
    assert not isinstance(err_stdout_rc1.value, CliRetryableError)
    assert "invalid schema parameter" in str(err_stdout_rc1.value)
    assert "unknown agy error" not in str(err_stdout_rc1.value)

    # 3. AGY_ERROR: warning before real JSON result still extracts the real result cleanly
    ok_after_err = provider.parse_outcome(
        stdout='AGY_ERROR: {"status": "WARNING"}\n'
        + json.dumps({"status": "SUCCESS", "response": "REAL_TEXT"}),
        stderr="",
        returncode=0,
        capture_dir=cap,
    )
    assert ok_after_err.text == "REAL_TEXT"

    # 4. payload["error"] metadata takes priority over earlier stderr/stdout AGY_ERROR metadata
    with pytest.raises(CliBackendError) as err_prio_nonret:
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "ERROR",
                    "error": {"status": "INVALID_ARGUMENT", "retryable": False},
                }
            ),
            stderr='AGY_ERROR: {"status": "UNAVAILABLE", "retryable": true}\n',
            returncode=1,
            capture_dir=cap,
        )
    assert not isinstance(err_prio_nonret.value, CliRetryableError)

    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "ERROR",
                    "error": 'AGY_ERROR: {"status": "UNAVAILABLE", "retryable": true}',
                }
            ),
            stderr='AGY_ERROR: {"status": "INVALID_ARGUMENT", "retryable": false}\n',
            returncode=1,
            capture_dir=cap,
        )

    # 5. Plain "print_timeout" detected consistently across ALL 3 failure branches:
    #    (a) Branch 1: payload is None + stderr has plain print_timeout
    with pytest.raises(CliBackendError) as pt_b1:
        provider.parse_outcome(
            stdout="",
            stderr="fatal: DEADLINE_EXCEEDED due to print_timeout after 580s\n",
            returncode=1,
            capture_dir=cap,
        )
    assert not isinstance(pt_b1.value, CliRetryableError)

    #    (b) Branch 2: finished_reason="deadline_exceeded" + error="print_timeout"
    with pytest.raises(CliBackendError) as pt_b2:
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "ERROR",
                    "finished_reason": "deadline_exceeded",
                    "error": "print_timeout",
                }
            ),
            stderr="",
            returncode=1,
            capture_dir=cap,
        )
    assert not isinstance(pt_b2.value, CliRetryableError)

    #    (c) Branch 3: status="ERROR" + stderr mentions print_timeout
    with pytest.raises(CliBackendError) as pt_b3:
        provider.parse_outcome(
            stdout=json.dumps({"status": "ERROR", "error": "execution aborted"}),
            stderr="CLI exited due to print_timeout\n",
            returncode=1,
            capture_dir=cap,
        )
    assert not isinstance(pt_b3.value, CliRetryableError)

    # 6. Prose mentioning "print_timeout" in payload["response"] on HTTP 503 MUST NOT be
    #    misclassified as terminal CliBackendError (neither in Branch 2 nor Branch 3)!
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "ERROR",
                    "response": "The flag --print-timeout triggers print_timeout when exceeded.",
                }
            ),
            stderr="HTTP 503 Service Unavailable\n",
            returncode=1,
            capture_dir=cap,
        )
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "ERROR",
                    "finished_reason": "deadline_exceeded",
                    "response": "Discussing print_timeout behavior in CLI tools.",
                }
            ),
            stderr="HTTP 503 Service Unavailable\n",
            returncode=1,
            capture_dir=cap,
        )

    # 7. P1-12: HOME="" falls back to pwd.getpwuid(os.getuid()).pw_dir (not "/")
    pwd_home = tmp_path / "pwd_cosci_home"
    (pwd_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (pwd_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").write_text(
        "tok", encoding="utf-8"
    )
    with monkeypatch.context() as mp_h:
        mp_h.setenv("HOME", "")
        mp_h.setattr(pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_dir=str(pwd_home)))
        iso_home = agy_mod._create_isolated_agy_home()
        try:
            assert (
                iso_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
            ).is_symlink()
        finally:
            shutil.rmtree(iso_home, ignore_errors=True)

    # 8. P1-12: Exception inside _create_isolated_agy_home cleans up created temp dir
    created_dirs: list[str] = []
    orig_mkdtemp = tempfile.mkdtemp

    def _spy_mkdtemp(*args: object, **kwargs: object) -> str:
        d = orig_mkdtemp(*args, **kwargs)
        created_dirs.append(d)
        return d

    with monkeypatch.context() as mp_fail:
        mp_fail.setattr(tempfile, "mkdtemp", _spy_mkdtemp)
        mp_fail.setattr(
            agy_mod,
            "_resolve_host_home",
            lambda: (_ for _ in ()).throw(RuntimeError("boom during home setup")),
        )
        with pytest.raises(RuntimeError, match="boom during home setup"):
            agy_mod._create_isolated_agy_home()
    assert len(created_dirs) == 1
    assert not Path(created_dirs[0]).exists(), "_create_isolated_agy_home leaked temp dir on failure!"

    # 9. Review hardening (P1-6): truncated AGY_ERROR with nested JSON at tail MUST NOT
    #    be parsed as a valid result payload; and payload=None + AGY_ERROR print_timeout
    #    message with empty stderr MUST classify as terminal CliBackendError (not retryable).
    assert (
        agy_mod._extract_agy_result_payload(
            'AGY_ERROR: {"outer": "broken", "inner": {"a": 1}'
        )
        is None
    )
    with pytest.raises(CliBackendError) as err_trunc_rc0:
        provider.parse_outcome(
            stdout='AGY_ERROR: {"outer": "broken", "inner": {"a": 1}',
            stderr="",
            returncode=0,
            capture_dir=cap,
        )
    assert not isinstance(err_trunc_rc0.value, CliRetryableError)

    with pytest.raises(CliBackendError) as err_pt_meta:
        provider.parse_outcome(
            stdout='AGY_ERROR: {"message": "print_timeout: request timed out"}\n',
            stderr="",
            returncode=1,
            capture_dir=cap,
        )
    assert not isinstance(err_pt_meta.value, CliRetryableError)

    # 10. R3-P1-5: Six parse_outcome parser and retry classification regressions
    # (1) Truncated multiline AGY_ERROR with nested {"code": 503} (rc=0) MUST NOT parse inner dict
    trunc_multi = 'AGY_ERROR: {\n  "detail": {"code": 503}'
    assert agy_mod._extract_agy_result_payload(trunc_multi) is None
    with pytest.raises(CliBackendError):
        provider.parse_outcome(
            stdout=trunc_multi,
            stderr="",
            returncode=0,
            capture_dir=cap,
        )

    # (2) Valid result JSON followed by truncated trailing AGY_ERROR still parses result payload
    valid_plus_trunc_err = (
        '{"status": "SUCCESS", "response": "VALID_RESULT_OK"}\n'
        'AGY_ERROR: {\n  "detail": {"code": 503'
    )
    out_vpt = provider.parse_outcome(
        stdout=valid_plus_trunc_err,
        stderr="",
        returncode=0,
        capture_dir=cap,
    )
    assert out_vpt.text == "VALID_RESULT_OK"

    valid_plus_bare_err = '{"status": "SUCCESS", "response": "VALID_BARE_OK"}\nAGY_ERROR:'
    out_vpb = provider.parse_outcome(
        stdout=valid_plus_bare_err,
        stderr="",
        returncode=0,
        capture_dir=cap,
    )
    assert out_vpb.text == "VALID_BARE_OK"

    # (3) Dict payload["error"] lacking retryable/reason merges missing fields from stderr AGY_ERROR
    with pytest.raises(CliBackendError) as err_merge:
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "ERROR",
                    "error": {"code": 503, "message": "upstream"},
                    "response": "",
                }
            ),
            stderr='AGY_ERROR: {"retryable": false, "reason": "auth_failed"}\n',
            returncode=1,
            capture_dir=cap,
        )
    assert not isinstance(err_merge.value, CliRetryableError)

    # (4) finished_reason="deadline_exceeded" + empty raw_error + AGY_ERROR print_timeout message
    #     raises terminal CliBackendError (not CliRetryableError)
    with pytest.raises(CliBackendError) as err_dl_pt:
        provider.parse_outcome(
            stdout=(
                '{"status": "ERROR", "finished_reason": "deadline_exceeded", "response": ""}\n'
                'AGY_ERROR: {"message": "print_timeout: request timed out"}\n'
            ),
            stderr="",
            returncode=1,
            capture_dir=cap,
        )
    assert not isinstance(err_dl_pt.value, CliRetryableError)

    # (5) payload is None combines both stderr and stdout (does not drop stdout on non-empty stderr warning)
    with pytest.raises(CliRetryableError) as err_both:
        provider.parse_outcome(
            stdout="HTTP 429 RESOURCE_EXHAUSTED from upstream\n",
            stderr="DeprecationWarning: experimental node flag\n",
            returncode=1,
            capture_dir=cap,
        )
    assert "DeprecationWarning" in str(err_both.value)
    assert "429" in str(err_both.value)

    # (6) payload is None passes stdout into _has_print_timeout_signal -> terminal CliBackendError
    with pytest.raises(CliBackendError) as err_stdout_pt:
        provider.parse_outcome(
            stdout="print_timeout: timed out after 120s\n",
            stderr="",
            returncode=1,
            capture_dir=cap,
        )
    assert not isinstance(err_stdout_pt.value, CliRetryableError)

    # (7) stderr AGY_ERROR lacking retryable/reason merges missing fields from stdout AGY_ERROR
    with pytest.raises(CliBackendError) as err_cross_stream:
        provider.parse_outcome(
            stdout=(
                '{"status": "ERROR", "error": {"code": 503}}\n'
                'AGY_ERROR: {"retryable": false, "reason": "auth_failed"}\n'
            ),
            stderr='AGY_ERROR: {"code": 503, "message": "upstream"}\n',
            returncode=1,
            capture_dir=cap,
        )
    assert not isinstance(err_cross_stream.value, CliRetryableError)

    # (8) Plain-text or truncated JSON AGY_ERROR: print_timeout on stdout with deadline_exceeded
    #     raises terminal CliBackendError, while response prose mentioning print_timeout stays retryable
    for stdout_pt_case in (
        '{"status": "ERROR", "finished_reason": "deadline_exceeded", "response": ""}\n'
        "AGY_ERROR: print_timeout: request timed out after 120s\n",
        '{"status": "ERROR", "finished_reason": "deadline_exceeded", "response": ""}\n'
        'AGY_ERROR: {"message": "print_timeout: request timed out',
    ):
        with pytest.raises(CliBackendError) as err_stdout_agy_pt:
            provider.parse_outcome(
                stdout=stdout_pt_case,
                stderr="",
                returncode=1,
                capture_dir=cap,
            )
        assert not isinstance(err_stdout_agy_pt.value, CliRetryableError)

    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "ERROR",
                    "finished_reason": "deadline_exceeded",
                    "response": "Discussing print_timeout behavior in prose",
                }
            ),
            stderr="",
            returncode=1,
            capture_dir=cap,
        )

    # (9) stream_json=True with payload is None ignores assistant prose mentioning print_timeout
    cap_stream = tmp_path / "cap_r3_stream_pt"
    cap_stream.mkdir()
    (cap_stream / "_agy_mode.json").write_text(
        json.dumps({"mode": "text", "stream_json": True}), encoding="utf-8"
    )
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"event": "assistant", "message": "explain print_timeout handling"}\n',
            stderr="HTTP 503 Service Unavailable\n",
            returncode=1,
            capture_dir=cap_stream,
        )
    with pytest.raises(CliBackendError) as err_stream_err_ev:
        provider.parse_outcome(
            stdout='{"event": "error", "message": "print_timeout: exceeded"}\n',
            stderr="",
            returncode=1,
            capture_dir=cap_stream,
        )
    assert not isinstance(err_stream_err_ev.value, CliRetryableError)


def test_r4_p1_agy_parser_timeout_stream_allowlist_and_err_meta_merge(
    tmp_path: Path,
) -> None:
    """Round 4 P1-1..P1-4 regressions for `agy.py` payload/error parsing & retry classification."""
    from co_scientist.llm.cli_backend import agy as agy_mod
    from co_scientist.llm.retry import CliBackendError, CliRetryableError

    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.25')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)

    cap_json = tmp_path / "cap_r4_json"
    cap_json.mkdir()
    (cap_json / "_agy_mode.json").write_text(json.dumps({"mode": "text"}), encoding="utf-8")

    cap_stream = tmp_path / "cap_r4_stream"
    cap_stream.mkdir()
    (cap_stream / "_agy_mode.json").write_text(
        json.dumps({"mode": "text", "stream_json": True}), encoding="utf-8"
    )

    # ------------------------------------------------------------------
    # R4-P1-1: Reject non-result JSON logs & catch exit-0 deadline/print_timeout
    #          on either stdout or stderr (whether response is empty or partial)
    # ------------------------------------------------------------------
    assert (
        agy_mod._extract_agy_result_payload(
            '{"level":"info"}\nAGY_ERROR: print_timeout: timed out\n'
        )
        is None
    )
    assert agy_mod._extract_agy_result_payload('{"level":"info"}\n') is None

    for stdout_s, stderr_s in (
        ('{"level":"info"}\nAGY_ERROR: print_timeout: timed out\n', ""),
        (
            '{"status":"SUCCESS","response":""}\n'
            'AGY_ERROR: {"status":"DEADLINE_EXCEEDED","reason":"print_timeout","retryable":false}\n',
            "",
        ),
        (
            '{"status":"SUCCESS","response":""}\n',
            'AGY_ERROR: {"reason":"print_timeout","retryable":false}\n',
        ),
        (
            '{"status":"SUCCESS","response":"Only the first half"}\n',
            'AGY_ERROR: {"status":"DEADLINE_EXCEEDED","reason":"print_timeout","retryable":false}\n',
        ),
        (
            '{"status":"SUCCESS","response":"Only the first half"}\n'
            "AGY_ERROR: print_timeout: timed out\n",
            "",
        ),
    ):
        with pytest.raises(CliBackendError) as err_p11:
            provider.parse_outcome(
                stdout=stdout_s,
                stderr=stderr_s,
                returncode=0,
                capture_dir=cap_json,
            )
        assert not isinstance(err_p11.value, CliRetryableError)

    # Benign AGY_ERROR WARNING on non-empty SUCCESS still succeeds
    ok_warn = provider.parse_outcome(
        stdout='{"status":"SUCCESS","response":"GOOD_FINAL"}\n',
        stderr='AGY_ERROR: {"status":"WARNING","message":"print_timeout=580s","retryable":false}\n',
        returncode=0,
        capture_dir=cap_json,
    )
    assert ok_warn.text == "GOOD_FINAL"

    # Non-result JSON log preceding a genuine result payload still extracts the real payload
    ok_after_log = provider.parse_outcome(
        stdout='{"level":"info","msg":"boot"}\n{"status":"SUCCESS","response":"AFTER_LOG"}\n',
        stderr="",
        returncode=0,
        capture_dir=cap_json,
    )
    assert ok_after_log.text == "AFTER_LOG"

    # ------------------------------------------------------------------
    # R4-P1-2: stream-json payload is None uses strict diagnostic allowlist
    #          for BOTH print_timeout detection AND classify_failure()
    # ------------------------------------------------------------------
    # Real `step_update` prose mentioning print_timeout + stderr 503 -> retryable
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"event":"step_update","step_update":{"step_type":"agent_response","text":"discussing print_timeout"}}\n',
            stderr="HTTP 503 Service Unavailable\n",
            returncode=1,
            capture_dir=cap_stream,
        )

    # Truncated JSON stream event mentioning print_timeout + stderr 503 -> retryable
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"event":"assistant","message":"discussing print_timeout',
            stderr="HTTP 503 Service Unavailable\n",
            returncode=1,
            capture_dir=cap_stream,
        )

    # Assistant / step_update prose mentioning HTTP 503 + terminal stderr -> terminal
    for stream_prose in (
        '{"event":"assistant","message":"Explain why HTTP 503 happens"}\n',
        '{"event":"step_update","step_update":{"step_type":"agent_response","text":"Explain HTTP 503"}}\n',
        '{"event":"init","init":{"model":"gemini"}}\n{"event":"step_update","step_update":{"text":"HTTP 429"}}\n',
    ):
        with pytest.raises(CliBackendError) as err_stream_term:
            provider.parse_outcome(
                stdout=stream_prose,
                stderr="invalid argument: bad schema\n",
                returncode=1,
                capture_dir=cap_stream,
            )
        assert not isinstance(err_stream_term.value, CliRetryableError)

    # Explicit `event == "error"` and line-anchored `AGY_ERROR:` still honored in stream-json
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"event":"error","message":"HTTP 429 RESOURCE_EXHAUSTED"}\n',
            stderr="minor startup warning\n",
            returncode=1,
            capture_dir=cap_stream,
        )
    with pytest.raises(CliBackendError) as err_stream_agy:
        provider.parse_outcome(
            stdout='{"event":"step_update","step_update":{"text":"ok"}}\nAGY_ERROR: print_timeout: timed out\n',
            stderr="HTTP 503 Service Unavailable\n",
            returncode=1,
            capture_dir=cap_stream,
        )
    assert not isinstance(err_stream_agy.value, CliRetryableError)

    # ------------------------------------------------------------------
    # R4-P1-3: Ignore WARNING AGY_ERROR metadata, isolate conflicting error
    #          identities, and preserve non-retryable print_timeout across streams
    # ------------------------------------------------------------------
    # (1) WARNING retryable=false followed by UNAVAILABLE 503 -> CliRetryableError
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":{"code":503}}\n',
            stderr=(
                'AGY_ERROR: {"status":"WARNING","retryable":false}\n'
                'AGY_ERROR: {"status":"UNAVAILABLE","code":503}\n'
            ),
            returncode=1,
            capture_dir=cap_json,
        )

    # (2) WARNING retryable=true followed by INVALID_ARGUMENT 400 -> terminal CliBackendError
    with pytest.raises(CliBackendError) as err_warn_400:
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":{"code":400}}\n',
            stderr=(
                'AGY_ERROR: {"status":"WARNING","retryable":true}\n'
                'AGY_ERROR: {"status":"INVALID_ARGUMENT","code":400}\n'
            ),
            returncode=1,
            capture_dir=cap_json,
        )
    assert not isinstance(err_warn_400.value, CliRetryableError)

    # (3) stderr rate_limit retryable=true MUST NOT bleed into distinct payload invalid_api_key
    with pytest.raises(CliBackendError) as err_distinct_reason:
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":{"reason":"invalid_api_key","message":"401 Unauthorized"}}\n',
            stderr='AGY_ERROR: {"reason":"rate_limit","retryable":true}\n',
            returncode=1,
            capture_dir=cap_json,
        )
    assert not isinstance(err_distinct_reason.value, CliRetryableError)

    # (4) Cross-stream: stdout print_timeout retryable=false MUST NOT be overwritten by stderr rate_limit retryable=true
    with pytest.raises(CliBackendError) as err_cross_pt:
        provider.parse_outcome(
            stdout='AGY_ERROR: {"retryable":false,"reason":"print_timeout"}\n',
            stderr='AGY_ERROR: {"retryable":true,"reason":"rate_limit"}\n',
            returncode=1,
            capture_dir=cap_json,
        )
    assert not isinstance(err_cross_pt.value, CliRetryableError)

    # ------------------------------------------------------------------
    # R4-P1-4: Preserve stdout AGY_ERROR (JSON, plain-text, and same-line)
    #          in general failure classification & print_timeout detection
    # ------------------------------------------------------------------
    for stdout_r44 in (
        '{"status":"ERROR"}\nAGY_ERROR: {"status":"RESOURCE_EXHAUSTED","code":429}\n',
        '{"status":"ERROR"}\nAGY_ERROR: RESOURCE_EXHAUSTED: rate limit exceeded\n',
        '{"status":"ERROR"}AGY_ERROR: RESOURCE_EXHAUSTED: rate limit exceeded\n',
    ):
        with pytest.raises(CliRetryableError) as err_r44:
            provider.parse_outcome(
                stdout=stdout_r44,
                stderr="",
                returncode=1,
                capture_dir=cap_json,
            )
        assert "unknown agy error" not in str(err_r44.value)
        assert "RESOURCE_EXHAUSTED" in str(err_r44.value)

    # Same-line `}AGY_ERROR: print_timeout: timed out` raises terminal CliBackendError
    with pytest.raises(CliBackendError) as err_same_line_pt:
        provider.parse_outcome(
            stdout='{"status":"ERROR","finished_reason":"deadline_exceeded","response":""}AGY_ERROR: print_timeout: timed out\n',
            stderr="",
            returncode=1,
            capture_dir=cap_json,
        )
    assert not isinstance(err_same_line_pt.value, CliRetryableError)

    # Prose inside payload["response"] mentioning `AGY_ERROR: print_timeout` stays retryable
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "ERROR",
                    "finished_reason": "deadline_exceeded",
                    "response": "Docs explain AGY_ERROR: print_timeout handling.",
                }
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_json,
        )

    # ------------------------------------------------------------------
    # Review hardening (R4-P1-1..R4-P1-4): additional edge-case regressions
    # ------------------------------------------------------------------
    # (1) JSON log dicts with null/empty keys (`{"level":"info","error":null}`, `{"status":""}`)
    #     and `AGY_ERROR: fatal: {"status":"SUCCESS",...}` MUST NOT produce false SUCCESS
    for non_result_stdout in (
        '{"level":"info","error":null}\n',
        '{"level":"info","status":""}\n',
        'AGY_ERROR: fatal: {"status":"SUCCESS","response":"oops"}\n',
    ):
        assert agy_mod._extract_agy_result_payload(non_result_stdout) is None
        with pytest.raises(CliBackendError) as err_nr:
            provider.parse_outcome(
                stdout=non_result_stdout,
                stderr="",
                returncode=0,
                capture_dir=cap_json,
            )
        assert not isinstance(err_nr.value, CliRetryableError)

    # (2) Plain-text `AGY_ERROR: DEADLINE_EXCEEDED` on stdout/stderr (empty or partial response)
    #     and non-warning fatal `AGY_ERROR` on empty response MUST fail on exit 0
    for dl_out, dl_err in (
        ('{"status":"SUCCESS","response":""}\nAGY_ERROR: DEADLINE_EXCEEDED: timed out\n', ""),
        ('{"status":"SUCCESS","response":"half"}\nAGY_ERROR: DEADLINE_EXCEEDED: timed out\n', ""),
        ('{"status":"SUCCESS","response":"half"}\n', "AGY_ERROR: DEADLINE_EXCEEDED: timed out\n"),
        (
            '{"status":"SUCCESS","response":""}\n'
            'AGY_ERROR: {"status":"RESOURCE_EXHAUSTED","code":429,"retryable":true}\n',
            "",
        ),
    ):
        with pytest.raises(CliRetryableError):
            provider.parse_outcome(
                stdout=dl_out, stderr=dl_err, returncode=0, capture_dir=cap_json
            )

    # Plain-text `AGY_ERROR: WARNING: deadline_exceeded` on non-empty SUCCESS still succeeds
    ok_plain_warn = provider.parse_outcome(
        stdout='{"status":"SUCCESS","response":"GOOD_PLAIN_WARN"}\n',
        stderr="AGY_ERROR: WARNING: deadline_exceeded threshold is 580s\n",
        returncode=0,
        capture_dir=cap_json,
    )
    assert ok_plain_warn.text == "GOOD_PLAIN_WARN"

    # (3) Plain-text `AGY_ERROR: print_timeout` / `finished_reason="print_timeout"` MUST stay
    #     terminal even when stderr carries an unrelated `rate_limit` `retryable:true` record
    for pt_out, pt_err, pt_rc in (
        (
            '{"status":"SUCCESS","response":"half"}\nAGY_ERROR: print_timeout: timed out\n',
            'AGY_ERROR: {"reason":"rate_limit","retryable":true}\n',
            0,
        ),
        (
            '{"status":"ERROR","finished_reason":"deadline_exceeded","response":""}\n'
            "AGY_ERROR: print_timeout: timed out\n",
            'AGY_ERROR: {"reason":"rate_limit","retryable":true}\n',
            1,
        ),
        (
            "AGY_ERROR: print_timeout: timed out\n",
            'AGY_ERROR: {"reason":"rate_limit","retryable":true}\n',
            1,
        ),
        (
            '{"status":"ERROR","finished_reason":"print_timeout","response":""}\n',
            'AGY_ERROR: {"reason":"rate_limit","retryable":true}\n',
            1,
        ),
        (
            '[cli] AGY_ERROR: print_timeout: timed out\n{"status":"SUCCESS","response":"half"}\n',
            "",
            0,
        ),
    ):
        with pytest.raises(CliBackendError) as err_pt_rl:
            provider.parse_outcome(
                stdout=pt_out, stderr=pt_err, returncode=pt_rc, capture_dir=cap_json
            )
        assert not isinstance(err_pt_rl.value, CliRetryableError)

    # (4) Cross-key transient/terminal identity conflict isolation (preserving R3 test 3/7)
    with pytest.raises(CliBackendError) as err_rl_invalid_arg:
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":{"status":"INVALID_ARGUMENT","message":"bad schema"}}\n',
            stderr='AGY_ERROR: {"reason":"rate_limit","retryable":true}\n',
            returncode=1,
            capture_dir=cap_json,
        )
    assert not isinstance(err_rl_invalid_arg.value, CliRetryableError)

    with pytest.raises(CliBackendError) as err_unavail_400:
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":{"code":400,"message":"bad"}}\n',
            stderr=(
                'AGY_ERROR: {"status":"UNAVAILABLE","retryable":true}\n'
                'AGY_ERROR: {"code":400,"message":"bad"}\n'
            ),
            returncode=1,
            capture_dir=cap_json,
        )
    assert not isinstance(err_unavail_400.value, CliRetryableError)

    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":{"code":503,"message":"unavailable"}}\n',
            stderr=(
                'AGY_ERROR: {"status":"INVALID_ARGUMENT","retryable":false}\n'
                'AGY_ERROR: {"code":503,"message":"unavailable"}\n'
            ),
            returncode=1,
            capture_dir=cap_json,
        )

    # (5) stream-json: same-line multiline AGY_ERROR after result, same-line `}AGY_ERROR: print_timeout`
    #     after step_update (with or without result), and `event=="error"` with `status=="WARNING"`
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=(
                '{"event":"result","result":{"status":"ERROR"}}AGY_ERROR: {\n'
                '  "status": "RESOURCE_EXHAUSTED",\n'
                '  "code": 429\n'
                "}\n"
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_stream,
        )
    with pytest.raises(CliBackendError) as err_stream_sl_pt:
        provider.parse_outcome(
            stdout='{"event":"step_update","step_update":{"text":"ok"}}AGY_ERROR: print_timeout: timed out\n',
            stderr="HTTP 503 Service Unavailable\n",
            returncode=1,
            capture_dir=cap_stream,
        )
    assert not isinstance(err_stream_sl_pt.value, CliRetryableError)
    with pytest.raises(CliBackendError) as err_stream_prefix_sl_pt:
        provider.parse_outcome(
            stdout=(
                '{"event":"step_update","step_update":{"text":"ok"}}AGY_ERROR: print_timeout: timed out\n'
                '{"event":"result","result":{"status":"SUCCESS","response":"half"}}\n'
            ),
            stderr="",
            returncode=0,
            capture_dir=cap_stream,
        )
    assert not isinstance(err_stream_prefix_sl_pt.value, CliRetryableError)
    with pytest.raises(CliBackendError) as err_stream_warn_ev:
        provider.parse_outcome(
            stdout='{"event":"error","status":"WARNING","message":"HTTP 503 benign"}\n',
            stderr="invalid argument: bad schema\n",
            returncode=1,
            capture_dir=cap_stream,
        )
    assert not isinstance(err_stream_warn_ev.value, CliRetryableError)


def test_r5_p1_agy_exit0_errors_chronological_framing_structured_classification_and_prose_isolation(
    tmp_path: Path,
) -> None:
    """Round 6 regressions for `R5-P1-1`..`R5-P1-6` in `agy.py`."""
    from co_scientist.llm.cli_backend import agy as agy_mod
    from co_scientist.llm.retry import CliBackendError, CliRetryableError, is_rate_limit

    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.25')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)

    def _mkcap(name: str, meta: dict[str, Any]) -> Path:
        d = tmp_path / name
        d.mkdir()
        (d / "_agy_mode.json").write_text(json.dumps(meta), encoding="utf-8")
        return d

    cap_txt = _mkcap("r5_txt", {"mode": "text"})
    cap_stream = _mkcap("r5_stream", {"mode": "text", "stream_json": True})
    cap_ft = _mkcap("r5_ft", {"mode": "forced_tool", "tool_name": "record_item"})
    cap_mt = _mkcap("r5_mt", {"mode": "multi_tool", "tool_names": ["search_docs"]})

    # ------------------------------------------------------------------
    # R5-P1-1: Fatal AGY_ERROR on exit-0 SUCCESS (partial or empty, text & forced_tool)
    # ------------------------------------------------------------------
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"SUCCESS","response":"partial"}\n',
            stderr='AGY_ERROR: {"status":"UNAVAILABLE","code":503,"retryable":true}\n',
            returncode=0,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"SUCCESS","structured_output":{"page":1}}\n',
            stderr='AGY_ERROR: {"status":"UNAVAILABLE","code":503,"retryable":true}\n',
            returncode=0,
            capture_dir=cap_ft,
        )
    for cap_empty in (cap_txt, cap_ft):
        with pytest.raises(CliRetryableError):
            provider.parse_outcome(
                stdout='{"status":"SUCCESS","response":""}\nAGY_ERROR: RESOURCE_EXHAUSTED: rate limit\n',
                stderr="",
                returncode=0,
                capture_dir=cap_empty,
            )
    # Complete plain-text fatal AGY_ERROR on non-empty SUCCESS also fails (while bare/truncated JSON stays OK)
    with pytest.raises(CliBackendError) as err_plain_nonempty:
        provider.parse_outcome(
            stdout='{"status":"SUCCESS","response":"partial"}\nAGY_ERROR: Fatal authentication failure (401)\n',
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_plain_nonempty.value, CliRetryableError)
    # Recovered stream-json turn (transient event=="error" followed by clean result SUCCESS) still succeeds
    ok_rec = provider.parse_outcome(
        stdout=(
            '{"event":"error","code":503,"retryable":true}\n'
            '{"event":"result","result":{"status":"SUCCESS","response":"RECOVERED"}}\n'
        ),
        stderr="",
        returncode=0,
        capture_dir=cap_stream,
    )
    assert ok_rec.text == "RECOVERED"

    # ------------------------------------------------------------------
    # R5-P1-2: Span-aware chronological result framing (P1-2a..f, HUNT-1, HUNT-6)
    # ------------------------------------------------------------------
    # P1-2a: same-line WARNING AGY_ERROR immediately followed by JSON result
    ok_2a = provider.parse_outcome(
        stdout='AGY_ERROR: {"status":"WARNING","message":"retrying"}{"status":"SUCCESS","response":"GOOD"}\n',
        stderr="",
        returncode=0,
        capture_dir=cap_txt,
    )
    assert ok_2a.text == "GOOD"

    # P1-2b: same-line multiline AGY_ERROR followed by trailing telemetry JSON event
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=(
                '{"event":"result","result":{"status":"ERROR"}}AGY_ERROR: {\n'
                '  "status":"RESOURCE_EXHAUSTED",\n'
                '  "code":429\n'
                "}\n"
                '{"event":"telemetry","ok":true}\n'
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_stream,
        )

    # HUNT-1 / HUNT-6: chronological order preserved when multiple AGY_ERRORs follow result before telemetry
    with pytest.raises(CliBackendError) as err_hunt16:
        provider.parse_outcome(
            stdout=(
                '{"event":"result","result":{"status":"ERROR"}}'
                'AGY_ERROR: {"status":"UNAVAILABLE","code":503,"retryable":true}\n'
                'AGY_ERROR: {"status":"INVALID_ARGUMENT","code":400,"retryable":false}\n'
                '{"event":"telemetry","ok":true}\n'
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_stream,
        )
    assert not isinstance(err_hunt16.value, CliRetryableError)

    # P1-2c / P1-2d: nested example inside multiline AGY_ERROR never extracted in JSON or stream-json
    nested_example = (
        "AGY_ERROR: {\n"
        '  "example": {"event":"result","result":{"status":"SUCCESS","response":"diagnostic example"}}\n'
        "}\n"
    )
    assert agy_mod._extract_agy_result_payload(nested_example, require_stream_result=False) is None
    assert agy_mod._extract_agy_result_payload(nested_example, require_stream_result=True) is None
    for cap_ex in (cap_txt, cap_stream):
        with pytest.raises(CliBackendError) as err_ex:
            provider.parse_outcome(stdout=nested_example, stderr="", returncode=0, capture_dir=cap_ex)
        assert not isinstance(err_ex.value, CliRetryableError)

    # P1-2e: trailing non-result JSON log after valid JSON result still returns OK
    ok_2e = provider.parse_outcome(
        stdout='{"status":"SUCCESS","response":"GOOD"}\n{"level":"info","message":"finished"}\n',
        stderr="",
        returncode=0,
        capture_dir=cap_txt,
    )
    assert ok_2e.text == "GOOD"

    # P1-2f: `{"level":"debug","response":""}` rejected as non-result log
    assert agy_mod._extract_agy_result_payload('{"level":"debug","response":""}\n') is None
    with pytest.raises(CliBackendError) as err_2f:
        provider.parse_outcome(
            stdout='{"level":"debug","response":""}\n',
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_2f.value, CliRetryableError)

    # ------------------------------------------------------------------
    # R5-P1-3: Filtered stderr_deadline + `structured is None` (HUNT-9, NEW-5)
    # ------------------------------------------------------------------
    ok_ft_empty = provider.parse_outcome(
        stdout='{"status":"SUCCESS","structured_output":{}}\n',
        stderr='AGY_ERROR: {"status":"WARNING","message":"deadline_exceeded threshold"}\n',
        returncode=0,
        capture_dir=cap_ft,
    )
    assert ok_ft_empty.raw["tool_uses"] == [{"name": "record_item", "input": {}}]

    ok_mt_empty = provider.parse_outcome(
        stdout='{"status":"SUCCESS","structured_output":{}}\n',
        stderr='AGY_ERROR: {"status":"WARNING","message":"deadline_exceeded threshold"}\n',
        returncode=0,
        capture_dir=cap_mt,
    )
    assert ok_mt_empty.raw["tool_uses"] == []

    ok_new5 = provider.parse_outcome(
        stdout='{"status":"SUCCESS","response":""}\n',
        stderr="AGY_ERROR: WARNING: deadline_exceeded\n",
        returncode=0,
        capture_dir=cap_txt,
    )
    assert ok_new5.text == ""

    # ------------------------------------------------------------------
    # R5-P1-4: Unified structured classification across ALL 3 failure branches
    #          (HUNT-2, HUNT-3, NEW-13, NEW-14, long-message 429, plain-text 401)
    # ------------------------------------------------------------------
    with pytest.raises(CliBackendError) as err_dl_401:
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":{"code":401}}\n',
            stderr='AGY_ERROR: {"status":"DEADLINE_EXCEEDED","retryable":true}\n',
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_dl_401.value, CliRetryableError)

    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":{"status":"UNAVAILABLE"}}\n',
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )

    with pytest.raises(CliRetryableError) as err_long_429:
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":{"code":429,"message":"' + ("x" * 1200) + '"}}\n',
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert is_rate_limit(str(err_long_429.value))

    with pytest.raises(CliBackendError) as err_stream_429_400:
        provider.parse_outcome(
            stdout='{"event":"error","code":429}\nAGY_ERROR: {"status":"INVALID_ARGUMENT","code":400}\n',
            stderr="",
            returncode=1,
            capture_dir=cap_stream,
        )
    assert not isinstance(err_stream_429_400.value, CliRetryableError)

    # NEW-13: terminal payload error overrides non-AGY_ERROR stderr HTTP 503
    with pytest.raises(CliBackendError) as err_new13:
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":{"status":"INVALID_ARGUMENT","code":400}}\n',
            stderr="attempt 1 failed with HTTP 503\n",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_new13.value, CliRetryableError)

    # Stale 429 retryable=true superseded by later plain-text 401 AGY_ERROR
    with pytest.raises(CliBackendError) as err_stale_plain401:
        provider.parse_outcome(
            stdout="",
            stderr=(
                'AGY_ERROR: {"code":429,"retryable":true}\n'
                "AGY_ERROR: Fatal authentication failure (401)\n"
            ),
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_stale_plain401.value, CliRetryableError)

    # HUNT-2: Branch 2 timeout path respects terminal payload error (400 INVALID_ARGUMENT)
    with pytest.raises(CliBackendError) as err_hunt2:
        provider.parse_outcome(
            stdout='{"status":"ERROR","finished_reason":"deadline_exceeded","error":{"status":"INVALID_ARGUMENT","code":400}}\n',
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_hunt2.value, CliRetryableError)

    # HUNT-3 / NEW-14: plain-text DEADLINE_EXCEEDED superseded by later JSON 401 UNAUTHENTICATED
    with pytest.raises(CliBackendError) as err_hunt3:
        provider.parse_outcome(
            stdout='{"status":"ERROR"}\n',
            stderr=(
                "AGY_ERROR: DEADLINE_EXCEEDED: timed out\n"
                'AGY_ERROR: {"status":"UNAUTHENTICATED","code":401}\n'
            ),
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_hunt3.value, CliRetryableError)

    # ------------------------------------------------------------------
    # R5-P1-5: stream-json `event == "error"` metadata/diagnostics & `[cli] AGY_ERROR:` parity
    # ------------------------------------------------------------------
    with pytest.raises(CliBackendError) as err_5a:
        provider.parse_outcome(
            stdout='{"event":"error","message":"HTTP 503","retryable":false}\n',
            stderr="",
            returncode=1,
            capture_dir=cap_stream,
        )
    assert not isinstance(err_5a.value, CliRetryableError)

    # NEW-2: nested `obj["error"]` dict inside `event == "error"`
    with pytest.raises(CliBackendError) as err_new2:
        provider.parse_outcome(
            stdout=(
                '{"event":"error","error":{"status":"INVALID_ARGUMENT",'
                '"code":400,"retryable":false,"message":"HTTP 503"}}\n'
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_stream,
        )
    assert not isinstance(err_new2.value, CliRetryableError)

    # Preceding `event == "error"` retained as failure diagnostic when result has status=ERROR
    with pytest.raises(CliRetryableError) as err_5b:
        provider.parse_outcome(
            stdout='{"event":"error","message":"HTTP 503"}\n{"event":"result","result":{"status":"ERROR"}}\n',
            stderr="",
            returncode=1,
            capture_dir=cap_stream,
        )
    assert "unknown agy error" not in str(err_5b.value)
    assert "503" in str(err_5b.value)

    # `[cli] AGY_ERROR: print_timeout` parity in stream-json
    with pytest.raises(CliBackendError) as err_5c:
        provider.parse_outcome(
            stdout=(
                "[cli] AGY_ERROR: print_timeout: timed out\n"
                '{"event":"result","result":{"status":"SUCCESS","response":"half"}}\n'
            ),
            stderr="",
            returncode=0,
            capture_dir=cap_stream,
        )
    assert not isinstance(err_5c.value, CliRetryableError)

    # ------------------------------------------------------------------
    # R5-P1-6: JSON-mode prose leakage (P1-6a, truncated JSON, payload.response prose)
    # ------------------------------------------------------------------
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"level":"info","msg":"print_timeout=580s"}\n',
            stderr="HTTP 503 Service Unavailable\n",
            returncode=1,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"SUCCESS","response":"documenting print_timeout',
            stderr="HTTP 503 Service Unavailable\n",
            returncode=1,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliBackendError) as err_6c:
        provider.parse_outcome(
            stdout='{"status":"ERROR","response":"explain HTTP 429"}\n',
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_6c.value, CliRetryableError)

    # ------------------------------------------------------------------
    # Review hardening (Round 6): bare AGY_ERROR:\n, multiline truncated JSON,
    # truncated AGY_ERROR before real AGY_ERROR, chronological payload vs after_text,
    # plain-string / nested payload["error"], stream event conflict & generic status,
    # and structured logs with `"level"` + `"status"`.
    # ------------------------------------------------------------------
    # Bare `AGY_ERROR:\n` must NOT swallow JSON on the next line
    out_bare_nl = provider.parse_outcome(
        stdout='AGY_ERROR:\n{"status":"SUCCESS","response":"VALID_BARE_OK"}\n',
        stderr="",
        returncode=0,
        capture_dir=cap_txt,
    )
    assert out_bare_nl.text == "VALID_BARE_OK"
    out_bare_log = provider.parse_outcome(
        stdout='{"status":"SUCCESS","response":"VALID_OK"}\nAGY_ERROR:\n{"level":"info","msg":"done"}\n',
        stderr="",
        returncode=0,
        capture_dir=cap_txt,
    )
    assert out_bare_log.text == "VALID_OK"

    # Multiline truncated JSON must neither leak prose `print_timeout` nor expose nested array objects
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{\n  "status": "SUCCESS",\n  "response": "documenting print_timeout\n',
            stderr="HTTP 503 Service Unavailable\n",
            returncode=1,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{\n  "status": "SUCCESS",\n  "response": "see AGY_ERROR: print_timeout\n',
            stderr="HTTP 503 Service Unavailable\n",
            returncode=1,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliBackendError) as err_trunc_arr:
        provider.parse_outcome(
            stdout='{\n  "items": [\n    {"status": "SUCCESS", "response": "FAKE_INNER"}\n',
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_trunc_arr.value, CliRetryableError)
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{\n  "status": "SUCCESS",\n  "response": "partial\nAGY_ERROR: {"status":"UNAVAILABLE","code":503}\n',
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )

    # Truncated/invalid `{...` AGY_ERROR must NOT swallow a subsequent real AGY_ERROR
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=(
                '{"status":"SUCCESS","response":"VALID_OK"}\n'
                'AGY_ERROR: {"partial": 1\n'
                'AGY_ERROR: {"status":"UNAVAILABLE","code":503,"retryable":true}\n'
            ),
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliBackendError) as err_inv_brace:
        provider.parse_outcome(
            stdout="",
            stderr='AGY_ERROR: {not json} HTTP 503\nAGY_ERROR: {"status":"INVALID_ARGUMENT","code":400}\n',
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_inv_brace.value, CliRetryableError)
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='AGY_ERROR: {not json} rate limit\n{"status":"SUCCESS","response":"PARTIAL"}\n',
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )

    # Chronological payload -> after_text order, plain-string & nested payload["error"]
    for bad_case in (
        (
            cap_txt,
            '{"status":"ERROR","error":{"status":"UNAVAILABLE","code":503,"retryable":true}}\n'
            'AGY_ERROR: {"status":"INVALID_ARGUMENT","code":400,"retryable":false}\n',
            "",
        ),
        (
            cap_txt,
            '{"status":"ERROR","error":"HTTP 401 UNAUTHENTICATED"}\n',
            "attempt 1 failed with HTTP 503\n",
        ),
        (
            cap_txt,
            '{"status":"ERROR","error":"INVALID_ARGUMENT: bad schema"}\n',
            'AGY_ERROR: {"status":"UNAVAILABLE","code":503,"retryable":true}\n',
        ),
        (
            cap_txt,
            '{"status":"ERROR","error":{"detail":{"status":"INVALID_ARGUMENT","code":400}}}\n',
            "attempt 1 failed with HTTP 503\n",
        ),
        (
            cap_txt,
            '{"status":"ERROR","error":{"status":"ERROR","message":"HTTP 401 UNAUTHENTICATED"}}\n',
            "attempt 1 failed with HTTP 503\n",
        ),
        (
            cap_stream,
            '{"event":"error","code":503,"retryable":true,"error":{"status":"INVALID_ARGUMENT","code":400}}\n',
            "",
        ),
        (
            cap_stream,
            '{"event":"error","code":429,"retryable":true}\n{"event":"error","message":"HTTP 401 UNAUTHENTICATED"}\n',
            "",
        ),
        (
            cap_stream,
            '{"event":"error","code":429,"retryable":true}\n{"event":"error","status":"ERROR","message":"HTTP 401 UNAUTHENTICATED"}\n',
            "",
        ),
        (
            cap_txt,
            '{"event":"error","message":"HTTP 503","retryable":false}\n',
            "",
        ),
    ):
        cap_c, out_c, err_c = bad_case
        with pytest.raises(CliBackendError) as err_term_c:
            provider.parse_outcome(
                stdout=out_c, stderr=err_c, returncode=1, capture_dir=cap_c
            )
        assert not isinstance(err_term_c.value, CliRetryableError), f"Expected terminal for {out_c!r}"

    # Structured log lines with `"level"` + `"status"` must NOT override or impersonate agy payloads
    for trailing_log in (
        '{"level":"info","status":"ok","msg":"shutdown"}\n',
        '{"level":"info","status":"done","message":"finished"}\n',
    ):
        out_tr = provider.parse_outcome(
            stdout='{"status":"SUCCESS","response":"REAL"}\n' + trailing_log,
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
        assert out_tr.text == "REAL"
    with pytest.raises(CliBackendError) as err_lvl_only:
        provider.parse_outcome(
            stdout='{"level":"info","status":"SUCCESS","msg":"logger init"}\n',
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_lvl_only.value, CliRetryableError)


def test_r6_p1_agy_nested_warnings_generic_wrapper_logs_numeric_codes_cross_block_and_framing(
    tmp_path: Path,
) -> None:
    """Round 7 regressions for `R6-P1-1`..`R6-P1-8` and `R6-P1-13`..`R6-P1-15` in `agy.py`."""
    from co_scientist.llm.retry import (
        CliBackendError,
        CliRetryableError,
        CliRetryPolicy,
        backoff_seconds,
    )

    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.25')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)

    cap_txt = tmp_path / "r6_txt"
    cap_txt.mkdir()
    (cap_txt / "_agy_mode.json").write_text(json.dumps({"mode": "text"}), encoding="utf-8")
    cap_stream = tmp_path / "r6_stream"
    cap_stream.mkdir()
    (cap_stream / "_agy_mode.json").write_text(
        json.dumps({"mode": "text", "stream_json": True}), encoding="utf-8"
    )

    # R6-P1-1: Nested WARNING inside AGY_ERROR and stream-json event:"error" detail
    ok_nw = provider.parse_outcome(
        stdout='{"status":"SUCCESS","response":"partial"}',
        stderr='AGY_ERROR: {"error":{"severity":"WARNING","message":"cache unavailable"}}',
        returncode=0,
        capture_dir=cap_txt,
    )
    assert ok_nw.text == "partial"

    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":"HTTP 503"}',
            stderr='AGY_ERROR: {"error":{"severity":"WARNING","message":"print_timeout ignored"}}',
            returncode=1,
            capture_dir=cap_txt,
        )

    with pytest.raises(CliBackendError) as err_stream_nw:
        provider.parse_outcome(
            stdout='{"event":"error","detail":{"severity":"WARNING","message":"HTTP 503 benign"}}\n',
            stderr="invalid argument: bad schema\n",
            returncode=1,
            capture_dir=cap_stream,
        )
    assert not isinstance(err_stream_nw.value, CliRetryableError)

    # Non-warning empty dicts `{"error":""}` / `{"error":{}}` are NOT treated as warnings
    for non_warn_err in ('AGY_ERROR: {"error":""}', 'AGY_ERROR: {"error":{}}'):
        with pytest.raises(CliBackendError) as err_nw_empty:
            provider.parse_outcome(
                stdout='{"status":"SUCCESS","response":"partial"}',
                stderr=non_warn_err,
                returncode=0,
                capture_dir=cap_txt,
            )
        assert not isinstance(err_nw_empty.value, CliRetryableError)

    # R6-P1-2: Generic `"status":"ERROR"` + `"retryable":false` + nested error/detail
    for stdout_2, stderr_2 in (
        (
            "",
            'AGY_ERROR: {"status":"ERROR","retryable":false,"error":{"status":"UNAVAILABLE","code":503}}',
        ),
        (
            "",
            'AGY_ERROR: {"status":"ERROR","retryable":false,"detail":"503 Service Unavailable"}',
        ),
        (
            '{"status":"ERROR","error":{"status":"ERROR","retryable":false,"error":{"status":"UNAVAILABLE","code":503}}}',
            "",
        ),
    ):
        with pytest.raises(CliBackendError) as err_p2:
            provider.parse_outcome(
                stdout=stdout_2, stderr=stderr_2, returncode=1, capture_dir=cap_txt
            )
        assert not isinstance(err_p2.value, CliRetryableError)

    # R6-P1-3: Structured logs with `"level"` + `"error"`/`"finished_reason"` and `"type":"error"` events
    ok_lvl_err = provider.parse_outcome(
        stdout='{"status":"SUCCESS","response":"partial"}\n{"level":"warn","msg":"telemetry dropped","error":"connection refused"}',
        stderr="",
        returncode=0,
        capture_dir=cap_txt,
    )
    assert ok_lvl_err.text == "partial"

    ok_lvl_fin = provider.parse_outcome(
        stdout='{"status":"SUCCESS","response":"partial"}\n{"level":"info","finished_reason":"stop","msg":"done"}',
        stderr="",
        returncode=0,
        capture_dir=cap_txt,
    )
    assert ok_lvl_fin.text == "partial"

    with pytest.raises(CliBackendError) as err_type_err:
        provider.parse_outcome(
            stdout='{"type":"error","error":"network error","retryable":false}',
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_type_err.value, CliRetryableError)

    # R6-P1-4: Quoted `AGY_ERROR:` inside stderr JSON logs (col-0 or prefixed)
    ok_q1 = provider.parse_outcome(
        stdout='{"status":"SUCCESS","response":"partial"}',
        stderr='{"level":"debug","msg":"previous attempt: AGY_ERROR: HTTP 503; retry succeeded"}',
        returncode=0,
        capture_dir=cap_txt,
    )
    assert ok_q1.text == "partial"

    ok_q2 = provider.parse_outcome(
        stdout='{"status":"SUCCESS","response":"ok"}',
        stderr='[2026-12-07] {"level":"debug","msg":"recovered AGY_ERROR: HTTP 503"}',
        returncode=0,
        capture_dir=cap_txt,
    )
    assert ok_q2.text == "ok"

    with pytest.raises(CliBackendError) as err_q3:
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":"bad schema"}',
            stderr='{"level":"debug","msg":"previous attempt: AGY_ERROR: HTTP 503"}',
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_q3.value, CliRetryableError)

    # R6-P1-5: Numeric quantities (`400 ms`, `400 requests/min`, `400/min`, `400 rate limit`) are not HTTP 400
    for stdout_5, stderr_5 in (
        ('{"status":"ERROR","error":"HTTP 503 Service Unavailable after 400 ms"}', ""),
        ('{"status":"ERROR","error":"RESOURCE_EXHAUSTED: quota limit 400 requests/min"}', ""),
        ('{"status":"ERROR","error":"RESOURCE_EXHAUSTED: exceeded 400 rate limit"}', ""),
        ("", "AGY_ERROR: HTTP 429 Too Many Requests (limit 400/min)\n"),
    ):
        with pytest.raises(CliRetryableError):
            provider.parse_outcome(
                stdout=stdout_5, stderr=stderr_5, returncode=1, capture_dir=cap_txt
            )
    for term_err_5 in (
        '{"status":"ERROR","error":"HTTP 400 Bad Request"}',
        '{"status":"ERROR","error":"400 Bad Request"}',
        '{"status":"ERROR","error":"status_code=400 invalid schema"}',
    ):
        with pytest.raises(CliBackendError) as err_real_400:
            provider.parse_outcome(
                stdout=term_err_5, stderr="", returncode=1, capture_dir=cap_txt
            )
        assert not isinstance(err_real_400.value, CliRetryableError)

    # R6-P1-6: Cross-block `retryable:true` never bleeds onto a later `401`
    for stdout_6, stderr_6 in (
        (
            '{"status":"ERROR","error":{"code":503}}\n'
            'AGY_ERROR: {"message":"connection reset","retryable":true}\n'
            'AGY_ERROR: {"code":401}',
            "",
        ),
        (
            "",
            'AGY_ERROR: {"message":"connection reset","retryable":true}\n'
            'AGY_ERROR: {"code":401}',
        ),
        (
            'AGY_ERROR: {"code":503}\n{"status":"ERROR"}',
            'AGY_ERROR: {"message":"connection reset","retryable":true}\n'
            'AGY_ERROR: {"code":401}',
        ),
    ):
        with pytest.raises(CliBackendError) as err_p6:
            provider.parse_outcome(
                stdout=stdout_6, stderr=stderr_6, returncode=1, capture_dir=cap_txt
            )
        assert not isinstance(err_p6.value, CliRetryableError)

    # R6-P1-7: Timeout branch preserves active 429 diagnostic (30.0s backoff); generic drops superseded error
    with pytest.raises(CliRetryableError) as err_p7_to:
        provider.parse_outcome(
            stdout=(
                '{"status":"ERROR","finished_reason":"deadline_exceeded","error":{"code":503}}\n'
                'AGY_ERROR: {"code":429}'
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert backoff_seconds(1, str(err_p7_to.value), CliRetryPolicy(), jitter=1) == 30.0

    with pytest.raises(CliRetryableError) as err_p7_gen:
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":{"code":503}}\nAGY_ERROR: {"code":429}',
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert "429" in str(err_p7_gen.value) and "503" not in str(err_p7_gen.value)

    # R6-P1-8: Split-line `AGY_ERROR:\n{...}` captures error metadata without swallowing result/log JSON
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"SUCCESS","response":"partial"}',
            stderr='AGY_ERROR:\n{"status":"DEADLINE_EXCEEDED","retryable":true}',
            returncode=0,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"SUCCESS","response":"partial"}\nAGY_ERROR:\n{"status":"DEADLINE_EXCEEDED","retryable":true}\n',
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    ok_split_warn = provider.parse_outcome(
        stdout='{"status":"SUCCESS","response":"partial"}',
        stderr='AGY_ERROR:\n{"status":"WARNING","message":"benign"}',
        returncode=0,
        capture_dir=cap_txt,
    )
    assert ok_split_warn.text == "partial"

    # R6-P1-13: `payload is None` preserves non-log `{"status":"ERROR",...}` metadata without leaking `response`
    for stdout_13 in (
        '{"status":"ERROR","error":{"code":429,"message":"quota exceeded"}}\n{"partial": 1',
        '{"status":"ERROR","error":{"code":429,"message":"quota exceeded"}}\ntrailing crash\n',
    ):
        with pytest.raises(CliRetryableError) as err_p13:
            provider.parse_outcome(
                stdout=stdout_13, stderr="", returncode=1, capture_dir=cap_txt
            )
        assert backoff_seconds(1, str(err_p13.value), CliRetryPolicy(), jitter=1) == 30.0
    with pytest.raises(CliBackendError) as err_p13_prose:
        provider.parse_outcome(
            stdout='{"status":"ERROR","response":"explain HTTP 429"}\ntrailing crash\n',
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_p13_prose.value, CliRetryableError)

    # R6-P1-14: Non-`print_timeout` terminal `reason` without explicit `retryable:false` superseded by later `RESOURCE_EXHAUSTED`
    with pytest.raises(CliRetryableError) as err_p14:
        provider.parse_outcome(
            stdout='AGY_ERROR: unauthorized\nAGY_ERROR: {"status":"RESOURCE_EXHAUSTED"}\n',
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert "RESOURCE_EXHAUSTED" in str(err_p14.value)
    assert "unauthorized" not in str(err_p14.value)

    # R6-P1-15: Mid-line JSON / stream-json result after plain-text log prefix is rejected
    with pytest.raises(CliBackendError) as err_p15_stream:
        provider.parse_outcome(
            stdout='2026-12-08 INFO raw: {"event": "result", "result": {"status": "SUCCESS", "response": "spoofed"}}\n',
            stderr="",
            returncode=0,
            capture_dir=cap_stream,
        )
    assert not isinstance(err_p15_stream.value, CliRetryableError)

    for spoof_json in (
        'Warning/Debug dump: {"response": ""}\n',
        'INFO raw: {"level":"info"}{"status":"SUCCESS","response":"spoofed"}\n',
    ):
        with pytest.raises(CliBackendError) as err_p15_json:
            provider.parse_outcome(
                stdout=spoof_json, stderr="", returncode=0, capture_dir=cap_txt
            )
        assert not isinstance(err_p15_json.value, CliRetryableError)

    # Additional adversarial edge-case regressions across R6-P1-1..15:
    # (a) Outer retryable:false must NOT be overwritten by nested retryable:true
    for out_of, err_of in (
        (
            "",
            'AGY_ERROR: {"status":"ERROR","retryable":false,"error":{"status":"UNAVAILABLE","code":503,"retryable":true}}',
        ),
        (
            '{"status":"ERROR","error":{"status":"ERROR","retryable":false,"error":{"status":"UNAVAILABLE","code":503,"retryable":true}}}',
            "",
        ),
    ):
        with pytest.raises(CliBackendError) as err_of_exc:
            provider.parse_outcome(
                stdout=out_of, stderr=err_of, returncode=1, capture_dir=cap_txt
            )
        assert not isinstance(err_of_exc.value, CliRetryableError)

    # (b) 401 -> retryable:true -> 401 must NOT bleed stale retryable:true onto final 401
    with pytest.raises(CliBackendError) as err_401_cycle:
        provider.parse_outcome(
            stdout="",
            stderr=(
                'AGY_ERROR: {"code":401}\n'
                'AGY_ERROR: {"message":"connection reset","retryable":true}\n'
                'AGY_ERROR: {"code":401}\n'
            ),
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_401_cycle.value, CliRetryableError)

    # (c) Split-line AGY_ERROR:\n{"status":"ERROR",...} captured on stderr and metadata-bearing stdout
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"SUCCESS","response":"partial"}',
            stderr='AGY_ERROR:\n{"status":"ERROR","code":503,"retryable":true}',
            returncode=0,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliBackendError) as err_split_err_false:
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":{"code":503}}',
            stderr='AGY_ERROR:\n{"status":"ERROR","retryable":false,"error":{"status":"UNAVAILABLE","code":503}}',
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_split_err_false.value, CliRetryableError)
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='AGY_ERROR:\n{"status":"ERROR","code":503,"retryable":true}\n{"status":"SUCCESS","response":"partial"}\n',
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )

    # (d) Weak `(400)` must not overwrite explicit HTTP 503 or RESOURCE_EXHAUSTED; colon/Client Error recognized
    for retry_msg in (
        '{"status":"ERROR","error":"HTTP 503 Service Unavailable (400)"}',
        '{"status":"ERROR","error":"RESOURCE_EXHAUSTED: quota limit (400)"}',
    ):
        with pytest.raises(CliRetryableError):
            provider.parse_outcome(
                stdout=retry_msg, stderr="", returncode=1, capture_dir=cap_txt
            )
    for term_after in (
        '{"status":"ERROR","error":{"code":503}}\nAGY_ERROR: 400: Bad Request\n',
        '{"status":"ERROR","error":{"code":503}}\nAGY_ERROR: 403 Client Error: Forbidden\n',
    ):
        with pytest.raises(CliBackendError) as err_strong_term:
            provider.parse_outcome(
                stdout=term_after, stderr="", returncode=1, capture_dir=cap_txt
            )
        assert not isinstance(err_strong_term.value, CliRetryableError)

    # (e) Nested warning in payload["error"] with print_timeout & JSON-stringified warning detail
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":{"error":{"severity":"WARNING","message":"print_timeout ignored"}}}',
            stderr='AGY_ERROR: {"code":503}\n',
            returncode=1,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliBackendError) as err_warn_str:
        provider.parse_outcome(
            stdout='{"event":"error","detail":"{\\"severity\\":\\"WARNING\\",\\"message\\":\\"HTTP 503 benign\\"}"}\n',
            stderr="invalid argument: bad schema\n",
            returncode=1,
            capture_dir=cap_stream,
        )
    assert not isinstance(err_warn_str.value, CliRetryableError)

    # (f) Prose-prefixed stream-json event:"error", truncated stderr JSON, and warning-only SUCCESS payload
    with pytest.raises(CliBackendError) as err_prose_ev:
        provider.parse_outcome(
            stdout='2026-12-08 DEBUG raw: {"event":"error","code":503,"retryable":true}\n',
            stderr="invalid argument: bad schema\n",
            returncode=1,
            capture_dir=cap_stream,
        )
    assert not isinstance(err_prose_ev.value, CliRetryableError)
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":{"code":503}}',
            stderr='{\n  "status": "SUCCESS",\n  "response": "see AGY_ERROR: print_timeout\n',
            returncode=1,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"SUCCESS","response":"partial"}',
            stderr="{not json} AGY_ERROR: HTTP 503\n",
            returncode=0,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliBackendError) as err_succ_warn_trunc:
        provider.parse_outcome(
            stdout='{"status":"SUCCESS","error":{"severity":"WARNING","message":"cache"}}\n{"partial": 1',
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_succ_warn_trunc.value, CliRetryableError)
    assert "SUCCESS" not in str(err_succ_warn_trunc.value)


def test_r7_p1_agy_cross_block_severity_excerpt_conflict_print_timeout_and_json_error_events(
    tmp_path: Path,
) -> None:
    """Round 8 regressions for `R7-P1-6`..`R7-P1-15` in `agy.py`."""
    from co_scientist.llm.retry import (
        CliBackendError,
        CliRetryableError,
        CliRetryPolicy,
        backoff_seconds,
    )

    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.25')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)

    cap_txt = tmp_path / "r7_txt"
    cap_txt.mkdir()
    (cap_txt / "_agy_mode.json").write_text(
        json.dumps({"mode": "text"}), encoding="utf-8"
    )
    cap_stream = tmp_path / "r7_stream"
    cap_stream.mkdir()
    (cap_stream / "_agy_mode.json").write_text(
        json.dumps({"mode": "text", "stream_json": True}), encoding="utf-8"
    )

    # R7-P1-6: Generic `"status":"ERROR"` suppression applies only within `same_object=True`,
    # never bleeding stale `retryable:false` across separate `AGY_ERROR:` blocks onto later 429.
    with pytest.raises(CliRetryableError) as err_r7_6:
        provider.parse_outcome(
            stdout="",
            stderr=(
                'AGY_ERROR: {"status":"ERROR","message":"invalid schema","retryable":false}\n'
                'AGY_ERROR: {"status":"RESOURCE_EXHAUSTED","code":429}\n'
            ),
            returncode=1,
            capture_dir=cap_txt,
        )
    assert backoff_seconds(1, str(err_r7_6.value), CliRetryPolicy(), jitter=1) == 30.0

    # R7-P1-7: Discarded warning `type:"error"` events and `"severity"` logs must not resurrect
    # as live `HTTP 503` via `_extract_error_result_payload`.
    for cap_c, out_c in (
        (cap_stream, '{"type":"error","severity":"WARNING","error":"HTTP 503"}\n'),
        (cap_stream, '{"type":"error","severity":"INFO","error":"HTTP 503"}\n'),
        (cap_stream, '{"severity":"INFO","error":"HTTP 503"}\n'),
        (cap_txt, '{"severity":"WARNING","error":"HTTP 503"}\ntrailing\n'),
        (
            cap_stream,
            '{"event":"result","result":{"severity":"WARNING","error":"HTTP 503"}} trailing\n',
        ),
    ):
        with pytest.raises(CliBackendError) as err_r7_7:
            provider.parse_outcome(
                stdout=out_c,
                stderr="invalid argument: bad schema\n",
                returncode=1,
                capture_dir=cap_c,
            )
        assert not isinstance(err_r7_7.value, CliRetryableError), out_c

    # R7-P1-8: Trailing sentence period does not break HTTP code detection, while decimals stay ignored.
    for msg_p in ("HTTP 401.", "status 401.", "error 401.", "(401).", "HTTP 401. Retry later."):
        with pytest.raises(CliBackendError) as err_r7_8:
            provider.parse_outcome(
                stdout=f'{{"status":"ERROR","error":{{"code":503}}}}\nAGY_ERROR: {msg_p}\n',
                stderr="",
                returncode=1,
                capture_dir=cap_txt,
            )
        assert not isinstance(err_r7_8.value, CliRetryableError), msg_p
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":"HTTP 503 Service Unavailable after code 401.5"}',
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )

    # R7-P1-9: Split-line `AGY_ERROR:\n{...}` ignores `severity:"INFO"` logs and captures `level:"ERROR"`.
    ok_r7_9_info = provider.parse_outcome(
        stdout='{"status":"SUCCESS","response":"done"}\nAGY_ERROR:\n{"severity":"INFO","message":"telemetry flushed"}\n',
        stderr="",
        returncode=0,
        capture_dir=cap_txt,
    )
    assert ok_r7_9_info.text == "done"
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"SUCCESS","response":"done"}',
            stderr='AGY_ERROR:\n{"level":"ERROR","code":503,"message":"backend unavailable"}',
            returncode=0,
            capture_dir=cap_txt,
        )
    ok_r7_9_warn = provider.parse_outcome(
        stdout='{"status":"SUCCESS","response":"done"}\nAGY_ERROR:\n{"level":"warn","message":"benign"}\n',
        stderr="",
        returncode=0,
        capture_dir=cap_txt,
    )
    assert ok_r7_9_warn.text == "done"

    # R7-P1-10: Long stderr `AGY_ERROR:` preserves `code: 429` (30.0s backoff) across all 3 failure branches.
    long_429_stderr = "AGY_ERROR: " + json.dumps({"message": "x" * 500, "code": 429})
    long_429_multiline = (
        'AGY_ERROR: {\n  "message": "' + ("x" * 500) + '",\n  "code": 429\n}'
    )
    for stderr_10 in (long_429_stderr, long_429_multiline):
        for stdout_10 in (
            'AGY_ERROR: DEADLINE_EXCEEDED\n{"status":"ERROR","finished_reason":"deadline_exceeded"}',
            '{"status":"ERROR","error":"upstream failure"}',
            "some non-json stdout\n",
        ):
            with pytest.raises(CliRetryableError) as err_r7_10:
                provider.parse_outcome(
                    stdout=stdout_10,
                    stderr=stderr_10,
                    returncode=1,
                    capture_dir=cap_txt,
                )
            assert (
                backoff_seconds(1, str(err_r7_10.value), CliRetryPolicy(), jitter=1)
                == 30.0
            ), (stdout_10, str(err_r7_10.value))

    # R7-P1-11: Outer `retryable:false` survives ANY `same_object=True` conflict inside one `AGY_ERROR:` dict.
    for stderr_11 in (
        'AGY_ERROR: {"status":"ERROR","reason":"retry_budget_exhausted","retryable":false,"error":{"reason":"rate_limit","code":429}}',
        'AGY_ERROR: {"status":"UNAUTHENTICATED","retryable":false,"error":{"code":429}}',
        'AGY_ERROR: {"code":400,"retryable":false,"error":{"status":"UNAVAILABLE","code":503}}',
        'AGY_ERROR: {"code":400,"retryable":false,"error":{"status":"UNAVAILABLE","code":503,"retryable":true}}',
    ):
        with pytest.raises(CliBackendError) as err_r7_11:
            provider.parse_outcome(
                stdout="", stderr=stderr_11, returncode=1, capture_dir=cap_txt
            )
        assert not isinstance(err_r7_11.value, CliRetryableError), stderr_11

    # R7-P1-12: Explicit `retryable:true` on `print_timeout` survives `payload is None`,
    # while non-print_timeout nested `retryable:true` stays terminal.
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"ERROR","finished_reason":"print_timeout","error":{"reason":"print_timeout","retryable":true}}\nfailed to clean up child process\n',
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliBackendError) as err_r7_12_term:
        provider.parse_outcome(
            stdout='{"status":"ERROR","finished_reason":"print_timeout","error":{"reason":"rate_limit","retryable":true}}\nfailed to clean up child process\n',
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_r7_12_term.value, CliRetryableError)

    # R7-P1-13: Warning-only `payload["error"]` strings/dicts neither trigger false `print_timeout`
    # nor fail exit-0 `SUCCESS` responses.
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":"WARNING: print_timeout configured"}',
            stderr='AGY_ERROR: {"code":503}\n',
            returncode=1,
            capture_dir=cap_txt,
        )
    for ok_warn_stdout in (
        '{"status":"SUCCESS","response":"done","error":{"severity":"WARNING","message":"cache unavailable"}}',
        '{"status":"SUCCESS","response":"done","error":"WARNING: deprecated model"}',
        '{"status":"SUCCESS","response":"done","error":"{\\"severity\\":\\"WARNING\\",\\"message\\":\\"cache\\"}"}',
    ):
        ok_r7_13 = provider.parse_outcome(
            stdout=ok_warn_stdout, stderr="", returncode=0, capture_dir=cap_txt
        )
        assert ok_r7_13.text == "done"

    # R7-P1-14: JSON-mode (`stream_json=False`) folds trailing `type:"error"` events on failure paths
    # while still ignoring recovered `type:"error"` events on exit-0 `SUCCESS`.
    with pytest.raises(CliRetryableError) as err_r7_14_429:
        provider.parse_outcome(
            stdout=(
                '{"status":"ERROR","message":"request failed"}\n'
                '{"type":"error","error":{"code":429,"status":"RESOURCE_EXHAUSTED"}}\n'
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert (
        backoff_seconds(1, str(err_r7_14_429.value), CliRetryPolicy(), jitter=1) == 30.0
    )
    with pytest.raises(CliBackendError) as err_r7_14_401:
        provider.parse_outcome(
            stdout=(
                '{"status":"ERROR","error":{"code":503}}\n'
                '{"type":"error","error":{"code":401,"retryable":false}}\n'
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_r7_14_401.value, CliRetryableError)
    ok_r7_14_rec = provider.parse_outcome(
        stdout='{"type":"error","error":{"code":503}}\n{"status":"SUCCESS","response":"recovered"}\n',
        stderr="",
        returncode=0,
        capture_dir=cap_txt,
    )
    assert ok_r7_14_rec.text == "recovered"

    # R7-P1-15: GCP/Cloud structured log dicts with `"severity"` do not impersonate `agy` payloads.
    for sev_stdout, exp_text in (
        (
            '{"status":"SUCCESS","response":"real answer"}\n{"severity":"INFO","status":"ok","message":"telemetry flushed"}\n',
            "real answer",
        ),
        (
            '{"status":"SUCCESS","response":"real answer"}\n{"severity":"WARNING","status":"WARNING","message":"deprecated"}\n',
            "real answer",
        ),
        (
            '{"status":"SUCCESS","response":"done"}\n{"severity":"INFO","error":"x"}\n',
            "done",
        ),
        (
            '{"status":"SUCCESS","response":"done"}\n{"severity":"WARNING","finished_reason":"stop"}\n',
            "done",
        ),
    ):
        ok_r7_15 = provider.parse_outcome(
            stdout=sev_stdout, stderr="", returncode=0, capture_dir=cap_txt
        )
        assert ok_r7_15.text == exp_text, sev_stdout
    with pytest.raises(CliBackendError) as err_r7_15_only:
        provider.parse_outcome(
            stdout='{"severity":"INFO","status":"SUCCESS","message":"logger init"}\n',
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(err_r7_15_only.value, CliRetryableError)

    # Additional Round 8 hardening regressions:
    # (a) Cross-block stale `retryable:false` must not bleed onto later transient blocks omitting `status`
    for cross_stderr in (
        'AGY_ERROR: {"status":"ERROR","message":"invalid schema","retryable":false}\nAGY_ERROR: {"code":429}\n',
        'AGY_ERROR: {"status":"ERROR","message":"invalid schema","retryable":false}\nAGY_ERROR: {"reason":"rate_limit"}\n',
        'AGY_ERROR: {"message":"invalid schema","retryable":false}\nAGY_ERROR: {"status":"RESOURCE_EXHAUSTED","code":429}\n',
        'AGY_ERROR: {"status":"ERROR","message":"invalid schema","retryable":false}\nAGY_ERROR: HTTP 429 Too Many Requests\n',
    ):
        with pytest.raises(CliRetryableError) as err_r8_cross:
            provider.parse_outcome(
                stdout="", stderr=cross_stderr, returncode=1, capture_dir=cap_txt
            )
        assert (
            backoff_seconds(1, str(err_r8_cross.value), CliRetryPolicy(), jitter=1)
            == 30.0
        ), cross_stderr

    # (b) `stream-json` `event:"result"` with `severity`/`level` non-result dicts and nested INFO/DEBUG
    # inside `type:"error"` must not resurrect HTTP 503 or wipe exit-0 SUCCESS.
    for cap_nr, stdout_nr in (
        (
            cap_stream,
            '{"event":"result","result":{"severity":"WARNING","error":"HTTP 503"}}\n',
        ),
        (
            cap_stream,
            '{"type":"error","error":{"severity":"INFO","message":"HTTP 503"}}\n',
        ),
        (
            cap_stream,
            '{"type":"error","detail":"{\\"severity\\":\\"INFO\\",\\"message\\":\\"HTTP 503\\"}"}\n',
        ),
        (
            cap_txt,
            '{"status":"ERROR","message":"bad schema"}\n{"type":"error","error":{"level":"debug","message":"HTTP 503"}}\n',
        ),
    ):
        with pytest.raises(CliBackendError) as err_r8_nr:
            provider.parse_outcome(
                stdout=stdout_nr,
                stderr="invalid argument: bad schema\n",
                returncode=1,
                capture_dir=cap_nr,
            )
        assert not isinstance(err_r8_nr.value, CliRetryableError), stdout_nr

    for ok_stream_out in (
        (
            '{"event":"result","result":{"status":"SUCCESS","response":"real answer"}}\n'
            '{"event":"result","result":{"severity":"WARNING","message":"telemetry"}}\n'
        ),
        (
            '{"event":"result","result":{"status":"SUCCESS","response":"real answer"}}\n'
            '{"level":"info","event":"result","result":{"error":"HTTP 503"}}\n'
        ),
    ):
        ok_r8_st = provider.parse_outcome(
            stdout=ok_stream_out, stderr="", returncode=0, capture_dir=cap_stream
        )
        assert ok_r8_st.text == "real answer"

    # (c) Multiline/inline `WARNING:` string carrying embedded `[cli] AGY_ERROR:` / `; AGY_ERROR:` must fail
    for warn_emb in (
        'WARNING: slow\n[cli] AGY_ERROR: {"code": 401}',
        'WARNING: slow; AGY_ERROR: {"code": 401}',
    ):
        with pytest.raises(CliBackendError) as err_r8_we:
            provider.parse_outcome(
                stdout=json.dumps(
                    {"status": "SUCCESS", "response": "done", "error": warn_emb}
                ),
                stderr="",
                returncode=0,
                capture_dir=cap_txt,
            )
        assert not isinstance(err_r8_we.value, CliRetryableError), warn_emb
    ok_r8_two_warn = provider.parse_outcome(
        stdout=json.dumps(
            {
                "status": "SUCCESS",
                "response": "done",
                "error": "AGY_ERROR: WARNING: a\nAGY_ERROR: WARNING: b",
            }
        ),
        stderr="",
        returncode=0,
        capture_dir=cap_txt,
    )
    assert ok_r8_two_warn.text == "done"

    # (d) `reason="quota_exceeded"` (underscore) keeps 30.0s rate-limit backoff across all 3 failure branches
    long_qe_stderr = "AGY_ERROR: " + json.dumps(
        {"message": "x" * 500, "reason": "quota_exceeded"}
    )
    for stdout_qe in (
        'AGY_ERROR: DEADLINE_EXCEEDED\n{"status":"ERROR","finished_reason":"deadline_exceeded"}',
        '{"status":"ERROR","error":"upstream failure"}',
        "some non-json stdout\n",
    ):
        with pytest.raises(CliRetryableError) as err_r8_qe:
            provider.parse_outcome(
                stdout=stdout_qe,
                stderr=long_qe_stderr,
                returncode=1,
                capture_dir=cap_txt,
            )
        assert (
            backoff_seconds(1, str(err_r8_qe.value), CliRetryPolicy(), jitter=1)
            == 30.0
        ), (stdout_qe, str(err_r8_qe.value))


def test_r8_p1_agy_generic_wrapper_warning_payload_and_top_level_error_fields(
    tmp_path: Path,
) -> None:
    """Round 9 regressions for `R8-P1-1`, `R8-P1-2`, and `R8-P1-3` in `agy.py`."""
    from co_scientist.llm.retry import (
        CliBackendError,
        CliRetryableError,
        CliRetryPolicy,
        backoff_seconds,
    )

    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.25')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)

    cap_txt = tmp_path / "r8_txt"
    cap_txt.mkdir()
    (cap_txt / "_agy_mode.json").write_text(
        json.dumps({"mode": "text"}), encoding="utf-8"
    )
    cap_stream = tmp_path / "r8_stream"
    cap_stream.mkdir()
    (cap_stream / "_agy_mode.json").write_text(
        json.dumps({"mode": "text", "stream_json": True}), encoding="utf-8"
    )

    # R8-P1-1: Generic wrapper status (`ERROR`/`FAILED`/`FAILURE`) must never wipe earlier
    # specific `AGY_ERROR` metadata in cross-block merges.
    for out_w, err_w in (
        (
            '{"status":"ERROR","error":{"status":"ERROR","message":"request failed"}}',
            'AGY_ERROR: {"status":"RESOURCE_EXHAUSTED","code":429}\n',
        ),
        (
            "",
            (
                'AGY_ERROR: {"status":"RESOURCE_EXHAUSTED","code":429}\n'
                'AGY_ERROR: {"status":"ERROR","message":"turn aborted"}\n'
            ),
        ),
    ):
        with pytest.raises(CliRetryableError) as exc_r8_1_ret:
            provider.parse_outcome(
                stdout=out_w, stderr=err_w, returncode=1, capture_dir=cap_txt
            )
        assert (
            backoff_seconds(1, str(exc_r8_1_ret.value), CliRetryPolicy(), jitter=1)
            == 30.0
        ), (out_w, err_w, str(exc_r8_1_ret.value))

    for out_t, err_t in (
        (
            '{"status":"ERROR","error":{"status":"ERROR","message":"request timed out"}}',
            'AGY_ERROR: {"status":"UNAUTHENTICATED","code":401,"retryable":false}\n',
        ),
        (
            (
                '{"status":"ERROR","message":"failed"}\n'
                '{"type":"error","status":"FAILED","message":"connection error"}\n'
            ),
            'AGY_ERROR: {"status":"UNAUTHENTICATED","code":401,"retryable":false}\n',
        ),
    ):
        with pytest.raises(CliBackendError) as exc_r8_1_term:
            provider.parse_outcome(
                stdout=out_t, stderr=err_t, returncode=1, capture_dir=cap_txt
            )
        assert not isinstance(exc_r8_1_term.value, CliRetryableError), (
            out_t,
            err_t,
            str(exc_r8_1_term.value),
        )

    # R8-P1-2: Warning-only JSON records (including `event:"result"` wrappers and bare
    # `status:"WARNING"` dicts) must never replace `SUCCESS` with empty `end_turn` or
    # masquerade as a standalone empty `SUCCESS`.
    succ_line = '{"status":"SUCCESS","response":"done","usage":{"input_tokens":12,"output_tokens":3}}'
    for trailing_warn in (
        '{"error":"WARNING: deprecated model"}',
        '{"error":{"severity":"WARNING","message":"cache"}}',
        '{"event":"result","result":{"error":"WARNING: deprecated model"}}',
        '{"event":"result","result":{"error":{"severity":"WARNING","message":"cache"}}}',
        '{"status":"WARNING","message":"deprecated model"}',
    ):
        out_ok = provider.parse_outcome(
            stdout=f"{succ_line}\n{trailing_warn}",
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
        assert out_ok.text == "done", trailing_warn
        assert out_ok.input_tokens == 12, trailing_warn
        assert out_ok.output_tokens == 3, trailing_warn

    for warn_only_out, cap_w in (
        ('{"error":"WARNING: deprecated model"}', cap_txt),
        ('{"status":"WARNING","message":"deprecated model"}', cap_txt),
        ('{"event":"result","result":{"error":"WARNING: deprecated model"}}', cap_txt),
        ('{"event":"result","result":{"error":"WARNING: deprecated model"}}', cap_stream),
    ):
        with pytest.raises(CliBackendError) as exc_r8_2:
            provider.parse_outcome(
                stdout=warn_only_out, stderr="", returncode=0, capture_dir=cap_w
            )
        assert not isinstance(exc_r8_2.value, CliRetryableError), warn_only_out

    # Genuine `event:"result"` carrying both SUCCESS response and warning `error` still succeeds
    ok_stream_warn = provider.parse_outcome(
        stdout=(
            '{"event":"result","result":{"status":"SUCCESS","response":"done",'
            '"error":"WARNING: deprecated","usage":{"input_tokens":12,"output_tokens":3}}}\n'
        ),
        stderr="",
        returncode=0,
        capture_dir=cap_stream,
    )
    assert ok_stream_warn.text == "done" and ok_stream_warn.input_tokens == 12

    # R8-P1-3: Selected error `payload` preserves top-level `code`/`retryable`/`reason`/
    # `message`/`detail`/`status` identically across clean AND trailing-line stdout, while
    # never extracting top-level keys from `status == "SUCCESS"` payloads without `raw_error`.
    for suffix in ("", "\nfailed to clean up child process\n"):
        for retry_30_payload in (
            '{"status":"ERROR","code":429}',
            '{"status":"ERROR","message":"HTTP 429 Too Many Requests"}',
            '{"status":"ERROR","detail":{"code":429,"message":"rate limited"}}',
            '{"status":"RESOURCE_EXHAUSTED","message":"quota"}',
        ):
            with pytest.raises(CliRetryableError) as exc_r8_3_ret:
                provider.parse_outcome(
                    stdout=retry_30_payload + suffix,
                    stderr="",
                    returncode=1,
                    capture_dir=cap_txt,
                )
            msg_ret = str(exc_r8_3_ret.value)
            assert "unknown agy error" not in msg_ret, (retry_30_payload, suffix, msg_ret)
            assert (
                backoff_seconds(1, msg_ret, CliRetryPolicy(), jitter=1) == 30.0
            ), (retry_30_payload, suffix, msg_ret)

        for term_payload in (
            '{"status":"ERROR","retryable":false,"error":{"code":503}}',
            '{"status":"ERROR","retryable":false,"error":{"code":503,"retryable":true}}',
            '{"status":"ERROR","finished_reason":"print_timeout","error":{"reason":"rate_limit","retryable":true}}',
            '{"status":"UNAUTHENTICATED","message":"bad token"}',
        ):
            with pytest.raises(CliBackendError) as exc_r8_3_term:
                provider.parse_outcome(
                    stdout=term_payload + suffix,
                    stderr="",
                    returncode=1,
                    capture_dir=cap_txt,
                )
            assert not isinstance(exc_r8_3_term.value, CliRetryableError), (
                term_payload,
                suffix,
                str(exc_r8_3_term.value),
            )
            assert "unknown agy error" not in str(exc_r8_3_term.value)

        with pytest.raises(CliRetryableError) as exc_r8_3_pt:
            provider.parse_outcome(
                stdout='{"status":"ERROR","finished_reason":"print_timeout","retryable":true}'
                + suffix,
                stderr="",
                returncode=3,
                capture_dir=cap_txt,
            )
        assert "print_timeout" in str(exc_r8_3_pt.value)

    # Guardrail: NEVER extract top-level `code`/`message` from a `status == "SUCCESS"` payload
    # without `raw_error` (both rc=0 and nonzero rc with terminal stderr).
    ok_succ_extra = provider.parse_outcome(
        stdout='{"status":"SUCCESS","response":"ok","code":429,"message":"HTTP 429"}',
        stderr="",
        returncode=0,
        capture_dir=cap_txt,
    )
    assert ok_succ_extra.text == "ok"
    with pytest.raises(CliBackendError) as exc_r8_3_succ_rc1:
        provider.parse_outcome(
            stdout='{"status":"SUCCESS","response":"partial","code":429}',
            stderr="invalid argument: bad schema\n",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_r8_3_succ_rc1.value, CliRetryableError)

    # Hardening regressions:
    # (a) Non-retryable `print_timeout` payload MUST NOT inherit `retryable:true` from
    #     unrelated terminal errors in `stderr` or `before_text` (clean & trailing-line parity).
    for suffix in ("", "\nfailed to clean up child process\n"):
        with pytest.raises(CliBackendError) as exc_pt_401:
            provider.parse_outcome(
                stdout='{"status":"ERROR","finished_reason":"print_timeout"}' + suffix,
                stderr='AGY_ERROR: {"status":"UNAUTHENTICATED","code":401,"retryable":true}\n',
                returncode=3,
                capture_dir=cap_txt,
            )
        assert not isinstance(exc_pt_401.value, CliRetryableError), (
            suffix,
            str(exc_pt_401.value),
        )
    with pytest.raises(CliBackendError) as exc_pt_before:
        provider.parse_outcome(
            stdout=(
                'AGY_ERROR: {"status":"UNAUTHENTICATED","code":401,"retryable":true}\n'
                '{"status":"ERROR","finished_reason":"print_timeout"}'
            ),
            stderr="",
            returncode=3,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_pt_before.value, CliRetryableError)
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"ERROR","finished_reason":"print_timeout"}',
            stderr='AGY_ERROR: {"reason":"print_timeout","retryable":true}\n',
            returncode=3,
            capture_dir=cap_txt,
        )

    # (b) Generic wrapper nested dicts carrying only plain-text transient messages MUST NOT
    #     wipe `stderr` `retryable:false` (matching plain-string `error`/`message` & trailing-line).
    for nested_generic_504 in (
        '{"status":"ERROR","error":{"status":"ERROR","message":"HTTP 504 Gateway Timeout"}}',
        '{"status":"ERROR","error":{"status":"FAILED","message":"503 Service Unavailable"}}',
        '{"status":"ERROR","detail":{"status":"ERROR","message":"503 Service Unavailable"}}',
    ):
        for suffix in ("", "\nfailed to clean up child process\n"):
            with pytest.raises(CliBackendError) as exc_nested_wrap:
                provider.parse_outcome(
                    stdout=nested_generic_504 + suffix,
                    stderr='AGY_ERROR: {"status":"UNAUTHENTICATED","code":401,"retryable":false}\n',
                    returncode=1,
                    capture_dir=cap_txt,
                )
            assert not isinstance(exc_nested_wrap.value, CliRetryableError), (
                nested_generic_504,
                suffix,
                str(exc_nested_wrap.value),
            )
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"ERROR","error":{"status":"ERROR","message":"HTTP 504 Gateway Timeout"}}',
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )

    # (c) `"status":"WARN"` warning dicts and bare `{"status":"WARNING","response":""}` records
    #     must not wipe valid `SUCCESS` results in JSON or `stream-json` modes.
    for trailing_warn_ext in (
        '{"error":{"status":"WARN","message":"deprecated"}}',
        '{"status":"WARNING","response":""}',
    ):
        out_ok_ext = provider.parse_outcome(
            stdout=f"{succ_line}\n{trailing_warn_ext}",
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
        assert out_ok_ext.text == "done" and out_ok_ext.input_tokens == 12
    out_inline_warn = provider.parse_outcome(
        stdout='{"status":"SUCCESS","response":"done","error":{"status":"WARN","message":"deprecated"}}',
        stderr="",
        returncode=0,
        capture_dir=cap_txt,
    )
    assert out_inline_warn.text == "done"
    out_stream_warn_status = provider.parse_outcome(
        stdout=(
            '{"event":"result","result":{"status":"SUCCESS","response":"done"}}\n'
            '{"event":"result","result":{"error":{"status":"WARN","message":"cache"}}}\n'
        ),
        stderr="",
        returncode=0,
        capture_dir=cap_stream,
    )
    assert out_stream_warn_status.text == "done"

    # ------------------------------------------------------------------
    # Round 10 regressions (R9-P1-6 & R9-P1-2):
    #   - Bare `{"status":"TIMEOUT"}` acts as a generic wrapper status so preceding
    #     structured transient/terminal error metadata survives intact.
    #   - Preceding stdout `retryable:false` (JSON `AGY_ERROR:` & `stream-json`
    #     `event == "error"`) and nested blank `code`/`reason` are never overridden
    #     by generic plain-text payload diagnostics.
    # ------------------------------------------------------------------
    # R9-P1-6: bare `{"status":"TIMEOUT"}` preserves prior transient errors across JSON & stream-json
    with pytest.raises(CliRetryableError) as exc_to_dl:
        provider.parse_outcome(
            stdout='{"status":"TIMEOUT"}',
            stderr='AGY_ERROR: {"status":"DEADLINE_EXCEEDED"}\n',
            returncode=1,
            capture_dir=cap_txt,
        )
    assert "DEADLINE_EXCEEDED" in str(exc_to_dl.value)

    with pytest.raises(CliRetryableError) as exc_to_503:
        provider.parse_outcome(
            stdout='{"status":"TIMEOUT"}',
            stderr='AGY_ERROR: {"status":"UNAVAILABLE","code":503}\n',
            returncode=1,
            capture_dir=cap_txt,
        )
    assert "UNAVAILABLE" in str(exc_to_503.value)

    with pytest.raises(CliRetryableError) as exc_to_429:
        provider.parse_outcome(
            stdout='AGY_ERROR: {"status":"RESOURCE_EXHAUSTED","code":429}\n{"status":"TIMEOUT"}',
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert (
        backoff_seconds(1, str(exc_to_429.value), CliRetryPolicy(), jitter=1) == 30.0
    ), str(exc_to_429.value)

    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"status":"TIMEOUT"}',
            stderr='AGY_ERROR: {"status":"UNAVAILABLE","retryable":true}\n',
            returncode=1,
            capture_dir=cap_txt,
        )

    with pytest.raises(CliRetryableError) as exc_stream_to_503:
        provider.parse_outcome(
            stdout=(
                '{"event":"error","status":"UNAVAILABLE","code":503}\n'
                '{"event":"result","result":{"status":"TIMEOUT"}}\n'
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_stream,
        )
    assert "UNAVAILABLE" in str(exc_stream_to_503.value)

    # R9-P1-6 terminal guardrails: INVALID_ARGUMENT message inside TIMEOUT, bare TIMEOUT without
    # prior error, and TIMEOUT+print_timeout after transient stderr all remain terminal CliBackendError.
    for to_term_out, to_term_err in (
        (
            '{"status":"TIMEOUT","message":"INVALID_ARGUMENT: timed out waiting for schema"}',
            "",
        ),
        ('{"status":"TIMEOUT"}', ""),
        (
            '{"status":"TIMEOUT","finished_reason":"print_timeout"}',
            'AGY_ERROR: {"status":"UNAVAILABLE","code":503}\n',
        ),
    ):
        with pytest.raises(CliBackendError) as exc_to_term:
            provider.parse_outcome(
                stdout=to_term_out,
                stderr=to_term_err,
                returncode=1,
                capture_dir=cap_txt,
            )
        assert not isinstance(exc_to_term.value, CliRetryableError), (
            to_term_out,
            to_term_err,
            str(exc_to_term.value),
        )

    # R9-P1-2: stdout `before_text` `retryable:false` (JSON & stream-json, clean & trailing-line)
    # and nested blank/non-structured `code`/`reason`/`retryable` must stay terminal CliBackendError.
    for suffix in ("", "\nfailed to clean up child process\n"):
        for r9_2_out, r9_2_err, r9_2_cap in (
            (
                'AGY_ERROR: {"status":"ERROR","retryable":false}\n'
                '{"status":"ERROR","message":"HTTP 429 Too Many Requests"}' + suffix,
                "",
                cap_txt,
            ),
            (
                '{"event":"error","status":"ERROR","retryable":false}\n'
                '{"event":"result","result":{"status":"ERROR","message":"HTTP 429 Too Many Requests"}}'
                + suffix,
                "",
                cap_stream,
            ),
            (
                'AGY_ERROR: {"status":"UNAVAILABLE","retryable":false}\n'
                '{"status":"TIMEOUT","finished_reason":"deadline_exceeded"}' + suffix,
                "",
                cap_txt,
            ),
            (
                'AGY_ERROR: {"status":"UNAVAILABLE","retryable":false}\n'
                '{"status":"ERROR","finished_reason":"deadline_exceeded"}' + suffix,
                "",
                cap_txt,
            ),
            (
                '{"status":"ERROR","error":{"code":"","message":"HTTP 429 Too Many Requests"}}'
                + suffix,
                'AGY_ERROR: {"status":"ERROR","retryable":false}\n',
                cap_txt,
            ),
            (
                '{"status":"ERROR","error":{"reason":" ","message":"HTTP 429 Too Many Requests"}}'
                + suffix,
                'AGY_ERROR: {"status":"ERROR","retryable":false}\n',
                cap_txt,
            ),
            (
                '{"status":"ERROR","error":{"code":false,"retryable":"true","message":"HTTP 429 Too Many Requests"}}'
                + suffix,
                'AGY_ERROR: {"status":"ERROR","retryable":false}\n',
                cap_txt,
            ),
            (
                '{"status":"ERROR","error":"{upstream} HTTP 429 Too Many Requests"}'
                + suffix,
                'AGY_ERROR: {"status":"ERROR","retryable":false}\n',
                cap_txt,
            ),
            (
                '{"status":"ERROR","detail":"{context} HTTP 429 Too Many Requests"}'
                + suffix,
                'AGY_ERROR: {"status":"ERROR","retryable":false}\n',
                cap_txt,
            ),
            (
                'AGY_ERROR: {"status":"ERROR","retryable":false}\n'
                '{"status":"ERROR","detail":"see AGY_ERROR logs; HTTP 429 Too Many Requests"}'
                + suffix,
                "",
                cap_txt,
            ),
            (
                '{"status":"ERROR","error":{"code":[""],"message":"rate limit exceeded"}}'
                + suffix,
                'AGY_ERROR: {"status":"ERROR","retryable":false}\n',
                cap_txt,
            ),
            (
                '{"status":"ERROR","error":"AGY_ERROR: {\\"status\\":\\"ERROR\\",\\"message\\":\\"HTTP 429 Too Many Requests\\"}"}'
                + suffix,
                'AGY_ERROR: {"status":"ERROR","retryable":false}\n',
                cap_txt,
            ),
        ):
            with pytest.raises(CliBackendError) as exc_r9_2:
                provider.parse_outcome(
                    stdout=r9_2_out,
                    stderr=r9_2_err,
                    returncode=1,
                    capture_dir=r9_2_cap,
                )
            assert not isinstance(exc_r9_2.value, CliRetryableError), (
                r9_2_out,
                r9_2_err,
                str(exc_r9_2.value),
            )

    # R10-P1-5: `payload is None` (trailing cleanup prose) and `payload is not None` (clean stdout)
    # MUST preserve identical bidirectional precedence for structured overrides and multi-error stdout.
    for suffix in ("", "\nfailed to clean up child process\n"):
        # Structured `code: 429` or structured embedded `AGY_ERROR:` JSON overrides generic stderr `retryable:false`.
        for struct_override_out, expect_rate_limit_30s in (
            ('{"status":"ERROR","error":{"code":429}}' + suffix, True),
            (
                '{"status":"ERROR","error":{"code":429,"message":"HTTP 429 Too Many Requests"}}'
                + suffix,
                True,
            ),
            (
                '{"status":"ERROR","error":"AGY_ERROR: {\\"status\\":\\"UNAVAILABLE\\",\\"retryable\\":true}"}'
                + suffix,
                False,
            ),
            (
                '{"status":"ERROR","detail":"HTTP 400 Bad Request"}\n'
                '{"status":"ERROR","error":{"code":429}}' + suffix,
                True,
            ),
        ):
            with pytest.raises(CliRetryableError) as exc_r10_retry:
                provider.parse_outcome(
                    stdout=struct_override_out,
                    stderr='AGY_ERROR: {"status":"ERROR","retryable":false}\n',
                    returncode=1,
                    capture_dir=cap_txt,
                )
            if expect_rate_limit_30s:
                assert (
                    backoff_seconds(
                        1, str(exc_r10_retry.value), CliRetryPolicy(), jitter=1
                    )
                    == 30.0
                ), (struct_override_out, str(exc_r10_retry.value))

        # Terminal structured error payload (400 INVALID_ARGUMENT) overrides transient stderr `UNAVAILABLE`,
        # including multi-error-payload stdout with an earlier plain-text 429 payload, AND trailing
        # `AGY_ERROR: retryable:false` in `after_err_payload` overrides an earlier structured 429 payload.
        for term_parity_out, term_parity_err in (
            (
                '{"status":"ERROR","error":{"code":400,"status":"INVALID_ARGUMENT"}}'
                + suffix,
                'AGY_ERROR: {"status":"UNAVAILABLE"}\n',
            ),
            (
                '{"status":"ERROR","detail":"HTTP 429 Too Many Requests"}\n'
                '{"status":"ERROR","error":{"code":400,"status":"INVALID_ARGUMENT"}}'
                + suffix,
                'AGY_ERROR: {"status":"UNAVAILABLE"}\n',
            ),
            (
                '{"status":"ERROR","detail":"HTTP 429 Too Many Requests"}\n'
                '{"status":"ERROR","detail":"HTTP 503 Service Unavailable"}' + suffix,
                'AGY_ERROR: {"status":"ERROR","retryable":false}\n',
            ),
            (
                '{"status":"ERROR","error":{"code":429}}\n'
                'AGY_ERROR: {"status":"ERROR","retryable":false}' + suffix,
                "",
            ),
            # Earlier transient/429 error payloads must not bleed into `stdout_diag`
            # when superseded by a later generic or warning-only error payload.
            (
                '{"status":"ERROR","error":{"code":429,"status":"RESOURCE_EXHAUSTED"}}\n'
                '{"status":"ERROR","error":"generic failure"}' + suffix,
                "",
            ),
            (
                '{"status":"ERROR","error":"HTTP 503"}\n'
                '{"status":"ERROR","error":"generic failure"}' + suffix,
                "",
            ),
            (
                '{"status":"ERROR","error":{"code":429}}\n'
                '{"status":"ERROR","error":"WARNING: slow"}' + suffix,
                "",
            ),
        ):
            with pytest.raises(CliBackendError) as exc_r10_term:
                provider.parse_outcome(
                    stdout=term_parity_out,
                    stderr=term_parity_err,
                    returncode=1,
                    capture_dir=cap_txt,
                )
            assert not isinstance(exc_r10_term.value, CliRetryableError), (
                term_parity_out,
                term_parity_err,
                str(exc_r10_term.value),
            )

        # Earlier `print_timeout` or `code: 429` error payloads must not bleed into `stdout_diag`
        # to invert `is_print_timeout` or inflate backoff when a later error payload is active.
        for multi_retry_out, multi_retry_err, want_bo in (
            (
                '{"status":"ERROR","error":"print_timeout"}\n'
                '{"status":"ERROR","error":{"code":429}}' + suffix,
                "",
                30.0,
            ),
            (
                '{"status":"ERROR","error":"print_timeout"}\n'
                '{"status":"ERROR","error":"HTTP 503 Service Unavailable"}' + suffix,
                "",
                1.0,
            ),
            (
                '{"status":"ERROR","error":{"code":429}}\n'
                '{"status":"ERROR","error":"generic failure"}' + suffix,
                'AGY_ERROR: {"status":"UNAVAILABLE"}\n',
                1.0,
            ),
        ):
            with pytest.raises(CliRetryableError) as exc_r10_multi:
                provider.parse_outcome(
                    stdout=multi_retry_out,
                    stderr=multi_retry_err,
                    returncode=1,
                    capture_dir=cap_txt,
                )
            assert (
                backoff_seconds(
                    1, str(exc_r10_multi.value), CliRetryPolicy(), jitter=1
                )
                == want_bo
            ), (multi_retry_out, multi_retry_err, str(exc_r10_multi.value))

    # Stream-json parity when trailing same-line prose forces `payload is None`.
    for stream_suffix in ("", " trailing cleanup prose\n"):
        with pytest.raises(CliRetryableError) as exc_r10_stream_retry:
            provider.parse_outcome(
                stdout='{"status":"ERROR","error":"print_timeout"}\n'
                '{"event":"result","result":{"status":"ERROR","error":{"code":429}}}'
                + stream_suffix,
                stderr='AGY_ERROR: {"status":"ERROR","retryable":false}\n',
                returncode=1,
                capture_dir=cap_stream,
            )
        assert (
            backoff_seconds(
                1, str(exc_r10_stream_retry.value), CliRetryPolicy(), jitter=1
            )
            == 30.0
        )
        with pytest.raises(CliBackendError) as exc_r10_stream_term:
            provider.parse_outcome(
                stdout='{"event":"result","result":{"status":"ERROR","error":{"code":400,"status":"INVALID_ARGUMENT"}}}'
                + stream_suffix,
                stderr='AGY_ERROR: {"status":"UNAVAILABLE"}\n',
                returncode=1,
                capture_dir=cap_stream,
            )
        assert not isinstance(exc_r10_stream_term.value, CliRetryableError)

    # ------------------------------------------------------------------
    # Round 12 regressions (R11-P1-7, R11-P1-8, R11-P1-9, R11-P1-11):
    #   - `same_object=True` preserves `retryable:false` on `deadline_exceeded`/`timeout`/
    #     `print_timeout`, and `finished_reason="timeout"` stays retryable (1.0s) under
    #     clean and trailing cleanup prose across JSON & stream-json.
    #   - Canonical Google RPC statuses (`INTERNAL`, `CANCELLED`, `UNKNOWN`, `DATA_LOSS`,
    #     `ABORTED`, `OUT_OF_RANGE`) and guarded structured triggers preserve retryability
    #     without letting bare non-result JSON hijack extraction.
    #   - A trailing dirty `event == "result"` envelope breaks lookup so earlier clean
    #     `event == "result"` envelopes never invert retryability or return stale SUCCESS.
    # ------------------------------------------------------------------
    def _parse_4paths(
        obj: dict[str, object],
        *,
        returncode: int = 1,
        expect_retryable: bool,
        expect_backoff: float | None = None,
    ) -> None:
        raw_j = json.dumps(obj)
        raw_s = json.dumps({"event": "result", "result": obj})
        for mode_label, out_str, cap_dir in (
            ("json-clean", raw_j, cap_txt),
            ("json-dirty", raw_j + "\ncleanup", cap_txt),
            ("stream-clean", raw_s + "\n", cap_stream),
            ("stream-dirty", raw_s + " cleanup", cap_stream),
        ):
            if expect_retryable:
                with pytest.raises(CliRetryableError) as exc_ret:
                    provider.parse_outcome(
                        stdout=out_str,
                        stderr="",
                        returncode=returncode,
                        capture_dir=cap_dir,
                    )
                if expect_backoff is not None:
                    assert (
                        backoff_seconds(
                            1, str(exc_ret.value), CliRetryPolicy(), jitter=1
                        )
                        == expect_backoff
                    ), (mode_label, obj, str(exc_ret.value))
            else:
                with pytest.raises(CliBackendError) as exc_term:
                    provider.parse_outcome(
                        stdout=out_str,
                        stderr="",
                        returncode=returncode,
                        capture_dir=cap_dir,
                    )
                assert not isinstance(exc_term.value, CliRetryableError), (
                    mode_label,
                    obj,
                    str(exc_term.value),
                )

    # R11-P1-11 + R11-P1-7: same_object=True + finished_reason="timeout" 4-path parity
    _parse_4paths(
        {"status": "ERROR", "finished_reason": "deadline_exceeded", "retryable": False},
        expect_retryable=False,
    )
    _parse_4paths(
        {"status": "ERROR", "finished_reason": "timeout", "retryable": False},
        expect_retryable=False,
    )
    _parse_4paths(
        {"status": "ERROR", "finished_reason": "timeout"},
        expect_retryable=True,
        expect_backoff=1.0,
    )
    _parse_4paths(
        {"status": "ERROR", "finished_reason": "deadline_exceeded"},
        expect_retryable=True,
        expect_backoff=1.0,
    )
    _parse_4paths(
        {"status": "ERROR", "finished_reason": "print_timeout", "retryable": False},
        expect_retryable=False,
    )
    _parse_4paths(
        {"status": "ERROR", "finished_reason": "print_timeout", "retryable": True},
        expect_retryable=True,
    )

    # R11-P1-8: Canonical Google RPC error statuses + guarded structured trigger parity
    for rpc_obj, want_retry in (
        ({"status": "INTERNAL", "code": 500, "retryable": True}, True),
        (
            {"status": "INTERNAL", "code": 500, "message": "internal server error"},
            True,
        ),
        ({"status": "INTERNAL", "code": 500, "retryable": False}, False),
        ({"status": "CANCELLED", "retryable": True}, True),
        ({"status": "UNKNOWN", "retryable": True}, True),
        ({"status": "DATA_LOSS", "retryable": True}, True),
        ({"status": "ABORTED", "retryable": True}, True),
        ({"status": "OUT_OF_RANGE", "retryable": True}, True),
        ({"status": "CUSTOM_RPC_ERR", "retryable": True}, True),
    ):
        _parse_4paths(rpc_obj, expect_retryable=want_retry)

    # Guardrail: bare non-result, non-error status (`OK`/`READY`), and response-only JSON
    # objects MUST NOT hijack dirty error extraction.
    for non_result_tail in (
        '{"code":0,"ok":true}',
        '{"reason":"done"}',
        '{"code":500,"ok":false}',
        '{"status":"OK","code":0}',
        '{"status":"OK","retryable":false}',
        '{"status":"OK","reason":"healthcheck"}',
        '{"status":"READY","code":1}',
        '{"response":"hi","retryable":false}',
        '{"response":"hi","reason":"max_tokens"}',
    ):
        with pytest.raises(CliRetryableError) as exc_hijack:
            provider.parse_outcome(
                stdout=f'{{"status":"ERROR","code":429}}\n{non_result_tail}\ncleanup',
                stderr="",
                returncode=1,
                capture_dir=cap_txt,
            )
        assert (
            backoff_seconds(1, str(exc_hijack.value), CliRetryPolicy(), jitter=1)
            == 30.0
        ), (non_result_tail, str(exc_hijack.value))

    # R11-P1-9: Last clean-prefixed genuine `event == "result"` with dirty same-line tail
    # MUST break lookup across both `stream_json=True` and `stream_json=False`.
    for cap_r9 in (cap_stream, cap_txt):
        with pytest.raises(CliBackendError) as exc_r11_9_term:
            provider.parse_outcome(
                stdout=(
                    '{"event":"result","result":{"status":"ERROR","error":{"code":429}}}\n'
                    '{"event":"result","result":{"status":"ERROR","error":{"code":400}}} cleanup'
                ),
                stderr="",
                returncode=1,
                capture_dir=cap_r9,
            )
        assert not isinstance(exc_r11_9_term.value, CliRetryableError), str(
            exc_r11_9_term.value
        )

        with pytest.raises(CliRetryableError) as exc_r11_9_ret:
            provider.parse_outcome(
                stdout=(
                    '{"event":"result","result":{"status":"ERROR","error":{"code":400}}}\n'
                    '{"event":"result","result":{"status":"ERROR","error":{"code":429}}} cleanup'
                ),
                stderr="",
                returncode=1,
                capture_dir=cap_r9,
            )
        assert (
            backoff_seconds(1, str(exc_r11_9_ret.value), CliRetryPolicy(), jitter=1)
            == 30.0
        ), str(exc_r11_9_ret.value)

        with pytest.raises(CliBackendError) as exc_r11_9_stale:
            provider.parse_outcome(
                stdout=(
                    '{"event":"result","result":{"status":"SUCCESS","response":"stale"}}\n'
                    '{"event":"result","result":{"status":"ERROR","error":{"code":400}}} cleanup'
                ),
                stderr="",
                returncode=0,
                capture_dir=cap_r9,
            )
        assert not isinstance(exc_r11_9_stale.value, CliRetryableError)

        ok_r11_9_warn = provider.parse_outcome(
            stdout=(
                '{"event":"result","result":{"status":"SUCCESS","response":"fresh"}}\n'
                '{"event":"result","result":{"error":"WARNING: slow"}} cleanup'
            ),
            stderr="",
            returncode=0,
            capture_dir=cap_r9,
        )
        assert ok_r11_9_warn.text == "fresh"

        # Structured-error `event == "result"` without `status`/`error` keys (clean or dirty)
        # MUST NOT be skipped in favor of earlier clean `429` or stale `SUCCESS`.
        with pytest.raises(CliBackendError) as exc_r11_9_code_only:
            provider.parse_outcome(
                stdout=(
                    '{"event":"result","result":{"status":"ERROR","error":{"code":429}}}\n'
                    '{"event":"result","result":{"code":400,"retryable":false}} cleanup'
                ),
                stderr="",
                returncode=1,
                capture_dir=cap_r9,
            )
        assert not isinstance(exc_r11_9_code_only.value, CliRetryableError)

        for stale_prefix in (
            '{"event":"result","result":{"status":"SUCCESS","response":"stale"}}\n',
            '{"status":"SUCCESS","response":"stale"}\n',
        ):
            for tail_suffix in ("\n", " cleanup"):
                with pytest.raises(CliBackendError) as exc_r11_9_stale_code:
                    provider.parse_outcome(
                        stdout=(
                            stale_prefix
                            + '{"event":"result","result":{"code":400,"message":"bad request"}}'
                            + tail_suffix
                        ),
                        stderr="",
                        returncode=0,
                        capture_dir=cap_r9,
                    )
                assert not isinstance(
                    exc_r11_9_stale_code.value, CliRetryableError
                )


def test_r12_p1_5_statusless_structured_error_rc0_clean_dirty_parity(
    tmp_path: Path,
) -> None:
    """R12-P1-5: statusless structured-error payloads with exit 0 raise across all clean/dirty paths."""
    from co_scientist.llm.cli_backend.base import CliBackendError, CliRetryableError
    from co_scientist.llm.retry import CliRetryPolicy, backoff_seconds

    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.24')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)

    cap_txt = tmp_path / "cap_txt"
    cap_txt.mkdir()
    (cap_txt / "_agy_mode.json").write_text(
        json.dumps({"mode": "text", "stream_json": False}), encoding="utf-8"
    )
    cap_stream = tmp_path / "cap_stream"
    cap_stream.mkdir()
    (cap_stream / "_agy_mode.json").write_text(
        json.dumps({"mode": "text", "stream_json": True}), encoding="utf-8"
    )

    failing_cases: list[tuple[dict[str, Any], bool, float | None]] = [
        ({"response": "", "code": 429, "retryable": True}, True, 30.0),
        ({"response": "", "code": 400, "retryable": False}, False, None),
        ({"response": "", "reason": "quota_exceeded"}, True, 30.0),
        ({"response": "", "code": 429}, True, 30.0),
        ({"response": "", "retryable": False}, False, None),
        ({"response": "", "code": 503, "message": "unavailable"}, True, None),
    ]
    for obj, expect_retryable, expect_backoff in failing_cases:
        raw = json.dumps(obj)
        ev = json.dumps({"event": "result", "result": obj})
        for label, cap, out in (
            ("json-clean", cap_txt, raw),
            ("json-dirty", cap_txt, raw + " cleanup"),
            ("jmode-ev-clean", cap_txt, ev),
            ("jmode-ev-dirty", cap_txt, ev + " cleanup"),
            ("stream-clean", cap_stream, ev),
            ("stream-dirty", cap_stream, ev + " cleanup"),
        ):
            if expect_retryable:
                with pytest.raises(CliRetryableError) as exc_ret:
                    provider.parse_outcome(
                        stdout=out, stderr="", returncode=0, capture_dir=cap
                    )
                if expect_backoff is not None:
                    assert (
                        backoff_seconds(
                            1, str(exc_ret.value), CliRetryPolicy(), jitter=1
                        )
                        == expect_backoff
                    ), (label, obj, str(exc_ret.value))
            else:
                with pytest.raises(CliBackendError) as exc_term:
                    provider.parse_outcome(
                        stdout=out, stderr="", returncode=0, capture_dir=cap
                    )
                assert not isinstance(exc_term.value, CliRetryableError), (
                    label,
                    obj,
                    str(exc_term.value),
                )

    benign_cases: list[tuple[dict[str, Any], str]] = [
        ({"response": "hi", "retryable": False}, "hi"),
        ({"response": "hi", "reason": "max_tokens"}, "hi"),
        ({"response": "", "status": "SUCCESS", "code": 0}, ""),
    ]
    for obj, expected_text in benign_cases:
        raw = json.dumps(obj)
        ev = json.dumps({"event": "result", "result": obj})
        for label, cap, out in (
            ("json-clean", cap_txt, raw),
            ("jmode-ev-clean", cap_txt, ev),
        ):
            outcome = provider.parse_outcome(
                stdout=out, stderr="", returncode=0, capture_dir=cap
            )
            assert outcome.text == expected_text, (label, obj, outcome)


def test_r13_p1_4_and_7_ascii_2xx_codes_and_nested_detail_six_path_parity(
    tmp_path: Path,
) -> None:
    """R13-P1-4 & R13-P1-7: ASCII HTTP 2xx string codes stay OK; nested `detail` triggers across all 6 paths."""
    from co_scientist.llm.cli_backend.base import CliBackendError, CliRetryableError
    from co_scientist.llm.retry import CliRetryPolicy, backoff_seconds

    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.24')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)

    cap_txt = tmp_path / "cap_txt_r13"
    cap_txt.mkdir()
    (cap_txt / "_agy_mode.json").write_text(
        json.dumps({"mode": "text", "stream_json": False}), encoding="utf-8"
    )
    cap_stream = tmp_path / "cap_stream_r13"
    cap_stream.mkdir()
    (cap_stream / "_agy_mode.json").write_text(
        json.dumps({"mode": "text", "stream_json": True}), encoding="utf-8"
    )

    # R13-P1-4: ASCII 0 / 2xx string codes (including leading `+`, zero-padding, whitespace)
    # MUST match integer 2xx (`OK`), while fullwidth digits and non-2xx codes stay rejected.
    for ok_code in (
        200,
        202,
        299,
        "0",
        "00",
        "+0",
        "+00",
        "200",
        "202",
        "203",
        "206",
        "299",
        " 202 ",
        "+200",
        "+299",
        "0202",
        "0" * 5000,
    ):
        raw = json.dumps({"response": "", "code": ok_code})
        outcome = provider.parse_outcome(
            stdout=raw, stderr="", returncode=0, capture_dir=cap_txt
        )
        assert outcome.text == "", (ok_code, outcome)

    for bad_code in (
        "\uff12\uff10\uff10",
        "\uff12\uff10\uff12",
        "+\uff12\uff10\uff10",
        "199",
        "300",
        "400",
        "-0",
        "-200",
        "+",
        "200.0",
        "2" + "0" * 5000,
    ):
        raw = json.dumps({"response": "", "code": bad_code})
        with pytest.raises(CliBackendError) as exc_bad:
            provider.parse_outcome(
                stdout=raw, stderr="", returncode=0, capture_dir=cap_txt
            )
        assert not isinstance(exc_bad.value, CliRetryableError), (
            bad_code,
            str(exc_bad.value),
        )

    # R13-P1-7: Nested `detail` (dict, JSON-encoded string, plain string) MUST raise
    # CliRetryableError (30s) across ALL 6 paths (clean/dirty x json/stream/jmode-ev).
    detail_retry_objs: list[dict[str, Any]] = [
        {
            "response": "",
            "detail": {
                "status": "RESOURCE_EXHAUSTED",
                "code": 429,
                "retryable": True,
            },
        },
        {
            "response": "",
            "detail": json.dumps(
                {"status": "RESOURCE_EXHAUSTED", "code": 429, "retryable": True}
            ),
        },
        {
            "response": "",
            "detail": "RESOURCE_EXHAUSTED: 429 Too Many Requests",
        },
    ]
    for obj in detail_retry_objs:
        raw = json.dumps(obj)
        ev = json.dumps({"event": "result", "result": obj})
        for label, cap, out in (
            ("json-clean", cap_txt, raw),
            ("json-dirty", cap_txt, raw + " cleanup"),
            ("stream-clean", cap_stream, ev),
            ("stream-dirty", cap_stream, ev + " cleanup"),
            ("jmode-ev-clean", cap_txt, ev),
            ("jmode-ev-dirty", cap_txt, ev + " cleanup"),
        ):
            with pytest.raises(CliRetryableError) as exc_det:
                provider.parse_outcome(
                    stdout=out, stderr="", returncode=0, capture_dir=cap
                )
            assert (
                backoff_seconds(1, str(exc_det.value), CliRetryPolicy(), jitter=1)
                == 30.0
            ), (label, obj, str(exc_det.value))

    # Bare stream result with `detail` only (dict, JSON string, plain string) across
    # both stream-json and JSON mode (clean/dirty) and even after a stale SUCCESS event.
    for bare_detail in (
        {"status": "RESOURCE_EXHAUSTED", "code": 429, "retryable": True},
        json.dumps({"status": "RESOURCE_EXHAUSTED", "code": 429, "retryable": True}),
        "RESOURCE_EXHAUSTED: 429 Too Many Requests",
    ):
        bare_ev = json.dumps({"event": "result", "result": {"detail": bare_detail}})
        for label, cap, out in (
            ("stream-clean", cap_stream, bare_ev),
            ("stream-dirty", cap_stream, bare_ev + " cleanup"),
            ("jmode-ev-clean", cap_txt, bare_ev),
            ("jmode-ev-dirty", cap_txt, bare_ev + " cleanup"),
            (
                "stream-after-stale-success",
                cap_stream,
                '{"event":"result","result":{"status":"SUCCESS","response":"stale"}}\n'
                + bare_ev,
            ),
        ):
            with pytest.raises(CliRetryableError) as exc_bare:
                provider.parse_outcome(
                    stdout=out, stderr="", returncode=0, capture_dir=cap
                )
            assert (
                backoff_seconds(1, str(exc_bare.value), CliRetryPolicy(), jitter=1)
                == 30.0
            ), (label, bare_detail, str(exc_bare.value))

    # Terminal `detail` payloads (explicit `retryable:false` / 400 INVALID_ARGUMENT)
    # MUST raise non-retryable CliBackendError across clean/dirty paths.
    for term_detail in (
        {"status": "RESOURCE_EXHAUSTED", "code": 429, "retryable": False},
        json.dumps({"status": "INVALID_ARGUMENT", "code": 400, "retryable": False}),
        "INVALID_ARGUMENT: 400 Bad Request",
    ):
        raw_t = json.dumps({"response": "", "detail": term_detail})
        for suffix in ("", " cleanup"):
            with pytest.raises(CliBackendError) as exc_term_d:
                provider.parse_outcome(
                    stdout=raw_t + suffix,
                    stderr="",
                    returncode=0,
                    capture_dir=cap_txt,
                )
            assert not isinstance(exc_term_d.value, CliRetryableError), (
                term_detail,
                suffix,
                str(exc_term_d.value),
            )

    # Warning-only `detail` and benign metadata `detail` MUST remain non-triggering (`OK` on rc=0).
    for benign_detail in (
        {"severity": "WARNING", "status": "RESOURCE_EXHAUSTED", "code": 429, "retryable": True},
        {"level": "warn", "message": "rate limit approaching"},
        "WARNING: RESOURCE_EXHAUSTED 429 Too Many Requests",
        json.dumps({"severity": "WARNING", "code": 429}),
        'AGY_ERROR: {"severity":"WARNING","status":"RESOURCE_EXHAUSTED"}',
        {"model": "gemini", "latency_ms": 120},
        json.dumps({"model": "gemini", "latency_ms": 120}),
        {"status": "OK", "code": "202"},
        "completed in 120ms",
    ):
        raw_b = json.dumps({"response": "", "detail": benign_detail})
        ev_b = json.dumps({"event": "result", "result": {"response": "", "detail": benign_detail}})
        for label, out in (("json-clean", raw_b), ("jmode-ev-clean", ev_b)):
            res_b = provider.parse_outcome(
                stdout=out, stderr="", returncode=0, capture_dir=cap_txt
            )
            assert res_b.text == "", (label, benign_detail, res_b)

    # Non-error log `detail`/`error` on an actual FAILED payload MUST NOT turn a terminal failure into a 30s retry.
    for log_payload in (
        {"status": "FAILED", "detail": {"severity": "WARNING", "status": "RESOURCE_EXHAUSTED", "code": 429, "retryable": True}},
        {"status": "FAILED", "detail": {"level": "info", "status": "RESOURCE_EXHAUSTED", "code": 429, "retryable": True}},
        {"status": "FAILED", "detail": json.dumps({"severity": "WARNING", "status": "RESOURCE_EXHAUSTED", "code": 429, "retryable": True})},
        {"status": "FAILED", "detail": 'AGY_ERROR: {"level":"info","status":"RESOURCE_EXHAUSTED","code":429,"retryable":true}'},
        {"status": "FAILED", "detail": 'AGY_ERROR: {"severity":"WARNING","status":"RESOURCE_EXHAUSTED","code":429}\nsomething failed'},
        {"status": "FAILED", "detail": 'upstream log: {"level":"info","status":"RESOURCE_EXHAUSTED","code":429,"retryable":true}'},
        {"status": "FAILED", "detail": [{"level": "info", "status": "RESOURCE_EXHAUSTED", "code": 429, "retryable": True}]},
        {"status": "FAILED", "error": {"level": "info", "status": "RESOURCE_EXHAUSTED", "code": 429, "retryable": True}},
        {"status": "FAILED", "error": {"status": "FAILED", "detail": {"level": "info", "status": "RESOURCE_EXHAUSTED", "code": 429, "retryable": True}}},
    ):
        with pytest.raises(CliBackendError) as exc_fail_log:
            provider.parse_outcome(
                stdout=json.dumps(log_payload),
                stderr="",
                returncode=1,
                capture_dir=cap_txt,
            )
        assert not isinstance(exc_fail_log.value, CliRetryableError), (
            log_payload,
            str(exc_fail_log.value),
        )

    # Nested non-error log inside FAILED detail dict, prefixed JSON with retryable=false,
    # non-integer float code (200.5), zero-padded 429 ("0429"), and list-valued `detail`.
    with pytest.raises(CliBackendError) as exc_nested_info:
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "response": "",
                    "detail": {
                        "status": "FAILED",
                        "detail": {
                            "level": "info",
                            "status": "RESOURCE_EXHAUSTED",
                            "code": 429,
                            "retryable": True,
                        },
                    },
                }
            ),
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_nested_info.value, CliRetryableError), str(
        exc_nested_info.value
    )

    with pytest.raises(CliBackendError) as exc_float_200_5:
        provider.parse_outcome(
            stdout=json.dumps({"response": "", "code": 200.5}),
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_float_200_5.value, CliRetryableError), str(
        exc_float_200_5.value
    )

    with pytest.raises(CliRetryableError) as exc_0429:
        provider.parse_outcome(
            stdout=json.dumps({"response": "", "code": "0429"}),
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert (
        backoff_seconds(1, str(exc_0429.value), CliRetryPolicy(), jitter=1) == 30.0
    ), str(exc_0429.value)

    for obj_list_ret in (
        {"response": "", "detail": [{"status": "RESOURCE_EXHAUSTED", "code": 429, "retryable": True}]},
        {"response": "", "detail": 'upstream error: {"status":"RESOURCE_EXHAUSTED","code":429,"retryable":true}'},
    ):
        raw_lr = json.dumps(obj_list_ret)
        ev_lr = json.dumps({"event": "result", "result": obj_list_ret})
        for label, cap, out in (
            ("json-clean", cap_txt, raw_lr),
            ("json-dirty", cap_txt, raw_lr + " cleanup"),
            ("stream-clean", cap_stream, ev_lr),
            ("stream-dirty", cap_stream, ev_lr + " cleanup"),
            ("jmode-ev-clean", cap_txt, ev_lr),
            ("jmode-ev-dirty", cap_txt, ev_lr + " cleanup"),
        ):
            with pytest.raises(CliRetryableError) as exc_lr:
                provider.parse_outcome(
                    stdout=out, stderr="", returncode=0, capture_dir=cap
                )
            assert (
                backoff_seconds(1, str(exc_lr.value), CliRetryPolicy(), jitter=1)
                == 30.0
            ), (label, obj_list_ret, str(exc_lr.value))

    for obj_list_term in (
        {"response": "", "detail": [{"status": "INVALID_ARGUMENT", "code": 400, "retryable": False}]},
        {"response": "", "detail": 'upstream error: {"status":"RESOURCE_EXHAUSTED","code":429,"retryable":false}'},
    ):
        raw_lt = json.dumps(obj_list_term)
        for suffix in ("", " cleanup"):
            with pytest.raises(CliBackendError) as exc_lt:
                provider.parse_outcome(
                    stdout=raw_lt + suffix,
                    stderr="",
                    returncode=0,
                    capture_dir=cap_txt,
                )
            assert not isinstance(exc_lt.value, CliRetryableError), (
                obj_list_term,
                suffix,
                str(exc_lt.value),
            )

    for benign_extra in (
        [{"model": "gemini", "latency_ms": 10}],
        'upstream log: {"level":"info","status":"RESOURCE_EXHAUSTED","code":429,"retryable":true}',
    ):
        res_be = provider.parse_outcome(
            stdout=json.dumps({"response": "", "detail": benign_extra}),
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
        assert res_be.text == "", (benign_extra, res_be)


def test_r14_p1_agy_retryable_http_prefix_list_json_cap_depth_and_array_debris(
    tmp_path: Path,
) -> None:
    """Round 15 regressions for `R14-P1-1..5,16,17` in `agy.py`."""
    from co_scientist.llm.retry import (
        CliBackendError,
        CliRetryableError,
        CliRetryPolicy,
        backoff_seconds,
    )

    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.25')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)

    cap_txt = tmp_path / "r14_txt"
    cap_txt.mkdir()
    (cap_txt / "_agy_mode.json").write_text(
        json.dumps({"mode": "text"}), encoding="utf-8"
    )

    # R14-P1-1: Informational/warning sub-detail must NOT discard explicit `retryable` boolean.
    for stdout_1, stderr_1 in (
        (
            json.dumps(
                {
                    "status": "ERROR",
                    "detail": {
                        "retryable": True,
                        "detail": {"level": "info", "message": "backoff scheduled"},
                    },
                }
            ),
            "",
        ),
        (
            "",
            'AGY_ERROR: {"retryable": true, "detail": {"level": "info", "message": "backoff"}}',
        ),
        (
            json.dumps(
                {
                    "status": "ERROR",
                    "detail": {
                        "retryable": True,
                        "error": {"status": "WARNING", "message": "retrying"},
                    },
                }
            ),
            "",
        ),
    ):
        with pytest.raises(CliRetryableError):
            provider.parse_outcome(
                stdout=stdout_1, stderr=stderr_1, returncode=1, capture_dir=cap_txt
            )

    for stdout_1f, stderr_1f in (
        (
            json.dumps(
                {
                    "status": "ERROR",
                    "detail": {
                        "retryable": False,
                        "detail": {"level": "info", "message": "backoff scheduled"},
                    },
                }
            ),
            'AGY_ERROR: {"code": 429, "status": "RESOURCE_EXHAUSTED"}',
        ),
        (
            json.dumps(
                {
                    "status": "ERROR",
                    "detail": {
                        "retryable": False,
                        "error": [{"level": "info", "message": "telemetry"}],
                    },
                }
            ),
            'AGY_ERROR: {"code": 429, "status": "RESOURCE_EXHAUSTED"}',
        ),
    ):
        with pytest.raises(CliBackendError) as exc_1f:
            provider.parse_outcome(
                stdout=stdout_1f, stderr=stderr_1f, returncode=1, capture_dir=cap_txt
            )
        assert not isinstance(exc_1f.value, CliRetryableError), (
            stdout_1f,
            str(exc_1f.value),
        )

    # R14-P1-2: Prefixed HTTP 401/403/400 with embedded JSON body preserves outer terminal HTTP status;
    # benign `code: 0` does not qualify as a structured error.
    for payload_2, stderr_2 in (
        (
            {
                "status": "ERROR",
                "error": 'HTTP 401 Unauthorized: {"error": "invalid_token", "error_description": "Token expired"}',
            },
            'AGY_ERROR: {"code": 429, "status": "RESOURCE_EXHAUSTED"}',
        ),
        (
            {
                "status": "ERROR",
                "error": 'HTTP 403 Forbidden: {"status":"ERROR","message":"access denied"}',
            },
            'AGY_ERROR: {"code": 503, "status": "UNAVAILABLE"}',
        ),
        (
            {
                "status": "ERROR",
                "error": 'HTTP 400 Bad Request: {"error":"invalid schema field"}',
            },
            'AGY_ERROR: {"code": 429, "status": "RESOURCE_EXHAUSTED"}',
        ),
        (
            {
                "status": "ERROR",
                "error": 'HTTP 401 Unauthorized: {"error":"token quota reset required, rate limit check skipped"}',
            },
            "",
        ),
        (
            {
                "status": "ERROR",
                "detail": 'HTTP 401 Unauthorized: {"code": 0, "msg": "rate limit"}',
            },
            "",
        ),
        (
            {
                "status": "ERROR",
                "detail": 'HTTP 401 Unauthorized: {"code": 0, "message": "rate limit"}',
            },
            "",
        ),
        (
            {
                "status": "ERROR",
                "error": 'Rate limit check failed: {"code": 401, "status": "UNAUTHENTICATED"}',
            },
            "",
        ),
        (
            {
                "status": "ERROR",
                "error": 'HTTP 429 Too Many Requests: {"retryable": false, "status": "RESOURCE_EXHAUSTED"}',
            },
            "",
        ),
    ):
        with pytest.raises(CliBackendError) as exc_2:
            provider.parse_outcome(
                stdout=json.dumps(payload_2),
                stderr=stderr_2,
                returncode=1,
                capture_dir=cap_txt,
            )
        assert not isinstance(exc_2.value, CliRetryableError), (
            payload_2,
            stderr_2,
            str(exc_2.value),
        )

    with pytest.raises(CliRetryableError) as exc_2_ok:
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "ERROR",
                    "error": 'Backend request failed: {"code": 429, "status": "RESOURCE_EXHAUSTED"}',
                }
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert (
        backoff_seconds(1, str(exc_2_ok.value), CliRetryPolicy(), jitter=1) == 30.0
    ), str(exc_2_ok.value)

    # R14-P1-3: Log-only `list` in `error` preserves SUCCESS answers and `detail.error` parity.
    ok_3a = provider.parse_outcome(
        stdout='{"status":"SUCCESS","response":"done"}\n{"error":[{"level":"info","message":"telemetry flushed"}]}',
        stderr="",
        returncode=0,
        capture_dir=cap_txt,
    )
    assert ok_3a.text == "done"

    for ok_3_payload in (
        {
            "response": "",
            "detail": {
                "message": "session completed",
                "error": [{"level": "info", "message": "telemetry"}],
            },
        },
        {
            "response": "",
            "detail": {"error": [[{"level": "info", "message": "nested"}]]},
        },
    ):
        ok_3b = provider.parse_outcome(
            stdout=json.dumps(ok_3_payload),
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
        assert ok_3b.text == "", (ok_3_payload, ok_3b)

    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "response": "",
                    "detail": {
                        "message": "session completed",
                        "error": [{"code": 429, "retryable": True}],
                    },
                }
            ),
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )

    # R14-P1-4: JSON-encoded `error`/`detail` recursively strips nested non-error logs.
    d4 = {"code": 429, "detail": {"level": "debug", "message": "print_timeout"}}
    with pytest.raises(CliRetryableError) as exc_4a:
        provider.parse_outcome(
            stdout=json.dumps({"status": "ERROR", "detail": json.dumps(d4)}),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert (
        backoff_seconds(1, str(exc_4a.value), CliRetryPolicy(), jitter=1) == 30.0
    ), str(exc_4a.value)

    with pytest.raises(CliRetryableError) as exc_4_arr:
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "ERROR",
                    "error": json.dumps(
                        [
                            {"level": "info", "message": "print_timeout"},
                            {"code": 429},
                        ]
                    ),
                }
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert (
        backoff_seconds(1, str(exc_4_arr.value), CliRetryPolicy(), jitter=1) == 30.0
    ), str(exc_4_arr.value)

    inner4 = {
        "status": "FAILED",
        "detail": {
            "level": "info",
            "status": "RESOURCE_EXHAUSTED",
            "code": 429,
            "retryable": True,
        },
    }
    for field4 in ("error", "detail"):
        with pytest.raises(CliBackendError) as exc_4b:
            provider.parse_outcome(
                stdout=json.dumps({"status": "FAILED", field4: json.dumps(inner4)}),
                stderr="",
                returncode=1,
                capture_dir=cap_txt,
            )
        assert not isinstance(exc_4b.value, CliRetryableError), (
            field4,
            str(exc_4b.value),
        )

    # R14-P1-5: No `[:32]` truncation — the 33rd diagnostic entry is preserved and classified.
    err5 = [{"level": "info", "message": "retrying"}] * 32 + [
        {"code": 429, "retryable": True}
    ]
    for stdout_5, rc_5 in (
        (json.dumps({"status": "ERROR", "error": err5}), 1),
        (json.dumps({"response": "", "detail": err5}), 0),
        (json.dumps({"response": "", "detail": json.dumps(err5)}), 0),
    ):
        with pytest.raises(CliRetryableError) as exc_5:
            provider.parse_outcome(
                stdout=stdout_5, stderr="", returncode=rc_5, capture_dir=cap_txt
            )
        assert (
            backoff_seconds(1, str(exc_5.value), CliRetryPolicy(), jitter=1) == 30.0
        ), (rc_5, str(exc_5.value))

    # R14-P1-16: Deep error nesting (`depth > 4` and `depth > _MAX_DIAG_DEPTH`) fails closed.
    deep5 = {
        "detail": {
            "detail": {
                "detail": {
                    "detail": {"detail": {"code": 429, "retryable": True}}
                }
            }
        }
    }
    deep20: dict[str, Any] = {"code": 429, "retryable": True}
    for _ in range(20):
        deep20 = {"detail": deep20}
    for stdout_16, rc_16 in (
        (json.dumps({"status": "ERROR", "error": deep5}), 1),
        (json.dumps({"status": "SUCCESS", "response": "done", "error": deep5}), 0),
        (json.dumps({"status": "SUCCESS", "response": "done", "error": deep20}), 0),
    ):
        with pytest.raises(CliRetryableError) as exc_16:
            provider.parse_outcome(
                stdout=stdout_16, stderr="", returncode=rc_16, capture_dir=cap_txt
            )
        assert (
            backoff_seconds(1, str(exc_16.value), CliRetryPolicy(), jitter=1) == 30.0
        ), (rc_16, str(exc_16.value))

    # R14-P1-17: JSON-encoded info/warning arrays leave zero `'[]'` debris on SUCCESS payloads.
    for stdout_17 in (
        json.dumps(
            {
                "status": "SUCCESS",
                "response": "done",
                "error": '[{"level":"info","message":"hi"}]',
            }
        ),
        '{"status":"SUCCESS","response":"done"}\n{"error": "[{\\"level\\":\\"info\\",\\"message\\":\\"hi\\"}]"}',
        json.dumps(
            {
                "status": "SUCCESS",
                "response": "done",
                "error": '["WARNING: slow connection"]',
            }
        ),
    ):
        ok_17 = provider.parse_outcome(
            stdout=stdout_17, stderr="", returncode=0, capture_dir=cap_txt
        )
        assert ok_17.text == "done", (stdout_17, ok_17)

    # Hardening regressions:
    # (a) Outer HTTP 401 overrides unqualified embedded `retryable: true`; outer HTTP 503 yields to embedded `invalid_api_key`.
    for payload_2x, stderr_2x in (
        (
            {
                "status": "ERROR",
                "error": 'HTTP 401 Unauthorized: {"retryable": true, "message": "oops"}',
            },
            "",
        ),
        (
            {
                "status": "ERROR",
                "error": 'HTTP 503 Service Unavailable: {"error": "invalid_api_key"}',
            },
            "",
        ),
    ):
        with pytest.raises(CliBackendError) as exc_2x:
            provider.parse_outcome(
                stdout=json.dumps(payload_2x),
                stderr=stderr_2x,
                returncode=1,
                capture_dir=cap_txt,
            )
        assert not isinstance(exc_2x.value, CliRetryableError), (
            payload_2x,
            str(exc_2x.value),
        )

    # (b) Trailing log-only dict with nested list / empty-str list in `detail`/`error` preserves SUCCESS `'done'`.
    for stdout_3x in (
        '{"status":"SUCCESS","response":"done"}\n{"error":{"detail":["", {"level":"info","message":"telemetry"}]}}',
        '{"status":"SUCCESS","response":"done"}\n{"error":{"detail":[[{"level":"info","message":"telemetry"}]]}}',
        '{"status":"SUCCESS","response":"done"}\n{"error":{"detail":[""]}}',
    ):
        ok_3x = provider.parse_outcome(
            stdout=stdout_3x, stderr="", returncode=0, capture_dir=cap_txt
        )
        assert ok_3x.text == "done", (stdout_3x, ok_3x)

    # (c) `AGY_ERROR:` blocks (stderr/stdout) and `event == "error"` JSON dicts strip nested JSON-encoded non-error logs.
    agy_err_429_pt = "AGY_ERROR: " + json.dumps(
        {
            "status": "ERROR",
            "detail": json.dumps(
                {"code": 429, "detail": {"level": "debug", "message": "print_timeout"}}
            ),
        }
    )
    for stdout_4x, stderr_4x in (
        ("", agy_err_429_pt),
        (agy_err_429_pt, ""),
        (
            json.dumps(
                {
                    "event": "error",
                    "detail": json.dumps(
                        {
                            "code": 429,
                            "detail": {"level": "debug", "message": "print_timeout"},
                        }
                    ),
                }
            ),
            "",
        ),
    ):
        with pytest.raises(CliRetryableError) as exc_4x:
            provider.parse_outcome(
                stdout=stdout_4x, stderr=stderr_4x, returncode=1, capture_dir=cap_txt
            )
        assert (
            backoff_seconds(1, str(exc_4x.value), CliRetryPolicy(), jitter=1) == 30.0
        ), (stdout_4x, stderr_4x, str(exc_4x.value))

    agy_err_failed_info429 = "AGY_ERROR: " + json.dumps({"status": "FAILED", "detail": json.dumps(inner4)})
    with pytest.raises(CliBackendError) as exc_4xf:
        provider.parse_outcome(
            stdout="",
            stderr=agy_err_failed_info429,
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_4xf.value, CliRetryableError), str(exc_4xf.value)

    # (d) >32 malformed `{broken` / `[tag]` tokens before embedded JSON do not truncate scanning.
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=json.dumps(
                {"status": "ERROR", "error": "{broken " * 40 + '{"retryable":true}'}
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliRetryableError) as exc_5x:
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "ERROR",
                    "detail": "{broken " * 40
                    + '{"code":429} {"level":"debug","message":"print_timeout"}',
                }
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert (
        backoff_seconds(1, str(exc_5x.value), CliRetryPolicy(), jitter=1) == 30.0
    ), str(exc_5x.value)

    # (e) Deep nesting (depth 20 and depth > `_MAX_DIAG_DEPTH`) fails closed for `detail` and preserves `retryable`.
    deep20_r_true: dict[str, Any] = {"retryable": True}
    deep20_r_false: dict[str, Any] = {"retryable": False, "message": "fatal"}
    deep70_msg: dict[str, Any] = {"message": "fatal"}
    for _ in range(20):
        deep20_r_true = {"detail": deep20_r_true}
        deep20_r_false = {"detail": deep20_r_false}
    for _ in range(70):
        deep70_msg = {"detail": deep70_msg}
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=json.dumps({"response": "", "detail": deep20}),
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=json.dumps(
                {"status": "SUCCESS", "response": "done", "error": deep20_r_true}
            ),
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliBackendError) as exc_16f:
        provider.parse_outcome(
            stdout=json.dumps({"status": "ERROR", "error": deep20_r_false}),
            stderr='AGY_ERROR: {"code": 429, "status": "RESOURCE_EXHAUSTED"}',
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_16f.value, CliRetryableError), str(exc_16f.value)
    with pytest.raises(CliBackendError) as exc_70:
        provider.parse_outcome(
            stdout=json.dumps({"response": "", "detail": deep70_msg}),
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_70.value, CliRetryableError), str(exc_70.value)


def test_r15_p1_agy_error_arrays_plain_sanitization_non_error_logs_details_and_null_detail(
    tmp_path: Path,
) -> None:
    """R15-P1-8,9,10,11,14: JSON error array parity, plain/array AGY_ERROR sanitization, non-error log exit-0 SUCCESS, gRPC details/embedded msg sanitization, and san=None drop."""
    from co_scientist.llm.retry import (
        CliBackendError,
        CliRetryableError,
        CliRetryPolicy,
        backoff_seconds,
    )

    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.25')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)
    cap_txt = tmp_path / "cap_r15_txt"
    cap_txt.mkdir()
    (cap_txt / "_agy_mode.json").write_text('{"mode":"text"}', encoding="utf-8")
    cap_stream = tmp_path / "cap_r15_stream"
    cap_stream.mkdir()
    (cap_stream / "_agy_mode.json").write_text(
        '{"mode":"text","stream_json":true}', encoding="utf-8"
    )

    # R15-P1-8: JSON-encoded error array string matches native list classification.
    items_retry = ["HTTP 401 Unauthorized", {"code": 429, "retryable": True}]
    for err_val in (items_retry, json.dumps(items_retry)):
        with pytest.raises(CliRetryableError) as exc_8:
            provider.parse_outcome(
                stdout=json.dumps({"status": "ERROR", "error": err_val}),
                stderr="",
                returncode=1,
                capture_dir=cap_txt,
            )
        assert (
            backoff_seconds(1, str(exc_8.value), CliRetryPolicy(), jitter=1) == 30.0
        ), (err_val, str(exc_8.value))

    for items_term in (
        [{"code": 429, "retryable": True}, "HTTP 401 Unauthorized"],
        [{"code": 429, "retryable": False}, "HTTP 503 Service Unavailable"],
    ):
        for err_val in (items_term, json.dumps(items_term)):
            with pytest.raises(CliBackendError) as exc_8t:
                provider.parse_outcome(
                    stdout=json.dumps({"status": "ERROR", "error": err_val}),
                    stderr="",
                    returncode=1,
                    capture_dir=cap_txt,
                )
            assert not isinstance(exc_8t.value, CliRetryableError), (
                err_val,
                str(exc_8t.value),
            )

    with pytest.raises(CliRetryableError) as exc_8b:
        provider.parse_outcome(
            stdout=json.dumps(
                {"status": "ERROR", "error": "[worker-1] HTTP 429 Too Many Requests"}
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert (
        backoff_seconds(1, str(exc_8b.value), CliRetryPolicy(), jitter=1) == 30.0
    ), str(exc_8b.value)

    # R15-P1-9: Plain and array `AGY_ERROR:` lines normalize & sanitize like result `"error"`.
    for raw_term in (
        'AGY_ERROR: HTTP 429 Too Many Requests: {"retryable": false}',
        'AGY_ERROR: HTTP 401 Unauthorized: {"message": "upstream returned HTTP 503 Service Unavailable"}',
        'AGY_ERROR: {"reason": "print_timeout", "message": "truncated',
    ):
        for out_9t, err_9t, rc_9t in (
            ("", raw_term, 1),
            (raw_term, "", 1),
            ('{"status": "SUCCESS", "response": "done"}', raw_term, 0),
        ):
            with pytest.raises(CliBackendError) as exc_9t:
                provider.parse_outcome(
                    stdout=out_9t, stderr=err_9t, returncode=rc_9t, capture_dir=cap_txt
                )
            assert not isinstance(exc_9t.value, CliRetryableError), (
                raw_term,
                rc_9t,
                str(exc_9t.value),
            )

    for raw_retry in (
        'AGY_ERROR: HTTP 429 Too Many Requests {"level": "debug", "message": "print_timeout"}',
        'AGY_ERROR: [{"level": "debug", "message": "print_timeout"}, {"code": 429, "message": "rate limit"}]',
    ):
        for out_9r, err_9r, rc_9r in (
            ("", raw_retry, 1),
            (raw_retry, "", 1),
            ('{"status": "SUCCESS", "response": "done"}', raw_retry, 0),
        ):
            with pytest.raises(CliRetryableError) as exc_9r:
                provider.parse_outcome(
                    stdout=out_9r, stderr=err_9r, returncode=rc_9r, capture_dir=cap_txt
                )
            assert "print_timeout" not in str(exc_9r.value).lower(), (
                raw_retry,
                str(exc_9r.value),
            )
            assert (
                backoff_seconds(1, str(exc_9r.value), CliRetryPolicy(), jitter=1)
                == 30.0
            ), (raw_retry, str(exc_9r.value))

    # R15-P1-10: Non-error log dicts and JSON warning arrays (wrapped or bare) in `AGY_ERROR:` preserve exit-0 SUCCESS.
    ok_payload = '{"status": "SUCCESS", "response": "done"}'
    for benign_agy_err in (
        'AGY_ERROR: {"error": "[{\\"level\\": \\"warning\\", \\"message\\": \\"telemetry\\"}]"}',
        'AGY_ERROR: {"level": "info", "message": "boot"}',
        'AGY_ERROR: {"level": "debug", "message": "print_timeout"}',
        'AGY_ERROR: [{"level": "warning", "message": "telemetry"}]',
        'AGY_ERROR: [{"level": "debug", "message": "print_timeout"}]',
    ):
        for out_10, err_10 in (
            (ok_payload, benign_agy_err),
            (f"{benign_agy_err}\n{ok_payload}\n", ""),
            (f"{ok_payload}\n{benign_agy_err}\n", ""),
        ):
            outcome_10 = provider.parse_outcome(
                stdout=out_10, stderr=err_10, returncode=0, capture_dir=cap_txt
            )
            assert outcome_10.text == "done", (benign_agy_err, outcome_10)

    # R15-P1-11: Plural gRPC `"details"` and embedded debug JSON in `"message"`/`"msg"` never poison 429 into print_timeout.
    grpc_details_err = {
        "code": 429,
        "message": "Too many requests",
        "details": [{"level": "debug", "message": "print_timeout"}],
    }
    msg_emb_err = {
        "code": 429,
        "message": 'Too many requests {"level": "debug", "message": "print_timeout"}',
    }
    short_msg_emb_err = {
        "code": 429,
        "msg": 'Too many requests {"level": "debug", "message": "print_timeout"}',
    }
    for out_11, err_11, cap_11 in (
        (json.dumps({"status": "ERROR", "error": grpc_details_err}), "", cap_txt),
        (
            json.dumps({"status": "ERROR", "error": json.dumps(grpc_details_err)}),
            "",
            cap_txt,
        ),
        (
            json.dumps({"status": "ERROR", **grpc_details_err}),
            "",
            cap_txt,
        ),
        ("", f"AGY_ERROR: {json.dumps(grpc_details_err)}", cap_txt),
        (json.dumps({"event": "error", **grpc_details_err}) + "\n", "", cap_stream),
        (
            json.dumps({"status": "ERROR", "error": json.dumps(msg_emb_err)}),
            "",
            cap_txt,
        ),
        (
            json.dumps({"status": "ERROR", "error": json.dumps(short_msg_emb_err)}),
            "",
            cap_txt,
        ),
        (
            json.dumps({"status": "ERROR", **msg_emb_err}),
            "",
            cap_txt,
        ),
        ("", f"AGY_ERROR: {json.dumps(msg_emb_err)}", cap_txt),
        ("", f"AGY_ERROR: {json.dumps(short_msg_emb_err)}", cap_txt),
        (json.dumps({"event": "error", **msg_emb_err}) + "\n", "", cap_stream),
        (json.dumps({"event": "error", **short_msg_emb_err}) + "\n", "", cap_stream),
    ):
        with pytest.raises(CliRetryableError) as exc_11:
            provider.parse_outcome(
                stdout=out_11, stderr=err_11, returncode=1, capture_dir=cap_11
            )
        assert "print_timeout" not in str(exc_11.value).lower(), (
            out_11,
            err_11,
            str(exc_11.value),
        )
        assert (
            backoff_seconds(1, str(exc_11.value), CliRetryPolicy(), jitter=1) == 30.0
        ), (out_11, err_11, str(exc_11.value))

    # R15-P1-14: `_sanitize_agy_error_raw` and `_sanitize_error_event_raw` return "" (never unsanitized raw) when san is None.
    for out_14, err_14, cap_14 in (
        (
            "",
            'AGY_ERROR: {"error": [{"level": "debug", "message": "print_timeout"}], "detail": [null]}\n'
            'AGY_ERROR: {"code": 429, "message": "rate limit"}',
            cap_txt,
        ),
        (
            "",
            'AGY_ERROR: {"error": [{"level": "debug", "message": "print_timeout"}], "detail": [{"detail": [null]}]}\n'
            'AGY_ERROR: {"code": 429, "message": "rate limit"}',
            cap_txt,
        ),
        (
            '{"event": "error", "error": [{"level": "debug", "message": "print_timeout"}], "detail": [null]}\n'
            '{"event": "error", "code": 429, "message": "rate limit"}\n',
            "",
            cap_stream,
        ),
    ):
        with pytest.raises(CliRetryableError) as exc_14:
            provider.parse_outcome(
                stdout=out_14, stderr=err_14, returncode=1, capture_dir=cap_14
            )
        assert "print_timeout" not in str(exc_14.value).lower(), str(exc_14.value)
        assert (
            backoff_seconds(1, str(exc_14.value), CliRetryPolicy(), jitter=1) == 30.0
        ), str(exc_14.value)

    # Hardening regressions: top-level `msg`/`details` result payloads, multi-line `AGY_ERROR: [...]`,
    # nested `[null]` non-error lists, message-only debug dicts on exit-0, bare stderr JSON dicts,
    # and unclosed truncated non-error log fragments.
    for benign_hard in (
        'AGY_ERROR: [\n  {"level": "warning", "message": "telemetry"}\n]',
        'AGY_ERROR: {"error": [[{"level": "debug", "message": "print_timeout"}], [null]]}',
        'AGY_ERROR: {"message": "{\\"level\\": \\"debug\\", \\"message\\": \\"print_timeout\\"}"}',
    ):
        out_h = provider.parse_outcome(
            stdout=ok_payload, stderr=benign_hard, returncode=0, capture_dir=cap_txt
        )
        assert out_h.text == "done", (benign_hard, out_h)

    for out_h1, err_h1, cap_h1 in (
        (
            'AGY_ERROR: [\n  {"level": "debug", "message": "print_timeout"},\n  {"code": 429, "message": "rate limit"}\n]',
            "",
            cap_txt,
        ),
        (
            json.dumps(
                {
                    "status": "ERROR",
                    "msg": 'HTTP 429 Too Many Requests {"level": "debug", "message": "print_timeout"}',
                }
            ),
            "",
            cap_txt,
        ),
        (
            json.dumps(
                {
                    "status": "ERROR",
                    "details": [{"code": 429, "message": "rate limit"}],
                }
            ),
            "",
            cap_txt,
        ),
        ("", json.dumps({"event": "error", **grpc_details_err}), cap_txt),
        ("", json.dumps(grpc_details_err), cap_txt),
        (
            "",
            '{"error": [{"level": "debug", "message": "print_timeout"}], "detail": [null]}\n'
            'AGY_ERROR: {"code": 429, "message": "rate limit"}',
            cap_txt,
        ),
        (
            "",
            'AGY_ERROR: {"level": "debug", "message": "print_timeout"\n'
            'AGY_ERROR: {"code": 429, "message": "rate limit"}',
            cap_txt,
        ),
    ):
        with pytest.raises(CliRetryableError) as exc_h1:
            provider.parse_outcome(
                stdout=out_h1, stderr=err_h1, returncode=1, capture_dir=cap_h1
            )
        assert "print_timeout" not in str(exc_h1.value).lower(), (
            out_h1,
            err_h1,
            str(exc_h1.value),
        )
        assert (
            backoff_seconds(1, str(exc_h1.value), CliRetryPolicy(), jitter=1) == 30.0
        ), (out_h1, err_h1, str(exc_h1.value))

    # Outer terminal 401 must not be overridden by a 429 inside `details`; real message errors on exit-0 still fail.
    with pytest.raises(CliBackendError) as exc_h2:
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "ERROR",
                    "code": 401,
                    "details": [{"code": 429, "message": "rate limit"}],
                }
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_h2.value, CliRetryableError)
    with pytest.raises(CliBackendError):
        provider.parse_outcome(
            stdout=ok_payload,
            stderr='AGY_ERROR: {"message": "real failure"}',
            returncode=0,
            capture_dir=cap_txt,
        )


def test_r17_agy_consolidated_sanitizer_and_r16_p1_regressions(tmp_path: Path) -> None:
    """Round 17 regressions (`R16-A1`..`R16-A14`) plus unified sanitizer/actionability invariants."""
    from co_scientist.llm.cli_backend import agy as agy_mod
    from co_scientist.llm.retry import (
        CliBackendError,
        CliRetryableError,
        CliRetryPolicy,
        backoff_seconds,
    )

    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(_make_fake_agy(tmp_path, "import sys\nprint('1.5.24')\n"))
    provider = AgyCliProvider(
        cfg, db=None, budget=TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    )
    cap_txt = tmp_path / "cap_txt"
    cap_txt.mkdir()
    (cap_txt / "_agy_mode.json").write_text(json.dumps({"mode": "text"}), encoding="utf-8")
    cap_stream = tmp_path / "cap_stream"
    cap_stream.mkdir()
    (cap_stream / "_agy_mode.json").write_text(
        json.dumps({"mode": "text", "stream_json": True}), encoding="utf-8"
    )

    ok_payload = json.dumps({"status": "SUCCESS", "response": "done"})
    ok_empty = json.dumps({"status": "SUCCESS", "response": ""})
    ev_ok = json.dumps(
        {"event": "result", "result": {"status": "SUCCESS", "response": "done"}}
    )

    # R16-A1: Depth-1 root key parsing in truncated JSON logs (never fooled by nested `level`/`severity`).
    with pytest.raises(CliBackendError) as exc_a1a:
        provider.parse_outcome(
            stdout=ok_payload,
            stderr='AGY_ERROR: {"level":"error","reason":"print_timeout","context":{"level":"info"',
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_a1a.value, CliRetryableError)
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=ok_empty,
            stderr='AGY_ERROR: {"level":"error","code":503,"details":[{"severity":"WARNING","msg":"retry',
            returncode=0,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliBackendError) as exc_a1c:
        provider.parse_outcome(
            stdout="",
            stderr='{"level":"error","reason":"print_timeout","context":{"level":"info"',
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_a1c.value, CliRetryableError)
    assert "print_timeout" in str(exc_a1c.value)
    assert not agy_mod._is_truncated_non_error_json_log(
        '{"level":"error","context":{"a":1},"level":"info"'
    )

    # R16-A2: Truncated info AGY_ERROR stops before an independently decodable col-0 error JSON object.
    with pytest.raises(CliRetryableError) as exc_a2:
        provider.parse_outcome(
            stdout="",
            stderr='AGY_ERROR: {"level":"info","msg":"boot",\n{"event":"error","code":429}',
            returncode=1,
            capture_dir=cap_txt,
        )
    assert backoff_seconds(1, str(exc_a2.value), CliRetryPolicy(), jitter=1) == 30.0
    with pytest.raises(CliBackendError) as exc_a2_term:
        provider.parse_outcome(
            stdout="",
            stderr='AGY_ERROR: {"level":"info","msg":"boot",\n{"event":"error","code":429,"retryable":false}',
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_a2_term.value, CliRetryableError)

    # R16-A3: Same-line trailing prose/JSON after inline `{...}` or `[...]` and split-line `[...]`,
    # while preserving concatenated `AGY_ERROR: {...}{"status":"SUCCESS",...}` stdout safety.
    for term_err_a3 in (
        'AGY_ERROR: {"level":"info"} HTTP 401 Unauthorized',
        'AGY_ERROR: {"level":"info"} print_timeout',
        'AGY_ERROR: [{"level":"info"}] HTTP 401 Unauthorized',
    ):
        with pytest.raises(CliBackendError) as exc_a3t:
            provider.parse_outcome(
                stdout=ok_payload, stderr=term_err_a3, returncode=0, capture_dir=cap_txt
            )
        assert not isinstance(exc_a3t.value, CliRetryableError), term_err_a3
    for out_a3r, err_a3r, rc_a3r in (
        (ok_payload, 'AGY_ERROR: {"level":"info"} {"code":429}', 0),
        (ok_payload, 'AGY_ERROR: {"level":"info"} {"status":"UNAVAILABLE","code":503}', 0),
        ("", "AGY_ERROR: [17] UNAVAILABLE", 1),
        (ok_payload, 'AGY_ERROR:\n[\n  {"code": 429}\n]', 0),
    ):
        with pytest.raises(CliRetryableError):
            provider.parse_outcome(
                stdout=out_a3r, stderr=err_a3r, returncode=rc_a3r, capture_dir=cap_txt
            )
    for concat_stdout in (
        'AGY_ERROR: {"status":"WARNING","message":"retrying"}{"status":"SUCCESS","response":"done"}\n',
        'AGY_ERROR: {"level":"info"} {"status":"SUCCESS","response":"done"}\n',
        'AGY_ERROR: [{"level":"info"}] {"status":"SUCCESS","response":"done"}\n',
        '{"status":"SUCCESS","response":"done"}\nAGY_ERROR:\n[\n  {"level": "info"}\n]\n',
    ):
        out_cat = provider.parse_outcome(
            stdout=concat_stdout, stderr="", returncode=0, capture_dir=cap_txt
        )
        assert out_cat.text == "done", concat_stdout

    # R16-A4: JSON-encoded arrays with `"AGY_ERROR: WARN: ..."` never corrupt to `'["'`; `"[]"` matches `[]`.
    with pytest.raises(CliRetryableError) as exc_a4a:
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "ERROR",
                    "error": '["AGY_ERROR: WARN: stale", {"code": 429, "retryable": true}]',
                }
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert backoff_seconds(1, str(exc_a4a.value), CliRetryPolicy(), jitter=1) == 30.0
    with pytest.raises(CliRetryableError) as exc_a4b:
        provider.parse_outcome(
            stdout=ok_payload,
            stderr='AGY_ERROR: ["AGY_ERROR: WARN: stale", {"code": 429, "retryable": true}]',
            returncode=0,
            capture_dir=cap_txt,
        )
    assert backoff_seconds(1, str(exc_a4b.value), CliRetryPolicy(), jitter=1) == 30.0
    assert (
        provider.parse_outcome(
            stdout=json.dumps({"status": "SUCCESS", "response": "done", "error": "[]"}),
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        ).text
        == "done"
    )

    # R16-A5: Line-aware plain `WARNING:` / `WARN:` matching & stripping.
    with pytest.raises(CliBackendError) as exc_a5a:
        provider.parse_outcome(
            stdout=ok_payload,
            stderr='AGY_ERROR: {"message":"WARNING: stale cache\\nHTTP 401 Unauthorized"}',
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_a5a.value, CliRetryableError)
    with pytest.raises(CliRetryableError) as exc_a5b:
        provider.parse_outcome(
            stdout=json.dumps(
                {"status": "ERROR", "code": 429, "msg": "WARNING: print_timeout disabled"}
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert "print_timeout" not in str(exc_a5b.value).lower()
    assert backoff_seconds(1, str(exc_a5b.value), CliRetryPolicy(), jitter=1) == 30.0
    assert (
        provider.parse_outcome(
            stdout=ok_payload,
            stderr='AGY_ERROR: {"message":"WARNING: line1\\nWARN: line2"}',
            returncode=0,
            capture_dir=cap_txt,
        ).text
        == "done"
    )

    # R16-A6: Non-benign `finish_reason`/`finished_reason` prevents warning-only / non-error-log suppression.
    for fr_err in (
        'AGY_ERROR: {"finish_reason":"print_timeout","message":"WARNING: stale cache"}',
        'AGY_ERROR: {"finish_reason":"print_timeout","error":"WARNING: stale"}',
        'AGY_ERROR: {"finished_reason":"print_timeout","error":"WARNING: stale"}',
    ):
        with pytest.raises(CliBackendError) as exc_a6:
            provider.parse_outcome(
                stdout=ok_payload, stderr=fr_err, returncode=0, capture_dir=cap_txt
            )
        assert not isinstance(exc_a6.value, CliRetryableError), fr_err
    assert (
        provider.parse_outcome(
            stdout=ok_payload,
            stderr='AGY_ERROR: {"finish_reason":"stop","error":"WARNING: stale"}',
            returncode=0,
            capture_dir=cap_txt,
        ).text
        == "done"
    )

    # R16-A7: Nested `response`/`structured_output` under `error`/`detail`/`details` stripped and never flip 429.
    for out_a7, err_a7 in (
        (
            json.dumps(
                {
                    "status": "ERROR",
                    "code": 429,
                    "details": {"response": "PRIVATE_PROSE about print_timeout"},
                }
            ),
            "",
        ),
        (
            json.dumps(
                {
                    "status": "ERROR",
                    "code": 429,
                    "details": [
                        {"structured_output": {"note": "PRIVATE_PROSE print_timeout"}}
                    ],
                }
            ),
            "",
        ),
        (
            "",
            'AGY_ERROR: {"code":429,"details":{"response":"PRIVATE_PROSE about print_timeout"}}',
        ),
    ):
        with pytest.raises(CliRetryableError) as exc_a7:
            provider.parse_outcome(
                stdout=out_a7, stderr=err_a7, returncode=1, capture_dir=cap_txt
            )
        assert "PRIVATE_PROSE" not in str(exc_a7.value)
        assert "print_timeout" not in str(exc_a7.value).lower()
        assert backoff_seconds(1, str(exc_a7.value), CliRetryPolicy(), jitter=1) == 30.0

    # R16-A8: Arbitrary non-diagnostic JSON dicts on stderr are preserved verbatim.
    for raw_stderr_a8, expected_sub in (
        ('Invalid input: {"message": "", "error": null}', '{"message": "", "error": null}'),
        ('Request body: {"details": [], "msg": ""}', '{"details": [], "msg": ""}'),
        (
            'Payload: {"id": 7, "message": "", "error": null}',
            '{"id": 7, "message": "", "error": null}',
        ),
    ):
        with pytest.raises(CliBackendError) as exc_a8:
            provider.parse_outcome(
                stdout="", stderr=raw_stderr_a8, returncode=1, capture_dir=cap_txt
            )
        assert expected_sub in str(exc_a8.value), (raw_stderr_a8, str(exc_a8.value))

    # R16-A9: JSON-encoded `msg` parsed via `_normalize_err_meta`; `message` and `msg` inspected independently.
    with pytest.raises(CliBackendError) as exc_a9a:
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "ERROR",
                    "msg": '{"code":401,"retryable":false,"message":"upstream HTTP 503"}',
                }
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_a9a.value, CliRetryableError)
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=json.dumps(
                {"status": "ERROR", "message": "request failed", "msg": "UNAVAILABLE"}
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliRetryableError) as exc_a9c:
        provider.parse_outcome(
            stdout=json.dumps(
                {"response": "", "detail": {"message": "   ", "msg": "quota exceeded"}}
            ),
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert backoff_seconds(1, str(exc_a9c.value), CliRetryPolicy(), jitter=1) == 30.0

    # R16-A10: Truncated non-error AGY_ERROR inside `msg` stripped; leading `[worker-1]` dropped with benign log.
    with pytest.raises(CliRetryableError) as exc_a10a:
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "ERROR",
                    "code": 429,
                    "msg": 'AGY_ERROR: {"level":"debug","msg":"print_timeout',
                }
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert "print_timeout" not in str(exc_a10a.value).lower()
    assert backoff_seconds(1, str(exc_a10a.value), CliRetryPolicy(), jitter=1) == 30.0
    assert (
        provider.parse_outcome(
            stdout=ok_payload,
            stderr='AGY_ERROR: [worker-1] {"level":"info","msg":"boot"}',
            returncode=0,
            capture_dir=cap_txt,
        ).text
        == "done"
    )

    # R16-A11: Full plural `details` parity vs singular `detail`.
    with pytest.raises(CliRetryableError) as exc_a11a:
        provider.parse_outcome(
            stdout=json.dumps(
                {"response": "", "details": [{"code": 429, "status": "RESOURCE_EXHAUSTED"}]}
            ),
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert backoff_seconds(1, str(exc_a11a.value), CliRetryPolicy(), jitter=1) == 30.0
    with pytest.raises(CliRetryableError) as exc_a11b:
        provider.parse_outcome(
            stdout=(
                ev_ok
                + "\n"
                + json.dumps(
                    {
                        "event": "result",
                        "result": {"details": [{"code": 429, "retryable": True}]},
                    }
                )
            ),
            stderr="",
            returncode=0,
            capture_dir=cap_stream,
        )
    assert backoff_seconds(1, str(exc_a11b.value), CliRetryPolicy(), jitter=1) == 30.0
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "ERROR",
                    "details": [{"code": 503, "status": "UNAVAILABLE", "retryable": True}],
                }
            ),
            stderr='AGY_ERROR: {"status":"INVALID_ARGUMENT","retryable":false}',
            returncode=1,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliBackendError) as exc_a11d:
        provider.parse_outcome(
            stdout=json.dumps(
                {"status": "ERROR", "code": 429, "details": [{"retryable": False}]}
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_a11d.value, CliRetryableError)

    # R16-A12: Terminal `event:"error"` emitted AFTER `status:"SUCCESS"` result fails,
    # while recovered `event:"error"` BEFORE `SUCCESS` and warning-only `event:"error"` AFTER still succeed.
    with pytest.raises(CliBackendError) as exc_a12:
        provider.parse_outcome(
            stdout=ev_ok + '\n{"event":"error","code":401,"retryable":false}\n',
            stderr="",
            returncode=0,
            capture_dir=cap_stream,
        )
    assert not isinstance(exc_a12.value, CliRetryableError)
    assert (
        provider.parse_outcome(
            stdout='{"event":"error","code":503,"retryable":true}\n' + ev_ok + "\n",
            stderr="",
            returncode=0,
            capture_dir=cap_stream,
        ).text
        == "done"
    )
    assert (
        provider.parse_outcome(
            stdout=ev_ok + '\n{"event":"error","status":"WARNING","message":"telemetry"}\n',
            stderr="",
            returncode=0,
            capture_dir=cap_stream,
        ).text
        == "done"
    )

    # R16-A13: Bare `event`/`type == "error"` JSON dicts on stderr extracted on failure paths.
    for bare_ev in (
        '{"event":"error","code":429,"retryable":false}',
        '{"type":"error","code":429,"retryable":false}',
    ):
        with pytest.raises(CliBackendError) as exc_a13:
            provider.parse_outcome(
                stdout="", stderr=bare_ev, returncode=1, capture_dir=cap_txt
            )
        assert not isinstance(exc_a13.value, CliRetryableError), bare_ev

    # R16-A14: Flat empty `detail: {}` / `details: {}` paired with warning/info log is benign; standalone `{}` stays actionable.
    for benign_a14 in (
        'AGY_ERROR: {"error": "WARNING: stale", "detail": {}}',
        'AGY_ERROR: {"error": [{"level": "info"}], "detail": {}}',
        'AGY_ERROR: {"error": "WARNING: stale", "details": {}}',
    ):
        assert (
            provider.parse_outcome(
                stdout=ok_payload, stderr=benign_a14, returncode=0, capture_dir=cap_txt
            ).text
            == "done"
        ), benign_a14
    with pytest.raises(CliBackendError):
        provider.parse_outcome(
            stdout=ok_payload, stderr="AGY_ERROR: {}", returncode=0, capture_dir=cap_txt
        )

    # Canonical sanitizer / actionability consistency invariants across diagnostic shapes.
    invariant_samples: list[dict[str, Any]] = [
        {},
        {"detail": {}},
        {"level": "info", "msg": "boot"},
        {"status": "WARNING", "retryable": False},
        {"error": "WARNING: stale", "detail": {}},
        {"error": [{"level": "info"}], "detail": {"details": [None, {}]}},
        {"finish_reason": "print_timeout", "message": "WARNING: stale"},
        {"finish_reason": "stop", "error": "WARNING: stale"},
        {"message": "WARNING: stale\nHTTP 401 Unauthorized"},
        {"message": "WARNING: a\nWARN: b"},
        {"code": 429, "details": [{"level": "debug", "msg": "print_timeout"}]},
        {"id": 7, "message": "", "error": None},
        {"details": {"response": "PRIVATE_PROSE"}},
        {"level": "info", "severity": "ERROR", "msg": "boom"},
    ]
    for sample in invariant_samples:
        san, saw_benign, _mod = agy_mod._sanitize_diag_tree(sample)
        is_log = agy_mod._is_non_error_log_only_err_meta(sample)
        is_warn = agy_mod._is_warning_only_err_meta(sample)
        assert is_log == is_warn == (san is None and saw_benign), sample
        raw_blk = f"AGY_ERROR: {json.dumps(sample)}"
        actionable = agy_mod._has_actionable_agy_error(
            [(0, len(raw_blk), raw_blk, sample)], empty_output=False
        )
        assert actionable == (not is_log), sample
        san_raw = agy_mod._sanitize_agy_error_raw(raw_blk, sample)
        if is_log:
            assert agy_mod._sanitize_diag_value(sample) is None, sample
            assert san_raw == "", sample
        else:
            assert san_raw != "", sample
            assert "PRIVATE_PROSE" not in san_raw, sample

    # Unclosed error JSON fragment containing nested `{"level":"info"}` keeps nested JSON intact
    with pytest.raises(CliBackendError) as exc_unclosed_nested:
        provider.parse_outcome(
            stdout=ok_payload,
            stderr='AGY_ERROR: {"context":{"level":"info"},"level":"error","reason":"print_timeout',
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_unclosed_nested.value, CliRetryableError)
    assert '{"context":{"level":"info"}' in str(exc_unclosed_nested.value)

    # Round 17 adversarial hardening regressions (A1..A12 edge cases):
    # (1) Split-line warning dict followed by same-line trailing prose MUST NOT drop prose.
    for split_case in (
        'AGY_ERROR:\n{"status":"WARNING","message":"stale"} HTTP 401 Unauthorized\n' + ok_payload,
        'AGY_ERROR:\n{"level":"warn","msg":"stale"} HTTP 401 Unauthorized\n' + ok_payload,
    ):
        with pytest.raises(CliBackendError) as exc_sp:
            provider.parse_outcome(
                stdout=split_case, stderr="", returncode=0, capture_dir=cap_txt
            )
        assert not isinstance(exc_sp.value, CliRetryableError)
        assert "401" in str(exc_sp.value)

    # (2) Same-line `AGY_ERROR: {"level":"info"}` followed by error event / error response dict stays actionable.
    with pytest.raises(CliBackendError) as exc_sl_ev:
        provider.parse_outcome(
            stdout='AGY_ERROR: {"level":"info"} {"event":"error","code":401,"retryable":false}\n' + ok_payload,
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_sl_ev.value, CliRetryableError)
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='AGY_ERROR: {"level":"info"} {"response":"","code":429}\n' + ok_payload,
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    # Concatenated benign AGY_ERROR + clean stream-json result event still succeeds.
    assert (
        provider.parse_outcome(
            stdout='AGY_ERROR: {"level":"info"}' + ev_ok,
            stderr="",
            returncode=0,
            capture_dir=cap_stream,
        ).text
        == "done"
    )

    # (3) Prose-prefixed non-diagnostic JSON dicts on stderr are preserved verbatim (even with `details.response` or `msg: WARNING`).
    for raw_stderr_keep in (
        'Request body: {"details": {"response": "user payload"}}',
        'Payload: {"id": 7, "details": {"response": "user payload"}}',
        'Payload: {"id": 7, "details": [], "msg": "WARNING: user text"}',
    ):
        with pytest.raises(CliBackendError) as exc_keep:
            provider.parse_outcome(
                stdout="", stderr=raw_stderr_keep, returncode=1, capture_dir=cap_txt
            )
        assert raw_stderr_keep in str(exc_keep.value), str(exc_keep.value)

    # (4) Deeply nested `response`/`structured_output` under arbitrary keys in `details`, and JSON-encoded `message`,
    #     never leak private prose or flip HTTP 429 to terminal `print_timeout`.
    for payload_no_leak in (
        '{"status":"ERROR","code":429,"details":{"nested":{"response":"PRIVATE_PROSE about print_timeout"}}}',
        '{"status":"ERROR","code":429,"details":[{"ctx":{"structured_output":{"s":"PRIVATE_PROSE"},"response":"print_timeout"}}]}',
        '{"status":"ERROR","code":429,"message":"{\\"response\\":\\"PRIVATE_PROSE about print_timeout\\"}"}',
    ):
        with pytest.raises(CliRetryableError) as exc_nl:
            provider.parse_outcome(
                stdout=payload_no_leak, stderr="", returncode=1, capture_dir=cap_txt
            )
        assert "PRIVATE_PROSE" not in str(exc_nl.value)
        assert "print_timeout" not in str(exc_nl.value).lower()

    # (5) Complete `{"level":"info","severity":"ERROR"}` and truncated `{"level":"info","error":...}` are NOT benign.
    with pytest.raises(CliBackendError):
        provider.parse_outcome(
            stdout='AGY_ERROR: {"level":"info","severity":"ERROR","msg":"boom"}\n' + ok_payload,
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliBackendError):
        provider.parse_outcome(
            stdout='AGY_ERROR: {"level":"info","error":"HTTP 401\n{"status":"SUCCESS","response":""}',
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert (
        provider.parse_outcome(
            stdout='AGY_ERROR: {"level":"info","error":null,"msg":"boot\n' + ok_payload,
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        ).text
        == "done"
    )

    # (6) Indented `{"event":"error","code":429}` after truncated info `AGY_ERROR` on stderr is not swallowed.
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout="",
            stderr='AGY_ERROR: {"level":"info","msg":"boot",\n  {"event":"error","code":429}',
            returncode=1,
            capture_dir=cap_txt,
        )

    # (7) Same-line `WARNING:` followed by `AGY_ERROR:` does not duplicate `AGY_ERROR: AGY_ERROR:`.
    with pytest.raises(CliBackendError) as exc_dup:
        provider.parse_outcome(
            stdout='AGY_ERROR: WARNING: stale AGY_ERROR: HTTP 401 Unauthorized\n' + ok_payload,
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert "AGY_ERROR: AGY_ERROR:" not in str(exc_dup.value)

    # (8) Recovered pre-SUCCESS `event:"error"` (`print_timeout`) does NOT override post-SUCCESS retryable 429.
    with pytest.raises(CliRetryableError) as exc_rec_after:
        provider.parse_outcome(
            stdout='{"event":"error","reason":"print_timeout"}\n'
            + ev_ok
            + '\n{"event":"error","code":429,"retryable":true}',
            stderr="",
            returncode=0,
            capture_dir=cap_stream,
        )
    assert "429" in str(exc_rec_after.value)
    assert "print_timeout" not in str(exc_rec_after.value).lower()


def test_r18_agy_parser_sanitizer_precedence_and_linear_scaling(tmp_path: Path) -> None:
    """Round 18 regressions for R17-A1..R17-A19 in `agy.py`, including N-vs-4N scaling gates."""
    import contextlib
    import time

    from co_scientist.llm.cli_backend import agy as agy_mod
    from co_scientist.llm.retry import CliBackendError, CliRetryableError

    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.25')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)

    cap_txt = tmp_path / "r18_txt"
    cap_txt.mkdir()
    (cap_txt / "_agy_mode.json").write_text(json.dumps({"mode": "text"}), encoding="utf-8")
    cap_stream = tmp_path / "r18_stream"
    cap_stream.mkdir()
    (cap_stream / "_agy_mode.json").write_text(
        json.dumps({"mode": "text", "stream_json": True}), encoding="utf-8"
    )

    ok_s = json.dumps({"status": "SUCCESS", "response": "done"})
    err_q = json.dumps({"status": "ERROR", "code": 429})

    # R17-A1: boolean `error`/`detail`/`details: True` are actionable; only `False` is non-error.
    for true_payload in (
        {"response": "", "error": True},
        {"status": "SUCCESS", "response": "done", "error": True},
        {"response": "", "detail": True},
        {"response": "", "details": True},
    ):
        with pytest.raises(CliBackendError) as exc_a1:
            provider.parse_outcome(
                stdout=json.dumps(true_payload),
                stderr="",
                returncode=0,
                capture_dir=cap_txt,
            )
        assert not isinstance(exc_a1.value, CliRetryableError), true_payload
    assert (
        provider.parse_outcome(
            stdout=json.dumps({"response": "", "error": False}),
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        ).text
        == ""
    )

    # R17-A2: tightened `_BRACKET_TAG_PREFIX_RE` does not drop JSON arrays like `[{"code":401}]`.
    with pytest.raises(CliBackendError) as exc_a2:
        provider.parse_outcome(
            stdout=ok_s,
            stderr='AGY_ERROR: [{"code":401}] {"level":"info"}',
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_a2.value, CliRetryableError)

    # R17-A3: multiline truncated info log followed by `AGY_ERROR: HTTP 401` inside `error` stays actionable.
    with pytest.raises(CliBackendError) as exc_a3:
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "SUCCESS",
                    "response": "cached",
                    "error": '{"level":"info","msg":"boot\nAGY_ERROR: HTTP 401 Unauthorized',
                }
            ),
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_a3.value, CliRetryableError)
    assert "401" in str(exc_a3.value)

    # R17-A4: closed empty/benign containers in truncated info log accepted; sticky duplicate keys & RecursionError safe.
    for benign_a4 in (
        'AGY_ERROR: {"level":"info","details":[],"msg":"print_timeout disabled',
        'AGY_ERROR: {"level":"info","details":{},"msg":"print_timeout disabled',
        'AGY_ERROR: {"level":"info","details":[{"level":"debug","msg":"print_timeout"}],"msg":"print_timeout',
        'AGY_ERROR: {"level":"info","details":{"response":"print_timeout"},"msg":"ok',
    ):
        assert (
            provider.parse_outcome(
                stdout=ok_s, stderr=benign_a4, returncode=0, capture_dir=cap_txt
            ).text
            == "done"
        ), benign_a4
    for sticky_a4 in (
        'AGY_ERROR: {"level":"info","error":"HTTP 401","error":null,"msg":"ok',
        'AGY_ERROR: {"level":"info","details":[{"code":401}],"details":[],"msg":"boot',
    ):
        with pytest.raises(CliBackendError) as exc_a4_s:
            provider.parse_outcome(
                stdout=ok_s, stderr=sticky_a4, returncode=0, capture_dir=cap_txt
            )
        assert not isinstance(exc_a4_s.value, CliRetryableError), sticky_a4
    assert not agy_mod._is_truncated_non_error_json_log(
        '{"level":"info","details":' + ("[" * 2000) + ("]" * 2000) + ',"msg":"print_timeout'
    )

    # R17-A5: glued & spaced `AGY_ERROR: {"level":"info"}{"status":"ERROR","code":429,"response":"print_timeout example"}`
    #         raises CliRetryableError without leaking response prose (on both rc=1 and rc=0 before SUCCESS).
    for out_a5, err_a5, rc_a5 in (
        (
            'AGY_ERROR: {"level":"info"}{"status":"ERROR","code":429,"response":"print_timeout example"}',
            "",
            1,
        ),
        (
            "",
            'AGY_ERROR: {"level":"info"}{"status":"ERROR","code":429,"response":"print_timeout example"}',
            1,
        ),
        (
            "",
            'AGY_ERROR: {"level":"info"} {"status":"ERROR","code":429,"response":"print_timeout example"}',
            1,
        ),
        (
            'AGY_ERROR: {"level":"info"}{"status":"ERROR","code":429,"response":"print_timeout example"}\n'
            + ok_s,
            "",
            0,
        ),
    ):
        with pytest.raises(CliRetryableError) as exc_a5:
            provider.parse_outcome(
                stdout=out_a5, stderr=err_a5, returncode=rc_a5, capture_dir=cap_txt
            )
        assert "print_timeout example" not in str(exc_a5.value)

    # R17-A6: plain warnings and embedded non-diagnostic/response JSON do not trigger `print_timeout`.
    for err_a6 in (
        'Request body: {"msg":"WARNING: print_timeout disabled"}',
        "WARNING: print_timeout disabled",
        'Request body: {"response":"print_timeout disabled"}',
        'Request body: {"prompt":"mention print_timeout"}',
    ):
        with pytest.raises(CliRetryableError):
            provider.parse_outcome(
                stdout=err_q, stderr=err_a6, returncode=1, capture_dir=cap_txt
            )

    # R17-A7: JSON array `[...]` skipped in `_scan_agy_tokens` & `_filter_active_agy_errors`
    #         even after 70+ `[2026-01-01]` date bracket tags.
    date_tag_prefix = "\n".join(f"[2026-01-01] info step {i}" for i in range(70)) + "\n"
    for err_a7 in (
        'Request body: [\n  {"event":"error","code":429,"retryable":false}\n]',
        date_tag_prefix
        + 'Request body: [\n  {"event":"error","code":429,"retryable":false}\n]',
        'Request body: [\n  {"event":"error","code":401,"retryable":false}\n]',
    ):
        with pytest.raises(CliRetryableError):
            provider.parse_outcome(
                stdout=err_q,
                stderr=err_a7,
                returncode=1,
                capture_dir=cap_txt,
            )

    # R17-A8: JSON-encoded `response`-only `details` on empty response returns OK ("").
    assert (
        provider.parse_outcome(
            stdout=json.dumps(
                {"response": "", "details": json.dumps({"response": "print_timeout"})}
            ),
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        ).text
        == ""
    )

    # R17-A10: `_is_truncated_response_json` rejects fragments with root `error`/`detail`/`details`
    #          on BOTH stdout and stderr without leaking partial `response` prose.
    for err_a10 in (
        '{"error":"HTTP 429 Too Many Requests","response":"PRIVATE_PARTIAL_PROSE',
        '{"detail":"HTTP 429 Too Many Requests","response":"PRIVATE_PARTIAL_PROSE',
        '{"details":[{"code":429}],"response":"PRIVATE_PARTIAL_PROSE',
    ):
        for out_a10, std_a10 in ((err_a10, ""), ("", err_a10)):
            with pytest.raises(CliRetryableError) as exc_a10:
                provider.parse_outcome(
                    stdout=out_a10, stderr=std_a10, returncode=1, capture_dir=cap_txt
                )
            assert "PRIVATE_PARTIAL_PROSE" not in str(exc_a10.value)
    with pytest.raises(CliBackendError) as exc_a10_ok:
        provider.parse_outcome(
            stdout='{"status":"SUCCESS","response":"PRIVATE_PARTIAL_PROSE',
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_a10_ok.value, CliRetryableError)
    assert "PRIVATE_PARTIAL_PROSE" not in str(exc_a10_ok.value)

    # R17-A11: non-string dict/list `message`/`msg` sanitized across AGY_ERROR and result payloads; `{}`/`[]` non-fatal.
    for out_a11, err_a11 in (
        (
            json.dumps(
                {
                    "status": "ERROR",
                    "code": 429,
                    "msg": {"response": "PRIVATE_PROSE print_timeout"},
                }
            ),
            "",
        ),
        (
            "",
            "AGY_ERROR: "
            + json.dumps(
                {"code": 429, "msg": {"response": "PRIVATE_PROSE print_timeout"}}
            ),
        ),
        (
            json.dumps(
                {
                    "status": "ERROR",
                    "code": 429,
                    "message": [{"response": "PRIVATE_PROSE print_timeout"}],
                }
            ),
            "",
        ),
    ):
        with pytest.raises(CliRetryableError) as exc_a11:
            provider.parse_outcome(
                stdout=out_a11, stderr=err_a11, returncode=1, capture_dir=cap_txt
            )
        assert "PRIVATE_PROSE" not in str(exc_a11.value)
        assert "print_timeout" not in str(exc_a11.value).lower()
    for empty_msg in (
        'AGY_ERROR: {"error":"WARNING: stale","msg":{}}',
        'AGY_ERROR: {"error":"WARNING: stale","message":[]}',
    ):
        assert (
            provider.parse_outcome(
                stdout=ok_s, stderr=empty_msg, returncode=0, capture_dir=cap_txt
            ).text
            == "done"
        )

    # R17-A12: `_normalize_err_meta` strips `response` keys from nested `error`/`detail` strings before normalization.
    with pytest.raises(CliRetryableError) as exc_a12:
        provider.parse_outcome(
            stdout="",
            stderr="AGY_ERROR: "
            + json.dumps(
                {"code": 429, "error": 'upstream: {"response":"print_timeout"}'}
            ),
            returncode=1,
            capture_dir=cap_txt,
        )
    assert "print_timeout" not in str(exc_a12.value).lower()

    # R17-A13: terminal `{"event":"error","error":null}` in `after_text` raises CliBackendError.
    with pytest.raises(CliBackendError) as exc_a13:
        provider.parse_outcome(
            stdout=ok_s + '\n{"event":"error","error":null}',
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_a13.value, CliRetryableError)
    assert (
        provider.parse_outcome(
            stdout=ok_s + '\n{"event":"error","error":"WARNING: stale"}',
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        ).text
        == "done"
    )

    # R17-A14: split-line `AGY_ERROR:\n` preserves `"details"` and trailing 401 prose after `{"level":"info"}`.
    with pytest.raises(CliBackendError) as exc_a14a:
        provider.parse_outcome(
            stdout=ok_s,
            stderr='AGY_ERROR:\n{"status":"ERROR","details":[{"code":401}]}',
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_a14a.value, CliRetryableError)
    with pytest.raises(CliBackendError) as exc_a14b:
        provider.parse_outcome(
            stdout='AGY_ERROR:\n{"level":"info"} HTTP 401 Unauthorized\n' + ok_s,
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_a14b.value, CliRetryableError)
    assert "401" in str(exc_a14b.value)

    # R17-A15 (a-e): merge precedence, truncated root fields, and clean-prefixed stderr error dicts.
    with pytest.raises(CliBackendError) as exc_a15a:
        provider.parse_outcome(
            stdout=json.dumps({"status": "ERROR", "code": 401, "detail": {"code": 429}}),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_a15a.value, CliRetryableError)

    for msg_15b in ('{"retryable":false}', {"retryable": False}):
        with pytest.raises(CliBackendError) as exc_a15b:
            provider.parse_outcome(
                stdout=json.dumps({"status": "ERROR", "code": 429, "msg": msg_15b}),
                stderr="",
                returncode=1,
                capture_dir=cap_txt,
            )
        assert not isinstance(exc_a15b.value, CliRetryableError), msg_15b
    with pytest.raises(CliBackendError) as exc_a15b_both:
        provider.parse_outcome(
            stdout="",
            stderr='AGY_ERROR: {"status":"ERROR","message":"HTTP 429 Too Many Requests","msg":{"retryable":false}}',
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_a15b_both.value, CliRetryableError)

    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "UNAVAILABLE",
                    "code": 503,
                    "retryable": True,
                    "details": [
                        {
                            "code": 400,
                            "status": "INVALID_ARGUMENT",
                            "retryable": False,
                        }
                    ],
                }
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )

    with pytest.raises(CliBackendError) as exc_a15d:
        provider.parse_outcome(
            stdout="",
            stderr='AGY_ERROR: {"code":429,"retryable":false,"msg":"interrupted',
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_a15d.value, CliRetryableError)

    for err_a15e in (
        'AGY_ERROR: {"level":"info","msg":"boot",\n  {"code":429,"retryable":false}',
        '{"level":"info","msg":"boot",\n  {"code":429,"retryable":false}',
    ):
        with pytest.raises(CliBackendError) as exc_a15e:
            provider.parse_outcome(
                stdout="", stderr=err_a15e, returncode=1, capture_dir=cap_txt
            )
        assert not isinstance(exc_a15e.value, CliRetryableError), err_a15e

    # R17-A16: stdout truncated string with indented fake SUCCESS MUST fail (no hallucination).
    with pytest.raises(CliBackendError) as exc_a16:
        provider.parse_outcome(
            stdout='{"level":"info","msg":"bad\n  {"status":"SUCCESS","response":"fake_hallucinated"}\n',
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_a16.value, CliRetryableError)

    # R17-A19: falsy/empty non-string `finish_reason` placeholders are benign.
    for ph in (False, 0, [], {}):
        assert (
            provider.parse_outcome(
                stdout=ok_s,
                stderr="AGY_ERROR: " + json.dumps({"level": "info", "finish_reason": ph}),
                returncode=0,
                capture_dir=cap_txt,
            ).text
            == "done"
        ), ph

    # ------------------------------------------------------------------
    # Linear scaling assertions (N vs 4N) for R17-A9, R17-A17, R17-A18, and R17-A7.
    # ------------------------------------------------------------------
    def _min_ms(fn: Any, arg: int) -> float:
        def _run() -> None:
            with contextlib.suppress(CliBackendError):
                fn(arg)

        _run()  # warm-up
        return min(
            (lambda t0: (_run(), (time.perf_counter() - t0) * 1000.0)[1])(
                time.perf_counter()
            )
            for _ in range(2)
        )

    scaling_cases: list[tuple[str, int, int, Any]] = [
        (
            "R17-A9_stderr_json",
            1000,
            4000,
            lambda n: provider.parse_outcome(
                stdout="",
                stderr="\n".join(
                    f'{{"event":"telemetry","i":{i}}}' for i in range(n)
                ),
                returncode=1,
                capture_dir=cap_txt,
            ),
        ),
        (
            "R17-A17_trunc_unclosed",
            1000,
            4000,
            lambda n: provider.parse_outcome(
                stdout='{"level":"info","msg":"boot\n' + ('{"broken": 1\n' * n),
                stderr="",
                returncode=1,
                capture_dir=cap_txt,
            ),
        ),
        (
            "R17-A17_trunc_closed_bad",
            1000,
            4000,
            lambda n: provider.parse_outcome(
                stdout='{"level":"info","msg":"boot\n' + ('{"broken": bad}\n' * n),
                stderr="",
                returncode=1,
                capture_dir=cap_txt,
            ),
        ),
        (
            "R17-A18_stream_chunks",
            2000,
            8000,
            lambda n: provider.parse_outcome(
                stdout="\n".join(
                    '{"event":"assistant","delta":"x"}' for _ in range(n)
                )
                + "\n"
                + json.dumps(
                    {
                        "event": "result",
                        "result": {"status": "SUCCESS", "response": "ok"},
                    }
                ),
                stderr="",
                returncode=0,
                capture_dir=cap_stream,
            ),
        ),
        (
            "R17-A18_err_events",
            500,
            2000,
            lambda n: provider.parse_outcome(
                stdout="",
                stderr="\n".join('{"event":"error","code":429}' for _ in range(n)),
                returncode=1,
                capture_dir=cap_txt,
            ),
        ),
        (
            "R17-A7_worker_brackets",
            2000,
            8000,
            lambda n: provider.parse_outcome(
                stdout="",
                stderr="[worker-1] hello\n" * n,
                returncode=1,
                capture_dir=cap_txt,
            ),
        ),
        (
            "R17-A7_date_brackets",
            1000,
            4000,
            lambda n: provider.parse_outcome(
                stdout="",
                stderr="[2026-01-01] hello\n" * n,
                returncode=1,
                capture_dir=cap_txt,
            ),
        ),
        (
            "R17-A17_noncol0_bad_brace_stderr",
            1000,
            4000,
            lambda n: provider.parse_outcome(
                stdout="",
                stderr="foo {bad\n" * n,
                returncode=1,
                capture_dir=cap_txt,
            ),
        ),
        (
            "R17-A17_single_line_closed_bad",
            1000,
            4000,
            lambda n: provider.parse_outcome(
                stdout="",
                stderr='foo {"k": bad} ' * n,
                returncode=1,
                capture_dir=cap_txt,
            ),
        ),
    ]
    for lbl, n1, n2, fn in scaling_cases:
        t1 = _min_ms(fn, n1)
        t4 = _min_ms(fn, n2)
        assert t4 / max(t1, 0.5) < 8.0, (
            f"{lbl} quadratic scaling regressed: n={n1} ({t1:.2f}ms) vs n={n2} ({t4:.2f}ms)"
        )


def test_r19_agy_p0_p1_regressions_and_linear_scaling(tmp_path: Path) -> None:
    """Round 19 regressions for all 5 P0 + 12 P1 Subsystem A items and N-vs-4N scaling gates."""
    import contextlib
    import time

    from co_scientist.llm.cli_backend import agy as agy_mod
    from co_scientist.llm.retry import CliBackendError, CliRetryableError

    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.25')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)

    cap_txt = tmp_path / "r19_txt"
    cap_txt.mkdir()
    (cap_txt / "_agy_mode.json").write_text(json.dumps({"mode": "text"}), encoding="utf-8")
    cap_stream = tmp_path / "r19_stream"
    cap_stream.mkdir()
    (cap_stream / "_agy_mode.json").write_text(
        json.dumps({"mode": "text", "stream_json": True}), encoding="utf-8"
    )
    ok_s = json.dumps({"status": "SUCCESS", "response": "done"})

    # R18-P0-A5: Truncated request array MUST NOT return echoed indented example as model answer.
    with pytest.raises(CliBackendError) as exc_p0a5:
        provider.parse_outcome(
            stdout='Request body: [\n  {"status":"SUCCESS","response":"example"}',
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_p0a5.value, CliRetryableError)
    assert "example" not in str(exc_p0a5.value)
    # Col-0 valid JSON or AGY_ERROR after truncated request array still recovers / reports error.
    assert (
        provider.parse_outcome(
            stdout='Request body: [\n  {"status":"SUCCESS","response":"example"}\n' + ok_s,
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        ).text
        == "done"
    )
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='Request body: [\n  {"status":"SUCCESS","response":"example"}\nAGY_ERROR: HTTP 503\n',
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )

    # R18-P1-A1: Extended bracket tag prefixes accepted; JSON containers and primitive lists rejected.
    for tag_ok in (
        "[2026-01-01T09:00:00+08:00]",
        "[worker=1]",
        "[2026-01-01 09:00:00,123]",
        "[2026-01-01T09:00:00.123456789+08:00]",
    ):
        assert (
            provider.parse_outcome(
                stdout=f"{ok_s}\n{tag_ok} AGY_ERROR: WARNING: stale\n",
                stderr="",
                returncode=0,
                capture_dir=cap_txt,
            ).text
            == "done"
        ), tag_ok
    for tag_bad in ('[{"code":401}] ', "[401] ", "[1, 2] ", "[true, null] ", "[a\nb] "):
        assert not agy_mod._is_bracket_tag_prefix(tag_bad), tag_bad

    # R18-P1-A2: Glued AGY_ERROR info log + error payload/event (with usage/num_turns/event) fails on rc=0.
    for glued_a2 in (
        'AGY_ERROR: {"level":"info"}{"status":"ERROR","code":429,"usage":{}}\n' + ok_s,
        'AGY_ERROR: {"level":"info"}{"status":"ERROR","code":429,"num_turns":1}\n' + ok_s,
        'AGY_ERROR: {"level":"info"}{"event":"step","status":"ERROR","code":429}\n' + ok_s,
        'AGY_ERROR: {"level":"info"}{"event":"status","error":"HTTP 429"}\n' + ok_s,
    ):
        with pytest.raises(CliRetryableError):
            provider.parse_outcome(
                stdout=glued_a2, stderr="", returncode=0, capture_dir=cap_txt
            )

    # R18-P1-A3: Skipped stdout JSON array does not reappear in diagnostic stdout gap or leak 429 prose.
    with pytest.raises(CliBackendError) as exc_a3:
        provider.parse_outcome(
            stdout='Request body: [{"response":"HTTP 429 Too Many Requests"}]\ninvalid flag --bad',
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_a3.value, CliRetryableError)
    assert "HTTP 429" not in str(exc_a3.value)

    # R18-P1-A4: Literal AGY_ERROR inside stderr JSON array does not reject rc=0 SUCCESS.
    assert (
        provider.parse_outcome(
            stdout=ok_s,
            stderr='Request body: ["AGY_ERROR: HTTP 401"]',
            returncode=0,
            capture_dir=cap_txt,
        ).text
        == "done"
    )

    # R18-P1-A5: AGY_ERROR truncated JSON strips response/structured_output and never fabricates print_timeout.
    for benign_trunc_resp in (
        'AGY_ERROR: {"status":"SUCCESS","response":"mention print_timeout',
        'AGY_ERROR: {"response":"mention deadline_exceeded',
    ):
        assert (
            provider.parse_outcome(
                stdout=ok_s,
                stderr=benign_trunc_resp,
                returncode=0,
                capture_dir=cap_txt,
            ).text
            == "done"
        ), benign_trunc_resp
    for retry_trunc in (
        'AGY_ERROR: {"code":429,"response":"SECRET_A5 print_timeout',
        'AGY_ERROR: {"code":503,"structured_output":{"note":"SECRET_A5 print_timeout',
        'AGY_ERROR: {"reason":"rate_limit","response":"SECRET_A5 deadline_exceeded',
    ):
        with pytest.raises(CliRetryableError) as exc_a5:
            provider.parse_outcome(
                stdout="", stderr=retry_trunc, returncode=1, capture_dir=cap_txt
            )
        assert "SECRET_A5" not in str(exc_a5.value)
        assert "print_timeout" not in str(exc_a5.value).lower()

    # R18-P1-A6: Unrelated keys (`prompt`) and complete `response` stripped even when `error` is truncated.
    with pytest.raises(CliRetryableError) as exc_a6a:
        provider.parse_outcome(
            stdout="",
            stderr='{"prompt":"SECRET_PROMPT_A6","code":429,"response":"SECRET_MODEL_PROSE_DO_NOT_LEAK',
            returncode=1,
            capture_dir=cap_txt,
        )
    assert "SECRET_PROMPT_A6" not in str(exc_a6a.value)
    assert "SECRET_MODEL_PROSE_DO_NOT_LEAK" not in str(exc_a6a.value)
    with pytest.raises(CliBackendError) as exc_a6b:
        provider.parse_outcome(
            stdout="",
            stderr='{"response":"SECRET_MODEL_PROSE_DO_NOT_LEAK","error":"HTTP 429',
            returncode=1,
            capture_dir=cap_txt,
        )
    assert "SECRET_MODEL_PROSE_DO_NOT_LEAK" not in str(exc_a6b.value)

    # R18-P1-A7: Benign truncated records ignored; assistant delta never overrides 503; truncated event:"error" kept.
    for benign_a7 in (
        'AGY_ERROR: {"code":0,"msg":"ok',
        'AGY_ERROR: {"code":200,"msg":"ok',
        'AGY_ERROR: {"status":"WARNING","msg":"stale',
        'AGY_ERROR: {"level":"warn","status":"WARNING","msg":"stale',
        'AGY_ERROR: {"retryable":false,"msg":"ok',
    ):
        assert (
            provider.parse_outcome(
                stdout=ok_s, stderr=benign_a7, returncode=0, capture_dir=cap_txt
            ).text
            == "done"
        ), benign_a7
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout='{"event":"error","code":503}\n{"event":"assistant","delta":"hi","retryable":false',
            stderr="",
            returncode=1,
            capture_dir=cap_stream,
        )
    with pytest.raises(CliBackendError) as exc_a7_ev:
        provider.parse_outcome(
            stdout='{"event":"error","response":"SECRET_PARTIAL_A7',
            stderr="",
            returncode=1,
            capture_dir=cap_stream,
        )
    assert "no output" not in str(exc_a7_ev.value)
    assert "SECRET_PARTIAL_A7" not in str(exc_a7_ev.value)

    # R18-P1-A8: Later truncated stream error event overrides earlier 429 or event:"result" SUCCESS.
    with pytest.raises(CliBackendError) as exc_a8a:
        provider.parse_outcome(
            stdout='{"status":"ERROR","code":429}\n{"event":"error","code":401,"message":"interrupted',
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_a8a.value, CliRetryableError)
    assert "401" in str(exc_a8a.value)
    with pytest.raises(CliBackendError) as exc_a8b:
        provider.parse_outcome(
            stdout='{"event":"result","result":{"status":"SUCCESS","response":"ok"}}\n{"event":"error","code":401,"message":"interrupted',
            stderr="",
            returncode=0,
            capture_dir=cap_stream,
        )
    assert not isinstance(exc_a8b.value, CliRetryableError)
    assert "401" in str(exc_a8b.value)

    # R18-P1-A9: Quoted request prompt inside `msg` does not flip HTTP 429 to terminal `print_timeout`.
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "ERROR",
                    "code": 429,
                    "msg": 'Request body: {"prompt":"print_timeout"}',
                }
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )

    # R18-P1-A10: Unqualified nested `retryable:true` never overrides outer terminal 401; `detail` == `details`.
    for fld in ("detail", "details", "message", "msg", "error"):
        nested_val: Any = [{"retryable": True}] if fld == "details" else {"retryable": True}
        with pytest.raises(CliBackendError) as exc_a10:
            provider.parse_outcome(
                stdout=json.dumps({"status": "ERROR", "code": 401, fld: nested_val}),
                stderr="",
                returncode=1,
                capture_dir=cap_txt,
            )
        assert not isinstance(exc_a10.value, CliRetryableError), fld
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=json.dumps({"status": "ERROR", "code": 401, "retryable": True}),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout=json.dumps(
                {
                    "status": "UNAVAILABLE",
                    "code": 503,
                    "retryable": True,
                    "detail": {
                        "code": 400,
                        "status": "INVALID_ARGUMENT",
                        "retryable": False,
                    },
                }
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )

    # R18-P1-A11: Multiline SUCCESS recovery succeeds after >16 malformed candidate lines.
    pretty_ok = '{\n  "status": "SUCCESS",\n  "response": "RECOVERED_AFTER_25"\n}\n'
    assert (
        provider.parse_outcome(
            stdout=('{"broken":1\n' * 25) + pretty_ok,
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        ).text
        == "RECOVERED_AFTER_25"
    )

    # N-vs-4N linear scaling gates for all newly discovered quadratic shapes in Subsystem A.
    def _min_ms(fn: Any, n: int) -> float:
        def _once() -> float:
            t0 = time.perf_counter()
            with contextlib.suppress(CliBackendError):
                fn(n)
            return (time.perf_counter() - t0) * 1000.0

        return min(_once() for _ in range(3))

    r19_scaling: list[tuple[str, int, int, Any]] = [
        (
            "R18-P0-A1_unclosed_dirty_braces",
            2000,
            8000,
            lambda n: provider.parse_outcome(
                stdout="",
                stderr=('x {"a": 1, "b": ' * n) + "}\n",
                returncode=1,
                capture_dir=cap_txt,
            ),
        ),
        (
            "R18-P0-A1_nested_closing_dirty_braces",
            2000,
            8000,
            lambda n: provider.parse_outcome(
                stdout="",
                stderr=('x {"a": ' * n) + ("}" * n) + "\n",
                returncode=1,
                capture_dir=cap_txt,
            ),
        ),
        (
            "R18-P0-A2_bracket_closes_before",
            2000,
            8000,
            lambda n: provider.parse_outcome(
                stdout="",
                stderr=("[a " * n) + "] {}\n",
                returncode=1,
                capture_dir=cap_txt,
            ),
        ),
        (
            "R18-P0-A3_same_line_prefix_clean",
            1000,
            4000,
            lambda n: agy_mod._extract_stdout_error_meta(
                '{"event":"assistant","delta":"a"}' * n,
                include_stream_error_events=False,
            ),
        ),
        (
            "R18-P0-A6_scan_agy_error_blocks",
            1000,
            4000,
            lambda n: provider.parse_outcome(
                stdout="",
                stderr=('x {"a": 1, "b": ' * n) + "\nAGY_ERROR: HTTP 503\n",
                returncode=1,
                capture_dir=cap_txt,
            ),
        ),
        (
            "R18-P1-A0_glued_valid_dicts",
            1000,
            4000,
            lambda n: agy_mod._filter_active_agy_errors('{"a":1}' * n, None),
        ),
        (
            "R18-P1-A11_unclosed_quoted_key_lines",
            1000,
            4000,
            lambda n: provider.parse_outcome(
                stdout=('{"broken": 1\n"k": 1\n') * n,
                stderr="",
                returncode=1,
                capture_dir=cap_txt,
            ),
        ),
        (
            "R19_alternating_broken_ok_tokens",
            1000,
            4000,
            lambda n: agy_mod._scan_agy_tokens(('{"broken": 1\n{"ok": 1}\n') * n),
        ),
        (
            "R19_alternating_broken_ok_error_blocks",
            1000,
            4000,
            lambda n: agy_mod._scan_agy_error_blocks(
                ('{"broken": 1\n{"ok": 1}\n') * n + "AGY_ERROR: HTTP 503\n"
            ),
        ),
        (
            "R19_alternating_broken_err_filter_active",
            1000,
            4000,
            lambda n: agy_mod._filter_active_agy_errors(
                ('{"broken": 1\n{"status":"ERROR","code":400}\n') * n
                + "AGY_ERROR: HTTP 503\n",
                None,
            ),
        ),
        (
            "R19_alternating_truncated_array_ok",
            1000,
            4000,
            lambda n: agy_mod._scan_agy_tokens(('[\n  "x": bad\n{"ok": 1}\n') * n),
        ),
        (
            "R19_nested_valid_multiline_in_truncated",
            100,
            400,
            lambda n: agy_mod._scan_agy_tokens(
                '{"broken": 1\n'
                + ('{"a": "' + "x" * 200 + '", "b":\n') * n
                + "1"
                + "}\n" * n,
                stop_on_valid_col0_json=False,
            ),
        ),
        (
            "R19_embedded_containers_dirty_braces_no_bracket",
            1000,
            4000,
            lambda n: agy_mod._text_has_actionable_print_timeout(
                ("x {not_json " * n) + " print_timeout\n"
            ),
        ),
    ]
    for lbl, n1, n2, fn in r19_scaling:
        t1 = _min_ms(fn, n1)
        t4 = _min_ms(fn, n2)
        assert t4 / max(t1, 0.5) < 6.0 and t4 < 100.0, (
            f"{lbl} scaling gate failed: n={n1} ({t1:.2f}ms) vs n={n2} ({t4:.2f}ms)"
        )

    # Round 19 review regressions: truncated escaped msg prompt, truncated details array,
    # truncated event:result error envelope, and prefixed/multi-line truncated prompt/response.
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout="",
            stderr='AGY_ERROR: {"code": 429, "msg": "Request body: {\\"prompt\\":\\"print_timeout\\"',
            returncode=1,
            capture_dir=cap_txt,
        )
    with pytest.raises(CliBackendError) as exc_det_arr:
        provider.parse_outcome(
            stdout="",
            stderr='AGY_ERROR: {"code": 503, "details": [{"reason": "print_timeout", "msg": "cut',
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_det_arr.value, CliRetryableError)
    assert (
        agy_mod._truncated_diag_has_signal(
            '{"code": 500, "details": [{"reason": "deadline_exceeded", "msg": "cut',
            "deadline_exceeded",
        )
        is True
    )
    with pytest.raises(CliBackendError) as exc_tr_res_1:
        provider.parse_outcome(
            stdout=(
                '{"event":"error","code":429,"message":"rate limit"}\n'
                '{"event":"result","result":{"status":"ERROR","code":401,"message":"interrupted'
            ),
            stderr="",
            returncode=1,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_tr_res_1.value, CliRetryableError)
    with pytest.raises(CliBackendError) as exc_tr_res_0:
        provider.parse_outcome(
            stdout=(
                '{"event":"result","result":{"status":"SUCCESS","response":"ok"}}\n'
                '{"event":"result","result":{"status":"ERROR","code":401,"message":"interrupted'
            ),
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        )
    assert not isinstance(exc_tr_res_0.value, CliRetryableError)
    assert (
        provider.parse_outcome(
            stdout=(
                '{"event":"result","result":{"status":"SUCCESS","response":"ok"}}\n'
                '{"event":"result","result":{"status":"SUCCESS","response":"cut'
            ),
            stderr="",
            returncode=0,
            capture_dir=cap_txt,
        ).text
        == "ok"
    )
    assert (
        agy_mod._truncated_diag_has_signal(
            '{"event":"result","result":{"status":"ERROR","reason":"print_timeout","message":"cut',
            "print_timeout",
        )
        is True
    )
    for benign_trunc in (
        '[worker=1] AGY_ERROR: {"response": "print_timeout',
        'Request body: {"prompt": "print_timeout',
        'AGY_ERROR: HTTP 429\nAGY_ERROR: {"response": "print_timeout',
        '{"code": 429, "msg": "rate limit"}\n{"response": "print_timeout',
    ):
        assert agy_mod._text_has_actionable_print_timeout(benign_trunc) is False
        assert (
            agy_mod._text_has_actionable_deadline_exceeded(
                benign_trunc.replace("print_timeout", "deadline_exceeded")
            )
            is False
        )
    with pytest.raises(CliRetryableError):
        provider.parse_outcome(
            stdout="",
            stderr='AGY_ERROR: HTTP 429\nRequest body: {"prompt": "print_timeout',
            returncode=1,
            capture_dir=cap_txt,
        )


def test_round20_remediation_and_scaling_gates(tmp_path: Path) -> None:
    """Round 20 remediation regressions (R19-P1-A1..A13) and N-vs-4N linear scaling gates."""
    import contextlib
    import time

    from co_scientist.llm.cli_backend import agy as agy_mod
    from co_scientist.llm.retry import CliBackendError, CliRetryableError

    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.25')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)

    cap_txt = tmp_path / "cap_r20_txt"
    cap_txt.mkdir()
    (cap_txt / "_agy_mode.json").write_text(json.dumps({"mode": "text"}), encoding="utf-8")
    cap_stream = tmp_path / "cap_r20_stream"
    cap_stream.mkdir()
    (cap_stream / "_agy_mode.json").write_text(
        json.dumps({"mode": "text", "stream_json": True}), encoding="utf-8"
    )

    ok_ev = json.dumps(
        {"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}
    )
    ok_plain = '{"status":"SUCCESS","response":"ok"}'
    err429 = '{"status":"ERROR","code":429}'

    def _parse(
        stdout: str,
        stderr: str = "",
        rc: int = 0,
        cap: Path | None = None,
    ) -> Any:
        return provider.parse_outcome(
            stdout=stdout, stderr=stderr, returncode=rc, capture_dir=cap or cap_txt
        )

    # R19-P1-A1: No O(4^n) blowup in _normalize_err_meta across all 5 nested shapes at n=12 and n=24.
    for shape_name, k1, k2 in (
        ("error->detail", "error", "detail"),
        ("error->message", "error", "message"),
        ("error->msg", "error", "msg"),
        ("detail->message", "detail", "message"),
        ("details->message", "details", "message"),
    ):
        for depth_n in (12, 24):
            nested: dict[str, Any] = {"code": 429}
            for _ in range(depth_n):
                nested = {k1: {k2: nested}}
            t0 = time.perf_counter()
            norm = agy_mod._normalize_err_meta(nested)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            assert norm is not None and norm.get("code") == 429, (
                shape_name,
                depth_n,
                norm,
            )
            assert dt_ms < 25.0, f"A1 {shape_name} n={depth_n} took {dt_ms:.2f}ms"

    # R19-P1-A3: Multiline nested OK_EV inside indent=0 outer assistant container never hallucinates OK.
    outer_asst = json.dumps(
        {"event": "assistant", "parts": [json.loads(ok_ev)]}, indent=0
    )
    for bad_prefix in ('{"msg":"cut\n', '["cut\n'):
        with pytest.raises(CliBackendError) as exc_a3:
            _parse(bad_prefix + outer_asst)
        assert not isinstance(exc_a3.value, CliRetryableError)
    # Recovery after unclosed line-2 garbage `{` is preserved.
    assert _parse('{"msg":"cut\n{\ngarbage\n' + ok_ev).text == "ok"

    # R19-P1-A4: Truncated nested error/details dicts/arrays and truncated `event` key are extracted.
    with pytest.raises(CliBackendError) as exc_a4_1:
        _parse(
            ok_plain,
            'AGY_ERROR: {"error":{"code":401,"status":"UNAUTHENTICATED","message":"cut',
            0,
        )
    assert not isinstance(exc_a4_1.value, CliRetryableError)
    with pytest.raises(CliBackendError) as exc_a4_2:
        _parse(
            ok_plain,
            'AGY_ERROR: {"error":{"code":401,"message":"boom"},"event":"err',
            0,
        )
    assert not isinstance(exc_a4_2.value, CliRetryableError)
    with pytest.raises(CliRetryableError):
        _parse(ok_ev + '\n{"event":"result","result":{"details":[{"code":429,"retryable":true}')
    with pytest.raises(CliRetryableError):
        _parse(
            '{"event":"error","error":{"code":429,"status":"RESOURCE_EXHAUSTED","message":"quota cut',
            "",
            1,
            cap_stream,
        )

    # R19-P1-A5: Explicit `retryable:false` with truncated diagnostic text stays terminal; benign stays non-error.
    with pytest.raises(CliBackendError) as exc_a5:
        _parse("", 'AGY_ERROR: {"retryable":false,"message":"rate limit', 1)
    assert not isinstance(exc_a5.value, CliRetryableError)
    assert (
        _parse(ok_plain, 'AGY_ERROR: {"retryable":false,"msg":"ok', 0).text == "ok"
    )

    # R19-P1-A6: Truncated SUCCESS result with benign `details` metadata does not fail.
    assert (
        _parse(
            ok_ev
            + '\n{"event":"result","result":{"status":"SUCCESS","response":"ok","details":{"count":1}'
        ).text
        == "ok"
    )

    # R19-P1-A7: Same-line `event:"result"` and `SUCCESS` with `retryable:false` after AGY_ERROR info/warning.
    with pytest.raises(CliRetryableError):
        _parse(
            'AGY_ERROR: {"level":"warning"} {"event":"result","result":{"status":"ERROR","retryable":true}}'
        )
    assert (
        _parse(
            'AGY_ERROR: {"level":"info"} {"status":"SUCCESS","retryable":false,"response":"done"}'
        ).text
        == "done"
    )

    # R19-P1-A8: Nested `detail` with explicit `retryable:false` + `print_timeout` overrides unqualified wrapper `retryable:true`.
    with pytest.raises(CliBackendError) as exc_a8:
        _parse(
            "",
            'AGY_ERROR: {"retryable":true,"detail":{"retryable":false,"reason":"print_timeout"}}',
            1,
        )
    assert not isinstance(exc_a8.value, CliRetryableError)

    # R19-P1-A9: >64 single-line malformed dirty braces do not disable valid single-line dirty JSON in all 3 scanners.
    dirty_noise = 'log {"x":}\n' * 80
    assert (
        _parse(
            dirty_noise
            + 'log {"example":"AGY_ERROR: rate limit"}\n'
            + ok_plain
            + "\n",
            "",
            0,
        ).text
        == "ok"
    )
    assert (
        _parse(
            ok_plain,
            dirty_noise + 'log {"example":"AGY_ERROR: rate limit"}\n',
            0,
        ).text
        == "ok"
    )
    with pytest.raises(CliBackendError) as exc_a9:
        _parse(
            "",
            dirty_noise + 'log {"level":"info","msg":"HTTP 429 rate limit"}\n',
            1,
        )
    assert not isinstance(exc_a9.value, CliRetryableError)

    # R19-P1-A10: Unclosed JSON stops at unclosed strings / non-JSON lines; outer unclosed stripped before inner dicts.
    for st_a10, se_a10 in (
        (err429, '{"request":1,\ntransport: print_timeout'),
        (
            "",
            'AGY_ERROR: HTTP 429\nRequest body: {"prompt": "cut off\nfatal: print_timeout exceeded',
        ),
    ):
        with pytest.raises(CliBackendError) as exc_a10:
            _parse(st_a10, se_a10, 1)
        assert not isinstance(exc_a10.value, CliRetryableError), se_a10
    with pytest.raises(CliRetryableError):
        _parse(err429, '[worker=1] {"prompt":{"message":"print_timeout"}', 1)

    # R19-P1-A11: `\u005f` escapes bypass raw fast-paths; root WARNING precedes result; root error checked when result lacks signal.
    for st_a11, se_a11, rc_a11 in (
        (ok_ev + "\n" + r'AGY_ERROR: {"message":"print\u005ftimeout",', "", 0),
        (err429, r'AGY_ERROR: {"details":["print\u005ftimeout', 1),
        (
            "",
            'AGY_ERROR: {"event":"result","result":{"error":"deadline_exceeded"},"status":"WARNING",',
            1,
        ),
        (
            err429,
            'AGY_ERROR: {"event":"result","error":"print_timeout","result":{"prompt":"print_timeout',
            1,
        ),
    ):
        with pytest.raises(CliBackendError) as exc_a11:
            _parse(st_a11, se_a11, rc_a11)
        assert not isinstance(exc_a11.value, CliRetryableError), (st_a11, se_a11)

    # R19-P1-A12: Truncated diagnostic string tails preserved; nested `meta.response` never triggers root-response drop.
    with pytest.raises(CliRetryableError):
        _parse("", 'AGY_ERROR: {"status":"ERROR","message":"HTTP 429 rate limit', 1)
    with pytest.raises(CliRetryableError):
        _parse("", 'AGY_ERROR: {"meta":{"response":"ok"},"message":"rate limit', 1)
    with pytest.raises(CliBackendError) as exc_a12:
        _parse(err429, '{"meta":{"response":"ok"},"message":"print_timeout', 1)
    assert not isinstance(exc_a12.value, CliRetryableError)

    # R19-P1-A13: Closed single-line `{"bad"}` lines do not exhaust the 16-probe unclosed-fragment budget.
    with pytest.raises(CliRetryableError):
        _parse(
            err429,
            ('{"bad"}\n' * 16) + 'Request body: {"prompt": "print_timeout',
            1,
        )

    # Round 20 deep audit hardening: enclosing array/indented outer containers (A3),
    # message-only truncated error/detail dicts (A4/A5/A12), A7 error-result retention on
    # stderr & stdout-before-OK, and bracket/quoted/braced non-JSON lines after unclosed `{` (A10).
    for bad_a3_extra in (
        '{"msg":"cut\n[\n' + ok_ev + "\n]",
        '{"msg":"cut\n[{"event":"assistant","parts":[\n' + ok_ev + "\n]}]",
        '["cut\n {"event":"assistant","parts":[\n' + ok_ev + "\n]}",
    ):
        with pytest.raises(CliBackendError):
            _parse(bad_a3_extra, "", 0)
    assert _parse('{"msg":"cut\n{\n' + ok_ev, "", 0).text == "ok"
    assert _parse('{"msg":"cut\n[\n' + ok_ev, "", 0).text == "ok"

    with pytest.raises(CliRetryableError):
        _parse(
            '{"event":"error","error":{"message":"rate limit',
            "",
            1,
            cap=cap_stream,
        )
    with pytest.raises(CliRetryableError):
        _parse("", 'AGY_ERROR: {"event":"error","error":{"message":"rate limit', 1)
    with pytest.raises(CliRetryableError):
        _parse(
            ok_ev + '\n{"event":"result","result":{"error":{"message":"HTTP 429 rate limit',
            "",
            0,
        )
    with pytest.raises(CliRetryableError):
        _parse(
            ok_ev
            + '\n{"event":"result","result":{"details":[{"message":"HTTP 429 rate limit',
            "",
            0,
        )
    for se_a5_nested in (
        'AGY_ERROR: {"retryable":false,"details":{"message":"rate limit',
        'AGY_ERROR: {"retryable":false,"error":{"message":"rate limit',
    ):
        with pytest.raises(CliBackendError) as exc_a5_n:
            _parse("", se_a5_nested, 1)
        assert not isinstance(exc_a5_n.value, CliRetryableError), se_a5_nested
    assert (
        _parse(
            ok_ev
            + '\n{"event":"result","result":{"status":"SUCCESS","response":"ok","details":{"message":"info',
            "",
            0,
        ).text
        == "ok"
    )
    with pytest.raises(CliRetryableError):
        _parse(
            "", 'AGY_ERROR: {"response":"ok","error":{"message":"HTTP 429 rate limit', 1
        )
    with pytest.raises(CliRetryableError):
        _parse(
            ok_ev,
            'AGY_ERROR: {"response":"ok","error":{"message":"HTTP 429 rate limit',
            0,
        )
    for se_a12_resp in (
        'AGY_ERROR: {"response":"ok","message":"print_timeout',
        'AGY_ERROR: {"response":"ok","message":"print_timeout","extra":"cut',
    ):
        with pytest.raises(CliBackendError) as exc_a12_r:
            _parse(err429, se_a12_resp, 1)
        assert not isinstance(exc_a12_r.value, CliRetryableError), se_a12_resp

    # A7 regression guards: error result after warning/info stays active on stderr and before OK_EV.
    with pytest.raises(CliBackendError) as exc_a7_se:
        _parse(
            ok_ev,
            'AGY_ERROR: {"level":"info"} {"event":"result","result":{"status":"ERROR","code":401}}',
            0,
        )
    assert not isinstance(exc_a7_se.value, CliRetryableError)
    with pytest.raises(CliBackendError) as exc_a7_so:
        _parse(
            'AGY_ERROR: {"level":"info"} {"event":"result","result":{"status":"ERROR","code":401}}\n'
            + ok_ev,
            "",
            0,
        )
    assert not isinstance(exc_a7_so.value, CliRetryableError)
    assert (
        _parse(
            'AGY_ERROR: {"level":"info"} {"event":"result","result":{"status":"SUCCESS","retryable":false,"response":"done"}}',
            "",
            0,
        ).text
        == "done"
    )

    # A10 regression guards: bracket-tagged, quoted, and braced non-JSON lines terminate unclosed `{`.
    for se_a10_extra in (
        '{"request":1,\n[worker=1] transport: print_timeout',
        '{"request":1,\n[2026-04-01] transport: print_timeout',
        '{"request":1,\n"worker" transport: print_timeout',
        '{"request":1,\n{worker} transport: print_timeout',
    ):
        with pytest.raises(CliBackendError) as exc_a10_e:
            _parse(err429, se_a10_extra, 1)
        assert not isinstance(exc_a10_e.value, CliRetryableError), se_a10_extra

    # N-vs-4N scaling gates for R19-P1-A2 (all 3 scanners) and R19-P1-A9 (single-line + nested dirty braces).
    def _min_ms_r20(fn: Any, n: int) -> float:
        def _once() -> float:
            t0 = time.perf_counter()
            with contextlib.suppress(CliBackendError):
                fn(n)
            return (time.perf_counter() - t0) * 1000.0

        return min(_once() for _ in range(3))

    r20_scaling: list[tuple[str, int, int, Any]] = [
        (
            "R19-P1-A2_tokens",
            4000,
            16000,
            lambda n: agy_mod._scan_agy_tokens("[{}]" * n + "\n" + "x" * (4 * n)),
        ),
        (
            "R19-P1-A2_error_blocks",
            4000,
            16000,
            lambda n: agy_mod._scan_agy_error_blocks(
                "[{}]" * n + "\n" + "x" * (4 * n) + "\nAGY_ERROR: HTTP 503"
            ),
        ),
        (
            "R19-P1-A2_filter_active",
            4000,
            16000,
            lambda n: agy_mod._filter_active_agy_errors(
                "[{}]" * n + "\n" + "x" * (4 * n), None
            ),
        ),
        (
            "R19-P1-A9_single_malformed_lines",
            2000,
            8000,
            lambda n: agy_mod._filter_active_agy_errors('log {"x":}\n' * n, None),
        ),
        (
            "R19-P1-A9_nested_dirty_lines",
            2000,
            8000,
            lambda n: agy_mod._filter_active_agy_errors(
                'log {"a":{"b":}\n' * n, None
            ),
        ),
        (
            "R19-P1-A9_nested_closing_line",
            2000,
            8000,
            lambda n: agy_mod._filter_active_agy_errors(
                ('x {"a": ' * n) + ("}" * n) + "\n", None
            ),
        ),
    ]
    for lbl, n1, n2, fn in r20_scaling:
        t1 = _min_ms_r20(fn, n1)
        t4 = _min_ms_r20(fn, n2)
        assert t4 / max(t1, 0.5) < 6.0 and t4 < 150.0, (
            f"{lbl} scaling gate failed: n={n1} ({t1:.2f}ms) vs n={n2} ({t4:.2f}ms)"
        )


def test_round21_remediation_and_scaling_gates(tmp_path: Path) -> None:
    """Round 21 regressions for R20-P0-A1 and R20-P1-A1..A21 plus N-vs-4N scaling gates."""
    import contextlib
    import time

    from co_scientist.llm.cli_backend import agy as agy_mod
    from co_scientist.llm.retry import CliBackendError, CliRetryableError

    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.25')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)

    cap_txt = tmp_path / "cap_r21_txt"
    cap_txt.mkdir()
    (cap_txt / "_agy_mode.json").write_text(json.dumps({"mode": "text"}), encoding="utf-8")
    cap_stream = tmp_path / "cap_r21_stream"
    cap_stream.mkdir()
    (cap_stream / "_agy_mode.json").write_text(
        json.dumps({"mode": "text", "stream_json": True}), encoding="utf-8"
    )

    s_ok = '{"status":"SUCCESS","response":"ok"}'
    r_429 = '{"status":"ERROR","code":429}'
    e_ok = '{"event":"result","result":' + s_ok + "}"
    ex_ev = '{"event":"result","result":{"status":"SUCCESS","response":"example"}}'

    def _p(
        stdout: str,
        stderr: str = "",
        rc: int = 0,
        *,
        stream: bool = False,
    ) -> Any:
        return provider.parse_outcome(
            stdout=stdout,
            stderr=stderr,
            returncode=rc,
            capture_dir=cap_stream if stream else cap_txt,
        )

    # R20-P1-A21: verify cap_stream genuinely exercises stream_json=True (rejects plain JSON without event=result).
    with pytest.raises(CliBackendError, match="stream-json result event"):
        _p(s_ok, stream=True)
    assert _p(e_ok, stream=True).text == "ok"

    # R20-P0-A1: mid-line `[`/`{` openers defer nested recovery dicts and discard when container decodes cleanly.
    for bad_mid in (
        '["cut\nRequest body: [\n' + ex_ev + "\n]",
        '{"cut": 1\nRequest body: [\n' + ex_ev + "\n]",
        '["cut\nRequest body: {\n"k": [\n' + ex_ev + "\n]\n}",
        '{"cut": 1\n{"a": 1} Request body: [\n' + ex_ev + "\n]",
    ):
        with pytest.raises(CliBackendError) as exc_p0a1:
            _p(bad_mid, stream=True)
        assert not isinstance(exc_p0a1.value, CliRetryableError), bad_mid
        assert "example" not in str(exc_p0a1.value)
    # Recovery preserved when enclosing line-2 opener is never closed or is a single-line log tag.
    assert _p('{"cut": 1\nRequest body: [\n' + ex_ev, stream=True).text == "example"
    assert _p('{"cut": 1\n[worker=1] info\n' + ex_ev, stream=True).text == "example"

    # R20-P1-A1: trailing whitespace terminates truncated numeric field; exact EOF bare number preserves R3 behavior.
    with pytest.raises(CliRetryableError):
        _p(s_ok, 'AGY_ERROR: {"code":429 ')
    with pytest.raises(CliRetryableError):
        _p(s_ok, 'AGY_ERROR: {"error":{"code":429 ')
    assert (
        _p(
            '{"status": "SUCCESS", "response": "VALID_RESULT_OK"}\n'
            'AGY_ERROR: {\n  "detail": {"code": 503'
        ).text
        == "VALID_RESULT_OK"
    )

    # R20-P1-A2: split-line `AGY_ERROR:\n` truncated JSON bodies extracted under eligibility rules.
    with pytest.raises(CliRetryableError):
        _p(s_ok, 'AGY_ERROR:\n{"code":429,')
    with pytest.raises(CliRetryableError):
        _p(s_ok, 'AGY_ERROR:\n{"code":429 ')
    with pytest.raises(CliRetryableError):
        _p(s_ok, 'AGY_ERROR:\n{"code":429\n')
    assert _p(s_ok, 'AGY_ERROR:\n{"level":"info","msg":"hi').text == "ok"
    assert _p(s_ok, 'AGY_ERROR:\n{"status":"SUCCESS","response":"cut').text == "ok"
    assert _p(s_ok, 'AGY_ERROR:\n{"code":503').text == "ok"

    # R20-P1-A3: explicitly framed `AGY_ERROR:` truncated message/msg with error signal is actionable on rc=0.
    with pytest.raises(CliRetryableError):
        _p(s_ok, 'AGY_ERROR: {"response":"x","msg":"HTTP 429')
    with pytest.raises(CliRetryableError) as exc_a3_so:
        _p(s_ok, 'AGY_ERROR: {"structured_output":{"a":1},"message":"HTTP 429')
    assert "structured_output" not in str(exc_a3_so.value)

    # R20-P1-A4: `inside_err_field=True` bypasses root-response drop and strips response/structured_output.
    for err_a4 in (
        e_ok + '\n{"event":"result","result":{"error":{"response":"x","msg":"disk full',
        e_ok
        + '\n{"event":"result","result":{"error":{"structured_output":{"a":1},"msg":"disk full',
    ):
        with pytest.raises(CliBackendError) as exc_a4:
            _p(err_a4, stream=True)
        assert not isinstance(exc_a4.value, CliRetryableError)
        assert "disk full" in str(exc_a4.value)
        assert '"response"' not in str(exc_a4.value)
        assert "structured_output" not in str(exc_a4.value)

    # R20-P1-A5: `error` truncated arrays keep fatal strings; `details` excludes benign assistant/info/warn items.
    for err_a5 in (
        e_ok + '\n{"event":"result","result":{"error":["disk full",',
        e_ok + '\n{"event":"result","result":{"error":["disk full',
    ):
        with pytest.raises(CliBackendError) as exc_a5:
            _p(err_a5, stream=True)
        assert not isinstance(exc_a5.value, CliRetryableError)
    for benign_a5 in (
        'AGY_ERROR: {"status":"SUCCESS","response":"ok","details":[{"event":"assistant","msg":"HTTP 429"},',
        'AGY_ERROR: {"status":"SUCCESS","response":"ok","details":[{"event":"assistant","msg":"HTTP 429',
        'AGY_ERROR: {"status":"SUCCESS","response":"ok","details":[{"level":"info","msg":"HTTP 429"},',
        'AGY_ERROR: {"status":"SUCCESS","response":"ok","details":[{"status":"WARNING","msg":"HTTP 429"},',
    ):
        assert _p(s_ok, benign_a5).text == "ok", benign_a5
    with pytest.raises(CliRetryableError):
        _p(
            s_ok,
            'AGY_ERROR: {"status":"SUCCESS","response":"ok","details":[{"code":429},',
        )

    # R20-P1-A6: truncated `{`/`[` tails for `message`/`msg` are recovered in real stream_json=True mode.
    for ev_a6 in (
        '{"event":"error","msg":{"code":429,',
        '{"event":"error","msg":{"code":429 ',
        '{"event":"error","message":[{"code":429,',
    ):
        with pytest.raises(CliRetryableError):
            _p(ev_a6, rc=1, stream=True)

    # R20-P1-A7: benign WARNING/event/level stripped before response fallback; structured_output included.
    for benign_a7 in (
        'AGY_ERROR: {"status":"WARNING","response":"x","msg":"print_timeout',
        'AGY_ERROR: {"event":"assistant","response":"x","msg":"print_timeout',
        'AGY_ERROR: {"level":"info","response":"x","msg":"print_timeout',
        'AGY_ERROR: {"structured_output":{"a":1},"message":"completed step 1',
    ):
        assert _p(s_ok, benign_a7).text == "ok", benign_a7
    assert (
        agy_mod._sanitize_agy_error_raw(
            'AGY_ERROR: {"structured_output":{"a":1},"message":"completed step 1', None
        )
        == ""
    )

    # R20-P1-A8: nested `meta.response` stripped cleanly without leaking HTTP 429.
    for se_a8 in (
        'AGY_ERROR: {"meta":{"response":"HTTP 429"},"msg":"ok',
        'AGY_ERROR: {"meta":{"response":"HTTP 429',
    ):
        with pytest.raises(CliBackendError) as exc_a8:
            _p("", se_a8, 1)
        assert not isinstance(exc_a8.value, CliRetryableError), se_a8
        assert "429" not in str(exc_a8.value), se_a8

    # R20-P1-A9: string/escape-aware JSON structural continuation validator.
    with pytest.raises(CliRetryableError):
        _p(r_429, '{"request":[\n1], "prompt":"print_timeout', 1)
    with pytest.raises(CliRetryableError):
        _p(r_429, '{"request":[1, "a]b",\n2], "prompt":"print_timeout', 1)
    assert (
        agy_mod._text_has_actionable_print_timeout(
            '[worker=1] {"prompt": [\n  [1, "a]b"],\n  {"message": "print_timeout"}\n'
        )
        is False
    )
    for se_a9_fatal in (
        '{"request":1,\n["worker"] transport: print_timeout',
        '{"request":1,\n[1, "a]b"] transport: print_timeout',
    ):
        with pytest.raises(CliBackendError) as exc_a9:
            _p(r_429, se_a9_fatal, 1)
        assert not isinstance(exc_a9.value, CliRetryableError), se_a9_fatal

    # R20-P1-A10: `_filter_active_agy_errors` caps truncated-response deletion at unclosed string / non-JSON line.
    for se_a10 in (
        '{"response":"cut\ntransport: print_timeout',
        '{"response":"ok",\ntransport: print_timeout',
        '{"structured_output":{"a":"cut\ntransport: print_timeout',
    ):
        with pytest.raises(CliBackendError) as exc_a10:
            _p(r_429, se_a10, 1)
        assert not isinstance(exc_a10.value, CliRetryableError), se_a10

    # R20-P1-A11: >64 malformed dirty multiline braces/brackets do not disable valid multiline container skipping.
    assert (
        _p(s_ok, 'log {"v":\n' * 64 + 'log {"note":\n"AGY_ERROR: HTTP 429"}').text
        == "ok"
    )
    assert (
        _p('log {"v":\n' * 64 + 'log {"note":\n"AGY_ERROR: HTTP 429"}\n' + s_ok).text
        == "ok"
    )
    assert (
        _p(s_ok, 'log ["v\n' * 64 + '[\n"AGY_ERROR: HTTP 429"\n]').text == "ok"
    )
    assert (
        _p(s_ok, "log " + '{"a":' * 100 + '{"note":\n"AGY_ERROR: HTTP 429"}BAD').text
        == "ok"
    )
    assert (
        _p(s_ok, "log " + "[" * 100 + '[\n"AGY_ERROR: HTTP 429"\n]BAD').text == "ok"
    )
    with pytest.raises(CliRetryableError):
        _p(r_429, 'log {"v":\n' * 64 + 'log {"level":"info",\n"msg":"print_timeout"}', 1)

    # R20-P1-A12: >=16 unclosed broken fragments do not bail out to raw unstripped text.
    with pytest.raises(CliRetryableError):
        _p(r_429, '{"x\n' * 16 + 'Request body: {"prompt":"print_timeout', 1)

    # R20-P1-A13: absent `status` + non-empty `response`/`structured_output` + `retryable:false` is clean tail.
    assert (
        _p('AGY_ERROR: {"level":"info"} {"response":"done","retryable":false}').text
        == "done"
    )
    out_a13_so = _p(
        'AGY_ERROR: {"level":"info"} {"structured_output":{"a":1},"retryable":false}'
    )
    assert out_a13_so.raw["agy_payload"]["structured_output"] == {"a": 1}

    # R20-P1-A14: `event:"result"` evaluates child eligibility before response stripping and enforces 401 precedence.
    with pytest.raises(CliRetryableError):
        _p(
            "",
            'AGY_ERROR: {"event":"result","code":429,"result":{"response":"ok","retryable":false}}',
            1,
        )
    for se_a14_fatal in (
        'AGY_ERROR: {"event":"result","code":401,"result":{"retryable":true}}',
        'AGY_ERROR: {"event":"result","code":401,"result":{"code":429,"retryable":true}}',
    ):
        with pytest.raises(CliBackendError) as exc_a14:
            _p("", se_a14_fatal, 1)
        assert not isinstance(exc_a14.value, CliRetryableError), se_a14_fatal

    # R20-P1-A15: truncated `event:"result"` merges complete outer fields with child `res_meta`.
    for se_a15 in (
        'AGY_ERROR: {"event":"result","retryable":false,"result":{"code":429}',
        'AGY_ERROR: {"event":"result","retryable":false,"result":{"code":429,',
        'AGY_ERROR: {"event":"result","code":401,"result":{"retryable":true,',
    ):
        with pytest.raises(CliBackendError) as exc_a15:
            _p("", se_a15, 1)
        assert not isinstance(exc_a15.value, CliRetryableError), se_a15

    # R20-P1-A16: structured `msg`/`message` dicts enforce child `print_timeout` + `retryable:false` precedence.
    for se_a16 in (
        'AGY_ERROR: {"retryable":true,"msg":{"retryable":false,"reason":"print_timeout"}}',
        'AGY_ERROR: {"retryable":true,"message":{"retryable":false,"reason":"print_timeout"}}',
    ):
        with pytest.raises(CliBackendError) as exc_a16:
            _p("", se_a16, 1)
        assert not isinstance(exc_a16.value, CliRetryableError), se_a16
    with pytest.raises(CliRetryableError):
        _p("", 'AGY_ERROR: {"retryable":true,"msg":"print_timeout"}', 1)

    # R20-P1-A17: arbitrary-precision Python ints never trigger OverflowError in `math.isfinite`.
    with pytest.raises(CliBackendError) as exc_a17:
        _p(
            "",
            "AGY_ERROR: " + json.dumps({"event": "result", "result": {"code": 10**309}}),
            1,
        )
    assert not isinstance(exc_a17.value, CliRetryableError)
    assert sanitize_gemini_schema({"type": "integer", "const": 10**309})["minimum"] == 10**309
    assert sanitize_gemini_schema({"type": "integer", "enum": [10**309, -(10**309)]})[
        "maximum"
    ] == 10**309

    # R20-P1-A18: deeply nested JSON (`RecursionError` / oversized int `ValueError`) handled cleanly.
    for se_a18 in (
        "AGY_ERROR: " + "[" * 10000 + "]" * 10000,
        "AGY_ERROR: " + '{"a":' * 10000 + "1" + "}" * 10000,
        "AGY_ERROR:\n" + "[" * 10000 + "]" * 10000,
        "AGY_ERROR:\n" + '{"a":' * 10000 + "1" + "}" * 10000,
        'AGY_ERROR: {"code":' + "9" * 5000 + "}",
    ):
        with pytest.raises(CliBackendError) as exc_a18:
            _p("", se_a18, 1)
        assert not isinstance(exc_a18.value, CliRetryableError)

    # R20-P1-A19: non-numeric/bool/negative usage tokens & num_turns coerce cleanly without ValueError.
    out_a19 = _p(
        '{"response":"ok","usage":{"input_tokens":"unknown","output_tokens":true,'
        '"cache_read_tokens":-5},"num_turns":"bad"}'
    )
    assert out_a19.text == "ok"
    assert out_a19.input_tokens == 0
    assert out_a19.output_tokens == 0
    assert out_a19.cache_read == 0
    assert out_a19.num_turns == 1
    out_a19_huge = _p('{"response":"ok","usage":{"input_tokens":"' + "9" * 5000 + '"}}')
    assert out_a19_huge.input_tokens == 0

    # R20-P1-A20(a-e) + A11 + A12 N-vs-4N linear scaling gates (< 5.5x).
    def _min_ms_r21(fn: Any, n: int) -> float:
        def _once() -> float:
            t0 = time.perf_counter()
            with contextlib.suppress(CliBackendError):
                fn(n)
            return (time.perf_counter() - t0) * 1000.0

        return min(_once() for _ in range(3))

    r21_scaling: list[tuple[str, int, int, Any]] = [
        (
            "A20a_json_prim_re",
            2000,
            8000,
            lambda n: agy_mod._JSON_PRIMITIVE_LINE_RE.match("1" + " " * n + "x"),
        ),
        (
            "A20a_strong_http_re",
            2000,
            8000,
            lambda n: agy_mod._STRONG_HTTP_CODE_RE.search("status" + " " * n + "x"),
        ),
        (
            "A20a_weak_http_re",
            2000,
            8000,
            lambda n: agy_mod._WEAK_HTTP_CODE_RE.search("code" + " " * n + "x"),
        ),
        (
            "A20b_unclosed_frag_span",
            4000,
            16000,
            lambda n: agy_mod._text_has_actionable_print_timeout(
                ('{"a":"' + "x" * 190 + '"} ') * n + " print_timeout"
            ),
        ),
        (
            "A20c_norm_list_merge",
            500,
            2000,
            lambda n: agy_mod._normalize_err_meta(
                [{f"k{i}": f"v{i}"} for i in range(n)]
            ),
        ),
        (
            "A20d_json_suffix_reval",
            400,
            1600,
            lambda n: agy_mod._extract_agy_result_parts(
                (s_ok + "\n") * n + "trailing garbage\n"
            ),
        ),
        (
            "A20e_agy_err_blocks",
            500,
            2000,
            lambda n: agy_mod._scan_agy_error_blocks(
                "AGY_ERROR: {bad\n" * n, anchored=False
            ),
        ),
        (
            "A11_dirty_multiline",
            1000,
            4000,
            lambda n: agy_mod._scan_agy_error_blocks(
                'log {"v":\n' * n + 'log {"note":\n"AGY_ERROR: HTTP 429"}',
                anchored=False,
            ),
        ),
        (
            "A11_nested_overlap",
            1000,
            4000,
            lambda n: agy_mod._scan_agy_error_blocks(
                "log " + '{"a":' * n + "BAD\nAGY_ERROR: HTTP 429", anchored=False
            ),
        ),
        (
            "A12_unclosed_probe",
            2000,
            8000,
            lambda n: agy_mod._text_has_actionable_print_timeout(
                ('{"x\n' * n) + "print_timeout"
            ),
        ),
        (
            "A11_nested_eof_brace",
            500,
            2000,
            lambda n: agy_mod._scan_agy_error_blocks(
                "log " + '{"a": ' * n + "1", anchored=False
            ),
        ),
        (
            "A11_nested_eof_arr",
            500,
            2000,
            lambda n: agy_mod._scan_agy_tokens("log " + "[ " * n + "1"),
        ),
        (
            "P0A1_line1_nested_openers",
            500,
            2000,
            lambda n: agy_mod._scan_agy_stdout(
                '{"cut": 1 bad, ' + "[" * n + "\n" + ex_ev + "\n" + "]" * n
            ),
        ),
    ]
    for lbl, n1, n2, fn in r21_scaling:
        t1 = _min_ms_r21(fn, n1)
        t4 = _min_ms_r21(fn, n2)
        ratio = t4 / max(t1, 0.25)
        assert ratio < 5.5, (
            f"{lbl} scaling gate failed: n={n1} ({t1:.2f}ms) vs n={n2} ({t4:.2f}ms) ratio={ratio:.2f}x"
        )

    # Review follow-up regressions:
    # 1. R20-P0-A1 line-1 mid-line `[`/`{` openers after syntax errors must defer & discard nested EX.
    for bad_l1 in (
        '{"cut": 1 bad, Request body: [\n' + ex_ev + "\n]",
        '["cut" bad, Request body: [\n' + ex_ev + "\n]",
        '{"cut": 1 bad, Request body: {\n"k":\n' + ex_ev + "\n}",
        '["cut" bad, Request body: {\n"k":\n' + ex_ev + "\n}",
    ):
        with pytest.raises(CliBackendError) as exc_l1:
            _p(bad_l1, stream=True)
        assert not isinstance(exc_l1.value, CliRetryableError), bad_l1
        assert "example" not in str(exc_l1.value)
    assert _p('{"cut": 1 bad, Request body: [\n' + ex_ev, stream=True).text == "example"
    assert _p('{"cut": "[\n' + ex_ev, stream=True).text == "example"
    assert (
        _p('{"cut": 1 bad, Request body: [\n' + ex_ev + "\n]\n" + e_ok, stream=True).text
        == "ok"
    )

    # 2. _LinearContainerGuard EOF IndexError + RecursionError straddle.
    assert _p(s_ok, "log " + '{"a": ' * 6 + "1").text == "ok"
    assert (
        _p(s_ok, "log " + '{"a": ' * 6 + '{"note":\n"AGY_ERROR: HTTP 429"}').text
        == "ok"
    )
    assert (
        _p(
            s_ok,
            "log " + '{"a":' * 2500 + " " * 3880 + '{"note":\n"AGY_ERROR: HTTP 429"}',
        ).text
        == "ok"
    )
    with pytest.raises(CliBackendError) as exc_eof_arr1:
        _p("log " + "[ " * 6 + "1", "", 1)
    assert not isinstance(exc_eof_arr1.value, CliRetryableError)
    with pytest.raises(CliBackendError) as exc_eof_arr2:
        _p("", "log " + "[ " * 6 + "1", 1)
    assert not isinstance(exc_eof_arr2.value, CliRetryableError)

    # 3. R20-P1-A8 truncated array tail under non-diagnostic key `meta` strips `response`.
    for bad_meta_arr in (
        'AGY_ERROR: {"meta":[{"response":"HTTP 429"},',
        'AGY_ERROR: {"msg":"ok","meta":[{"response":"HTTP 429"},',
        'AGY_ERROR: {"meta":[[{"response":"HTTP 429",',
        'AGY_ERROR: {"meta":{"inner":[{"response":"HTTP 429"},',
    ):
        with pytest.raises(CliBackendError) as exc_ma:
            _p("", bad_meta_arr, 1)
        assert not isinstance(exc_ma.value, CliRetryableError), bad_meta_arr
        assert "HTTP 429" not in str(exc_ma.value)

    # 4. R20-P1-A10 `AGY_ERROR: {"response":"cut\ntransport: print_timeout` preserves next-line signal.
    with pytest.raises(CliBackendError) as exc_a10_ae:
        _p(r_429, 'AGY_ERROR: {"response":"cut\ntransport: print_timeout', 1)
    assert not isinstance(exc_a10_ae.value, CliRetryableError)
    assert "print_timeout" in str(exc_a10_ae.value)

    # 5. 5000-digit integer ValueError (sys.int_max_str_digits) never escapes raw_decode sites.
    huge_digits = "9" * 5000
    for huge_so, huge_se, huge_rc in (
        ('{"cut": 1\n{"a": ' + huge_digits + "}", "", 1),
        ('["cut"\n{"a": ' + huge_digits + "}", "", 1),
        (s_ok, 'AGY_ERROR: {"detail":[' + huge_digits + ',"print_timeout', 0),
    ):
        with pytest.raises(CliBackendError) as exc_huge:
            _p(huge_so, huge_se, huge_rc)
        assert not isinstance(exc_huge.value, CliRetryableError)


def test_agy_r22_pragmatic_p1_regressions(tmp_path: Path) -> None:
    """R22 pragmatic P1 regressions: P1-R2, P1-A2, P1-A3, P1-A4, and P1-A5."""
    from co_scientist.llm.retry import (
        CliBackendError,
        CliRetryableError,
        CliRetryPolicy,
        backoff_seconds,
    )

    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.27')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)
    cap_txt = tmp_path / "r22_txt"
    cap_txt.mkdir()
    (cap_txt / "_agy_mode.json").write_text(json.dumps({"mode": "text"}), encoding="utf-8")
    cap_stream = tmp_path / "r22_stream"
    cap_stream.mkdir()
    (cap_stream / "_agy_mode.json").write_text(
        json.dumps({"mode": "text", "stream_json": True}), encoding="utf-8"
    )

    def _p(
        stdout: str, stderr: str = "", rc: int = 3, *, stream: bool = False
    ) -> Any:
        return provider.parse_outcome(
            stdout=stdout,
            stderr=stderr,
            returncode=rc,
            capture_dir=cap_stream if stream else cap_txt,
        )

    # ------------------------------------------------------------------
    # P1-R2: Native `agy 1.5.27` fields (`short_error`, `error_code`, `code_kind`)
    # ------------------------------------------------------------------
    with pytest.raises(CliRetryableError):
        _p(
            "",
            'AGY_ERROR:\n{"short_error":"Internal server error","status":"INTERNAL","error_code":500,"code_kind":"http",',
            3,
        )

    with pytest.raises(CliBackendError) as exc_r2_pt:
        _p(
            '{"status":"SUCCESS","response":"partial"}',
            'AGY_ERROR: {"short_error":"print timeout after 1ms with the turn still in progress; the response is partial",',
            0,
        )
    assert not isinstance(exc_r2_pt.value, CliRetryableError), str(exc_r2_pt.value)

    # Mid-string truncated `short_error` print timeout also fails closed as terminal.
    with pytest.raises(CliBackendError) as exc_r2_pt_mid:
        _p(
            '{"status":"SUCCESS","response":"partial"}',
            'AGY_ERROR: {"short_error":"print timeout after 1ms with',
            0,
        )
    assert not isinstance(exc_r2_pt_mid.value, CliRetryableError)

    with pytest.raises(CliRetryableError) as exc_r2_429:
        _p(
            '{"status":"SUCCESS","response":"partial"}',
            'AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429)",',
            0,
        )
    assert (
        backoff_seconds(1, str(exc_r2_429.value), CliRetryPolicy(), jitter=1) == 30.0
    )

    with pytest.raises(CliBackendError) as exc_r2_401:
        _p(
            "",
            'AGY_ERROR: {"short_error":"Auth failed after 503","error_code":401,"code_kind":"http"}',
            3,
        )
    assert not isinstance(exc_r2_401.value, CliRetryableError), str(exc_r2_401.value)

    with pytest.raises(CliRetryableError):
        _p(
            "",
            'AGY_ERROR: {"short_error":"Backend error","error_code":14,"code_kind":"grpc"}',
            3,
        )

    # All 10 canonical gRPC integer status codes via `(error_code, code_kind="grpc")`.
    for grpc_code in (4, 8, 13, 14):
        with pytest.raises(CliRetryableError) as exc_grpc_ret:
            _p(
                "",
                json.dumps(
                    {
                        "short_error": "Transient gRPC failure",
                        "error_code": grpc_code,
                        "code_kind": "grpc",
                    }
                ),
                3,
            )
        if grpc_code == 8:
            assert (
                backoff_seconds(1, str(exc_grpc_ret.value), CliRetryPolicy(), jitter=1)
                == 30.0
            )
    for grpc_code in (3, 5, 7, 9, 12, 16):
        with pytest.raises(CliBackendError) as exc_grpc_term:
            _p(
                "",
                'AGY_ERROR: '
                + json.dumps(
                    {
                        "short_error": "Failed after 503",
                        "error_code": grpc_code,
                        "code_kind": "grpc",
                    }
                ),
                3,
            )
        assert not isinstance(exc_grpc_term.value, CliRetryableError), grpc_code

    # ------------------------------------------------------------------
    # P1-A2: Anchored `[agy] print timeout after ...` stderr line with exit 0 SUCCESS
    # ------------------------------------------------------------------
    pt_stderr = "[agy] print timeout after 1m0s with turn in progress; returning partial output\n"
    for so_a2, is_stream_a2 in (
        ('{"status":"SUCCESS","response":""}', False),
        ('{"status":"SUCCESS","response":"partial answer"}', False),
        ('{"event":"result","result":{"status":"SUCCESS","response":"partial answer"}}\n', True),
    ):
        with pytest.raises(CliBackendError) as exc_a2:
            _p(so_a2, pt_stderr, 0, stream=is_stream_a2)
        assert not isinstance(exc_a2.value, CliRetryableError), (so_a2, str(exc_a2.value))

    # Non-anchored mid-line mention and benign info JSON log MUST NOT trigger false timeout.
    assert (
        _p(
            '{"status":"SUCCESS","response":"ok"}',
            "note: [agy] print timeout after 1m0s is documented\n",
            0,
        ).text
        == "ok"
    )
    assert (
        _p(
            '{"status":"SUCCESS","response":"ok"}',
            '{"level":"info","msg":"sample\\n[agy] print timeout after 1m0s"}\n',
            0,
        ).text
        == "ok"
    )

    # ------------------------------------------------------------------
    # P1-A3: Go CamelCase gRPC errors (`rpc error: code = ...`)
    # ------------------------------------------------------------------
    with pytest.raises(CliRetryableError):
        _p(
            "",
            "AGY_ERROR: rpc error: code = DeadlineExceeded desc = context deadline exceeded",
            3,
        )
    with pytest.raises(CliRetryableError):
        _p("", "rpc error: code = Unavailable desc = transport is closing", 3)

    # Terminal PermissionDenied MUST NOT retry on "503" in `desc` across bare, AGY_ERROR, and payload.
    for so_pd, se_pd in (
        ("", "rpc error: code = PermissionDenied desc = failed after 503"),
        ("", "AGY_ERROR: rpc error: code = PermissionDenied desc = failed after 503"),
        (
            '{"status":"ERROR","error":"rpc error: code = PermissionDenied desc = failed after 503"}',
            "",
        ),
    ):
        with pytest.raises(CliBackendError) as exc_pd:
            _p(so_pd, se_pd, 3)
        assert not isinstance(exc_pd.value, CliRetryableError), (so_pd, se_pd)

    for go_name in ("DeadlineExceeded", "Unavailable", "ResourceExhausted", "Internal"):
        with pytest.raises(CliRetryableError):
            _p("", f"rpc error: code = {go_name} desc = transient failure", 3)
    for go_name in (
        "InvalidArgument",
        "Unauthenticated",
        "PermissionDenied",
        "NotFound",
        "FailedPrecondition",
        "Unimplemented",
    ):
        with pytest.raises(CliBackendError) as exc_go_term:
            _p("", f"rpc error: code = {go_name} desc = failed after 503", 3)
        assert not isinstance(exc_go_term.value, CliRetryableError), go_name

    # ------------------------------------------------------------------
    # P1-A4: Go HTTP transport `Post "...": EOF` and `dial tcp ...: i/o timeout`
    # ------------------------------------------------------------------
    for transport_so in (
        '{"status":"ERROR","error":"request failed: Post \\"https://upstream.example/streamGenerateContent\\": EOF"}',
        '{"status":"ERROR","error":"request failed: Get \\"https://upstream.example/models\\": unexpected EOF"}',
        '{"status":"ERROR","error":{"message":"Post \\"https://upstream.example/streamGenerateContent\\": EOF"}}',
        '{"status":"ERROR","error":"dial tcp 142.250.1.1:443: i/o timeout"}',
        '{"status":"ERROR","error":"dial tcp [2607:f8b0:4005:80b::200e]:443: i/o timeout"}',
    ):
        with pytest.raises(CliRetryableError):
            _p(transport_so, "", 3)

    # Explicit `retryable: false` and terminal client code still win over transport text.
    for term_transport_so in (
        '{"status":"ERROR","retryable":false,"error":"dial tcp 142.250.1.1:443: i/o timeout"}',
        '{"status":"ERROR","code":401,"error":"Post \\"https://upstream.example/streamGenerateContent\\": EOF"}',
    ):
        with pytest.raises(CliBackendError) as exc_t_term:
            _p(term_transport_so, "", 3)
        assert not isinstance(exc_t_term.value, CliRetryableError), term_transport_so

    # ------------------------------------------------------------------
    # P1-A5: Verbatim Gemini API HTTP 500 `INTERNAL` JSON
    # ------------------------------------------------------------------
    gemini_500 = (
        '{"error":{"code":500,"status":"INTERNAL",'
        '"message":"An internal error has occurred. Please retry."}}'
    )
    with pytest.raises(CliRetryableError):
        _p(gemini_500, "", 3)
    with pytest.raises(CliRetryableError):
        _p("", f"AGY_ERROR: {gemini_500}", 3)
    with pytest.raises(CliBackendError) as exc_500_nr:
        _p(
            '{"error":{"code":500,"status":"INTERNAL","retryable":false,"message":"An internal error has occurred."}}',
            "",
            3,
        )
    assert not isinstance(exc_500_nr.value, CliRetryableError)

    # Preservation of test_agy_backend.py:3784 non-result tail `{"code":500,"ok":false}` non-hijack.
    with pytest.raises(CliRetryableError) as exc_no_hijack_500:
        _p('{"status":"ERROR","code":429}\n{"code":500,"ok":false}\ncleanup', "", 1)
    assert (
        backoff_seconds(1, str(exc_no_hijack_500.value), CliRetryPolicy(), jitter=1)
        == 30.0
    )

    # ------------------------------------------------------------------
    # Review-hardened regressions across P1-R2, P1-A3, P1-A4, and P1-A5
    # ------------------------------------------------------------------
    # Terminal gRPC `error_code` (16 = UNAUTHENTICATED) overrides transient `status: INTERNAL`.
    with pytest.raises(CliBackendError) as exc_grpc16_override:
        _p(
            "",
            'AGY_ERROR: {"status":"INTERNAL","error_code":16,"code_kind":"grpc","short_error":"auth"}',
            3,
        )
    assert not isinstance(exc_grpc16_override.value, CliRetryableError)

    # Native `short_error` JSON dicts strip `response` prose so 503/429 inside `response` never retries.
    for resp_leak_err in (
        '{"short_error":"custom client failure","response":"HTTP 503 Service Unavailable"}',
        '{"short_error":"bad schema","response":"429 RESOURCE_EXHAUSTED"}',
    ):
        with pytest.raises(CliBackendError) as exc_resp_strip:
            _p("", resp_leak_err, 3)
        assert not isinstance(exc_resp_strip.value, CliRetryableError), resp_leak_err

    # Bare stderr `rpc error: code = ResourceExhausted` receives 30.0s rate-limit backoff.
    with pytest.raises(CliRetryableError) as exc_bare_rl:
        _p("", "rpc error: code = ResourceExhausted desc = quota limit reached", 3)
    assert (
        backoff_seconds(1, str(exc_bare_rl.value), CliRetryPolicy(), jitter=1) == 30.0
    ), str(exc_bare_rl.value)

    # Bare stderr `rpc error: code = DeadlineExceeded` with exit-0 empty SUCCESS fails as retryable.
    with pytest.raises(CliRetryableError):
        _p(
            '{"status":"SUCCESS","response":""}',
            "rpc error: code = DeadlineExceeded desc = context deadline exceeded",
            0,
        )

    # Long bare stderr (>800 chars) preserves Go RPC and Go HTTP transport signals past truncation.
    for mid_line in (
        "rpc error: code = Unavailable desc = transport is closing",
        'Post "https://upstream.example/streamGenerateContent": EOF',
        "dial tcp 142.250.1.1:443: i/o timeout",
    ):
        with pytest.raises(CliRetryableError):
            _p("", f"{'x' * 600}\n{mid_line}\n{'y' * 600}", 3)
    with pytest.raises(CliBackendError) as exc_long_pd:
        _p("", f"503 transient\n{'x' * 600}\nrpc error: code = PermissionDenied desc = denied\n", 3)
    assert not isinstance(exc_long_pd.value, CliRetryableError)

    # Long `dial tcp` DNS lookup (>160 chars) remains retryable in O(N).
    long_host = "a" * 180 + ".example.com"
    with pytest.raises(CliRetryableError):
        _p(
            json.dumps(
                {
                    "status": "ERROR",
                    "error": f"dial tcp: lookup {long_host} on 127.0.0.53:53: i/o timeout",
                }
            ),
            "",
            3,
        )

    # Plain-text `AGY_ERROR: HTTP 500 Internal error` is retryable.
    with pytest.raises(CliRetryableError):
        _p("", "AGY_ERROR: HTTP 500 Internal error", 3)


def test_r23_p1_internal_promotion_print_timeout_and_nested_rpc(tmp_path: Path) -> None:
    """R23 P1 regressions: INTERNAL sub-meta/error_code promotion, raw-stderr print-timeout anchoring, and nested Go RPC status."""
    from co_scientist.llm.cli_backend.agy import _val_has_print_timeout
    from co_scientist.llm.retry import (
        CliBackendError,
        CliRetryableError,
        CliRetryPolicy,
        backoff_seconds,
    )

    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.27')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)
    cap_txt = tmp_path / "r23_txt"
    cap_txt.mkdir()
    (cap_txt / "_agy_mode.json").write_text(json.dumps({"mode": "text"}), encoding="utf-8")
    cap_stream = tmp_path / "r23_stream"
    cap_stream.mkdir()
    (cap_stream / "_agy_mode.json").write_text(
        json.dumps({"mode": "text", "stream_json": True}), encoding="utf-8"
    )

    def _p(
        stdout: str, stderr: str = "", rc: int = 3, *, stream: bool = False
    ) -> Any:
        return provider.parse_outcome(
            stdout=stdout,
            stderr=stderr,
            returncode=rc,
            capture_dir=cap_stream if stream else cap_txt,
        )

    # ------------------------------------------------------------------
    # P1-2: INTERNAL wrapper status promotes terminal & rate-limit sub-meta / error_code
    # ------------------------------------------------------------------
    for se_term in (
        'AGY_ERROR: {"status":"INTERNAL","short_error":"rpc error: code = PermissionDenied desc = access denied"}',
        'AGY_ERROR: {"status":"INTERNAL","message":"rpc error: code = PermissionDenied desc = access denied"}',
        'AGY_ERROR: {"status":"INTERNAL","short_error":"HTTP 401 Unauthorized"}',
        'AGY_ERROR: {"status":"INTERNAL","error_code":401,"code_kind":"http","short_error":"unauthorized"}',
        'AGY_ERROR: {"status":"INTERNAL","error_code":16,"code_kind":"grpc","short_error":"unauthenticated"}',
        'AGY_ERROR: {"code":500,"status":"INTERNAL","short_error":"rpc error: code = PermissionDenied desc = denied"}',
        'AGY_ERROR: {"code":500,"status":"INTERNAL","short_error":"HTTP 401 Unauthorized"}',
        'AGY_ERROR: {"status":"INTERNAL","error_code":500,"code_kind":"http","short_error":"rpc error: code = PermissionDenied desc = denied"}',
        'AGY_ERROR: {"code":500,"status":"INTERNAL","error_code":401,"code_kind":"http"}',
    ):
        with pytest.raises(CliBackendError) as exc_p2_term:
            _p("", se_term, 1)
        assert not isinstance(exc_p2_term.value, CliRetryableError), (
            se_term,
            str(exc_p2_term.value),
        )

    for se_rl in (
        'AGY_ERROR: {"status":"INTERNAL","error_code":8,"code_kind":"grpc","short_error":"rpc error: code = ResourceExhausted desc = quota"}',
        'AGY_ERROR: {"status":"INTERNAL","error_code":8,"code_kind":"grpc","short_error":"rpc error: code = ResourceExhausted desc = quota',
        'AGY_ERROR: {"status":"INTERNAL","short_error":"rpc error: code = ResourceExhausted desc = quota"}',
        'AGY_ERROR: {"code":500,"status":"INTERNAL","short_error":"rpc error: code = ResourceExhausted desc = quota"}',
        'AGY_ERROR: {"code":500,"status":"INTERNAL","error_code":429,"code_kind":"http"}',
    ):
        with pytest.raises(CliRetryableError) as exc_p2_rl:
            _p("", se_rl, 3)
        assert (
            backoff_seconds(1, str(exc_p2_rl.value), CliRetryPolicy(), jitter=1)
            == 30.0
        ), (se_rl, str(exc_p2_rl.value))

    # Negative control: verbatim Gemini 500 INTERNAL remains retryable.
    with pytest.raises(CliRetryableError):
        _p(
            '{"error":{"code":500,"status":"INTERNAL","message":"An internal error has occurred. Please retry."}}',
            "",
            3,
        )

    # ------------------------------------------------------------------
    # P1-3: Unanchored raw stderr `print timeout after` mentions never hijack retryable faults
    # ------------------------------------------------------------------
    for so_p3, se_p3, rc_p3, stream_p3 in (
        (
            '{"status":"SUCCESS","response":"partial"}',
            'level=info msg="previous stderr: [agy] print timeout after 60s"\nAGY_ERROR: {"code":503,"status":"UNAVAILABLE"}',
            0,
            False,
        ),
        (
            '{"event":"result","result":{"status":"SUCCESS","response":"partial"}}\n',
            'level=info msg="previous stderr: [agy] print timeout after 60s"\nAGY_ERROR: {"code":503,"status":"UNAVAILABLE"}',
            0,
            True,
        ),
        (
            "",
            'level=info msg="previous stderr: [agy] print timeout after 60s"\nAGY_ERROR: {"code":503,"status":"UNAVAILABLE"}',
            3,
            False,
        ),
        (
            '{"status":"SUCCESS","response":"partial"}',
            'note: [agy] print timeout after 1m0s is documented\nAGY_ERROR: {"code":503,"status":"UNAVAILABLE"}',
            0,
            False,
        ),
        (
            "",
            'note: [agy] print timeout after 1m0s is documented\nAGY_ERROR: {"code":503,"status":"UNAVAILABLE"}',
            3,
            False,
        ),
        (
            "",
            'note: previous run hit print timeout after 30s\nPost "https://api.example.com": EOF',
            1,
            False,
        ),
        (
            '{"status":"SUCCESS","response":"partial"}',
            '{"ts":"2026-01-01","source":"docs"} [agy] print timeout after 1m0s is documented\nAGY_ERROR: {"code":503,"status":"UNAVAILABLE"}',
            0,
            False,
        ),
        (
            "",
            '{"ts":"2026-01-01","source":"docs"} [agy] print timeout after 1m0s is documented\nAGY_ERROR: {"code":503,"status":"UNAVAILABLE"}',
            3,
            False,
        ),
        (
            '{"status":"SUCCESS","response":"partial"}',
            '{"level":"info","msg":"hi"} [agy] print timeout after 1m0s\nAGY_ERROR: {"code":503,"status":"UNAVAILABLE"}',
            0,
            False,
        ),
        (
            "",
            '{"level":"info","msg":"hi"} [agy] print timeout after 1m0s\nAGY_ERROR: {"code":503,"status":"UNAVAILABLE"}',
            3,
            False,
        ),
    ):
        with pytest.raises(CliRetryableError):
            _p(so_p3, se_p3, rc_p3, stream=stream_p3)

    # Positive controls: anchored stderr `[agy] print timeout after` and structured `short_error` stay terminal.
    for so_pt_ok in (
        '{"status":"SUCCESS","response":""}',
        '{"status":"SUCCESS","response":"partial"}',
    ):
        for se_pt_anch in (
            "[agy] print timeout after 1m0s with turn in progress; returning partial output\n",
            '{"level":"info","msg":"hi"}\n[agy] print timeout after 1m0s with turn in progress\n',
        ):
            with pytest.raises(CliBackendError) as exc_pt_anch:
                _p(so_pt_ok, se_pt_anch, 0)
            assert not isinstance(exc_pt_anch.value, CliRetryableError), (so_pt_ok, se_pt_anch)

    for se_pt_struct in (
        'AGY_ERROR: {"short_error":"print timeout after 1ms with the turn still in progress; the response is partial"}',
        'AGY_ERROR: {"short_error":"print timeout after 1ms with the turn still in progress; the response is partial",',
    ):
        with pytest.raises(CliBackendError) as exc_pt_struct:
            _p('{"status":"SUCCESS","response":"partial"}', se_pt_struct, 0)
        assert not isinstance(exc_pt_struct.value, CliRetryableError), se_pt_struct

    assert _val_has_print_timeout({"short_error": "print timeout after 1ms"}) is True
    assert _val_has_print_timeout({"response": "print timeout after 1ms"}) is False

    # ------------------------------------------------------------------
    # P1-5: Nested Go `rpc error: code = ...` keeps outermost status on last matching line
    # ------------------------------------------------------------------
    nested_rpc = (
        "rpc error: code = PermissionDenied desc = authorization check failed: "
        "rpc error: code = Unavailable desc = policy service unavailable"
    )
    for se_p5 in (
        nested_rpc,
        f'AGY_ERROR: {{"status":"ERROR","short_error":"{nested_rpc}"}}',
    ):
        with pytest.raises(CliBackendError) as exc_p5:
            _p("", se_p5, 1)
        assert not isinstance(exc_p5.value, CliRetryableError), (se_p5, str(exc_p5.value))

    # Positive control: multi-line stderr still uses the last matching line (`Unavailable`).
    with pytest.raises(CliRetryableError):
        _p(
            "",
            "rpc error: code = PermissionDenied desc = earlier attempt\n"
            "rpc error: code = Unavailable desc = later attempt",
            1,
        )


def test_r24_internal_rpc_promotion_and_stdout_print_timeout_anchor(
    tmp_path: Path,
) -> None:
    """Round 24 A1/A2: promote past Go `Internal` RPC wrappers and anchor `stdout_diag` print-timeout."""
    from co_scientist.llm.cli_backend.agy import _extract_go_rpc_status
    from co_scientist.llm.retry import (
        CliBackendError,
        CliRetryableError,
        CliRetryPolicy,
        backoff_seconds,
    )

    fake_bin = _make_fake_agy(tmp_path, "import sys\nprint('1.5.27')\n")
    cfg = Config()
    cfg.llm.provider = "agy_cli"
    cfg.llm.agy_cli.binary = str(fake_bin)
    budget = TokenBudget(cfg=cfg, budget_tokens=100_000, budget_usd=5.0)
    provider = AgyCliProvider(cfg, db=None, budget=budget)
    cap_txt = tmp_path / "r24_txt"
    cap_txt.mkdir()
    (cap_txt / "_agy_mode.json").write_text(
        json.dumps({"mode": "text"}), encoding="utf-8"
    )
    cap_stream = tmp_path / "r24_stream"
    cap_stream.mkdir()
    (cap_stream / "_agy_mode.json").write_text(
        json.dumps({"mode": "text", "stream_json": True}), encoding="utf-8"
    )

    def _p(
        stdout: str, stderr: str = "", rc: int = 1, *, stream: bool = False
    ) -> Any:
        return provider.parse_outcome(
            stdout=stdout,
            stderr=stderr,
            returncode=rc,
            capture_dir=cap_stream if stream else cap_txt,
        )

    # ------------------------------------------------------------------
    # A1: `_extract_go_rpc_status` promotes past `INTERNAL` wrappers on the same line
    # ------------------------------------------------------------------
    assert (
        _extract_go_rpc_status(
            "rpc error: code = Internal desc = failed: "
            "rpc error: code = DeadlineExceeded desc = context deadline exceeded"
        )
        == "DEADLINE_EXCEEDED"
    )
    assert (
        _extract_go_rpc_status(
            "rpc error: code = Internal desc = failed: "
            "rpc error: code = PermissionDenied desc = access denied"
        )
        == "PERMISSION_DENIED"
    )
    assert (
        _extract_go_rpc_status(
            "rpc error: code = Internal desc = failed: "
            "rpc error: code = Internal desc = nested: "
            "rpc error: code = Unauthenticated desc = bad credentials"
        )
        == "UNAUTHENTICATED"
    )
    assert (
        _extract_go_rpc_status(
            "rpc error: code = Internal desc = failed: "
            "rpc error: code = InvalidArgument desc = bad schema"
        )
        == "INVALID_ARGUMENT"
    )
    assert (
        _extract_go_rpc_status(
            "rpc error: code = Internal desc = failed: "
            "rpc error: code = ResourceExhausted desc = quota exceeded"
        )
        == "RESOURCE_EXHAUSTED"
    )
    assert (
        _extract_go_rpc_status(
            "rpc error: code = Internal desc = failed: "
            "rpc error: code = Unavailable desc = downstream unavailable"
        )
        == "UNAVAILABLE"
    )
    # Negative controls: non-INTERNAL outer status stays authoritative; lone INTERNAL stays INTERNAL.
    assert (
        _extract_go_rpc_status(
            "rpc error: code = PermissionDenied desc = failed: "
            "rpc error: code = Unavailable desc = policy down"
        )
        == "PERMISSION_DENIED"
    )
    assert (
        _extract_go_rpc_status("rpc error: code = Internal desc = backend failure")
        == "INTERNAL"
    )

    # A1 (P0): exit-0 empty SUCCESS with `Internal -> DeadlineExceeded` MUST NOT return empty SUCCESS.
    nested_de = (
        "rpc error: code = Internal desc = failed: "
        "rpc error: code = DeadlineExceeded desc = upstream timeout"
    )
    with pytest.raises(CliRetryableError):
        _p('{"status":"SUCCESS","response":""}', nested_de, 0, stream=False)
    with pytest.raises(CliRetryableError):
        _p(
            '{"event":"result","result":{"status":"SUCCESS","response":""}}\n',
            nested_de,
            0,
            stream=True,
        )

    # A1 (P1): `Internal` wrapping terminal client statuses MUST stay terminal (both raw & AGY_ERROR).
    for inner_code in ("PermissionDenied", "Unauthenticated", "InvalidArgument"):
        wrapped_term = (
            f"rpc error: code = Internal desc = failed: "
            f"rpc error: code = {inner_code} desc = rejected"
        )
        for se_a1 in (
            wrapped_term,
            f'AGY_ERROR: {{"status":"INTERNAL","code":500,"message":"{wrapped_term}"}}',
        ):
            with pytest.raises(CliBackendError) as exc_a1_term:
                _p("", se_a1, 1)
            assert not isinstance(exc_a1_term.value, CliRetryableError), (
                se_a1,
                str(exc_a1_term.value),
            )

    # A1 (P1): `Internal` wrapping `ResourceExhausted` MUST get R30 rate-limit backoff.
    wrapped_rl = (
        "rpc error: code = Internal desc = failed: "
        "rpc error: code = ResourceExhausted desc = quota exceeded"
    )
    for se_a1_rl in (
        wrapped_rl,
        f'AGY_ERROR: {{"status":"INTERNAL","code":500,"message":"{wrapped_rl}"}}',
    ):
        with pytest.raises(CliRetryableError) as exc_a1_rl:
            _p("", se_a1_rl, 1)
        assert (
            backoff_seconds(1, str(exc_a1_rl.value), CliRetryPolicy(), jitter=1) == 30.0
        ), (se_a1_rl, str(exc_a1_rl.value))

    # A1 negative control: `PermissionDenied -> Unavailable` remains terminal.
    with pytest.raises(CliBackendError) as exc_a1_neg:
        _p(
            "",
            "rpc error: code = PermissionDenied desc = failed: "
            "rpc error: code = Unavailable desc = downstream",
            1,
        )
    assert not isinstance(exc_a1_neg.value, CliRetryableError)

    # ------------------------------------------------------------------
    # A2: `stdout_diag` print-timeout detection anchors against `raw_stdout`
    # ------------------------------------------------------------------
    for stream_a2 in (False, True):
        for so_a2, rc_a2 in (
            (
                '{"level":"info","msg":"starting"} [agy] print timeout after 60s\n'
                "HTTP 503 Service Unavailable\n",
                1,
            ),
            (
                '{"level":"info","msg":"starting"} [agy] print timeout after 60s\n'
                'Post "https://cloudcode-pa.googleapis.com/v1": EOF\n',
                1,
            ),
            (
                '{"status":"SUCCESS","response":"partial\n'
                '{"level":"info","msg":"starting"} [agy] print timeout after 60s\n'
                'AGY_ERROR: {"code":503,"status":"UNAVAILABLE"}\n',
                1,
            ),
            (
                '{"status":"SUCCESS","response":"partial"}\n'
                '{"level":"info","msg":"starting"} [agy] print timeout after 60s\n'
                'AGY_ERROR: {"code":503,"status":"UNAVAILABLE"}\n',
                0,
            ),
        ):
            with pytest.raises(CliRetryableError):
                _p(so_a2, "", rc_a2, stream=stream_a2)

        # Positive controls: genuinely line-anchored `[agy] print timeout after` on raw stdout stays terminal.
        for so_a2_pt in (
            "[agy] print timeout after 60s\nHTTP 503 Service Unavailable\n",
            '{"level":"info","msg":"starting"}\n[agy] print timeout after 60s\nHTTP 503 Service Unavailable\n',
        ):
            with pytest.raises(CliBackendError) as exc_a2_pt:
                _p(so_a2_pt, "", 1, stream=stream_a2)
            assert not isinstance(exc_a2_pt.value, CliRetryableError), (
                stream_a2,
                so_a2_pt,
                str(exc_a2_pt.value),
            )
