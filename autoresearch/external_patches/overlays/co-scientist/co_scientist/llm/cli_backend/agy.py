"""Antigravity / Gemini CLI backend — `agy -p` on subscription auth.

Runs in driven tool-loop mode (`runs_own_loop = False`):
- Co-Scientist's in-process `ToolRegistry` dispatches literature/prior-idea tools
  and records `seen_urls` directly for citation verification.
- Each LLM turn invokes `agy --sandbox --disable-slash-commands --settings <deny-file>
  --output-format json --model <model> [--effort <effort>]` in an isolated temporary
  directory with metered API keys stripped from the environment and the 7 active local
  permission deny rules (`command(*)`, `read_file(*)`, `write_file(*)`, `read_url(*)`,
  `mcp(*)`, `execute_url(*)`, `download_url(*)`) enforced via session `--settings`
  (note: `search_web` is server-side and is not controlled by local permission rules).
- Structured tool calls and final `record_*` schemas are enforced natively via
  `--json-schema <file>` with Gemini function-declaration schema normalization.
"""

from __future__ import annotations

import contextlib
import copy
import json
import math
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from ...config import Config
from ..retry import CliBackendError, CliRetryableError, is_transient
from ..routing import effort_for_thinking_tokens
from ..types import (
    AgentCallSpec,
    CallContext,
    CaptureBundle,
    SynthMessage,
    TextBlock,
    ToolUseBlock,
    Usage,
)
from .base import AgentCliProvider, CliInvocation, CliOutcome
from .claude_code import _extract_json_object, build_system_prompt

MIN_VERSION = (1, 1, 8)
_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_NO_EFFORT_MODEL_RE = re.compile(
    r"(?:-(low|medium|high|xhigh|max)$|^gemini-pro-orchestrator(?:$|-))",
    re.I,
)
_PROMPT_FILE_THRESHOLD_BYTES = 520_000 if sys.platform == "darwin" else 95_000
_AGY_DENY_RULES: tuple[str, ...] = (
    "command(*)",
    "read_file(*)",
    "write_file(*)",
    "read_url(*)",
    "mcp(*)",
    "execute_url(*)",
    "download_url(*)",
)
_AGY_AUTH_FILES: tuple[str, ...] = (
    "antigravity-oauth-token",
    "oauth_creds.json",
    "gemini-credentials.json",
    "google_accounts.json",
    "installation_id",
)
_AGY_ERROR_PREFIX_RE = re.compile(r"AGY_ERROR[ \t]*:[ \t]*")
_AGY_ERROR_LINE_RE = re.compile(r"(?m)^[ \t]*AGY_ERROR[ \t]*:[ \t]*")
_LINE_AGY_ERROR_RE = re.compile(r"^[ \t]*(?:\[[^\]]{1,32}\][ \t]*)?AGY_ERROR[ \t]*:")
_AGY_ERROR_PLAIN_WARNING_RE = re.compile(r"^AGY_ERROR[ \t]*:[ \t]*WARNING\b", re.I)
_PLAIN_ERR_STATUS_RE = re.compile(
    r"(?<![a-z0-9_])("
    r"invalid_argument|unauthenticated|permission_denied|not_found|"
    r"failed_precondition|unimplemented|resource_exhausted|unavailable|deadline_exceeded"
    r")(?![a-z0-9_])",
    re.I,
)
_HTTP_CODES_ALT = r"400|401|403|404|422|429|502|503|504|529"
_HTTP_CODE_WITH_REASON_ALT = (
    r"400(?=(?:\s*:\s*|\s+)(?:bad\s+request|client\s+error)(?![a-z0-9_]))"
    r"|401(?=(?:\s*:\s*|\s+)(?:unauthorized|unauthenticated|client\s+error)(?![a-z0-9_]))"
    r"|403(?=(?:\s*:\s*|\s+)(?:forbidden|permission\s+denied|client\s+error)(?![a-z0-9_]))"
    r"|404(?=(?:\s*:\s*|\s+)(?:not\s+found|client\s+error)(?![a-z0-9_]))"
    r"|422(?=(?:\s*:\s*|\s+)(?:unprocessable|client\s+error)(?![a-z0-9_]))"
    r"|429(?=(?:\s*:\s*|\s+)(?:too\s+many\s+requests|rate\s+limit|client\s+error)(?![a-z0-9_]))"
    r"|502(?=(?:\s*:\s*|\s+)(?:bad\s+gateway|server\s+error)(?![a-z0-9_]))"
    r"|503(?=(?:\s*:\s*|\s+)(?:service\s+unavailable|overloaded|server\s+error)(?![a-z0-9_]))"
    r"|504(?=(?:\s*:\s*|\s+)(?:gateway\s+timeout|server\s+error)(?![a-z0-9_]))"
    r"|529(?=(?:\s*:\s*|\s+)(?:overloaded|server\s+error)(?![a-z0-9_]))"
)
_HTTP_UNIT_SUFFIX_NEG_LA = (
    r"(?!\s*(?:"
    r"ms|msec|msecs|millisecond|milliseconds|"
    r"s|sec|secs|second|seconds|"
    r"m|min|mins|minute|minutes|hr|hrs|hour|hours|"
    r"req|reqs|request|requests|rpm|qps|qpm|tpm|rps|"
    r"tok|toks|token|tokens|char|chars|byte|bytes|kb|mb|gb|tb|kib|mib|gib|"
    r"retry|retries|attempt|attempts|items|rows|lines|calls|queries|ops|"
    r"/\s*(?:s|sec|second|m|min|minute|hr|hour|day|req|request)"
    r")(?![a-z0-9_]))"
)
_STRONG_HTTP_CODE_RE = re.compile(
    rf"(?:"
    rf"(?<![a-z0-9_])http(?:/\d(?:\.\d)?)?\s+({_HTTP_CODES_ALT})"
    rf"|(?<![a-z0-9_])(?:http[\s_]*)?status(?:[\s_]*code)?\s*[:=]?\s*({_HTTP_CODES_ALT})"
    rf"|(?<![\w.,])({_HTTP_CODE_WITH_REASON_ALT})"
    rf"|^\s*({_HTTP_CODES_ALT})\s*$"
    rf")(?!\w)(?!\.\d)(?!/\d)"
    rf"{_HTTP_UNIT_SUFFIX_NEG_LA}",
    re.I,
)
_WEAK_HTTP_CODE_RE = re.compile(
    rf"(?:"
    rf"(?<![a-z0-9_])(?:error[\s_]*)?code\s*[:=]?\s*({_HTTP_CODES_ALT})"
    rf"|(?<![a-z0-9_])error\s*[:=]?\s*({_HTTP_CODES_ALT})"
    rf"|\(\s*({_HTTP_CODES_ALT})\s*\)"
    rf")(?!\w)(?!\.\d)(?!/\d)"
    rf"{_HTTP_UNIT_SUFFIX_NEG_LA}",
    re.I,
)
_PLAIN_WARNING_PREFIX_RE = re.compile(r"^(?:WARNING|WARN)\s*:", re.I)
_GENERIC_WRAPPER_STATUSES: frozenset[str] = frozenset(
    {"error", "failed", "failure", "timeout"}
)
_NON_ERROR_LOG_LEVELS: frozenset[str] = frozenset(
    {"trace", "debug", "info", "warn", "warning"}
)
_WARNING_FATAL_OUTER_KEYS: tuple[str, ...] = (
    "status",
    "code",
    "reason",
    "retryable",
    "message",
    "msg",
    "level",
    "severity",
)
_MAX_DIAG_DEPTH = 64
_ERROR_RESULT_DIAG_KEYS: tuple[str, ...] = (
    "status",
    "error",
    "detail",
    "details",
    "code",
    "reason",
    "retryable",
    "message",
    "msg",
    "finished_reason",
    "finish_reason",
)
_JSON_KEY_COLON_PREFIX_RE = re.compile(r'"\s*:\s*$')
_BRACKET_TAG_PREFIX_RE = re.compile(r"\s*\[[^\]]{1,32}\]\s*")
_TRANSIENT_ERR_STATUSES: frozenset[str] = frozenset(
    {"unavailable", "resource_exhausted", "deadline_exceeded"}
)
_TRANSIENT_ERR_REASONS: frozenset[str] = frozenset(
    {"rate_limit", "quota_exceeded", "overloaded"}
)
_TRANSIENT_ERR_CODES: frozenset[str] = frozenset({"429", "502", "503", "504", "529"})
_TERMINAL_CLIENT_ERR_STATUSES: frozenset[str] = frozenset(
    {
        "invalid_argument",
        "unauthenticated",
        "permission_denied",
        "not_found",
        "failed_precondition",
        "unimplemented",
    }
)
_TERMINAL_CLIENT_ERR_REASONS: frozenset[str] = frozenset(
    {"invalid_api_key", "auth_failed", "invalid_argument", "print_timeout"}
)
_TERMINAL_CLIENT_ERR_CODES: frozenset[str] = frozenset({"400", "401", "403", "404", "422"})
_AGY_RESULT_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {
        "status",
        "response",
        "structured_output",
        "error",
        "finished_reason",
        "finish_reason",
    }
)
_RATE_LIMIT_SIGNAL_RE = re.compile(
    r"resource_exhausted|rate[\s_]?limit|usage limit|quota[\s_]?exceeded|"
    r"too many requests|overloaded|(?<![\w.,])(?:429|529)(?!\w)",
    re.I,
)
_NON_PREFIX_STDERR_SIGNAL_RE = re.compile(
    r"resource_exhausted|rate[\s_]?limit|usage limit|quota[\s_]?exceeded|"
    r"too many requests|overloaded|deadline_exceeded|timed out|"
    r"internal server error|connection error|network error|socket hang up|"
    r"econnreset|etimedout|fetch failed|(?<![\w.,])(?:429|529|502|503|504)(?!\w)|"
    r"(?<![a-z0-9_])(?:invalid_argument|unauthenticated|permission_denied|not_found|"
    r"failed_precondition|unimplemented)(?![a-z0-9_])|"
    r"(?<![\w.,])(?:400|401|403|404|422)(?!\w)",
    re.I,
)
_STDERR_SIGNAL_RE = re.compile(
    r"agy_error|resource_exhausted|rate[\s_]?limit|usage limit|quota[\s_]?exceeded|"
    r"too many requests|overloaded|deadline_exceeded|timed out|"
    r"internal server error|connection error|network error|socket hang up|"
    r"econnreset|etimedout|fetch failed|(?<![\w.,])(?:429|529|502|503|504)(?!\w)",
    re.I,
)


