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
_GO_RPC_ERR_CODE_RE = re.compile(
    r"(?<![a-z0-9_])rpc[ \t]+error:[ \t]*code[ \t]*=[ \t]*([A-Za-z_]+)",
    re.I,
)
_GO_GRPC_STATUS_NAME_MAP: dict[str, str] = {
    "deadlineexceeded": "DEADLINE_EXCEEDED",
    "deadline_exceeded": "DEADLINE_EXCEEDED",
    "unavailable": "UNAVAILABLE",
    "resourceexhausted": "RESOURCE_EXHAUSTED",
    "resource_exhausted": "RESOURCE_EXHAUSTED",
    "internal": "INTERNAL",
    "invalidargument": "INVALID_ARGUMENT",
    "invalid_argument": "INVALID_ARGUMENT",
    "unauthenticated": "UNAUTHENTICATED",
    "permissiondenied": "PERMISSION_DENIED",
    "permission_denied": "PERMISSION_DENIED",
    "notfound": "NOT_FOUND",
    "not_found": "NOT_FOUND",
    "failedprecondition": "FAILED_PRECONDITION",
    "failed_precondition": "FAILED_PRECONDITION",
    "unimplemented": "UNIMPLEMENTED",
}
_GRPC_INT_STATUS_MAP: dict[int, str] = {
    3: "INVALID_ARGUMENT",
    4: "DEADLINE_EXCEEDED",
    5: "NOT_FOUND",
    7: "PERMISSION_DENIED",
    8: "RESOURCE_EXHAUSTED",
    9: "FAILED_PRECONDITION",
    12: "UNIMPLEMENTED",
    13: "INTERNAL",
    14: "UNAVAILABLE",
    16: "UNAUTHENTICATED",
}
_PRINT_TIMEOUT_PHRASE_RE = re.compile(
    r"(?<![a-z0-9_])print[ \t]+timeout[ \t]+after\b",
    re.I,
)
_AGY_STDERR_PRINT_TIMEOUT_RE = re.compile(
    r"(?m)^[ \t]*\[agy\][ \t]+print[ \t]+timeout[ \t]+after\b",
    re.I,
)
_GO_HTTP_EOF_TRANSIENT_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(?:Get|Post|Put|Delete|Patch|Head)[ \t]+"
    r'(?:"[^"\r\n]+"|\\"[^"\\\r\n]+\\")'
    r":[ \t]*(?:unexpected[ \t]+)?EOF"
    r"(?![A-Za-z0-9_])",
    re.I,
)
_GO_DIAL_TCP_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9_])dial[ \t]+tcp[46]?(?:[: \t]|$)",
    re.I,
)
_GO_IO_TIMEOUT_SUFFIX_RE = re.compile(
    r":[ \t]*i/o[ \t]+timeout(?![A-Za-z0-9_])",
    re.I,
)


def _extract_go_rpc_status(text: str) -> str:
    """Return canonical SNAKE_CASE gRPC status from the outermost `rpc error: code = ...` on the last matching line (promoting past `INTERNAL` wrappers), or `""`."""
    if not text or "rpc" not in text.lower():
        return ""
    found = ""
    for ln in text.splitlines():
        if "rpc" not in ln.lower():
            continue
        for m in _GO_RPC_ERR_CODE_RE.finditer(ln):
            mapped = _GO_GRPC_STATUS_NAME_MAP.get(m.group(1).lower())
            if mapped:
                found = mapped
                if mapped != "INTERNAL":
                    break
    return found


def _is_go_http_transport_transient(text: str) -> bool:
    """Return True iff *text* matches Go HTTP transport EOF or `dial tcp ...: i/o timeout` in O(N)."""
    if not text:
        return False
    if _GO_HTTP_EOF_TRANSIENT_RE.search(text) is not None:
        return True
    low = text.lower()
    if "dial" in low and "i/o" in low:
        for ln in text.splitlines():
            m_dial = _GO_DIAL_TCP_PREFIX_RE.search(ln)
            if (
                m_dial is not None
                and _GO_IO_TIMEOUT_SUFFIX_RE.search(ln, m_dial.start()) is not None
            ):
                return True
    return False


def _is_transient_err_text(text: str) -> bool:
    """Return True iff *text* matches shared retry transient heuristics or Go HTTP transport errors."""
    return bool(text) and (
        is_transient(text) or _is_go_http_transport_transient(text)
    )


def _coerce_int_error_code(val: Any) -> int | None:
    """Parse an integer HTTP/gRPC error code from int/integral float/numeric str, else None."""
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if math.isfinite(val) and val.is_integer() else None
    if isinstance(val, str):
        s = val.strip()
        if s and s.isascii():
            num_part = s[1:] if s.startswith("+") else s
            if num_part.isdigit():
                trimmed = num_part.lstrip("0") or "0"
                if len(trimmed) <= 4:
                    return int(trimmed)
    return None


def _apply_native_error_code_fields(target: dict[str, Any]) -> None:
    """Map native `agy` `(error_code, code_kind)` fields onto canonical `code`/`status`."""
    ec_int = _coerce_int_error_code(target.get("error_code"))
    if ec_int is None:
        return
    ck = str(target.get("code_kind") or "").strip().lower()
    if ck == "grpc":
        mapped_status = _GRPC_INT_STATUS_MAP.get(ec_int)
        if mapped_status:
            cur_status = _norm_err_identity(target.get("status"))
            mapped_low = mapped_status.lower()
            if (
                cur_status in ("", *_GENERIC_WRAPPER_STATUSES)
                or (
                    mapped_low in _TERMINAL_CLIENT_ERR_STATUSES
                    and cur_status not in _TERMINAL_CLIENT_ERR_STATUSES
                )
                or (
                    mapped_low == "resource_exhausted"
                    and cur_status in _TRANSIENT_ERR_STATUSES
                )
            ):
                target["status"] = mapped_status
    elif (
        (ck == "http" and ec_int != 0 and not (200 <= ec_int < 300))
        or (not ck and 400 <= ec_int <= 599)
    ):
        cur_code = _norm_err_code(target.get("code"))
        ec_str = str(ec_int)
        if not cur_code or (
            cur_code == "500"
            and (ec_str in _TERMINAL_CLIENT_ERR_CODES or ec_str in ("429", "529"))
        ):
            target["code"] = ec_int
_HTTP_CODES_ALT = r"400|401|403|404|422|429|500|502|503|504|529"
_HTTP_CODE_WITH_REASON_ALT = (
    r"400(?=(?:\s*:\s*|\s+)(?:bad\s+request|client\s+error)(?![a-z0-9_]))"
    r"|401(?=(?:\s*:\s*|\s+)(?:unauthorized|unauthenticated|client\s+error)(?![a-z0-9_]))"
    r"|403(?=(?:\s*:\s*|\s+)(?:forbidden|permission\s+denied|client\s+error)(?![a-z0-9_]))"
    r"|404(?=(?:\s*:\s*|\s+)(?:not\s+found|client\s+error)(?![a-z0-9_]))"
    r"|422(?=(?:\s*:\s*|\s+)(?:unprocessable|client\s+error)(?![a-z0-9_]))"
    r"|429(?=(?:\s*:\s*|\s+)(?:too\s+many\s+requests|rate\s+limit|client\s+error)(?![a-z0-9_]))"
    r"|500(?=(?:\s*:\s*|\s+)(?:internal\s+server\s+error|internal\s+error|server\s+error)(?![a-z0-9_]))"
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
    rf"|(?<![a-z0-9_])(?:http[\s_]*)?status(?:[\s_]*code)?\s*(?:[:=]\s*)?({_HTTP_CODES_ALT})"
    rf"|(?<![\w.,])({_HTTP_CODE_WITH_REASON_ALT})"
    rf"|^\s*({_HTTP_CODES_ALT})\s*$"
    rf")(?!\w)(?!\.\d)(?!/\d)"
    rf"{_HTTP_UNIT_SUFFIX_NEG_LA}",
    re.I,
)
_WEAK_HTTP_CODE_RE = re.compile(
    rf"(?:"
    rf"(?<![a-z0-9_])(?:error[\s_]*)?code\s*(?:[:=]\s*)?({_HTTP_CODES_ALT})"
    rf"|(?<![a-z0-9_])error\s*(?:[:=]\s*)?({_HTTP_CODES_ALT})"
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
    "error_code",
    "code_kind",
    "reason",
    "retryable",
    "message",
    "msg",
    "short_error",
    "level",
    "severity",
    "finish_reason",
    "finished_reason",
)
_BENIGN_FINISH_REASONS: frozenset[str] = frozenset(
    {"ok", "done", "success", "stop", "end_turn"}
)
_PRINT_TIMEOUT_DIAG_KEYS: tuple[str, ...] = (
    "reason",
    "finished_reason",
    "finish_reason",
    "status",
    "error",
    "detail",
    "details",
    "message",
    "msg",
    "short_error",
    "error_code",
    "code_kind",
)
_TRUNCATED_UNPARSED = object()
_MAX_DIAG_DEPTH = 64
_ERROR_RESULT_DIAG_KEYS: tuple[str, ...] = (
    "status",
    "error",
    "detail",
    "details",
    "code",
    "error_code",
    "code_kind",
    "reason",
    "retryable",
    "message",
    "msg",
    "short_error",
    "finished_reason",
    "finish_reason",
)
_JSON_KEY_COLON_PREFIX_RE = re.compile(r'"\s*:\s*$')
_BRACKET_TAG_PREFIX_RE = re.compile(r"\s*\[([A-Za-z0-9_.:/ +=,-]{1,64})\]\s*")
_JSON_PRIMITIVE_ITEM_PAT = (
    r"(?:true|false|null|-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?)"
)
_JSON_PRIMITIVE_LIST_INNER_RE = re.compile(
    rf"\s*{_JSON_PRIMITIVE_ITEM_PAT}(?:\s*,\s*{_JSON_PRIMITIVE_ITEM_PAT})*\s*"
)


def _is_bracket_tag_prefix(text: str) -> bool:
    """Return True iff *text* is a single non-JSON log `[tag]` prefix (excluding JSON primitive lists)."""
    m = _BRACKET_TAG_PREFIX_RE.fullmatch(text)
    if m is None:
        return False
    return _JSON_PRIMITIVE_LIST_INNER_RE.fullmatch(m.group(1)) is None


def _match_bracket_tag_prefix(text: str) -> re.Match[str] | None:
    """Return leading non-JSON log `[tag]` match at offset 0 of *text*, else None."""
    m = _BRACKET_TAG_PREFIX_RE.match(text)
    if m is None:
        return None
    if _JSON_PRIMITIVE_LIST_INNER_RE.fullmatch(m.group(1)) is not None:
        return None
    return m