def _extract_error_excerpt(text: str, max_chars: int = 400) -> str:
    """Keep high-signal error lines (e.g. AGY_ERROR / 429 / RESOURCE_EXHAUSTED) intact under truncation."""
    if len(text) <= max_chars:
        return text
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    signal_lines = [ln for ln in lines if _STDERR_SIGNAL_RE.search(ln)]
    if signal_lines:
        joined = " | ".join(signal_lines)
        if len(joined) <= max_chars:
            return joined
        rate_limit_lines = [ln for ln in signal_lines if _RATE_LIMIT_SIGNAL_RE.search(ln)]
        transient_lines = [ln for ln in signal_lines if is_transient(ln)]
        if rate_limit_lines:
            pick = rate_limit_lines[-1]
        elif transient_lines:
            pick = transient_lines[-1]
        else:
            pick = signal_lines[-1]
        if len(pick) <= max_chars:
            return pick
        m = (
            _RATE_LIMIT_SIGNAL_RE.search(pick)
            or _NON_PREFIX_STDERR_SIGNAL_RE.search(pick)
            or _STDERR_SIGNAL_RE.search(pick)
        )
        if m is not None:
            half = max_chars // 2
            start = max(0, min(m.start() - half, len(pick) - max_chars))
            return pick[start : start + max_chars]
        return pick[-max_chars:]
    half = max(1, (max_chars - 5) // 2)
    return f"{text[:half]} ... {text[-half:]}"


def _append_active_meta_summary(detail: str, meta: dict[str, Any] | None) -> str:
    """Ensure active structured `code`/`status`/`reason` survive excerpt truncation in error messages."""
    if not isinstance(meta, dict):
        return detail
    parts: list[str] = []
    status = meta.get("status")
    if isinstance(status, str):
        status_s = status.strip()
        if (
            status_s
            and _norm_err_identity(status_s) not in ("success", *_GENERIC_WRAPPER_STATUSES)
            and status_s.lower() not in detail.lower()
        ):
            parts.append(f"status={status_s}")
    code = meta.get("code")
    if code is not None and not isinstance(code, bool):
        code_s = _norm_err_code(code) or str(code).strip()
        if code_s and re.search(rf"(?<![\w.,]){re.escape(code_s)}(?!\w)", detail) is None:
            parts.append(f"code={code_s}")
    reason = meta.get("reason")
    if isinstance(reason, str):
        reason_s = reason.strip()
        reason_norm = _norm_err_identity(reason_s)
        if reason_s and reason_norm in _TRANSIENT_ERR_REASONS:
            if reason_s.lower() not in detail.lower():
                parts.append(f"reason={reason_s}")
            if reason_norm == "quota_exceeded" and "quota exceeded" not in detail.lower():
                parts.append("quota exceeded")
    if not parts:
        return detail
    return f"{detail} [{', '.join(parts)}]"


_AGY_KNOWN_RESULT_STATUSES: frozenset[str] = frozenset(
    {"SUCCESS", "ERROR", "FAILED", "FAILURE", "TIMEOUT"}
)
_NON_ERROR_RESULT_STATUSES: frozenset[str] = frozenset(
    {
        "SUCCESS",
        "SUCCEEDED",
        "OK",
        "READY",
        "HEALTHY",
        "DONE",
        "COMPLETE",
        "COMPLETED",
    }
)
_ERROR_RESULT_STATUSES: frozenset[str] = frozenset(
    {
        "ERROR",
        "FAILED",
        "FAILURE",
        "TIMEOUT",
        "INTERNAL",
        "ABORTED",
        "UNKNOWN",
        "DATA_LOSS",
        "CANCELLED",
        "OUT_OF_RANGE",
        "ALREADY_EXISTS",
    }
    | {s.upper() for s in (_TRANSIENT_ERR_STATUSES | _TERMINAL_CLIENT_ERR_STATUSES)}
)


def _is_agy_result_payload(obj: Any) -> bool:
    """Return True iff *obj* is a dict carrying a genuine non-empty `agy` result field."""
    if not isinstance(obj, dict) or not _AGY_RESULT_PAYLOAD_KEYS.intersection(obj):
        return False
    if "event" in obj:
        return False
    if str(obj.get("type") or "").strip().lower() == "error":
        return False
    has_level = "level" in obj or "severity" in obj
    if obj.get("structured_output") is not None:
        return True
    if not has_level:
        err_val = obj.get("error")
        if isinstance(err_val, str):
            if (
                err_val.strip()
                and not _is_warning_string(err_val)
                and not _is_non_error_log_only_err_meta({"error": err_val})
            ):
                return True
        elif isinstance(err_val, dict):
            if (
                err_val
                and not _is_non_error_log_only_err_meta(err_val)
                and _sanitize_diag_value(err_val) is not None
            ):
                return True
        elif isinstance(err_val, list):
            if (
                err_val
                and not _is_non_error_log_only_err_meta({"error": err_val})
                and _sanitize_diag_value(err_val) is not None
            ):
                return True
        elif err_val and not isinstance(err_val, bool):
            return True
        for fk in ("finished_reason", "finish_reason"):
            fval = obj.get(fk)
            if isinstance(fval, str) and fval.strip():
                return True
    status_val = obj.get("status")
    if isinstance(status_val, str) and status_val.strip():
        status_up = status_val.strip().upper()
        has_result_body = (
            isinstance(obj.get("response"), str)
            or isinstance(obj.get("usage"), dict)
            or (
                isinstance(obj.get("num_turns"), int)
                and not isinstance(obj.get("num_turns"), bool)
            )
        )
        if not has_level:
            if status_up in ("WARNING", "WARN"):
                return (
                    (
                        isinstance(obj.get("response"), str)
                        and bool(obj["response"].strip())
                    )
                    or isinstance(obj.get("usage"), dict)
                    or (
                        isinstance(obj.get("num_turns"), int)
                        and not isinstance(obj.get("num_turns"), bool)
                    )
                )
            return True
        # Structured log records with `"level"` (e.g. `{"level":"info","status":"ok","msg":...}`
        # or `{"level":"info","status":"SUCCESS","msg":"logger init"}`) must carry both a
        # canonical `agy` status and a genuine `agy` payload field.
        return status_up in _AGY_KNOWN_RESULT_STATUSES and has_result_body
    # Structured log records with `"level"` (e.g. `{"level":"debug","response":""}`)
    # must carry a strong `agy` envelope key above, never bare `"response"`.
    return not has_level and isinstance(obj.get("response"), str)


_AGY_SPLIT_ERROR_META_KEYS: frozenset[str] = frozenset(
    {"code", "reason", "retryable", "detail", "severity", "level"}
)
_AGY_SPLIT_ALLOWED_LEVELS: frozenset[str] = frozenset(
    {"warn", "warning", "error", "fatal", "critical"}
)


def _is_split_line_agy_error_json(
    obj: Any, *, allow_generic_error_status: bool = False
) -> bool:
    """Return True iff *obj* on the line after bare `AGY_ERROR:` is an error metadata body."""
    if not isinstance(obj, dict):
        return False
    if (
        "event" in obj
        or "response" in obj
        or "structured_output" in obj
        or "usage" in obj
        or "num_turns" in obj
        or "finished_reason" in obj
        or "finish_reason" in obj
    ):
        return False
    for lvl_key in ("level", "severity"):
        if lvl_key in obj:
            lvl_val = str(obj.get(lvl_key) or "").strip().lower()
            if lvl_val not in _AGY_SPLIT_ALLOWED_LEVELS:
                return False
    status_up = str(obj.get("status") or "").strip().upper()
    if status_up == "SUCCESS":
        return False
    if status_up in _AGY_KNOWN_RESULT_STATUSES:
        return allow_generic_error_status or bool(
            _AGY_SPLIT_ERROR_META_KEYS.intersection(obj)
        )
    return True


def _is_non_error_json_log(obj: Any) -> bool:
    """Return True iff *obj* is a structured non-error JSON log dict (`debug`/`info`/`warn`)."""
    if not isinstance(obj, dict):
        return False
    lvl = str(obj.get("level") or "").strip().lower()
    if lvl:
        return lvl in _NON_ERROR_LOG_LEVELS
    sev = str(obj.get("severity") or "").strip().lower()
    return bool(sev and sev in _NON_ERROR_LOG_LEVELS)


def _is_unclosed_brace_fragment(body: str) -> bool:
    """Return True iff *body* starts with `{` and leaves its opening `{` unclosed."""
    stripped = (body or "").strip()
    if not stripped.startswith("{"):
        return False
    depth = 0
    in_str = False
    esc = False
    for ch in stripped:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return False
    return depth > 0


_TRUNCATED_NON_ERROR_LOG_LEVEL_RE = re.compile(
    r'"(?:level|severity)"\s*:\s*"(?:trace|debug|info|warn|warning)"',
    re.I,
)


def _is_truncated_non_error_json_log(body: str) -> bool:
    """Return True iff *body* is an unclosed JSON fragment with a non-error `level`/`severity`."""
    return bool(
        _is_unclosed_brace_fragment(body)
        and _TRUNCATED_NON_ERROR_LOG_LEVEL_RE.search(body)
    )


def _find_truncated_json_span_end(
    text: str,
    brace_pos: int,
    decode_err_pos: int,
    decoder: json.JSONDecoder,
    *,
    stop_on_valid_col0_json: bool = True,
) -> int:
    """Find where a truncated/invalid `{...` JSON span ends without swallowing subsequent top-level records."""
    n = len(text)
    first_nl = text.find("\n", brace_pos)
    if first_nl == -1:
        return n
    # If the opening `{` already closed on the first line (e.g. `{not json} rate limit`),
    # treat it as a single line rather than swallowing subsequent lines.
    if not _is_unclosed_brace_fragment(text[brace_pos:first_nl]):
        return first_nl
    line_start = first_nl + 1
    while line_start < n:
        next_nl = text.find("\n", line_start)
        line_end = n if next_nl == -1 else next_nl
        line = text[line_start:line_end]
        if _LINE_AGY_ERROR_RE.match(line):
            return line_start - 1
        if (
            stop_on_valid_col0_json
            and line_start >= decode_err_pos
            and line.startswith("{")
        ):
            try:
                cand_obj, _cand_end = decoder.raw_decode(text, line_start)
            except json.JSONDecodeError:
                pass
            else:
                if isinstance(cand_obj, dict):
                    return line_start - 1
        if next_nl == -1:
            break
        line_start = next_nl + 1
    return n


def _read_agy_error_block(
    text: str,
    err_m: re.Match[str],
    decoder: json.JSONDecoder,
    *,
    stop_on_valid_col0_json: bool,
    allow_generic_error_status: bool,
) -> tuple[int, int, str, dict[str, Any] | None, int]:
    """Decode one `AGY_ERROR:` block (inline JSON, split-line JSON, truncated JSON, or plain line).

    Returns `(err_pos, end_pos, raw, parsed_dict, next_pos)`.
    """
    n = len(text)
    err_pos = err_m.start()
    after_colon = err_m.end()
    ws_pos = after_colon
    while ws_pos < n and text[ws_pos] in " \t":
        ws_pos += 1
    if ws_pos < n and text[ws_pos] == "{":
        try:
            obj, end_pos = decoder.raw_decode(text, ws_pos)
        except json.JSONDecodeError as exc:
            end_pos = _find_truncated_json_span_end(
                text,
                ws_pos,
                exc.pos,
                decoder,
                stop_on_valid_col0_json=stop_on_valid_col0_json,
            )
            raw = text[err_pos:end_pos].strip()
            next_pos = end_pos + 1 if (end_pos < n and text[end_pos] == "\n") else end_pos
            return err_pos, end_pos, raw, None, next_pos
        parsed_dict = obj if isinstance(obj, dict) else None
        raw = text[err_pos:end_pos].strip()
        return err_pos, end_pos, raw, parsed_dict, end_pos
    if ws_pos < n and text[ws_pos] == "[" and _can_start_json_container(text, ws_pos):
        try:
            arr_obj, end_pos = decoder.raw_decode(text, ws_pos)
        except json.JSONDecodeError:
            arr_obj = None
            end_pos = -1
        if isinstance(arr_obj, list):
            raw = text[err_pos:end_pos].strip()
            return err_pos, end_pos, raw, None, end_pos

    nl_ws = ws_pos
    if nl_ws < n and text[nl_ws] in "\r\n":
        while nl_ws < n and text[nl_ws] in " \t\r\n":
            nl_ws += 1
        if nl_ws < n and text[nl_ws] == "{":
            try:
                cand_obj, cand_end = decoder.raw_decode(text, nl_ws)
            except json.JSONDecodeError:
                cand_obj = None
                cand_end = -1
            if isinstance(cand_obj, dict) and _is_split_line_agy_error_json(
                cand_obj, allow_generic_error_status=allow_generic_error_status
            ):
                raw = text[err_pos:cand_end].strip()
                return err_pos, cand_end, raw, cand_obj, cand_end

    next_nl = text.find("\n", after_colon)
    end_pos = n if next_nl == -1 else next_nl
    raw = text[err_pos:end_pos].strip()
    next_pos = n if next_nl == -1 else next_nl + 1
    return err_pos, end_pos, raw, None, next_pos


def _scan_agy_stdout(
    text: str,
) -> list[tuple[str, int, int, str, dict[str, Any] | None]]:
    """Lex top-level `AGY_ERROR:` blocks, JSON dict objects, and truncated `{` spans chronologically."""
    if not text:
        return []
    decoder = json.JSONDecoder()
    tokens: list[tuple[str, int, int, str, dict[str, Any] | None]] = []
    pos = 0
    n = len(text)
    last_tok_end = -1
    while pos < n:
        err_m = _AGY_ERROR_PREFIX_RE.search(text, pos)
        err_pos = err_m.start() if err_m is not None else n
        brace_pos = text.find("{", pos)
        if brace_pos == -1:
            brace_pos = n
        if err_pos == n and brace_pos == n:
            break
        if err_pos < brace_pos:
            assert err_m is not None
            b_start, b_end, raw, parsed_dict, next_pos = _read_agy_error_block(
                text,
                err_m,
                decoder,
                stop_on_valid_col0_json=True,
                allow_generic_error_status=False,
            )
            tokens.append(("agy_error", b_start, b_end, raw, parsed_dict))
            pos = next_pos
            last_tok_end = b_end
            continue

        line_start = text.rfind("\n", 0, brace_pos) + 1
        prefix_start = (
            max(line_start, last_tok_end) if last_tok_end > line_start else line_start
        )
        line_prefix = text[prefix_start:brace_pos]
        if _JSON_KEY_COLON_PREFIX_RE.search(line_prefix):
            pos = brace_pos + 1
            continue
        try:
            obj, end_pos = decoder.raw_decode(text, brace_pos)
        except json.JSONDecodeError as exc:
            if not text[line_start:brace_pos].strip():
                end_pos = _find_truncated_json_span_end(
                    text, brace_pos, exc.pos, decoder, stop_on_valid_col0_json=True
                )
                tokens.append(
                    (
                        "truncated_json",
                        brace_pos,
                        end_pos,
                        text[brace_pos:end_pos].strip(),
                        None,
                    )
                )
                pos = end_pos + 1 if (end_pos < n and text[end_pos] == "\n") else end_pos
                last_tok_end = end_pos
            else:
                pos = brace_pos + 1
            continue
        if isinstance(obj, dict):
            tokens.append(("json", brace_pos, end_pos, text[brace_pos:end_pos], obj))
        pos = end_pos
        last_tok_end = end_pos
    return tokens


def _tail_has_only_ignorable_content(
    text: str,
    after_pos: int,
    trailing_tokens: list[tuple[str, int, int, str, dict[str, Any] | None]],
) -> bool:
    """Return True iff *text[after_pos:]* has only whitespace, top-level AGY_ERROR/JSON tokens, or `[tag]` prefixes before AGY_ERROR."""
    cursor = after_pos
    for kind, start, end, _raw, _obj in trailing_tokens:
        if kind == "truncated_json":
            return False
        gap = text[cursor:start]
        if gap.strip() and not (
            kind == "agy_error" and _BRACKET_TAG_PREFIX_RE.fullmatch(gap)
        ):
            return False
        cursor = end
    return not text[cursor:].strip()


def _same_line_tail_is_clean(
    text: str,
    after_pos: int,
    trailing_tokens: list[tuple[str, int, int, str, dict[str, Any] | None]],
) -> bool:
    """Return True iff text remaining on the same line after *after_pos* is whitespace or top-level AGY_ERROR/JSON."""
    next_nl = text.find("\n", after_pos)
    line_end = len(text) if next_nl == -1 else next_nl
    cursor = after_pos
    for kind, start, end, _raw, _obj in trailing_tokens:
        if start >= line_end:
            break
        if kind == "truncated_json":
            return False
        gap = text[cursor:start]
        if gap.strip() and not (
            kind == "agy_error" and _BRACKET_TAG_PREFIX_RE.fullmatch(gap)
        ):
            return False
        cursor = end
        if cursor >= line_end:
            return True
    return not text[cursor:line_end].strip()


def _same_line_prefix_is_clean(
    text: str,
    start: int,
    prior_tokens: list[tuple[str, int, int, str, dict[str, Any] | None]],
) -> bool:
    """Return True iff text before *start* on the same line is only whitespace or clean top-level tokens."""
    line_start = text.rfind("\n", 0, start) + 1
    same_line_toks = [
        tok for tok in prior_tokens if tok[2] > line_start and tok[1] < start
    ]
    cursor = line_start
    for kind, tok_start, tok_end, _raw, _obj in same_line_toks:
        if kind == "truncated_json":
            return False
        if tok_start > cursor:
            gap = text[cursor:tok_start]
            if gap.strip() and not (
                kind == "agy_error" and _BRACKET_TAG_PREFIX_RE.fullmatch(gap)
            ):
                return False
        cursor = max(cursor, tok_end)
    return not text[cursor:start].strip()


def _extract_agy_result_parts(
    stdout: str, *, require_stream_result: bool = False
) -> tuple[dict[str, Any] | None, str, str]:
    """Parse `--output-format json` or `stream-json` result payload plus chronological surrounding text.

    Returns `(payload, before_text, after_text)` where `before_text = stdout[:start]` and
    `after_text = stdout[end:]` preserve strict chronological order. Excludes `AGY_ERROR: {...}`
    diagnostic objects (including multiline nested examples) and non-result JSON log dicts.
    """
    if not stdout:
        return None, "", ""
    tokens = _scan_agy_stdout(stdout)
    # 1. Prefer the last top-level `stream-json` result envelope (`event == "result"`).
    for idx in range(len(tokens) - 1, -1, -1):
        kind, start, end, _raw, obj = tokens[idx]
        if kind != "json" or not isinstance(obj, dict):
            continue
        if (
            obj.get("event") == "result"
            and isinstance(obj.get("result"), dict)
            and "level" not in obj
            and "severity" not in obj
            and _same_line_prefix_is_clean(stdout, start, tokens[:idx])
        ):
            if _is_agy_result_payload(obj["result"]):
                trailing = tokens[idx + 1 :]
                if _same_line_tail_is_clean(stdout, end, trailing):
                    return obj["result"], stdout[:start], stdout[end:]
                return None, stdout, ""
            err_meta, _diag, _diag_obj = _extract_error_result_payload_diag(obj)
            if isinstance(err_meta, dict) and not _is_warning_only_err_meta(err_meta):
                return None, stdout, ""
    if require_stream_result:
        return None, stdout, ""
    # 2. JSON mode: pick the last top-level valid `agy` result payload whose trailing
    #    content consists only of whitespace, `AGY_ERROR:` blocks, or non-result JSON logs.
    for idx in range(len(tokens) - 1, -1, -1):
        kind, start, end, _raw, obj = tokens[idx]
        if kind != "json" or not isinstance(obj, dict):
            continue
        if (
            _is_agy_result_payload(obj)
            and _same_line_prefix_is_clean(stdout, start, tokens[:idx])
            and _tail_has_only_ignorable_content(stdout, end, tokens[idx + 1 :])
        ):
            return obj, stdout[:start], stdout[end:]
    return None, stdout, ""


def _extract_agy_result_payload(
    stdout: str, *, require_stream_result: bool = False
) -> dict[str, Any] | None:
    """Parse either `--output-format json` or `--output-format stream-json` output.

    Excludes `AGY_ERROR: {...}` diagnostic objects and non-result JSON logs so they
    are never mistaken for a successful or empty CLI result payload.
    """
    return _extract_agy_result_parts(
        stdout, require_stream_result=require_stream_result
    )[0]


def _is_warning_err_meta(meta: Any) -> bool:
    if not isinstance(meta, dict):
        return False
    status_up = str(meta.get("status") or "").strip().upper()
    if status_up:
        return status_up in ("WARNING", "WARN")
    return any(
        str(meta.get(k) or "").strip().upper() in ("WARNING", "WARN")
        for k in ("level", "severity")
    )


def _is_empty_diag_list(items: Any, *, depth: int = 0) -> bool:
    """Return True iff *items* is a list containing only `None`, empty strings, or empty diag lists."""
    if depth > _MAX_DIAG_DEPTH or not isinstance(items, list):
        return False
    for it in items:
        if it is None or (isinstance(it, str) and not it.strip()):
            continue
        if isinstance(it, list) and _is_empty_diag_list(it, depth=depth + 1):
            continue
        return False
    return True


def _is_warning_only_list(items: Any, *, depth: int = 0) -> bool:
    """Return True iff *items* is a list containing at least one warning entry and no real errors."""
    if depth > _MAX_DIAG_DEPTH or not isinstance(items, list) or not items:
        return False
    saw_warn = False
    for it in items:
        if it is None or (isinstance(it, str) and not it.strip()):
            continue
        if isinstance(it, list):
            if _is_empty_diag_list(it, depth=depth + 1):
                continue
            if not _is_warning_only_list(it, depth=depth + 1):
                return False
            saw_warn = True
        elif isinstance(it, dict):
            if not _is_warning_only_err_meta(it, depth=depth + 1):
                return False
            saw_warn = True
        elif isinstance(it, str):
            if not _is_warning_string(it, depth=depth + 1):
                return False
            saw_warn = True
        else:
            return False
    return saw_warn


def _is_warning_string(text: str, *, depth: int = 0) -> bool:
    """Return True iff *text* is a warning string or JSON-encoded warning-only dict/list."""
    if depth > _MAX_DIAG_DEPTH:
        return False
    s = (text or "").strip()
    if not s:
        return False
    if _AGY_ERROR_PLAIN_WARNING_RE.match(s) or _PLAIN_WARNING_PREFIX_RE.match(s):
        if _AGY_ERROR_PREFIX_RE.search(s, 1) is not None:
            return not _has_actionable_agy_error(
                _scan_agy_error_blocks(s, anchored=False), empty_output=False
            )
        return True
    if s.startswith("{") or s.startswith("["):
        try:
            parsed = json.loads(s)
        except json.JSONDecodeError:
            return False
        if isinstance(parsed, dict):
            return _is_warning_only_err_meta(parsed, depth=depth + 1)
        if isinstance(parsed, list):
            return _is_warning_only_list(parsed, depth=depth + 1)
    return False


def _is_warning_only_err_meta(meta: Any, *, depth: int = 0) -> bool:
    """Return True iff *meta* is a warning dict or wraps only nested warning `error`/`detail` dicts/lists/strings."""
    if depth > _MAX_DIAG_DEPTH or not isinstance(meta, dict):
        return False
    if _is_warning_err_meta(meta):
        return True
    for k in _WARNING_FATAL_OUTER_KEYS:
        v = meta.get(k)
        if v is not None and (not isinstance(v, str) or v.strip() != ""):
            return False
    nested_non_empty: list[Any] = []
    for nk in ("error", "detail", "details"):
        if nk not in meta:
            continue
        nv = meta.get(nk)
        if nv is None or (isinstance(nv, str) and not nv.strip()):
            continue
        if isinstance(nv, list) and _is_empty_diag_list(nv, depth=depth + 1):
            continue
        nested_non_empty.append(nv)
    if not nested_non_empty:
        return False
    return all(
        (isinstance(nv, dict) and _is_warning_only_err_meta(nv, depth=depth + 1))
        or (isinstance(nv, list) and _is_warning_only_list(nv, depth=depth + 1))
        or (isinstance(nv, str) and _is_warning_string(nv, depth=depth + 1))
        for nv in nested_non_empty
    )


def _can_start_json_container(text: str, pos: int) -> bool:
    """Fast O(1) prefix check rejecting obvious non-JSON `{tag}` / `[tag]` tokens."""
    n = len(text)
    ch = text[pos]
    j = pos + 1
    while j < n and text[j] in " \t\r\n":
        j += 1
    if j >= n:
        return False
    nxt = text[j]
    if ch == "{":
        return nxt in ('"', "}")
    if ch == "[":
        if nxt in ('"', "{", "[", "]", "-") or ("0" <= nxt <= "9"):
            return True
        if nxt == "t":
            return text.startswith("true", j)
        if nxt == "f":
            return text.startswith("false", j)
        if nxt == "n":
            return text.startswith("null", j)
        return False
    return False


def _scan_embedded_json_dicts(
    text: str, *, max_failed_attempts: int = 512
) -> list[tuple[int, int, dict[str, Any]]]:
    """Return `(start, end, obj)` for top-level JSON dicts embedded inside *text*."""
    if not text or "{" not in text:
        return []
    decoder = json.JSONDecoder()
    found: list[tuple[int, int, dict[str, Any]]] = []
    pos = 0
    n = len(text)
    failed = 0
    while pos < n and failed < max_failed_attempts:
        brace_pos = text.find("{", pos)
        if brace_pos == -1:
            break
        if not _can_start_json_container(text, brace_pos):
            pos = brace_pos + 1
            continue
        try:
            obj, end_pos = decoder.raw_decode(text, brace_pos)
        except json.JSONDecodeError:
            failed += 1
            pos = brace_pos + 1
            continue
        if isinstance(obj, dict):
            found.append((brace_pos, end_pos, obj))
        pos = end_pos
    return found


def _scan_embedded_json_containers(
    text: str, *, max_failed_attempts: int = 512
) -> list[tuple[int, int, dict[str, Any] | list[Any]]]:
    """Return `(start, end, obj)` for top-level JSON dicts and arrays embedded inside *text*."""
    if not text or ("{" not in text and "[" not in text):
        return []
    decoder = json.JSONDecoder()
    found: list[tuple[int, int, dict[str, Any] | list[Any]]] = []
    pos = 0
    n = len(text)
    failed_braces = 0
    failed_brackets = 0
    while pos < n:
        brace_pos = (
            text.find("{", pos) if failed_braces < max_failed_attempts else -1
        )
        bracket_pos = (
            text.find("[", pos) if failed_brackets < max_failed_attempts else -1
        )
        if brace_pos == -1 and bracket_pos == -1:
            break
        if brace_pos == -1 or (bracket_pos != -1 and bracket_pos < brace_pos):
            cand_pos = bracket_pos
            is_bracket = True
        else:
            cand_pos = brace_pos
            is_bracket = False
        if not _can_start_json_container(text, cand_pos):
            pos = cand_pos + 1
            continue
        try:
            obj, end_pos = decoder.raw_decode(text, cand_pos)
        except json.JSONDecodeError:
            if is_bracket:
                failed_brackets += 1
            else:
                failed_braces += 1
            pos = cand_pos + 1
            continue
        if isinstance(obj, (dict, list)):
            found.append((cand_pos, end_pos, obj))
        pos = end_pos
    return found


def _strip_non_error_log_text(text: str, *, depth: int = 0) -> str:
    """Remove warning/non-error-log `AGY_ERROR:` blocks and recursively sanitize embedded JSON logs."""
    s = (text or "").strip()
    if not s or depth > _MAX_DIAG_DEPTH:
        return s
    if "AGY_ERROR" in s:
        blocks = _scan_agy_error_blocks(s, anchored=False)
        if blocks:
            rem: list[str] = []
            cur = 0
            for b_start, b_end, b_raw, b_pd in blocks:
                is_log = (
                    isinstance(b_pd, dict)
                    and _is_non_error_log_only_err_meta(b_pd, depth=depth + 1)
                ) or (
                    b_pd is None
                    and (
                        _is_plain_warning_agy_error(b_raw)
                        or _is_non_error_log_string(
                            _agy_error_body(b_raw), depth=depth + 1
                        )
                    )
                )
                if is_log:
                    rem.append(s[cur:b_start])
                    cur = b_end
            if cur > 0:
                rem.append(s[cur:])
                s = "".join(rem).strip()
    if s and ("{" in s or "[" in s):
        embedded = _scan_embedded_json_containers(s)
        if embedded:
            rem_e: list[str] = []
            cur_e = 0
            changed = False
            for e_start, e_end, e_obj in embedded:
                if not e_obj:
                    continue
                sanitized = _sanitize_diag_value(e_obj, depth=depth + 1)
                if sanitized is None:
                    rem_e.append(s[cur_e:e_start])
                    cur_e = e_end
                    changed = True
                elif sanitized != e_obj:
                    rem_e.append(s[cur_e:e_start])
                    rem_e.append(json.dumps(sanitized, sort_keys=True))
                    cur_e = e_end
                    changed = True
            if changed:
                rem_e.append(s[cur_e:])
                s = "".join(rem_e).strip()
    return s


def _is_non_error_log_string(text: str, *, depth: int = 0) -> bool:
    """Return True iff *text* is a warning string or consists solely of non-error JSON/`AGY_ERROR:` log blocks."""
    if depth > _MAX_DIAG_DEPTH:
        return False
    s = (text or "").strip()
    if not s:
        return False
    if _is_warning_string(s, depth=depth):
        return True
    if "AGY_ERROR" in s or "{" in s or "[" in s:
        cleaned = _strip_non_error_log_text(s, depth=depth)
        if not cleaned:
            return True
    return False


def _sanitize_diag_value(val: Any, *, depth: int = 0) -> Any:
    """Strip warning/non-error-log subfields from an `error`/`detail` diagnostic value."""
    if val is None:
        return None
    if depth > _MAX_DIAG_DEPTH:
        return val
    if isinstance(val, bool):
        return val
    if isinstance(val, dict):
        if _is_non_error_log_only_err_meta(val, depth=depth):
            return None
        out: dict[str, Any] = {}
        for k, v in val.items():
            if k in ("error", "detail", "details"):
                sv = _sanitize_diag_value(v, depth=depth + 1)
                if sv is None or (isinstance(sv, str) and not sv.strip()):
                    continue
                out[k] = sv
            elif k in ("message", "msg") and isinstance(v, str):
                cleaned_m = _strip_non_error_log_text(v, depth=depth + 1)
                if cleaned_m:
                    out[k] = cleaned_m
            else:
                out[k] = v
        return out or None
    if isinstance(val, list):
        kept: list[Any] = []
        for item in val:
            si = _sanitize_diag_value(item, depth=depth + 1)
            if si is None or (isinstance(si, str) and not si.strip()):
                continue
            kept.append(si)
        return kept or None
    if isinstance(val, str):
        s = val.strip()
        if not s or _is_non_error_log_string(s, depth=depth):
            return None
        cleaned = _strip_non_error_log_text(s, depth=depth)
        return cleaned or None
    return val


def _is_non_error_log_list(items: Any, *, depth: int = 0) -> bool:
    """Return True iff *items* is a list containing at least one non-error log entry and no real errors."""
    if depth > _MAX_DIAG_DEPTH or not isinstance(items, list) or not items:
        return False
    saw_log = False
    for it in items:
        if it is None or (isinstance(it, str) and not it.strip()):
            continue
        if isinstance(it, list):
            if _is_empty_diag_list(it, depth=depth + 1):
                continue
            if not _is_non_error_log_list(it, depth=depth + 1):
                return False
            saw_log = True
        elif isinstance(it, dict):
            if not _is_non_error_log_only_err_meta(it, depth=depth + 1):
                return False
            saw_log = True
        elif isinstance(it, str):
            if not _is_non_error_log_string(it, depth=depth + 1):
                return False
            saw_log = True
        else:
            return False
    return saw_log


def _is_non_error_log_only_err_meta(meta: Any, *, depth: int = 0) -> bool:
    """Return True iff *meta* is a non-error log dict (`trace`/`debug`/`info`/`warn`) or wraps only such logs."""
    if depth > _MAX_DIAG_DEPTH or not isinstance(meta, dict):
        return False
    if _is_non_error_json_log(meta) or _is_warning_only_err_meta(meta, depth=depth):
        return True
    for k in _WARNING_FATAL_OUTER_KEYS:
        if k in ("message", "msg"):
            continue
        v = meta.get(k)
        if v is not None and (not isinstance(v, str) or v.strip() != ""):
            return False
    nested_non_empty: list[Any] = []
    for nk in ("error", "detail", "details", "message", "msg"):
        if nk not in meta:
            continue
        nv = meta.get(nk)
        if nv is None or (isinstance(nv, str) and not nv.strip()):
            continue
        if isinstance(nv, list) and _is_empty_diag_list(nv, depth=depth + 1):
            continue
        if nk in ("message", "msg") and not isinstance(nv, str):
            return False
        nested_non_empty.append(nv)
    if not nested_non_empty:
        return False
    for nv in nested_non_empty:
        if isinstance(nv, dict):
            if not _is_non_error_log_only_err_meta(nv, depth=depth + 1):
                return False
        elif isinstance(nv, list):
            if not _is_non_error_log_list(nv, depth=depth + 1):
                return False
        elif isinstance(nv, str):
            if not _is_non_error_log_string(nv, depth=depth + 1):
                return False
        else:
            return False
    return True


def _norm_err_identity(val: Any) -> str:
    if val is None or isinstance(val, bool):
        return ""
    return str(val).strip().lower()


def _norm_err_code(val: Any) -> str:
    if isinstance(val, float) and math.isfinite(val) and val.is_integer():
        return str(int(val))
    s = _norm_err_identity(val)
    if not s:
        return ""
    if s.isascii():
        num_part = s[1:] if s.startswith("+") else s
        if num_part.isdigit():
            trimmed = num_part.lstrip("0") or "0"
            if len(trimmed) <= 4:
                return trimmed
    return s


def _is_transient_err_identity(meta: dict[str, Any]) -> bool:
    if _is_terminal_client_err_identity(meta) or _is_print_timeout_meta(meta):
        return False
    return (
        _norm_err_identity(meta.get("status")) in _TRANSIENT_ERR_STATUSES
        or _norm_err_identity(meta.get("reason")) in _TRANSIENT_ERR_REASONS
        or _norm_err_code(meta.get("code")) in _TRANSIENT_ERR_CODES
    )


def _is_terminal_client_err_identity(meta: dict[str, Any]) -> bool:
    return (
        _norm_err_identity(meta.get("status")) in _TERMINAL_CLIENT_ERR_STATUSES
        or _norm_err_identity(meta.get("reason")) in _TERMINAL_CLIENT_ERR_REASONS
        or _norm_err_code(meta.get("code")) in _TERMINAL_CLIENT_ERR_CODES
    )


def _is_terminal_http_status_or_code(meta: dict[str, Any]) -> bool:
    return (
        _norm_err_identity(meta.get("status")) in _TERMINAL_CLIENT_ERR_STATUSES
        or _norm_err_code(meta.get("code")) in _TERMINAL_CLIENT_ERR_CODES
    )


def _err_meta_identities_conflict(
    base: dict[str, Any] | None,
    overlay: dict[str, Any] | None,
    *,
    same_object: bool = False,
) -> bool:
    if not isinstance(base, dict) or not isinstance(overlay, dict):
        return False
    for key in ("status", "reason", "code"):
        b_val = (
            _norm_err_code(base.get(key))
            if key == "code"
            else _norm_err_identity(base.get(key))
        )
        o_val = (
            _norm_err_code(overlay.get(key))
            if key == "code"
            else _norm_err_identity(overlay.get(key))
        )
        if key == "status":
            if b_val in _GENERIC_WRAPPER_STATUSES:
                b_val = ""
            if o_val in _GENERIC_WRAPPER_STATUSES:
                o_val = ""
        if b_val and o_val and b_val != o_val:
            return True
    if _is_transient_err_identity(base) and _is_terminal_client_err_identity(overlay):
        return True
    if _is_terminal_http_status_or_code(base) and _is_transient_err_identity(overlay):
        return True
    if (
        _is_terminal_client_err_identity(base)
        and not _is_print_timeout_meta(base)
        and (base.get("retryable") is not False or overlay.get("retryable") is True)
        and _is_transient_err_identity(overlay)
    ):
        return True
    if (
        not same_object
        and _is_terminal_client_err_identity(base)
        and not _is_print_timeout_meta(base)
        and overlay.get("retryable") is True
        and not _is_terminal_client_err_identity(overlay)
    ):
        return True
    if (
        not same_object
        and base.get("retryable") is False
        and not _is_transient_err_identity(base)
        and not _is_terminal_client_err_identity(base)
        and _is_transient_err_identity(overlay)
        and overlay.get("retryable") is not False
    ):
        return True
    if (
        not same_object
        and _is_non_retryable_print_timeout_meta(overlay)
        and not _is_print_timeout_meta(base)
    ):
        return True
    return (
        not same_object
        and base.get("retryable") is True
        and not _is_terminal_client_err_identity(base)
        and _is_terminal_client_err_identity(overlay)
        and overlay.get("retryable") is not True
    )


def _is_print_timeout_meta(meta: Any) -> bool:
    if not isinstance(meta, dict):
        return False
    if _norm_err_identity(meta.get("reason")) == "print_timeout":
        return True
    return "print_timeout" in json.dumps(meta, sort_keys=True).lower()


def _is_non_retryable_print_timeout_meta(meta: Any) -> bool:
    if not isinstance(meta, dict):
        return False
    if meta.get("retryable") is True:
        return False
    return _is_print_timeout_meta(meta)


def _merge_err_meta(
    base: dict[str, Any] | None,
    overlay: dict[str, Any] | None,
    *,
    same_object: bool = False,
) -> dict[str, Any] | None:
    """Merge structured error metadata dicts without bleeding flags across distinct errors."""
    base_d = (
        base
        if (isinstance(base, dict) and not _is_warning_only_err_meta(base))
        else None
    )
    overlay_d = (
        overlay
        if (isinstance(overlay, dict) and not _is_warning_only_err_meta(overlay))
        else None
    )
    if base_d is None and overlay_d is None:
        return None
    if base_d is None:
        return dict(overlay_d)  # type: ignore[arg-type]
    if overlay_d is None:
        return dict(base_d)

    conflict = _err_meta_identities_conflict(
        base_d, overlay_d, same_object=same_object
    )
    if _is_non_retryable_print_timeout_meta(base_d):
        overlay_is_pt = (
            _norm_err_identity(overlay_d.get("reason")) == "print_timeout"
            or "print_timeout" in json.dumps(overlay_d, sort_keys=True).lower()
        )
        if conflict or (overlay_d.get("retryable") is True and not overlay_is_pt):
            return dict(base_d)
    if conflict:
        if same_object and base_d.get("retryable") is False:
            return {**overlay_d, "retryable": False}
        return dict(overlay_d)

    merged: dict[str, Any] = dict(base_d)
    for k, v in overlay_d.items():
        if same_object and k == "retryable" and base_d.get("retryable") is False:
            continue
        if (
            k == "status"
            and _norm_err_identity(v) in _GENERIC_WRAPPER_STATUSES
            and _norm_err_identity(merged.get("status"))
            not in ("", *_GENERIC_WRAPPER_STATUSES)
        ):
            continue
        if (
            v is not None and (not isinstance(v, str) or v.strip() != "")
        ) or k not in merged:
            merged[k] = v
    return merged


def _scan_agy_error_blocks(
    text: str, *, anchored: bool = True
) -> list[tuple[int, int, str, dict[str, Any] | None]]:
    """Locate `AGY_ERROR:` blocks (JSON, split-line JSON, truncated JSON, or plain-text line) with spans."""
    if not text or "AGY_ERROR" not in text:
        return []
    pattern = _AGY_ERROR_LINE_RE if anchored else _AGY_ERROR_PREFIX_RE
    decoder = json.JSONDecoder()
    blocks: list[tuple[int, int, str, dict[str, Any] | None]] = []
    pos = 0
    n = len(text)
    while pos < n:
        err_m = pattern.search(text, pos)
        if err_m is None:
            break
        err_pos = err_m.start()
        brace_pos = text.find("{", pos, err_pos)
        if brace_pos != -1:
            try:
                obj, end_pos = decoder.raw_decode(text, brace_pos)
            except json.JSONDecodeError as exc:
                line_start = text.rfind("\n", 0, brace_pos) + 1
                prefix = text[line_start:brace_pos]
                first_nl = text.find("\n", brace_pos)
                first_seg = text[brace_pos : (n if first_nl == -1 else first_nl)]
                if (
                    not prefix.strip() or _BRACKET_TAG_PREFIX_RE.fullmatch(prefix)
                ) and _is_unclosed_brace_fragment(first_seg):
                    end_pos = _find_truncated_json_span_end(
                        text, brace_pos, exc.pos, decoder, stop_on_valid_col0_json=True
                    )
                    pos = end_pos + 1 if (end_pos < n and text[end_pos] == "\n") else end_pos
                else:
                    pos = brace_pos + 1
                continue
            if isinstance(obj, dict):
                pos = end_pos
                continue
            pos = brace_pos + 1
            continue
        b_start, b_end, raw, parsed_dict, next_pos = _read_agy_error_block(
            text,
            err_m,
            decoder,
            stop_on_valid_col0_json=False,
            allow_generic_error_status=True,
        )
        blocks.append((b_start, b_end, raw, parsed_dict))
        pos = next_pos
    return blocks


def _is_plain_warning_agy_error(raw: str) -> bool:
    return bool(_AGY_ERROR_PLAIN_WARNING_RE.match(raw.strip()))


def _agy_error_body(raw: str) -> str:
    stripped = (raw or "").strip()
    m = _AGY_ERROR_PREFIX_RE.match(stripped)
    return stripped[m.end() :].strip() if m is not None else stripped


def _synthesize_text_err_meta(text: str) -> dict[str, Any] | None:
    """Synthesize structured error identity (`status`/`code`/`reason`) from plain error text."""
    body = (text or "").strip()
    if not body:
        return None
    low = body.lower()
    if "print_timeout" in low:
        return {"reason": "print_timeout", "retryable": False}
    synth: dict[str, Any] = {}
    status_matches = list(_PLAIN_ERR_STATUS_RE.finditer(body))
    if status_matches:
        synth["status"] = status_matches[-1].group(1).upper()
    strong_codes = [
        next(g for g in m.groups() if g is not None)
        for m in _STRONG_HTTP_CODE_RE.finditer(body)
    ]
    if strong_codes:
        synth["code"] = int(strong_codes[-1])
    else:
        weak_codes = [
            next(g for g in m.groups() if g is not None)
            for m in _WEAK_HTTP_CODE_RE.finditer(body)
        ]
        if weak_codes:
            cand_code = weak_codes[-1]
            status_low = str(synth.get("status") or "").lower()
            conflicts_with_grpc = (
                (
                    status_low in _TRANSIENT_ERR_STATUSES
                    and cand_code in _TERMINAL_CLIENT_ERR_CODES
                )
                or (
                    status_low in _TERMINAL_CLIENT_ERR_STATUSES
                    and cand_code in _TRANSIENT_ERR_CODES
                )
            )
            if not conflicts_with_grpc:
                synth["code"] = int(cand_code)
    if not synth:
        if any(
            tok in low
            for tok in (
                "invalid_api_key",
                "invalid api key",
                "auth_failed",
                "unauthorized",
                "authentication",
            )
        ):
            synth["reason"] = "auth_failed"
        elif any(
            tok in low
            for tok in (
                "rate_limit",
                "rate limit",
                "quota exceeded",
                "too many requests",
                "overloaded",
            )
        ):
            synth["reason"] = "rate_limit"
    return synth or None


def _normalize_err_meta(raw: Any, *, depth: int = 0) -> dict[str, Any] | None:
    """Normalize structured or plain-text error metadata, unwrapping nested `error`/`detail` dicts/lists."""
    if depth > _MAX_DIAG_DEPTH or raw is None:
        return None
    if isinstance(raw, list):
        merged_list: dict[str, Any] | None = None
        for item in raw:
            if isinstance(item, dict) and _is_non_error_log_only_err_meta(
                item, depth=depth + 1
            ):
                continue
            if isinstance(item, str) and _is_non_error_log_string(item, depth=depth + 1):
                continue
            cand = _normalize_err_meta(item, depth=depth + 1)
            if cand is not None:
                merged_list = _merge_err_meta(merged_list, cand, same_object=True)
        return merged_list
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        if s.startswith("[") and _can_start_json_container(s, 0):
            try:
                parsed_list = json.loads(s)
            except json.JSONDecodeError:
                parsed_list = None
            if isinstance(parsed_list, list):
                return _normalize_err_meta(parsed_list, depth=depth + 1)
        if "AGY_ERROR" in s:
            extracted = _extract_agy_error_meta(s, anchored=False)
            if extracted is not None:
                return extracted
            s = _strip_non_error_log_text(s, depth=depth)
            if not s:
                return None
        if _is_non_error_log_string(s, depth=depth):
            return None
        if "{" in s:
            embedded_dicts = _scan_embedded_json_dicts(s)
            embedded_meta: dict[str, Any] | None = None
            embedded_has_structured = False
            outer_parts: list[str] = []
            outer_cur = 0
            for e_start, e_end, e_obj in embedded_dicts:
                outer_parts.append(s[outer_cur:e_start])
                outer_parts.append(" ")
                outer_cur = e_end
                if _is_non_error_log_only_err_meta(e_obj, depth=depth + 1):
                    continue
                is_whole_str = e_start == 0 and e_end == len(s)
                has_struct_err = _diag_obj_has_structured_err(
                    e_obj, depth=depth + 1
                )
                if not is_whole_str and not (
                    _has_structured_err_detail(e_obj, depth=depth + 1)
                    or has_struct_err
                ):
                    continue
                cand_e = _normalize_err_meta(e_obj, depth=depth + 1)
                if cand_e is not None:
                    if has_struct_err:
                        embedded_has_structured = True
                    embedded_meta = _merge_err_meta(
                        embedded_meta, cand_e, same_object=True
                    )
            outer_parts.append(s[outer_cur:])
            outer_text = _strip_non_error_log_text(
                "".join(outer_parts), depth=depth
            )
            outer_meta = _synthesize_text_err_meta(outer_text) if outer_text else None
            if embedded_meta is not None:
                if outer_meta is not None:
                    outer_is_terminal = _is_terminal_http_status_or_code(
                        outer_meta
                    ) or _is_print_timeout_meta(outer_meta)
                    embedded_is_terminal = _is_terminal_client_err_identity(
                        embedded_meta
                    ) or _is_print_timeout_meta(embedded_meta)
                    if outer_is_terminal:
                        merged_oe = _merge_err_meta(
                            embedded_meta, outer_meta, same_object=False
                        )
                        if (
                            merged_oe is not None
                            and embedded_meta.get("retryable") is False
                            and merged_oe.get("retryable") is not False
                        ):
                            merged_oe["retryable"] = False
                        return merged_oe
                    if not embedded_has_structured and not embedded_is_terminal:
                        return _merge_err_meta(
                            embedded_meta, outer_meta, same_object=True
                        )
                    return _merge_err_meta(
                        outer_meta, embedded_meta, same_object=True
                    )
                return embedded_meta
            if outer_meta is not None and (
                _is_terminal_http_status_or_code(outer_meta)
                or _is_print_timeout_meta(outer_meta)
            ):
                return outer_meta
            s = _strip_non_error_log_text(s, depth=depth)
            if not s:
                return None
        return _synthesize_text_err_meta(s)
    if not isinstance(raw, dict):
        return None
    if _is_non_error_log_only_err_meta(raw, depth=depth):
        return None
    nested_keys = ("error", "detail")
    outer: dict[str, Any] = {}
    for k, v in raw.items():
        if k in nested_keys or k in ("event", "type"):
            continue
        if k == "details":
            sv = _sanitize_diag_value(v, depth=depth + 1)
            if sv is not None and (not isinstance(sv, str) or sv.strip()):
                outer[k] = sv
        elif k in ("message", "msg") and isinstance(v, str):
            cleaned_m = _strip_non_error_log_text(v, depth=depth + 1)
            if cleaned_m:
                outer[k] = cleaned_m
        else:
            outer[k] = v
    nested_meta: dict[str, Any] | None = None
    saw_warning_nested = False
    for nk in nested_keys:
        nv = raw.get(nk)
        if isinstance(nv, dict):
            if _is_non_error_log_only_err_meta(nv, depth=depth + 1):
                saw_warning_nested = True
                continue
            cand = _normalize_err_meta(nv, depth=depth + 1)
            if cand is not None:
                nested_meta = _merge_err_meta(nested_meta, cand, same_object=True)
        elif isinstance(nv, list):
            if _is_non_error_log_list(nv, depth=depth + 1):
                saw_warning_nested = True
                continue
            cand = _normalize_err_meta(nv, depth=depth + 1)
            if cand is not None:
                nested_meta = _merge_err_meta(nested_meta, cand, same_object=True)
        elif isinstance(nv, str) and nv.strip():
            nv_s = nv.strip()
            if _is_non_error_log_string(nv_s, depth=depth + 1):
                saw_warning_nested = True
                continue
            cand = _normalize_err_meta(nv_s, depth=depth + 1)
            if cand is not None:
                nested_meta = _merge_err_meta(nested_meta, cand, same_object=True)
            cleaned_msg = _strip_non_error_log_text(nv_s, depth=depth + 1)
            if cleaned_msg:
                outer.setdefault("message", cleaned_msg)
    if saw_warning_nested and nested_meta is None and not outer:
        return None
    if outer and nested_meta is not None:
        merged = _merge_err_meta(outer, nested_meta, same_object=True)
    elif nested_meta is not None:
        merged = dict(nested_meta)
    else:
        merged = dict(outer)
    if not merged or _is_non_error_log_only_err_meta(merged, depth=depth):
        return None
    has_known_identity = (
        _is_terminal_client_err_identity(merged)
        or _is_transient_err_identity(merged)
        or _is_print_timeout_meta(merged)
    )
    if not has_known_identity:
        details_val = merged.get("details")
        if details_val is not None:
            det_meta = _normalize_err_meta(details_val, depth=depth + 1)
            if isinstance(det_meta, dict):
                for k, v in det_meta.items():
                    if k == "retryable":
                        merged.setdefault("retryable", v)
                    elif (
                        k == "status"
                        and _norm_err_identity(merged.get("status"))
                        in ("", *_GENERIC_WRAPPER_STATUSES)
                    ) or not _norm_err_identity(merged.get(k)):
                        merged[k] = v
                has_known_identity = (
                    _is_terminal_client_err_identity(merged)
                    or _is_transient_err_identity(merged)
                    or _is_print_timeout_meta(merged)
                )
    if not has_known_identity:
        msg_str = merged.get("message") or merged.get("msg")
        if isinstance(msg_str, str) and msg_str.strip():
            synth = _synthesize_text_err_meta(msg_str)
            if synth:
                for k, v in synth.items():
                    if k == "retryable":
                        merged.setdefault("retryable", v)
                    elif (
                        k == "status"
                        and _norm_err_identity(merged.get("status"))
                        in ("", *_GENERIC_WRAPPER_STATUSES)
                    ) or not _norm_err_identity(merged.get(k)):
                        merged[k] = v
    if not merged.get("reason") and "print_timeout" in json.dumps(merged, sort_keys=True).lower():
        merged["reason"] = "print_timeout"
    return merged


def _synthesized_block_meta(
    raw: str, parsed_dict: dict[str, Any] | None
) -> dict[str, Any] | None:
    if isinstance(parsed_dict, dict):
        return _normalize_err_meta(parsed_dict)
    if not raw or _is_plain_warning_agy_error(raw):
        return None
    body = _agy_error_body(raw)
    if not body:
        return None
    if _is_unclosed_brace_fragment(body):
        # Unclosed truncated JSON `AGY_ERROR: {...`: ignore non-error log fragments;
        # otherwise only synthesize `print_timeout` from partial fragments.
        if _is_truncated_non_error_json_log(body):
            return None
        if "print_timeout" in body.lower():
            return {"reason": "print_timeout", "retryable": False}
        return None
    cleaned = _strip_non_error_log_text(body)
    if not cleaned:
        return None
    return _normalize_err_meta(cleaned)


def _is_agy_block_dropped(
    raw: str,
    parsed_dict: dict[str, Any] | None,
    active_meta: dict[str, Any] | None,
    *,
    exclude_warnings: bool = True,
) -> bool:
    if exclude_warnings:
        if parsed_dict is not None:
            if _is_non_error_log_only_err_meta(parsed_dict):
                return True
        elif (
            _is_plain_warning_agy_error(raw)
            or _is_non_error_log_string(_agy_error_body(raw))
            or _is_truncated_non_error_json_log(_agy_error_body(raw))
        ):
            return True
    if active_meta is not None:
        blk_meta = _synthesized_block_meta(raw, parsed_dict)
        if blk_meta is not None and _err_meta_identities_conflict(blk_meta, active_meta):
            return True
    return False


def _has_actionable_agy_error(
    blocks: list[tuple[int, int, str, dict[str, Any] | None]],
    *,
    empty_output: bool,
) -> bool:
    """Return True iff *blocks* contain a non-warning, non-bare fatal `AGY_ERROR:` diagnostic."""
    for _start, _end, raw, parsed_dict in blocks:
        body = _agy_error_body(raw)
        if not body:
            continue
        if parsed_dict is not None:
            if not _is_non_error_log_only_err_meta(parsed_dict):
                return True
            continue
        if _is_plain_warning_agy_error(raw) or _is_non_error_log_string(body):
            continue
        if _is_unclosed_brace_fragment(body):
            if _is_truncated_non_error_json_log(body):
                continue
            low = body.lower()
            if empty_output or "print_timeout" in low or "deadline_exceeded" in low:
                return True
            continue
        return True
    return False


def _extract_stream_error_event_meta(obj: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize a `stream-json` `event`/`type == 'error'` object (including nested `error`/`detail`)."""
    ev = str(obj.get("event") or obj.get("type") or "").strip().lower()
    if ev != "error" or _is_non_error_log_only_err_meta(obj):
        return None
    meta = _normalize_err_meta(obj)
    if meta is not None:
        return meta
    fallback = {k: v for k, v in obj.items() if k not in ("event", "type")}
    if fallback:
        san = _sanitize_diag_value(fallback)
        if isinstance(san, dict) and not _is_non_error_log_only_err_meta(san):
            return san
        return None
    return dict(obj) if not _is_warning_only_err_meta(obj) else None


def _diag_obj_has_structured_err(
    diag_obj: dict[str, Any], *, depth: int = 0
) -> bool:
    """Return True iff *diag_obj* carries structured error fields beyond generic status/plain text."""
    if depth > _MAX_DIAG_DEPTH or not isinstance(diag_obj, dict):
        return False
    if isinstance(diag_obj.get("retryable"), bool):
        return True
    if _has_structured_err_code_or_reason(diag_obj):
        return True
    status_norm = _norm_err_identity(diag_obj.get("status"))
    if status_norm and status_norm not in ("success", *_GENERIC_WRAPPER_STATUSES):
        return True
    for nested_key in ("error", "detail"):
        val = diag_obj.get(nested_key)
        if isinstance(val, dict):
            if _diag_obj_has_structured_err(val, depth=depth + 1):
                return True
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, dict) and _diag_obj_has_structured_err(
                    item, depth=depth + 1
                ):
                    return True
                if isinstance(item, str) and _diag_obj_has_structured_err(
                    {"detail": item}, depth=depth + 1
                ):
                    return True
        elif isinstance(val, str):
            s = val.strip()
            if "AGY_ERROR" in s:
                for _b_start, _b_end, _b_raw, parsed_dict in _scan_agy_error_blocks(
                    s, anchored=False
                ):
                    if isinstance(parsed_dict, dict) and _diag_obj_has_structured_err(
                        parsed_dict, depth=depth + 1
                    ):
                        return True
            if "{" in s:
                for _es, _ee, parsed in _scan_embedded_json_dicts(s):
                    if not _is_non_error_log_only_err_meta(
                        parsed, depth=depth + 1
                    ) and _diag_obj_has_structured_err(parsed, depth=depth + 1):
                        return True
    return False


def _select_payload_err_meta(
    base_err_meta: dict[str, Any] | None,
    payload_err_meta: dict[str, Any] | None,
    payload_diag_obj: dict[str, Any],
) -> dict[str, Any] | None:
    """Suppress generic plain-text payload diagnostics when prior metadata sets `retryable:false`."""
    if (
        payload_err_meta is not None
        and not _diag_obj_has_structured_err(payload_diag_obj)
        and isinstance(base_err_meta, dict)
        and base_err_meta.get("retryable") is False
        and not _is_terminal_client_err_identity(payload_err_meta)
    ):
        return None
    return payload_err_meta


def _diag_obj_has_detail(diag_obj: dict[str, Any]) -> bool:
    """Return True iff *diag_obj* adds diagnostic detail beyond generic `status` / `finished_reason`."""
    for k, v in diag_obj.items():
        if k in ("finished_reason", "finish_reason"):
            continue
        if k == "status":
            if _norm_err_identity(v) not in (
                "",
                "success",
                *_GENERIC_WRAPPER_STATUSES,
            ):
                return True
            continue
        return True
    return False


def _has_structured_err_code_or_reason(target: dict[str, Any]) -> bool:
    """Return True iff *target* carries a non-OK structured `code` or `reason`."""
    code = target.get("code")
    if (
        isinstance(code, (int, float))
        and not isinstance(code, bool)
        and math.isfinite(code)
    ):
        if isinstance(code, float) and not code.is_integer():
            return True
        if code != 0 and not (200 <= code < 300):
            return True
    elif isinstance(code, str):
        cs = code.strip().lower()
        if cs and cs not in ("ok", "success"):
            is_ok_num = False
            if cs.isascii():
                num_part = cs[1:] if cs.startswith("+") else cs
                if num_part.isdigit():
                    trimmed = num_part.lstrip("0") or "0"
                    if len(trimmed) <= 3:
                        n = int(trimmed)
                        if n == 0 or 200 <= n < 300:
                            is_ok_num = True
            if not is_ok_num:
                return True
    reason = target.get("reason")
    if isinstance(reason, str):
        rs = reason.strip().lower()
        if rs and rs not in ("ok", "done", "success", "stop", "end_turn"):
            return True
    return False


def _has_structured_err_detail(val: Any, *, depth: int = 0) -> bool:
    """Return True iff nested `detail` carries a non-warning structured or synthesized error signal."""
    if val is None or isinstance(val, bool):
        return False
    if depth > _MAX_DIAG_DEPTH:
        return bool(val.strip()) if isinstance(val, str) else bool(val)
    if isinstance(val, list):
        return any(
            _has_structured_err_detail(item, depth=depth + 1) for item in val
        )
    if isinstance(val, dict):
        if _is_non_error_log_only_err_meta(val, depth=depth):
            return False
        status_up = str(val.get("status") or "").strip().upper()
        if status_up in _NON_ERROR_RESULT_STATUSES:
            return False
        if status_up in _ERROR_RESULT_STATUSES:
            return True
        if isinstance(val.get("retryable"), bool) or _has_structured_err_code_or_reason(val):
            return True
        raw_err = val.get("error")
        if isinstance(raw_err, str):
            if raw_err.strip() and not _is_non_error_log_string(raw_err, depth=depth + 1):
                return True
        elif isinstance(raw_err, dict):
            if (
                raw_err
                and not _is_non_error_log_only_err_meta(raw_err, depth=depth + 1)
                and _sanitize_diag_value(raw_err, depth=depth + 1) is not None
            ):
                return True
        elif isinstance(raw_err, list):
            if (
                raw_err
                and not _is_non_error_log_only_err_meta(
                    {"error": raw_err}, depth=depth
                )
                and _sanitize_diag_value(raw_err, depth=depth + 1) is not None
            ):
                return True
        elif raw_err and not isinstance(raw_err, bool):
            return True
        if "detail" in val and _has_structured_err_detail(val.get("detail"), depth=depth + 1):
            return True
        if "details" in val and _has_structured_err_detail(val.get("details"), depth=depth + 1):
            return True
        msg = val.get("message") or val.get("msg")
        if isinstance(msg, str) and msg.strip() and not _is_non_error_log_string(msg, depth=depth + 1):
            synth = _synthesize_text_err_meta(_strip_non_error_log_text(msg, depth=depth + 1))
            if isinstance(synth, dict) and (
                _is_transient_err_identity(synth)
                or _is_terminal_client_err_identity(synth)
                or _is_print_timeout_meta(synth)
            ):
                return True
        return False
    if isinstance(val, str):
        s = val.strip()
        if not s or _is_non_error_log_string(s, depth=depth):
            return False
        probe = s
        if "AGY_ERROR" in s:
            blocks = _scan_agy_error_blocks(s, anchored=False)
            non_log_blocks = [
                blk
                for blk in blocks
                if not (
                    isinstance(blk[3], dict)
                    and _is_non_error_log_only_err_meta(blk[3], depth=depth + 1)
                )
            ]
            if _has_actionable_agy_error(non_log_blocks, empty_output=False):
                return True
            probe = _strip_non_error_log_text(s, depth=depth)
            if not probe:
                return False
        if "{" in probe:
            for _es, _ee, parsed in _scan_embedded_json_dicts(probe):
                if _is_non_error_log_only_err_meta(parsed, depth=depth + 1):
                    continue
                if _has_structured_err_detail(parsed, depth=depth + 1):
                    return True
            probe = _strip_non_error_log_text(probe, depth=depth)
            if not probe:
                return False
        synth = _synthesize_text_err_meta(probe)
        return isinstance(synth, dict) and (
            _is_transient_err_identity(synth)
            or _is_terminal_client_err_identity(synth)
            or _is_print_timeout_meta(synth)
        )
    return False


def _has_structured_error_result_trigger(
    target: dict[str, Any], *, from_result_event: bool = False
) -> bool:
    """Return True iff *target* carries a structured error trigger (`retryable`, `code`/`reason`, or `detail`)."""
    status_up = str(target.get("status") or "").strip().upper()
    has_non_empty_content = (
        isinstance(target.get("response"), str)
        and bool(target["response"].strip())
    ) or target.get("structured_output") is not None
    return (
        status_up not in _NON_ERROR_RESULT_STATUSES
        and not _is_warning_only_err_meta(target)
        and (bool(status_up) or not has_non_empty_content)
        and (from_result_event or _is_agy_result_payload(target))
        and (
            isinstance(target.get("retryable"), bool)
            or _has_structured_err_code_or_reason(target)
            or _has_structured_err_detail(target.get("detail"))
        )
    )


def _extract_error_result_diag(
    target: dict[str, Any],
    *,
    require_error_trigger: bool = True,
    from_result_event: bool = False,
) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
    """Extract `(err_meta, sanitized_diag_json, diag_obj)` from an error/timeout result dict."""
    status_up = str(target.get("status") or "").strip().upper()
    raw_err = target.get("error")
    if isinstance(raw_err, str):
        has_err = bool(raw_err.strip()) and not _is_non_error_log_string(raw_err)
    elif isinstance(raw_err, dict):
        has_err = bool(
            raw_err
            and not _is_non_error_log_only_err_meta(raw_err)
            and _sanitize_diag_value(raw_err) is not None
        )
    elif isinstance(raw_err, list):
        has_err = bool(
            raw_err
            and not _is_non_error_log_only_err_meta({"error": raw_err})
            and _sanitize_diag_value(raw_err) is not None
        )
    else:
        has_err = bool(raw_err and not isinstance(raw_err, bool))
    fin_reason = str(
        target.get("finished_reason") or target.get("finish_reason") or ""
    ).strip().lower()
    is_err_status = status_up in _ERROR_RESULT_STATUSES
    is_timeout_fin = fin_reason in ("print_timeout", "deadline_exceeded", "timeout")
    has_structured_trigger = _has_structured_error_result_trigger(
        target, from_result_event=from_result_event
    )
    if require_error_trigger and not (
        is_err_status or has_err or is_timeout_fin or has_structured_trigger
    ):
        return None, "", {}
    diag_obj: dict[str, Any] = {}
    for k in _ERROR_RESULT_DIAG_KEYS:
        if k not in target:
            continue
        v = target[k]
        if v is None or (isinstance(v, str) and not v.strip()):
            continue
        if k == "status" and str(v).strip().upper() == "SUCCESS":
            continue
        if k in ("error", "detail", "details"):
            sv = _sanitize_diag_value(v)
            if sv is None or (isinstance(sv, str) and not sv.strip()):
                continue
            diag_obj[k] = sv
            continue
        if k in ("message", "msg") and isinstance(v, str):
            cleaned_m = _strip_non_error_log_text(v)
            if cleaned_m:
                diag_obj[k] = cleaned_m
            continue
        diag_obj[k] = v
    if not diag_obj:
        return None, "", {}
    meta = _normalize_err_meta(diag_obj)
    if fin_reason == "print_timeout":
        meta = _merge_err_meta(meta, {"reason": "print_timeout"}, same_object=True)
    elif fin_reason in ("deadline_exceeded", "timeout") and (
        meta is None
        or (
            not _is_terminal_client_err_identity(meta)
            and not _is_transient_err_identity(meta)
            and not _is_print_timeout_meta(meta)
        )
    ):
        meta = _merge_err_meta(meta, {"status": "DEADLINE_EXCEEDED"}, same_object=True)
    return meta, json.dumps(diag_obj, sort_keys=True), diag_obj


def _extract_error_result_payload_diag(
    obj: dict[str, Any],
) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
    """Extract `(err_meta, sanitized_diag_json, diag_obj)` from a non-log error result JSON dict."""
    if (
        not isinstance(obj, dict)
        or "level" in obj
        or "severity" in obj
        or str(obj.get("type") or "").strip().lower() == "error"
        or _is_non_error_json_log(obj)
        or _is_warning_only_err_meta(obj)
    ):
        return None, "", {}
    target = obj
    from_result_event = False
    if "event" in obj:
        if obj.get("event") == "result" and isinstance(obj.get("result"), dict):
            from_result_event = True
            target = obj["result"]
            if (
                "level" in target
                or "severity" in target
                or str(target.get("type") or "").strip().lower() == "error"
                or _is_non_error_json_log(target)
                or _is_warning_only_err_meta(target)
            ):
                return None, "", {}
        else:
            return None, "", {}
    return _extract_error_result_diag(
        target, require_error_trigger=True, from_result_event=from_result_event
    )


def _extract_error_result_payload(
    obj: dict[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    """Extract `(err_meta, sanitized_diag_json)` from a non-log error result JSON dict (never leaking `response`)."""
    meta, diag_json, _diag_obj = _extract_error_result_payload_diag(obj)
    return meta, diag_json


def _sanitize_agy_error_raw(
    raw: str, parsed_dict: dict[str, Any] | None
) -> str:
    """Strip nested non-error logs from a kept `AGY_ERROR:` diagnostic block."""
    if isinstance(parsed_dict, dict):
        if _is_non_error_log_only_err_meta(parsed_dict):
            return ""
        san = _sanitize_diag_value(parsed_dict)
        if san is None:
            return ""
        if san != parsed_dict:
            return f"AGY_ERROR: {json.dumps(san, sort_keys=True)}"
        return raw
    if _is_plain_warning_agy_error(raw):
        return ""
    body = _agy_error_body(raw)
    if not body:
        return raw
    if _is_non_error_log_string(body) or _is_truncated_non_error_json_log(body):
        return ""
    cleaned = _strip_non_error_log_text(body)
    if not cleaned:
        return ""
    if cleaned != body:
        return f"AGY_ERROR: {cleaned}"
    return raw


def _sanitize_error_event_raw(raw: str, obj: dict[str, Any]) -> str:
    """Strip nested non-error logs from a kept `event`/`type == 'error'` JSON dict."""
    if _is_non_error_log_only_err_meta(obj):
        return ""
    san = _sanitize_diag_value(obj)
    if san is None:
        return ""
    if san != obj:
        return json.dumps(san, sort_keys=True)
    return raw


def _extract_agy_error_text(
    text: str,
    *,
    anchored: bool = True,
    active_meta: dict[str, Any] | None = None,
    exclude_warnings: bool = True,
    stream_outside_json: bool = False,
) -> str:
    """Extract `AGY_ERROR:` blocks excluding warnings and superseded conflicting records."""
    blocks = (
        _extract_stream_outside_agy_error_blocks(text)
        if stream_outside_json
        else _scan_agy_error_blocks(text, anchored=anchored)
    )
    kept: list[str] = []
    for _start, _end, raw, parsed_dict in blocks:
        if _is_agy_block_dropped(
            raw, parsed_dict, active_meta, exclude_warnings=exclude_warnings
        ):
            continue
        san_raw = _sanitize_agy_error_raw(raw, parsed_dict)
        if san_raw:
            kept.append(san_raw)
    return "\n".join(kept)


def _filter_active_agy_errors(
    text: str,
    active_meta: dict[str, Any] | None,
    *,
    anchored: bool = False,
) -> str:
    """Remove `WARNING`, non-error JSON logs, and superseded conflicting `AGY_ERROR:` blocks from *text*."""
    if not text or ("AGY_ERROR" not in text and "{" not in text):
        return text
    pattern = _AGY_ERROR_LINE_RE if anchored else _AGY_ERROR_PREFIX_RE
    decoder = json.JSONDecoder()
    edits: list[tuple[int, int, str]] = []
    pos = 0
    n = len(text)
    while pos < n:
        err_m = pattern.search(text, pos)
        err_pos = err_m.start() if err_m is not None else n
        brace_pos = text.find("{", pos, err_pos)
        if brace_pos != -1:
            try:
                obj, end_pos = decoder.raw_decode(text, brace_pos)
            except json.JSONDecodeError as exc:
                line_start = text.rfind("\n", 0, brace_pos) + 1
                prefix = text[line_start:brace_pos]
                first_nl = text.find("\n", brace_pos)
                first_seg = text[brace_pos : (n if first_nl == -1 else first_nl)]
                if (
                    not prefix.strip() or _BRACKET_TAG_PREFIX_RE.fullmatch(prefix)
                ) and _is_unclosed_brace_fragment(first_seg):
                    end_pos = _find_truncated_json_span_end(
                        text, brace_pos, exc.pos, decoder, stop_on_valid_col0_json=True
                    )
                    frag_low = text[brace_pos:end_pos].lower()
                    if '"response"' in frag_low or re.search(
                        r'"(?:level|severity)"\s*:\s*"(?:trace|debug|info|warn|warning)"',
                        frag_low,
                    ):
                        drop_start = (
                            line_start
                            if (
                                not prefix.strip()
                                or _BRACKET_TAG_PREFIX_RE.fullmatch(prefix)
                            )
                            else brace_pos
                        )
                        edits.append((drop_start, end_pos, ""))
                    pos = end_pos + 1 if (end_pos < n and text[end_pos] == "\n") else end_pos
                else:
                    pos = brace_pos + 1
                continue
            if isinstance(obj, dict):
                if _is_non_error_log_only_err_meta(obj):
                    line_start = text.rfind("\n", 0, brace_pos) + 1
                    prefix = text[line_start:brace_pos]
                    drop_start = (
                        line_start
                        if (
                            not prefix.strip()
                            or _BRACKET_TAG_PREFIX_RE.fullmatch(prefix)
                        )
                        else brace_pos
                    )
                    edits.append((drop_start, end_pos, ""))
                else:
                    san_obj = _sanitize_diag_value(obj)
                    if san_obj is None:
                        line_start = text.rfind("\n", 0, brace_pos) + 1
                        prefix = text[line_start:brace_pos]
                        drop_start = (
                            line_start
                            if (
                                not prefix.strip()
                                or _BRACKET_TAG_PREFIX_RE.fullmatch(prefix)
                            )
                            else brace_pos
                        )
                        edits.append((drop_start, end_pos, ""))
                    elif san_obj != obj:
                        edits.append(
                            (brace_pos, end_pos, json.dumps(san_obj, sort_keys=True))
                        )
                pos = end_pos
                continue
            pos = brace_pos + 1
            continue
        if err_m is None:
            break
        err_pos, end_pos, raw, parsed_dict, next_pos = _read_agy_error_block(
            text,
            err_m,
            decoder,
            stop_on_valid_col0_json=False,
            allow_generic_error_status=True,
        )
        if _is_agy_block_dropped(raw, parsed_dict, active_meta, exclude_warnings=True):
            line_start = text.rfind("\n", 0, err_pos) + 1
            prefix = text[line_start:err_pos]
            drop_start = (
                line_start
                if (
                    not prefix.strip()
                    or _BRACKET_TAG_PREFIX_RE.fullmatch(prefix)
                )
                else err_pos
            )
            edits.append((drop_start, end_pos, ""))
        else:
            san_raw = _sanitize_agy_error_raw(raw, parsed_dict)
            if san_raw != raw:
                edits.append((err_pos, end_pos, san_raw))
        pos = next_pos
    if not edits:
        return text
    pieces: list[str] = []
    cursor = 0
    for start, end, repl in edits:
        eff_start = max(start, cursor)
        if end > eff_start:
            pieces.append(text[cursor:eff_start])
            if repl:
                pieces.append(repl)
            cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


def _extract_stream_outside_agy_error_blocks(
    stdout_clean: str,
) -> list[tuple[int, int, str, dict[str, Any] | None]]:
    """Locate top-level `AGY_ERROR:` blocks in stdout outside parsed JSON event strings."""
    return [
        (start, end, raw, obj)
        for kind, start, end, raw, obj in _scan_agy_stdout(stdout_clean)
        if kind == "agy_error"
    ]


def _extract_stdout_error_meta(
    text: str,
    *,
    include_stream_error_events: bool,
    include_error_payloads: bool = False,
    base: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Merge chronological error metadata from top-level `AGY_ERROR:` blocks and optional error events/payloads."""
    merged: dict[str, Any] | None = dict(base) if isinstance(base, dict) else None
    if not text:
        return merged
    tokens = _scan_agy_stdout(text)
    for idx, (kind, start, _end, raw, obj) in enumerate(tokens):
        meta_cand: dict[str, Any] | None = None
        if kind == "agy_error":
            meta_cand = _synthesized_block_meta(raw, obj)
        elif kind == "json" and isinstance(obj, dict):
            prefix_clean = _same_line_prefix_is_clean(text, start, tokens[:idx])
            is_error_event = (
                str(obj.get("event") or obj.get("type") or "").strip().lower() == "error"
            )
            if include_stream_error_events and prefix_clean and is_error_event:
                meta_cand = _extract_stream_error_event_meta(obj)
            elif not is_error_event and include_error_payloads and prefix_clean:
                meta_cand, _diag, diag_obj = _extract_error_result_payload_diag(obj)
                meta_cand = _select_payload_err_meta(merged, meta_cand, diag_obj)
        if isinstance(meta_cand, dict) and not _is_warning_only_err_meta(meta_cand):
            merged = _merge_err_meta(merged, meta_cand)
    return merged


def _find_last_error_result_payload_in_tokens(
    text: str,
    tokens: list[tuple[str, int, int, str, dict[str, Any] | None]],
    *,
    prefer_stream_result: bool = False,
) -> tuple[int, int, int, dict[str, Any], dict[str, Any]] | None:
    """Locate `(tok_idx, start, end, err_meta, diag_obj)` for the last active error result JSON token."""
    passes = (True, False) if prefer_stream_result else (False,)
    for stream_only in passes:
        for idx in range(len(tokens) - 1, -1, -1):
            kind, start, end, _raw, obj = tokens[idx]
            if kind != "json" or not isinstance(obj, dict):
                continue
            if stream_only and obj.get("event") != "result":
                continue
            is_error_event = (
                str(obj.get("event") or obj.get("type") or "").strip().lower() == "error"
            )
            if is_error_event or not _same_line_prefix_is_clean(text, start, tokens[:idx]):
                continue
            err_meta, _diag, diag_obj = _extract_error_result_payload_diag(obj)
            if isinstance(err_meta, dict) and not _is_warning_only_err_meta(err_meta):
                return idx, start, end, err_meta, diag_obj
    return None


def _find_last_error_result_payload(
    text: str,
    *,
    prefer_stream_result: bool = False,
) -> tuple[int, int, dict[str, Any], dict[str, Any]] | None:
    """Locate the last clean-prefixed non-log error result JSON token in *text*."""
    if not text:
        return None
    tokens = _scan_agy_stdout(text)
    found = _find_last_error_result_payload_in_tokens(
        text, tokens, prefer_stream_result=prefer_stream_result
    )
    if found is None:
        return None
    _idx, start, end, err_meta, diag_obj = found
    return start, end, err_meta, diag_obj


def _extract_outside_error_text(
    text: str,
    *,
    include_stream_error_events: bool,
    active_meta: dict[str, Any] | None = None,
) -> str:
    """Extract non-warning/non-superseded `AGY_ERROR:` blocks (and optional error events) chronologically."""
    if not text:
        return ""
    tokens = _scan_agy_stdout(text)
    kept: list[str] = []
    for idx, (kind, start, _end, raw, obj) in enumerate(tokens):
        if kind == "agy_error":
            if not _is_agy_block_dropped(raw, obj, active_meta, exclude_warnings=True):
                san_raw = _sanitize_agy_error_raw(raw, obj)
                if san_raw:
                    kept.append(san_raw)
        elif (
            kind == "json"
            and include_stream_error_events
            and isinstance(obj, dict)
            and _same_line_prefix_is_clean(text, start, tokens[:idx])
        ):
            ev_meta = _extract_stream_error_event_meta(obj)
            if ev_meta is None:
                continue
            if active_meta is not None and _err_meta_identities_conflict(
                ev_meta, active_meta
            ):
                continue
            san_ev = _sanitize_error_event_raw(raw, obj)
            if san_ev:
                kept.append(san_ev)
    return "\n".join(kept)


def _extract_diagnostic_stdout(
    stdout_clean: str,
    *,
    stream_json: bool,
    has_stderr: bool,
    active_meta: dict[str, Any] | None = None,
    only_last_error_result: bool = False,
) -> str:
    """Extract allowlisted diagnostic stdout lines when `payload is None`.

    Drops non-error JSON objects (e.g. `{"level":"info",...}`, `"step_update"`, `"assistant"`)
    and truncated `{...` JSON fragments in BOTH JSON and `stream-json` modes. Keeps
    non-warning/non-superseded `AGY_ERROR:` blocks, non-warning/non-superseded
    `event`/`type == "error"` JSON objects, sanitized non-log error result dicts
    (never `response` prose), and plain non-JSON lines (always in JSON mode;
    only when `stderr` is empty in `stream-json` mode).
    """
    if not stdout_clean:
        return ""
    tokens = _scan_agy_stdout(stdout_clean)
    active_err_res_idx: int | None = None
    if only_last_error_result:
        found = _find_last_error_result_payload_in_tokens(
            stdout_clean, tokens, prefer_stream_result=stream_json
        )
        if found is not None:
            active_err_res_idx = found[0]
    kept: list[str] = []
    cursor = 0
    for idx, (kind, start, end, raw, obj) in enumerate(tokens):
        gap = stdout_clean[cursor:start]
        if gap.strip() and (not stream_json or not has_stderr):
            dropped_following_err = kind == "agy_error" and _is_agy_block_dropped(
                raw, obj, active_meta, exclude_warnings=True
            )
            if not (dropped_following_err and _BRACKET_TAG_PREFIX_RE.fullmatch(gap)):
                for ln in gap.splitlines():
                    s = ln.strip()
                    if s:
                        kept.append(s)
        if kind == "agy_error":
            if not _is_agy_block_dropped(raw, obj, active_meta, exclude_warnings=True):
                san_raw = _sanitize_agy_error_raw(raw, obj)
                if san_raw:
                    kept.append(san_raw)
        elif (
            kind == "json"
            and isinstance(obj, dict)
            and _same_line_prefix_is_clean(stdout_clean, start, tokens[:idx])
        ):
            is_error_event = (
                str(obj.get("event") or obj.get("type") or "").strip().lower() == "error"
            )
            if is_error_event:
                ev_meta = _extract_stream_error_event_meta(obj)
                if ev_meta is not None and not (
                    active_meta is not None
                    and _err_meta_identities_conflict(ev_meta, active_meta)
                ):
                    san_ev = _sanitize_error_event_raw(raw, obj)
                    if san_ev:
                        kept.append(san_ev)
            elif active_err_res_idx is None or idx == active_err_res_idx:
                err_res_meta, err_res_diag = _extract_error_result_payload(obj)
                if err_res_diag and not (
                    active_meta is not None
                    and err_res_meta is not None
                    and _err_meta_identities_conflict(err_res_meta, active_meta)
                ):
                    kept.append(err_res_diag)
        cursor = end
    tail_gap = stdout_clean[cursor:]
    if tail_gap.strip() and (not stream_json or not has_stderr):
        for ln in tail_gap.splitlines():
            s = ln.strip()
            if s:
                kept.append(s)
    return "\n".join(kept)


def _format_raw_error(raw_error: Any) -> str:
    if not raw_error:
        return ""
    if isinstance(raw_error, (dict, list)):
        return json.dumps(raw_error, sort_keys=True)
    return str(raw_error).strip()


def _classify_with_meta(
    err_msg: str,
    agy_err_meta: dict[str, Any] | None,
    *,
    is_print_timeout: bool = False,
    classify_text: str | None = None,
) -> CliBackendError:
    """Classify a CLI failure using structured metadata precedence before text heuristics."""
    meta = agy_err_meta if isinstance(agy_err_meta, dict) else None
    explicitly_non_retryable = bool(meta is not None and meta.get("retryable") is False)
    explicitly_retryable = bool(meta is not None and meta.get("retryable") is True)
    explicitly_retryable_print_timeout = bool(
        explicitly_retryable and _is_print_timeout_meta(meta)
    )
    if explicitly_non_retryable or (
        is_print_timeout and not explicitly_retryable_print_timeout
    ):
        return CliBackendError(err_msg)
    if explicitly_retryable:
        return CliRetryableError(err_msg)
    if meta is not None:
        if _is_terminal_client_err_identity(meta):
            return CliBackendError(err_msg)
        if _is_transient_err_identity(meta):
            return CliRetryableError(err_msg)
    probe = err_msg if classify_text is None else classify_text
    if is_transient(probe):
        return CliRetryableError(err_msg)
    return CliBackendError(err_msg)


def _has_print_timeout_signal(
    *,
    finished_reason: str = "",
    agy_err_reason: str = "",
    raw_error: Any = None,
    agy_err_meta: Any = None,
    extra_err_meta: Any = None,
    stderr: str = "",
    stdout: str = "",
) -> bool:
    """Detect non-retryable `print_timeout` from structured/error fields only (never response prose)."""
    if finished_reason == "print_timeout" or agy_err_reason == "print_timeout":
        return True
    for err_obj in (raw_error, agy_err_meta, extra_err_meta):
        if err_obj:
            err_str = (
                json.dumps(err_obj, sort_keys=True)
                if isinstance(err_obj, (dict, list))
                else str(err_obj)
            )
            if "print_timeout" in err_str.lower():
                return True
    if stderr and "print_timeout" in stderr.lower():
        return True
    return bool(stdout and "print_timeout" in stdout.lower())


def _resolve_host_home() -> Path | None:
    """Resolve real host home directory, handling Python 3.13 `HOME=''` via `pwd` fallback."""
    if os.environ.get("HOME") == "":
        try:
            import pwd

            pw_dir = pwd.getpwuid(os.getuid()).pw_dir
            return Path(pw_dir) if pw_dir else None
        except (ImportError, KeyError, AttributeError, OSError):
            return None
    try:
        return Path.home()
    except RuntimeError:
        try:
            import pwd

            pw_dir = pwd.getpwuid(os.getuid()).pw_dir
            return Path(pw_dir) if pw_dir else None
        except (ImportError, KeyError, AttributeError, OSError):
            return None


def _extract_agy_error_meta(
    text: str,
    *,
    anchored: bool = False,
    stream_outside_json: bool = False,
    base: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Parse structured non-warning JSON metadata (and plain-text `print_timeout`) from `AGY_ERROR:` blocks."""
    merged: dict[str, Any] | None = dict(base) if isinstance(base, dict) else None
    if not text:
        return merged
    blocks = (
        _extract_stream_outside_agy_error_blocks(text)
        if stream_outside_json
        else _scan_agy_error_blocks(text, anchored=anchored)
    )
    for _start, _end, raw, obj in blocks:
        meta_cand = _synthesized_block_meta(raw, obj)
        if isinstance(meta_cand, dict) and not _is_warning_only_err_meta(meta_cand):
            merged = _merge_err_meta(merged, meta_cand)
    return merged


def _create_isolated_agy_home() -> Path:
    """Create a private temp HOME containing only OAuth symlinks and strict deny-all config/settings.

    Prevents `agy` from loading host `~/.gemini/GEMINI.md`, `~/.gemini/plugins/*`,
    `~/.gemini/config/hooks.json`, or global permission allowlists.
    """
    iso_home = Path(tempfile.mkdtemp(prefix="cosci-agy-home-"))
    try:
        with contextlib.suppress(OSError):
            os.chmod(iso_home, 0o700)
        iso_gemini = iso_home / ".gemini"
        iso_app = iso_gemini / "antigravity-cli"
        iso_cfg = iso_gemini / "config"
        iso_gemini.mkdir(mode=0o700, parents=True, exist_ok=True)
        iso_app.mkdir(mode=0o700, parents=True, exist_ok=True)
        iso_cfg.mkdir(mode=0o700, parents=True, exist_ok=True)

        host_home = _resolve_host_home()
        if host_home is not None:
            home_gemini = host_home / ".gemini"
            home_app = home_gemini / "antigravity-cli"
            for fname in _AGY_AUTH_FILES:
                for src_base, dst_base in ((home_gemini, iso_gemini), (home_app, iso_app)):
                    src_fp = src_base / fname
                    dst_fp = dst_base / fname
                    if src_fp.exists() and not dst_fp.exists():
                        with contextlib.suppress(OSError):
                            dst_fp.symlink_to(src_fp)

        strict_config = {
            "userSettings": {
                "globalPermissionGrants": {
                    "allow": [],
                    "deny": list(_AGY_DENY_RULES),
                },
                "permissionGrantsV2Migrated": True,
                "enableTerminalSandbox": True,
            },
        }
        (iso_cfg / "config.json").write_text(json.dumps(strict_config), encoding="utf-8")
        (iso_cfg / ".migrated").write_text("", encoding="utf-8")
        strict_settings = {
            "allowNonWorkspaceAccess": False,
            "permissions": {
                "allow": [],
                "deny": list(_AGY_DENY_RULES),
            },
        }
        (iso_app / "settings.json").write_text(
            json.dumps(strict_settings), encoding="utf-8"
        )
        return iso_home
    except BaseException:
        shutil.rmtree(iso_home, ignore_errors=True)
        raise


def is_too_old(version_text: str | None) -> bool:
    match = _VERSION.search(version_text or "")
    return match is not None and tuple(int(g) for g in match.groups()) < MIN_VERSION


class AgyCliProvider(AgentCliProvider):
    backend_name = "agy_cli"
    runs_own_loop = False

    def _resolve_backend_cfg(self, cfg: Config) -> Any:
        return cfg.llm.agy_cli

    async def _spawn(self, inv: CliInvocation) -> tuple[str, str, int]:
        iso_home = inv.env.get("HOME", "")
        try:
            return await super()._spawn(inv)
        finally:
            if iso_home and Path(iso_home).name.startswith("cosci-agy-home-"):
                shutil.rmtree(iso_home, ignore_errors=True)

    def build_invocation(
        self, spec: AgentCallSpec, ctx: CallContext, capture_dir: Path
    ) -> CliInvocation:
        raw_timeout = int(
            getattr(self._resolve_backend_cfg(self._cfg), "timeout_seconds", 600)
        )
        print_timeout_sec = (
            raw_timeout - 20
            if raw_timeout > 40
            else max(1, raw_timeout - max(1, raw_timeout // 5))
        )
        forced_tool = _forced_single_tool(spec)
        mode_meta: dict[str, Any] = {"mode": "text"}
        schema_path: Path | None = None

        if forced_tool is not None:
            tool_def = next(t for t in spec.tools if t["name"] == forced_tool)
            schema = sanitize_gemini_schema(tool_def.get("input_schema", {"type": "object"}))
            schema_path = capture_dir / "response-schema.json"
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
            mode_meta = {"mode": "forced_tool", "tool_name": forced_tool}
        elif spec.tools:
            schema = _build_multi_tool_schema(spec.tools)
            schema_path = capture_dir / "response-schema.json"
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
            mode_meta = {
                "mode": "multi_tool",
                "tool_names": [str(t["name"]) for t in spec.tools],
            }

        prompt = _render_agy_prompt(spec, mode_meta)
        use_stream_stdin = len(prompt.encode("utf-8")) > _PROMPT_FILE_THRESHOLD_BYTES
        if use_stream_stdin:
            mode_meta["stream_json"] = True

        (capture_dir / "_agy_mode.json").write_text(
            json.dumps(mode_meta), encoding="utf-8"
        )

        settings_path = capture_dir / "_agy_settings.json"
        settings_payload = {
            "allowNonWorkspaceAccess": False,
            "permissions": {
                "allow": [],
                "deny": list(_AGY_DENY_RULES),
            },
        }
        settings_path.write_text(json.dumps(settings_payload), encoding="utf-8")

        iso_home = _create_isolated_agy_home()
        inv_env = {"HOME": str(iso_home)}
        try:
            argv = [
                self._binary,
                "--sandbox",
                "--disable-slash-commands",
                "--settings",
                str(settings_path),
            ]
            if use_stream_stdin:
                argv += ["--input-format", "stream-json", "--output-format", "stream-json"]
            else:
                argv += ["--output-format", "json"]
            argv += [
                "--print-timeout",
                f"{print_timeout_sec}s",
                "--add-dir",
                str(capture_dir),
                "--model",
                spec.route.model,
            ]
            if spec.route.thinking_tokens > 0 and not _NO_EFFORT_MODEL_RE.search(spec.route.model):
                effort = effort_for_thinking_tokens(spec.route.thinking_tokens, top="max")
                argv += ["--effort", effort]
            if schema_path is not None:
                argv += ["--json-schema", str(schema_path)]

            if use_stream_stdin:
                stdin_payload = (
                    json.dumps(
                        {
                            "event": "user",
                            "message": {"role": "user", "content": prompt},
                        }
                    )
                    + "\n"
                )
                return CliInvocation(
                    argv=argv, stdin=stdin_payload, env=inv_env, cwd=str(capture_dir)
                )

            argv += ["-p", prompt]
            return CliInvocation(argv=argv, stdin="", env=inv_env, cwd=str(capture_dir))
        except BaseException:
            shutil.rmtree(iso_home, ignore_errors=True)
            raise

    def parse_outcome(
        self, *, stdout: str, stderr: str, returncode: int, capture_dir: Path
    ) -> CliOutcome:
        mode_path = capture_dir / "_agy_mode.json"
        mode_meta: dict[str, Any] = (
            json.loads(mode_path.read_text(encoding="utf-8"))
            if mode_path.is_file()
            else {"mode": "text"}
        )
        stream_json = bool(mode_meta.get("stream_json", False))
        raw_stdout = stdout or ""
        raw_stderr = stderr or ""
        payload, before_text, after_text = _extract_agy_result_parts(
            raw_stdout, require_stream_result=stream_json
        )
        if payload is None:
            last_err_payload = _find_last_error_result_payload(
                raw_stdout, prefer_stream_result=stream_json
            )
            if last_err_payload is not None:
                err_start, err_end, err_payload_meta, err_payload_diag_obj = (
                    last_err_payload
                )
                before_err_payload = raw_stdout[:err_start]
                after_err_payload = raw_stdout[err_end:]
                agy_err_meta = _extract_stdout_error_meta(
                    before_err_payload, include_stream_error_events=True
                )
                agy_err_meta = _extract_agy_error_meta(
                    raw_stderr, anchored=False, base=agy_err_meta
                )
                effective_err_payload_meta = _select_payload_err_meta(
                    agy_err_meta, err_payload_meta, err_payload_diag_obj
                )
                agy_err_meta = _merge_err_meta(
                    agy_err_meta, effective_err_payload_meta
                )
                agy_err_meta = _extract_stdout_error_meta(
                    after_err_payload,
                    include_stream_error_events=True,
                    base=agy_err_meta,
                )
            else:
                stdout_err_meta = _extract_stdout_error_meta(
                    raw_stdout,
                    include_stream_error_events=True,
                    include_error_payloads=True,
                )
                agy_err_meta = _extract_agy_error_meta(
                    raw_stderr, anchored=False, base=stdout_err_meta
                )
            agy_err_reason = str((agy_err_meta or {}).get("reason") or "").strip().lower()
            stderr_clean = raw_stderr.strip()
            stdout_clean = raw_stdout.strip()
            stderr_diag = _filter_active_agy_errors(
                stderr_clean, agy_err_meta, anchored=False
            ).strip()
            stdout_diag = _extract_diagnostic_stdout(
                stdout_clean,
                stream_json=stream_json,
                has_stderr=bool(stderr_diag),
                active_meta=agy_err_meta,
                only_last_error_result=last_err_payload is not None,
            )
            if stderr_diag and stdout_diag and stdout_diag not in stderr_diag:
                if stderr_diag in stdout_diag:
                    detail = _extract_error_excerpt(stdout_diag, 800)
                else:
                    detail = (
                        f"{_extract_error_excerpt(stderr_diag, 400)} | stdout: "
                        f"{_extract_error_excerpt(stdout_diag, 400)}"
                    )
            else:
                detail = _extract_error_excerpt(
                    stderr_diag or stdout_diag or "no output", 800
                )
            detail = _append_active_meta_summary(detail, agy_err_meta)
            kind = "stream-json result event" if stream_json else "parseable JSON"
            err_msg = f"agy did not emit {kind} (exit {returncode}): {detail}"
            is_print_timeout = _has_print_timeout_signal(
                agy_err_reason=agy_err_reason,
                raw_error=agy_err_meta,
                agy_err_meta=agy_err_meta,
                stderr=stderr_diag,
                stdout=stdout_diag,
            )
            raise _classify_with_meta(
                err_msg,
                agy_err_meta,
                is_print_timeout=is_print_timeout,
            )

        status = str(payload.get("status") or "").strip()
        status_bad = (
            status.upper() != "SUCCESS"
            if stream_json
            else (bool(status) and status.upper() != "SUCCESS")
        )
        structured = payload.get("structured_output")
        response_text = str(payload.get("response") or "").strip()
        finished_reason = str(
            payload.get("finished_reason") or payload.get("finish_reason") or ""
        ).strip().lower()
        raw_error = payload.get("error")
        raw_error_sanitized = (
            _sanitize_diag_value(raw_error)
            if (raw_error is not None and not isinstance(raw_error, bool))
            else raw_error
        )
        raw_error_is_warning = bool(
            (isinstance(raw_error, dict) and _is_non_error_log_only_err_meta(raw_error))
            or (isinstance(raw_error, str) and _is_non_error_log_string(raw_error))
            or (
                isinstance(raw_error, list)
                and raw_error
                and raw_error_sanitized is None
            )
        )
        has_payload_error = (
            False
            if raw_error_is_warning
            else (
                bool(raw_error_sanitized.strip())
                if isinstance(raw_error_sanitized, str)
                else bool(raw_error_sanitized)
            )
        )
        is_timeout_reason = finished_reason in (
            "print_timeout",
            "deadline_exceeded",
            "timeout",
        )
        has_structured_error = _has_structured_error_result_trigger(payload)
        is_error_payload = (
            status_bad
            or has_payload_error
            or has_structured_error
            or is_timeout_reason
            or (returncode != 0 and status.upper() != "SUCCESS")
        )
        if is_error_payload:
            payload_err_meta, payload_diag_str, payload_diag_obj = (
                _extract_error_result_diag(payload, require_error_trigger=False)
            )
        else:
            payload_err_meta, payload_diag_str, payload_diag_obj = None, "", {}

        # Pre-check exit-0 failure triggers using ONLY `AGY_ERROR:` diagnostics
        # (never treating a recovered `stream-json` `event == "error"` as an exit-0 failure).
        # Fold sequentially: before_text -> stderr -> payload error envelope -> after_text.
        agy_err_meta = _extract_stdout_error_meta(
            before_text, include_stream_error_events=False
        )
        agy_err_meta = _extract_agy_error_meta(
            raw_stderr, anchored=False, base=agy_err_meta
        )
        effective_payload_err_meta = _select_payload_err_meta(
            agy_err_meta, payload_err_meta, payload_diag_obj
        )
        agy_err_meta = _merge_err_meta(agy_err_meta, effective_payload_err_meta)
        agy_err_meta = _extract_stdout_error_meta(
            after_text, include_stream_error_events=False, base=agy_err_meta
        )
        stdout_agy_blocks = [
            *_extract_stream_outside_agy_error_blocks(before_text),
            *_extract_stream_outside_agy_error_blocks(after_text),
        ]
        stderr_agy_blocks = _scan_agy_error_blocks(raw_stderr, anchored=False)
        stdout_agy_err_text = "\n".join(
            part
            for part in (
                _extract_outside_error_text(
                    before_text,
                    include_stream_error_events=False,
                    active_meta=agy_err_meta,
                ),
                _extract_outside_error_text(
                    after_text,
                    include_stream_error_events=False,
                    active_meta=agy_err_meta,
                ),
            )
            if part
        )
        stderr_agy_err_text = _extract_agy_error_text(
            raw_stderr, anchored=False, active_meta=agy_err_meta
        )
        stderr_diag = _filter_active_agy_errors(
            raw_stderr.strip(), agy_err_meta, anchored=False
        ).strip()
        agy_err_status = str((agy_err_meta or {}).get("status") or "").strip().upper()
        agy_err_reason = str((agy_err_meta or {}).get("reason") or "").strip().lower()
        empty_output = not response_text and structured is None
        stderr_deadline = "deadline_exceeded" in stderr_diag.lower() and empty_output
        agy_err_timeout = (
            agy_err_status == "DEADLINE_EXCEEDED"
            or agy_err_reason == "print_timeout"
            or "deadline_exceeded" in stdout_agy_err_text.lower()
            or "deadline_exceeded" in stderr_agy_err_text.lower()
            or _has_print_timeout_signal(
                extra_err_meta=[stdout_agy_err_text, stderr_agy_err_text]
            )
        )
        actionable_agy_err = _has_actionable_agy_error(
            [*stdout_agy_blocks, *stderr_agy_blocks], empty_output=empty_output
        )
        if (
            returncode != 0
            or status_bad
            or is_timeout_reason
            or has_payload_error
            or has_structured_error
            or stderr_deadline
            or agy_err_timeout
            or actionable_agy_err
        ):
            # On failure paths, also fold `event`/`type == "error"` metadata
            # and diagnostic lines sequentially in chronological order (both JSON and stream-json modes).
            agy_err_meta = _extract_stdout_error_meta(
                before_text, include_stream_error_events=True
            )
            agy_err_meta = _extract_agy_error_meta(
                raw_stderr, anchored=False, base=agy_err_meta
            )
            effective_payload_err_meta = _select_payload_err_meta(
                agy_err_meta, payload_err_meta, payload_diag_obj
            )
            agy_err_meta = _merge_err_meta(agy_err_meta, effective_payload_err_meta)
            agy_err_meta = _extract_stdout_error_meta(
                after_text, include_stream_error_events=True, base=agy_err_meta
            )
            stdout_agy_err_text = "\n".join(
                part
                for part in (
                    _extract_outside_error_text(
                        before_text,
                        include_stream_error_events=True,
                        active_meta=agy_err_meta,
                    ),
                    _extract_outside_error_text(
                        after_text,
                        include_stream_error_events=True,
                        active_meta=agy_err_meta,
                    ),
                )
                if part
            )
            stderr_agy_err_text = _extract_agy_error_text(
                raw_stderr, anchored=False, active_meta=agy_err_meta
            )
            stderr_diag = _filter_active_agy_errors(
                raw_stderr.strip(), agy_err_meta, anchored=False
            ).strip()
            agy_err_status = (
                str((agy_err_meta or {}).get("status") or "").strip().upper()
            )
            agy_err_reason = (
                str((agy_err_meta or {}).get("reason") or "").strip().lower()
            )
            stderr_deadline = (
                "deadline_exceeded" in stderr_diag.lower() and empty_output
            )
            agy_err_timeout = (
                agy_err_status == "DEADLINE_EXCEEDED"
                or agy_err_reason == "print_timeout"
                or "deadline_exceeded" in stdout_agy_err_text.lower()
                or "deadline_exceeded" in stderr_agy_err_text.lower()
                or _has_print_timeout_signal(
                    extra_err_meta=[stdout_agy_err_text, stderr_agy_err_text]
                )
            )
            raw_error_str = (
                "" if raw_error_is_warning else _format_raw_error(raw_error_sanitized)
            )
            payload_fallback_str = (
                payload_diag_str
                if (payload_diag_str and _diag_obj_has_detail(payload_diag_obj))
                else ""
            )
            payload_superseded = bool(
                effective_payload_err_meta is not None
                and agy_err_meta is not None
                and _err_meta_identities_conflict(
                    effective_payload_err_meta, agy_err_meta
                )
            )
            active_raw_error_str = (
                "" if payload_superseded else (raw_error_str or payload_fallback_str)
            )
            is_print_timeout = _has_print_timeout_signal(
                finished_reason=finished_reason,
                agy_err_reason=agy_err_reason,
                raw_error=None if raw_error_is_warning else raw_error_sanitized,
                agy_err_meta=agy_err_meta,
                extra_err_meta=[stdout_agy_err_text, stderr_agy_err_text],
                stderr=stderr_diag,
            )
            if is_timeout_reason or stderr_deadline or agy_err_timeout:
                primary_to = str(
                    active_raw_error_str
                    or stdout_agy_err_text
                    or stderr_diag
                    or raw_error_str
                    or finished_reason
                    or "unknown agy timeout"
                ).strip()
                to_extra_parts: list[str] = []
                if stdout_agy_err_text and stdout_agy_err_text not in primary_to:
                    to_extra_parts.append(
                        f"stdout: {_extract_error_excerpt(stdout_agy_err_text, 400)}"
                    )
                if (
                    stderr_diag
                    and stderr_diag not in primary_to
                    and stderr_diag not in stdout_agy_err_text
                ):
                    to_extra_parts.append(
                        f"stderr: {_extract_error_excerpt(stderr_diag, 400)}"
                    )
                if to_extra_parts:
                    detail = (
                        f"{_extract_error_excerpt(primary_to, 400)} | "
                        f"{' | '.join(to_extra_parts)}"
                    )
                else:
                    detail = _extract_error_excerpt(primary_to, 800)
                detail = _append_active_meta_summary(detail, agy_err_meta)
                reason_tag = finished_reason or agy_err_reason or "deadline_exceeded"
                err_msg = (
                    f"agy timed out (finished_reason={reason_tag}, status={status}, exit={returncode}): {detail}"
                )
                raise _classify_with_meta(
                    err_msg,
                    agy_err_meta,
                    is_print_timeout=is_print_timeout,
                )
            primary = str(
                active_raw_error_str
                or stdout_agy_err_text
                or stderr_diag
                or raw_error_str
                or finished_reason
                or "unknown agy error"
            ).strip()
            extra_parts: list[str] = []
            if stdout_agy_err_text and stdout_agy_err_text not in primary:
                extra_parts.append(
                    f"stdout: {_extract_error_excerpt(stdout_agy_err_text, 400)}"
                )
            if (
                stderr_diag
                and stderr_diag not in primary
                and stderr_diag not in stdout_agy_err_text
            ):
                extra_parts.append(
                    f"stderr: {_extract_error_excerpt(stderr_diag, 400)}"
                )
            if extra_parts:
                detail = (
                    f"{_extract_error_excerpt(primary, 400)} | {' | '.join(extra_parts)}"
                )
            else:
                detail = _extract_error_excerpt(primary, 800)
            detail = _append_active_meta_summary(detail, agy_err_meta)
            err_msg = f"agy failed (status={status}, exit={returncode}): {detail}"
            classify_text = "\n".join(
                part
                for part in (
                    active_raw_error_str,
                    stdout_agy_err_text,
                    stderr_diag,
                    finished_reason,
                )
                if part
            )
            raise _classify_with_meta(
                err_msg,
                agy_err_meta,
                is_print_timeout=is_print_timeout,
                classify_text=classify_text,
            )

        mode = mode_meta.get("mode", "text")

        tool_uses: list[dict[str, Any]] = []
        stop_reason = "end_turn"
        text_out = response_text

        if mode == "forced_tool":
            if not isinstance(structured, dict):
                parsed_fallback = _extract_json_object(response_text)
                if not isinstance(parsed_fallback, dict):
                    raise CliBackendError(
                        f"agy forced tool {mode_meta['tool_name']!r} missing structured_output"
                    )
                structured = parsed_fallback
            tool_uses.append(
                {
                    "name": mode_meta["tool_name"],
                    "input": structured,
                }
            )
            stop_reason = "tool_use"
            text_out = ""
        elif mode == "multi_tool":
            from_fallback = False
            if not isinstance(structured, dict):
                parsed_fallback = _extract_json_object(response_text)
                if isinstance(parsed_fallback, dict):
                    structured = parsed_fallback
                    from_fallback = True
            if isinstance(structured, dict):
                allowed_tools = {str(n) for n in (mode_meta.get("tool_names") or ())}
                raw_calls = structured.get("tool_calls") or []
                if isinstance(raw_calls, list):
                    for item in raw_calls:
                        if not isinstance(item, dict):
                            continue
                        tname = item.get("tool_name")
                        if (
                            not isinstance(tname, str)
                            or not tname
                            or tname not in allowed_tools
                        ):
                            continue
                        targs = item.get(tname)
                        if not isinstance(targs, dict):
                            targs = {}
                        tool_uses.append({"name": tname, "input": targs})
                if "final_response" in structured or tool_uses or not from_fallback:
                    text_out = str(structured.get("final_response") or "").strip()
            if tool_uses:
                stop_reason = "tool_use"

        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        input_tokens = int(usage.get("input_tokens") or 0)
        output_tokens = int(usage.get("output_tokens") or 0)
        cache_read = int(usage.get("cache_read_tokens") or 0)
        num_turns = max(1, int(payload.get("num_turns") or 1))

        return CliOutcome(
            text=text_out,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read=cache_read,
            cache_write=0,
            num_turns=num_turns,
            reported_cost_usd=None,
            stop_reason=stop_reason,
            raw={"agy_payload": payload, "tool_uses": tool_uses},
        )

    def _assemble_message(
        self, spec: AgentCallSpec, outcome: CliOutcome, capture: CaptureBundle
    ) -> SynthMessage:
        content: list[Any] = []
        if outcome.text:
            content.append(TextBlock(text=outcome.text))
        for idx, tu in enumerate(outcome.raw.get("tool_uses") or [], start=1):
            content.append(
                ToolUseBlock(
                    name=tu["name"],
                    input=tu["input"],
                    id=f"agy_tool_{idx}",
                )
            )
        return SynthMessage(
            content=content,
            stop_reason=outcome.stop_reason,
            usage=Usage(
                input_tokens=outcome.input_tokens,
                output_tokens=outcome.output_tokens,
                cache_read_input_tokens=outcome.cache_read,
                cache_creation_input_tokens=outcome.cache_write,
            ),
            model=spec.route.model,
        )


def _forced_single_tool(spec: AgentCallSpec) -> str | None:
    if spec.tool_choice and spec.tool_choice.get("type") == "tool":
        name = spec.tool_choice.get("name")
        if any(t.get("name") == name for t in spec.tools):
            return str(name)
    if len(spec.tools) == 1 and str(spec.tools[0].get("name", "")).startswith("record_"):
        return str(spec.tools[0]["name"])
    return None


def sanitize_gemini_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Normalize JSON Schema for Agy / Gemini function-declaration compatibility."""
    node = copy.deepcopy(schema)
    return _clean_node(node)


def _clean_node(node: Any) -> Any:
    if isinstance(node, list):
        return [_clean_node(elem) for elem in node]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}

    def _tighten_min(val: int | float) -> None:
        if isinstance(val, bool) or not math.isfinite(val):
            return
        out["minimum"] = max(out["minimum"], val) if "minimum" in out else val

    def _tighten_max(val: int | float) -> None:
        if isinstance(val, bool) or not math.isfinite(val):
            return
        out["maximum"] = min(out["maximum"], val) if "maximum" in out else val

    for k, v in node.items():
        if k in ("$schema", "default", "additionalProperties", "title"):
            continue
        if k == "const":
            if isinstance(v, bool):
                out.setdefault("type", "boolean")
                continue
            if isinstance(v, int):
                _tighten_min(v)
                _tighten_max(v)
                out.setdefault("type", "integer")
                continue
            if isinstance(v, float):
                _tighten_min(v)
                _tighten_max(v)
                out.setdefault("type", "number")
                continue
            if isinstance(v, str):
                out["enum"] = [v]
                out.setdefault("type", "string")
                continue
            if v is None:
                continue
            if isinstance(v, list):
                out.setdefault("type", "array")
                continue
            if isinstance(v, dict):
                out.setdefault("type", "object")
                continue
            continue
        if k == "enum" and isinstance(v, list):
            non_null = [x for x in v if x is not None]
            if not non_null:
                continue
            if all(isinstance(x, str) for x in non_null):
                if "enum" in out and isinstance(out["enum"], list):
                    inter = [x for x in out["enum"] if x in non_null]
                    out["enum"] = inter or out["enum"]
                else:
                    out["enum"] = non_null
                out.setdefault("type", "string")
                continue
            if all(isinstance(x, bool) for x in non_null):
                out.setdefault("type", "boolean")
                continue
            if all(
                isinstance(x, (int, float)) and not isinstance(x, bool)
                for x in non_null
            ):
                finite_vals = [x for x in non_null if math.isfinite(x)]
                if finite_vals:
                    _tighten_min(min(finite_vals))
                    _tighten_max(max(finite_vals))
                inferred_type = (
                    "integer"
                    if all(isinstance(x, int) and not isinstance(x, bool) for x in non_null)
                    else "number"
                )
                out.setdefault("type", inferred_type)
                continue
            continue
        if k in ("properties", "$defs", "definitions") and isinstance(v, dict):
            out[k] = {pk: _clean_node(pv) for pk, pv in v.items()}
        elif k == "items" and isinstance(v, (dict, list)):
            out["items"] = _clean_node(v)
        elif k in ("anyOf", "oneOf", "allOf", "prefixItems") and isinstance(v, list):
            out[k] = [_clean_node(elem) for elem in v]
        elif k == "not" and isinstance(v, dict):
            out["not"] = _clean_node(v)
        elif k == "minimum":
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                _tighten_min(v)
        elif k == "maximum":
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                _tighten_max(v)
        else:
            out[k] = v
    if (
        out.get("type") == "object"
        and not out.get("properties")
        and "$ref" not in out
        and not any(comb in out for comb in ("anyOf", "oneOf", "allOf"))
    ):
        out["properties"] = {"_note": {"type": "string"}}
    return out


def _build_multi_tool_schema(tools: list[dict[str, Any]]) -> dict[str, Any]:
    tool_names = [str(t["name"]) for t in tools]
    item_props: dict[str, Any] = {
        "tool_name": {
            "type": "string",
            "enum": tool_names,
            "description": "Exact name of the tool to invoke.",
        }
    }
    for t in tools:
        tname = str(t["name"])
        raw_schema = t.get("input_schema") or {"type": "object"}
        cleaned = sanitize_gemini_schema(raw_schema)
        if t.get("description"):
            cleaned["description"] = str(t["description"])[:400]
        item_props[tname] = cleaned

    return {
        "type": "object",
        "properties": {
            "tool_calls": {
                "type": "array",
                "description": (
                    "List of tool calls to execute on this turn. Populate the property "
                    "matching `tool_name` with that tool's arguments."
                ),
                "items": {
                    "type": "object",
                    "properties": item_props,
                    "required": ["tool_name"],
                },
            },
            "final_response": {
                "type": "string",
                "description": "Plain-text final response when no tool call is needed.",
            },
        },
        "required": ["tool_calls"],
    }


def _render_agy_prompt(spec: AgentCallSpec, mode_meta: dict[str, Any]) -> str:
    parts: list[str] = [
        "IMPORTANT: Do NOT invoke built-in shell, bash, file-write, or web tools. "
        "Respond directly in a single turn using ONLY the structured output schema.",
    ]
    sys_text = build_system_prompt(spec)
    if sys_text:
        parts.append(f"## System Instructions\n{sys_text}")

    user_body = "\n\n".join(b.text for b in spec.user_blocks if b.text.strip())
    if user_body:
        parts.append(f"## Task\n{user_body}")

    if spec.extra_messages:
        parts.append("## Prior Conversation & Tool Outputs\n" + _render_agy_thread(spec.extra_messages))

    mode = mode_meta.get("mode")
    if mode == "forced_tool":
        tname = mode_meta["tool_name"]
        tdef = next((t for t in spec.tools if t["name"] == tname), {})
        parts.append(
            f"## Required Output (`{tname}`)\n"
            f"{tdef.get('description', '')}\n"
            "Emit a single JSON object matching the schema."
        )
    elif mode == "multi_tool":
        catalog_lines = ["## Available Tools (invoke via `tool_calls` in your JSON output)"]
        for t in spec.tools:
            catalog_lines.append(f"- `{t['name']}`: {t.get('description', '')}")
        catalog_lines.append(
            "\nTo call a tool, add an entry to `tool_calls` with `tool_name` set to "
            "that tool's name and populate the matching `<tool_name>` object with its "
            "required arguments. When ready to commit your final structured record "
            "(e.g. `record_hypothesis` or `record_review`), emit a single `tool_calls` "
            "entry for that `record_*` tool."
        )
        parts.append("\n".join(catalog_lines))

    return "\n\n".join(parts)


def _render_agy_thread(messages: list[dict[str, Any]]) -> str:
    out: list[str] = []
    for msg in messages:
        role = str(msg.get("role", "user")).capitalize()
        content = msg.get("content")
        if isinstance(content, str):
            out.append(f"### {role}\n{content}")
            continue
        chunks: list[str] = []
        for block in content or []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                chunks.append(str(block.get("text", "")))
            elif btype == "tool_use":
                chunks.append(
                    f"[called {block.get('name')} with "
                    f"{json.dumps(block.get('input', {}), default=str)[:3000]}]"
                )
            elif btype == "tool_result":
                body = block.get("content")
                text = body if isinstance(body, str) else json.dumps(body, default=str)
                chunks.append(f"[tool_result id={block.get('tool_use_id', '')}]\n{text[:8000]}")
        if chunks:
            out.append(f"### {role}\n" + "\n\n".join(chunks))
    return "\n\n".join(out)


__all__ = ["MIN_VERSION", "AgyCliProvider", "is_too_old", "sanitize_gemini_schema"]