_TRANSIENT_ERR_STATUSES: frozenset[str] = frozenset(
    {"unavailable", "resource_exhausted", "deadline_exceeded", "internal"}
)
_TRANSIENT_ERR_REASONS: frozenset[str] = frozenset(
    {"rate_limit", "quota_exceeded", "overloaded"}
)
_TRANSIENT_ERR_CODES: frozenset[str] = frozenset({"429", "500", "502", "503", "504", "529"})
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
    r"econnreset|etimedout|fetch failed|(?<![\w.,])(?:429|529|500|502|503|504)(?!\w)|"
    r"(?<![a-z0-9_])(?:invalid_argument|unauthenticated|permission_denied|not_found|"
    r"failed_precondition|unimplemented)(?![a-z0-9_])|"
    r"(?<![\w.,])(?:400|401|403|404|422)(?!\w)|"
    r"(?<![a-z0-9_])rpc[ \t]+error:[ \t]*code[ \t]*=|"
    r"(?<![a-z0-9_])print[ \t]+timeout[ \t]+after\b|"
    r":[ \t]*i/o[ \t]+timeout(?![a-z0-9_])|"
    r":[ \t]*(?:unexpected[ \t]+)?eof(?![a-z0-9_])",
    re.I,
)
_STDERR_SIGNAL_RE = re.compile(
    r"agy_error|resource_exhausted|rate[\s_]?limit|usage limit|quota[\s_]?exceeded|"
    r"too many requests|overloaded|deadline_exceeded|timed out|"
    r"internal server error|connection error|network error|socket hang up|"
    r"econnreset|etimedout|fetch failed|(?<![\w.,])(?:429|529|500|502|503|504)(?!\w)|"
    r"(?<![a-z0-9_])rpc[ \t]+error:[ \t]*code[ \t]*=|"
    r"(?<![a-z0-9_])print[ \t]+timeout[ \t]+after\b|"
    r":[ \t]*i/o[ \t]+timeout(?![a-z0-9_])|"
    r":[ \t]*(?:unexpected[ \t]+)?eof(?![a-z0-9_])",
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
        transient_lines = [ln for ln in signal_lines if _is_transient_err_text(ln)]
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
        if _has_actionable_error_field(err_val):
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
    {
        "code",
        "error_code",
        "code_kind",
        "reason",
        "retryable",
        "detail",
        "details",
        "msg",
        "message",
        "short_error",
        "error",
        "severity",
        "level",
    }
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


def _is_finite_number(val: Any) -> bool:
    """Return True iff *val* is a non-bool finite int or float without overflowing huge ints."""
    if isinstance(val, bool):
        return False
    if isinstance(val, int):
        return True
    return isinstance(val, float) and math.isfinite(val)


def _coerce_nonneg_int(val: Any, *, default: int = 0) -> int:
    """Safely coerce a usage/turn count to a non-negative int without raising ValueError/TypeError."""
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val if val >= 0 else default
    if isinstance(val, float):
        if math.isfinite(val) and val >= 0:
            return int(val)
        return default
    if isinstance(val, str):
        s = val.strip()
        if s and s.isascii() and s.isdigit():
            try:
                return int(s)
            except ValueError:
                return default
    return default


def _is_split_line_truncated_agy_error_json(
    body: str, *, allow_generic_error_status: bool = False
) -> bool:
    """Return True iff truncated `{...` *body* on the line after bare `AGY_ERROR:` is an eligible error metadata body."""
    if not _is_unclosed_brace_fragment(body):
        return False
    rf = _parse_truncated_json_root_fields(body)
    if not rf:
        return False
    if (
        "event" in rf
        or "response" in rf
        or "structured_output" in rf
        or "usage" in rf
        or "num_turns" in rf
        or "finished_reason" in rf
        or "finish_reason" in rf
    ):
        return False
    for lvl_key in ("level", "severity"):
        if lvl_key in rf:
            lv = rf[lvl_key]
            if not isinstance(lv, str) or lv.strip().lower() not in _AGY_SPLIT_ALLOWED_LEVELS:
                return False
    st = rf.get("status")
    status_up = st.strip().upper() if isinstance(st, str) else ""
    if status_up == "SUCCESS":
        return False
    if status_up in _AGY_KNOWN_RESULT_STATUSES:
        return allow_generic_error_status or bool(
            _AGY_SPLIT_ERROR_META_KEYS.intersection(rf)
        )
    return bool(_AGY_SPLIT_ERROR_META_KEYS.intersection(rf)) or bool(status_up)


def _has_non_benign_finish_reason(meta: Any) -> bool:
    """Return True iff *meta* carries a non-empty `finish_reason`/`finished_reason` outside benign stop tokens."""
    if not isinstance(meta, dict):
        return False
    for fk in ("finished_reason", "finish_reason"):
        fv = meta.get(fk)
        if fv is None or fv is False or fv == 0 or fv == [] or fv == {}:
            continue
        if isinstance(fv, str):
            fs = fv.strip().lower()
            if fs and fs not in _BENIGN_FINISH_REASONS:
                return True
        else:
            return True
    return False


def _is_non_error_json_log(obj: Any) -> bool:
    """Return True iff *obj* is a structured non-error JSON log dict (`debug`/`info`/`warn`)."""
    if not isinstance(obj, dict) or _has_non_benign_finish_reason(obj):
        return False
    lvl = str(obj.get("level") or "").strip().lower()
    sev = str(obj.get("severity") or "").strip().lower()
    if lvl and lvl not in _NON_ERROR_LOG_LEVELS:
        return False
    if sev and sev not in _NON_ERROR_LOG_LEVELS:
        return False
    return bool(lvl or sev)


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


def _is_benign_truncated_error_val(ev: Any) -> bool:
    """Return True iff a depth-1 `error`/`detail`/`details` value in a truncated JSON log is empty or benign."""
    if ev is _TRUNCATED_UNPARSED:
        return False
    if ev is None or ev is False:
        return True
    if ev is True:
        return False
    if isinstance(ev, str):
        return not ev.strip() or _is_non_error_log_string(ev)
    if isinstance(ev, (dict, list)):
        if _is_empty_diag_container(ev):
            return True
        san, _saw_b, _mod = _sanitize_diag_tree(ev, strip_response_keys=True)
        return san is None
    return False


def _is_benign_truncated_finish_reason_val(rk: str, rv: Any) -> bool:
    """Return True iff a depth-1 `reason`/`finish_reason`/`finished_reason` value is benign."""
    if rv is _TRUNCATED_UNPARSED:
        return False
    if rk in ("finish_reason", "finished_reason") and (
        rv is None or rv is False or rv == 0 or rv == [] or rv == {}
    ):
        return True
    return isinstance(rv, str) and rv.strip().lower() in _BENIGN_FINISH_REASONS


def _parse_truncated_json_root_fields_with_tail(
    body: str,
) -> tuple[dict[str, Any], str | None, str]:
    """Parse depth-1 keys/values of an unclosed `{...` JSON fragment plus `(trunc_key, trunc_tail)`."""
    had_trailing_ws = bool(body) and body[-1].isspace()
    s = (body or "").strip()
    if not s.startswith("{"):
        return {}, None, ""
    n = len(s)
    decoder = json.JSONDecoder()
    fields: dict[str, Any] = {}
    trunc_key: str | None = None
    trunc_tail = ""

    def _store_root_field(key: str, val: Any) -> None:
        if key in ("level", "severity") and key in fields:
            prev = fields[key]
            if not (
                isinstance(prev, str)
                and prev.strip().lower() in _NON_ERROR_LOG_LEVELS
            ):
                return
        elif key in ("reason", "finish_reason", "finished_reason") and key in fields:
            if not _is_benign_truncated_finish_reason_val(key, fields[key]):
                return
        elif key in ("error", "detail", "details") and key in fields:
            if not _is_benign_truncated_error_val(fields[key]):
                return
        fields[key] = val

    i = 1
    while i < n:
        while i < n and s[i] in " \t\r\n,":
            i += 1
        if i >= n or s[i] == "}":
            break
        if s[i] != '"':
            break
        try:
            key, j = decoder.raw_decode(s, i)
        except (json.JSONDecodeError, ValueError, RecursionError):
            break
        if not isinstance(key, str):
            break
        i = j
        while i < n and s[i] in " \t\r\n":
            i += 1
        if i >= n or s[i] != ":":
            break
        i += 1
        while i < n and s[i] in " \t\r\n":
            i += 1
        if i >= n:
            _store_root_field(key, _TRUNCATED_UNPARSED)
            trunc_key = key
            trunc_tail = ""
            break
        ch = s[i]
        if ch in "{[":
            depth = 0
            in_str = False
            esc = False
            k = i
            closed = False
            while k < n:
                c = s[k]
                if in_str:
                    if esc:
                        esc = False
                    elif c == "\\":
                        esc = True
                    elif c == '"':
                        in_str = False
                else:
                    if c == '"':
                        in_str = True
                    elif c in "{[":
                        depth += 1
                    elif c in "}]":
                        depth -= 1
                        if depth == 0:
                            closed = True
                            k += 1
                            break
                k += 1
            parsed_cont: Any = _TRUNCATED_UNPARSED
            if closed:
                try:
                    parsed_cont = json.loads(s[i:k])
                except (json.JSONDecodeError, ValueError, RecursionError):
                    parsed_cont = _TRUNCATED_UNPARSED
            _store_root_field(key, parsed_cont)
            if not closed:
                trunc_key = key
                trunc_tail = s[i:] + (" " if had_trailing_ws else "")
                break
            i = k
            continue
        try:
            val, next_i = decoder.raw_decode(s, i)
        except (json.JSONDecodeError, ValueError, RecursionError):
            _store_root_field(key, _TRUNCATED_UNPARSED)
            trunc_key = key
            trunc_tail = s[i:] + (" " if had_trailing_ws else "")
            break
        if (
            next_i == n
            and isinstance(val, (int, float))
            and not isinstance(val, bool)
            and not had_trailing_ws
        ):
            _store_root_field(key, _TRUNCATED_UNPARSED)
            trunc_key = key
            trunc_tail = s[i:]
            break
        _store_root_field(key, val)
        i = next_i
    return fields, trunc_key, trunc_tail


def _parse_truncated_json_root_fields(body: str) -> dict[str, Any]:
    """Parse depth-1 keys/values of an unclosed `{...` JSON fragment without descending into nested containers."""
    return _parse_truncated_json_root_fields_with_tail(body)[0]


def _is_truncated_non_error_json_log(body: str) -> bool:
    """Return True iff *body* is an unclosed JSON fragment whose depth-1 root is a non-error log."""
    if not _is_unclosed_brace_fragment(body):
        return False
    fields = _parse_truncated_json_root_fields(body)
    if not fields:
        return False
    has_non_err_level = False
    for lk in ("level", "severity"):
        if lk not in fields:
            continue
        lv = fields[lk]
        if not isinstance(lv, str):
            return False
        if lv.strip().lower() not in _NON_ERROR_LOG_LEVELS:
            return False
        has_non_err_level = True
    if not has_non_err_level:
        return False
    if (
        "code" in fields
        or "error_code" in fields
        or "code_kind" in fields
        or "status" in fields
        or "retryable" in fields
    ):
        return False
    for ek in ("error", "detail", "details", "short_error"):
        if ek in fields and not _is_benign_truncated_error_val(fields[ek]):
            return False
    for rk in ("reason", "finish_reason", "finished_reason"):
        if rk in fields and not _is_benign_truncated_finish_reason_val(rk, fields[rk]):
            return False
    return True


def _is_truncated_response_json(body: str) -> bool:
    """Return True iff *body* is an unclosed JSON fragment with depth-1 `response`/`structured_output` and no root error."""
    if not _is_unclosed_brace_fragment(body):
        return False
    fields, trunc_key, trunc_tail = _parse_truncated_json_root_fields_with_tail(body)
    if "response" not in fields and (
        "structured_output" not in fields or fields["structured_output"] is None
    ):
        return False
    for evk in ("event", "type"):
        if evk in fields:
            ev_val = fields[evk]
            if isinstance(ev_val, str) and ev_val.strip().lower() == "error":
                return False
    for lk in ("level", "severity"):
        if lk in fields:
            lv = fields[lk]
            if not isinstance(lv, str) or lv.strip().lower() not in _NON_ERROR_LOG_LEVELS:
                return False
    for ck in ("code", "error_code"):
        if ck in fields:
            cv = fields[ck]
            if cv is _TRUNCATED_UNPARSED or _has_structured_err_code_or_reason({ck: cv}):
                return False
    if "retryable" in fields:
        return False
    status_sv = fields.get("status")
    status_up_r = status_sv.strip().upper() if isinstance(status_sv, str) else ""
    for ek in ("error", "detail", "details"):
        if ek not in fields:
            continue
        ev_r = fields[ek]
        if ev_r is _TRUNCATED_UNPARSED:
            return False
        if status_up_r in _NON_ERROR_RESULT_STATUSES:
            if ek == "error":
                if _has_actionable_error_field(ev_r):
                    return False
            elif _has_structured_err_detail(ev_r):
                return False
        elif not _is_benign_truncated_error_val(ev_r):
            return False
    for mk in ("message", "msg", "short_error"):
        if mk not in fields:
            continue
        mv_r = fields[mk]
        if mv_r is _TRUNCATED_UNPARSED:
            if trunc_key == mk:
                tail_l = trunc_tail.lstrip()
                if tail_l.startswith('"'):
                    unesc_m = _unescape_truncated_json_str(tail_l).strip()
                    if unesc_m and (
                        _synthesize_text_err_meta(unesc_m) is not None
                        or _is_transient_err_text(unesc_m)
                    ):
                        return False
                elif tail_l.startswith("{"):
                    sub_m, sub_d = _extract_truncated_json_error_diag(
                        tail_l, inside_err_field=True
                    )
                    if sub_m is not None or sub_d:
                        return False
                elif tail_l.startswith("["):
                    if _extract_truncated_array_error_items(
                        tail_l,
                        parent_key=mk,
                        benign_status=status_up_r in _NON_ERROR_RESULT_STATUSES,
                    ):
                        return False
        elif (
            isinstance(mv_r, str)
            and mv_r.strip()
            and (
                _synthesize_text_err_meta(mv_r) is not None
                or _is_transient_err_text(mv_r)
            )
        ) or (isinstance(mv_r, (dict, list)) and _has_structured_err_detail(mv_r)):
            return False
    if "status" in fields and (
        not isinstance(status_sv, str) or status_up_r not in _NON_ERROR_RESULT_STATUSES
    ):
        return False
    for rk in ("reason", "finish_reason", "finished_reason"):
        if rk in fields and not _is_benign_truncated_finish_reason_val(rk, fields[rk]):
            return False
    return True


def _is_truncated_stream_error_event(body: str) -> bool:
    """Return True iff *body* is an unclosed JSON fragment carrying an `event`/`type == 'error'` or truncated error `event == 'result'`."""
    if not _is_unclosed_brace_fragment(body) or _is_truncated_non_error_json_log(body):
        return False
    fields = _parse_truncated_json_root_fields(body)
    ev = fields.get("event")
    tp = fields.get("type")
    ev_low = ev.strip().lower() if isinstance(ev, str) else ""
    tp_low = tp.strip().lower() if isinstance(tp, str) else ""
    if ev_low == "error" or tp_low == "error":
        return True
    if ev_low == "result":
        t_meta, t_diag = _extract_truncated_json_error_diag(body)
        return t_meta is not None or bool(t_diag)
    return False


def _raw_decode_linear(
    decoder: json.JSONDecoder,
    text: str,
    pos: int,
    line_end: int,
    *,
    has_line_close: bool = False,
) -> tuple[Any, int, int | None]:
    """Decode one JSON container at *pos* in amortized O(span) without full-text `JSONDecodeError` newline scans.

    Returns `(obj, end_pos, decode_err_pos)`. Avoids calling `decoder.raw_decode(text, pos)` on full *text*
    so CPython's `JSONDecodeError.__init__` never runs O(pos) `doc.count('\\n', 0, err.pos)` scans.
    """
    n = len(text)
    if pos >= n:
        return None, -1, pos
    if has_line_close and line_end > pos:
        win_end = line_end
    else:
        if line_end < n:
            nl2_limit = pos + 256
            if nl2_limit > n:
                nl2_limit = n
            if line_end + 1 < nl2_limit:
                nl2 = text.find("\n", line_end + 1, nl2_limit)
                two_line_end = nl2_limit if nl2 == -1 else nl2 + 1
            else:
                two_line_end = nl2_limit
        else:
            two_line_end = n
        win_end = max(two_line_end, pos + 64)
        if win_end > pos + 256:
            win_end = pos + 256
        if win_end > n:
            win_end = n
    win_size = 1024
    while True:
        seg = text[pos:win_end]
        try:
            obj, rel_end = decoder.raw_decode(seg, 0)
            return obj, pos + rel_end, None
        except (RecursionError, ValueError) as exc:
            if not isinstance(exc, json.JSONDecodeError):
                return None, -1, pos
            seg_len = len(seg)
            if win_end >= n:
                return None, -1, pos + exc.pos
            is_trunc_at_win = (
                exc.pos >= seg_len
                or exc.msg.startswith("Unterminated string")
                or (exc.msg.startswith("Invalid \\u") and exc.pos + 6 >= seg_len)
                or (exc.pos + 10 >= seg_len and exc.msg.startswith("Expecting value"))
                or (
                    exc.pos + 2 >= seg_len
                    and exc.pos < seg_len
                    and seg[exc.pos] in "-0123456789.eE+"
                )
            )
            if not is_trunc_at_win:
                return None, -1, pos + exc.pos
            next_win = pos + win_size
            while next_win <= win_end:
                win_size *= 4
                next_win = pos + win_size
            win_size *= 4
            win_end = n if next_win >= n else next_win


def _line_brace_close_end(text: str, start: int, end: int | None = None) -> int:
    """Return index right after matching `}` if `{` at *start* closes before *end*, else -1."""
    lim = len(text) if end is None else end
    if text.find("}", start, lim) == -1:
        return -1
    depth = 0
    in_str = False
    esc = False
    for i in range(start, lim):
        ch = text[i]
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
                return i + 1
    return -1


def _line_closes_brace_object(line: str, start: int) -> bool:
    """Return True iff the `{` at *start* in *line* closes to depth 0 before end of *line*."""
    return _line_brace_close_end(line, start) != -1


def _bracket_closes_before(
    text: str, bracket_pos: int, limit: int, *, max_len: int = 80
) -> int:
    """If `[` at *bracket_pos* closes within *max_len* chars before *limit*/newline, return pos after `]`, else -1."""
    scan_limit = limit if limit <= bracket_pos + max_len else bracket_pos + max_len
    nl = text.find("\n", bracket_pos, scan_limit)
    scan_end = nl if nl != -1 else scan_limit
    rbr = text.find("]", bracket_pos + 1, scan_end)
    if rbr == -1:
        return -1
    if (
        text.find("[", bracket_pos + 1, rbr) == -1
        and text.find('"', bracket_pos + 1, rbr) == -1
    ):
        return rbr + 1
    depth = 0
    in_str = False
    esc = False
    for i in range(bracket_pos, scan_end):
        ch = text[i]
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
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return i + 1
    return -1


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
    if _line_brace_close_end(text, brace_pos, first_nl) != -1:
        return first_nl

    # Track whether the outer truncated fragment is currently inside an unclosed JSON string
    # so indented recovery on stderr only triggers on clean non-string outer breaks.
    outer_in_str = False
    outer_esc = False

    def _advance_outer_str_state(seg: str) -> None:
        nonlocal outer_in_str, outer_esc
        for ch in seg:
            if outer_in_str:
                if outer_esc:
                    outer_esc = False
                elif ch == "\\":
                    outer_esc = True
                elif ch == '"':
                    outer_in_str = False
            elif ch == '"':
                outer_in_str = True

    def _is_acceptable_recovery_dict(cand_obj: Any, is_col0: bool) -> bool:
        if not isinstance(cand_obj, dict):
            return False
        if stop_on_valid_col0_json:
            return True
        is_err_record = (
            _extract_stream_error_event_meta(cand_obj) is not None
            or _has_structured_err_detail(cand_obj)
            or _extract_error_result_payload(cand_obj)[0] is not None
        )
        return is_err_record or (is_col0 and _is_agy_result_payload(cand_obj))

    if not stop_on_valid_col0_json:
        _advance_outer_str_state(text[brace_pos:first_nl])
    line1_start = text.rfind("\n", 0, brace_pos) + 1
    line_start = first_nl + 1
    # Linear O(N) delimiter stack tracking open multiline `{`/`[` containers so nested
    # recovery dicts inside valid enclosing objects/arrays are deferred and discarded when
    # the enclosing JSON container closes, while preserving unclosed line-2 recovery.
    delim_stack: list[tuple[str, tuple[int, int, bool, bool] | None]] = []
    if brace_pos + 1 < first_nl:
        line1_tail = text[brace_pos + 1 : first_nl]
        if "{" in line1_tail or "}" in line1_tail or "[" in line1_tail or "]" in line1_tail:
            l1_in_str = False
            l1_esc = False
            for off1, ch1 in enumerate(line1_tail):
                if l1_in_str:
                    if l1_esc:
                        l1_esc = False
                    elif ch1 == "\\":
                        l1_esc = True
                    elif ch1 == '"':
                        l1_in_str = False
                    continue
                if ch1 == '"':
                    l1_in_str = True
                elif ch1 in ("{", "["):
                    delim_stack.append(
                        (ch1, (brace_pos + 1 + off1, line1_start, False, False))
                    )
                elif ch1 in ("]", "}") and delim_stack and (
                    (ch1 == "]" and delim_stack[-1][0] == "[")
                    or (ch1 == "}" and delim_stack[-1][0] == "{")
                ):
                    delim_stack.pop()
    deferred_return: int | None = None
    last_multiline_end = -1
    nested_multiline_probes = 0
    while line_start < n:
        next_nl = text.find("\n", line_start)
        line_end = n if next_nl == -1 else next_nl
        line = text[line_start:line_end]
        if _LINE_AGY_ERROR_RE.match(line):
            return deferred_return if deferred_return is not None else line_start - 1
        stripped_line = line.lstrip(" \t")
        cand_open_off = -1
        cand_entry: tuple[int, int, bool, bool] | None = None
        if stripped_line.startswith("{"):
            brace_off = len(line) - len(stripped_line)
            brace_col = line_start + brace_off
            is_col0 = brace_col == line_start
            allow_cand = (
                is_col0
                if stop_on_valid_col0_json
                else (is_col0 or not outer_in_str)
            )
            is_cand = (
                allow_cand
                and brace_col >= decode_err_pos
                and _can_start_json_container(text, brace_col)
            )
            if _line_closes_brace_object(line, brace_off):
                if is_cand:
                    # Decode against `line` (no `\n`) so failed parses stay O(len(line)), never O(N).
                    try:
                        cand_obj, _cand_end = decoder.raw_decode(line, brace_off)
                    except (json.JSONDecodeError, ValueError, RecursionError):
                        cand_obj = None
                    if _is_acceptable_recovery_dict(cand_obj, is_col0):
                        if not delim_stack:
                            return line_start - 1
                        if deferred_return is None:
                            deferred_return = line_start - 1
            else:
                cand_open_off = brace_off
                cand_entry = (brace_col, line_start, is_col0, is_cand)
        elif stripped_line.startswith("["):
            bracket_off = len(line) - len(stripped_line)
            bracket_col = line_start + bracket_off
            if _bracket_closes_before(line, bracket_off, len(line)) == -1:
                cand_open_off = bracket_off
                cand_entry = (bracket_col, line_start, bracket_col == line_start, False)

        # Track per-line `{`/`}`/`[`/`]` balance on EVERY line independently of candidate
        # eligibility so mid-line openers (e.g. `Request body: [`) defer nested recovery dicts
        # until the enclosing container closes and discard `deferred_return` if it decodes cleanly.
        if "{" in line or "}" in line or "[" in line or "]" in line:
            ln_in_str = False
            ln_esc = False
            for ch_idx, ch in enumerate(line):
                if ln_in_str:
                    if ln_esc:
                        ln_esc = False
                    elif ch == "\\":
                        ln_esc = True
                    elif ch == '"':
                        ln_in_str = False
                    continue
                if ch == '"':
                    ln_in_str = True
                elif ch == "{":
                    if ch_idx == cand_open_off and cand_entry is not None:
                        delim_stack.append(("{", cand_entry))
                    else:
                        delim_stack.append(
                            ("{", (line_start + ch_idx, line_start, False, False))
                        )
                elif ch == "[":
                    if ch_idx == cand_open_off and cand_entry is not None:
                        delim_stack.append(("[", cand_entry))
                    else:
                        delim_stack.append(
                            ("[", (line_start + ch_idx, line_start, False, False))
                        )
                elif ch in ("]", "}") and delim_stack and (
                    (ch == "]" and delim_stack[-1][0] == "[")
                    or (ch == "}" and delim_stack[-1][0] == "{")
                ):
                    _d, popped = delim_stack.pop()
                    if popped is not None:
                        open_col, open_line_start, open_is_col0, open_is_cand = popped
                        encloses_deferred = (
                            deferred_return is not None and open_col < deferred_return
                        )
                        if open_is_cand or encloses_deferred:
                            close_pos = line_start + ch_idx + 1
                            is_nested_overlap = open_col < last_multiline_end
                            if (
                                not delim_stack
                                or not is_nested_overlap
                                or nested_multiline_probes < 16
                            ):
                                try:
                                    cand_obj_m, cand_end_m = decoder.raw_decode(
                                        text[open_col:close_pos], 0
                                    )
                                    if cand_end_m != close_pos - open_col:
                                        cand_obj_m = None
                                except (json.JSONDecodeError, ValueError, RecursionError):
                                    cand_obj_m = None
                                if is_nested_overlap and delim_stack:
                                    nested_multiline_probes += 1
                                if close_pos > last_multiline_end:
                                    last_multiline_end = close_pos
                                if open_is_cand and _is_acceptable_recovery_dict(
                                    cand_obj_m, open_is_col0
                                ):
                                    if not delim_stack:
                                        return open_line_start - 1
                                    if (
                                        deferred_return is None
                                        or (open_line_start - 1) < deferred_return
                                    ):
                                        deferred_return = open_line_start - 1
                                elif isinstance(cand_obj_m, (dict, list)):
                                    if encloses_deferred:
                                        deferred_return = None
                                elif not delim_stack and deferred_return is not None:
                                    return deferred_return
                            elif not delim_stack and deferred_return is not None:
                                return deferred_return
                    elif not delim_stack and deferred_return is not None:
                        return deferred_return
        if not stop_on_valid_col0_json:
            _advance_outer_str_state(line)
        if next_nl == -1:
            break
        line_start = next_nl + 1
    return deferred_return if deferred_return is not None else n


def _find_truncated_json_array_span_end(
    text: str,
    bracket_pos: int,
    decode_err_pos: int,
    decoder: json.JSONDecoder,
) -> int:
    """Find where an unclosed multiline JSON array `[...` ends, stopping only at col-0 `AGY_ERROR:` or col-0 valid JSON."""
    n = len(text)
    first_nl = text.find("\n", bracket_pos)
    if first_nl == -1:
        return n
    line1_start = text.rfind("\n", 0, bracket_pos) + 1
    line_start = first_nl + 1
    delim_stack: list[tuple[str, tuple[int, int, bool] | None]] = []
    if bracket_pos + 1 < first_nl:
        line1_tail = text[bracket_pos + 1 : first_nl]
        if "{" in line1_tail or "}" in line1_tail or "[" in line1_tail or "]" in line1_tail:
            l1_in_str = False
            l1_esc = False
            for off1, ch1 in enumerate(line1_tail):
                if l1_in_str:
                    if l1_esc:
                        l1_esc = False
                    elif ch1 == "\\":
                        l1_esc = True
                    elif ch1 == '"':
                        l1_in_str = False
                    continue
                if ch1 == '"':
                    l1_in_str = True
                elif ch1 in ("{", "["):
                    delim_stack.append(
                        (ch1, (bracket_pos + 1 + off1, line1_start, False))
                    )
                elif ch1 in ("]", "}") and delim_stack and (
                    (ch1 == "]" and delim_stack[-1][0] == "[")
                    or (ch1 == "}" and delim_stack[-1][0] == "{")
                ):
                    delim_stack.pop()
    deferred_return: int | None = None
    last_multiline_end = -1
    nested_multiline_probes = 0
    while line_start < n:
        next_nl = text.find("\n", line_start)
        line_end = n if next_nl == -1 else next_nl
        line = text[line_start:line_end]
        if _LINE_AGY_ERROR_RE.match(line):
            return deferred_return if deferred_return is not None else line_start - 1
        stripped_line = line.lstrip(" \t")
        cand_open_off = -1
        cand_entry: tuple[int, int, bool] | None = None
        if stripped_line.startswith("{"):
            brace_off = len(line) - len(stripped_line)
            brace_col = line_start + brace_off
            is_col0 = brace_off == 0
            is_cand = (
                is_col0
                and line_start >= decode_err_pos
                and _can_start_json_container(text, line_start)
            )
            if _line_closes_brace_object(line, brace_off):
                if is_cand:
                    try:
                        cand_obj, _cand_end = decoder.raw_decode(line, 0)
                    except (json.JSONDecodeError, ValueError, RecursionError):
                        cand_obj = None
                    if isinstance(cand_obj, dict):
                        if not delim_stack:
                            return line_start - 1
                        if deferred_return is None:
                            deferred_return = line_start - 1
            else:
                cand_open_off = brace_off
                cand_entry = (brace_col, line_start, is_cand)
        elif stripped_line.startswith("["):
            bracket_off = len(line) - len(stripped_line)
            bracket_col = line_start + bracket_off
            if _bracket_closes_before(line, bracket_off, len(line)) == -1:
                cand_open_off = bracket_off
                cand_entry = (bracket_col, line_start, False)
        if "{" in line or "}" in line or "[" in line or "]" in line:
            ln_in_str = False
            ln_esc = False
            for ch_idx, ch in enumerate(line):
                if ln_in_str:
                    if ln_esc:
                        ln_esc = False
                    elif ch == "\\":
                        ln_esc = True
                    elif ch == '"':
                        ln_in_str = False
                    continue
                if ch == '"':
                    ln_in_str = True
                elif ch == "{":
                    if ch_idx == cand_open_off and cand_entry is not None:
                        delim_stack.append(("{", cand_entry))
                    else:
                        delim_stack.append(
                            ("{", (line_start + ch_idx, line_start, False))
                        )
                elif ch == "[":
                    if ch_idx == cand_open_off and cand_entry is not None:
                        delim_stack.append(("[", cand_entry))
                    else:
                        delim_stack.append(
                            ("[", (line_start + ch_idx, line_start, False))
                        )
                elif ch in ("]", "}") and delim_stack and (
                    (ch == "]" and delim_stack[-1][0] == "[")
                    or (ch == "}" and delim_stack[-1][0] == "{")
                ):
                    _d, popped = delim_stack.pop()
                    if popped is not None:
                        open_col, open_line_start, open_is_cand = popped
                        encloses_deferred = (
                            deferred_return is not None and open_col < deferred_return
                        )
                        if open_is_cand or encloses_deferred:
                            close_pos = line_start + ch_idx + 1
                            is_nested_overlap = open_col < last_multiline_end
                            if (
                                not delim_stack
                                or not is_nested_overlap
                                or nested_multiline_probes < 16
                            ):
                                try:
                                    cand_obj_m, cand_end_m = decoder.raw_decode(
                                        text[open_col:close_pos], 0
                                    )
                                    if cand_end_m != close_pos - open_col:
                                        cand_obj_m = None
                                except (json.JSONDecodeError, ValueError, RecursionError):
                                    cand_obj_m = None
                                if is_nested_overlap and delim_stack:
                                    nested_multiline_probes += 1
                                if close_pos > last_multiline_end:
                                    last_multiline_end = close_pos
                                if open_is_cand and isinstance(cand_obj_m, dict):
                                    if not delim_stack:
                                        return open_line_start - 1
                                    if (
                                        deferred_return is None
                                        or (open_line_start - 1) < deferred_return
                                    ):
                                        deferred_return = open_line_start - 1
                                elif isinstance(cand_obj_m, (dict, list)):
                                    if encloses_deferred:
                                        deferred_return = None
                                elif not delim_stack and deferred_return is not None:
                                    return deferred_return
                            elif not delim_stack and deferred_return is not None:
                                return deferred_return
                    elif not delim_stack and deferred_return is not None:
                        return deferred_return
        if next_nl == -1:
            break
        line_start = next_nl + 1
    return deferred_return if deferred_return is not None else n


def _container_end_has_clean_line_tail(
    text: str,
    end_pos: int,
    decoder: json.JSONDecoder,
) -> bool:
    """Return True iff the remainder of the line at *end_pos* is whitespace, `AGY_ERROR:`, or a non-error result/stream JSON object."""
    n = len(text)
    tail_pos = end_pos
    while tail_pos < n and text[tail_pos] in " \t":
        tail_pos += 1
    if tail_pos >= n or text[tail_pos] in "\r\n":
        return True
    if _AGY_ERROR_PREFIX_RE.match(text, tail_pos) is not None:
        return True
    if text[tail_pos] == "{":
        tail_nl = text.find("\n", tail_pos)
        tail_le = n if tail_nl == -1 else tail_nl
        nxt_obj, _nxt_end, nxt_err = _raw_decode_linear(
            decoder, text, tail_pos, tail_le, has_line_close=False
        )
        if nxt_err is not None:
            return False
        if isinstance(nxt_obj, dict):
            ev_low = str(nxt_obj.get("event") or "").strip().lower()
            tp_low = str(nxt_obj.get("type") or "").strip().lower()
            if ev_low == "error" or tp_low == "error":
                return False
            status_up = str(nxt_obj.get("status") or "").strip().upper()
            has_non_empty_content = (
                isinstance(nxt_obj.get("response"), str)
                and bool(nxt_obj["response"].strip())
            ) or nxt_obj.get("structured_output") is not None
            if (
                status_up in _ERROR_RESULT_STATUSES
                or _has_non_benign_finish_reason(nxt_obj)
                or _has_actionable_error_field(nxt_obj.get("error"))
                or _has_structured_err_code_or_reason(nxt_obj)
                or (
                    isinstance(nxt_obj.get("retryable"), bool)
                    and (
                        nxt_obj.get("retryable") is True
                        or (
                            status_up not in _NON_ERROR_RESULT_STATUSES
                            and (bool(status_up) or not has_non_empty_content)
                        )
                    )
                )
                or _has_structured_err_detail(nxt_obj.get("detail"))
                or _has_structured_err_detail(nxt_obj.get("details"))
                or _has_structured_error_result_trigger(nxt_obj)
            ):
                return False
            if ev_low == "result" and isinstance(nxt_obj.get("result"), dict):
                res_err_meta, _res_diag, _res_diag_obj = (
                    _extract_error_result_payload_diag(nxt_obj)
                )
                if isinstance(res_err_meta, dict) and not _is_warning_only_err_meta(
                    res_err_meta
                ):
                    return False
            if (
                bool(ev_low)
                or status_up == "SUCCESS"
                or ("response" in nxt_obj or "structured_output" in nxt_obj)
                or (
                    status_up in _AGY_KNOWN_RESULT_STATUSES
                    and (
                        isinstance(nxt_obj.get("usage"), dict)
                        or (
                            isinstance(nxt_obj.get("num_turns"), int)
                            and not isinstance(nxt_obj.get("num_turns"), bool)
                        )
                    )
                )
            ):
                return True
    return False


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
    line_scan_from = after_colon
    if ws_pos < n and text[ws_pos] == "{":
        ws_nl = text.find("\n", ws_pos)
        ws_le = n if ws_nl == -1 else ws_nl
        obj, end_pos, ws_err = _raw_decode_linear(
            decoder, text, ws_pos, ws_le, has_line_close=False
        )
        if ws_err is not None:
            end_pos = _find_truncated_json_span_end(
                text,
                ws_pos,
                ws_err,
                decoder,
                stop_on_valid_col0_json=stop_on_valid_col0_json,
            )
            raw_span = text[err_pos:end_pos]
            had_tws = (bool(raw_span) and raw_span[-1].isspace()) or (
                end_pos < n and text[end_pos].isspace()
            )
            raw = raw_span.strip() + (" " if had_tws else "")
            next_pos = end_pos + 1 if (end_pos < n and text[end_pos] == "\n") else end_pos
            return err_pos, end_pos, raw, None, next_pos
        if _container_end_has_clean_line_tail(text, end_pos, decoder):
            parsed_dict = obj if isinstance(obj, dict) else None
            raw = text[err_pos:end_pos].strip()
            return err_pos, end_pos, raw, parsed_dict, end_pos
        line_scan_from = end_pos
    elif ws_pos < n and text[ws_pos] == "[" and _can_start_json_container(text, ws_pos):
        ws_nl = text.find("\n", ws_pos)
        ws_le = n if ws_nl == -1 else ws_nl
        arr_obj, end_pos, arr_err = _raw_decode_linear(
            decoder, text, ws_pos, ws_le, has_line_close=False
        )
        if arr_err is None and isinstance(arr_obj, list):
            if _container_end_has_clean_line_tail(text, end_pos, decoder):
                raw = text[err_pos:end_pos].strip()
                return err_pos, end_pos, raw, None, end_pos
            line_scan_from = end_pos

    nl_ws = ws_pos
    if nl_ws < n and text[nl_ws] in "\r\n":
        while nl_ws < n and text[nl_ws] in " \t\r\n":
            nl_ws += 1
        if nl_ws < n and text[nl_ws] == "{":
            nl_nl = text.find("\n", nl_ws)
            nl_le = n if nl_nl == -1 else nl_nl
            cand_obj, cand_end, cand_err = _raw_decode_linear(
                decoder, text, nl_ws, nl_le, has_line_close=False
            )
            if cand_err is not None:
                trunc_end = _find_truncated_json_span_end(
                    text,
                    nl_ws,
                    cand_err,
                    decoder,
                    stop_on_valid_col0_json=stop_on_valid_col0_json,
                )
                trunc_span = text[nl_ws:trunc_end]
                had_tws = (bool(trunc_span) and trunc_span[-1].isspace()) or (
                    trunc_end < n and text[trunc_end].isspace()
                )
                trunc_body = trunc_span.strip() + (" " if had_tws else "")
                if _is_split_line_truncated_agy_error_json(
                    trunc_body, allow_generic_error_status=allow_generic_error_status
                ):
                    raw = text[err_pos:trunc_end].strip() + (" " if had_tws else "")
                    next_pos = (
                        trunc_end + 1
                        if (trunc_end < n and text[trunc_end] == "\n")
                        else trunc_end
                    )
                    return err_pos, trunc_end, raw, None, next_pos
            elif isinstance(cand_obj, dict):
                if _is_split_line_agy_error_json(
                    cand_obj, allow_generic_error_status=allow_generic_error_status
                ):
                    if _container_end_has_clean_line_tail(text, cand_end, decoder):
                        raw = text[err_pos:cand_end].strip()
                        return err_pos, cand_end, raw, cand_obj, cand_end
                    line_scan_from = cand_end
                elif _is_non_error_json_log(
                    cand_obj
                ) and not _container_end_has_clean_line_tail(text, cand_end, decoder):
                    line_scan_from = cand_end
        elif nl_ws < n and text[nl_ws] == "[" and _can_start_json_container(text, nl_ws):
            nl_nl = text.find("\n", nl_ws)
            nl_le = n if nl_nl == -1 else nl_nl
            cand_arr, cand_end, arr_err2 = _raw_decode_linear(
                decoder, text, nl_ws, nl_le, has_line_close=False
            )
            if arr_err2 is None and isinstance(cand_arr, list):
                if _container_end_has_clean_line_tail(text, cand_end, decoder):
                    raw = text[err_pos:cand_end].strip()
                    return err_pos, cand_end, raw, None, cand_end
                line_scan_from = cand_end

    next_nl = text.find("\n", line_scan_from)
    end_pos = n if next_nl == -1 else next_nl
    raw = text[err_pos:end_pos].strip()
    next_pos = n if next_nl == -1 else next_nl + 1
    return err_pos, end_pos, raw, None, next_pos


def _find_balanced_spans_in_window(
    text: str, start: int, end: int
) -> dict[int, int]:
    """Single O(end - start) pass mapping `{open_pos: close_end}` for balanced `{...}`/`[...]` in `[start, end)`."""
    spans: dict[int, int] = {}
    stack: list[tuple[str, int]] = []
    in_str = False
    esc = False
    eff_end = min(end, len(text))
    for i in range(start, eff_end):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch in ('"', "\n"):
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in ("{", "["):
            stack.append((ch, i))
        elif (
            (ch == "}" and stack and stack[-1][0] == "{")
            or (ch == "]" and stack and stack[-1][0] == "[")
        ):
            _, open_i = stack.pop()
            spans[open_i] = i + 1
    return spans


class _LinearContainerGuard:
    """Monotonic O(N) overlap guard for speculative JSON container decoding.

    Disjoint failed decodes (`pos >= fail_hi`) never exhaust any budget because their
    scanned spans `[pos, err_pos]` sum to <= N. Within an overlapping failure region
    (`pos < fail_hi`), after 4 failed probes a single O(window) stack pass precomputes
    balanced `{...}`/`[...]` spans and bounds speculative decode failures proportionally
    to window length, preserving valid multiline containers in strict O(N).
    """

    __slots__ = (
        "balanced_hi",
        "balanced_spans",
        "fail_hi",
        "map_fail_bytes",
        "overlap_fails",
    )

    def __init__(self) -> None:
        self.fail_hi = -1
        self.overlap_fails = 0
        self.balanced_spans: dict[int, int] | None = None
        self.balanced_hi = -1
        self.map_fail_bytes = 0

    def allow_decode(self, text: str, open_pos: int) -> tuple[bool, int]:
        if open_pos >= self.fail_hi:
            self.overlap_fails = 0
            self.balanced_spans = None
            self.balanced_hi = -1
            self.map_fail_bytes = 0
            return True, -1
        if self.overlap_fails < 4:
            return True, -1
        if self.balanced_spans is None or open_pos >= self.balanced_hi:
            win_end = min(len(text), self.fail_hi)
            self.balanced_spans = _find_balanced_spans_in_window(
                text, open_pos, win_end
            )
            self.balanced_hi = win_end
            self.map_fail_bytes = max(4096, 4 * (win_end - open_pos))
        close_end = self.balanced_spans.get(open_pos, -1)
        if close_end == -1 or self.map_fail_bytes <= 0:
            return False, -1
        return True, close_end

    def record_failure(
        self,
        text_len: int,
        open_pos: int,
        err_pos: int,
        *,
        used_map: bool,
        mapped_end: int = -1,
    ) -> None:
        if used_map:
            span_bytes = (
                mapped_end - open_pos
                if mapped_end > open_pos
                else max(1, min(text_len, err_pos + 1) - open_pos)
            )
            self.map_fail_bytes -= max(1, span_bytes)
            return
        eff_hi = text_len if err_pos <= open_pos else min(text_len, err_pos + 1)
        if open_pos < self.fail_hi:
            self.overlap_fails += 1
        else:
            self.overlap_fails = 0
        if eff_hi > self.fail_hi:
            self.fail_hi = eff_hi


def _scan_agy_tokens(
    text: str,
    *,
    stop_on_valid_col0_json: bool = True,
    allow_generic_error_status: bool = False,
) -> list[tuple[str, int, int, str, dict[str, Any] | None]]:
    """Lex top-level `AGY_ERROR:` blocks, JSON dict objects, JSON arrays, and truncated `{` spans chronologically."""
    if not text:
        return []
    decoder = json.JSONDecoder()
    tokens: list[tuple[str, int, int, str, dict[str, Any] | None]] = []
    pos = 0
    n = len(text)
    last_tok_end = -1
    has_agy_err = "AGY_ERROR" in text
    has_bracket = "[" in text
    err_m = _AGY_ERROR_PREFIX_RE.search(text, 0) if has_agy_err else None
    brace_pos = text.find("{", 0)
    if brace_pos == -1:
        brace_pos = n
    bracket_guard = _LinearContainerGuard()
    dirty_brace_guard = _LinearContainerGuard()
    dirty_brace_scan_end = -1
    cur_line_start = 0
    first_nl_0 = text.find("\n", 0)
    cur_line_end = n if first_nl_0 == -1 else first_nl_0
    cur_line_last_rbrace = text.rfind("}", 0, cur_line_end)
    dirty_col0_line = -1
    while pos < n:
        if err_m is not None and err_m.start() < pos:
            err_m = _AGY_ERROR_PREFIX_RE.search(text, pos)
        err_pos = err_m.start() if err_m is not None else n
        if brace_pos < pos:
            brace_pos = text.find("{", pos)
            if brace_pos == -1:
                brace_pos = n
        next_limit = err_pos if err_pos < brace_pos else brace_pos
        if next_limit == n:
            if has_bracket:
                bracket_pos = text.find("[", pos)
            else:
                break
        else:
            bracket_pos = (
                text.find("[", pos, next_limit)
                if (has_bracket and pos < next_limit)
                else -1
            )
        if bracket_pos == -1:
            if next_limit == n:
                break
            bracket_pos = n
        if bracket_pos < next_limit:
            closed_b = _bracket_closes_before(text, bracket_pos, next_limit)
            if closed_b != -1:
                if _can_start_json_container(text, bracket_pos):
                    try:
                        arr_obj_s, rel_arr_end = decoder.raw_decode(
                            text[bracket_pos:closed_b], 0
                        )
                    except (json.JSONDecodeError, ValueError, RecursionError):
                        pos = closed_b
                        continue
                    if isinstance(arr_obj_s, list):
                        arr_end_s = bracket_pos + rel_arr_end
                        tokens.append(
                            (
                                "json_array",
                                bracket_pos,
                                arr_end_s,
                                text[bracket_pos:arr_end_s],
                                None,
                            )
                        )
                        pos = arr_end_s
                        last_tok_end = arr_end_s
                        continue
                pos = closed_b
                continue
            if _can_start_json_container(text, bracket_pos):
                allow_br, mapped_br_end = bracket_guard.allow_decode(text, bracket_pos)
                if not allow_br:
                    pos = bracket_pos + 1
                    continue
                if bracket_pos > cur_line_end:
                    cur_line_start = text.rfind("\n", cur_line_end, bracket_pos) + 1
                    nl_br = text.find("\n", bracket_pos)
                    cur_line_end = n if nl_br == -1 else nl_br
                    cur_line_last_rbrace = text.rfind("}", cur_line_start, cur_line_end)
                arr_line_end = (
                    mapped_br_end if mapped_br_end != -1 else cur_line_end
                )
                first_nl_arr = -1 if cur_line_end == n else cur_line_end
                arr_obj, arr_end, exc_arr_pos = _raw_decode_linear(
                    decoder,
                    text,
                    bracket_pos,
                    arr_line_end,
                    has_line_close=(
                        mapped_br_end != -1 and mapped_br_end - bracket_pos <= 4096
                    ),
                )
                if exc_arr_pos is not None:
                    j_arr = bracket_pos + 1
                    while j_arr < n and text[j_arr] in " \t\r\n":
                        j_arr += 1
                    is_unclosed_json_arr = (
                        first_nl_arr != -1
                        and j_arr < n
                        and (
                            exc_arr_pos > first_nl_arr
                            or (
                                text[j_arr] in ('{', '"', '[')
                                and _bracket_closes_before(
                                    text, bracket_pos, first_nl_arr + 1
                                )
                                == -1
                            )
                        )
                    )
                    if is_unclosed_json_arr:
                        arr_span_end = _find_truncated_json_array_span_end(
                            text, bracket_pos, exc_arr_pos, decoder
                        )
                        tokens.append(
                            (
                                "json_array",
                                bracket_pos,
                                arr_span_end,
                                text[bracket_pos:arr_span_end],
                                None,
                            )
                        )
                        pos = (
                            arr_span_end + 1
                            if (arr_span_end < n and text[arr_span_end] == "\n")
                            else arr_span_end
                        )
                        last_tok_end = arr_span_end
                        continue
                    bracket_guard.record_failure(
                        n,
                        bracket_pos,
                        exc_arr_pos,
                        used_map=(mapped_br_end != -1),
                        mapped_end=mapped_br_end,
                    )
                    pos = bracket_pos + 1
                    continue
                if isinstance(arr_obj, list):
                    tokens.append(
                        (
                            "json_array",
                            bracket_pos,
                            arr_end,
                            text[bracket_pos:arr_end],
                            None,
                        )
                    )
                    pos = arr_end
                    last_tok_end = arr_end
                    continue
            pos = bracket_pos + 1
            continue
        if err_pos < brace_pos:
            assert err_m is not None
            b_start, b_end, raw, parsed_dict, next_pos = _read_agy_error_block(
                text,
                err_m,
                decoder,
                stop_on_valid_col0_json=stop_on_valid_col0_json,
                allow_generic_error_status=allow_generic_error_status,
            )
            tokens.append(("agy_error", b_start, b_end, raw, parsed_dict))
            pos = next_pos
            last_tok_end = b_end
            continue

        if not _can_start_json_container(text, brace_pos):
            pos = brace_pos + 1
            continue
        if brace_pos > cur_line_end:
            cur_line_start = text.rfind("\n", cur_line_end, brace_pos) + 1
            nl_b = text.find("\n", brace_pos)
            cur_line_end = n if nl_b == -1 else nl_b
            cur_line_last_rbrace = text.rfind("}", cur_line_start, cur_line_end)
        line_start = cur_line_start
        line_end_b = cur_line_end
        prefix_start = (
            max(line_start, last_tok_end) if last_tok_end > line_start else line_start
        )
        # O(1) backwards check for `"\s*:\s*$` before `brace_pos` without slicing full line.
        jk = brace_pos - 1
        while jk >= prefix_start and text[jk] in " \t":
            jk -= 1
        if jk >= prefix_start and text[jk] == ":":
            jk -= 1
            while jk >= prefix_start and text[jk] in " \t":
                jk -= 1
            if jk >= prefix_start and text[jk] == '"':
                pos = brace_pos + 1
                continue
        if dirty_col0_line == line_start:
            is_col0_clean = False
        else:
            is_col0_clean = not text[line_start:brace_pos].strip()
            if not is_col0_clean:
                dirty_col0_line = line_start
        dirty_single_close = -1
        mapped_brace_end = -1
        if not is_col0_clean:
            if brace_pos < cur_line_last_rbrace and brace_pos >= dirty_brace_scan_end:
                dirty_single_close = _line_brace_close_end(
                    text, brace_pos, line_end_b
                )
                dirty_brace_scan_end = (
                    line_end_b if dirty_single_close == -1 else dirty_single_close
                )
            if dirty_single_close == -1:
                allow_db, mapped_brace_end = dirty_brace_guard.allow_decode(
                    text, brace_pos
                )
                if not allow_db:
                    pos = brace_pos + 1
                    continue
        eff_line_end = (
            dirty_single_close
            if dirty_single_close != -1
            else (mapped_brace_end if mapped_brace_end != -1 else line_end_b)
        )
        obj, end_pos, decode_err_pos = _raw_decode_linear(
            decoder,
            text,
            brace_pos,
            eff_line_end,
            has_line_close=(
                (is_col0_clean and brace_pos < cur_line_last_rbrace)
                or (
                    dirty_single_close != -1
                    and dirty_single_close - brace_pos <= 4096
                )
                or (
                    mapped_brace_end != -1
                    and mapped_brace_end - brace_pos <= 4096
                )
            ),
        )
        if decode_err_pos is not None:
            if is_col0_clean:
                end_pos = _find_truncated_json_span_end(
                    text,
                    brace_pos,
                    decode_err_pos,
                    decoder,
                    stop_on_valid_col0_json=stop_on_valid_col0_json,
                )
                raw_span = text[brace_pos:end_pos]
                had_tws = (bool(raw_span) and raw_span[-1].isspace()) or (
                    end_pos < n and text[end_pos].isspace()
                )
                tokens.append(
                    (
                        "truncated_json",
                        brace_pos,
                        end_pos,
                        raw_span.strip() + (" " if had_tws else ""),
                        None,
                    )
                )
                pos = (
                    end_pos + 1
                    if (end_pos < n and text[end_pos] == "\n")
                    else end_pos
                )
                last_tok_end = end_pos
            else:
                if dirty_single_close == -1:
                    dirty_brace_guard.record_failure(
                        n,
                        brace_pos,
                        decode_err_pos,
                        used_map=(mapped_brace_end != -1),
                        mapped_end=mapped_brace_end,
                    )
                pos = brace_pos + 1
            continue
        if isinstance(obj, dict):
            tokens.append(("json", brace_pos, end_pos, text[brace_pos:end_pos], obj))
        pos = end_pos
        last_tok_end = end_pos
    return tokens


def _scan_agy_stdout(
    text: str,
) -> list[tuple[str, int, int, str, dict[str, Any] | None]]:
    """Lex top-level `AGY_ERROR:` blocks, JSON dict objects, JSON arrays, and truncated `{` spans chronologically."""
    return _scan_agy_tokens(
        text, stop_on_valid_col0_json=True, allow_generic_error_status=False
    )


def _tail_has_only_ignorable_content(
    text: str,
    after_pos: int,
    trailing_tokens: list[tuple[str, int, int, str, dict[str, Any] | None]],
    start_idx: int = 0,
) -> bool:
    """Return True iff *text[after_pos:]* has only whitespace, top-level AGY_ERROR/JSON tokens, or `[tag]` prefixes before AGY_ERROR."""
    cursor = after_pos
    for ti in range(start_idx, len(trailing_tokens)):
        kind, start, end, _raw, _obj = trailing_tokens[ti]
        if kind in ("truncated_json", "json_array"):
            return False
        gap = text[cursor:start]
        if gap.strip() and not (
            kind == "agy_error" and _is_bracket_tag_prefix(gap)
        ):
            return False
        cursor = end
    return not text[cursor:].strip()


def _same_line_tail_is_clean(
    text: str,
    after_pos: int,
    trailing_tokens: list[tuple[str, int, int, str, dict[str, Any] | None]],
    start_idx: int = 0,
) -> bool:
    """Return True iff text remaining on the same line after *after_pos* is whitespace or top-level AGY_ERROR/JSON."""
    next_nl = text.find("\n", after_pos)
    line_end = len(text) if next_nl == -1 else next_nl
    cursor = after_pos
    for ti in range(start_idx, len(trailing_tokens)):
        kind, start, end, _raw, _obj = trailing_tokens[ti]
        if start >= line_end:
            break
        if kind in ("truncated_json", "json_array"):
            return False
        gap = text[cursor:start]
        if gap.strip() and not (
            kind == "agy_error" and _is_bracket_tag_prefix(gap)
        ):
            return False
        cursor = end
        if cursor >= line_end:
            return True
    return not text[cursor:line_end].strip()


def _compute_same_line_clean_prefixes(
    text: str,
    tokens: list[tuple[str, int, int, str, dict[str, Any] | None]],
) -> list[bool]:
    """Precompute same-line clean-prefix flags for all *tokens* in one forward O(N) pass."""
    n = len(text)
    result: list[bool] = [False] * len(tokens)
    if not tokens:
        return result
    cur_line_start = 0
    first_nl = text.find("\n", 0)
    cur_line_end = n if first_nl == -1 else first_nl
    prev_end = 0
    prev_kind = ""
    line_clean = True
    cursor = 0
    for idx, (kind, start, end, _raw, _obj) in enumerate(tokens):
        if start > cur_line_end:
            cur_line_start = text.rfind("\n", cur_line_end, start) + 1
            nl = text.find("\n", start)
            cur_line_end = n if nl == -1 else nl
            if prev_end > cur_line_start:
                line_clean = prev_kind not in ("truncated_json", "json_array")
                cursor = prev_end
            else:
                line_clean = True
                cursor = cur_line_start
        if line_clean:
            if start <= cursor:
                result[idx] = True
            else:
                gap = text[cursor:start]
                gap_blank = not gap.strip()
                result[idx] = gap_blank
                if not gap_blank and not (
                    kind == "agy_error" and _is_bracket_tag_prefix(gap)
                ):
                    line_clean = False
            if kind in ("truncated_json", "json_array"):
                line_clean = False
        if end > cursor:
            cursor = end
        prev_end = end
        prev_kind = kind
    return result


def _same_line_prefix_is_clean(
    text: str,
    start: int,
    tokens: list[tuple[str, int, int, str, dict[str, Any] | None]],
    idx: int | None = None,
) -> bool:
    """Return True iff text before *start* on the same line is only whitespace or clean top-level tokens."""
    line_start = text.rfind("\n", 0, start) + 1
    k = (len(tokens) if idx is None else idx) - 1
    same_line_rev: list[tuple[str, int, int, str, dict[str, Any] | None]] = []
    while k >= 0:
        tok = tokens[k]
        if tok[2] <= line_start:
            break
        if tok[1] < start:
            same_line_rev.append(tok)
        k -= 1
    cursor = line_start
    for kind, tok_start, tok_end, _raw, _obj in reversed(same_line_rev):
        if kind in ("truncated_json", "json_array"):
            return False
        if tok_start > cursor:
            gap = text[cursor:tok_start]
            if gap.strip() and not (
                kind == "agy_error" and _is_bracket_tag_prefix(gap)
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
    clean_prefixes = _compute_same_line_clean_prefixes(stdout, tokens)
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
            and clean_prefixes[idx]
        ):
            if _is_agy_result_payload(obj["result"]):
                if _same_line_tail_is_clean(stdout, end, tokens, idx + 1):
                    return obj["result"], stdout[:start], stdout[end:]
                return None, stdout, ""
            err_meta, _diag, _diag_obj = _extract_error_result_payload_diag(obj)
            if isinstance(err_meta, dict) and not _is_warning_only_err_meta(err_meta):
                return None, stdout, ""
    if require_stream_result:
        return None, stdout, ""
    # 2. JSON mode: pick the last top-level valid `agy` result payload whose trailing
    #    content consists only of whitespace, `AGY_ERROR:` blocks, or non-result JSON logs.
    #    Single O(N) reverse pass: suffix eligibility is monotonic right-to-left.
    if not tokens or stdout[tokens[-1][2] :].strip():
        return None, stdout, ""
    for idx in range(len(tokens) - 1, -1, -1):
        kind, start, end, _raw, obj = tokens[idx]
        if (
            kind == "json"
            and isinstance(obj, dict)
            and _is_agy_result_payload(obj)
            and clean_prefixes[idx]
        ):
            return obj, stdout[:start], stdout[end:]
        if kind in ("truncated_json", "json_array"):
            break
        if idx > 0:
            gap = stdout[tokens[idx - 1][2] : start]
            if gap.strip() and not (
                kind == "agy_error" and _is_bracket_tag_prefix(gap)
            ):
                break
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
    if not isinstance(meta, dict) or _has_non_benign_finish_reason(meta):
        return False
    lvl = str(meta.get("level") or "").strip().lower()
    if lvl and lvl not in _NON_ERROR_LOG_LEVELS:
        return False
    sev = str(meta.get("severity") or "").strip().lower()
    if sev and sev not in _NON_ERROR_LOG_LEVELS:
        return False
    status_up = str(meta.get("status") or "").strip().upper()
    if status_up:
        return status_up in ("WARNING", "WARN")
    return any(
        str(meta.get(k) or "").strip().upper() in ("WARNING", "WARN")
        for k in ("level", "severity")
    )


def _is_empty_diag_container(val: Any, *, depth: int = 0) -> bool:
    """Return True iff *val* is empty (`None`, blank str, `[]`, `{}`) or nests only empty diag containers."""
    if depth > _MAX_DIAG_DEPTH:
        return False
    if val is None:
        return True
    if isinstance(val, str):
        s = val.strip()
        if not s or s in ("[]", "{}"):
            return True
        if (s.startswith("[") or s.startswith("{")) and _can_start_json_container(s, 0):
            try:
                parsed = json.loads(s)
            except (json.JSONDecodeError, ValueError, RecursionError):
                return False
            if isinstance(parsed, (list, dict)):
                return _is_empty_diag_container(parsed, depth=depth + 1)
        return False
    if isinstance(val, list):
        return all(_is_empty_diag_container(it, depth=depth + 1) for it in val)
    if isinstance(val, dict):
        if not val:
            return True
        for k, v in val.items():
            if k not in ("error", "detail", "details", "message", "msg", "short_error"):
                return False
            if not _is_empty_diag_container(v, depth=depth + 1):
                return False
        return True
    return False


def _is_empty_diag_list(items: Any, *, depth: int = 0) -> bool:
    """Return True iff *items* is a list containing only empty diagnostic items."""
    return isinstance(items, list) and _is_empty_diag_container(items, depth=depth)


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
    first_nl = text.find("\n", 0)
    cur_line_end = n if first_nl == -1 else first_nl
    while pos < n and failed < max_failed_attempts:
        brace_pos = text.find("{", pos)
        if brace_pos == -1:
            break
        if not _can_start_json_container(text, brace_pos):
            pos = brace_pos + 1
            continue
        if brace_pos > cur_line_end:
            nl_b = text.find("\n", brace_pos)
            cur_line_end = n if nl_b == -1 else nl_b
        obj, end_pos, err_b = _raw_decode_linear(
            decoder, text, brace_pos, cur_line_end, has_line_close=False
        )
        if err_b is not None:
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
    brace_pos = text.find("{", 0)
    if brace_pos == -1:
        brace_pos = n
    bracket_pos = text.find("[", 0)
    if bracket_pos == -1:
        bracket_pos = n
    first_nl = text.find("\n", 0)
    cur_line_end = n if first_nl == -1 else first_nl
    while pos < n:
        if brace_pos < pos:
            if failed_braces < max_failed_attempts:
                brace_pos = text.find("{", pos)
                if brace_pos == -1:
                    brace_pos = n
            else:
                brace_pos = n
        elif failed_braces >= max_failed_attempts:
            brace_pos = n
        if bracket_pos < pos:
            if failed_brackets < max_failed_attempts:
                bracket_pos = text.find("[", pos)
                if bracket_pos == -1:
                    bracket_pos = n
            else:
                bracket_pos = n
        elif failed_brackets >= max_failed_attempts:
            bracket_pos = n
        if brace_pos == n and bracket_pos == n:
            break
        if bracket_pos < brace_pos:
            cand_pos = bracket_pos
            is_bracket = True
        else:
            cand_pos = brace_pos
            is_bracket = False
        if not _can_start_json_container(text, cand_pos):
            pos = cand_pos + 1
            continue
        if cand_pos > cur_line_end:
            nl_c = text.find("\n", cand_pos)
            cur_line_end = n if nl_c == -1 else nl_c
        obj, end_pos, err_c = _raw_decode_linear(
            decoder, text, cand_pos, cur_line_end, has_line_close=False
        )
        if err_c is not None:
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


def _drop_span_prefix_start(text: str, floor: int, start: int) -> int:
    """Include leading whitespace or `[worker-1]` bracket tags on the same line when dropping a log span."""
    nl = text.rfind("\n", floor, start)
    base = floor if nl == -1 else nl + 1
    prefix = text[base:start]
    if not prefix.strip() or _is_bracket_tag_prefix(prefix):
        return base
    return start


def _strip_non_error_log_text_with_flags(
    text: str, *, depth: int = 0, strip_response_keys: bool = False
) -> tuple[str, bool, bool]:
    """Strip benign non-error log text/blocks/JSON; returns `(cleaned, saw_benign, modified)`."""
    s = (text or "").strip()
    if not s or depth > _MAX_DIAG_DEPTH:
        return s, False, False

    # 1. Decode whole JSON dict/list strings BEFORE inline AGY_ERROR/text scanning so
    #    JSON arrays like `["AGY_ERROR: WARN: stale", {"code": 429}]` are never corrupted.
    if (s.startswith("{") or s.startswith("[")) and _can_start_json_container(s, 0):
        try:
            parsed = json.loads(s)
        except (json.JSONDecodeError, ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            if _is_empty_diag_container(parsed, depth=depth + 1):
                return "", False, False
            san_p, saw_p, mod_p = _sanitize_diag_tree(
                parsed, depth=depth + 1, strip_response_keys=strip_response_keys
            )
            if san_p is None:
                return "", saw_p, mod_p
            if not mod_p and not saw_p:
                return s, False, False
            return json.dumps(san_p, sort_keys=True), saw_p, mod_p

    # 2. Leading unclosed truncated non-error JSON log (optionally `[tag]`-prefixed),
    #    bounded via `_find_truncated_json_span_end` so subsequent records are preserved.
    saw_benign = False
    modified = False
    lead_brace = -1
    if s.startswith("{"):
        lead_brace = 0
    else:
        tag_m = _match_bracket_tag_prefix(s)
        if tag_m is not None and s[tag_m.end() :].startswith("{"):
            lead_brace = tag_m.end()
    if lead_brace != -1:
        dec_lead = json.JSONDecoder()
        lead_nl = s.find("\n", lead_brace)
        lead_le = len(s) if lead_nl == -1 else lead_nl
        _lead_obj, _lead_end, lead_err = _raw_decode_linear(
            dec_lead, s, lead_brace, lead_le, has_line_close=False
        )
        if lead_err is not None:
            span_end = _find_truncated_json_span_end(
                s,
                lead_brace,
                lead_err,
                dec_lead,
                stop_on_valid_col0_json=True,
            )
            if _is_truncated_non_error_json_log(s[lead_brace:span_end]):
                rem_after = s[span_end:].strip()
                if not rem_after:
                    return "", True, True
                s = rem_after
                saw_benign = True
                modified = True

    # 3. Embedded `AGY_ERROR:` blocks (complete JSON, truncated non-error JSON, or plain warnings).
    if "AGY_ERROR" in s:
        blocks = _scan_agy_error_blocks(s, anchored=False)
        if blocks:
            rem: list[str] = []
            cur = 0
            changed_blk = False
            for b_start, b_end, b_raw, b_pd in blocks:
                if isinstance(b_pd, dict):
                    san_pd, saw_pd, mod_pd = _sanitize_diag_tree(
                        b_pd, depth=depth + 1, strip_response_keys=strip_response_keys
                    )
                    if san_pd is None and saw_pd:
                        cut = _drop_span_prefix_start(s, cur, b_start)
                        rem.append(s[cur:cut])
                        cur = b_end
                        saw_benign = True
                        modified = True
                        changed_blk = True
                    elif mod_pd:
                        if san_pd is None:
                            cut = _drop_span_prefix_start(s, cur, b_start)
                            rem.append(s[cur:cut])
                        else:
                            rem.append(s[cur:b_start])
                            rem.append(f"AGY_ERROR: {json.dumps(san_pd, sort_keys=True)}")
                        cur = b_end
                        saw_benign = saw_benign or saw_pd
                        modified = True
                        changed_blk = True
                else:
                    b_body = _agy_error_body(b_raw)
                    if _is_plain_warning_agy_error(b_raw) or _is_truncated_non_error_json_log(
                        b_body
                    ):
                        cut = _drop_span_prefix_start(s, cur, b_start)
                        rem.append(s[cur:cut])
                        cur = b_end
                        saw_benign = True
                        modified = True
                        changed_blk = True
                    else:
                        b_clean, b_saw, b_mod = _strip_non_error_log_text_with_flags(
                            b_body,
                            depth=depth + 1,
                            strip_response_keys=strip_response_keys,
                        )
                        if not b_clean and b_saw:
                            cut = _drop_span_prefix_start(s, cur, b_start)
                            rem.append(s[cur:cut])
                            cur = b_end
                            saw_benign = True
                            modified = True
                            changed_blk = True
                        elif b_mod:
                            if not b_clean:
                                cut = _drop_span_prefix_start(s, cur, b_start)
                                rem.append(s[cur:cut])
                            else:
                                rem.append(s[cur:b_start])
                                rem.append(f"AGY_ERROR: {b_clean}")
                            cur = b_end
                            saw_benign = saw_benign or b_saw
                            modified = True
                            changed_blk = True
            if changed_blk:
                rem.append(s[cur:])
                s = "".join(rem).strip()

    # 4. Line-aware plain `WARNING:` / `WARN:` stripping (never drops subsequent non-warning lines).
    if s and "warn" in s.lower():
        kept_lines: list[str] = []
        dropped_warn_line = False
        for ln in s.splitlines():
            ln_s = ln.strip()
            if not ln_s:
                continue
            if _PLAIN_WARNING_PREFIX_RE.match(ln_s) or _AGY_ERROR_PLAIN_WARNING_RE.match(
                ln_s
            ):
                later_m = _AGY_ERROR_PREFIX_RE.search(ln_s, 1)
                if later_m is not None:
                    kept_lines.append(ln_s[later_m.start() :])
                dropped_warn_line = True
                saw_benign = True
                modified = True
                continue
            kept_lines.append(ln)
        if dropped_warn_line:
            s = "\n".join(kept_lines).strip()

    # 5. Embedded JSON containers (only drop/rewrite when a benign log or response key was stripped;
    #    never rip nested dicts out of an unclosed outer JSON object fragment starting with `{"`).
    if (
        s
        and ("{" in s or "[" in s)
        and not (_can_start_json_container(s, 0) and _is_unclosed_brace_fragment(s))
    ):
        embedded = _scan_embedded_json_containers(s)
        if embedded:
            rem_e: list[str] = []
            cur_e = 0
            changed_e = False
            for e_start, e_end, e_obj in embedded:
                if not e_obj:
                    continue
                san_e, saw_e, mod_e = _sanitize_diag_tree(
                    e_obj, depth=depth + 1, strip_response_keys=strip_response_keys
                )
                if not saw_e and not mod_e:
                    continue
                if san_e is None:
                    cut_e = _drop_span_prefix_start(s, cur_e, e_start)
                    rem_e.append(s[cur_e:cut_e])
                    cur_e = e_end
                    saw_benign = saw_benign or saw_e
                    modified = True
                    changed_e = True
                else:
                    rem_e.append(s[cur_e:e_start])
                    rem_e.append(json.dumps(san_e, sort_keys=True))
                    cur_e = e_end
                    saw_benign = saw_benign or saw_e
                    modified = True
                    changed_e = True
            if changed_e:
                rem_e.append(s[cur_e:])
                s = "".join(rem_e).strip()

    # 6. Check if a trailing unclosed truncated non-error JSON log remains after stripping,
    #    bounded via `_find_truncated_json_span_end` so subsequent records are preserved.
    if s and "{" in s:
        trail_brace = -1
        if s.startswith("{"):
            trail_brace = 0
        else:
            tag_m2 = _match_bracket_tag_prefix(s)
            if tag_m2 is not None and s[tag_m2.end() :].startswith("{"):
                trail_brace = tag_m2.end()
        if trail_brace != -1:
            dec_trail = json.JSONDecoder()
            trail_nl = s.find("\n", trail_brace)
            trail_le = len(s) if trail_nl == -1 else trail_nl
            _trail_obj, _trail_end, trail_err = _raw_decode_linear(
                dec_trail, s, trail_brace, trail_le, has_line_close=False
            )
            if trail_err is not None:
                span_end2 = _find_truncated_json_span_end(
                    s,
                    trail_brace,
                    trail_err,
                    dec_trail,
                    stop_on_valid_col0_json=True,
                )
                if _is_truncated_non_error_json_log(s[trail_brace:span_end2]):
                    rem_after2 = s[span_end2:].strip()
                    if not rem_after2:
                        return "", True, True
                    rem_clean, _rem_saw, _rem_mod = _strip_non_error_log_text_with_flags(
                        rem_after2,
                        depth=depth + 1,
                        strip_response_keys=strip_response_keys,
                    )
                    return rem_clean, True, True

    return s, saw_benign, modified


def _strip_response_keys_recursive(
    val: Any, *, depth: int = 0
) -> tuple[Any, bool]:
    """Recursively remove `response`/`structured_output` keys from arbitrary nested diagnostic containers."""
    if depth > _MAX_DIAG_DEPTH or val is None or isinstance(val, (bool, int, float)):
        return val, False
    if isinstance(val, dict):
        out: dict[str, Any] = {}
        mod = False
        for k, v in val.items():
            if k in ("response", "structured_output"):
                mod = True
                continue
            sv, sm = _strip_response_keys_recursive(v, depth=depth + 1)
            if sm:
                mod = True
            if sm and sv is None:
                continue
            out[k] = sv
        if mod and not out:
            return None, True
        return (out if mod else val), mod
    if isinstance(val, list):
        kept: list[Any] = []
        mod = False
        for it in val:
            si, sm = _strip_response_keys_recursive(it, depth=depth + 1)
            if sm:
                mod = True
            if sm and si is None:
                continue
            kept.append(si)
        if mod and not kept:
            return None, True
        return (kept if mod else val), mod
    return val, False


def _sanitize_diag_tree(
    val: Any,
    *,
    depth: int = 0,
    strip_response_keys: bool = False,
) -> tuple[Any, bool, bool]:
    """Canonical diagnostic tree sanitizer.

    Returns `(sanitized_val, saw_benign_log, modified)` where:
    - `sanitized_val` is `None` iff no actionable diagnostic content remains;
    - `saw_benign_log` is `True` iff at least one confirmed non-error log or warning was removed;
    - `modified` is `True` iff a benign log/warning or nested `response`/`structured_output` key was stripped.
    """
    if val is None:
        return None, False, False
    if depth > _MAX_DIAG_DEPTH or isinstance(val, bool):
        return val, False, False
    if isinstance(val, dict):
        if not _has_non_benign_finish_reason(val) and (
            _is_non_error_json_log(val) or _is_warning_err_meta(val)
        ):
            return None, True, True
        has_fatal_outer = _has_non_benign_finish_reason(val)
        if not has_fatal_outer:
            for fk in (
                "status",
                "code",
                "error_code",
                "code_kind",
                "reason",
                "retryable",
                "level",
                "severity",
            ):
                fv = val.get(fk)
                if fv is not None and (not isinstance(fv, str) or fv.strip() != ""):
                    has_fatal_outer = True
                    break
        out: dict[str, Any] = {}
        saw_benign = False
        modified = False
        has_remaining_diag = False
        for k, v in val.items():
            if strip_response_keys and k in ("response", "structured_output"):
                modified = True
                continue
            if k in ("error", "detail", "details"):
                if v is None or v is False or (isinstance(v, str) and not v.strip()):
                    continue
                if v is True:
                    out[k] = True
                    has_remaining_diag = True
                    continue
                sv, sb, sm = _sanitize_diag_tree(
                    v, depth=depth + 1, strip_response_keys=True
                )
                if sb:
                    saw_benign = True
                if sm:
                    modified = True
                if sv is None or (isinstance(sv, str) and not sv.strip()):
                    continue
                out[k] = sv
                has_remaining_diag = True
            elif k in ("message", "msg", "short_error"):
                if v is None or (isinstance(v, str) and not v.strip()):
                    continue
                if isinstance(v, (dict, list)):
                    sv, sb, sm = _sanitize_diag_tree(
                        v, depth=depth + 1, strip_response_keys=True
                    )
                    if sb:
                        saw_benign = True
                    if sm:
                        modified = True
                    if sv is None or (isinstance(sv, str) and not sv.strip()):
                        continue
                    out[k] = sv
                    has_remaining_diag = True
                elif isinstance(v, str):
                    sv, sb, sm = _sanitize_diag_tree(
                        v, depth=depth + 1, strip_response_keys=strip_response_keys
                    )
                    if sb:
                        saw_benign = True
                    if sm:
                        modified = True
                    if sv is None or (isinstance(sv, str) and not sv.strip()):
                        continue
                    out[k] = sv
                    has_remaining_diag = True
                else:
                    out[k] = v
                    has_fatal_outer = True
            else:
                if strip_response_keys and isinstance(v, (dict, list)):
                    sv_other, sm_other = _strip_response_keys_recursive(
                        v, depth=depth + 1
                    )
                    if sm_other:
                        modified = True
                        if sv_other is None:
                            continue
                        out[k] = sv_other
                        continue
                out[k] = v
        if not has_fatal_outer and not has_remaining_diag and saw_benign:
            return None, True, True
        if not out:
            return None, saw_benign, modified
        return out, saw_benign, modified
    if isinstance(val, list):
        kept: list[Any] = []
        saw_benign = False
        modified = False
        for item in val:
            if item is None or (isinstance(item, str) and not item.strip()):
                continue
            si, sb, sm = _sanitize_diag_tree(
                item, depth=depth + 1, strip_response_keys=strip_response_keys
            )
            if sb:
                saw_benign = True
            if sm:
                modified = True
            if si is None or (isinstance(si, str) and not si.strip()):
                continue
            kept.append(si)
        if not kept:
            return None, saw_benign, modified
        return kept, saw_benign, modified
    if isinstance(val, str):
        cleaned, saw_benign, modified = _strip_non_error_log_text_with_flags(
            val, depth=depth, strip_response_keys=strip_response_keys
        )
        return (cleaned or None), saw_benign, modified
    return val, False, False


def _strip_non_error_log_text(
    text: str, *, depth: int = 0, strip_response_keys: bool = False
) -> str:
    """Remove warning/non-error-log `AGY_ERROR:` blocks and recursively sanitize embedded JSON logs."""
    cleaned, _saw_benign, _modified = _strip_non_error_log_text_with_flags(
        text, depth=depth, strip_response_keys=strip_response_keys
    )
    return cleaned


def _sanitize_diag_value(
    val: Any, *, depth: int = 0, strip_response_keys: bool = False
) -> Any:
    """Strip warning/non-error-log subfields (and optional response keys) from a diagnostic value."""
    san, _saw_benign, _modified = _sanitize_diag_tree(
        val, depth=depth, strip_response_keys=strip_response_keys
    )
    return san


def _is_non_error_log_string(text: str, *, depth: int = 0) -> bool:
    """Return True iff *text* consists solely of confirmed non-error/warning logs."""
    if depth > _MAX_DIAG_DEPTH or not isinstance(text, str) or not text.strip():
        return False
    san, saw_benign, _modified = _sanitize_diag_tree(text, depth=depth)
    return san is None and saw_benign


def _is_warning_string(text: str, *, depth: int = 0) -> bool:
    """Return True iff *text* consists solely of warning/non-error logs."""
    return _is_non_error_log_string(text, depth=depth)


def _is_non_error_log_list(items: Any, *, depth: int = 0) -> bool:
    """Return True iff *items* is a list containing at least one non-error log entry and no real errors."""
    if depth > _MAX_DIAG_DEPTH or not isinstance(items, list) or not items:
        return False
    san, saw_benign, _modified = _sanitize_diag_tree(items, depth=depth)
    return san is None and saw_benign


def _is_non_error_log_only_err_meta(meta: Any, *, depth: int = 0) -> bool:
    """Return True iff *meta* is a non-error log dict or wraps only such logs (plus empty containers)."""
    if depth > _MAX_DIAG_DEPTH or not isinstance(meta, dict):
        return False
    san, saw_benign, _modified = _sanitize_diag_tree(meta, depth=depth)
    return san is None and saw_benign


def _is_warning_only_err_meta(meta: Any, *, depth: int = 0) -> bool:
    """Return True iff *meta* represents only benign warning/non-error log records."""
    return _is_non_error_log_only_err_meta(meta, depth=depth)


def _has_actionable_error_field(raw_err: Any, *, depth: int = 0) -> bool:
    """Return True iff an `error` payload field carries non-empty, non-benign diagnostic content."""
    if raw_err is None or raw_err is False:
        return False
    if raw_err is True:
        return True
    san, _saw_benign, _modified = _sanitize_diag_tree(
        raw_err, depth=depth, strip_response_keys=True
    )
    if san is None:
        return False
    if isinstance(san, str):
        return bool(san.strip())
    return bool(san)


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
    base_is_pt: bool | None = None,
    overlay_is_pt: bool | None = None,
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
    b_pt = _is_print_timeout_meta(base) if base_is_pt is None else base_is_pt
    o_pt = _is_print_timeout_meta(overlay) if overlay_is_pt is None else overlay_is_pt
    b_term = _is_terminal_client_err_identity(base)
    o_term = _is_terminal_client_err_identity(overlay)
    b_trans = not b_term and not b_pt and (
        _norm_err_identity(base.get("status")) in _TRANSIENT_ERR_STATUSES
        or _norm_err_identity(base.get("reason")) in _TRANSIENT_ERR_REASONS
        or _norm_err_code(base.get("code")) in _TRANSIENT_ERR_CODES
    )
    o_trans = not o_term and not o_pt and (
        _norm_err_identity(overlay.get("status")) in _TRANSIENT_ERR_STATUSES
        or _norm_err_identity(overlay.get("reason")) in _TRANSIENT_ERR_REASONS
        or _norm_err_code(overlay.get("code")) in _TRANSIENT_ERR_CODES
    )
    if b_trans and o_term:
        return True
    if _is_terminal_http_status_or_code(base) and o_trans:
        return True
    if (
        b_term
        and not b_pt
        and (base.get("retryable") is not False or overlay.get("retryable") is True)
        and o_trans
    ):
        return True
    if (
        not same_object
        and b_term
        and not b_pt
        and overlay.get("retryable") is True
        and not o_term
    ):
        return True
    if (
        not same_object
        and base.get("retryable") is False
        and not b_trans
        and not b_term
        and o_trans
        and overlay.get("retryable") is not False
    ):
        return True
    if (
        not same_object
        and (o_pt and overlay.get("retryable") is not True)
        and not b_pt
    ):
        return True
    return (
        not same_object
        and base.get("retryable") is True
        and not b_term
        and o_term
        and overlay.get("retryable") is not True
    )


def _val_has_print_timeout(
    val: Any, *, depth: int = 0, allow_unanchored_pt: bool = False
) -> bool:
    """Check ONLY diagnostic fields (never `response`/`structured_output`) for `print_timeout`."""
    if val is None or isinstance(val, bool) or depth > _MAX_DIAG_DEPTH:
        return False
    if isinstance(val, str):
        return _text_has_actionable_print_timeout(
            val, depth=depth + 1, allow_unanchored_pt=allow_unanchored_pt
        )
    if isinstance(val, list):
        return any(
            _val_has_print_timeout(
                it, depth=depth + 1, allow_unanchored_pt=allow_unanchored_pt
            )
            for it in val
        )
    if isinstance(val, dict):
        if not _has_non_benign_finish_reason(val) and (
            _is_non_error_json_log(val) or _is_warning_err_meta(val)
        ):
            return False
        for k in _PRINT_TIMEOUT_DIAG_KEYS:
            if k in val and _val_has_print_timeout(
                val[k], depth=depth + 1, allow_unanchored_pt=True
            ):
                return True
        return False
    return False


def _is_print_timeout_meta(meta: Any) -> bool:
    if not isinstance(meta, dict):
        return False
    if _norm_err_identity(meta.get("reason")) == "print_timeout":
        return True
    return _val_has_print_timeout(meta)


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
        overlay_is_pt = _is_print_timeout_meta(overlay_d)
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


class _ErrMetaAccumulator:
    """In-place O(1)-amortized error-metadata accumulator avoiding per-item dict copies and warning rescans."""

    __slots__ = ("is_pt", "meta")

    def __init__(self, base: dict[str, Any] | None = None) -> None:
        if isinstance(base, dict) and not _is_warning_only_err_meta(base):
            self.meta: dict[str, Any] | None = dict(base)
            self.is_pt: bool = _is_print_timeout_meta(self.meta)
        else:
            self.meta = None
            self.is_pt = False

    def merge(
        self,
        overlay: dict[str, Any] | None,
        *,
        same_object: bool = False,
        overlay_verified: bool = False,
    ) -> None:
        if not isinstance(overlay, dict):
            return
        if not overlay_verified and _is_warning_only_err_meta(overlay):
            return
        ov_is_pt = _is_print_timeout_meta(overlay)
        if self.meta is None:
            self.meta = dict(overlay)
            self.is_pt = ov_is_pt
            return
        acc = self.meta
        conflict = _err_meta_identities_conflict(
            acc,
            overlay,
            same_object=same_object,
            base_is_pt=self.is_pt,
            overlay_is_pt=ov_is_pt,
        )
        if (
            self.is_pt
            and acc.get("retryable") is not True
            and (conflict or (overlay.get("retryable") is True and not ov_is_pt))
        ):
            return
        if conflict:
            if same_object and acc.get("retryable") is False:
                self.meta = {**overlay, "retryable": False}
            else:
                self.meta = dict(overlay)
            self.is_pt = ov_is_pt
            return
        touched_pt_key = False
        for k, v in overlay.items():
            if same_object and k == "retryable" and acc.get("retryable") is False:
                continue
            if (
                k == "status"
                and _norm_err_identity(v) in _GENERIC_WRAPPER_STATUSES
                and _norm_err_identity(acc.get("status"))
                not in ("", *_GENERIC_WRAPPER_STATUSES)
            ):
                continue
            if (
                v is not None and (not isinstance(v, str) or v.strip() != "")
            ) or k not in acc:
                acc[k] = v
                if k in _PRINT_TIMEOUT_DIAG_KEYS:
                    touched_pt_key = True
        if ov_is_pt:
            self.is_pt = True
        elif self.is_pt and touched_pt_key:
            self.is_pt = _is_print_timeout_meta(acc)


def _merge_outer_with_child_meta(
    outer: dict[str, Any] | None,
    child: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, bool]:
    """Merge outer envelope metadata with nested child metadata, preserving terminal HTTP precedence.

    Returns `(merged_meta, used_child)`.
    """
    if outer and child is not None:
        eff_child = child
        if (
            _is_terminal_http_status_or_code(outer)
            and "retryable" not in outer
            and eff_child.get("retryable") is True
            and not _is_terminal_client_err_identity(eff_child)
        ):
            eff_child = {k: v for k, v in eff_child.items() if k != "retryable"}
        outer_child_conflict = _err_meta_identities_conflict(
            outer, eff_child, same_object=True
        )
        if outer_child_conflict and _is_terminal_http_status_or_code(outer):
            return dict(outer), False
        return _merge_err_meta(outer, eff_child, same_object=True), True
    if child is not None:
        return dict(child), True
    if outer:
        return dict(outer), False
    return None, False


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
    has_bracket = "[" in text
    err_m = pattern.search(text, 0)
    brace_pos = text.find("{", 0)
    if brace_pos == -1:
        brace_pos = n
    bracket_guard = _LinearContainerGuard()
    dirty_brace_guard = _LinearContainerGuard()
    dirty_brace_scan_end = -1
    cur_line_start = 0
    first_nl_0 = text.find("\n", 0)
    cur_line_end = n if first_nl_0 == -1 else first_nl_0
    cur_line_last_rbrace = text.rfind("}", 0, cur_line_end)
    dirty_trunc_line = -1
    while pos < n:
        if err_m is not None and err_m.start() < pos:
            err_m = pattern.search(text, pos)
        if err_m is None:
            break
        err_pos = err_m.start()
        if brace_pos < pos:
            brace_pos = text.find("{", pos)
            if brace_pos == -1:
                brace_pos = n
        next_limit = brace_pos if brace_pos < err_pos else err_pos
        if has_bracket and pos < next_limit:
            bracket_pos = text.find("[", pos, next_limit)
            if bracket_pos != -1:
                closed_b = _bracket_closes_before(text, bracket_pos, next_limit)
                if closed_b != -1:
                    pos = closed_b
                    continue
                if _can_start_json_container(text, bracket_pos):
                    allow_br, mapped_br_end = bracket_guard.allow_decode(
                        text, bracket_pos
                    )
                    if not allow_br:
                        pos = bracket_pos + 1
                        continue
                    if bracket_pos > cur_line_end:
                        cur_line_start = (
                            text.rfind("\n", cur_line_end, bracket_pos) + 1
                        )
                        nl_br = text.find("\n", bracket_pos)
                        cur_line_end = n if nl_br == -1 else nl_br
                        cur_line_last_rbrace = text.rfind(
                            "}", cur_line_start, cur_line_end
                        )
                    arr_obj, arr_end, arr_err_eb = _raw_decode_linear(
                        decoder,
                        text,
                        bracket_pos,
                        mapped_br_end if mapped_br_end != -1 else cur_line_end,
                        has_line_close=(
                            mapped_br_end != -1 and mapped_br_end - bracket_pos <= 4096
                        ),
                    )
                    if arr_err_eb is not None:
                        bracket_guard.record_failure(
                            n,
                            bracket_pos,
                            arr_err_eb,
                            used_map=(mapped_br_end != -1),
                            mapped_end=mapped_br_end,
                        )
                        pos = bracket_pos + 1
                        continue
                    if isinstance(arr_obj, list):
                        pos = arr_end
                        continue
                pos = bracket_pos + 1
                continue
        if brace_pos < err_pos:
            if not _can_start_json_container(text, brace_pos):
                pos = brace_pos + 1
                continue
            if brace_pos > cur_line_end:
                cur_line_start = text.rfind("\n", cur_line_end, brace_pos) + 1
                nl_b = text.find("\n", brace_pos)
                cur_line_end = n if nl_b == -1 else nl_b
                cur_line_last_rbrace = text.rfind("}", cur_line_start, cur_line_end)
            line_start = cur_line_start
            line_end_b = cur_line_end
            if dirty_trunc_line == line_start:
                clean_trunc_prefix = False
            else:
                prefix = text[line_start:brace_pos]
                clean_trunc_prefix = (
                    not prefix.strip() or _is_bracket_tag_prefix(prefix)
                )
                if not clean_trunc_prefix:
                    dirty_trunc_line = line_start
            dirty_single_close = -1
            mapped_brace_end = -1
            if not clean_trunc_prefix:
                if (
                    brace_pos < cur_line_last_rbrace
                    and brace_pos >= dirty_brace_scan_end
                ):
                    dirty_single_close = _line_brace_close_end(
                        text, brace_pos, line_end_b
                    )
                    dirty_brace_scan_end = (
                        line_end_b
                        if dirty_single_close == -1
                        else dirty_single_close
                    )
                if dirty_single_close == -1:
                    allow_db, mapped_brace_end = dirty_brace_guard.allow_decode(
                        text, brace_pos
                    )
                    if not allow_db:
                        pos = brace_pos + 1
                        continue
            eff_line_end = (
                dirty_single_close
                if dirty_single_close != -1
                else (mapped_brace_end if mapped_brace_end != -1 else line_end_b)
            )
            obj_b, end_pos_b, err_b_pos = _raw_decode_linear(
                decoder,
                text,
                brace_pos,
                eff_line_end,
                has_line_close=(
                    (clean_trunc_prefix and brace_pos < cur_line_last_rbrace)
                    or (
                        dirty_single_close != -1
                        and dirty_single_close - brace_pos <= 4096
                    )
                    or (
                        mapped_brace_end != -1
                        and mapped_brace_end - brace_pos <= 4096
                    )
                ),
            )
            if err_b_pos is not None:
                if (
                    clean_trunc_prefix
                    and _line_brace_close_end(text, brace_pos, line_end_b) == -1
                ):
                    end_pos_b = _find_truncated_json_span_end(
                        text,
                        brace_pos,
                        err_b_pos,
                        decoder,
                        stop_on_valid_col0_json=True,
                    )
                    pos = (
                        end_pos_b + 1
                        if (end_pos_b < n and text[end_pos_b] == "\n")
                        else end_pos_b
                    )
                else:
                    if not clean_trunc_prefix and dirty_single_close == -1:
                        dirty_brace_guard.record_failure(
                            n,
                            brace_pos,
                            err_b_pos,
                            used_map=(mapped_brace_end != -1),
                            mapped_end=mapped_brace_end,
                        )
                    pos = brace_pos + 1
                continue
            if isinstance(obj_b, dict):
                pos = end_pos_b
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
    s = (raw or "").strip()
    if not s or "\n" in s or "\r" in s:
        return False
    m = _AGY_ERROR_PREFIX_RE.match(s)
    if m is None:
        return False
    body = s[m.end() :].strip()
    if not (
        _PLAIN_WARNING_PREFIX_RE.match(body)
        or re.match(r"^WARNING\b", body, re.I)
    ):
        return False
    return _AGY_ERROR_PREFIX_RE.search(body) is None


def _agy_error_body(raw: str, *, preserve_trailing_ws: bool = False) -> str:
    stripped = (raw or "").lstrip()
    if not preserve_trailing_ws:
        stripped = stripped.rstrip()
    m = _AGY_ERROR_PREFIX_RE.match(stripped)
    body = stripped[m.end() :] if m is not None else stripped
    return body.lstrip() if preserve_trailing_ws else body.strip()


def _synthesize_text_err_meta(text: str) -> dict[str, Any] | None:
    """Synthesize structured error identity (`status`/`code`/`reason`) from plain error text."""
    body = (text or "").strip()
    if not body:
        return None
    low = body.lower()
    if "print_timeout" in low or _PRINT_TIMEOUT_PHRASE_RE.search(low):
        return {"reason": "print_timeout", "retryable": False}
    synth: dict[str, Any] = {}
    rpc_status = _extract_go_rpc_status(body)
    if rpc_status:
        synth["status"] = rpc_status
    else:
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


def _normalize_err_meta(
    raw: Any, *, depth: int = 0, _sanitized: bool = False
) -> dict[str, Any] | None:
    """Normalize structured or plain-text error metadata, unwrapping nested `error`/`detail` dicts/lists."""
    if depth > _MAX_DIAG_DEPTH or raw is None:
        return None
    if isinstance(raw, list):
        list_acc = _ErrMetaAccumulator()
        for item in raw:
            if not _sanitized:
                if isinstance(item, dict) and _is_non_error_log_only_err_meta(
                    item, depth=depth + 1
                ):
                    continue
                if isinstance(item, str) and _is_non_error_log_string(
                    item, depth=depth + 1
                ):
                    continue
            cand = _normalize_err_meta(item, depth=depth + 1, _sanitized=_sanitized)
            if cand is not None:
                list_acc.merge(cand, same_object=True)
        return list_acc.meta
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        if s.startswith("[") and _can_start_json_container(s, 0):
            try:
                parsed_list = json.loads(s)
            except (json.JSONDecodeError, ValueError, RecursionError):
                parsed_list = None
            if isinstance(parsed_list, list):
                return _normalize_err_meta(parsed_list, depth=depth + 1)
        if "AGY_ERROR" in s:
            extracted = _extract_agy_error_meta(s, anchored=False)
            if extracted is not None:
                return extracted
            s = _strip_non_error_log_text(s, depth=depth, strip_response_keys=True)
            if not s:
                return None
        if _is_non_error_log_string(s, depth=depth):
            return None
        if "{" in s:
            embedded_dicts = _scan_embedded_json_dicts(s)
            embedded_acc = _ErrMetaAccumulator()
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
                    embedded_acc.merge(cand_e, same_object=True)
            embedded_meta = embedded_acc.meta
            outer_parts.append(s[outer_cur:])
            outer_text = _strip_non_error_log_text(
                "".join(outer_parts), depth=depth, strip_response_keys=True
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
            if embedded_dicts:
                return outer_meta
            if outer_meta is not None and (
                _is_terminal_http_status_or_code(outer_meta)
                or _is_print_timeout_meta(outer_meta)
            ):
                return outer_meta
            s = _strip_non_error_log_text(s, depth=depth, strip_response_keys=True)
            if not s:
                return None
        return _synthesize_text_err_meta(s)
    if not isinstance(raw, dict):
        return None
    orig_raw = raw
    if not _sanitized:
        san_root, _sb_root, _sm_root = _sanitize_diag_tree(
            raw, depth=depth, strip_response_keys=True
        )
        if not isinstance(san_root, dict) or not san_root:
            return None
        raw = san_root
    if (
        isinstance(orig_raw.get("event"), str)
        and orig_raw["event"].strip().lower() == "result"
        and isinstance(orig_raw.get("result"), dict)
    ):
        res_meta, _res_diag, _res_obj = _extract_error_result_payload_diag(orig_raw)
        if res_meta is not None:
            outer_rest = {
                k: v for k, v in raw.items() if k not in ("event", "type", "result")
            }
            if not outer_rest:
                return res_meta
            outer_meta = _normalize_err_meta(
                outer_rest, depth=depth + 1, _sanitized=True
            )
            merged_res, _used_res = _merge_outer_with_child_meta(outer_meta, res_meta)
            return merged_res
    nested_keys = ("error",)
    outer: dict[str, Any] = {}
    saw_warning_nested = False
    for k, v in raw.items():
        if k in nested_keys or k in ("event", "type"):
            continue
        if k in ("detail", "details"):
            if v is not None and (not isinstance(v, str) or v.strip()):
                outer[k] = v
        elif k in ("message", "msg", "short_error"):
            if v is None or (isinstance(v, str) and not v.strip()):
                continue
            outer[k] = v
        else:
            outer[k] = v
    _apply_native_error_code_fields(outer)
    outer_detail_vals: dict[str, Any] = {
        dk: outer[dk] for dk in ("detail", "details") if dk in outer
    }
    outer_msg_vals: dict[str, Any] = {
        mk: outer[mk] for mk in ("message", "msg", "short_error") if mk in outer
    }
    nested_meta: dict[str, Any] | None = None
    for nk in nested_keys:
        nv = raw.get(nk)
        if isinstance(nv, (dict, list)):
            cand = _normalize_err_meta(nv, depth=depth + 1, _sanitized=True)
            if cand is not None:
                nested_meta = _merge_err_meta(nested_meta, cand, same_object=True)
        elif isinstance(nv, str) and nv.strip():
            nv_s = nv.strip()
            cand = _normalize_err_meta(nv_s, depth=depth + 1)
            if cand is not None:
                nested_meta = _merge_err_meta(nested_meta, cand, same_object=True)
            outer.setdefault("message", nv_s)
    if saw_warning_nested and nested_meta is None and not outer:
        return None
    merged, merged_used_nested = _merge_outer_with_child_meta(outer, nested_meta)
    if not merged:
        return None

    def _has_known_id(d: dict[str, Any]) -> bool:
        return (
            _is_terminal_client_err_identity(d)
            or _is_transient_err_identity(d)
            or _is_print_timeout_meta(d)
        )

    saw_child_pt = bool(
        merged_used_nested
        and isinstance(nested_meta, dict)
        and _norm_err_identity(nested_meta.get("reason")) == "print_timeout"
    )

    def _merge_sub_meta(
        target: dict[str, Any],
        sub: dict[str, Any],
        *,
        skip_msg_keys: bool = False,
        allow_child_pt_override: bool = True,
        sub_key: str = "",
    ) -> None:
        target_base = (
            {k: v for k, v in target.items() if k != sub_key} if sub_key else target
        )
        known = _has_known_id(target_base)
        if not known:
            for k, v in sub.items():
                if skip_msg_keys and k in ("message", "msg", "short_error"):
                    continue
                if k == "retryable":
                    if (
                        v is False
                        and allow_child_pt_override
                        and _is_print_timeout_meta(sub)
                    ):
                        target["retryable"] = False
                    else:
                        target.setdefault("retryable", v)
                elif (
                    k == "status"
                    and _norm_err_identity(target.get("status"))
                    in ("", *_GENERIC_WRAPPER_STATUSES)
                ) or not _norm_err_identity(target.get(k)):
                    target[k] = v
            return
        if (
            _norm_err_identity(target_base.get("status")) == "internal"
            and not _is_terminal_client_err_identity(target_base)
            and not _is_print_timeout_meta(target_base)
            and _norm_err_code(target_base.get("code")) in ("", "500")
            and not _norm_err_identity(target_base.get("reason"))
        ):
            sub_status_norm = _norm_err_identity(sub.get("status"))
            sub_code_norm = _norm_err_code(sub.get("code"))
            sub_reason_norm = _norm_err_identity(sub.get("reason"))
            sub_is_term = _is_terminal_client_err_identity(sub)
            sub_is_rl = (
                sub_status_norm == "resource_exhausted"
                or sub_code_norm in ("429", "529")
                or sub_reason_norm in _TRANSIENT_ERR_REASONS
            )
            if sub_is_term or sub_is_rl:
                if (
                    sub_status_norm in _TERMINAL_CLIENT_ERR_STATUSES
                    or (sub_is_rl and sub_status_norm == "resource_exhausted")
                ):
                    target["status"] = sub["status"]
                if (
                    sub_code_norm in _TERMINAL_CLIENT_ERR_CODES
                    or (sub_is_rl and sub_code_norm in ("429", "529"))
                ) and _norm_err_code(target.get("code")) in ("", "500"):
                    target["code"] = sub["code"]
                if (
                    sub_reason_norm in _TERMINAL_CLIENT_ERR_REASONS
                    or (sub_is_rl and sub_reason_norm in _TRANSIENT_ERR_REASONS)
                ) and not _norm_err_identity(target.get("reason")):
                    target["reason"] = sub["reason"]
        if isinstance(sub.get("retryable"), bool) and "retryable" not in target:
            sub_ret = sub["retryable"]
            if (
                sub_ret is True
                and _is_terminal_http_status_or_code(target)
                and not _is_terminal_client_err_identity(sub)
            ):
                return
            sub_conflict = _err_meta_identities_conflict(
                target, sub, same_object=True
            )
            if not sub_conflict or (
                sub_ret is False and not _is_terminal_http_status_or_code(target)
            ):
                target["retryable"] = sub_ret

    for dk in ("detail", "details"):
        if dk not in outer_detail_vals:
            continue
        det_val = merged.get(dk)
        if det_val is None or det_val is not outer_detail_vals[dk]:
            continue
        if (
            merged_used_nested
            and nested_meta is not None
            and dk in nested_meta
            and nested_meta[dk] is det_val
        ):
            continue
        det_meta = _normalize_err_meta(det_val, depth=depth + 1, _sanitized=True)
        if isinstance(det_meta, dict):
            if _norm_err_identity(det_meta.get("reason")) == "print_timeout":
                saw_child_pt = True
            _merge_sub_meta(merged, det_meta, sub_key=dk)
    for mk in ("message", "msg", "short_error"):
        if mk not in outer_msg_vals:
            continue
        msg_val = merged.get(mk)
        if msg_val is None or msg_val is not outer_msg_vals[mk]:
            continue
        if (
            merged_used_nested
            and nested_meta is not None
            and mk in nested_meta
            and nested_meta[mk] is msg_val
        ):
            continue
        if isinstance(msg_val, str) and not msg_val.strip():
            continue
        if not isinstance(msg_val, (str, dict, list)):
            continue
        synth = _normalize_err_meta(msg_val, depth=depth + 1, _sanitized=True)
        if isinstance(synth, dict):
            if _norm_err_identity(synth.get("reason")) == "print_timeout":
                saw_child_pt = True
            _merge_sub_meta(
                merged,
                synth,
                skip_msg_keys=True,
                allow_child_pt_override=isinstance(msg_val, (dict, list)),
                sub_key=mk,
            )
    if not merged.get("reason") and (
        saw_child_pt
        or any(
            _norm_err_identity(merged.get(rk)) == "print_timeout"
            for rk in ("finish_reason", "finished_reason", "status")
        )
    ):
        merged["reason"] = "print_timeout"
    return merged


_JSON_STR_ESC_MAP: dict[str, str] = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}


_HEX_DIGITS: frozenset[str] = frozenset("0123456789abcdefABCDEF")


def _unescape_truncated_json_str(raw_quoted_tail: str) -> str:
    """Decode JSON string escapes from a truncated `\"...` tail without crashing on trailing partial escapes."""
    s = raw_quoted_tail[1:] if raw_quoted_tail.startswith('"') else raw_quoted_tail
    if "\\" not in s:
        return s
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= n:
            break
        nxt = s[i + 1]
        if nxt in _JSON_STR_ESC_MAP:
            out.append(_JSON_STR_ESC_MAP[nxt])
            i += 2
        elif nxt == "u" and i + 6 <= n:
            hx = s[i + 2 : i + 6]
            if len(hx) == 4 and all(c in _HEX_DIGITS for c in hx):
                out.append(chr(int(hx, 16)))
                i += 6
            else:
                out.append(ch)
                i += 1
        else:
            out.append(nxt)
            i += 2
    return "".join(out)


_JSON_PRIMITIVE_LINE_RE = re.compile(
    r"^(?:true|false|null|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)\s*(?:,\s*)?$"
)


def _is_valid_json_cont_line(ls: str) -> bool:
    """Return True iff non-empty stripped *ls* is a sequence of valid JSON tokens (optional trailing unclosed string)."""
    if not ls:
        return True
    n = len(ls)
    i = 0
    prev = "start"
    while i < n:
        ch = ls[i]
        if ch in " \t\r":
            i += 1
            continue
        if ch == "{":
            if prev not in ("start", "open_arr", "colon", "comma"):
                return False
            prev = "open_obj"
            i += 1
        elif ch == "[":
            if prev not in ("start", "open_arr", "colon", "comma"):
                return False
            prev = "open_arr"
            i += 1
        elif ch == "}":
            if prev not in ("start", "open_obj", "value", "str"):
                return False
            prev = "value"
            i += 1
        elif ch == "]":
            if prev not in ("start", "open_arr", "value", "str"):
                return False
            prev = "value"
            i += 1
        elif ch == ":":
            if prev not in ("start", "str"):
                return False
            prev = "colon"
            i += 1
        elif ch == ",":
            if prev not in ("start", "value", "str"):
                return False
            prev = "comma"
            i += 1
        elif ch == '"':
            if prev not in ("start", "open_obj", "open_arr", "colon", "comma"):
                return False
            i += 1
            esc = False
            closed = False
            while i < n:
                c = ls[i]
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    closed = True
                    i += 1
                    break
                i += 1
            if not closed:
                return True
            prev = "str"
        elif ch == "-" or ("0" <= ch <= "9"):
            if prev not in ("start", "open_arr", "colon", "comma"):
                return False
            if ch == "-":
                i += 1
                if i >= n or not ("0" <= ls[i] <= "9"):
                    return False
            if ls[i] == "0":
                i += 1
                if i < n and ("0" <= ls[i] <= "9"):
                    return False
            else:
                while i < n and ("0" <= ls[i] <= "9"):
                    i += 1
            if i < n and ls[i] == ".":
                i += 1
                if i >= n or not ("0" <= ls[i] <= "9"):
                    return False
                while i < n and ("0" <= ls[i] <= "9"):
                    i += 1
            if i < n and ls[i] in "eE":
                i += 1
                if i < n and ls[i] in "+-":
                    i += 1
                if i >= n or not ("0" <= ls[i] <= "9"):
                    return False
                while i < n and ("0" <= ls[i] <= "9"):
                    i += 1
            if i < n and ls[i] not in " \t\r,}]":
                return False
            prev = "value"
        elif ch == "t" and ls.startswith("true", i):
            if prev not in ("start", "open_arr", "colon", "comma"):
                return False
            i += 4
            if i < n and ls[i] not in " \t\r,}]":
                return False
            prev = "value"
        elif ch == "f" and ls.startswith("false", i):
            if prev not in ("start", "open_arr", "colon", "comma"):
                return False
            i += 5
            if i < n and ls[i] not in " \t\r,}]":
                return False
            prev = "value"
        elif ch == "n" and ls.startswith("null", i):
            if prev not in ("start", "open_arr", "colon", "comma"):
                return False
            i += 4
            if i < n and ls[i] not in " \t\r,}]":
                return False
            prev = "value"
        else:
            return False
    return True


def _scan_unclosed_frag_span(
    text: str,
    b_idx: int,
    *,
    first_line_end: int | None = None,
    max_end: int | None = None,
) -> tuple[int, bool]:
    """Scan a `{...` JSON candidate from *b_idx*, returning `(end_pos, is_unclosed)`.

    Stops when `{` closes to depth 0 (`is_unclosed=False`), at the end of any line with
    an unclosed JSON string, at a col-0 `AGY_ERROR:` line, or before any plain non-JSON line.
    """
    n = len(text) if max_end is None else min(len(text), max_end)
    depth = 0
    in_str = False
    esc = False
    line_start = b_idx
    first_line = True
    while line_start < n:
        if first_line and first_line_end is not None:
            le = first_line_end if first_line_end <= n else n
            nl = -1 if le >= n else le
        else:
            nl = text.find("\n", line_start, n)
            le = n if nl == -1 else nl
        if not first_line:
            line = text[line_start:le]
            if _LINE_AGY_ERROR_RE.match(line):
                return line_start - 1, depth > 0
            ls = line.lstrip(" \t\r")
            if ls and not _is_valid_json_cont_line(ls):
                return line_start - 1, depth > 0
        for i in range(line_start, le):
            ch = text[i]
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
                    return i + 1, False
        if in_str:
            return le, True
        first_line = False
        if nl == -1:
            break
        line_start = nl + 1
    return n, depth > 0


def _sanitize_truncated_diag_str_tail(raw_quoted_tail: str, *, depth: int = 0) -> str:
    """Unescape and sanitize a truncated JSON string value, stripping embedded non-error/non-diag fragments."""
    if depth > _MAX_DIAG_DEPTH or not raw_quoted_tail:
        return ""
    unesc = _unescape_truncated_json_str(raw_quoted_tail).strip()
    if not unesc:
        return ""
    cleaned = _strip_non_error_log_text(
        unesc, depth=depth + 1, strip_response_keys=True
    )
    if not cleaned:
        return ""
    if "{" in cleaned:
        rem_parts: list[str] = []
        pos = 0
        n_c = len(cleaned)
        scan_high_water = -1
        first_nl_c = cleaned.find("\n", 0)
        cur_line_end = n_c if first_nl_c == -1 else first_nl_c
        while pos < n_c:
            b_idx = cleaned.find("{", pos)
            if b_idx == -1:
                rem_parts.append(cleaned[pos:])
                break
            if not _can_start_json_container(cleaned, b_idx) or b_idx < scan_high_water:
                rem_parts.append(cleaned[pos : b_idx + 1])
                pos = b_idx + 1
                continue
            j_k = b_idx + 1
            while j_k < n_c and cleaned[j_k] in " \t\r\n":
                j_k += 1
            if j_k >= n_c or cleaned[j_k] != '"':
                rem_parts.append(cleaned[pos : b_idx + 1])
                pos = b_idx + 1
                continue
            if b_idx > cur_line_end:
                nl_c = cleaned.find("\n", b_idx)
                cur_line_end = n_c if nl_c == -1 else nl_c
            frag_end, is_unclosed = _scan_unclosed_frag_span(
                cleaned, b_idx, first_line_end=cur_line_end
            )
            if frag_end > scan_high_water:
                scan_high_water = frag_end
            if is_unclosed:
                frag = cleaned[b_idx:frag_end]
                if _parse_truncated_json_root_fields(frag):
                    t_m, t_d = _extract_truncated_json_error_diag(
                        frag, depth=depth + 1
                    )
                    if t_m is not None or t_d:
                        rem_parts.append(cleaned[pos:b_idx])
                        rem_parts.append(t_d or "")
                        pos = frag_end
                        continue
                    if (
                        not _truncated_diag_has_signal(
                            frag, "print_timeout", depth=depth + 1
                        )
                        and not _truncated_diag_has_signal(
                            frag, "deadline_exceeded", depth=depth + 1
                        )
                    ):
                        rem_parts.append(cleaned[pos:b_idx])
                        pos = frag_end
                        continue
            rem_parts.append(cleaned[pos : b_idx + 1])
            pos = b_idx + 1
        cleaned = "".join(rem_parts).strip()
    return cleaned


def _extract_truncated_array_error_items(
    arr_body: str,
    *,
    depth: int = 0,
    parent_key: str = "detail",
    benign_status: bool = False,
) -> list[Any]:
    """Extract sanitized actionable error items from an unclosed JSON `[...` array."""
    if depth > _MAX_DIAG_DEPTH or not arr_body:
        return []
    s = arr_body.lstrip()
    if not s.startswith("["):
        return []
    is_error_key = parent_key == "error"
    decoder = json.JSONDecoder()
    items: list[Any] = []
    i = 1
    n = len(s)
    while i < n:
        while i < n and s[i] in " \t\r\n,":
            i += 1
        if i >= n or s[i] == "]":
            break
        try:
            elem, next_i = decoder.raw_decode(s, i)
        except (json.JSONDecodeError, ValueError, RecursionError):
            rem = s[i:].lstrip()
            if rem.startswith("{"):
                _sub_m, sub_d = _extract_truncated_json_error_diag(
                    rem,
                    depth=depth + 1,
                    inside_err_field=(is_error_key or not benign_status),
                )
                if sub_d:
                    with contextlib.suppress(
                        json.JSONDecodeError, ValueError, RecursionError
                    ):
                        items.append(json.loads(sub_d))
            elif rem.startswith("["):
                sub_items = _extract_truncated_array_error_items(
                    rem,
                    depth=depth + 1,
                    parent_key=parent_key,
                    benign_status=benign_status,
                )
                if sub_items:
                    items.append(sub_items)
            elif rem.startswith('"'):
                cleaned_s = _sanitize_truncated_diag_str_tail(rem, depth=depth + 1)
                if cleaned_s and (
                    is_error_key
                    or _synthesize_text_err_meta(cleaned_s) is not None
                    or _is_transient_err_text(cleaned_s)
                    or _text_has_actionable_print_timeout(
                        cleaned_s, depth=depth + 1, allow_unanchored_pt=True
                    )
                    or _text_has_actionable_deadline_exceeded(
                        cleaned_s, depth=depth + 1
                    )
                ):
                    items.append(cleaned_s)
            break
        if isinstance(elem, dict):
            ev_e = elem.get("event")
            is_non_err_ev_e = (
                isinstance(ev_e, str)
                and ev_e.strip().lower() not in ("", "error", "result")
            )
            if not is_non_err_ev_e and not _is_non_error_log_only_err_meta(
                elem, depth=depth + 1
            ):
                san_e, _sb, _sm = _sanitize_diag_tree(
                    elem, depth=depth + 1, strip_response_keys=True
                )
                if isinstance(san_e, dict):
                    if is_error_key:
                        if _has_actionable_error_field(san_e, depth=depth + 1):
                            items.append(san_e)
                    elif benign_status:
                        if _has_structured_err_detail(san_e, depth=depth + 1):
                            items.append(san_e)
                    elif (
                        _has_structured_err_detail(san_e, depth=depth + 1)
                        or _diag_obj_has_structured_err(san_e, depth=depth + 1)
                    ):
                        items.append(san_e)
        elif isinstance(elem, list):
            san_l, _sb, _sm = _sanitize_diag_tree(
                elem, depth=depth + 1, strip_response_keys=True
            )
            if isinstance(san_l, list) and (
                (is_error_key and bool(san_l))
                or _has_structured_err_detail(san_l, depth=depth + 1)
            ):
                items.append(san_l)
        elif isinstance(elem, str) and elem.strip():
            cleaned_e = _strip_non_error_log_text(
                elem, depth=depth + 1, strip_response_keys=True
            )
            if cleaned_e and (
                is_error_key
                or _synthesize_text_err_meta(cleaned_e) is not None
                or _is_transient_err_text(cleaned_e)
                or _text_has_actionable_print_timeout(
                    cleaned_e, depth=depth + 1, allow_unanchored_pt=True
                )
                or _text_has_actionable_deadline_exceeded(
                    cleaned_e, depth=depth + 1
                )
            ):
                items.append(cleaned_e)
        i = next_i
    return items


def _truncated_array_has_signal(
    arr_body: str, signal: str, *, depth: int = 0
) -> bool:
    """Return True iff *signal* appears in diagnostic fields of elements inside an unclosed JSON `[...` array."""
    if depth > _MAX_DIAG_DEPTH or not arr_body:
        return False
    arr_low = arr_body.lower()
    if (
        not _has_actionable_signal_text(
            arr_body, arr_low, signal, allow_unanchored_pt=True
        )
        and "\\u" not in arr_low
    ):
        return False
    s = arr_body.strip()
    if not s.startswith("["):
        return False
    decoder = json.JSONDecoder()
    i = 1
    n = len(s)
    while i < n:
        while i < n and s[i] in " \t\r\n,":
            i += 1
        if i >= n or s[i] == "]":
            break
        try:
            elem, next_i = decoder.raw_decode(s, i)
        except (json.JSONDecodeError, ValueError, RecursionError):
            rem = s[i:].strip()
            if rem.startswith("{"):
                return _truncated_diag_has_signal(rem, signal, depth=depth + 1)
            if rem.startswith("["):
                return _truncated_array_has_signal(rem, signal, depth=depth + 1)
            if rem.startswith('"'):
                inner = _unescape_truncated_json_str(rem)
                if signal == "print_timeout":
                    return _text_has_actionable_print_timeout(
                        inner, depth=depth + 1, allow_unanchored_pt=True
                    )
                return _text_has_actionable_deadline_exceeded(inner, depth=depth + 1)
            return _has_actionable_signal_text(
                rem, rem.lower(), signal, allow_unanchored_pt=True
            )
        if signal == "print_timeout":
            if _val_has_print_timeout(elem, depth=depth + 1, allow_unanchored_pt=True):
                return True
        elif _val_has_deadline_exceeded(elem, depth=depth + 1):
            return True
        i = next_i
    return False


def _truncated_diag_has_signal(
    body: str, signal: str, *, depth: int = 0
) -> bool:
    """Return True iff *signal* (`print_timeout` / `deadline_exceeded`) appears in diagnostic fields of an unclosed JSON fragment."""
    if depth > _MAX_DIAG_DEPTH or not body:
        return False
    body_low = body.lower()
    if (
        not _has_actionable_signal_text(
            body, body_low, signal, allow_unanchored_pt=True
        )
        and "\\u" not in body_low
    ):
        return False
    if _is_truncated_non_error_json_log(body) or _is_truncated_response_json(body):
        return False
    fields, trunc_key, trunc_tail = _parse_truncated_json_root_fields_with_tail(body)
    if not fields:
        return False
    status_val = fields.get("status")
    status_up = status_val.strip().upper() if isinstance(status_val, str) else ""
    if status_up in ("WARNING", "WARN") and not _has_non_benign_finish_reason(fields):
        return False
    ev_low = ""
    if "event" in fields and fields["event"] is not _TRUNCATED_UNPARSED:
        ev = fields["event"]
        if not isinstance(ev, str) or ev.strip().lower() not in ("error", "result"):
            return False
        ev_low = ev.strip().lower()
    if ev_low == "result":
        res_val = fields.get("result")
        if isinstance(res_val, dict):
            if signal == "print_timeout":
                if _val_has_print_timeout(res_val, depth=depth + 1):
                    return True
            elif _val_has_deadline_exceeded(res_val, depth=depth + 1):
                return True
        elif (
            trunc_key == "result"
            and trunc_tail
            and (
                _has_actionable_signal_text(
                    trunc_tail, trunc_tail.lower(), signal, allow_unanchored_pt=True
                )
                or "\\u" in trunc_tail.lower()
            )
            and trunc_tail.strip().startswith("{")
            and _truncated_diag_has_signal(
                trunc_tail.strip(), signal, depth=depth + 1
            )
        ):
            return True
    complete_diag = {
        k: v
        for k, v in fields.items()
        if v is not _TRUNCATED_UNPARSED and k in _PRINT_TIMEOUT_DIAG_KEYS
    }
    if complete_diag:
        san, _sb, _sm = _sanitize_diag_tree(
            complete_diag, depth=depth + 1, strip_response_keys=True
        )
        if isinstance(san, dict):
            if signal == "print_timeout":
                if _val_has_print_timeout(san, depth=depth + 1):
                    return True
            elif _val_has_deadline_exceeded(san, depth=depth + 1):
                return True
    if (
        trunc_key in _PRINT_TIMEOUT_DIAG_KEYS
        and trunc_tail
        and (
            _has_actionable_signal_text(
                trunc_tail, trunc_tail.lower(), signal, allow_unanchored_pt=True
            )
            or "\\u" in trunc_tail.lower()
        )
    ):
        tail_s = trunc_tail.strip()
        if tail_s.startswith("{"):
            return _truncated_diag_has_signal(tail_s, signal, depth=depth + 1)
        if tail_s.startswith("["):
            return _truncated_array_has_signal(tail_s, signal, depth=depth + 1)
        if tail_s.startswith('"'):
            inner = _unescape_truncated_json_str(tail_s)
            if signal == "print_timeout":
                return _text_has_actionable_print_timeout(
                    inner, depth=depth + 1, allow_unanchored_pt=True
                )
            return _text_has_actionable_deadline_exceeded(inner, depth=depth + 1)
        return _has_actionable_signal_text(
            tail_s, tail_s.lower(), signal, allow_unanchored_pt=True
        )
    return False


def _extract_truncated_json_error_diag(
    raw: str,
    *,
    depth: int = 0,
    inside_err_field: bool = False,
    from_agy_error: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    """Extract sanitized `(err_meta, diag_json)` from a truncated JSON error fragment without leaking `response` or unrelated keys."""
    if (
        depth > _MAX_DIAG_DEPTH
        or not _is_unclosed_brace_fragment(raw)
        or _is_truncated_non_error_json_log(raw)
        or (not inside_err_field and _is_truncated_response_json(raw))
    ):
        return None, ""
    root_fields, trunc_key, trunc_tail = _parse_truncated_json_root_fields_with_tail(
        raw
    )
    if not root_fields:
        return None, ""
    ev_raw = root_fields.get("event")
    tp_raw = root_fields.get("type")
    ev_low = ev_raw.strip().lower() if isinstance(ev_raw, str) else ""
    tp_low = tp_raw.strip().lower() if isinstance(tp_raw, str) else ""
    root_status_val = root_fields.get("status")
    root_status_up = (
        root_status_val.strip().upper() if isinstance(root_status_val, str) else ""
    )
    if "event" in root_fields and ev_raw is not _TRUNCATED_UNPARSED:
        if ev_low == "result":
            if root_status_up in ("WARNING", "WARN") and not _has_non_benign_finish_reason(
                root_fields
            ):
                return None, ""
            res_meta: dict[str, Any] | None = None
            res_diag = ""
            res_val = root_fields.get("result")
            if isinstance(res_val, dict):
                res_meta, res_diag, _res_obj = _extract_error_result_payload_diag(
                    {"event": "result", "result": res_val}
                )
            elif (
                res_val is _TRUNCATED_UNPARSED
                and trunc_key == "result"
                and trunc_tail.lstrip().startswith("{")
            ):
                res_meta, res_diag = _extract_truncated_json_error_diag(
                    trunc_tail.lstrip(), depth=depth + 1
                )
            if res_meta is not None or res_diag:
                outer_diag_root: dict[str, Any] = {
                    k: v
                    for k, v in root_fields.items()
                    if v is not _TRUNCATED_UNPARSED and k in _ERROR_RESULT_DIAG_KEYS
                }
                if outer_diag_root:
                    san_outer, _sb_o, _mod_o = _sanitize_diag_tree(
                        outer_diag_root, depth=depth + 1, strip_response_keys=True
                    )
                    outer_meta = (
                        _normalize_err_meta(san_outer, depth=depth + 1, _sanitized=True)
                        if isinstance(san_outer, dict) and san_outer
                        else None
                    )
                    if outer_meta is not None:
                        merged_res, _used_child = _merge_outer_with_child_meta(
                            outer_meta, res_meta
                        )
                        if merged_res is not None:
                            return merged_res, json.dumps(merged_res, sort_keys=True)
                        return outer_meta, json.dumps(outer_meta, sort_keys=True)
                return res_meta, res_diag
        elif ev_low != "error":
            return None, ""
    is_stream_err_ev = ev_low == "error" or tp_low == "error"
    complete_root: dict[str, Any] = {
        k: v
        for k, v in root_fields.items()
        if v is not _TRUNCATED_UNPARSED and k in _ERROR_RESULT_DIAG_KEYS
    }
    if ev_low == "error":
        complete_root["event"] = "error"
    if tp_low == "error":
        complete_root["type"] = "error"
    if trunc_key in ("error", "detail", "details") and trunc_tail:
        tail_l = trunc_tail.lstrip()
        if tail_l.startswith("{"):
            _sub_meta, sub_diag = _extract_truncated_json_error_diag(
                tail_l,
                depth=depth + 1,
                inside_err_field=(
                    trunc_key == "error"
                    or root_status_up not in _NON_ERROR_RESULT_STATUSES
                ),
            )
            if sub_diag:
                with contextlib.suppress(
                    json.JSONDecodeError, ValueError, RecursionError
                ):
                    complete_root[trunc_key] = json.loads(sub_diag)
        elif tail_l.startswith("["):
            sub_items = _extract_truncated_array_error_items(
                tail_l,
                depth=depth + 1,
                parent_key=trunc_key,
                benign_status=root_status_up in _NON_ERROR_RESULT_STATUSES,
            )
            if sub_items:
                complete_root[trunc_key] = sub_items
        elif tail_l.startswith('"'):
            cleaned_tail = _sanitize_truncated_diag_str_tail(
                tail_l, depth=depth + 1
            )
            if cleaned_tail:
                complete_root[trunc_key] = cleaned_tail
    elif trunc_key in ("message", "msg", "short_error") and trunc_tail:
        tail_l = trunc_tail.lstrip()
        if tail_l.startswith("{"):
            _sub_meta, sub_diag = _extract_truncated_json_error_diag(
                tail_l, depth=depth + 1, inside_err_field=True
            )
            if sub_diag:
                with contextlib.suppress(
                    json.JSONDecodeError, ValueError, RecursionError
                ):
                    complete_root[trunc_key] = json.loads(sub_diag)
        elif tail_l.startswith("["):
            sub_items = _extract_truncated_array_error_items(
                tail_l,
                depth=depth + 1,
                parent_key=trunc_key,
                benign_status=root_status_up in _NON_ERROR_RESULT_STATUSES,
            )
            if sub_items:
                complete_root[trunc_key] = sub_items
        elif tail_l.startswith('"'):
            cleaned_tail = _sanitize_truncated_diag_str_tail(
                tail_l, depth=depth + 1
            )
            if cleaned_tail:
                complete_root[trunc_key] = cleaned_tail
    if not complete_root:
        return None, ""
    status_val = complete_root.get("status")
    status_up = status_val.strip().upper() if isinstance(status_val, str) else ""
    is_warn_status = status_up in ("WARNING", "WARN")
    has_benign_level = any(
        isinstance(root_fields.get(lk), str)
        and root_fields[lk].strip().lower() in _NON_ERROR_LOG_LEVELS
        for lk in ("level", "severity")
    )
    has_err_field = False
    for ek in ("error", "detail", "details"):
        if ek not in complete_root:
            continue
        ev_c = complete_root[ek]
        if status_up in _NON_ERROR_RESULT_STATUSES:
            if ek == "error":
                if _has_actionable_error_field(ev_c):
                    has_err_field = True
                    break
            elif _has_structured_err_detail(ev_c):
                has_err_field = True
                break
        elif not _is_benign_truncated_error_val(ev_c):
            has_err_field = True
            break
    has_msg_signal = (
        (from_agy_error or inside_err_field)
        and status_up not in _NON_ERROR_RESULT_STATUSES
        and not is_warn_status
        and not has_benign_level
        and any(
            (
                isinstance(complete_root.get(mk), str)
                and complete_root[mk].strip()
                and (
                    inside_err_field
                    or _synthesize_text_err_meta(complete_root[mk]) is not None
                    or _is_transient_err_text(complete_root[mk])
                    or _text_has_actionable_print_timeout(
                        complete_root[mk], depth=depth + 1, allow_unanchored_pt=True
                    )
                    or _text_has_actionable_deadline_exceeded(
                        complete_root[mk], depth=depth + 1
                    )
                )
            )
            or (
                isinstance(complete_root.get(mk), (dict, list))
                and (
                    _has_structured_err_detail(complete_root[mk], depth=depth + 1)
                    or (
                        isinstance(complete_root[mk], dict)
                        and _diag_obj_has_structured_err(
                            complete_root[mk], depth=depth + 1
                        )
                    )
                )
            )
            for mk in ("message", "msg", "short_error")
        )
    )
    has_non_benign_err = (
        has_err_field
        or has_msg_signal
        or _has_structured_err_code_or_reason(complete_root)
        or (
            "status" in complete_root
            and (
                not isinstance(status_val, str)
                or status_up in _ERROR_RESULT_STATUSES
            )
        )
        or any(
            k in complete_root
            and not _is_benign_truncated_finish_reason_val(k, complete_root[k])
            for k in ("finish_reason", "finished_reason")
        )
        or (
            complete_root.get("retryable") is True
            and status_up not in _NON_ERROR_RESULT_STATUSES
            and not is_warn_status
        )
        or (
            complete_root.get("retryable") is False
            and status_up not in _NON_ERROR_RESULT_STATUSES
            and not is_warn_status
            and not has_benign_level
            and any(
                isinstance(complete_root.get(mk), str)
                and (
                    _synthesize_text_err_meta(complete_root[mk]) is not None
                    or _is_transient_err_text(complete_root[mk])
                )
                for mk in ("message", "msg", "short_error")
            )
        )
    )
    if is_warn_status and not has_non_benign_err:
        return None, ""
    if not has_non_benign_err and not is_stream_err_ev:
        return None, ""
    # Do NOT drop benign `level`/`severity` before verifying the fragment actually carries a real error trigger.
    if has_benign_level and not has_non_benign_err:
        return None, ""
    san, _saw_b, _mod = _sanitize_diag_tree(complete_root, strip_response_keys=True)
    if (
        not isinstance(san, dict)
        or not san
        or _is_non_error_log_only_err_meta(san)
        or _is_warning_only_err_meta(san)
    ):
        return None, ""
    meta = _normalize_err_meta(san)
    if isinstance(meta, dict) and _is_warning_only_err_meta(meta):
        return None, ""
    if meta is None and is_stream_err_ev:
        meta = dict(san)
    return meta, json.dumps(san, sort_keys=True)


def _synthesized_block_meta(
    raw: str, parsed_dict: dict[str, Any] | None
) -> dict[str, Any] | None:
    if isinstance(parsed_dict, dict):
        return _normalize_err_meta(parsed_dict)
    if not raw or _is_plain_warning_agy_error(raw):
        return None
    body_raw = _agy_error_body(raw, preserve_trailing_ws=True)
    body = body_raw.rstrip()
    if not body:
        return None
    if _is_unclosed_brace_fragment(body_raw):
        # Unclosed truncated JSON `AGY_ERROR: {...`: ignore non-error log/response fragments;
        # extract complete depth-1 diagnostic fields and preserve diagnostic `print_timeout` only.
        if _is_truncated_non_error_json_log(body_raw) or _is_truncated_response_json(
            body_raw
        ):
            return None
        meta_frag, _diag_frag = _extract_truncated_json_error_diag(
            body_raw, from_agy_error=True
        )
        if _truncated_diag_has_signal(body_raw, "print_timeout"):
            pt_meta = {"reason": "print_timeout", "retryable": False}
            if meta_frag is None:
                return pt_meta
            if not _is_print_timeout_meta(meta_frag):
                return _merge_err_meta(meta_frag, pt_meta, same_object=True)
        return meta_frag
    cleaned = _strip_non_error_log_text(body, strip_response_keys=True)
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
        else:
            body_raw = _agy_error_body(raw, preserve_trailing_ws=True)
            if (
                _is_plain_warning_agy_error(raw)
                or _is_non_error_log_string(body_raw.rstrip())
                or _is_truncated_non_error_json_log(body_raw)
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
        body_raw = _agy_error_body(raw, preserve_trailing_ws=True)
        body = body_raw.rstrip()
        if not body:
            continue
        if parsed_dict is not None:
            if not _is_non_error_log_only_err_meta(parsed_dict):
                return True
            continue
        if _is_plain_warning_agy_error(raw) or _is_non_error_log_string(body):
            continue
        if _is_unclosed_brace_fragment(body_raw):
            if _is_truncated_non_error_json_log(body_raw) or _is_truncated_response_json(
                body_raw
            ):
                continue
            if (
                empty_output
                or _truncated_diag_has_signal(body_raw, "print_timeout")
                or _truncated_diag_has_signal(body_raw, "deadline_exceeded")
            ):
                return True
            t_meta, t_diag = _extract_truncated_json_error_diag(
                body_raw, from_agy_error=True
            )
            if t_meta is not None or t_diag:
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
        san, saw_benign, _mod = _sanitize_diag_tree(fallback, strip_response_keys=True)
        if isinstance(san, dict) and not _is_non_error_log_only_err_meta(san):
            return san
        if saw_benign:
            return None
        return {
            k: v for k, v in obj.items() if k not in ("response", "structured_output")
        }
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
    for nested_key in ("error", "detail", "details"):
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
    """Return True iff *target* carries a non-OK structured `code`/`error_code` or `reason`."""
    for ck in ("code", "error_code"):
        code = target.get(ck)
        if _is_finite_number(code):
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
    if val is None or val is False:
        return False
    if val is True:
        return True
    if depth > _MAX_DIAG_DEPTH:
        return bool(val.strip()) if isinstance(val, str) else bool(val)
    if isinstance(val, list):
        return any(
            _has_structured_err_detail(item, depth=depth + 1) for item in val
        )
    if isinstance(val, dict):
        if _is_non_error_log_only_err_meta(val, depth=depth):
            return False
        ev_v = val.get("event")
        if isinstance(ev_v, str) and ev_v.strip().lower() not in ("", "error", "result"):
            return False
        status_up = str(val.get("status") or "").strip().upper()
        if status_up in _NON_ERROR_RESULT_STATUSES:
            return False
        if status_up in _ERROR_RESULT_STATUSES:
            return True
        if isinstance(val.get("retryable"), bool) or _has_structured_err_code_or_reason(val):
            return True
        raw_err = val.get("error")
        if _has_actionable_error_field(raw_err, depth=depth + 1):
            return True
        if "detail" in val and _has_structured_err_detail(val.get("detail"), depth=depth + 1):
            return True
        if "details" in val and _has_structured_err_detail(val.get("details"), depth=depth + 1):
            return True
        for mk in ("message", "msg", "short_error"):
            msg = val.get(mk)
            if isinstance(msg, (dict, list)):
                if not _is_empty_diag_container(
                    msg, depth=depth + 1
                ) and _has_structured_err_detail(msg, depth=depth + 1):
                    return True
            elif (
                isinstance(msg, str)
                and msg.strip()
                and not _is_non_error_log_string(msg, depth=depth + 1)
            ):
                synth = _normalize_err_meta(msg, depth=depth + 1)
                if isinstance(synth, dict) and (
                    isinstance(synth.get("retryable"), bool)
                    or _is_transient_err_identity(synth)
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
            probe = _strip_non_error_log_text(s, depth=depth, strip_response_keys=True)
            if not probe:
                return False
        if "{" in probe:
            for _es, _ee, parsed in _scan_embedded_json_dicts(probe):
                if _is_non_error_log_only_err_meta(parsed, depth=depth + 1):
                    continue
                if _has_structured_err_detail(parsed, depth=depth + 1):
                    return True
            probe = _strip_non_error_log_text(
                probe, depth=depth, strip_response_keys=True
            )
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
            or _has_structured_err_detail(target.get("details"))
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
    has_err = _has_actionable_error_field(target.get("error"))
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
            sv = _sanitize_diag_value(v, strip_response_keys=True)
            if sv is None or (isinstance(sv, str) and not sv.strip()):
                continue
            diag_obj[k] = sv
            continue
        if k in ("message", "msg", "short_error"):
            if isinstance(v, str):
                cleaned_m = _strip_non_error_log_text(v, strip_response_keys=True)
                if cleaned_m:
                    diag_obj[k] = cleaned_m
                continue
            if isinstance(v, (dict, list)):
                if _is_empty_diag_container(v):
                    continue
                sv = _sanitize_diag_value(v, strip_response_keys=True)
                if sv is not None and (not isinstance(sv, str) or sv.strip()):
                    diag_obj[k] = sv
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


_SANITIZE_TRUNC_INTERESTING_KEYS: frozenset[str] = frozenset(
    {
        "level",
        "severity",
        "response",
        "structured_output",
        "status",
        "event",
        "type",
        "code",
        "error_code",
        "code_kind",
        "reason",
        "retryable",
        "error",
        "detail",
        "details",
        "message",
        "msg",
        "short_error",
        "finish_reason",
        "finished_reason",
    }
)


def _sanitize_truncated_json_array_fragment(
    arr_body: str, *, depth: int = 0
) -> tuple[list[Any], bool]:
    """Sanitize complete and trailing truncated elements of an unclosed `[...` JSON array."""
    if depth > _MAX_DIAG_DEPTH or not arr_body:
        return [], False
    s = arr_body.lstrip()
    if not s.startswith("["):
        return [], False
    decoder = json.JSONDecoder()
    items: list[Any] = []
    modified = False
    i = 1
    n = len(s)
    while i < n:
        while i < n and s[i] in " \t\r\n,":
            i += 1
        if i >= n or s[i] == "]":
            break
        try:
            elem, next_i = decoder.raw_decode(s, i)
        except (json.JSONDecodeError, ValueError, RecursionError):
            rem = s[i:].lstrip()
            if rem.startswith("{"):
                sub_s = _sanitize_truncated_json_fragment(
                    rem, from_agy_error=False, depth=depth + 1
                )
                if sub_s == "":
                    modified = True
                elif sub_s is not None:
                    with contextlib.suppress(
                        json.JSONDecodeError, ValueError, RecursionError
                    ):
                        items.append(json.loads(sub_s))
                    modified = True
            elif rem.startswith("["):
                sub_items, sub_mod = _sanitize_truncated_json_array_fragment(
                    rem, depth=depth + 1
                )
                if sub_mod:
                    modified = True
                if sub_items:
                    items.append(sub_items)
            elif rem.startswith('"'):
                cleaned_s = _sanitize_truncated_diag_str_tail(rem, depth=depth + 1)
                if cleaned_s:
                    items.append(cleaned_s)
            break
        san_e, saw_b_e, mod_e = _sanitize_diag_tree(
            elem, depth=depth + 1, strip_response_keys=True
        )
        if mod_e or saw_b_e:
            modified = True
        if san_e is not None and (not isinstance(san_e, (dict, list)) or san_e):
            items.append(san_e)
        elif isinstance(elem, (dict, list)) and elem:
            modified = True
        i = next_i
    return items, modified


def _sanitize_truncated_json_fragment(
    body: str, *, from_agy_error: bool = False, depth: int = 0
) -> str | None:
    """Sanitize an unclosed `{...` JSON fragment without leaking `response`/`structured_output` or benign logs.

    Returns `""` to drop completely, a JSON replacement string to rewrite, or `None` to keep raw.
    """
    if depth > _MAX_DIAG_DEPTH:
        return ""
    rf, t_key, t_tail = _parse_truncated_json_root_fields_with_tail(body)
    if not rf:
        return None
    if (
        not _SANITIZE_TRUNC_INTERESTING_KEYS.intersection(rf)
        and not any(isinstance(v, (dict, list)) for v in rf.values())
        and not (t_tail and t_tail.lstrip().startswith(("{", "[")))
    ):
        return None
    if _is_truncated_non_error_json_log(body) or _is_truncated_response_json(body):
        return ""
    _t_meta, t_diag = _extract_truncated_json_error_diag(
        body, depth=depth, from_agy_error=from_agy_error
    )
    if t_diag:
        return t_diag
    st_up = (
        rf.get("status").strip().upper() if isinstance(rf.get("status"), str) else ""
    )
    ev_v = rf.get("event")
    is_non_err_ev = (
        isinstance(ev_v, str)
        and ev_v.strip().lower() not in ("", "error", "result")
    )
    lvl_val = rf.get("level")
    sev_val = rf.get("severity")
    lvl = lvl_val.strip().lower() if isinstance(lvl_val, str) else ""
    sev = sev_val.strip().lower() if isinstance(sev_val, str) else ""
    is_benign_lvl = (
        bool(lvl or sev)
        and (not lvl or lvl in _NON_ERROR_LOG_LEVELS)
        and (not sev or sev in _NON_ERROR_LOG_LEVELS)
        and (lvl_val is None or isinstance(lvl_val, str))
        and (sev_val is None or isinstance(sev_val, str))
    )
    if not _has_non_benign_finish_reason(rf):
        if st_up in ("WARNING", "WARN") or is_non_err_ev or is_benign_lvl:
            return ""
        if st_up in _NON_ERROR_RESULT_STATUSES and not (
            _truncated_diag_has_signal(body, "print_timeout", depth=depth + 1)
            or _truncated_diag_has_signal(body, "deadline_exceeded", depth=depth + 1)
        ):
            return ""

    has_root_resp = "response" in rf or "structured_output" in rf
    complete_rf = {
        k: v
        for k, v in rf.items()
        if v is not _TRUNCATED_UNPARSED and k not in ("response", "structured_output")
    }
    san_rf: Any = None
    mod_rf = False
    if complete_rf:
        san_rf, _saw_b_rf, mod_rf = _sanitize_diag_tree(
            complete_rf, depth=depth + 1, strip_response_keys=True
        )

    tail_mod = False
    tail_san_val: Any = None
    if t_key and t_tail and t_key not in ("response", "structured_output"):
        tail_l = t_tail.lstrip()
        if t_key in ("error", "detail", "details", "message", "msg", "short_error"):
            if tail_l.startswith('"'):
                cleaned_t = _sanitize_truncated_diag_str_tail(tail_l, depth=depth + 1)
                if cleaned_t:
                    if t_key in ("message", "msg", "short_error") and has_root_resp:
                        if (
                            _synthesize_text_err_meta(cleaned_t) is not None
                            or _is_transient_err_text(cleaned_t)
                            or _text_has_actionable_print_timeout(
                                cleaned_t, depth=depth + 1, allow_unanchored_pt=True
                            )
                            or _text_has_actionable_deadline_exceeded(
                                cleaned_t, depth=depth + 1
                            )
                        ):
                            tail_san_val = cleaned_t
                    else:
                        tail_san_val = cleaned_t
            elif tail_l.startswith("{"):
                sub_s = _sanitize_truncated_json_fragment(
                    tail_l, from_agy_error=from_agy_error, depth=depth + 1
                )
                if sub_s:
                    with contextlib.suppress(
                        json.JSONDecodeError, ValueError, RecursionError
                    ):
                        tail_san_val = json.loads(sub_s)
                    tail_mod = True
                elif sub_s == "":
                    tail_mod = True
            elif tail_l.startswith("["):
                sub_items = _extract_truncated_array_error_items(
                    tail_l,
                    depth=depth + 1,
                    parent_key=t_key,
                    benign_status=st_up in _NON_ERROR_RESULT_STATUSES,
                )
                if sub_items:
                    tail_san_val = sub_items
                tail_mod = True
        elif tail_l.startswith("{"):
            sub_s = _sanitize_truncated_json_fragment(
                tail_l, from_agy_error=False, depth=depth + 1
            )
            if sub_s == "":
                tail_mod = True
            elif sub_s is not None:
                with contextlib.suppress(
                    json.JSONDecodeError, ValueError, RecursionError
                ):
                    tail_san_val = json.loads(sub_s)
                tail_mod = True
        elif tail_l.startswith("["):
            sub_arr, sub_arr_mod = _sanitize_truncated_json_array_fragment(
                tail_l, depth=depth + 1
            )
            if sub_arr_mod:
                tail_mod = True
                if sub_arr:
                    tail_san_val = sub_arr

    if has_root_resp:
        preserved: dict[str, Any] = {}
        if isinstance(san_rf, dict):
            for mk in ("message", "msg", "short_error"):
                mv = san_rf.get(mk)
                if (
                    isinstance(mv, str)
                    and mv.strip()
                    and (
                        _synthesize_text_err_meta(mv) is not None
                        or _is_transient_err_text(mv)
                        or _text_has_actionable_print_timeout(
                            mv, depth=depth + 1, allow_unanchored_pt=True
                        )
                        or _text_has_actionable_deadline_exceeded(mv, depth=depth + 1)
                    )
                ):
                    preserved[mk] = mv
        if (
            t_key in ("error", "detail", "details", "message", "msg", "short_error")
            and tail_san_val is not None
        ):
            preserved[t_key] = tail_san_val
        if preserved:
            return json.dumps(preserved, sort_keys=True)
        return ""

    if mod_rf or tail_mod:
        rebuilt: dict[str, Any] = dict(san_rf) if isinstance(san_rf, dict) else {}
        if t_key and tail_san_val is not None:
            rebuilt[t_key] = tail_san_val
        if rebuilt:
            return json.dumps(rebuilt, sort_keys=True)
        return ""

    return None


def _sanitize_agy_error_raw(
    raw: str, parsed_dict: dict[str, Any] | None
) -> str:
    """Strip nested non-error logs from a kept `AGY_ERROR:` diagnostic block."""
    if isinstance(parsed_dict, dict):
        san, saw_benign, modified = _sanitize_diag_tree(
            parsed_dict, strip_response_keys=True
        )
        if san is None:
            if saw_benign:
                return ""
            if modified:
                return "AGY_ERROR: {}"
            return raw.strip()
        if modified and san != parsed_dict:
            return f"AGY_ERROR: {json.dumps(san, sort_keys=True)}"
        return raw.strip()
    if _is_plain_warning_agy_error(raw):
        return ""
    body_raw = _agy_error_body(raw, preserve_trailing_ws=True)
    body = body_raw.rstrip()
    if not body:
        return raw.strip()
    if _is_truncated_non_error_json_log(body_raw):
        return ""
    if _can_start_json_container(body_raw, 0) and _is_unclosed_brace_fragment(body_raw):
        san_frag = _sanitize_truncated_json_fragment(body_raw, from_agy_error=True)
        if san_frag == "":
            return ""
        if san_frag is not None:
            return f"AGY_ERROR: {san_frag}"
        return raw.strip()
    cleaned, saw_benign, modified = _strip_non_error_log_text_with_flags(
        body, strip_response_keys=True
    )
    if not cleaned:
        if saw_benign:
            return ""
        if modified:
            return "AGY_ERROR: {}"
        return raw.strip()
    if modified and cleaned != body:
        if _AGY_ERROR_PREFIX_RE.match(cleaned):
            return cleaned
        return f"AGY_ERROR: {cleaned}"
    return raw.strip()


def _sanitize_error_event_raw(raw: str, obj: dict[str, Any]) -> str:
    """Strip nested non-error logs from a kept `event`/`type == 'error'` JSON dict."""
    san, saw_benign, modified = _sanitize_diag_tree(obj, strip_response_keys=True)
    if san is None:
        if saw_benign:
            return ""
        if modified:
            return "{}"
        return raw
    if modified and san != obj:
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
    has_agy_err = "AGY_ERROR" in text
    has_bracket = "[" in text
    err_m = pattern.search(text, 0) if has_agy_err else None
    brace_pos = text.find("{", 0)
    if brace_pos == -1:
        brace_pos = n
    last_clean_end = -1
    dirty_clean_end = -2
    bracket_guard = _LinearContainerGuard()
    dirty_brace_guard = _LinearContainerGuard()
    dirty_brace_scan_end = -1
    cur_line_start = 0
    first_nl_0 = text.find("\n", 0)
    cur_line_end = n if first_nl_0 == -1 else first_nl_0
    cur_line_last_rbrace = text.rfind("}", 0, cur_line_end)
    dirty_trunc_line = -1
    while pos < n:
        if err_m is not None and err_m.start() < pos:
            err_m = pattern.search(text, pos)
        err_pos = err_m.start() if err_m is not None else n
        if brace_pos < pos:
            brace_pos = text.find("{", pos)
            if brace_pos == -1:
                brace_pos = n
        next_limit = brace_pos if brace_pos < err_pos else err_pos
        if next_limit == n:
            break
        if has_bracket and pos < next_limit:
            bracket_pos = text.find("[", pos, next_limit)
            if bracket_pos != -1:
                closed_b = _bracket_closes_before(text, bracket_pos, next_limit)
                if closed_b != -1:
                    pos = closed_b
                    continue
                if _can_start_json_container(text, bracket_pos):
                    allow_br, mapped_br_end = bracket_guard.allow_decode(
                        text, bracket_pos
                    )
                    if not allow_br:
                        pos = bracket_pos + 1
                        continue
                    if bracket_pos > cur_line_end:
                        cur_line_start = (
                            text.rfind("\n", cur_line_end, bracket_pos) + 1
                        )
                        nl_br = text.find("\n", bracket_pos)
                        cur_line_end = n if nl_br == -1 else nl_br
                        cur_line_last_rbrace = text.rfind(
                            "}", cur_line_start, cur_line_end
                        )
                    arr_obj, arr_end, arr_err_fa = _raw_decode_linear(
                        decoder,
                        text,
                        bracket_pos,
                        mapped_br_end if mapped_br_end != -1 else cur_line_end,
                        has_line_close=(
                            mapped_br_end != -1 and mapped_br_end - bracket_pos <= 4096
                        ),
                    )
                    if arr_err_fa is not None:
                        bracket_guard.record_failure(
                            n,
                            bracket_pos,
                            arr_err_fa,
                            used_map=(mapped_br_end != -1),
                            mapped_end=mapped_br_end,
                        )
                        pos = bracket_pos + 1
                        continue
                    if isinstance(arr_obj, list):
                        pos = arr_end
                        continue
                pos = bracket_pos + 1
                continue
        if brace_pos < err_pos:
            if not _can_start_json_container(text, brace_pos):
                pos = brace_pos + 1
                continue
            if brace_pos > cur_line_end:
                cur_line_start = text.rfind("\n", cur_line_end, brace_pos) + 1
                nl_b = text.find("\n", brace_pos)
                cur_line_end = n if nl_b == -1 else nl_b
                cur_line_last_rbrace = text.rfind("}", cur_line_start, cur_line_end)
            line_start = cur_line_start
            line_end_b = cur_line_end
            if dirty_trunc_line == line_start:
                clean_trunc_prefix = False
            else:
                prefix = text[line_start:brace_pos]
                clean_trunc_prefix = (
                    not prefix.strip() or _is_bracket_tag_prefix(prefix)
                )
                if not clean_trunc_prefix:
                    dirty_trunc_line = line_start
            dirty_single_close = -1
            mapped_brace_end = -1
            if not clean_trunc_prefix:
                if (
                    brace_pos < cur_line_last_rbrace
                    and brace_pos >= dirty_brace_scan_end
                ):
                    dirty_single_close = _line_brace_close_end(
                        text, brace_pos, line_end_b
                    )
                    dirty_brace_scan_end = (
                        line_end_b
                        if dirty_single_close == -1
                        else dirty_single_close
                    )
                if dirty_single_close == -1:
                    allow_db, mapped_brace_end = dirty_brace_guard.allow_decode(
                        text, brace_pos
                    )
                    if not allow_db:
                        pos = brace_pos + 1
                        continue
            eff_line_end = (
                dirty_single_close
                if dirty_single_close != -1
                else (mapped_brace_end if mapped_brace_end != -1 else line_end_b)
            )
            obj, end_pos, decode_err_pos = _raw_decode_linear(
                decoder,
                text,
                brace_pos,
                eff_line_end,
                has_line_close=(
                    (clean_trunc_prefix and brace_pos < cur_line_last_rbrace)
                    or (
                        dirty_single_close != -1
                        and dirty_single_close - brace_pos <= 4096
                    )
                    or (
                        mapped_brace_end != -1
                        and mapped_brace_end - brace_pos <= 4096
                    )
                ),
            )
            if decode_err_pos is not None:
                if not clean_trunc_prefix and dirty_single_close == -1:
                    dirty_brace_guard.record_failure(
                        n,
                        brace_pos,
                        decode_err_pos,
                        used_map=(mapped_brace_end != -1),
                        mapped_end=mapped_brace_end,
                    )
                if (
                    clean_trunc_prefix
                    and _line_brace_close_end(text, brace_pos, line_end_b) == -1
                ):
                    end_pos = _find_truncated_json_span_end(
                        text,
                        brace_pos,
                        decode_err_pos,
                        decoder,
                        stop_on_valid_col0_json=False,
                    )
                    if end_pos > line_end_b:
                        frag_cap, _frag_uncl = _scan_unclosed_frag_span(
                            text, brace_pos, first_line_end=line_end_b, max_end=end_pos
                        )
                        if frag_cap < end_pos:
                            end_pos = frag_cap
                    frag_span = text[brace_pos:end_pos]
                    had_tws = (bool(frag_span) and frag_span[-1].isspace()) or (
                        end_pos < n and text[end_pos].isspace()
                    )
                    frag = frag_span.strip() + (" " if had_tws else "")
                    san_frag = _sanitize_truncated_json_fragment(frag)
                    if san_frag == "":
                        edits.append((line_start, end_pos, ""))
                    elif san_frag is not None:
                        edits.append((brace_pos, end_pos, san_frag))
                    pos = (
                        end_pos + 1
                        if (end_pos < n and text[end_pos] == "\n")
                        else end_pos
                    )
                else:
                    pos = brace_pos + 1
                continue
            if isinstance(obj, dict):
                eff_prefix_start = (
                    last_clean_end
                    if last_clean_end > line_start and last_clean_end <= brace_pos
                    else line_start
                )
                if eff_prefix_start == line_start:
                    clean_prefix = clean_trunc_prefix
                elif dirty_clean_end == eff_prefix_start:
                    clean_prefix = False
                else:
                    prefix = text[eff_prefix_start:brace_pos]
                    clean_prefix = (
                        not prefix.strip() or _is_bracket_tag_prefix(prefix)
                    )
                    if not clean_prefix:
                        dirty_clean_end = eff_prefix_start
                is_stream_err_ev = (
                    str(obj.get("event") or obj.get("type") or "").strip().lower()
                    == "error"
                )
                is_recognized_log = _is_non_error_json_log(
                    obj
                ) or _is_warning_err_meta(obj)
                is_recognized_diag = (
                    is_stream_err_ev
                    or is_recognized_log
                    or (
                        clean_prefix
                        and any(
                            k in obj
                            for k in (
                                "status",
                                "code",
                                "error_code",
                                "code_kind",
                                "reason",
                                "retryable",
                                "error",
                                "short_error",
                                "detail",
                                "details",
                                "finished_reason",
                                "finish_reason",
                            )
                        )
                    )
                )
                if not is_recognized_diag:
                    pos = end_pos
                    continue
                san_obj, saw_benign, modified = _sanitize_diag_tree(
                    obj, strip_response_keys=True
                )
                drop_stream_conflict = False
                if is_stream_err_ev and active_meta is not None:
                    ev_meta = _extract_stream_error_event_meta(obj)
                    if ev_meta is not None and _err_meta_identities_conflict(
                        ev_meta, active_meta
                    ):
                        drop_stream_conflict = True
                if drop_stream_conflict or (san_obj is None and saw_benign):
                    drop_start = (
                        line_start
                        if (clean_prefix and eff_prefix_start == line_start)
                        else brace_pos
                    )
                    edits.append((drop_start, end_pos, ""))
                elif modified and san_obj is None:
                    edits.append((brace_pos, end_pos, "{}"))
                elif modified and san_obj is not None and san_obj != obj:
                    edits.append(
                        (brace_pos, end_pos, json.dumps(san_obj, sort_keys=True))
                    )
                if clean_prefix:
                    last_clean_end = end_pos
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
        if err_pos > cur_line_end:
            cur_line_start = text.rfind("\n", cur_line_end, err_pos) + 1
            nl_e = text.find("\n", err_pos)
            cur_line_end = n if nl_e == -1 else nl_e
            cur_line_last_rbrace = text.rfind("}", cur_line_start, cur_line_end)
        if parsed_dict is None and end_pos > cur_line_end:
            ws_b = err_m.end()
            while ws_b < end_pos and text[ws_b] in " \t":
                ws_b += 1
            if ws_b < cur_line_end and text[ws_b] == "{":
                frag_cap, _frag_uncl = _scan_unclosed_frag_span(
                    text, ws_b, first_line_end=cur_line_end, max_end=end_pos
                )
                if frag_cap < end_pos:
                    end_pos = frag_cap
                    raw_span = text[err_pos:end_pos]
                    had_tws = (bool(raw_span) and raw_span[-1].isspace()) or (
                        end_pos < n and text[end_pos].isspace()
                    )
                    raw = raw_span.strip() + (" " if had_tws else "")
                    next_pos = (
                        end_pos + 1
                        if (end_pos < n and text[end_pos] == "\n")
                        else end_pos
                    )
        line_start = cur_line_start
        if dirty_trunc_line == line_start:
            err_prefix_clean = False
        else:
            prefix = text[line_start:err_pos]
            err_prefix_clean = (
                not prefix.strip() or _is_bracket_tag_prefix(prefix)
            )
            if not err_prefix_clean:
                dirty_trunc_line = line_start
        if _is_agy_block_dropped(raw, parsed_dict, active_meta, exclude_warnings=True):
            drop_start = line_start if err_prefix_clean else err_pos
            edits.append((drop_start, end_pos, ""))
        else:
            san_raw = _sanitize_agy_error_raw(raw, parsed_dict)
            if san_raw != raw.strip():
                edits.append((err_pos, end_pos, san_raw))
        if err_prefix_clean:
            last_clean_end = end_pos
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
    acc = _ErrMetaAccumulator(base)
    if not text:
        return acc.meta
    tokens = _scan_agy_stdout(text)
    clean_prefixes = _compute_same_line_clean_prefixes(text, tokens)
    for idx, (kind, _start, _end, raw, obj) in enumerate(tokens):
        meta_cand: dict[str, Any] | None = None
        if kind == "agy_error":
            meta_cand = _synthesized_block_meta(raw, obj)
        elif kind == "json" and isinstance(obj, dict):
            prefix_clean = clean_prefixes[idx]
            is_error_event = (
                str(obj.get("event") or obj.get("type") or "").strip().lower() == "error"
            )
            if include_stream_error_events and prefix_clean and is_error_event:
                meta_cand = _extract_stream_error_event_meta(obj)
            elif not is_error_event and include_error_payloads and prefix_clean:
                meta_cand, _diag, diag_obj = _extract_error_result_payload_diag(obj)
                meta_cand = _select_payload_err_meta(acc.meta, meta_cand, diag_obj)
        elif kind == "truncated_json" and (
            include_error_payloads
            or (include_stream_error_events and _is_truncated_stream_error_event(raw))
        ):
            meta_cand, _t_diag = _extract_truncated_json_error_diag(raw)
        if isinstance(meta_cand, dict) and not _is_warning_only_err_meta(meta_cand):
            acc.merge(meta_cand, overlay_verified=True)
    return acc.meta


def _find_last_error_result_payload_in_tokens(
    text: str,
    tokens: list[tuple[str, int, int, str, dict[str, Any] | None]],
    *,
    prefer_stream_result: bool = False,
    clean_prefixes: list[bool] | None = None,
) -> tuple[int, int, int, dict[str, Any], dict[str, Any]] | None:
    """Locate `(tok_idx, start, end, err_meta, diag_obj)` for the last active error result JSON token."""
    prefixes = (
        clean_prefixes
        if clean_prefixes is not None
        else _compute_same_line_clean_prefixes(text, tokens)
    )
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
            if is_error_event or not prefixes[idx]:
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
    clean_prefixes = _compute_same_line_clean_prefixes(text, tokens)
    kept: list[str] = []
    for idx, (kind, _start, _end, raw, obj) in enumerate(tokens):
        if kind == "agy_error":
            if not _is_agy_block_dropped(raw, obj, active_meta, exclude_warnings=True):
                san_raw = _sanitize_agy_error_raw(raw, obj)
                if san_raw:
                    kept.append(san_raw)
        elif (
            kind == "json"
            and include_stream_error_events
            and isinstance(obj, dict)
            and clean_prefixes[idx]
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
        elif (
            kind == "truncated_json"
            and include_stream_error_events
            and _is_truncated_stream_error_event(raw)
        ):
            t_meta, t_diag = _extract_truncated_json_error_diag(raw)
            if t_diag and not (
                active_meta is not None
                and t_meta is not None
                and _err_meta_identities_conflict(t_meta, active_meta)
            ):
                kept.append(t_diag)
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

    Drops non-error JSON objects (e.g. `{"level":"info",...}`, `"step_update"`, `"assistant"`),
    skipped JSON arrays, and truncated `{...` JSON fragments in BOTH JSON and `stream-json`
    modes. Keeps non-warning/non-superseded `AGY_ERROR:` blocks, non-warning/non-superseded
    `event`/`type == "error"` JSON objects, sanitized non-log error result dicts
    (never `response` prose), and plain non-JSON lines (always in JSON mode;
    only when `stderr` is empty in `stream-json` mode).
    """
    if not stdout_clean:
        return ""
    tokens = _scan_agy_stdout(stdout_clean)
    clean_prefixes = _compute_same_line_clean_prefixes(stdout_clean, tokens)
    active_err_res_idx: int | None = None
    if only_last_error_result:
        found = _find_last_error_result_payload_in_tokens(
            stdout_clean,
            tokens,
            prefer_stream_result=stream_json,
            clean_prefixes=clean_prefixes,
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
            if not (dropped_following_err and _is_bracket_tag_prefix(gap)):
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
            and clean_prefixes[idx]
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
        elif kind == "truncated_json" and (
            active_err_res_idx is None or _is_truncated_stream_error_event(raw)
        ):
            t_meta, t_diag = _extract_truncated_json_error_diag(raw)
            if t_diag and not (
                active_meta is not None
                and t_meta is not None
                and _err_meta_identities_conflict(t_meta, active_meta)
            ):
                kept.append(t_diag)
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
    rpc_status = _extract_go_rpc_status(probe)
    if rpc_status:
        rpc_low = rpc_status.lower()
        if rpc_low in _TERMINAL_CLIENT_ERR_STATUSES:
            return CliBackendError(err_msg)
        if rpc_low in _TRANSIENT_ERR_STATUSES:
            if rpc_low not in err_msg.lower():
                return CliRetryableError(f"{err_msg} [status={rpc_status}]")
            return CliRetryableError(err_msg)
    if _is_transient_err_text(probe):
        return CliRetryableError(err_msg)
    return CliBackendError(err_msg)


def _has_actionable_signal_text(
    text: str, text_low: str, signal: str, *, allow_unanchored_pt: bool = False
) -> bool:
    """Return True iff *text* matches *signal* or its canonical native `agy`/Go phrasing."""
    if signal in text_low:
        return True
    if signal == "print_timeout":
        if allow_unanchored_pt:
            return _PRINT_TIMEOUT_PHRASE_RE.search(text_low) is not None
        return _AGY_STDERR_PRINT_TIMEOUT_RE.search(text) is not None
    if signal == "deadline_exceeded":
        return _extract_go_rpc_status(text) == "DEADLINE_EXCEEDED"
    return False


def _text_has_actionable_signal(
    text: str,
    signal: str,
    *,
    depth: int = 0,
    allow_unanchored_pt: bool = False,
    anchor_source: str | None = None,
) -> bool:
    """Return True iff *text* contains *signal* (`print_timeout`/`deadline_exceeded`) outside warnings, response, and non-diagnostic JSON."""
    if depth > _MAX_DIAG_DEPTH or not text:
        return False
    text_low = text.lower()
    if (
        not _has_actionable_signal_text(
            text, text_low, signal, allow_unanchored_pt=True
        )
        and "\\u" not in text_low
    ):
        return False
    cleaned = _strip_non_error_log_text(
        text, depth=depth + 1, strip_response_keys=True
    )
    if not cleaned:
        return False
    cleaned_low = cleaned.lower()
    if (
        not _has_actionable_signal_text(
            cleaned, cleaned_low, signal, allow_unanchored_pt=True
        )
        and "\\u" not in cleaned_low
    ):
        return False
    probe_body = (
        _agy_error_body(cleaned)
        if _AGY_ERROR_PREFIX_RE.match(cleaned) is not None
        else cleaned
    )
    probe_stripped = probe_body.strip()
    if probe_stripped.startswith("{"):
        p_end, p_unclosed = _scan_unclosed_frag_span(probe_stripped, 0)
        if p_unclosed and p_end == len(probe_stripped):
            return _truncated_diag_has_signal(
                probe_stripped, signal, depth=depth + 1
            )
    if "{" in cleaned and (
        _has_actionable_signal_text(
            cleaned, cleaned_low, signal, allow_unanchored_pt=True
        )
        or "\\u" in cleaned_low
    ):
        # Strip unclosed outer JSON fragments BEFORE scanning complete nested dicts so
        # `[worker=1] {"prompt":{"message":"print_timeout"}` never exposes inner dicts,
        # and stop unclosed spans at unclosed JSON strings or plain non-JSON lines.
        # Pairwise-disjoint `b_idx >= scan_high_water` + cached `cur_line_end` guarantees O(N).
        rem_parts: list[str] = []
        pos = 0
        n_c = len(cleaned)
        scan_high_water = -1
        first_nl_c = cleaned.find("\n", 0)
        cur_line_end = n_c if first_nl_c == -1 else first_nl_c
        while pos < n_c:
            b_idx = cleaned.find("{", pos)
            if b_idx == -1:
                rem_parts.append(cleaned[pos:])
                break
            if not _can_start_json_container(cleaned, b_idx) or b_idx < scan_high_water:
                rem_parts.append(cleaned[pos : b_idx + 1])
                pos = b_idx + 1
                continue
            # Fast O(1) reject before scanning span: truncated JSON object must open with `{"..."`.
            j_k = b_idx + 1
            while j_k < n_c and cleaned[j_k] in " \t\r\n":
                j_k += 1
            if j_k >= n_c or cleaned[j_k] != '"':
                rem_parts.append(cleaned[pos : b_idx + 1])
                pos = b_idx + 1
                continue
            if b_idx > cur_line_end:
                nl_c = cleaned.find("\n", b_idx)
                cur_line_end = n_c if nl_c == -1 else nl_c
            frag_end, is_unclosed = _scan_unclosed_frag_span(
                cleaned, b_idx, first_line_end=cur_line_end
            )
            if frag_end > scan_high_water:
                scan_high_water = frag_end
            if is_unclosed:
                frag = cleaned[b_idx:frag_end]
                if _parse_truncated_json_root_fields(frag):
                    if _truncated_diag_has_signal(frag, signal, depth=depth + 1):
                        return True
                    rem_parts.append(cleaned[pos:b_idx])
                    pos = frag_end
                    continue
            rem_parts.append(cleaned[pos : b_idx + 1])
            pos = b_idx + 1
        cleaned = "".join(rem_parts)
    if "{" in cleaned or "[" in cleaned:
        containers = _scan_embedded_json_containers(cleaned)
        if containers:
            rem: list[str] = []
            cur = 0
            for c_start, c_end, c_obj in containers:
                if signal == "print_timeout":
                    if _val_has_print_timeout(c_obj, depth=depth + 1):
                        return True
                elif _val_has_deadline_exceeded(c_obj, depth=depth + 1):
                    return True
                rem.append(cleaned[cur:c_start])
                cur = c_end
            rem.append(cleaned[cur:])
            cleaned = "".join(rem)
    rem_low = cleaned.lower()
    if signal == "print_timeout" and not allow_unanchored_pt:
        if signal in rem_low:
            return True
        anchor_text = text if anchor_source is None else anchor_source
        return bool(
            _AGY_STDERR_PRINT_TIMEOUT_RE.search(cleaned)
            and _AGY_STDERR_PRINT_TIMEOUT_RE.search(anchor_text)
        )
    return _has_actionable_signal_text(
        cleaned,
        rem_low,
        signal,
        allow_unanchored_pt=allow_unanchored_pt,
    )


def _text_has_actionable_print_timeout(
    text: str,
    *,
    depth: int = 0,
    allow_unanchored_pt: bool = False,
    anchor_source: str | None = None,
) -> bool:
    """Return True iff *text* contains `print_timeout` outside warnings and non-diagnostic/response JSON."""
    return _text_has_actionable_signal(
        text,
        "print_timeout",
        depth=depth,
        allow_unanchored_pt=allow_unanchored_pt,
        anchor_source=anchor_source,
    )


def _val_has_deadline_exceeded(val: Any, *, depth: int = 0) -> bool:
    """Check ONLY diagnostic fields (never `response`/`structured_output`) for `deadline_exceeded`."""
    if val is None or isinstance(val, bool) or depth > _MAX_DIAG_DEPTH:
        return False
    if isinstance(val, str):
        return _text_has_actionable_deadline_exceeded(val, depth=depth + 1)
    if isinstance(val, list):
        return any(_val_has_deadline_exceeded(it, depth=depth + 1) for it in val)
    if isinstance(val, dict):
        if not _has_non_benign_finish_reason(val) and (
            _is_non_error_json_log(val) or _is_warning_err_meta(val)
        ):
            return False
        for k in _PRINT_TIMEOUT_DIAG_KEYS:
            if k in val and _val_has_deadline_exceeded(val[k], depth=depth + 1):
                return True
        return False
    return False


def _text_has_actionable_deadline_exceeded(text: str, *, depth: int = 0) -> bool:
    """Return True iff *text* contains `deadline_exceeded` outside warnings and non-diagnostic/response JSON."""
    return _text_has_actionable_signal(text, "deadline_exceeded", depth=depth)


def _has_print_timeout_signal(
    *,
    finished_reason: str = "",
    agy_err_reason: str = "",
    raw_error: Any = None,
    agy_err_meta: Any = None,
    extra_err_meta: Any = None,
    stderr: str = "",
    raw_stderr: str | None = None,
    stdout: str = "",
    raw_stdout: str | None = None,
) -> bool:
    """Detect non-retryable `print_timeout` from structured/error fields only (never response prose)."""
    if finished_reason == "print_timeout" or agy_err_reason == "print_timeout":
        return True
    if raw_error and _val_has_print_timeout(raw_error, allow_unanchored_pt=True):
        return True
    for err_obj in (agy_err_meta, extra_err_meta):
        if err_obj and _val_has_print_timeout(err_obj):
            return True
    if _text_has_actionable_print_timeout(stderr, anchor_source=raw_stderr):
        return True
    return _text_has_actionable_print_timeout(stdout, anchor_source=raw_stdout)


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
    include_stream_error_events: bool = False,
    base: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Parse structured non-warning JSON metadata (and plain-text `print_timeout`) from `AGY_ERROR:` blocks."""
    acc = _ErrMetaAccumulator(base)
    if not text:
        return acc.meta
    if include_stream_error_events and not anchored and not stream_outside_json:
        tokens = _scan_agy_tokens(
            text, stop_on_valid_col0_json=False, allow_generic_error_status=True
        )
        clean_prefixes = _compute_same_line_clean_prefixes(text, tokens)
        for idx, (kind, _start, _end, raw, obj) in enumerate(tokens):
            meta_cand: dict[str, Any] | None = None
            if kind == "agy_error":
                meta_cand = _synthesized_block_meta(raw, obj)
            elif (
                kind == "json"
                and isinstance(obj, dict)
                and clean_prefixes[idx]
            ):
                is_error_event = (
                    str(obj.get("event") or obj.get("type") or "").strip().lower()
                    == "error"
                )
                if is_error_event:
                    meta_cand = _extract_stream_error_event_meta(obj)
                elif (
                    not _is_non_error_json_log(obj)
                    and not _is_warning_only_err_meta(obj)
                    and ("event" not in obj or obj.get("event") == "result")
                    and str(obj.get("status") or "").strip().upper()
                    not in _NON_ERROR_RESULT_STATUSES
                ):
                    meta_cand, _diag, _diag_obj = _extract_error_result_payload_diag(
                        obj
                    )
                    if meta_cand is None and (
                        _diag_obj_has_structured_err(obj)
                        or _has_structured_err_detail(obj)
                    ):
                        san_obj = _sanitize_diag_value(
                            obj, strip_response_keys=True
                        )
                        if isinstance(san_obj, dict):
                            meta_cand = _normalize_err_meta(san_obj)
            elif kind == "truncated_json":
                meta_cand, _t_diag = _extract_truncated_json_error_diag(raw)
            if isinstance(meta_cand, dict) and not _is_warning_only_err_meta(meta_cand):
                acc.merge(meta_cand, overlay_verified=True)
        return acc.meta
    blocks = (
        _extract_stream_outside_agy_error_blocks(text)
        if stream_outside_json
        else _scan_agy_error_blocks(text, anchored=anchored)
    )
    for _start, _end, raw, obj in blocks:
        meta_cand = _synthesized_block_meta(raw, obj)
        if isinstance(meta_cand, dict) and not _is_warning_only_err_meta(meta_cand):
            acc.merge(meta_cand, overlay_verified=True)
    return acc.meta


def _has_actionable_stream_error_event(text: str) -> bool:
    """Return True iff *text* contains a clean-prefixed actionable `event`/`type == 'error'` JSON object (or truncated stream error)."""
    if not text or "{" not in text:
        return False
    tokens = _scan_agy_stdout(text)
    clean_prefixes = _compute_same_line_clean_prefixes(text, tokens)
    for idx, (kind, _start, _end, raw, obj) in enumerate(tokens):
        if kind == "truncated_json" and _is_truncated_stream_error_event(raw):
            t_meta, t_diag = _extract_truncated_json_error_diag(raw)
            if t_meta is not None or t_diag:
                return True
            continue
        if kind != "json" or not isinstance(obj, dict):
            continue
        if (
            str(obj.get("event") or obj.get("type") or "").strip().lower() == "error"
            and clean_prefixes[idx]
            and _extract_stream_error_event_meta(obj) is not None
        ):
            return True
    return False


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
                    raw_stderr,
                    anchored=False,
                    include_stream_error_events=True,
                    base=agy_err_meta,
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
                    raw_stderr,
                    anchored=False,
                    include_stream_error_events=True,
                    base=stdout_err_meta,
                )
            agy_err_reason = str((agy_err_meta or {}).get("reason") or "").strip().lower()
            stderr_diag = _filter_active_agy_errors(
                raw_stderr, agy_err_meta, anchored=False
            ).strip()
            stdout_diag = _extract_diagnostic_stdout(
                raw_stdout,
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
            is_print_timeout = bool(
                _AGY_STDERR_PRINT_TIMEOUT_RE.search(raw_stderr)
                and _AGY_STDERR_PRINT_TIMEOUT_RE.search(stderr_diag)
            ) or _has_print_timeout_signal(
                agy_err_reason=agy_err_reason,
                raw_error=agy_err_meta,
                agy_err_meta=agy_err_meta,
                stderr=stderr_diag,
                raw_stderr=raw_stderr,
                stdout=stdout_diag,
                raw_stdout=raw_stdout,
            )
            classify_text = (
                "\n".join(part for part in (stderr_diag, stdout_diag) if part)
                or err_msg
            )
            raise _classify_with_meta(
                err_msg,
                agy_err_meta,
                is_print_timeout=is_print_timeout,
                classify_text=classify_text,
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
        if raw_error is not None and not isinstance(raw_error, bool):
            raw_error_sanitized, raw_error_saw_benign, _ = _sanitize_diag_tree(
                raw_error, strip_response_keys=True
            )
        else:
            raw_error_sanitized, raw_error_saw_benign = raw_error, False
        raw_error_is_warning = bool(
            raw_error_sanitized is None and raw_error_saw_benign
        )
        has_payload_error = (
            True
            if raw_error is True
            else (
                False
                if (raw_error is None or raw_error is False or raw_error_is_warning)
                else (
                    bool(raw_error_sanitized.strip())
                    if isinstance(raw_error_sanitized, str)
                    else bool(raw_error_sanitized)
                )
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

        # Pre-check exit-0 failure triggers: ignore recovered `stream-json` `event == "error"`
        # emitted BEFORE the result (`before_text`), but catch terminal `event == "error"`
        # emitted AFTER the result (`after_text`).
        # Fold sequentially: before_text -> stderr -> payload error envelope -> after_text.
        agy_err_meta = _extract_stdout_error_meta(
            before_text, include_stream_error_events=False
        )
        agy_err_meta = _extract_agy_error_meta(
            raw_stderr,
            anchored=False,
            include_stream_error_events=is_error_payload,
            base=agy_err_meta,
        )
        effective_payload_err_meta = _select_payload_err_meta(
            agy_err_meta, payload_err_meta, payload_diag_obj
        )
        agy_err_meta = _merge_err_meta(agy_err_meta, effective_payload_err_meta)
        agy_err_meta = _extract_stdout_error_meta(
            after_text, include_stream_error_events=True, base=agy_err_meta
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
            raw_stderr, agy_err_meta, anchored=False
        ).strip()
        agy_err_status = str((agy_err_meta or {}).get("status") or "").strip().upper()
        agy_err_reason = str((agy_err_meta or {}).get("reason") or "").strip().lower()
        empty_output = not response_text and structured is None
        stderr_deadline = (
            _text_has_actionable_deadline_exceeded(stderr_diag) and empty_output
        )
        stderr_print_timeout = bool(
            _AGY_STDERR_PRINT_TIMEOUT_RE.search(raw_stderr)
            and _AGY_STDERR_PRINT_TIMEOUT_RE.search(stderr_diag)
        )
        agy_err_timeout = (
            agy_err_status == "DEADLINE_EXCEEDED"
            or agy_err_reason == "print_timeout"
            or _text_has_actionable_deadline_exceeded(stdout_agy_err_text)
            or _text_has_actionable_deadline_exceeded(stderr_agy_err_text)
            or _has_print_timeout_signal(
                extra_err_meta=[stdout_agy_err_text, stderr_agy_err_text]
            )
        )
        actionable_agy_err = _has_actionable_agy_error(
            [*stdout_agy_blocks, *stderr_agy_blocks], empty_output=empty_output
        ) or _has_actionable_stream_error_event(after_text)
        if (
            returncode != 0
            or status_bad
            or is_timeout_reason
            or has_payload_error
            or has_structured_error
            or stderr_deadline
            or stderr_print_timeout
            or agy_err_timeout
            or actionable_agy_err
        ):
            # On failure paths, also fold `event`/`type == "error"` metadata
            # and diagnostic lines sequentially in chronological order (both JSON and stream-json modes),
            # while ignoring already-recovered `before_text` stream error events when an exit-0
            # `SUCCESS` payload only failed due to a post-result/stderr error.
            include_before_stream_errors = bool(returncode != 0 or is_error_payload)
            agy_err_meta = _extract_stdout_error_meta(
                before_text, include_stream_error_events=include_before_stream_errors
            )
            agy_err_meta = _extract_agy_error_meta(
                raw_stderr,
                anchored=False,
                include_stream_error_events=True,
                base=agy_err_meta,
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
                        include_stream_error_events=include_before_stream_errors,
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
                raw_stderr, agy_err_meta, anchored=False
            ).strip()
            agy_err_status = (
                str((agy_err_meta or {}).get("status") or "").strip().upper()
            )
            agy_err_reason = (
                str((agy_err_meta or {}).get("reason") or "").strip().lower()
            )
            stderr_deadline = (
                _text_has_actionable_deadline_exceeded(stderr_diag) and empty_output
            )
            stderr_print_timeout = bool(
                _AGY_STDERR_PRINT_TIMEOUT_RE.search(raw_stderr)
                and _AGY_STDERR_PRINT_TIMEOUT_RE.search(stderr_diag)
            )
            agy_err_timeout = (
                agy_err_status == "DEADLINE_EXCEEDED"
                or agy_err_reason == "print_timeout"
                or _text_has_actionable_deadline_exceeded(stdout_agy_err_text)
                or _text_has_actionable_deadline_exceeded(stderr_agy_err_text)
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
            is_print_timeout = stderr_print_timeout or _has_print_timeout_signal(
                finished_reason=finished_reason,
                agy_err_reason=agy_err_reason,
                raw_error=None if raw_error_is_warning else raw_error_sanitized,
                agy_err_meta=agy_err_meta,
                extra_err_meta=[stdout_agy_err_text, stderr_agy_err_text],
                stderr=stderr_diag,
                raw_stderr=raw_stderr,
            )
            if (
                is_timeout_reason
                or stderr_deadline
                or stderr_print_timeout
                or agy_err_timeout
            ):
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
                reason_tag = (
                    finished_reason
                    or agy_err_reason
                    or ("print_timeout" if stderr_print_timeout else "deadline_exceeded")
                )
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
        input_tokens = _coerce_nonneg_int(usage.get("input_tokens"), default=0)
        output_tokens = _coerce_nonneg_int(usage.get("output_tokens"), default=0)
        cache_read = _coerce_nonneg_int(usage.get("cache_read_tokens"), default=0)
        num_turns = max(1, _coerce_nonneg_int(payload.get("num_turns"), default=1))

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
        if not _is_finite_number(val):
            return
        out["minimum"] = max(out["minimum"], val) if "minimum" in out else val

    def _tighten_max(val: int | float) -> None:
        if not _is_finite_number(val):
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
                finite_vals = [x for x in non_null if _is_finite_number(x)]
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
