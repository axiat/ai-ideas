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

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
import base64
import bisect
import contextlib
try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]
import json
import logging
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import tarfile
import threading
import time
import urllib.parse
import uuid
import weakref
from pathlib import Path
from typing import Any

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
_SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_FORBIDDEN_SESSION_NAMES = frozenset({".", "..", "?", "colab"})
_UNSET_STATE: object = object()
_UPLOAD_CHUNK_BYTES = 12 * 1024 * 1024  # 12 MiB raw (~16 MiB base64 JSON per HTTP PUT)
_UPLOAD_RETRY_BACKOFF_SEC: tuple[float, ...] = (1.0, 2.0)
_ATTACH_PROBE_RETRY_BACKOFF_SEC: tuple[float, ...] = (0.5,)
_CAPACITY_ERR_TOKENS = (
    "allocation refused",
    "toomanyassignments",
    "precondition failed",
    "rejected accelerator",
    "http 412",
    "http 400",
    "http 502",
    "http 503",
    "http 504",
    "bad request",
    "unavailable",
    "quota",
    "entitlement",
    "capacity",
    "timed out",
    "timeout",
)
_CAPACITY_STATUS_RE = re.compile(r"(?<![\w.,-])(?:400|412|502|503|504)(?![\w-])")
_HIGH_MEM_RETRY_ERR_TOKENS = (
    "http 400",
    "bad request",
    "rejected accelerator",
    "http 502",
    "http 503",
    "http 504",
    "omit --high-mem",
    "timed out",
    "timeout",
)
_HIGH_MEM_RETRY_STATUS_RE = re.compile(r"(?<![\w.,-])(?:400|502|503|504)(?![\w-])")
_AUTH_PROMPT_TOKENS = (
    "to authorize colab-cli",
    "enter the authorization code",
    "no valid default credentials",
    "eoferror",
)
_TRANSIENT_UPLOAD_TOKENS = (
    "http 502",
    "http 503",
    "http 504",
    "http 429",
    "connection reset",
    "connection aborted",
    "connection broken",
    "broken pipe",
    "remote end closed",
    "eof occurred in violation of protocol",
    "timed out",
    "timeout",
    "temporarily unavailable",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
)
_TRANSIENT_UPLOAD_STATUS_RE = re.compile(r"(?<![\w.,-])(?:429|502|503|504)(?![\w-])")
_SESSION_LOST_UPLOAD_TOKENS = (
    "appears to be lost",
    "no active sessions",
    "401 client error",
    "404 client error",
    "404 not found",
    "session pruned",
    "session expired",
    "runtime expired",
    "token expired",
    "connection was lost",
)
_NEW_RECONCILE_TOKENS = (
    "timed out",
    "timeout",
    "http 502",
    "http 503",
    "http 504",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
)
_NEW_RECONCILE_STATUS_RE = re.compile(r"(?<![\w.,-])(?:502|503|504)(?![\w-])")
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
_COLAB_UPDATE_BANNER_TOKENS = (
    "new version of colab cli is available",
    "upgrade with:",
)
_SESSION_ALREADY_GONE_TOKENS = (
    "no active sessions",
    "appears to be lost",
)
_UNASSIGN_TRANSPORT_ERR_TOKENS: tuple[str, ...] = (
    "proxyerror",
    "proxy tunnel",
    "tunnel connection failed",
    "unable to connect to proxy",
    "connect to proxy",
    "max retries exceeded",
    "maxretryerror",
    "protocolerror",
    "connectionerror",
    "connectionreseterror",
    "connectionrefusederror",
    "connectionabortederror",
    "brokenpipeerror",
    "newconnectionerror",
    "connecterror",
    "connecttimeouterror",
    "readtimeouterror",
    "sslerror",
    "ssleoferror",
    "sslcertverificationerror",
    "sslwantreaderror",
    "sslwantwriteerror",
    "oserror",
    "urlerror",
    "remotedisconnected",
    "badstatusline",
    "incompleteread",
    "chunkedencodingerror",
    "proxyschemeunknown",
    "invalidproxyurl",
    "locationparseerror",
    "connection refused",
    "connection reset",
    "name resolution",
    "gaierror",
    "socks",
    "timed out",
    "timeout",
)
_UNASSIGN_NON_404_STATUS_CODES: frozenset[str] = frozenset(
    {"401", "403", "407", "408", "429", "500", "502", "503", "504"}
)
_NON_404_HTTP_ERR_RE = re.compile(
    r"(?:"
    r"(?<![a-z0-9_])(?:401|403|407|408|429|500|502|503|504)(?:\s*:\s*|\s+)"
    r"(?:client\s+error|server\s+error|unauthorized|forbidden|proxy\s+authentication|"
    r"request\s+timeout|too\s+many\s+requests|internal\s+server\s+error|"
    r"bad\s+gateway|service\s+unavailable|gateway\s+timeout)\b"
    r"|(?<![a-z0-9_])http(?:/\d(?:\.\d)?)?\s+(?:401|403|407|408|429|500|502|503|504)\b"
    r"|(?<![a-z0-9_:.])(?:401|403|407|408|429|500|502|503|504)\s*:"
    r")",
    re.IGNORECASE,
)
_HTTP_404_STATUS_RE = re.compile(
    r"(?:"
    r"(?<![a-z0-9_])404\s+(?:client\s+error|not\s+found)\b"
    r"|(?<![a-z0-9_])http(?:/\d(?:\.\d)?)?\s+404\b"
    r"|(?<![a-z0-9_])(?:http[\s_]*)?status(?:[\s_]*code)?(?:\s*[:=]\s*|\s+)404\b"
    r"|(?<![a-z0-9_])error\s*[:=]?\s*404\b"
    r"|/unassign/[^\s:]+:\s*404\b"
    r"|^\s*404(?:\s*[:,-]\s*|\s*$)"
    r")(?!\s*(?:ms|msec|s|sec|secs|second|seconds|min|mins|hr|hrs|hour|hours|"
    r"bytes|b|kb|mb|gb|tb|kib|mib|gib|"
    r"req|reqs|request|requests|retry|retries|attempt|attempts|"
    r"items|rows|lines|calls|tokens)\b)",
    re.IGNORECASE,
)


def validate_colab_session_name(name: str) -> str:
    """Validate a user-supplied Colab session name against path/CLI injection and reserved labels."""
    if not isinstance(name, str) or not _SESSION_NAME_RE.fullmatch(name):
        raise ValueError(
            f"Invalid Colab session name {name!r}: must match ^[A-Za-z0-9_.-]{{1,64}}$ "
            "(no slashes or whitespace)."
        )
    if name in _FORBIDDEN_SESSION_NAMES or name.lower() == "colab":
        raise ValueError(
            f"Reserved Colab session name {name!r} is forbidden (cannot be 'colab', '?', '.', or '..')."
        )
    return name


def _session_line_matches(clean_stdout: str, session_name: str) -> bool:
    pattern = rf"(?m)^\[{re.escape(session_name)}\]\s+\S+\s+\|\s+Hardware:"
    return re.search(pattern, clean_stdout) is not None


def _parse_session_entries(clean_stdout: str) -> list[tuple[str, str, str]]:
    """Parse `(name, endpoint, hardware)` tuples from `colab sessions` output."""
    entries: list[tuple[str, str, str]] = []
    for m in re.finditer(
        r"(?m)^\[([^\]]+)\]\s+(\S+)\s+\|\s+Hardware:\s*([^|\r\n]+)", clean_stdout
    ):
        entries.append((m.group(1).strip(), m.group(2).strip(), m.group(3).strip()))
    return entries


def _parse_orphan_endpoints(clean_stdout: str) -> set[str]:
    return {ep for name, ep, _hw in _parse_session_entries(clean_stdout) if name == "?"}


_PROXY_ENV_PRECEDENCE: tuple[str, ...] = (
    "https_proxy",
    "HTTPS_PROXY",
    "all_proxy",
    "ALL_PROXY",
)
_PROXY_ENV_SCRUB_KEYS: tuple[str, ...] = (
    "https_proxy",
    "HTTPS_PROXY",
    "all_proxy",
    "ALL_PROXY",
    "http_proxy",
    "HTTP_PROXY",
)


def _select_proxy_from_env(env: Mapping[str, str]) -> str:
    """Return highest-precedence non-blank HTTPS proxy URL matching requests & websocket-client."""
    for key in _PROXY_ENV_PRECEDENCE:
        val = (env.get(key) or "").strip()
        if val:
            return val
    return ""


@contextlib.contextmanager
def _defer_sigterm_exit() -> Iterator[None]:
    """Defer SIGTERM delivery until teardown completes, then propagate cleanly."""
    if (
        signal is None
        or threading is None
        or not hasattr(signal, "SIGTERM")
        or threading.current_thread() is not threading.main_thread()
    ):
        yield
        return
    try:
        prev_handler = signal.getsignal(signal.SIGTERM)
    except ValueError:
        yield
        return
    if prev_handler is signal.SIG_IGN:
        yield
        return
    pending = False

    def _defer_handler(_signum: int, _frame: Any) -> None:
        nonlocal pending
        pending = True

    try:
        signal.signal(signal.SIGTERM, _defer_handler)
    except ValueError:
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, prev_handler)
        if pending:
            if callable(prev_handler):
                prev_handler(signal.SIGTERM, None)
            else:
                raise SystemExit(143)


_PROXY_URI_SCHEMES: frozenset[str] = frozenset(
    {"http", "https", "socks4", "socks4a", "socks5", "socks5h"}
)
_ANY_URI_SCHEME = r"[A-Za-z][A-Za-z0-9+.-]*"
_HOST_LIKE_RE = re.compile(
    r"^(?:[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\.?|localhost\.?|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?$"
)
_HOSTPORT_RE = re.compile(
    r"^(?:[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\.?|localhost\.?|[A-Za-z0-9-]+\.?):[0-9]{1,5}$"
)
_DOTTED_HOSTPORT_RE = re.compile(
    r"^(?:[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\.?|localhost\.?):[0-9]{1,5}$"
)
_HOST_WITH_PORT_RE = re.compile(
    r"^(?:[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\.?|localhost\.?|[A-Za-z0-9-]+\.?|\[[0-9A-Fa-f:.]+\]):[0-9]{1,5}$"
)
_HOST_WITH_ANY_PORT_RE = re.compile(
    r"^(?:[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\.?|localhost\.?|[A-Za-z0-9-]+\.?|\[[0-9A-Fa-f:.]+\]):[0-9A-Za-z._:%+-]*$"
)
_SINGLE_LABEL_HOST_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.?$"
)
_IPV4_RE = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")
_METRIC_IDENT_PAT = r"(?:[A-Za-z_][A-Za-z0-9_.-]*|[0-9]+(?:\.[0-9]+)*[A-Za-z_][A-Za-z0-9_.-]*)"
_COLON_METRIC_RE = re.compile(
    rf"^{_METRIC_IDENT_PAT}:[+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$"
)
_COLON_KEY_RE = re.compile(rf"^{_METRIC_IDENT_PAT}:$")
_FLOAT_COLON_METRIC_RE = re.compile(
    rf"^{_METRIC_IDENT_PAT}:(?:[+-]?[0-9]+\.[0-9]+(?:[eE][+-]?[0-9]+)?|[+-]?[0-9]+[eE][+-]?[0-9]+|[+-][0-9]+)$"
)
_SCALAR_NUM_RE = re.compile(r"^[+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?[.,;!?)]*$")
_KV_SCALAR_METRIC_RE = re.compile(
    rf"^{_METRIC_IDENT_PAT}=[+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$"
)
_QUERY_PARAM_BEFORE_AT_RE = re.compile(r"[?&][A-Za-z_][A-Za-z0-9_.-]*=[^/?#&]*$")
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-9:;<=>?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
)
_RICH_VBAR_PAT = r"(?:│|\\{1,2}[uU]2502)"
_RICH_VBAR_RE = re.compile(_RICH_VBAR_PAT)
_RICH_BOX_NEW_LINE_BODY = (
    rf"[ \t]*{_RICH_VBAR_PAT}[ \t]*(?:(?:❱|\\{{1,2}}[uU]2771)[ \t]*)?\d+[ \t]*{_RICH_VBAR_PAT}"
)
_ESC_NL_PAT = r"(?:(?<!\\)\\r\\n|(?<!\\)\\\\r\\\\n|(?<!\\)\\n|(?<!\\)\\\\n)"
_URLLIB3_RICH_SEP = (
    rf"{_RICH_VBAR_PAT}(?:[ \t]*+{_RICH_VBAR_PAT})*+[ \t]*+(?:\r?\n|{_ESC_NL_PAT})"
    rf"(?!{_RICH_BOX_NEW_LINE_BODY})"
    rf"(?:[ \t]*+{_RICH_VBAR_PAT})++"
)
_URLLIB3_WS = rf"(?:\s|\\{{1,2}}[rn]|{_URLLIB3_RICH_SEP})"
_URLLIB3_QUOTED_ARG_PAT = (
    rf"(?P<q1>')(?!\[REDACTED\]')(?:(?!Failed{_URLLIB3_WS}+to{_URLLIB3_WS}+parse:).)*?'"
    rf'|(?P<q2>")(?!\[REDACTED\]")(?:(?!Failed{_URLLIB3_WS}+to{_URLLIB3_WS}+parse:).)*?"'
    rf"|(?P<q7>\\\\\\')(?!\[REDACTED\]\\\\\\')(?:(?!Failed{_URLLIB3_WS}+to{_URLLIB3_WS}+parse:).)*?\\\\\\'"
    rf"|(?P<q3>\\\\')(?!\[REDACTED\]\\\\')(?:(?!Failed{_URLLIB3_WS}+to{_URLLIB3_WS}+parse:).)*?\\\\'"
    rf"|(?P<q4>\\')(?!\[REDACTED\]\\')(?:(?!Failed{_URLLIB3_WS}+to{_URLLIB3_WS}+parse:).)*?\\'"
    rf'|(?P<q8>\\\\\\")(?!\[REDACTED\]\\\\\\")(?:(?!Failed{_URLLIB3_WS}+to{_URLLIB3_WS}+parse:).)*?\\\\\\"'
    rf'|(?P<q5>\\\\")(?!\[REDACTED\]\\\\")(?:(?!Failed{_URLLIB3_WS}+to{_URLLIB3_WS}+parse:).)*?\\\\"'
    rf'|(?P<q6>\\")(?!\[REDACTED\]\\")(?:(?!Failed{_URLLIB3_WS}+to{_URLLIB3_WS}+parse:).)*?\\"'
)
_URLLIB3_INVALID_HOST_PORT_RE = re.compile(
    rf"Failed{_URLLIB3_WS}+to{_URLLIB3_WS}+parse:{_URLLIB3_WS}*(?:"
    rf"{_URLLIB3_QUOTED_ARG_PAT}"
    rf"){_URLLIB3_WS}+is{_URLLIB3_WS}+not{_URLLIB3_WS}+a{_URLLIB3_WS}+valid{_URLLIB3_WS}+host"
    rf"(?P<or_port>{_URLLIB3_WS}+or{_URLLIB3_WS}+port)?",
    re.IGNORECASE | re.DOTALL,
)
_URLLIB3_INVALID_HOST_CHAR_RE = re.compile(
    rf"Failed{_URLLIB3_WS}+to{_URLLIB3_WS}+parse:{_URLLIB3_WS}*Host{_URLLIB3_WS}+(?:"
    rf"{_URLLIB3_QUOTED_ARG_PAT}"
    rf")(?P<tail>{_URLLIB3_WS}+contains{_URLLIB3_WS}+invalid(?:{_URLLIB3_WS}+percent-{_URLLIB3_WS}*encoded{_URLLIB3_WS}+control)?{_URLLIB3_WS}+character)",
    re.IGNORECASE | re.DOTALL,
)
_URLLIB3_INVALID_IDNA_LABEL_RE = re.compile(
    rf"Failed{_URLLIB3_WS}+to{_URLLIB3_WS}+parse:{_URLLIB3_WS}*Name{_URLLIB3_WS}+(?:"
    rf"{_URLLIB3_QUOTED_ARG_PAT}"
    rf"){_URLLIB3_WS}+is{_URLLIB3_WS}+not{_URLLIB3_WS}+a{_URLLIB3_WS}+valid{_URLLIB3_WS}+IDNA{_URLLIB3_WS}+label",
    re.IGNORECASE | re.DOTALL,
)
_URLLIB3_INVALID_LABEL_RE = re.compile(
    rf"Failed{_URLLIB3_WS}+to{_URLLIB3_WS}+parse:{_URLLIB3_WS}*(?:"
    rf"{_URLLIB3_QUOTED_ARG_PAT}"
    rf"){_URLLIB3_WS}*,{_URLLIB3_WS}*label{_URLLIB3_WS}+empty{_URLLIB3_WS}+or{_URLLIB3_WS}+too{_URLLIB3_WS}+long",
    re.IGNORECASE | re.DOTALL,
)
_PORT_CAST_ERR_PREFIX_RE = re.compile(
    rf"Port{_URLLIB3_WS}+could{_URLLIB3_WS}+not{_URLLIB3_WS}+be{_URLLIB3_WS}+cast{_URLLIB3_WS}+to{_URLLIB3_WS}+integer{_URLLIB3_WS}+value{_URLLIB3_WS}+as{_URLLIB3_WS}*",
    re.IGNORECASE,
)
_FAILED_PARSE_LINE_STOP_LA = (
    r"(?![ \t]*(?:\r?$|[╭│╰─]|Traceback\b)|[^\r\n]*Failed\s+to\s+parse:)"
)
_SPLIT_PROXY_SCHEME_PREFIX_PAT = "|".join(
    r"(?:\r?\n)?".join(re.escape(ch) for ch in pfx)
    for pfx in (
        "https://",
        "http://",
        "socks5h://",
        "socks5://",
        "socks4a://",
        "socks4://",
        "//",
    )
)
_URLLIB3_FAILED_PARSE_URL_RE = re.compile(
    r"(Failed\s+to\s+parse:[ \t]*(?:\r?\n)?)"
    r"("
    rf"(?:\\?['\"])?(?:{_SPLIT_PROXY_SCHEME_PREFIX_PAT})"
    rf"[^\r\n]*+(?:\r?\n{_FAILED_PARSE_LINE_STOP_LA}[^\r\n]++){{0,64}}+"
    rf"|(?!Failed\s+to\s+parse:)\S++(?:\r?\n{_FAILED_PARSE_LINE_STOP_LA}\S++){{0,64}}+"
    r")",
    re.IGNORECASE,
)
_PROXY_SCHEME_PREFIX_RE = re.compile(
    r"^(?:(?:http|https|socks4|socks4a|socks5|socks5h)://|//)",
    re.IGNORECASE,
)
_KV_TOKEN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*=")
_UNASSIGN_EP_MASK_RE = re.compile(
    r"(/unassign/[^\s:'\"(),]+)((?:\r?\n[a-z0-9_.-]+)*)(?=:)"
    r"|(/unassign/[^\s:'\"(),]+)"
)
_UNASSIGN_CONT_LINE_RE = re.compile(r"(\r?\n)([a-z0-9_.-]+)")
_MIDWORD_WRAP_RE = re.compile(r"(?<=[a-z0-9_/-])\r?\n(?=[a-z0-9_/-])")
_RAW_RICH_NON_VBAR_CHAR = rf"(?:(?!{_RICH_VBAR_PAT})[^\r\n])"
_RAW_RICH_BORDER_SEP = (
    rf"(?:[ \t]*+{_RICH_VBAR_PAT}[^\r\n]{{1,200}}?{_RICH_VBAR_PAT}[ \t]*+\r?\n"
    rf"(?!{_RICH_BOX_NEW_LINE_BODY})"
    rf"(?:[ \t]*+{_RICH_VBAR_PAT}[ \t]*+)++"
    rf"|[ \t]*+{_RICH_VBAR_PAT}(?:[ \t]*+{_RICH_VBAR_PAT})++[ \t]*+\r?\n"
    rf"(?!{_RICH_BOX_NEW_LINE_BODY})"
    rf"(?:[ \t]*+{_RICH_VBAR_PAT}[ \t]*+)++"
    rf"|[ \t]*+{_RICH_VBAR_PAT}[ \t]*+\r?\n"
    rf"(?!{_RICH_BOX_NEW_LINE_BODY})"
    rf"(?:[ \t]*+{_RICH_VBAR_PAT}{_RAW_RICH_NON_VBAR_CHAR}{{1,200}}?{_RICH_VBAR_PAT}[ \t]*+"
    rf"(?![ \t]*+(?:{_RICH_VBAR_PAT}|\r?\n|$))"
    rf"|[ \t]*+{_RICH_VBAR_PAT}[ \t]*+"
    rf"(?!{_RAW_RICH_NON_VBAR_CHAR}{{1,200}}+{_RICH_VBAR_PAT}{_RAW_RICH_NON_VBAR_CHAR}{{0,400}}+{_RICH_VBAR_PAT})))"
)
_ESC_RICH_CELL_CHAR = rf"(?:\\[\"']|(?!{_ESC_NL_PAT})[^\"'\r\n])"
_ESC_RICH_NON_VBAR_CHAR = rf"(?:(?!{_RICH_VBAR_PAT}){_ESC_RICH_CELL_CHAR})"
_ESC_RICH_BORDER_SEP = (
    rf"(?:[ \t]*+{_RICH_VBAR_PAT}{_ESC_RICH_CELL_CHAR}{{1,200}}?{_RICH_VBAR_PAT}[ \t]*+{_ESC_NL_PAT}"
    rf"(?!{_RICH_BOX_NEW_LINE_BODY})"
    rf"(?:[ \t]*+{_RICH_VBAR_PAT}[ \t]*+)++"
    rf"|[ \t]*+{_RICH_VBAR_PAT}(?:[ \t]*+{_RICH_VBAR_PAT})++[ \t]*+{_ESC_NL_PAT}"
    rf"(?!{_RICH_BOX_NEW_LINE_BODY})"
    rf"(?:[ \t]*+{_RICH_VBAR_PAT}[ \t]*+)++"
    rf"|[ \t]*+{_RICH_VBAR_PAT}[ \t]*+{_ESC_NL_PAT}"
    rf"(?!{_RICH_BOX_NEW_LINE_BODY})"
    rf"(?:[ \t]*+{_RICH_VBAR_PAT}{_ESC_RICH_NON_VBAR_CHAR}{{1,200}}?{_RICH_VBAR_PAT}[ \t]*+"
    rf"(?![ \t]*+(?:{_RICH_VBAR_PAT}|{_ESC_NL_PAT}|[\"'\r\n]|$))"
    rf"|[ \t]*+{_RICH_VBAR_PAT}[ \t]*+"
    rf"(?!{_ESC_RICH_NON_VBAR_CHAR}{{1,200}}+{_RICH_VBAR_PAT}{_ESC_RICH_NON_VBAR_CHAR}{{0,400}}+{_RICH_VBAR_PAT})))"
)
_RICH_SEP_PURE_BORDER_RE = re.compile(
    rf"^(?:[ \t\r\n]|{_ESC_NL_PAT}|{_RICH_VBAR_PAT})*$"
)
_RAW_WRAP_SEP_PAT = rf"(?:{_RAW_RICH_BORDER_SEP}|\r?\n)"
_ESC_WRAP_SEP_PAT = rf"(?:{_ESC_RICH_BORDER_SEP}|{_ESC_NL_PAT})"
_RAW_WRAP_SEP_SPLIT_RE = re.compile(rf"({_RAW_WRAP_SEP_PAT})")
_ESC_WRAP_SEP_SPLIT_RE = re.compile(rf"({_ESC_WRAP_SEP_PAT})")
_URL_CONT_CHAR = (
    r"(?:\[[0-9A-Fa-f:.]++\]"
    r"|\[[0-9A-Fa-f:.]*+(?=\r?\n|[ \t]*│)"
    r"|(?:(?!"
    + f",{_ANY_URI_SCHEME}://"
    + r")[^\s'\"\\<>{}\[\];()│╭╰─])++)"
)
_WRAPPED_PROXY_URL_RE = re.compile(
    r"(?:(?<=')|(?<=\\n)|(?<=\\r)|(?<=\\t)|(?<![A-Za-z0-9+.'-]))"
    r"(?:http|https|socks4|socks4a|socks5|socks5h)://"
    rf"{_URL_CONT_CHAR}*+"
    rf"(?:{_RAW_WRAP_SEP_PAT}(?:[0-9A-Fa-f:.]*+\]{_URL_CONT_CHAR}*+|{_URL_CONT_CHAR}++))++",
    re.IGNORECASE,
)
_ESCAPED_URL_CONT_CHAR = (
    r"(?:\[[0-9A-Fa-f:.]++\]"
    rf"|\[[0-9A-Fa-f:.]*+(?={_ESC_NL_PAT}|[ \t]*{_RICH_VBAR_PAT})"
    r"|(?:(?!"
    + f",{_ANY_URI_SCHEME}://"
    + r")[^\s'\"\\<>{}\[\];()│╭╰─])++)"
)
_ESCAPED_WRAPPED_PROXY_URL_RE = re.compile(
    r"(?:(?<=')|(?<=\")|(?<=\\n)|(?<=\\r)|(?<=\\t)|(?<=\\u2502)|(?<=\\U2502)|(?<![A-Za-z0-9+.'\"-]))"
    r"(?:http|https|socks4|socks4a|socks5|socks5h)://"
    rf"{_ESCAPED_URL_CONT_CHAR}*+"
    rf"(?:{_ESC_WRAP_SEP_PAT}(?:[0-9A-Fa-f:.]*+\]{_ESCAPED_URL_CONT_CHAR}*+|{_ESCAPED_URL_CONT_CHAR}++))++",
    re.IGNORECASE,
)
_PROXY_SCHEME_URL_IN_TEXT_RE = re.compile(
    r"(?:(?<=')|(?<=\\n)|(?<=\\r)|(?<=\\t)|(?<=\\u2502)|(?<=\\U2502)|(?<![A-Za-z0-9+.'-]))"
    r"(?:http|https|socks4|socks4a|socks5|socks5h)://"
    rf"(?:(?!,{_ANY_URI_SCHEME}://)[^\s'\"\\<>{{}}\[\];()/?#│╭╰─])*+"
    rf"[/?#](?:(?!,{_ANY_URI_SCHEME}://)[^\s'\"\\<>{{}}\[\];()@│╭╰─])*+@"
    rf"(?:(?!,{_ANY_URI_SCHEME}://)[^\s'\"\\<>{{}}\[\];()│╭╰─]|\[[0-9A-Fa-f:.]+\])++",
    re.IGNORECASE,
)
_DICT_CONT_PRIMITIVE_RE = re.compile(
    r"(?:true|false|null|True|False|None|-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?)(?=\s*(?:[,}\]]|\r?$))"
)
_EMAIL_LIKE_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_NEXT_URI_COMMA_LA = rf"(?!,{_ANY_URI_SCHEME}://)"
_PROXY_CRED_RE = re.compile(
    r"(?:(?<=')("
    + _ANY_URI_SCHEME
    + r")(://)("
    + r"[^/\s?#'\"\\<>{}\[\]]+@(?:(?:"
    + _NEXT_URI_COMMA_LA
    + r"(?:[^/\s?#'\"\\<>{}\[\]]|\[[0-9A-Fa-f:.]+\]))*)"
    + r"))"
    + r"|(?:(?:(?<=\\n)|(?<=\\r)|(?<=\\t)|(?<=\\u2502)|(?<=\\U2502)|(?<![A-Za-z0-9+.'-]))("
    + _ANY_URI_SCHEME
    + r")(://)("
    + r"[^/\s?#\"\\<>{}\[\]]+@(?:(?:"
    + _NEXT_URI_COMMA_LA
    + r"(?:[^/\s?#\"\\<>{}\[\]]|\[[0-9A-Fa-f:.]+\]))*)"
    + r"))",
    re.IGNORECASE,
)
_KNOWN_AUTH_SCHEMES = (
    r"(?:Bearer|Basic|Digest|Token|ApiKey|Api-Key|AWS4-HMAC-SHA256|OAuth|"
    r"Negotiate|NTLM|HOBA|Mutual|SCRAM-SHA-256|SCRAM-SHA-1|vapid|DPoP|"
    r"Bot|MAC|Hawk|Signature|Key|Session)"
)
_AUTH_SCHEME_OPT = (
    rf"(?:{_KNOWN_AUTH_SCHEMES}[ \t]+|(?!{_KNOWN_AUTH_SCHEMES}[ \t]+))"
)
_BENIGN_LOG_KEYS = (
    r"(?:status|status_code|http_status|code|rc|method|host|path|url|err|error|"
    r"msg|message|level|latency|latency_ms|elapsed|duration|duration_ms|timeout|"
    r"attempt|retry|retries|request_id|req_id|trace_id|span_id|pid|ts|time|"
    r"timestamp|ip|addr|port|bytes|size|len|endpoint|service|worker|env|stage|"
    r"step|phase|node|pod|region|zone)"
)
_AUTH_UNQUOTED_TOK = r"[^&\s\"'\\<>)}\],;]+(?:;[^&\s\"'\\<>)}\],;]+)*"
_AUTH_PARAM_VAL = (
    r"(?:"
    r'\\"(?:[^"\\\r\n]|\\.)*\\"'
    r'|"(?:[^"\\\r\n]|\\.)*"'
    r"|'(?:[^'\\\r\n]|\\.)*'"
    rf"|{_AUTH_UNQUOTED_TOK}"
    r")"
)
_AUTH_PARAM = rf"[A-Za-z_][A-Za-z0-9_.-]*[ \t]*=[ \t]*{_AUTH_PARAM_VAL}"
_AUTH_SINGLE_TOKEN = (
    r'(?:"(?:[^"\\\r\n]|\\.)*"'
    r"|'(?:[^'\\\r\n]|\\.)*'"
    rf"|{_AUTH_UNQUOTED_TOK})"
)
_AUTH_VAL_KNOWN = (
    r"(?:"
    + _AUTH_PARAM
    + r"(?:[ \t]*,[ \t]*"
    + _AUTH_PARAM
    + r")*"
    + r"|"
    + _AUTH_SINGLE_TOKEN
    + r"(?:[ \t]*,[ \t]*"
    + _AUTH_PARAM
    + r")+"
    + r"|"
    + _AUTH_SINGLE_TOKEN
    + r")"
)
_AUTH_UNKNOWN_CONT = (
    r"(?:"
    r'"(?:[^"\\\r\n]|\\.)*"'
    r"|'(?:[^'\\\r\n]|\\.)*'"
    r"|(?!\[REDACTED\])"
    r"(?![A-Za-z][A-Za-z0-9_-]*[ \t]*:(?:[ \t]|$))"
    rf"(?!{_ANY_URI_SCHEME}://)"
    rf"(?!{_BENIGN_LOG_KEYS}=(?![^&\s\"'\\<>)}}\],;]*==)[^&\s\"'\\<>)}}\],;]*(?=[\s\"'\\<>)}}\],;]|$))"
    rf"(?:{_AUTH_PARAM}|{_AUTH_UNQUOTED_TOK})"
    r")"
)
_AUTH_VAL_UNKNOWN = (
    r"(?:"
    + _AUTH_PARAM
    + r"(?:[ \t]*,[ \t]*"
    + _AUTH_PARAM
    + r")*"
    + r"|[A-Za-z0-9_][A-Za-z0-9_./-]*(?:[ \t]+"
    + _AUTH_UNKNOWN_CONT
    + r")+(?:[ \t]*,[ \t]*"
    + _AUTH_PARAM
    + r")*"
    + r"|"
    + _AUTH_SINGLE_TOKEN
    + r"(?:[ \t]*,[ \t]*"
    + _AUTH_PARAM
    + r")+"
    + r"|"
    + _AUTH_SINGLE_TOKEN
    + r")"
)
_AUTH_HEADER_RE = re.compile(
    rf'((?<![A-Za-z0-9_-])(?:Proxy-)?Authorization["\']?[ \t]*[:=][ \t]*"{_AUTH_SCHEME_OPT})'
    r'(?!\[REDACTED\])(?:[^"\\\r\n]|\\.)+(?=")'
    rf"|((?<![A-Za-z0-9_-])(?:Proxy-)?Authorization[\"']?[ \t]*[:=][ \t]*'{_AUTH_SCHEME_OPT})"
    r"(?!\[REDACTED\])(?:[^'\\\r\n]|\\.)+(?=')"
    rf'|((?<![A-Za-z0-9_-])(?:Proxy-)?Authorization(?:\\")?[ \t]*[:=][ \t]*\\"{_AUTH_SCHEME_OPT})'
    r'(?!\[REDACTED\])(?:[^"\\\r\n]|\\\\\\"|\\\\|\\(?![\\"\r\n]))+(?=\\")'
    rf"|((?<![A-Za-z0-9_-])(?:Proxy-)?Authorization[ \t]*[:=][ \t]*{_KNOWN_AUTH_SCHEMES}[ \t]+)"
    r"(?!\[REDACTED\])"
    + _AUTH_VAL_KNOWN
    + r"|((?<![A-Za-z0-9_-])(?:Proxy-)?Authorization[ \t]*[:=][ \t]*)"
    + rf'(?!{_KNOWN_AUTH_SCHEMES}[ \t]+)(?!["\']|\\")(?!\[REDACTED\])'
    + _AUTH_VAL_UNKNOWN,
    re.IGNORECASE,
)
_SCHEME_PREFIX_RE = re.compile(rf"^{_ANY_URI_SCHEME}://")
_COLAB_SECRET_KEY_ALT = (
    r"(?:x-)?colab-runtime-proxy-token"
    r"|x-goog-colab-token"
    r"|access_token|refresh_token|id_token|client_secret"
)
_WRAPPED_QUERY_SECRET_KEYS: frozenset[str] = frozenset(
    {
        "colab-runtime-proxy-token",
        "x-colab-runtime-proxy-token",
        "x-goog-colab-token",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "client_secret",
    }
)
_REL_PATH_CHAR = r"[A-Za-z0-9_./%+~:@=-]"
_WRAPPED_QUERY_URL_START_RE = re.compile(
    r"(?:(?<=')|(?<=\")|(?<=\\n)|(?<=\\r)|(?<=\\t)|(?<=\\u2502)|(?<=\\U2502)|(?<![A-Za-z0-9+.'\"-]))(?:https?|wss?)://"
    rf"|(?:^|(?<=[\s'\"(:=,\[│])|(?<=\\n)|(?<=\\r)|(?<=\\t)|(?<=\\u2502)|(?<=\\U2502))/(?!/){_REL_PATH_CHAR}*+"
    rf"(?:(?:{_RAW_WRAP_SEP_PAT}|{_ESC_WRAP_SEP_PAT}){_REL_PATH_CHAR}++)*+"
    rf"(?:{_RAW_WRAP_SEP_PAT}|{_ESC_WRAP_SEP_PAT})?+\?",
    re.IGNORECASE,
)
_URL_QUERY_STOP_CHARS: frozenset[str] = frozenset(" \t\r\n\"'<>()[]{}\\,;`")
_LOG_HEADER_LINE_RE = re.compile(
    rf"^{_METRIC_IDENT_PAT}[ \t]*:(?:[ \t]|\\{{1,2}}t|$)"
)
_NUMERIC_METRIC_LINE_RE = re.compile(
    r"^(?:\S+=\S+[ \t]+)?(?:"
    r"[0-9]+\.(?:[0-9]+(?:\.[0-9]+)*)?[ \t]*:(?:[ \t]|\\{1,2}t)*[+-]?[0-9]+\.?[0-9]*(?:[eE][+-]?[0-9]+)?"
    r"|[0-9]+[ \t]*:(?:[ \t]|\\{1,2}t)+[+-]?[0-9]+\.?[0-9]*(?:[eE][+-]?[0-9]+)?"
    r"|[0-9]+:[+-]?[0-9]+\.[0-9]+(?:[eE][+-]?[0-9]+)?"
    r")(?:$|[ \t,;]|\\{1,2}[rnt])"
)
_SPACE_COLON_METRIC_LINE_RE = re.compile(
    rf"^{_METRIC_IDENT_PAT}[ \t]+:(?:[ \t]|\\{{1,2}}t)*[+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?(?:$|[ \t,;]|\\{{1,2}}[rnt])"
)
_SPACE_EQ_METRIC_LINE_RE = re.compile(
    rf"^{_METRIC_IDENT_PAT}[ \t]+=[ \t]*[+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?(?:$|[ \t,;]|\\{{1,2}}[rnt])"
)
_STRICT_KV_ASSIGN_RE = re.compile(rf"^{_METRIC_IDENT_PAT}=[^=\s&]")
_NEXT_LINE_METRIC_TAIL_RE = re.compile(
    rf"^{_METRIC_IDENT_PAT}[ \t]+(?:"
    r"[0-9]+(?:/[0-9]+)?[ \t]*:(?:[ \t]|\\{1,2}t|$)"
    rf"|{_METRIC_IDENT_PAT}(?:[ \t]*=[ \t]*[^=\s&]|[ \t]*:(?:[ \t]|\\{{1,2}}t|[+-]?[0-9]))"
    r")"
)
_RICH_BOX_SINGLE_PIPE_RE = re.compile(rf"[ \t]*{_RICH_VBAR_PAT}[ \t]*")
_RICH_BOX_CONT_PREFIX_RE = re.compile(rf"^(?:[ \t]*{_RICH_VBAR_PAT}[ \t]*)+")
_RICH_BOX_NEW_LINE_RE = re.compile(rf"^{_RICH_BOX_NEW_LINE_BODY}")
_RICH_BOX_RIGHT_BORDER_RE = re.compile(rf"(?:[ \t]*{_RICH_VBAR_PAT})+[ \t]*$")
_WRAPPED_QUERY_NON_CONT_PREFIXES: tuple[str, ...] = (
    "╭",
    "│",
    "╰",
    "─",
    "├",
    "┠",
    "┡",
    "└",
    "┏",
    "┗",
    "━",
    "Traceback",
    "During handling",
    "The above exception",
    'File "',
    "File '",
    "[colab]",
    "SUMMARY ",
)


def _build_keyed_secret_re(
    key_alt: str, *, include_bearer_and_query: bool = False
) -> re.Pattern[str]:
    extra_unquoted = (
        r"|(?<![A-Za-z0-9_-])Bearer\s+"
        r"|[?&](?:token|access_token|refresh_token|id_token|client_secret)="
        if include_bearer_and_query
        else ""
    )
    return re.compile(
        rf'((?<![A-Za-z0-9_-])(?:{key_alt})\\{{7}}"\s*[:=]\s*\\{{7}}")'
        r'(?!\[REDACTED\])(?:[^"\\\r\n]++|\\++(?![\\"])|(?:\\{16})*+\\{15}"|(?:\\{16})++(?=\\{7}")|(?:\\{8})++(?=\\{3}")|(?:\\{4})++(?=\\")|(?:\\{2})++(?="))++(?=\\*"|$|\r|\n)'
        rf'|((?<![A-Za-z0-9_-])(?:{key_alt})\\{{2,3}}"\s*[:=]\s*\\{{2,3}}")'
        r'(?!\[REDACTED\])(?:[^"\\\r\n]++|\\++(?![\\"])|(?:\\{8})*+\\{7}"|(?:\\{8})++(?=\\{3}")|(?:\\{4})++(?=\\")|(?:\\{2})++(?="))++(?=\\*"|$|\r|\n)'
        rf'|((?<![A-Za-z0-9_-])(?:{key_alt})(?:\\")?\s*[:=]\s*\\")'
        r'(?!\[REDACTED\])(?:[^"\\\r\n]++|\\++(?![\\"])|(?:\\{4})*+\\{3}"|(?:\\{4})++(?=\\")|(?:\\{2})++(?="))++(?=\\"|"|$|\r|\n)'
        rf'|((?<![A-Za-z0-9_-])(?:{key_alt})["\']?\s*[:=]\s*")'
        r'(?!\[REDACTED\])(?:[^"\\\r\n]++|\\.|\\(?=$|\r|\n))++(?="|$|\r|\n)'
        rf"|((?<![A-Za-z0-9_-])(?:{key_alt})[\"']?\s*[:=]\s*')"
        r"(?!\[REDACTED\])(?:[^'\\\r\n]++|\\.|\\(?=$|\r|\n))++(?='|$|\r|\n)"
        rf'|((?<![A-Za-z0-9_-])(?:{key_alt})(?:\\+"|["\'])?\s*[:=]\s*(?!["\']|\\+")'
        rf"{extra_unquoted})"
        r"(?!\[REDACTED\])(?:[^&\s\"'\\<>)}\],;]|\\+/)+",
        re.IGNORECASE,
    )


_COLAB_SECRET_RE = _build_keyed_secret_re(
    _COLAB_SECRET_KEY_ALT, include_bearer_and_query=True
)
_COLAB_TOKEN_CONTAINER_RE = re.compile(
    r'(?<![A-Za-z0-9_-])(?:runtimeProxyInfo|runtime_proxy_info|connectionInfo|connection_info)(\\+"|["\'])?\s*[:=]\s*\{',
    re.IGNORECASE,
)
_COLAB_SCOPED_TOKEN_RE = _build_keyed_secret_re(
    r"token", include_bearer_and_query=False
)
_STANDALONE_BASIC_TOKEN_RE = re.compile(
    r"((?<![A-Za-z0-9_-])Basic[ \t]+)"
    r"(?!\[REDACTED\])"
    r"(?=[A-Za-z0-9+/=]{8,})"
    r"([A-Za-z0-9+/]{6,}={0,2})"
    r"(?![A-Za-z0-9+/=_-])"
)


def _is_printable_credential_bytes(data: bytes, *, ascii_only: bool = False) -> bool:
    if not data:
        return False
    if ascii_only:
        return all(0x20 <= b <= 0x7E for b in data)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return all(ord(ch) >= 0x20 and ord(ch) != 0x7F for ch in text)


def _is_likely_basic_credential_token(tok: str) -> bool:
    """Return True iff *tok* is a strict Base64 HTTP Basic credential or opaque Base64 secret."""
    if len(tok) < 8:
        return False
    decoded: bytes | None = None
    valid_padded = False
    try:
        if "=" in tok:
            if len(tok) % 4 == 0:
                decoded = base64.b64decode(tok, validate=True)
                valid_padded = True
            else:
                stripped = tok.rstrip("=")
                if len(stripped) >= 8 and len(stripped) % 4 == 0:
                    decoded = base64.b64decode(stripped, validate=True)
        else:
            rem = len(tok) % 4
            if rem == 0:
                decoded = base64.b64decode(tok, validate=True)
                valid_padded = True
            elif rem in (2, 3):
                decoded = base64.b64decode(tok + "=" * (4 - rem), validate=True)
    except Exception:  # noqa: BLE001
        return False
    if not decoded:
        return False
    # 1. Standard RFC 7617 HTTP Basic auth (`user:pass`).
    if b":" in decoded and _is_printable_credential_bytes(decoded, ascii_only=tok.islower()):
        return True
    # 2. Strict non-prose opaque Base64 secret (avoids ML identifiers like Basic ResNet50+Dropout / Conv2d/BatchNorm).
    has_upper = any("A" <= c <= "Z" for c in tok)
    has_lower = any("a" <= c <= "z" for c in tok)
    has_digit = any("0" <= c <= "9" for c in tok)
    if valid_padded and has_upper and has_lower and has_digit:
        if tok.endswith("="):
            if _is_printable_credential_bytes(decoded, ascii_only=True):
                return True
            if len(tok) >= 12 and (tok.endswith("==") or "+" in tok or "/" in tok):
                return True
        elif len(tok) >= 16 and _is_printable_credential_bytes(decoded, ascii_only=True):
            return True
    return False


def _replace_proxy_cred(match: re.Match[str]) -> str:
    scheme = match.group(1) or match.group(4) or ""
    sep = match.group(2) or match.group(5) or "://"
    authority = match.group(3) or match.group(6) or ""
    if not authority or "@" not in authority:
        return match.group(0)
    # Trim trailing CSV entries (e.g. `,alice@example.test` or `,bob@example.com`)
    # when the segment after an `@` before `,` is already a valid host[:port].
    tail = ""
    for at_idx, ch in enumerate(authority):
        if ch != "@":
            continue
        rest_after_at = authority[at_idx + 1 :]
        comma_pos = rest_after_at.find(",")
        if comma_pos <= 0:
            continue
        cand_host = rest_after_at[:comma_pos]
        after_comma = rest_after_at[comma_pos + 1 :]
        if (
            _HOST_LIKE_RE.match(cand_host) or _HOSTPORT_RE.match(cand_host)
        ) and (
            "@" not in after_comma
            or _EMAIL_LIKE_RE.match(after_comma.split(",", 1)[0])
        ):
            cut = at_idx + 1 + comma_pos
            tail = authority[cut:]
            authority = authority[:cut]
            break
    userinfo, _at, hostport = authority.rpartition("@")
    if not userinfo or userinfo == "[REDACTED]":
        return match.group(0)
    if ":" in userinfo:
        # Preserve benign CSV `http://example.test:8080,alice@example.test`
        # (valid `host:port` followed by `,email@domain` with no `:port` or `/`).
        if "," in userinfo and ":" not in hostport:
            left_hp, _comma, right_local = userinfo.partition(",")
            if (
                _DOTTED_HOSTPORT_RE.match(left_hp)
                and "," not in right_local
                and ":" not in right_local
                and _EMAIL_LIKE_RE.match(f"{right_local}@{hostport}")
                and not (
                    match.end() < len(match.string)
                    and match.string[match.end()] == "/"
                )
            ):
                return match.group(0)
        return f"{scheme}{sep}[REDACTED]@{hostport}{tail}"
    # Colonless `token@host`: restrict to HTTP(S)/SOCKS schemes and disallow commas
    # so `hf://gpt2@main`, `ssh://ubuntu@host`, and `https://one.invalid,owner@example.invalid` stay intact.
    if scheme.lower() in _PROXY_URI_SCHEMES and "," not in userinfo:
        return f"{scheme}{sep}[REDACTED]@{hostport}{tail}"
    return match.group(0)


def _replace_auth_header(match: re.Match[str]) -> str:
    prefix = (
        match.group(1)
        or match.group(2)
        or match.group(3)
        or match.group(4)
        or match.group(5)
        or ""
    )
    return f"{prefix}[REDACTED]"


def _replace_standalone_basic_token(match: re.Match[str]) -> str:
    if _is_likely_basic_credential_token(match.group(2)):
        return f"{match.group(1)}[REDACTED]"
    return match.group(0)


def _escaped_nl_len(
    text: str, pos: int, expected_bs: int = 0, *, allow_double: bool = False
) -> tuple[int, int]:
    """Return `(length, bs_count)` for single- or double-escaped `\\r\\n`/`\\n`, else `(0, 0)`."""
    if pos >= len(text) or text[pos] != "\\":
        return 0, 0
    if pos > 0 and text[pos - 1] == "\\":
        return 0, 0
    if expected_bs in (0, 1):
        if text.startswith("\\r\\n", pos):
            return 4, 1
        if text.startswith("\\n", pos):
            return 2, 1
    if expected_bs == 2 or (expected_bs == 0 and allow_double):
        if text.startswith("\\\\r\\\\n", pos):
            return 6, 2
        if text.startswith("\\\\n", pos):
            return 3, 2
    return 0, 0


def _extract_rich_col_content(
    raw_line: str, col_idx: int
) -> tuple[int, str] | None:
    """Return `(content_offset, cell_text)` for column *col_idx* (1-based) of a Rich boxed continuation line."""
    if col_idx <= 0 or _RICH_BOX_NEW_LINE_RE.match(raw_line):
        return None
    m_first = _RICH_BOX_SINGLE_PIPE_RE.match(raw_line, 0)
    if m_first is None:
        return None
    pos_c = m_first.end()
    line_len = len(raw_line)
    for _ in range(col_idx - 1):
        m_sep = _RICH_VBAR_RE.search(raw_line, pos_c)
        if m_sep is None:
            return None
        pos_c = m_sep.end()
        while pos_c < line_len and raw_line[pos_c] in (" ", "\t"):
            pos_c += 1
    m_right = _RICH_VBAR_RE.search(raw_line, pos_c)
    if m_right is None or _RICH_BOX_RIGHT_BORDER_RE.search(raw_line) is None:
        return None
    return pos_c, raw_line[pos_c : m_right.start()].rstrip(" \t")


def _next_lines_have_query_amp(
    text: str,
    start_pos: int,
    *,
    use_escaped: bool,
    expected_bs: int,
    allow_double: bool,
    in_rich_box: bool,
    rich_col_idx: int = 0,
    max_lines: int = 3,
) -> bool:
    """Return True iff one of the next few wrapped continuation lines contains `&` inside its URL token."""
    n = len(text)
    cur = start_pos
    for _ in range(max_lines):
        if cur >= n:
            return False
        j = cur
        next_cur = n
        while j < n:
            c_j = text[j]
            if c_j in ("\r", "\n"):
                next_cur = (
                    j + 2 if (c_j == "\r" and j + 1 < n and text[j + 1] == "\n") else j + 1
                )
                break
            if use_escaped and c_j == "\\":
                e_len, _e_bs = _escaped_nl_len(
                    text, j, expected_bs, allow_double=allow_double
                )
                if e_len:
                    next_cur = j + e_len
                    break
            j += 1
        line = text[cur:j].rstrip("\r")
        if in_rich_box:
            extracted = _extract_rich_col_content(line, max(rich_col_idx, 1))
            if extracted is None:
                return False
            line = extracted[1]
        if (
            not line
            or line[0] in (" ", "\t")
            or line.startswith(_WRAPPED_QUERY_NON_CONT_PREFIXES)
            or _SCHEME_PREFIX_RE.match(line)
            or _LOG_HEADER_LINE_RE.match(line)
            or _NUMERIC_METRIC_LINE_RE.match(line)
            or _SPACE_COLON_METRIC_LINE_RE.match(line)
            or _SPACE_EQ_METRIC_LINE_RE.match(line)
            or _NEXT_LINE_METRIC_TAIL_RE.match(line)
        ):
            return False
        tok_end = 0
        b_depth = 0
        while tok_end < len(line):
            c_t = line[tok_end]
            if c_t == "[":
                b_depth += 1
                tok_end += 1
                continue
            if c_t == "]" and b_depth > 0:
                b_depth -= 1
                tok_end += 1
                continue
            if c_t in _URL_QUERY_STOP_CHARS:
                break
            tok_end += 1
        tok = line[:tok_end]
        if not tok or _COLON_METRIC_RE.match(tok):
            return False
        if "&" in tok:
            return True
        if tok_end < len(line):
            return False
        cur = next_cur
    return False


_WrappedLineIndex = tuple[
    int, int, list[int], list[int], list[int], list[int], list[int]
]


def _build_wrapped_line_index(
    text: str, line_start: int, line_end: int
) -> _WrappedLineIndex:
    """Precompute unescaped `"` positions, single-escaped `\\"` positions, and Rich/newline indices for one raw line."""
    raw_line = text[line_start:line_end]
    unescaped_dqs: list[int] = []
    single_esc_dqs: list[int] = []
    if '"' in raw_line:
        if '\\"' not in raw_line:
            cur = line_start
            while cur < line_end:
                idx = text.find('"', cur, line_end)
                if idx == -1:
                    break
                unescaped_dqs.append(idx)
                cur = idx + 1
        else:
            cur = line_start
            while cur < line_end:
                idx = text.find('"', cur, line_end)
                if idx == -1:
                    break
                bs = 0
                j = idx - 1
                while j >= line_start and text[j] == "\\":
                    bs += 1
                    j -= 1
                if bs % 2 == 0:
                    unescaped_dqs.append(idx)
                elif bs % 4 == 1:
                    single_esc_dqs.append(idx)
                cur = idx + 1
    has_rich_vbar = ("│" in raw_line) or ("u2502" in raw_line) or ("U2502" in raw_line)
    rich_vbar_starts: list[int] = (
        [m.start() + line_start for m in _RICH_VBAR_RE.finditer(raw_line)]
        if has_rich_vbar
        else []
    )
    esc_nl_bs1: list[int] = []
    esc_nl_bs2: list[int] = []
    if rich_vbar_starts and "\\n" in raw_line:
        cur = line_start
        while cur < line_end:
            idx = text.find("\\n", cur, line_end)
            if idx == -1:
                break
            bs = 1
            j = idx - 1
            while j >= line_start and text[j] == "\\":
                bs += 1
                j -= 1
            if bs == 1:
                esc_nl_bs1.append(idx)
            elif bs == 2:
                esc_nl_bs2.append(idx)
            cur = idx + 2
    return (
        line_start,
        line_end,
        unescaped_dqs,
        single_esc_dqs,
        esc_nl_bs1,
        esc_nl_bs2,
        rich_vbar_starts,
    )


def _scan_wrapped_query_url_secret_spans(
    text: str,
    start: int,
    *,
    match_end: int | None = None,
    line_cache: dict[int, _WrappedLineIndex] | None = None,
    last_line_slot: list[_WrappedLineIndex | None] | None = None,
    text_has_esc_dq: bool | None = None,
) -> tuple[list[tuple[int, int]], int]:
    """Scan a wrapped `http(s)://`/`ws(s)://` or relative `/...?` URL from *start* for secret query value spans."""
    n = len(text)
    pos = start
    is_relative = bool(
        start < n
        and text[start] == "/"
        and match_end is not None
        and match_end > start
        and text[match_end - 1] == "?"
    )
    state = "query_key" if is_relative else "authority"
    bracket_depth = 0
    expected_bs = 0
    line_info: _WrappedLineIndex | None = None
    if last_line_slot is not None and last_line_slot[0] is not None:
        cached = last_line_slot[0]
        if cached[0] <= start <= cached[1]:
            line_info = cached
    if line_info is None:
        prev_raw_nl = text.rfind("\n", 0, start)
        raw_line_start = prev_raw_nl + 1
        if line_cache is not None and raw_line_start in line_cache:
            line_info = line_cache[raw_line_start]
        else:
            raw_line_end = text.find("\n", start)
            if raw_line_end == -1:
                raw_line_end = n
            line_info = _build_wrapped_line_index(text, raw_line_start, raw_line_end)
            if line_cache is not None:
                line_cache[raw_line_start] = line_info
        if last_line_slot is not None:
            last_line_slot[0] = line_info
    (
        raw_line_start,
        raw_line_end,
        unescaped_dqs,
        single_esc_dqs,
        esc_nl_bs1,
        esc_nl_bs2,
        rich_vbar_starts,
    ) = line_info
    # Locate enclosing unescaped double-quoted outer JSON string on this raw line (if any).
    if unescaped_dqs:
        i_r = bisect.bisect_left(unescaped_dqs, start)
        open_dq = unescaped_dqs[i_r - 1] if i_r > 0 else -1
        outer_close_dq = unescaped_dqs[i_r] if i_r < len(unescaped_dqs) else -1
        outer_str_start = open_dq + 1 if open_dq != -1 else raw_line_start
        outer_str_end = outer_close_dq if outer_close_dq != -1 else raw_line_end
        in_outer_json_str = open_dq != -1 and outer_close_dq != -1
    else:
        outer_str_start = raw_line_start
        outer_str_end = raw_line_end
        in_outer_json_str = False
    cnt_before = 0
    if in_outer_json_str and single_esc_dqs:
        cnt_before = bisect.bisect_left(single_esc_dqs, start) - bisect.bisect_left(
            single_esc_dqs, outer_str_start
        )
        cnt_after = bisect.bisect_left(single_esc_dqs, outer_str_end) - bisect.bisect_left(
            single_esc_dqs, start
        )
        in_balanced_inner_json_str = (cnt_before % 2 == 1) and (cnt_after % 2 == 1)
    else:
        in_balanced_inner_json_str = False
    has_esc_dq_global = ('\\"' in text) if text_has_esc_dq is None else text_has_esc_dq
    allow_double = (
        in_balanced_inner_json_str
        or (
            (not in_outer_json_str or (cnt_before % 2 == 1))
            and start >= 3
            and text[start - 3 : start] in ("\\\\n", "\\\\r", "\\\\t")
        )
        or (start >= 2 and text[start - 2 : start] == '\\"')
    )
    if (
        not allow_double
        and has_esc_dq_global
        and (not in_outer_json_str or (cnt_before % 2 == 1))
    ):
        win_low = text[max(0, start - 512) : min(n, start + 4096)].lower()
        allow_double = any(
            tok in win_low
            for tok in (
                '{\\"',
                '\\":',
                ':\\"',
                '\\"}',
                '\\",',
                '\\"]',
                '\\"http',
                '\\"ws',
            )
        )
    # Detect whether the URL starts inside a Rich boxed source/locals/panel/table frame (`│ ... │` or `\u2502 ... \u2502`).
    if rich_vbar_starts:
        if _RICH_BOX_SINGLE_PIPE_RE.match(text, raw_line_start, start) is not None:
            prefix_start = raw_line_start
        else:
            esc_nl_pos = -1
            if esc_nl_bs1:
                i1 = bisect.bisect_left(esc_nl_bs1, start)
                if i1 > 0:
                    esc_nl_pos = esc_nl_bs1[i1 - 1]
            if allow_double and esc_nl_bs2:
                i2 = bisect.bisect_left(esc_nl_bs2, start)
                if i2 > 0 and esc_nl_bs2[i2 - 1] > esc_nl_pos:
                    esc_nl_pos = esc_nl_bs2[i2 - 1]
            prefix_start = esc_nl_pos + 2 if esc_nl_pos != -1 else raw_line_start
        rich_col_idx = bisect.bisect_left(rich_vbar_starts, start) - bisect.bisect_left(
            rich_vbar_starts, prefix_start
        )
        in_rich_box = rich_col_idx > 0
    else:
        rich_col_idx = 0
        in_rich_box = False

    partial_key: list[str] = []
    cur_secret_start: int | None = None
    cur_secret_end = -1
    secret_spans: list[tuple[int, int]] = []

    def _flush_secret() -> None:
        nonlocal cur_secret_start, cur_secret_end
        if cur_secret_start is not None:
            if cur_secret_end > cur_secret_start:
                unwrapped_val = (
                    text[cur_secret_start:cur_secret_end]
                    .replace("\\\\r\\\\n", "")
                    .replace("\\\\n", "")
                    .replace("\\r\\n", "")
                    .replace("\\n", "")
                    .replace("\r", "")
                    .replace("\n", "")
                )
                if unwrapped_val and unwrapped_val != "[REDACTED]":
                    secret_spans.append((cur_secret_start, cur_secret_end))
            cur_secret_start = None
            cur_secret_end = -1

    if is_relative:
        assert match_end is not None
        pos = match_end
    else:
        # Advance past scheme `://`
        scheme_end = text.find("://", start)
        if scheme_end == -1:
            return [], start
        pos = scheme_end + 3

    while pos < n:
        i = pos
        esc_nl = 0
        esc_bs = 0
        crossed_rich_border = False
        while i < n:
            ch = text[i]
            if ch in ("\r", "\n"):
                break
            if ch == "\\":
                esc_nl, esc_bs = _escaped_nl_len(
                    text, i, expected_bs, allow_double=allow_double
                )
                if esc_nl:
                    break
            if in_rich_box and ch in (" ", "\t", "│", "\\"):
                k = i
                vbar_count = 0
                while k < n:
                    while k < n and text[k] in (" ", "\t"):
                        k += 1
                    vbar_len = 0
                    if k < n and text[k] == "│":
                        vbar_len = 1
                    elif k + 6 <= n and text[k : k + 6].lower() == "\\u2502":
                        vbar_len = 6
                    elif k + 7 <= n and text[k : k + 7].lower() == "\\\\u2502":
                        vbar_len = 7
                    if not vbar_len:
                        break
                    vbar_count += 1
                    k += vbar_len
                if vbar_count:
                    while k < n and text[k] in (" ", "\t"):
                        k += 1
                    if k >= n or text[k] in ("\r", "\n"):
                        i = k
                        crossed_rich_border = True
                        break
                    if text[k] == "\\":
                        e_len_b, e_bs_b = _escaped_nl_len(
                            text, k, expected_bs, allow_double=allow_double
                        )
                        if e_len_b:
                            i = k
                            esc_nl, esc_bs = e_len_b, e_bs_b
                            crossed_rich_border = True
                            break
                    # Multi-column Rich Table row: trailing column cell(s) ending with a closing `│` on this line.
                    eol_limit = outer_str_end if in_outer_json_str else n
                    eol = k
                    eol_esc_nl = 0
                    eol_esc_bs = 0
                    while eol < eol_limit:
                        ce = text[eol]
                        if ce in ("\r", "\n"):
                            break
                        if ce == "\\":
                            e_len_e, e_bs_e = _escaped_nl_len(
                                text, eol, expected_bs, allow_double=allow_double
                            )
                            if e_len_e:
                                eol_esc_nl, eol_esc_bs = e_len_e, e_bs_e
                                break
                        eol += 1
                    if eol > k and _RICH_BOX_RIGHT_BORDER_RE.search(text[k:eol]):
                        i = eol
                        if eol_esc_nl:
                            esc_nl, esc_bs = eol_esc_nl, eol_esc_bs
                        crossed_rich_border = True
                        break
            if (
                state == "query_val_secret"
                and ch == "["
                and cur_secret_start is not None
                and cur_secret_end == cur_secret_start
                and text.startswith("[REDACTED]", i)
            ):
                cur_secret_start = None
                cur_secret_end = -1
                state = "query_val_normal"
                i += len("[REDACTED]")
                continue
            if state != "query_val_secret" and ch == "[":
                bracket_depth += 1
                if state == "query_key":
                    partial_key.append(ch)
                i += 1
                continue
            if state != "query_val_secret" and bracket_depth > 0 and ch == "]":
                bracket_depth -= 1
                if state == "query_key":
                    partial_key.append(ch)
                i += 1
                continue
            if ch in _URL_QUERY_STOP_CHARS:
                _flush_secret()
                return secret_spans, i
            if state == "authority":
                if ch == "/":
                    state = "pre_query"
                elif ch == "?":
                    state = "query_key"
                    partial_key.clear()
                elif ch == "#":
                    state = "fragment"
            elif state == "pre_query":
                if ch == "?":
                    state = "query_key"
                    partial_key.clear()
                elif ch == "#":
                    state = "fragment"
            elif state == "query_key":
                if ch == "=":
                    key_name = "".join(partial_key).lower()
                    partial_key.clear()
                    if key_name in _WRAPPED_QUERY_SECRET_KEYS:
                        state = "query_val_secret"
                        cur_secret_start = i + 1
                        cur_secret_end = i + 1
                    else:
                        state = "query_val_normal"
                elif ch == "&":
                    partial_key.clear()
                elif ch == "#":
                    partial_key.clear()
                    state = "fragment"
                else:
                    partial_key.append(ch)
            elif state == "query_val_normal":
                if ch == "&":
                    state = "query_key"
                    partial_key.clear()
                elif ch == "#":
                    state = "fragment"
            elif state == "query_val_secret":
                if ch == "&":
                    _flush_secret()
                    state = "query_key"
                    partial_key.clear()
                elif ch == "#":
                    _flush_secret()
                    state = "fragment"
                else:
                    cur_secret_end = i + 1
            i += 1

        if i >= n or state == "fragment":
            _flush_secret()
            return secret_spans, i
        use_escaped = esc_nl > 0
        if use_escaped:
            if expected_bs == 0:
                expected_bs = esc_bs
            nl_end = i + esc_nl
        else:
            nl_end = (
                i + 2
                if (text[i] == "\r" and i + 1 < n and text[i + 1] == "\n")
                else i + 1
            )
        if nl_end >= n:
            _flush_secret()
            return secret_spans, i
        next_line_end = n
        after_next_nl = n
        j = nl_end
        while j < n:
            c_j = text[j]
            if c_j in ("\r", "\n"):
                next_line_end = j
                after_next_nl = (
                    j + 2
                    if (c_j == "\r" and j + 1 < n and text[j + 1] == "\n")
                    else j + 1
                )
                break
            if use_escaped and c_j == "\\":
                e_j, _e_bs = _escaped_nl_len(
                    text, j, expected_bs, allow_double=allow_double
                )
                if e_j:
                    next_line_end = j
                    after_next_nl = j + e_j
                    break
            j += 1
        raw_next_line = text[nl_end:next_line_end].rstrip("\r")
        next_content_start = nl_end
        if in_rich_box and crossed_rich_border:
            extracted_next = _extract_rich_col_content(raw_next_line, rich_col_idx)
            if extracted_next is None:
                _flush_secret()
                return secret_spans, i
            next_content_start = nl_end + extracted_next[0]
            next_line = extracted_next[1]
        else:
            next_line = raw_next_line

        allow_lead_bracket = (
            next_line.startswith("[")
            and (
                state != "query_val_secret"
                or (
                    cur_secret_start is not None
                    and cur_secret_end == cur_secret_start
                    and next_line.startswith("[REDACTED]")
                )
            )
        ) or (
            next_line.startswith("]")
            and state != "query_val_secret"
            and bracket_depth > 0
        )
        if (
            not next_line
            or next_line[0] in (" ", "\t")
            or next_line.startswith(_WRAPPED_QUERY_NON_CONT_PREFIXES)
            or (next_line[0] in _URL_QUERY_STOP_CHARS and not allow_lead_bracket)
            or _SCHEME_PREFIX_RE.match(next_line)
        ):
            _flush_secret()
            return secret_spans, i
        tok_end = 0
        if next_line.startswith("[REDACTED]") and state == "query_val_secret":
            tok_end = len("[REDACTED]")
        tok_b_depth = bracket_depth
        while tok_end < len(next_line):
            c_t = next_line[tok_end]
            if state != "query_val_secret" and c_t == "[":
                tok_b_depth += 1
                tok_end += 1
                continue
            if state != "query_val_secret" and tok_b_depth > 0 and c_t == "]":
                tok_b_depth -= 1
                tok_end += 1
                continue
            if c_t in _URL_QUERY_STOP_CHARS:
                break
            tok_end += 1
        next_tok = next_line[:tok_end]
        is_colon_metric_next = (
            _FLOAT_COLON_METRIC_RE.match(next_tok)
            if state == "authority"
            else _COLON_METRIC_RE.match(next_tok)
        )
        if (
            not next_tok
            or is_colon_metric_next
            or _LOG_HEADER_LINE_RE.match(next_line)
            or (state != "authority" and _NUMERIC_METRIC_LINE_RE.match(next_line))
            or _SPACE_COLON_METRIC_LINE_RE.match(next_line)
            or _SPACE_EQ_METRIC_LINE_RE.match(next_line)
            or _NEXT_LINE_METRIC_TAIL_RE.match(next_line)
        ):
            _flush_secret()
            return secret_spans, i
        if _STRICT_KV_ASSIGN_RE.match(next_tok):
            has_later_amp = "&" in next_tok or _next_lines_have_query_amp(
                text,
                after_next_nl,
                use_escaped=use_escaped,
                expected_bs=expected_bs,
                allow_double=allow_double,
                in_rich_box=in_rich_box and crossed_rich_border,
                rich_col_idx=rich_col_idx,
            )
            if state == "query_key":
                cand_key = ("".join(partial_key) + next_tok.partition("=")[0]).lower()
                if cand_key not in _WRAPPED_QUERY_SECRET_KEYS and not has_later_amp:
                    _flush_secret()
                    return secret_spans, i
            elif state in ("query_val_secret", "query_val_normal"):
                if not has_later_amp:
                    _flush_secret()
                    return secret_spans, i
            else:
                _flush_secret()
                return secret_spans, i
        if in_rich_box and crossed_rich_border and state == "query_val_secret":
            _flush_secret()
            cur_secret_start = next_content_start
            cur_secret_end = next_content_start
        pos = next_content_start

    _flush_secret()
    return secret_spans, pos


def _redact_wrapped_url_query_secrets(text: str) -> str:
    """Redact query-string runtime/OAuth tokens split across Rich/terminal line wraps in absolute or relative URLs."""
    if (
        not text
        or (("\n" not in text) and ("\\n" not in text))
        or (("://" not in text) and ("?" not in text))
    ):
        return text
    spans: list[tuple[int, int]] = []
    line_cache: dict[int, _WrappedLineIndex] = {}
    last_line_slot: list[_WrappedLineIndex | None] = [None]
    text_has_esc_dq = '\\"' in text
    pos = 0
    n = len(text)
    while pos < n:
        m = _WRAPPED_QUERY_URL_START_RE.search(text, pos)
        if m is None:
            break
        url_spans, end_pos = _scan_wrapped_query_url_secret_spans(
            text,
            m.start(),
            match_end=m.end(),
            line_cache=line_cache,
            last_line_slot=last_line_slot,
            text_has_esc_dq=text_has_esc_dq,
        )
        if url_spans:
            spans.extend(url_spans)
        next_pos = max(end_pos, m.end())
        # Scan ALL nested URL starts inside [m.end(), next_pos) that are not already covered by a secret span.
        nested_pos = m.end()
        while nested_pos < next_pos:
            nested_m = _WRAPPED_QUERY_URL_START_RE.search(text, nested_pos, next_pos)
            if nested_m is None:
                break
            if any(
                s_start <= nested_m.start() < s_end for s_start, s_end in spans
            ):
                nested_pos = nested_m.end()
                continue
            nested_spans, nested_end = _scan_wrapped_query_url_secret_spans(
                text,
                nested_m.start(),
                match_end=nested_m.end(),
                line_cache=line_cache,
                last_line_slot=last_line_slot,
                text_has_esc_dq=text_has_esc_dq,
            )
            if nested_spans:
                spans.extend(nested_spans)
            nested_pos = nested_m.end()
            next_pos = max(next_pos, nested_end)
        pos = next_pos
    if not spans:
        return text
    spans.sort(key=lambda sp: (sp[0], -sp[1]))
    merged: list[tuple[int, int]] = []
    for s_start, s_end in spans:
        if merged and s_start <= merged[-1][1]:
            if s_end > merged[-1][1]:
                merged[-1] = (merged[-1][0], s_end)
        else:
            merged.append((s_start, s_end))
    pieces: list[str] = []
    cursor = 0
    for s_start, s_end in merged:
        pieces.append(text[cursor:s_start])
        pieces.append("[REDACTED]")
        cursor = s_end
    pieces.append(text[cursor:])
    return "".join(pieces)


def _replace_colab_secret(match: re.Match[str]) -> str:
    prefix = next((g for g in match.groups() if g), "")
    return f"{prefix}[REDACTED]"


def _next_nonblank_continues_dict(
    text: str, nl_idx: int, brace_pos: int, *, in_array: bool = False
) -> bool:
    """Return True iff the next non-blank line after *nl_idx* can continue a JSON/Python dict literal."""
    n = len(text)
    j = nl_idx + 1
    while j < n and text[j] in " \t\r\n":
        j += 1
    if j >= n:
        return False
    nxt = text[j]
    if nxt in ('"', "'", "}", "]", ","):
        return True
    p = nl_idx - 1
    while p >= brace_pos and text[p] in " \t\r":
        p -= 1
    prev_ch = text[p] if p >= brace_pos else ""
    if prev_ch == ":" or (in_array and prev_ch in ("[", ",")):
        if nxt in ("{", "["):
            return True
        if _DICT_CONT_PRIMITIVE_RE.match(text, j) is not None:
            return True
    return False


def _find_balanced_brace_end(
    text: str, brace_pos: int, *, quote_delim: str = ""
) -> int:
    """Return exclusive end index of `{...}` starting at *brace_pos*, tracking raw or multi-encoded JSON quotes."""
    n = len(text)
    depth = 0
    bracket_depth = 0
    if quote_delim.endswith('"'):
        k = len(quote_delim) - 1
        if ((k + 1) & k) == 0:
            mod = 2 * (k + 1)
            in_str = False
            for idx in range(brace_pos, n):
                ch = text[idx]
                if ch == '"':
                    bs = 0
                    j = idx - 1
                    while j >= brace_pos and text[j] == "\\":
                        bs += 1
                        j -= 1
                    rem = bs % mod
                    if rem == k:
                        in_str = not in_str
                    elif k > 0 and rem != mod - 1:
                        # Outer-level quote ended a truncated embedded JSON string;
                        # leave the outer delimiter's escape backslashes outside the slice.
                        return idx - rem
                    continue
                if ch in ("\n", "\r"):
                    if in_str or k > 0:
                        return idx
                    if not _next_nonblank_continues_dict(
                        text, idx, brace_pos, in_array=bracket_depth > 0
                    ):
                        return idx
                    continue
                if in_str:
                    continue
                if ch == "[":
                    bracket_depth += 1
                elif ch == "]" and bracket_depth > 0:
                    bracket_depth -= 1
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        return idx + 1
            return n
    in_quote: str | None = None
    esc = False
    for idx in range(brace_pos, n):
        ch = text[idx]
        if ch in ("\n", "\r"):
            if in_quote is not None or not _next_nonblank_continues_dict(
                text, idx, brace_pos, in_array=bracket_depth > 0
            ):
                return idx
            esc = False
            continue
        if in_quote is not None:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == in_quote:
                in_quote = None
            continue
        if esc:
            esc = False
            continue
        if ch == "\\":
            esc = True
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == "[":
            bracket_depth += 1
        elif ch == "]" and bracket_depth > 0:
            bracket_depth -= 1
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return idx + 1
    return n


def _redact_scoped_colab_tokens(text: str) -> str:
    """Redact `"token"` fields inside `runtimeProxyInfo` / `connectionInfo` objects only."""
    if not text:
        return text
    low = text.lower()
    if (
        "runtimeproxyinfo" not in low
        and "runtime_proxy_info" not in low
        and "connectioninfo" not in low
        and "connection_info" not in low
    ):
        return text
    pieces: list[str] = []
    cursor = 0
    pos = 0
    n = len(text)
    while pos < n:
        m = _COLAB_TOKEN_CONTAINER_RE.search(text, pos)
        if m is None:
            break
        brace_pos = m.end() - 1
        quote_delim = m.group(1) or ""
        end_pos = _find_balanced_brace_end(text, brace_pos, quote_delim=quote_delim)
        pieces.append(text[cursor:brace_pos])
        pieces.append(
            _COLAB_SCOPED_TOKEN_RE.sub(_replace_colab_secret, text[brace_pos:end_pos])
        )
        cursor = end_pos
        pos = end_pos
    if cursor == 0 and not pieces:
        return text
    pieces.append(text[cursor:])
    return "".join(pieces)


def _cand_host_after_at(rest: str, at_pos: int) -> str:
    after_at = rest[at_pos + 1 :]
    host_end = len(after_at)
    for delim in ("/", "?", "#", ","):
        d_idx = after_at.find(delim)
        if d_idx != -1 and d_idx < host_end:
            host_end = d_idx
    return after_at[:host_end]


def _extract_host_port_suffix(host: str) -> str:
    """Return the port tail after `:` for *host*, treating bracketed portless IPv6 (`[::1]`) as portless."""
    if not host:
        return ""
    if host.startswith("["):
        if "]:" in host:
            return host.rsplit("]:", 1)[1]
        return ""
    if ":" in host:
        return host.rsplit(":", 1)[1]
    return ""


def _is_valid_port_number(port: str) -> bool:
    """Return True iff *port* is a 1–5 digit TCP port within `0..65535`."""
    return bool(
        port
        and port.isascii()
        and port.isdigit()
        and len(port) <= 5
        and int(port) <= 65535
    )


def _is_query_or_frag_email_userinfo(userinfo: str, authority: str) -> bool:
    """Return True iff *userinfo* ends inside a benign query/fragment email after a valid host[:port]."""
    if not (
        _HOST_LIKE_RE.match(authority)
        or _HOSTPORT_RE.match(authority)
        or _SINGLE_LABEL_HOST_RE.match(authority)
    ):
        return False
    auth_port = _extract_host_port_suffix(authority)
    if auth_port and not _is_valid_port_number(auth_port):
        return False
    if _QUERY_PARAM_BEFORE_AT_RE.search(userinfo):
        return True
    tail = userinfo[len(authority) :]
    return tail.startswith("/") and ("?" in tail or "#" in tail)


def _matches_proxy_host_port(
    cand_host: str, userinfo: str, authority: str, *, strict_proxy: bool = False
) -> bool:
    """Return True iff *cand_host* is a proxy `host:port` (including malformed/overlong ports)."""
    if _HOST_WITH_PORT_RE.match(cand_host):
        return True
    if not _HOST_WITH_ANY_PORT_RE.match(cand_host):
        return False
    host_part, port_part = cand_host.rsplit(":", 1)
    if (
        not port_part
        and not strict_proxy
        and _is_query_or_frag_email_userinfo(userinfo, authority)
    ):
        return False
    if (
        port_part.isdigit()
        or "." in host_part
        or host_part.startswith("[")
        or host_part.rstrip(".").lower() == "localhost"
    ):
        return True
    return strict_proxy or not _is_query_or_frag_email_userinfo(userinfo, authority)


def _redact_proxy_url_core(raw: str, *, strict_proxy: bool = False) -> str:
    """Redact credentials from a single proxy URL token without re-running full secret passes."""
    if not raw or "@" not in raw:
        return raw
    m_scheme = _SCHEME_PREFIX_RE.match(raw)
    if m_scheme is not None:
        auth_start = m_scheme.end()
    elif raw.startswith("://"):
        auth_start = 3
    elif raw.startswith("//"):
        auth_start = 2
    else:
        auth_start = 0
    rest = raw[auth_start:]
    auth_end = len(rest)
    for delim in ("/", "?", "#"):
        idx = rest.find(delim)
        if idx != -1 and idx < auth_end:
            auth_end = idx
    authority = rest[:auth_end]
    if "@" in authority:
        csv_tail = ""
        if not strict_proxy and "," in authority:
            for at_idx, ch in enumerate(authority):
                if ch != "@":
                    continue
                rest_after_at = authority[at_idx + 1 :]
                comma_pos = rest_after_at.find(",")
                if comma_pos <= 0:
                    continue
                cand_host = rest_after_at[:comma_pos]
                after_comma = rest_after_at[comma_pos + 1 :]
                if (
                    _HOST_LIKE_RE.match(cand_host) or _HOSTPORT_RE.match(cand_host)
                ) and (
                    "@" not in after_comma
                    or _EMAIL_LIKE_RE.match(after_comma.split(",", 1)[0])
                ):
                    cut = at_idx + 1 + comma_pos
                    csv_tail = authority[cut:]
                    authority = authority[:cut]
                    break
        userinfo, _sep, hostport = authority.rpartition("@")
        if userinfo and userinfo != "[REDACTED]":
            if not strict_proxy and "," in userinfo:
                if ":" not in userinfo:
                    return raw
                if ":" not in hostport:
                    left_hp, _comma, right_local = userinfo.partition(",")
                    if (
                        _DOTTED_HOSTPORT_RE.match(left_hp)
                        and "," not in right_local
                        and ":" not in right_local
                        and _EMAIL_LIKE_RE.match(f"{right_local}@{hostport}")
                        and not rest[auth_end:].startswith("/")
                    ):
                        return raw
            if "@" in rest[auth_end:]:
                tail_ats = [
                    idx for idx in range(auth_end, len(rest)) if rest[idx] == "@"
                ]
                for at_pos in reversed(tail_ats):
                    cand_userinfo = rest[:at_pos]
                    if not strict_proxy and ":" not in cand_userinfo:
                        continue
                    after_first_at = cand_userinfo[len(userinfo) + 1 :]
                    cand_host = _cand_host_after_at(rest, at_pos)
                    if _HOST_WITH_PORT_RE.match(hostport):
                        if not _is_explicit_proxy_hostport(cand_host):
                            continue
                        if (
                            not strict_proxy
                            and _is_query_or_frag_email_userinfo(
                                after_first_at, hostport
                            )
                            and _QUERY_PARAM_BEFORE_AT_RE.search(after_first_at)
                        ):
                            continue
                    if _matches_proxy_host_port(
                        cand_host,
                        after_first_at,
                        hostport,
                        strict_proxy=strict_proxy,
                    ):
                        return f"{raw[:auth_start]}[REDACTED]{rest[at_pos:]}"
                hostport_port = _extract_host_port_suffix(hostport)
                hostport_is_valid_hostport = bool(
                    _HOST_WITH_PORT_RE.match(hostport)
                ) and (not hostport_port or _is_valid_port_number(hostport_port))
                if not hostport_is_valid_hostport:
                    for at_pos in reversed(tail_ats):
                        cand_userinfo = rest[:at_pos]
                        if not strict_proxy and ":" not in cand_userinfo:
                            continue
                        after_first_at = cand_userinfo[len(userinfo) + 1 :]
                        if _is_query_or_frag_email_userinfo(after_first_at, hostport):
                            continue
                        cand_host = _cand_host_after_at(rest, at_pos)
                        if _HOST_LIKE_RE.match(
                            cand_host
                        ) or _SINGLE_LABEL_HOST_RE.match(cand_host):
                            return f"{raw[:auth_start]}[REDACTED]{rest[at_pos:]}"
            return f"{raw[:auth_start]}[REDACTED]@{hostport}{csv_tail}{rest[auth_end:]}"
    elif "@" in rest:
        # Two-pass fallback for unescaped `/`, `?`, or `#` inside proxy userinfo before `@host[:port]`.
        at_positions = [idx for idx, ch in enumerate(rest) if ch == "@"]
        # Pass 1: scan right-to-left for an explicit `@host:port` (including malformed ports).
        for at_pos in reversed(at_positions):
            userinfo = rest[:at_pos]
            if (
                not userinfo
                or userinfo == "[REDACTED]"
                or (not strict_proxy and ":" not in userinfo)
            ):
                continue
            if (
                not strict_proxy
                and _is_query_or_frag_email_userinfo(userinfo, authority)
                and _QUERY_PARAM_BEFORE_AT_RE.search(userinfo)
                and (
                    _HOST_LIKE_RE.match(authority)
                    or _DOTTED_HOSTPORT_RE.match(authority)
                    or _SINGLE_LABEL_HOST_RE.match(authority)
                )
            ):
                continue
            if _matches_proxy_host_port(
                _cand_host_after_at(rest, at_pos),
                userinfo,
                authority,
                strict_proxy=strict_proxy,
            ):
                return f"{raw[:auth_start]}[REDACTED]{rest[at_pos:]}"
        # Pass 2: portless `@host` (dotted or single-label) excluding benign query/fragment emails.
        for at_pos in reversed(at_positions):
            userinfo = rest[:at_pos]
            if (
                not userinfo
                or userinfo == "[REDACTED]"
                or (not strict_proxy and ":" not in userinfo)
                or _is_query_or_frag_email_userinfo(userinfo, authority)
            ):
                continue
            cand_host = _cand_host_after_at(rest, at_pos)
            if _HOST_LIKE_RE.match(cand_host) or _SINGLE_LABEL_HOST_RE.match(cand_host):
                if (
                    not strict_proxy
                    and "," in userinfo
                    and _DOTTED_HOSTPORT_RE.match(authority)
                ):
                    _pre_c, _comma, right_local = userinfo.rpartition(",")
                    if (
                        ":" not in right_local
                        and _EMAIL_LIKE_RE.match(f"{right_local}@{cand_host}")
                        and not rest[at_pos + 1 + len(cand_host) :].startswith("/")
                    ):
                        continue
                return f"{raw[:auth_start]}[REDACTED]{rest[at_pos:]}"
    return raw


def _strip_leading_url_quotes(token: str) -> str:
    """Strip leading plain or backslash-escaped quotes from a URL candidate token."""
    out = token
    while out:
        if out.startswith(("\\'", '\\"')):
            out = out[2:]
        elif out[0] in ("'", '"'):
            out = out[1:]
        else:
            break
    return out


def _strip_url_candidate_affixes(token: str) -> tuple[str, str, str, str]:
    """Return `(quote_l, core, trail, quote_r)` for a URL candidate token."""
    quote_l = ""
    quote_r = ""
    inner = token
    if len(inner) >= 4 and inner[:2] in ("\\'", '\\"') and inner[-2:] == inner[:2]:
        quote_l = quote_r = inner[:2]
        inner = inner[2:-2]
    elif len(inner) >= 2 and inner[:2] in ("\\'", '\\"'):
        quote_l = inner[:2]
        inner = inner[2:]
    elif len(inner) >= 2 and inner[0] in ("'", '"') and inner[-1] == inner[0]:
        quote_l = quote_r = inner[0]
        inner = inner[1:-1]
    elif inner and inner[0] in ("'", '"'):
        quote_l = inner[0]
        inner = inner[1:]
    core = inner
    while core:
        if len(core) >= 2 and core[-2:] in ("\\'", '\\"'):
            core = core[:-2]
        elif core[-1] in ".,:;!?)>}'\"":
            core = core[:-1]
        elif core[-1] == "]" and core.count("[") < core.count("]"):
            core = core[:-1]
        else:
            break
    trail = inner[len(core) :]
    return quote_l, core, trail, quote_r


def _join_url_parts(segs: Sequence[str], seps: Sequence[str], count: int) -> str:
    """Rejoin *count* whitespace/newline-split URL segments, preserving horizontal spaces."""
    if count <= 0:
        return ""
    out = [segs[0]]
    for i in range(count - 1):
        sep = seps[i]
        out.append(" " if (" " in sep or "\t" in sep) else "")
        out.append(segs[i + 1])
    return "".join(out)


def _is_explicit_proxy_hostport(cand_host: str) -> bool:
    """Return True iff *cand_host* is an explicit proxy `host:port` (never portless host/email/metric)."""
    if not cand_host or ":" not in cand_host:
        return False
    if _DOTTED_HOSTPORT_RE.match(cand_host):
        return True
    if cand_host.startswith("[") and _HOST_WITH_PORT_RE.match(cand_host):
        return True
    if not _HOST_WITH_ANY_PORT_RE.match(cand_host):
        return False
    host_part, port_part = cand_host.rsplit(":", 1)
    if (
        "." in host_part
        or host_part.startswith("[")
        or host_part.rstrip(".").lower() == "localhost"
    ):
        return True
    return bool(
        port_part.isdigit()
        and _SINGLE_LABEL_HOST_RE.match(host_part)
        and not host_part.rstrip(".").isdigit()
    )


def _is_numeric_explicit_proxy_hostport(cand_host: str) -> bool:
    """Return True iff *cand_host* is an explicit proxy `host:port` with an ASCII-numeric port."""
    if not _is_explicit_proxy_hostport(cand_host):
        return False
    port_s = _extract_host_port_suffix(cand_host)
    return bool(port_s and port_s.isascii() and port_s.isdigit())


def _is_portless_dotted_host(cand_host: str) -> bool:
    """Return True iff *cand_host* is a portless dotted/localhost/IPv6 host."""
    is_portless = (
        cand_host.endswith("]") if cand_host.startswith("[") else (":" not in cand_host)
    )
    return bool(cand_host and is_portless and _HOST_LIKE_RE.match(cand_host))


def _find_proxy_host_after_at(
    rest: str,
    *,
    host_match: Callable[[str], bool],
    min_at_pos: int = 0,
    min_host_end: int = 0,
    skip_query_frag_email: bool = False,
) -> tuple[int, str]:
    """Return `(at_pos, cand_host)` for the effective proxy `@host[:port]` in *rest*, ignoring query/frag `@`."""
    if "@" not in rest:
        return -1, ""
    auth_end = len(rest)
    for delim in ("/", "?", "#"):
        idx = rest.find(delim)
        if idx != -1 and idx < auth_end:
            auth_end = idx
    auth_str = rest[:auth_end]
    auth_host = auth_str.rpartition("@")[2] if "@" in auth_str else auth_str
    auth_host_start = auth_str.rfind("@") + 1 if "@" in auth_str else 0
    if auth_end < len(rest):
        for at_pos in range(len(rest) - 1, max(auth_end, min_at_pos) - 1, -1):
            if rest[at_pos] != "@":
                continue
            cand_host = _cand_host_after_at(rest, at_pos)
            if at_pos + 1 + len(cand_host) <= min_host_end:
                continue
            if skip_query_frag_email and _is_query_or_frag_email_userinfo(
                rest[auth_host_start:at_pos], auth_host
            ):
                continue
            if host_match(cand_host):
                return at_pos, cand_host
    if min_at_pos < auth_end:
        auth_at = rest.rfind("@", min_at_pos, auth_end)
        if auth_at != -1:
            cand_host = _cand_host_after_at(rest, auth_at)
            if auth_at + 1 + len(cand_host) > min_host_end and host_match(cand_host):
                return auth_at, cand_host
    return -1, ""


def _extract_proxy_at_host(
    core: str, *, allow_query_path_at: bool = True
) -> tuple[str, str]:
    """Return `(before_at, cand_host)` for the proxy authority `@` in *core*, ignoring query/frag `@`."""
    auth_part = re.split(r"[/?#]", core, maxsplit=1)[0]
    if allow_query_path_at and len(auth_part) < len(core):
        for at_pos in range(len(core) - 1, len(auth_part) - 1, -1):
            if core[at_pos] != "@":
                continue
            cand_host = _cand_host_after_at(core, at_pos)
            port_s = _extract_host_port_suffix(cand_host)
            if (
                port_s
                and port_s.isascii()
                and port_s.isdigit()
                and _is_explicit_proxy_hostport(cand_host)
            ):
                return core[:at_pos], cand_host
    if "@" in auth_part:
        before_at, _sep, after_at = auth_part.rpartition("@")
        return before_at, after_at
    if not allow_query_path_at and len(auth_part) < len(core):
        return "", ""
    before_at, _sep, after_at = core.rpartition("@")
    return before_at, re.split(r"[/?#]", after_at, maxsplit=1)[0]


def _joined_ends_with_explicit_proxy_hostport(
    joined_core: str,
    *,
    min_at_pos: int = 0,
    min_host_end: int = 0,
    require_numeric_port: bool = False,
) -> bool:
    """Return True iff *joined_core* ends in an explicit proxy `@host:port` (never portless host/email/metric)."""
    m_pfx = _PROXY_SCHEME_PREFIX_RE.match(joined_core)
    if m_pfx is None:
        return False
    rest = joined_core[m_pfx.end() :]
    matcher = (
        _is_numeric_explicit_proxy_hostport
        if require_numeric_port
        else _is_explicit_proxy_hostport
    )
    at_pos, cand_host = _find_proxy_host_after_at(
        rest,
        host_match=matcher,
        min_at_pos=min_at_pos,
        min_host_end=min_host_end,
    )
    if at_pos == -1:
        return False
    if not require_numeric_port:
        port_s = _extract_host_port_suffix(cand_host)
        if port_s and not (port_s.isascii() and port_s.isdigit()):
            after_host = rest[at_pos + 1 + len(cand_host) :]
            if after_host.startswith("/"):
                return False
    auth_end = len(rest)
    for delim in ("/", "?", "#"):
        idx = rest.find(delim)
        if idx != -1 and idx < auth_end:
            auth_end = idx
    return _matches_proxy_host_port(cand_host, rest[:at_pos], rest[:auth_end])


def _is_dotted_proxy_hostport(cand_host: str) -> bool:
    """Return True iff *cand_host* is an explicit dotted/localhost/IPv6 `host:port` (excluding numeric version tags like `v1.0:10`)."""
    if not _is_explicit_proxy_hostport(cand_host):
        return False
    port_s = _extract_host_port_suffix(cand_host)
    if not (port_s and port_s.isascii() and port_s.isdigit()):
        return False
    if cand_host.startswith("["):
        return True
    host_part = cand_host.rsplit(":", 1)[0].rstrip(".")
    if host_part.lower() == "localhost":
        return True
    if "." not in host_part:
        return False
    if _IPV4_RE.match(host_part):
        return True
    return not host_part.rsplit(".", 1)[1].isdigit()


def _joined_ends_with_dotted_proxy_hostport(
    joined_core: str, *, min_at_pos: int = 0, min_host_end: int = 0
) -> bool:
    """Return True iff *joined_core* ends in an explicit dotted/localhost/IPv6 `@host:port`."""
    m_pfx = _PROXY_SCHEME_PREFIX_RE.match(joined_core)
    if m_pfx is None:
        return False
    rest = joined_core[m_pfx.end() :]
    at_pos, _cand_host = _find_proxy_host_after_at(
        rest,
        host_match=_is_dotted_proxy_hostport,
        min_at_pos=min_at_pos,
        min_host_end=min_host_end,
    )
    return at_pos != -1


def _joined_ends_with_portless_dotted_proxy(
    joined_core: str, *, min_at_pos: int = 0, min_host_end: int = 0
) -> bool:
    """Return True iff *joined_core* ends in a portless dotted/localhost/IPv6 `@host`."""
    m_pfx = _PROXY_SCHEME_PREFIX_RE.match(joined_core)
    if m_pfx is None:
        return False
    rest = joined_core[m_pfx.end() :]
    at_pos, _cand_host = _find_proxy_host_after_at(
        rest,
        host_match=_is_portless_dotted_host,
        min_at_pos=min_at_pos,
        min_host_end=min_host_end,
        skip_query_frag_email=True,
    )
    return at_pos != -1


def _iter_continuation_word_groups(
    segs: Sequence[str], seps: Sequence[str] | None = None
) -> list[list[str]]:
    """Group newline-wrapped continuation segments into space-separated word groups."""
    if not segs:
        return []
    if seps is None:
        return [list(segs)]
    groups: list[list[str]] = [[segs[0]]]
    for idx in range(len(segs) - 1):
        sep = seps[idx] if idx < len(seps) else ""
        if " " in sep or "\t" in sep:
            groups.append([segs[idx + 1]])
        else:
            groups[-1].append(segs[idx + 1])
    return groups


def _split_continuation_words(
    segs: Sequence[str], seps: Sequence[str] | None = None
) -> list[str]:
    """Collapse newline-wrapped continuation segments into space-separated words."""
    return ["".join(group) for group in _iter_continuation_word_groups(segs, seps)]


def _is_condition_or_scheme_kv_word(word: str) -> bool:
    """Return True iff *word* is a `condition=...` tag or a KV whose value starts with a URI scheme."""
    if not _KV_TOKEN_RE.match(word):
        return False
    _ql, core, _tr, _qr = _strip_url_candidate_affixes(word)
    kv_key, _eq, kv_val = core.partition("=")
    return kv_key.lower() == "condition" or bool(_SCHEME_PREFIX_RE.match(kv_val))


def _has_intermediate_scalar_metric(
    segs: Sequence[str], seps: Sequence[str] | None = None
) -> bool:
    """Return True iff *segs* contains an ML scalar metric (`key:val` or `key: val`) across continuations."""
    if not segs:
        return False
    for idx, seg in enumerate(segs):
        _ql, seg_core, _tr, _qr = _strip_url_candidate_affixes(seg)
        if idx < len(segs) - 1 and _COLON_METRIC_RE.match(seg_core):
            return True
        if _FLOAT_COLON_METRIC_RE.match(seg_core):
            return True
        if (
            seps is not None
            and idx < len(segs) - 1
            and idx < len(seps)
            and (" " in seps[idx] or "\t" in seps[idx])
            and _COLON_KEY_RE.match(seg)
            and _SCALAR_NUM_RE.match(segs[idx + 1])
        ):
            return True
        if (
            seps is not None
            and idx < len(segs) - 1
            and idx < len(seps)
            and (" " in seps[idx] or "\t" in seps[idx])
            and _COLON_KEY_RE.match(f"{seg}:")
        ):
            nxt = segs[idx + 1]
            if (
                nxt == ":"
                and idx + 2 < len(segs)
                and idx + 1 < len(seps)
                and (" " in seps[idx + 1] or "\t" in seps[idx + 1])
                and _SCALAR_NUM_RE.match(segs[idx + 2])
            ):
                return True
            if nxt.startswith(":") and len(nxt) > 1 and _SCALAR_NUM_RE.match(nxt[1:]):
                return True
    return False


def _is_forbidden_kv_token(word: str, *, allow_quotes: bool = False) -> bool:
    """Return True iff *word* is a KV metric/config token (not a `=`-containing proxy password tail)."""
    if not _KV_TOKEN_RE.match(word):
        return False
    _ql, core, _tr, _qr = _strip_url_candidate_affixes(word)
    kv_key, _eq, kv_val = core.partition("=")
    if kv_key.lower() == "condition" or _SCHEME_PREFIX_RE.match(kv_val):
        return True
    if "@" in core:
        before_at, cand_host = _extract_proxy_at_host(
            core, allow_query_path_at=allow_quotes
        )
        if not cand_host:
            return True
        port_s = _extract_host_port_suffix(cand_host)
        if (
            port_s
            and port_s.isascii()
            and port_s.isdigit()
            and _is_explicit_proxy_hostport(cand_host)
        ):
            return False
        if (
            allow_quotes
            and port_s
            and "/" not in core[len(before_at) + 1 :]
            and _is_explicit_proxy_hostport(cand_host)
        ):
            return False
        if before_at.endswith("=") and _HOST_LIKE_RE.match(cand_host):
            return False
    return True


def _has_forbidden_kv_continuation(
    segs: Sequence[str],
    seps: Sequence[str] | None = None,
    *,
    allow_quotes: bool = False,
) -> bool:
    for group in _iter_continuation_word_groups(segs, seps):
        if _is_forbidden_kv_token("".join(group), allow_quotes=allow_quotes):
            return True
        for idx, seg in enumerate(group):
            if not _is_forbidden_kv_token(seg, allow_quotes=allow_quotes):
                continue
            tail_segs = group[idx + 1 :]
            if not tail_segs:
                return True
            if any(_KV_TOKEN_RE.match(t) for t in tail_segs):
                return True
            if _is_forbidden_kv_token("".join(group[idx:]), allow_quotes=allow_quotes):
                return True
            if "@" not in seg and not (
                seg.endswith("=") and tail_segs[0].startswith("@")
            ):
                _sub_ql, sub_core, _sub_tr, _sub_qr = _strip_url_candidate_affixes(
                    "".join(group[idx:])
                )
                sub_cand_host = (
                    _extract_proxy_at_host(sub_core, allow_query_path_at=allow_quotes)[1]
                    if "@" in sub_core
                    else ""
                )
                if not (
                    _is_dotted_proxy_hostport(sub_cand_host)
                    and not _has_forbidden_email_continuation(
                        tail_segs, allow_quotes=allow_quotes
                    )
                ):
                    return True
    return False


def _has_forbidden_email_continuation(
    segs: Sequence[str],
    seps: Sequence[str] | None = None,
    *,
    allow_quotes: bool = False,
) -> bool:
    for group in _iter_continuation_word_groups(segs, seps):
        _ql, word_core, _tr, _qr = _strip_url_candidate_affixes("".join(group))
        if _EMAIL_LIKE_RE.match(word_core):
            return True
        for idx, seg in enumerate(group):
            _sql, seg_core, _str, _sqr = _strip_url_candidate_affixes(seg)
            if not _EMAIL_LIKE_RE.match(seg_core):
                continue
            tail_segs = group[idx + 1 :]
            if not tail_segs:
                return True
            tail = "".join(tail_segs)
            auth_tail = re.split(r"[/?#]", tail, maxsplit=1)[0]
            has_auth_kv = False
            for t in tail_segs:
                m_delim = re.search(r"[/?#]", t)
                t_head = t[: m_delim.start()] if m_delim is not None else t
                if t_head and _KV_TOKEN_RE.match(t_head):
                    has_auth_kv = True
                    break
                if m_delim is not None:
                    break
            if "=" in auth_tail or has_auth_kv:
                return True
            _sub_ql, sub_core, _sub_tr, _sub_qr = _strip_url_candidate_affixes(
                "".join(group[idx:])
            )
            sub_auth = re.split(r"[/?#]", sub_core, maxsplit=1)[0]
            cand_host = sub_auth.rpartition("@")[2]
            if "@" in auth_tail:
                if not (allow_quotes and _is_dotted_proxy_hostport(cand_host)):
                    return True
            elif not _is_explicit_proxy_hostport(cand_host):
                return True
    return False


def _has_forbidden_continuation_token(
    segs: Sequence[str],
    seps: Sequence[str] | None = None,
    *,
    allow_quotes: bool = False,
) -> bool:
    return _has_forbidden_kv_continuation(
        segs, seps, allow_quotes=allow_quotes
    ) or _has_forbidden_email_continuation(segs, seps, allow_quotes=allow_quotes)


def _is_incomplete_at_host_url(seg: str, *, allow_quotes: bool = False) -> bool:
    """Return True iff *seg* is an `@`-containing cred prefix whose apparent host is incomplete."""
    if allow_quotes:
        _ql, s0_core, _tr, _qr = _strip_url_candidate_affixes(seg)
    else:
        s0_core = seg.rstrip(".,:;!?")
    m_pfx = _PROXY_SCHEME_PREFIX_RE.match(s0_core)
    if m_pfx is None or "@" not in s0_core:
        return False
    s0_red = _redact_proxy_url_core(s0_core)
    if s0_red == s0_core:
        return False
    s0_rest = s0_core[m_pfx.end() :]
    s0_auth = re.split(r"[/?#]", s0_rest, maxsplit=1)[0]
    if ":" not in s0_auth or any(ch in s0_rest for ch in ("/", "?", "#")):
        return False
    s0_red_rest = s0_red[m_pfx.end() :]
    s0_at = s0_red_rest.find("@")
    s0_host = _cand_host_after_at(s0_red_rest, s0_at) if s0_at != -1 else ""
    if not s0_host:
        return False
    s0_port = _extract_host_port_suffix(s0_host)
    if s0_port:
        return not _is_valid_port_number(s0_port)
    return not (
        _HOST_LIKE_RE.match(s0_host)
        or _HOST_WITH_PORT_RE.match(s0_host)
        or _HOST_WITH_ANY_PORT_RE.match(s0_host)
    )


def _midword_port_tail(
    segs: Sequence[str], seps: Sequence[str] | None, end_idx: int
) -> tuple[list[str], list[str]]:
    """Return consecutive pure-newline (mid-word) segments after *end_idx* that finish a `:port`."""
    tail_segs: list[str] = []
    tail_seps: list[str] = []
    j = end_idx
    while j + 1 < len(segs):
        sep = seps[j] if seps is not None else "\n"
        if ("\n" not in sep and "\\n" not in sep) or " " in sep or "\t" in sep:
            break
        nxt = segs[j + 1]
        if not nxt:
            break
        tail_segs.append(nxt)
        tail_seps.append(sep)
        j += 1
        if ":" in nxt or "@" in nxt:
            while j + 1 < len(segs):
                sep2 = seps[j] if seps is not None else "\n"
                if (
                    ("\n" in sep2 or "\\n" in sep2)
                    and " " not in sep2
                    and "\t" not in sep2
                    and segs[j + 1][:1].isdigit()
                ):
                    tail_segs.append(segs[j + 1])
                    tail_seps.append(sep2)
                    j += 1
                else:
                    break
            break
    if not tail_segs:
        return [], []
    joined_tail = "".join(tail_segs)
    if (
        ":" in joined_tail
        or (segs[end_idx].endswith(":") and tail_segs[0][:1].isdigit())
    ) and not _KV_TOKEN_RE.match(tail_segs[0]):
        return tail_segs, tail_seps
    return [], []


def _is_complete_url_refusing_join(
    first_seg: str,
    next_segs: Sequence[str],
    joined_core: str,
    *,
    next_seps: Sequence[str] | None = None,
    lead_sep: str = "\n",
    allow_quotes: bool = False,
) -> bool:
    """Unified complete-URL guard preventing unrelated log/metric lines from merging onto a complete URL."""
    if allow_quotes:
        _ql, s0_core, s0_trail, _qr = _strip_url_candidate_affixes(first_seg)
    else:
        s0_core = first_seg.rstrip(".,:;!?")
        s0_trail = first_seg[len(s0_core) :]
    has_kv_next = _has_forbidden_kv_continuation(
        next_segs, next_seps, allow_quotes=allow_quotes
    )
    has_scalar_metric = _has_intermediate_scalar_metric(next_segs, next_seps)
    m_pfx = _PROXY_SCHEME_PREFIX_RE.match(s0_core)
    if m_pfx is None:
        ends_explicit_proxy = _joined_ends_with_explicit_proxy_hostport(
            joined_core, require_numeric_port=not allow_quotes
        )
        return bool(has_scalar_metric or (has_kv_next and not ends_explicit_proxy))
    first_rest = s0_core[m_pfx.end() :]
    first_auth = re.split(r"[/?#]", first_rest, maxsplit=1)[0]
    has_at_in_next = any("@" in seg for seg in next_segs)
    first_has_delim = any(ch in first_rest for ch in ("/", "?", "#"))
    lead_is_space_free = " " not in lead_sep and "\t" not in lead_sep
    cont_is_space_free = lead_is_space_free and (
        next_seps is None
        or not any(" " in sep or "\t" in sep for sep in next_seps)
    )
    if "@" in s0_core and has_at_in_next:
        min_at_pos = len(first_rest)
        min_host_end = 0
    elif "@" in s0_core and first_has_delim:
        if cont_is_space_free:
            min_at_pos = len(first_auth)
            min_host_end = len(first_rest) + len(s0_trail)
        else:
            min_at_pos = len(first_rest)
            min_host_end = 0
    else:
        min_at_pos = 0
        min_host_end = 0
    ends_explicit_proxy = _joined_ends_with_explicit_proxy_hostport(
        joined_core, min_at_pos=min_at_pos, min_host_end=min_host_end
    )
    ends_numeric_explicit_proxy = _joined_ends_with_explicit_proxy_hostport(
        joined_core,
        min_at_pos=min_at_pos,
        min_host_end=min_host_end,
        require_numeric_port=True,
    )
    ends_allowed_proxy = (
        ends_explicit_proxy if allow_quotes else ends_numeric_explicit_proxy
    )
    ends_portless_dotted = _joined_ends_with_portless_dotted_proxy(
        joined_core, min_at_pos=min_at_pos, min_host_end=min_host_end
    )
    s0_is_incomplete_cred_prefix = (
        "@" not in s0_core
        and ":" in first_auth
        and not _HOST_LIKE_RE.match(first_auth)
        and not _HOSTPORT_RE.match(first_auth)
    )
    if (
        has_kv_next
        and not ends_allowed_proxy
        and not (s0_is_incomplete_cred_prefix and ends_portless_dotted)
    ):
        return True
    has_email_next = _has_forbidden_email_continuation(
        next_segs, next_seps, allow_quotes=allow_quotes
    )
    has_forbidden_next = has_kv_next or has_email_next
    next_words = (*next_segs, *_split_continuation_words(next_segs, next_seps))
    next_has_raw_kv = any(_KV_TOKEN_RE.match(tok) for tok in next_words)
    next_has_condition_or_scheme_kv = any(
        _is_condition_or_scheme_kv_word(tok) for tok in next_words
    )
    ends_dotted_proxy = _joined_ends_with_dotted_proxy_hostport(
        joined_core, min_at_pos=min_at_pos, min_host_end=min_host_end
    )
    if "@" in s0_core:
        if first_auth.startswith("[REDACTED]@"):
            return True
        if "," in first_auth and not has_at_in_next:
            left_csv, _c, right_csv = first_auth.partition(",")
            if (
                _HOST_LIKE_RE.match(left_csv) or _DOTTED_HOSTPORT_RE.match(left_csv)
            ) and _EMAIL_LIKE_RE.match(right_csv):
                return True
        s0_red = _redact_proxy_url_core(s0_core)
        if s0_red != s0_core:
            s0_red_rest = s0_red[m_pfx.end() :]
            s0_at = s0_red_rest.find("@")
            s0_host = _cand_host_after_at(s0_red_rest, s0_at) if s0_at != -1 else ""
            s0_has_cred_colon = ":" in first_auth.rpartition("@")[0]
            s0_has_path = any(ch in first_rest for ch in ("/", "?", "#"))
            s0_port = _extract_host_port_suffix(s0_host)
            s0_has_post_at_colon = bool(s0_port)
            s0_port_invalid = bool(s0_port and not _is_valid_port_number(s0_port))
            s0_has_invalid_port_tail = bool(not s0_has_path and s0_port_invalid)
            s0_is_incomplete_host = bool(
                s0_has_invalid_port_tail
                or (
                    not s0_has_path
                    and s0_host
                    and not _HOST_LIKE_RE.match(s0_host)
                    and not _HOST_WITH_PORT_RE.match(s0_host)
                    and not _HOST_WITH_ANY_PORT_RE.match(s0_host)
                )
            )
            s0_looks_complete_host = bool(
                not s0_port_invalid
                and (
                    s0_has_path
                    or _HOST_LIKE_RE.match(s0_host)
                    or _HOST_WITH_PORT_RE.match(s0_host)
                )
            )
            has_standalone_kv_seg = any(
                _KV_TOKEN_RE.match(seg)
                and "@" not in seg
                and not (
                    allow_quotes
                    and ends_dotted_proxy
                    and not _KV_SCALAR_METRIC_RE.match(seg)
                    and not _is_condition_or_scheme_kv_word(seg)
                    and any("@" in g_seg for g_seg in grp)
                )
                for grp in _iter_continuation_word_groups(next_segs, next_seps)
                for seg in grp
            )
            has_blocking_kv = has_kv_next or (
                has_standalone_kv_seg and not s0_is_incomplete_host
            )
            cont_before_last_at = (
                _extract_proxy_at_host("".join(next_segs))[0] if has_at_in_next else ""
            )
            first_space_idx = (
                next(
                    (
                        i
                        for i, sep in enumerate(next_seps)
                        if " " in sep or "\t" in sep
                    ),
                    -1,
                )
                if next_seps is not None
                else -1
            )
            has_colon_before_space = bool(
                s0_trail.startswith(":")
                or (
                    first_space_idx != -1
                    and ":" in "".join(next_segs[: first_space_idx + 1])
                )
            )
            _ep_at, _ep_host = _find_proxy_host_after_at(
                joined_core[m_pfx.end() :],
                host_match=(
                    _is_explicit_proxy_hostport
                    if allow_quotes
                    else _is_numeric_explicit_proxy_hostport
                ),
                min_at_pos=min_at_pos,
                min_host_end=min_host_end,
            )
            _ep_port = _extract_host_port_suffix(_ep_host) if _ep_at != -1 else ""
            ends_invalid_port_proxy = bool(
                _ep_port and not _is_valid_port_number(_ep_port)
            )
            can_extend_wrapped_email_user = bool(
                not s0_has_cred_colon
                and not s0_has_path
                and not s0_port
                and ":" not in s0_host
                and has_at_in_next
                and lead_is_space_free
                and (":" in cont_before_last_at or s0_trail.startswith(":"))
                and not has_forbidden_next
                and not has_scalar_metric
                and (
                    (
                        cont_is_space_free
                        and (ends_allowed_proxy or ends_portless_dotted)
                        and (
                            not next_has_raw_kv
                            or (s0_trail.startswith(":") and ends_dotted_proxy)
                        )
                    )
                    or (
                        allow_quotes
                        and has_colon_before_space
                        and ends_dotted_proxy
                        and not next_has_raw_kv
                    )
                )
            )
            can_extend_at_in_password = bool(
                has_at_in_next
                and not has_scalar_metric
                and (
                    can_extend_wrapped_email_user
                    or (
                        (
                            s0_has_cred_colon
                            or s0_has_post_at_colon
                            or s0_has_invalid_port_tail
                        )
                        and (
                            (
                                ends_allowed_proxy
                                and not has_email_next
                                and (
                                    not has_blocking_kv
                                    or (allow_quotes and s0_is_incomplete_host)
                                )
                                and (
                                    not s0_looks_complete_host
                                    or (
                                        not next_has_raw_kv
                                        and (
                                            ends_dotted_proxy
                                            or (not s0_port and not s0_has_path)
                                            or not s0_has_cred_colon
                                            or ends_invalid_port_proxy
                                        )
                                    )
                                    or (
                                        not next_has_condition_or_scheme_kv
                                        and s0_has_cred_colon
                                        and not s0_port
                                        and not s0_has_path
                                        and (
                                            ends_dotted_proxy
                                            or (
                                                allow_quotes
                                                and ends_numeric_explicit_proxy
                                            )
                                        )
                                    )
                                )
                            )
                            or (
                                not has_blocking_kv
                                and not _has_forbidden_email_continuation(
                                    next_segs[:-1],
                                    next_seps[:-1] if next_seps is not None else None,
                                    allow_quotes=allow_quotes,
                                )
                                and s0_has_invalid_port_tail
                                and ends_portless_dotted
                            )
                        )
                    )
                )
            )
            first_after_auth = first_rest[len(first_auth) :] + s0_trail
            next_joined = "".join(next_segs)
            next_joined_core = (
                _strip_url_candidate_affixes(next_joined)[1]
                if allow_quotes
                else next_joined.rstrip(".,:;!?")
            )
            s0_last_at_host = _cand_host_after_at(s0_core, s0_core.rfind("@"))
            s0_ends_numeric_hostport = bool(
                s0_last_at_host
                and _is_numeric_explicit_proxy_hostport(s0_last_at_host)
            )
            cont_is_pure_port_digits = bool(
                s0_ends_numeric_hostport
                and s0_core.endswith(f"@{s0_last_at_host}")
                and not s0_trail
                and next_joined_core.isascii()
                and next_joined_core.isdigit()
            )
            has_colon_key_next = any(_COLON_KEY_RE.match(seg) for seg in next_segs)
            can_extend_boundary_at = bool(
                not has_at_in_next
                and s0_has_path
                and cont_is_space_free
                and not has_colon_key_next
                and (not s0_ends_numeric_hostport or cont_is_pure_port_digits)
                and (
                    s0_has_cred_colon
                    or s0_has_post_at_colon
                    or s0_has_invalid_port_tail
                )
                and not has_forbidden_next
                and not has_scalar_metric
                and (
                    ends_allowed_proxy
                    or (
                        ends_portless_dotted
                        and (
                            s0_core.endswith("@")
                            or (
                                s0_trail == "."
                                and "@" in first_rest[len(first_auth) :]
                            )
                            or bool(
                                re.search(r"@\[[0-9A-Fa-f:.]*$", first_after_auth)
                            )
                        )
                    )
                )
            )
            next_port_tail = (
                next_joined[1:].rstrip(".,:;!?)>}'\"\\")
                if next_joined.startswith(":")
                else ""
            )
            can_extend_port_tail = bool(
                not has_at_in_next
                and not s0_port
                and not s0_has_path
                and cont_is_space_free
                and next_port_tail.isdigit()
                and _is_explicit_proxy_hostport(f"{s0_host}:{next_port_tail}")
            )
            if (
                not can_extend_at_in_password
                and not can_extend_boundary_at
                and not can_extend_port_tail
                and (
                    _HOST_LIKE_RE.match(s0_host)
                    or _HOST_WITH_PORT_RE.match(s0_host)
                    or _HOST_WITH_ANY_PORT_RE.match(s0_host)
                    or has_forbidden_next
                    or has_scalar_metric
                    or not ends_allowed_proxy
                )
            ):
                return True
    if "@" not in s0_core and (
        _HOST_LIKE_RE.match(first_auth) or _HOSTPORT_RE.match(first_auth)
    ):
        if has_forbidden_next or has_scalar_metric:
            return True
        joined_rest = joined_core[m_pfx.end() :]
        joined_at, joined_cand_host = _find_proxy_host_after_at(
            joined_rest,
            host_match=_is_portless_dotted_host,
            min_at_pos=min_at_pos,
            min_host_end=min_host_end,
            skip_query_frag_email=True,
        )
        ends_ipv6_proxy = bool(
            ends_portless_dotted
            and joined_at != -1
            and joined_cand_host.startswith("[")
        )
        if not ends_allowed_proxy and not (
            ends_ipv6_proxy
            and not _HOST_LIKE_RE.match(first_auth)
            and not _DOTTED_HOSTPORT_RE.match(first_auth)
        ):
            return True
        first_has_path = any(ch in first_rest for ch in ("/", "?", "#"))
        if next_has_raw_kv and (
            next_has_condition_or_scheme_kv
            or first_has_path
            or (
                (
                    _HOST_LIKE_RE.match(first_auth)
                    or _HOSTPORT_RE.match(first_auth)
                    or _DOTTED_HOSTPORT_RE.match(first_auth)
                )
                and not ends_dotted_proxy
            )
        ):
            return True
    return False


def _try_redact_failed_parse_candidate(joined: str) -> str | None:
    """Attempt to redact a single or wrapped proxy URL from a `Failed to parse:` body."""
    quote_l, core, trail, quote_r = _strip_url_candidate_affixes(joined)
    if not core or "@" not in core or not _PROXY_SCHEME_PREFIX_RE.match(core):
        return None
    redacted_core = _redact_proxy_url_core(core)
    if redacted_core == core:
        return None
    return quote_l + redacted_core + trail + quote_r


def _replace_urllib3_failed_parse_url(match: re.Match[str]) -> str:
    """Rejoin and redact `urllib3` `Failed to parse: <url>` bodies (including Rich-wrapped & space passwords)."""
    prefix = match.group(1)
    raw_body = match.group(2)
    if "@" not in raw_body:
        return match.group(0)
    is_escaped_nl = "\n" not in raw_body and "\\n" in raw_body
    outer_ser_q = ""
    if is_escaped_nl:
        full_text = match.string
        line_start = full_text.rfind("\n", 0, match.start()) + 1
        odd_dq = (_count_unescaped_quote(full_text, line_start, match.start(), '"') % 2) == 1
        odd_sq = (_count_unescaped_quote(full_text, line_start, match.start(), "'") % 2) == 1
        if odd_dq and not odd_sq:
            outer_ser_q = '"'
        elif odd_sq and not odd_dq:
            outer_ser_q = "'"
        parts = re.split(rf"([ \t]*{_ESC_NL_PAT}[ \t]*|[ \t]+)", raw_body)
    else:
        parts = re.split(r"([ \t]*\r?\n[ \t]*|[ \t]+)", raw_body)
    segs = parts[0::2]
    seps = parts[1::2]
    max_segs = len(segs)
    seen_scheme = bool(_PROXY_SCHEME_PREFIX_RE.match(_strip_leading_url_quotes(segs[0])))
    scheme_end = 0 if seen_scheme else -1
    for i in range(1, max_segs):
        s_i = segs[i]
        if (
            outer_ser_q
            and _count_unescaped_quote(segs[i - 1], 0, len(segs[i - 1]), outer_ser_q) > 0
        ):
            max_segs = i
            break
        if not s_i:
            if "\n" in seps[i - 1] or "\\n" in seps[i - 1]:
                max_segs = i
                break
            continue
        if s_i.startswith(("╭", "│", "╰", "─")) or s_i == "Traceback":
            max_segs = i
            break
        if seen_scheme and _SCHEME_PREFIX_RE.match(s_i):
            max_segs = i
            break
        if not seen_scheme and _PROXY_SCHEME_PREFIX_RE.match(
            _strip_leading_url_quotes(_join_url_parts(segs, seps, i + 1))
        ):
            seen_scheme = True
            scheme_end = i
    segs = segs[:max_segs]
    if not segs or not any("@" in s for s in segs):
        return match.group(0)
    first_url_seg = (
        _join_url_parts(segs, seps, scheme_end + 1) if scheme_end >= 0 else segs[0]
    )
    first_guard_start = scheme_end if scheme_end >= 0 else 0
    first_is_incomplete_at = _is_incomplete_at_host_url(
        first_url_seg, allow_quotes=True
    )
    best: tuple[int, str, str] | None = None
    for end_idx in range(len(segs)):
        if not segs[end_idx]:
            continue
        joined = _join_url_parts(segs, seps, end_idx + 1)
        _ql, core, _tr, _qr = _strip_url_candidate_affixes(joined)
        if not core or "@" not in core:
            continue
        port_tail_segs, port_tail_seps = _midword_port_tail(segs, seps, end_idx)
        has_later_cont = bool(port_tail_segs) or any(
            "@" in s or s.startswith(":") for s in segs[end_idx + 1 :]
        )
        if end_idx > first_guard_start:
            next_from_0 = segs[first_guard_start + 1 : end_idx + 1]
            next_seps_0 = seps[first_guard_start + 1 : end_idx]
            if _is_complete_url_refusing_join(
                first_url_seg,
                next_from_0,
                core,
                next_seps=next_seps_0,
                lead_sep=seps[first_guard_start],
                allow_quotes=True,
            ):
                break_check_0 = (
                    _has_forbidden_email_continuation
                    if first_is_incomplete_at
                    else _has_forbidden_continuation_token
                )
                forbidden_break_0 = (
                    break_check_0(
                        [*next_from_0, *port_tail_segs],
                        [*next_seps_0, *port_tail_seps],
                        allow_quotes=True,
                    )
                    if port_tail_segs
                    else break_check_0(next_from_0, next_seps_0, allow_quotes=True)
                )
                if best is not None and (not has_later_cont or forbidden_break_0):
                    break
                continue
        if best is not None:
            next_from_best = segs[best[0] + 1 : end_idx + 1]
            next_seps_best = seps[best[0] + 1 : end_idx]
            if _is_complete_url_refusing_join(
                best[1],
                next_from_best,
                core,
                next_seps=next_seps_best,
                lead_sep=seps[best[0]],
                allow_quotes=True,
            ):
                break_check_b = (
                    _has_forbidden_email_continuation
                    if _is_incomplete_at_host_url(best[1], allow_quotes=True)
                    else _has_forbidden_continuation_token
                )
                forbidden_break_b = (
                    break_check_b(
                        [*next_from_best, *port_tail_segs],
                        [*next_seps_best, *port_tail_seps],
                        allow_quotes=True,
                    )
                    if port_tail_segs
                    else break_check_b(
                        next_from_best, next_seps_best, allow_quotes=True
                    )
                )
                if not has_later_cont or forbidden_break_b:
                    break
                continue
        redacted = _try_redact_failed_parse_candidate(joined)
        if redacted is not None:
            best = (end_idx, joined, redacted)
    if best is not None:
        end_idx, _joined, redacted = best
        tail_after = "".join(parts[2 * end_idx + 1 :])
        if tail_after and "@" in tail_after and "failed" in tail_after.lower():
            tail_after = _URLLIB3_FAILED_PARSE_URL_RE.sub(
                _replace_urllib3_failed_parse_url, tail_after
            )
        return prefix + redacted + tail_after
    return match.group(0)


_PROXY_SCHEME_START_RE = re.compile(
    r"^(?:http|https|socks4|socks4a|socks5|socks5h)://", re.IGNORECASE
)
_RAW_EMBED_PROXY_SCHEME_RE = re.compile(
    r"(?:(?<=')|(?<=\\n)|(?<=\\r)|(?<=\\t)|(?<![A-Za-z0-9+.'-]))(?:http|https|socks4|socks4a|socks5|socks5h)://",
    re.IGNORECASE,
)
_ESC_EMBED_PROXY_SCHEME_RE = re.compile(
    r"(?:(?<=')|(?<=\")|(?<=\\n)|(?<=\\r)|(?<=\\t)|(?<=\\u2502)|(?<=\\U2502)|(?<![A-Za-z0-9+.'\"-]))"
    r"(?:http|https|socks4|socks4a|socks5|socks5h)://",
    re.IGNORECASE,
)
_RICH_PROXY_CELL_STOP_CHARS: frozenset[str] = frozenset(" \t\r\n'\"\\<>{};()│╭╰─")


def _rich_proxy_cell_token_len(cell_text: str) -> int:
    """Return length of the leading wrapped-URL token inside a Rich table cell (allowing IPv6 `[...]`)."""
    i = 0
    n = len(cell_text)
    b_depth = 0
    while i < n:
        ch = cell_text[i]
        if ch == "[":
            b_depth += 1
            i += 1
            continue
        if ch == "]" and b_depth > 0:
            b_depth -= 1
            i += 1
            continue
        if ch in _RICH_PROXY_CELL_STOP_CHARS or (ch == "]" and b_depth == 0):
            break
        if ch == "," and _SCHEME_PREFIX_RE.match(cell_text[i + 1 :]):
            break
        i += 1
    return i


def _redact_rich_table_wrapped_proxy_urls(text: str) -> str:
    """Column-aware in-place redaction of wrapped proxy credentials inside N-column Rich boxes/tables."""
    if (
        not text
        or "://" not in text
        or "@" not in text
        or (("\n" not in text) and ("\\n" not in text))
        or (("│" not in text) and ("u2502" not in text) and ("U2502" not in text))
    ):
        return text
    n = len(text)
    line_cache: dict[int, _WrappedLineIndex] = {}
    last_line_slot: list[_WrappedLineIndex | None] = [None]
    text_has_esc_dq = '\\"' in text
    edits: list[tuple[int, int, str]] = []
    scan_pos = 0
    while scan_pos < n:
        m = _ESC_EMBED_PROXY_SCHEME_RE.search(text, scan_pos)
        if m is None:
            break
        start = m.start()
        scan_pos = m.end()
        line_info: _WrappedLineIndex | None = None
        if last_line_slot[0] is not None:
            cached = last_line_slot[0]
            if cached[0] <= start <= cached[1]:
                line_info = cached
        if line_info is None:
            prev_raw_nl = text.rfind("\n", 0, start)
            raw_line_start = prev_raw_nl + 1
            if raw_line_start in line_cache:
                line_info = line_cache[raw_line_start]
            else:
                raw_line_end = text.find("\n", start)
                if raw_line_end == -1:
                    raw_line_end = n
                line_info = _build_wrapped_line_index(text, raw_line_start, raw_line_end)
                line_cache[raw_line_start] = line_info
            last_line_slot[0] = line_info
        (
            raw_line_start,
            raw_line_end,
            unescaped_dqs,
            single_esc_dqs,
            esc_nl_bs1,
            esc_nl_bs2,
            rich_vbar_starts,
        ) = line_info
        if not rich_vbar_starts:
            continue
        if unescaped_dqs:
            i_r = bisect.bisect_left(unescaped_dqs, start)
            open_dq = unescaped_dqs[i_r - 1] if i_r > 0 else -1
            outer_close_dq = unescaped_dqs[i_r] if i_r < len(unescaped_dqs) else -1
            outer_str_start = open_dq + 1 if open_dq != -1 else raw_line_start
            outer_str_end = outer_close_dq if outer_close_dq != -1 else raw_line_end
            in_outer_json_str = open_dq != -1 and outer_close_dq != -1
        else:
            outer_str_start = raw_line_start
            outer_str_end = raw_line_end
            in_outer_json_str = False
        cnt_before = 0
        if in_outer_json_str and single_esc_dqs:
            cnt_before = bisect.bisect_left(single_esc_dqs, start) - bisect.bisect_left(
                single_esc_dqs, outer_str_start
            )
            cnt_after = bisect.bisect_left(
                single_esc_dqs, outer_str_end
            ) - bisect.bisect_left(single_esc_dqs, start)
            in_balanced_inner = (cnt_before % 2 == 1) and (cnt_after % 2 == 1)
        else:
            in_balanced_inner = False
        allow_double = (
            in_balanced_inner
            or (
                (not in_outer_json_str or (cnt_before % 2 == 1))
                and start >= 3
                and text[start - 3 : start] in ("\\\\n", "\\\\r", "\\\\t")
            )
            or (start >= 2 and text[start - 2 : start] == '\\"')
        )
        if (
            not allow_double
            and text_has_esc_dq
            and (not in_outer_json_str or (cnt_before % 2 == 1))
        ):
            win_low = text[max(0, start - 512) : min(n, start + 4096)].lower()
            allow_double = any(
                tok in win_low
                for tok in ('{\\"', '\\":', ':\\"', '\\"}', '\\",', '\\"]', '\\"http', '\\"ws')
            )

        if _RICH_BOX_SINGLE_PIPE_RE.match(text, raw_line_start, start) is not None:
            use_escaped = False
            expected_bs = 0
            cur_line_start = raw_line_start
            cur_line_end = raw_line_end
            next_row_pos = raw_line_end + 1 if raw_line_end < n else n
            rich_col_idx = bisect.bisect_left(
                rich_vbar_starts, start
            ) - bisect.bisect_left(rich_vbar_starts, raw_line_start)
        else:
            esc_nl_pos = -1
            esc_nl_bs = 0
            if esc_nl_bs1:
                i1 = bisect.bisect_left(esc_nl_bs1, start)
                if i1 > 0:
                    esc_nl_pos = esc_nl_bs1[i1 - 1]
                    esc_nl_bs = 1
            if allow_double and esc_nl_bs2:
                i2 = bisect.bisect_left(esc_nl_bs2, start)
                if i2 > 0 and esc_nl_bs2[i2 - 1] > esc_nl_pos:
                    esc_nl_pos = esc_nl_bs2[i2 - 1]
                    esc_nl_bs = 2
            cur_line_start = esc_nl_pos + 2 if esc_nl_pos != -1 else raw_line_start
            rich_col_idx = bisect.bisect_left(
                rich_vbar_starts, start
            ) - bisect.bisect_left(rich_vbar_starts, cur_line_start)
            if rich_col_idx <= 0:
                continue
            use_escaped = True
            expected_bs = esc_nl_bs
            eol_limit = outer_str_end if in_outer_json_str else raw_line_end
            j = start
            cur_line_end = eol_limit
            next_row_pos = eol_limit
            while j < eol_limit:
                ch_j = text[j]
                if ch_j in ("\r", "\n"):
                    cur_line_end = j
                    next_row_pos = (
                        j + 2 if (ch_j == "\r" and j + 1 < eol_limit and text[j + 1] == "\n") else j + 1
                    )
                    break
                if ch_j == "\\":
                    e_len, e_bs = _escaped_nl_len(
                        text, j, expected_bs, allow_double=allow_double
                    )
                    if e_len:
                        if expected_bs == 0:
                            expected_bs = e_bs
                        cur_line_end = j
                        next_row_pos = j + e_len
                        break
                j += 1

        if rich_col_idx <= 0:
            continue
        cur_line = text[cur_line_start:cur_line_end].rstrip("\r")
        if _RICH_BOX_RIGHT_BORDER_RE.search(cur_line) is None:
            continue
        m_cell_bar = _RICH_VBAR_RE.search(text, start, cur_line_end)
        if m_cell_bar is None:
            continue
        cell0_raw = text[start : m_cell_bar.start()].rstrip(" \t")
        if not cell0_raw:
            continue
        tok0_len = _rich_proxy_cell_token_len(cell0_raw)
        if tok0_len < len(cell0_raw):
            # URL ended before the right border of its starting cell; single-line pass handles it.
            continue
        cell_segs: list[tuple[str, int, int]] = [(cell0_raw, start, start + tok0_len)]

        row_pos = next_row_pos
        row_limit = outer_str_end if (use_escaped and in_outer_json_str) else n
        for _ in range(64):
            if row_pos >= row_limit:
                break
            r_end = row_limit
            r_next = row_limit
            if not use_escaped:
                nl_p = text.find("\n", row_pos, row_limit)
                if nl_p != -1:
                    r_end = nl_p
                    r_next = nl_p + 1
            else:
                j = row_pos
                while j < row_limit:
                    ch_j = text[j]
                    if ch_j in ("\r", "\n"):
                        r_end = j
                        r_next = (
                            j + 2
                            if (ch_j == "\r" and j + 1 < row_limit and text[j + 1] == "\n")
                            else j + 1
                        )
                        break
                    if ch_j == "\\":
                        e_len, _e_bs = _escaped_nl_len(
                            text, j, expected_bs, allow_double=allow_double
                        )
                        if e_len:
                            r_end = j
                            r_next = j + e_len
                            break
                    j += 1
            row_str = text[row_pos:r_end].rstrip("\r")
            extracted = _extract_rich_col_content(row_str, rich_col_idx)
            if extracted is None:
                break
            c_off, c_text = extracted
            if (
                not c_text
                or c_text[0] in (" ", "\t")
                or c_text.startswith(_WRAPPED_QUERY_NON_CONT_PREFIXES)
                or _SCHEME_PREFIX_RE.match(c_text)
            ):
                break
            seg_len = _rich_proxy_cell_token_len(c_text)
            if seg_len <= 0:
                break
            cell_segs.append((c_text[:seg_len], row_pos + c_off, row_pos + c_off + seg_len))
            if seg_len < len(c_text):
                break
            row_pos = r_next

        if len(cell_segs) < 2 or not any("@" in s[0] for s in cell_segs):
            continue
        win_segs = [s[0] for s in cell_segs]
        best: tuple[int, str, str, str] | None = None
        for cand_end in range(1, len(win_segs)):
            joined = "".join(win_segs[: cand_end + 1])
            core = joined.rstrip(".,:;!?")
            if not core or "@" not in core:
                continue
            port_tail_segs, _port_tail_seps = _midword_port_tail(win_segs, None, cand_end)
            has_later_cont = bool(port_tail_segs) or any(
                "@" in s or s.startswith(":") for s in win_segs[cand_end + 1 :]
            )
            next_from_0 = win_segs[1 : cand_end + 1]
            if _is_complete_url_refusing_join(
                win_segs[0], next_from_0, core, allow_quotes=False
            ):
                forbidden_break_0 = (
                    _has_forbidden_continuation_token([*next_from_0, *port_tail_segs])
                    if port_tail_segs
                    else _has_forbidden_continuation_token(next_from_0)
                )
                if best is not None and (not has_later_cont or forbidden_break_0):
                    break
                continue
            if best is not None:
                next_from_best = win_segs[best[0] + 1 : cand_end + 1]
                if _is_complete_url_refusing_join(
                    best[1], next_from_best, core, allow_quotes=False
                ):
                    forbidden_break_b = (
                        _has_forbidden_continuation_token([*next_from_best, *port_tail_segs])
                        if port_tail_segs
                        else _has_forbidden_continuation_token(next_from_best)
                    )
                    if not has_later_cont or forbidden_break_b:
                        break
                    continue
            redacted_core = _redact_proxy_url_core(core)
            if redacted_core != core:
                best = (cand_end, joined, core, redacted_core)

        if best is None:
            continue
        cand_end, _joined, core, redacted_core = best
        scheme_sep = core.find("://")
        marker = "://[REDACTED]@"
        m_pos = redacted_core.find(marker)
        if scheme_sep == -1 or m_pos == -1:
            continue
        cred_start = scheme_sep + 3
        suffix_after_at = redacted_core[m_pos + len(marker) :]
        cred_end = len(core) - len(suffix_after_at) - 1
        if not (cred_start < cred_end < len(core) and core[cred_end] == "@"):
            continue
        joined_off = 0
        cred_slices: list[tuple[int, int]] = []
        at_abs_pos: int | None = None
        for seg_str, abs_s, _abs_e in cell_segs[: cand_end + 1]:
            seg_end = joined_off + len(seg_str)
            if joined_off <= cred_end < seg_end:
                at_abs_pos = abs_s + (cred_end - joined_off)
            ov_l = max(cred_start, joined_off)
            ov_r = min(cred_end, seg_end)
            if ov_r > ov_l:
                cred_slices.append((abs_s + (ov_l - joined_off), abs_s + (ov_r - joined_off)))
            joined_off = seg_end
        if not cred_slices:
            continue
        if at_abs_pos is not None and cred_slices[-1][1] == at_abs_pos:
            for idx_cs, (cs_s, cs_e) in enumerate(cred_slices):
                edits.append((cs_s, cs_e, "[REDACTED]" if idx_cs == len(cred_slices) - 1 else ""))
        elif at_abs_pos is not None:
            for cs_s, cs_e in cred_slices:
                edits.append((cs_s, cs_e, ""))
            edits.append((at_abs_pos, at_abs_pos, "[REDACTED]"))
        else:
            for idx_cs, (cs_s, cs_e) in enumerate(cred_slices):
                edits.append((cs_s, cs_e, "[REDACTED]" if idx_cs == len(cred_slices) - 1 else ""))

    if not edits:
        return text
    edits.sort(key=lambda it: it[0])
    pieces: list[str] = []
    cursor = 0
    for e_start, e_end, repl in edits:
        if e_start < cursor:
            continue
        pieces.append(text[cursor:e_start])
        pieces.append(repl)
        cursor = e_end
    pieces.append(text[cursor:])
    return "".join(pieces)


def _process_wrapped_proxy_match(
    raw_match: str, *, escaped: bool = False, _sep_depth: int = 0
) -> str:
    """Iteratively rejoin and redact Rich/terminal-wrapped proxy URLs in O(N) time and O(1) stack."""
    split_re = _ESC_WRAP_SEP_SPLIT_RE if escaped else _RAW_WRAP_SEP_SPLIT_RE
    embed_re = _ESC_EMBED_PROXY_SCHEME_RE if escaped else _RAW_EMBED_PROXY_SCHEME_RE
    parts = split_re.split(raw_match)
    segs = parts[0::2]
    num_segs = len(segs)

    def _redact_sep(sep: str) -> str:
        if (
            _sep_depth == 0
            and sep
            and "://" in sep
            and "@" in sep
            and not _RICH_SEP_PURE_BORDER_RE.match(sep)
        ):
            pat = _ESCAPED_WRAPPED_PROXY_URL_RE if escaped else _WRAPPED_PROXY_URL_RE
            return pat.sub(
                lambda m: _process_wrapped_proxy_match(
                    m.group(0), escaped=escaped, _sep_depth=1
                ),
                sep,
            )
        return sep

    out: list[str] = []
    seg_idx = 0
    cur_seg_override: str | None = None
    while seg_idx < num_segs:
        cur_seg = cur_seg_override if cur_seg_override is not None else segs[seg_idx]
        cur_seg_override = None
        if not _PROXY_SCHEME_START_RE.match(cur_seg):
            if "://" in cur_seg:
                m_emb = embed_re.search(cur_seg)
                if m_emb is not None:
                    out.append(cur_seg[: m_emb.start()])
                    cur_seg_override = cur_seg[m_emb.start() :]
                    continue
            out.append(cur_seg)
            if 2 * seg_idx + 1 < len(parts):
                out.append(_redact_sep(parts[2 * seg_idx + 1]))
            seg_idx += 1
            continue

        end_seg = num_segs
        for i in range(seg_idx + 1, num_segs):
            if _SCHEME_PREFIX_RE.match(segs[i]):
                end_seg = i
                break
        win_len = end_seg - seg_idx
        best: tuple[int, str, str, str] | None = None
        if win_len >= 2 and (
            "@" in cur_seg or any("@" in segs[k] for k in range(seg_idx + 1, end_seg))
        ):
            win_segs = [cur_seg, *segs[seg_idx + 1 : end_seg]]
            for cand_end in range(1, len(win_segs)):
                joined = "".join(win_segs[: cand_end + 1])
                core = joined.rstrip(".,:;!?")
                trail = joined[len(core) :]
                if not core or "@" not in core:
                    continue
                port_tail_segs, _port_tail_seps = _midword_port_tail(
                    win_segs, None, cand_end
                )
                has_later_cont = bool(port_tail_segs) or any(
                    "@" in s or s.startswith(":") for s in win_segs[cand_end + 1 :]
                )
                next_from_0 = win_segs[1 : cand_end + 1]
                if _is_complete_url_refusing_join(
                    win_segs[0], next_from_0, core, allow_quotes=False
                ):
                    forbidden_break_0 = (
                        _has_forbidden_continuation_token([*next_from_0, *port_tail_segs])
                        if port_tail_segs
                        else _has_forbidden_continuation_token(next_from_0)
                    )
                    if best is not None and (not has_later_cont or forbidden_break_0):
                        break
                    continue
                if best is not None:
                    next_from_best = win_segs[best[0] + 1 : cand_end + 1]
                    if _is_complete_url_refusing_join(
                        best[1], next_from_best, core, allow_quotes=False
                    ):
                        forbidden_break_b = (
                            _has_forbidden_continuation_token(
                                [*next_from_best, *port_tail_segs]
                            )
                            if port_tail_segs
                            else _has_forbidden_continuation_token(next_from_best)
                        )
                        if not has_later_cont or forbidden_break_b:
                            break
                        continue
                redacted_core = _redact_proxy_url_core(core)
                if redacted_core != core:
                    best = (cand_end, joined, redacted_core, trail)

        if best is not None:
            cand_end, _joined, redacted_core, trail = best
            out.append(redacted_core)
            out.append(trail)
            for sep in parts[2 * seg_idx + 1 : 2 * (seg_idx + cand_end) : 2]:
                if not _RICH_SEP_PURE_BORDER_RE.match(sep):
                    out.append(_redact_sep(sep))
            after_sep_idx = 2 * (seg_idx + cand_end) + 1
            if after_sep_idx < len(parts):
                out.append(_redact_sep(parts[after_sep_idx]))
            seg_idx += cand_end + 1
            continue

        scheme_sep = cur_seg.find("://")
        if scheme_sep != -1 and "://" in cur_seg[scheme_sep + 3 :]:
            m_next = embed_re.search(cur_seg, scheme_sep + 3)
            if m_next is not None:
                out.append(cur_seg[: m_next.start()])
                cur_seg_override = cur_seg[m_next.start() :]
                continue
        out.append(cur_seg)
        if 2 * seg_idx + 1 < len(parts):
            out.append(_redact_sep(parts[2 * seg_idx + 1]))
        seg_idx += 1
    return "".join(out)


def _replace_wrapped_proxy_url(
    match: re.Match[str], *, escaped: bool = False
) -> str:
    """Rejoin and redact Rich/terminal-wrapped proxy URLs without merging unrelated log lines."""
    return _process_wrapped_proxy_match(match.group(0), escaped=escaped)


def _replace_proxy_scheme_url_in_text(match: re.Match[str]) -> str:
    token = match.group(0)
    core = token.rstrip(".,:;!?")
    trail = token[len(core) :]
    if not core or "@" not in core:
        return token
    return _redact_proxy_url_core(core) + trail


def _count_unescaped_quote(
    text: str, start: int, end: int, q_char: str
) -> int:
    """Count *q_char* in *text[start:end]* preceded by an even number of backslashes."""
    count = 0
    i = start
    while i < end:
        idx = text.find(q_char, i, end)
        if idx == -1:
            break
        bs = 0
        j = idx - 1
        while j >= start and text[j] == "\\":
            bs += 1
            j -= 1
        if bs % 2 == 0:
            count += 1
        i = idx + 1
    return count


def _count_single_escaped_dquotes(text: str, start: int, end: int) -> int:
    """Count `\\"` in *text[start:end]* preceded by `1 mod 4` backslashes."""
    count = 0
    i = start
    while i < end:
        idx = text.find('"', i, end)
        if idx == -1:
            break
        bs = 0
        j = idx - 1
        while j >= start and text[j] == "\\":
            bs += 1
            j -= 1
        if bs % 4 == 1:
            count += 1
        i = idx + 1
    return count


def _find_next_unescaped_dquote(text: str, start: int, end: int) -> int:
    """Return index of first `"` in *text[start:end]* preceded by even backslashes, or -1."""
    i = start
    while i < end:
        idx = text.find('"', i, end)
        if idx == -1:
            return -1
        bs = 0
        j = idx - 1
        while j >= start and text[j] == "\\":
            bs += 1
            j -= 1
        if bs % 2 == 0:
            return idx
        i = idx + 1
    return -1


def _pick_urllib3_quote(match: re.Match[str]) -> str:
    esc_q = (
        match.group("q7")
        or match.group("q8")
        or match.group("q3")
        or match.group("q4")
        or match.group("q5")
        or match.group("q6")
    )
    if esc_q:
        return esc_q
    if match.group("q2"):
        text = match.string
        line_start = text.rfind("\n", 0, match.start()) + 1
        return (
            '"'
            if (_count_unescaped_quote(text, line_start, match.start(), "'") % 2) == 1
            else "'"
        )
    return "'"


def _replace_urllib3_invalid_host_port(match: re.Match[str]) -> str:
    q = _pick_urllib3_quote(match)
    suffix = " or port" if match.group("or_port") else ""
    return f"Failed to parse: {q}[REDACTED]{q} is not a valid host{suffix}"


def _replace_urllib3_invalid_host_char(match: re.Match[str]) -> str:
    q = _pick_urllib3_quote(match)
    return f"Failed to parse: Host {q}[REDACTED]{q}{match.group('tail')}"


def _replace_urllib3_invalid_idna_label(match: re.Match[str]) -> str:
    q = _pick_urllib3_quote(match)
    return f"Failed to parse: Name {q}[REDACTED]{q} is not a valid IDNA label"


def _replace_urllib3_invalid_label(match: re.Match[str]) -> str:
    q = _pick_urllib3_quote(match)
    return f"Failed to parse: {q}[REDACTED]{q}, label empty or too long"


def _redact_port_cast_errors(text: str) -> str:
    """Redact `Port could not be cast to integer value as <quoted>` with escape-parity matching."""
    if not text or "port" not in text.lower():
        return text
    pieces: list[str] = []
    pos = 0
    n = len(text)
    for m in _PORT_CAST_ERR_PREFIX_RE.finditer(text):
        if m.start() < pos:
            continue
        q_start = m.end()
        if q_start >= n:
            continue
        k = 0
        while q_start + k < n and text[q_start + k] == "\\":
            k += 1
        if k > 7 or q_start + k >= n or text[q_start + k] not in ("'", '"'):
            continue
        q_char = text[q_start + k]
        delim = text[q_start : q_start + k + 1]
        body_start = q_start + len(delim)
        scan_end = n
        fallback_mods: tuple[int, ...] = ()
        if k > 0:
            mod = 1 << (k.bit_length() + 1)
            rem = k
            repl_delim = delim
        elif q_char == "'":
            repl_delim = "'"
            line_start = text.rfind("\n", 0, m.start()) + 1
            odd_dq = (
                _count_unescaped_quote(text, line_start, m.start(), '"') % 2
            ) == 1
            next_dq = _find_next_unescaped_dquote(text, body_start, n) if odd_dq else -1
            if odd_dq and next_dq != -1:
                scan_end = next_dq
                if (
                    _count_single_escaped_dquotes(text, line_start, m.start()) % 2
                ) == 1:
                    mod, rem = 8, 0
                    fallback_mods = (4, 2)
                else:
                    mod, rem = 4, 0
                    fallback_mods = (2,)
            else:
                mod, rem = 2, 0
        else:
            mod, rem = 2, 0
            line_start = text.rfind("\n", 0, m.start()) + 1
            repl_delim = (
                '"'
                if (_count_unescaped_quote(text, line_start, m.start(), "'") % 2) == 1
                else "'"
            )

        close_end = -1
        fallback_ends: dict[int, int] = {}
        i = body_start
        while i < scan_end:
            idx = text.find(q_char, i, scan_end)
            if idx == -1:
                break
            bs = 0
            j = idx - 1
            while j >= body_start and text[j] == "\\":
                bs += 1
                j -= 1
            if bs % mod == rem:
                close_end = idx + 1
                break
            for fmod in fallback_mods:
                if fmod not in fallback_ends and bs % fmod == 0:
                    fallback_ends[fmod] = idx + 1
            i = idx + 1
        if close_end == -1:
            for fmod in fallback_mods:
                if fmod in fallback_ends:
                    close_end = fallback_ends[fmod]
                    break
        if close_end == -1 and scan_end < n:
            i = body_start
            while i < n:
                idx = text.find(q_char, i, n)
                if idx == -1:
                    break
                bs = 0
                j = idx - 1
                while j >= body_start and text[j] == "\\":
                    bs += 1
                    j -= 1
                if bs % 2 == 0:
                    close_end = idx + 1
                    break
                i = idx + 1
        if close_end == -1:
            continue
        pieces.append(text[pos : m.start()])
        pieces.append(
            f"Port could not be cast to integer value as {repl_delim}[REDACTED]{repl_delim}"
        )
        pos = close_end
    if not pieces:
        return text
    pieces.append(text[pos:])
    return "".join(pieces)


def _redact_proxy_url(url: str | None) -> str:
    """Redact credentials from a structured single proxy URL (with scheme, protocol-relative, or scheme-less)."""
    raw = (url or "").strip()
    if not raw:
        return ""
    return _redact_colab_secrets(_redact_proxy_url_core(raw, strict_proxy=True))


def _redact_colab_secrets(text: str | None) -> str:
    """Redact Colab runtime proxy tokens, OAuth/query tokens, auth headers, and proxy credentials."""
    if not text:
        return ""
    redacted = _ANSI_ESCAPE_RE.sub("", str(text))
    redacted = _URLLIB3_INVALID_HOST_PORT_RE.sub(
        _replace_urllib3_invalid_host_port, redacted
    )
    redacted = _URLLIB3_INVALID_HOST_CHAR_RE.sub(
        _replace_urllib3_invalid_host_char, redacted
    )
    redacted = _URLLIB3_INVALID_IDNA_LABEL_RE.sub(
        _replace_urllib3_invalid_idna_label, redacted
    )
    redacted = _URLLIB3_INVALID_LABEL_RE.sub(
        _replace_urllib3_invalid_label, redacted
    )
    redacted = _redact_port_cast_errors(redacted)
    if "@" in redacted and "failed" in redacted.lower():
        redacted = _URLLIB3_FAILED_PARSE_URL_RE.sub(
            _replace_urllib3_failed_parse_url, redacted
        )
    if "://" in redacted and "@" in redacted:
        if (("\n" in redacted) or ("\\n" in redacted)) and (
            ("│" in redacted) or ("u2502" in redacted) or ("U2502" in redacted)
        ):
            if "?" in redacted:
                redacted = _redact_wrapped_url_query_secrets(redacted)
            redacted = _redact_rich_table_wrapped_proxy_urls(redacted)
        if "\n" in redacted:
            redacted = _WRAPPED_PROXY_URL_RE.sub(_replace_wrapped_proxy_url, redacted)
        if "\\n" in redacted:
            redacted = _ESCAPED_WRAPPED_PROXY_URL_RE.sub(
                lambda m: _replace_wrapped_proxy_url(m, escaped=True), redacted
            )
        redacted = _PROXY_SCHEME_URL_IN_TEXT_RE.sub(
            _replace_proxy_scheme_url_in_text, redacted
        )
    redacted = _PROXY_CRED_RE.sub(_replace_proxy_cred, redacted)
    redacted = _AUTH_HEADER_RE.sub(_replace_auth_header, redacted)
    if (("\n" in redacted) or ("\\n" in redacted)) and (
        ("://" in redacted) or ("?" in redacted)
    ):
        redacted = _redact_wrapped_url_query_secrets(redacted)
    redacted = _COLAB_SECRET_RE.sub(_replace_colab_secret, redacted)
    redacted = _redact_scoped_colab_tokens(redacted)
    return _STANDALONE_BASIC_TOKEN_RE.sub(_replace_standalone_basic_token, redacted)


def _is_friendly_name_not_found(sess_name: str, diag_lower: str) -> bool:
    low = _ANSI_ESCAPE_RE.sub("", diag_lower or "").lower()
    low_unwrapped = _MIDWORD_WRAP_RE.sub("", low)
    if "/unassign/" in low or "/unassign/" in low_unwrapped:
        return False
    low_flat = re.sub(r"\s+", " ", low).strip()
    low_unwrapped_flat = re.sub(r"\s+", " ", low_unwrapped).strip()
    target = f"session '{sess_name.lower()}' not found"
    return target in low_flat or target in low_unwrapped_flat


def _is_unassign_non_ep_cont_token(tok: str) -> bool:
    """Return True iff *tok* looks like a next-line exception class/status rather than a wrapped `/unassign/` tail."""
    return (
        "." in tok
        or tok in _UNASSIGN_NON_404_STATUS_CODES
        or tok.endswith(("error", "timeout", "exception"))
        or any(err_tok in tok for err_tok in _UNASSIGN_TRANSPORT_ERR_TOKENS)
    )


def _replace_unassign_ep_match(match: re.Match[str]) -> str:
    tail = match.group(2)
    if not tail:
        return "/unassign/<ep>"
    cont_parts = list(_UNASSIGN_CONT_LINE_RE.finditer(tail))
    for idx, cm in enumerate(cont_parts):
        tok = cm.group(2)
        joined_rest = "".join(p.group(2) for p in cont_parts[idx:])
        if _is_unassign_non_ep_cont_token(tok) or _is_unassign_non_ep_cont_token(
            joined_rest
        ):
            return "/unassign/<ep>" + tail[cm.start() :]
    return "/unassign/<ep>"


def _mask_unassign_session_refs(sess_name: str, low: str) -> str:
    """Mask structured session-name and `/unassign/<ep>` occurrences before transport-error matching."""
    masked = low
    sess_low = (sess_name or "").strip().lower()
    if sess_low:
        esc = (
            r"(?:\r?\n)?".join(re.escape(ch) for ch in sess_low)
            if ("\n" in masked and sess_low not in masked and len(sess_low) <= 64)
            else re.escape(sess_low)
        )
        masked = re.sub(
            rf"(?m)^(?:\[colab\]\s*)?stopping\s+session\s+'{esc}'\.\.\.",
            "stopping session '<session>'...",
            masked,
        )
        masked = re.sub(
            rf"\b(stopping|stop|deleting|delete|removing|remove|unassigning|unassign|session)\s+'{esc}'",
            r"\1 '<session>'",
            masked,
        )
        if sess_low not in _UNASSIGN_TRANSPORT_ERR_TOKENS:
            masked = re.sub(rf"(?<!\()'{esc}'", "'<session>'", masked)
        masked = re.sub(rf"\[{esc}\]", "[<session>]", masked)
    return _UNASSIGN_EP_MASK_RE.sub(_replace_unassign_ep_match, masked)


def _is_session_already_gone(sess_name: str, diag_lower: str) -> bool:
    low = _ANSI_ESCAPE_RE.sub("", diag_lower or "").lower()
    low_unwrapped = _MIDWORD_WRAP_RE.sub("", low)
    low_flat = re.sub(r"\s+", " ", low).strip()
    low_unwrapped_flat = re.sub(r"\s+", " ", low_unwrapped).strip()
    target = f"session '{sess_name.lower()}' not found"
    if target in low_flat or target in low_unwrapped_flat:
        return True
    if any(
        tok in low_flat or tok in low_unwrapped_flat
        for tok in _SESSION_ALREADY_GONE_TOKENS
    ):
        return True
    if "/unassign/" in low or "/unassign/" in low_unwrapped:
        masked_raw = _mask_unassign_session_refs(sess_name, low)
        masked_space = re.sub(r"\s+", " ", masked_raw).strip()
        masked_raw_unwrapped = re.sub(
            r"\s+", " ", _MIDWORD_WRAP_RE.sub("", masked_raw)
        ).strip()
        masked_unwrapped = re.sub(
            r"\s+", " ", _mask_unassign_session_refs(sess_name, low_unwrapped)
        ).strip()
        views = (masked_space, masked_raw_unwrapped, masked_unwrapped)
        if not any(
            tok in view for view in views for tok in _UNASSIGN_TRANSPORT_ERR_TOKENS
        ) and all(_NON_404_HTTP_ERR_RE.search(view) is None for view in views):
            return any(
                ": not found" in view
                or "404 client error" in view
                or "404 not found" in view
                or _HTTP_404_STATUS_RE.search(view) is not None
                for view in (masked_space, masked_unwrapped)
            )
    return False


def _extract_colab_diagnostic_lines(raw_stdout: str) -> list[str]:
    """Return `[colab] ...` lines from raw stdout, excluding benign auto-update notices."""
    out: list[str] = []
    for line in raw_stdout.splitlines():
        if not _COLAB_BANNER_RE.match(line):
            continue
        lower = line.lower()
        if any(tok in lower for tok in _COLAB_UPDATE_BANNER_TOKENS):
            continue
        stripped = line.strip()
        if stripped:
            out.append(stripped)
    return out


class _SessionLostDuringBootstrapError(RuntimeError):
    """Raised when an attached or cached Colab session 404s/expires during bootstrap."""


def _is_ambiguous_upload_not_found(diag_lower: str) -> bool:
    return (
        "upload failed: file or directory not found" in diag_lower
        or ("upload failed:" in diag_lower and "file or directory not found" in diag_lower)
    )


def _decode_timeout_stream(data: str | bytes | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return _redact_colab_secrets(data.decode("utf-8", errors="replace"))
    return _redact_colab_secrets(str(data))


def _combine_colab_diag(stdout: str | None, stderr: str | None, *, max_chars: int = 400) -> str:
    """Combine non-empty stderr and stdout diagnostics without letting stderr warnings mask stdout errors."""
    out_raw = stdout or ""
    err_raw = (stderr or "").strip()
    out_lines: list[str] = []
    for ln in out_raw.splitlines():
        lower = ln.lower()
        if any(tok in lower for tok in _COLAB_UPDATE_BANNER_TOKENS):
            continue
        stripped = ln.strip()
        if stripped:
            out_lines.append(stripped)
    out_clean = "\n".join(out_lines).strip()
    parts: list[str] = []
    if err_raw:
        parts.append(err_raw)
    if out_clean and out_clean not in err_raw:
        parts.append(out_clean)
    combined = _redact_colab_secrets("\n".join(parts).strip())
    if max_chars > 0 and len(combined) > max_chars:
        return combined[-max_chars:]
    return combined


def _is_capacity_error(diag_lower: str) -> bool:
    return any(tok in diag_lower for tok in _CAPACITY_ERR_TOKENS) or bool(
        _CAPACITY_STATUS_RE.search(diag_lower)
    )


def _is_high_mem_retry_error(diag_lower: str) -> bool:
    return any(tok in diag_lower for tok in _HIGH_MEM_RETRY_ERR_TOKENS) or bool(
        _HIGH_MEM_RETRY_STATUS_RE.search(diag_lower)
    )


def _is_transient_upload_error(diag_lower: str) -> bool:
    return any(tok in diag_lower for tok in _TRANSIENT_UPLOAD_TOKENS) or bool(
        _TRANSIENT_UPLOAD_STATUS_RE.search(diag_lower)
    )


def _is_new_reconcile_error(diag_lower: str) -> bool:
    return any(tok in diag_lower for tok in _NEW_RECONCILE_TOKENS) or bool(
        _NEW_RECONCILE_STATUS_RE.search(diag_lower)
    )


def _effective_state_file_path(state_file: Path | None) -> Path:
    if state_file is not None:
        return state_file
    if os.environ.get("HOME") != "":
        try:
            return Path.home() / ".config" / "colab-cli" / "sessions.json"
        except RuntimeError:
            pass
    return Path(os.path.expanduser("~/.config/colab-cli/sessions.json"))


def _sandbox_lock_path_for_state(state_file: Path | None) -> Path:
    return Path(f"{_effective_state_file_path(state_file)}.sandbox.lock")


@contextlib.contextmanager
def _acquire_state_sandbox_lock(state_file: Path | None) -> Iterator[None]:
    """Serialize session precheck + `colab new` + endpoint capture on `<state_file>.sandbox.lock`.

    Uses a distinct sidecar file rather than `<state_file>.lock`, which `google-colab-cli`
    owns as an SQLite-backed `filelock.ReadWriteLock`. Opens a fresh fd per acquisition so
    `fcntl.flock(LOCK_EX)` serializes both multi-process and multi-thread contention.
    """
    if fcntl is None:
        yield
        return
    lock_path = _sandbox_lock_path_for_state(state_file)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        yield
        return
    fd: int | None = None
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError as exc:
        logger.warning(
            "Could not acquire Colab sandbox sidecar lock %s (%s); continuing without lock",
            lock_path,
            exc,
        )
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
            fd = None
        yield
        return
    except BaseException:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        raise
    try:
        yield
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)


def _read_state_file_session_keys(state_file: Path | None) -> set[str]:
    """Return session names and recorded endpoints present in `colab-cli`'s `sessions.json`."""
    target = _effective_state_file_path(state_file)
    try:
        if not target.is_file():
            return set()
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return set()
    if not isinstance(data, dict):
        return set()
    nested_sessions = data.get("sessions")
    if (
        isinstance(nested_sessions, dict)
        and "endpoint" not in nested_sessions
        and "url" not in nested_sessions
        and "token" not in nested_sessions
    ):
        entries = nested_sessions
    else:
        entries = data
    keys: set[str] = set()
    for k, v in entries.items():
        if isinstance(k, str) and k:
            keys.add(k)
        if isinstance(v, dict):
            ep = v.get("endpoint")
            if isinstance(ep, str) and ep.strip():
                keys.add(ep.strip())
    return keys


def _state_file_has_session(state_file: Path | None, sess_name: str) -> bool:
    if not sess_name:
        return False
    target = _effective_state_file_path(state_file)
    try:
        if not target.is_file():
            return False
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    if sess_name in data:
        return True
    sessions = data.get("sessions")
    return isinstance(sessions, dict) and sess_name in sessions


def _read_session_endpoint_from_state_file(
    state_file: Path | None, sess_name: str
) -> str | None:
    """Read backend `endpoint` for *sess_name* from `colab-cli`'s `sessions.json`."""
    if not sess_name:
        return None
    target = _effective_state_file_path(state_file)
    try:
        if not target.is_file():
            return None
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    entry = data.get(sess_name)
    if not isinstance(entry, dict):
        sessions = data.get("sessions")
        if isinstance(sessions, dict):
            entry = sessions.get(sess_name)
    if isinstance(entry, dict):
        ep = entry.get("endpoint")
        if isinstance(ep, str) and ep.strip():
            ep_clean = ep.strip()
            try:
                validate_colab_session_name(ep_clean)
                return ep_clean
            except ValueError:
                return None
    return None


def _is_session_lost_upload(sess_name: str, diag_lower: str) -> bool:
    if f"session '{sess_name.lower()}' not found" in diag_lower:
        return True
    if _is_ambiguous_upload_not_found(diag_lower):
        return False
    return any(tok in diag_lower for tok in _SESSION_LOST_UPLOAD_TOKENS)


def _is_session_lost_exec(sess_name: str, diag_lower: str) -> bool:
    if f"session '{sess_name.lower()}' not found" in diag_lower:
        return True
    return any(tok in diag_lower for tok in _SESSION_LOST_EXEC_TOKENS)


def _is_session_lost_diag(sess_name: str, diag_lower: str) -> bool:
    return _is_session_lost_upload(sess_name, diag_lower) or _is_session_lost_exec(
        sess_name, diag_lower
    )

_CACHED_AUTO_PROXY: str | None = None
_AUTO_PROXY_PROBED: bool = False
_WHOAMI_CACHE: dict[tuple[str, str, str, bool | None], dict[str, object]] = {}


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


def _is_valid_http_proxy_url(raw: str) -> bool:
    """Return True iff *raw* is a structurally valid `http://` proxy URL with host and valid port."""
    try:
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme.lower() != "http" or not parsed.hostname:
            return False
        _ = parsed.port
        return True
    except ValueError:
        return False


def build_colab_cli_env(config: ColabCliConfig) -> dict[str, str]:
    """Construct child environment for `colab` CLI calls with proxy support."""
    env = os.environ.copy()
    for key in ("FORCE_COLOR", "CLICOLOR_FORCE", "PY_COLORS", "TTY_COMPATIBLE"):
        env.pop(key, None)
    env["NO_COLOR"] = "1"
    env["_TYPER_FORCE_DISABLE_TERMINAL"] = "1"
    for key in _PROXY_ENV_SCRUB_KEYS:
        if key in env:
            cleaned = env[key].strip()
            if cleaned:
                env[key] = cleaned
            else:
                env.pop(key, None)
    explicit_proxy = (config.proxy_url or "").strip() or (
        env.get("COLAB_PROXY_URL") or ""
    ).strip()
    if explicit_proxy:
        if not _is_valid_http_proxy_url(explicit_proxy):
            safe_url = _redact_proxy_url(explicit_proxy)
            raise ValueError(
                f"Unsupported Colab CLI proxy_url {safe_url!r}: only 'http://' proxy URLs "
                "are supported for Colab CLI / websocket-client (injecting 'https://' or "
                "'socks*://' into HTTPS_PROXY causes cleartext CONNECT/credential leakage "
                "in websocket-client)."
            )
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[key] = explicit_proxy
        return env
    has_https_proxy = bool(
        (env.get("https_proxy") or env.get("HTTPS_PROXY") or "").strip()
    )
    if not has_https_proxy:
        all_proxy_val = (env.get("all_proxy") or env.get("ALL_PROXY") or "").strip()
        if all_proxy_val and _is_valid_http_proxy_url(all_proxy_val):
            env["https_proxy"] = all_proxy_val
            env["HTTPS_PROXY"] = all_proxy_val
    has_env_proxy = bool(_select_proxy_from_env(env))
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
        "        except ProcessLookupError:\n"
        "            pass\n"
        "        except Exception:\n"
        "            pass\n"
        "        try:\n"
        "            proc.wait(timeout=5)\n"
        "        except Exception:\n"
        "            pass\n"
        "        try:\n"
        "            os.killpg(proc.pid, signal.SIGKILL)\n"
        "        except ProcessLookupError:\n"
        "            pass\n"
        "        except Exception:\n"
        "            pass\n"
        "        try:\n"
        "            proc.wait(timeout=5)\n"
        "        except Exception:\n"
        "            pass\n"
        "    except BaseException:\n"
        "        try:\n"
        "            os.killpg(proc.pid, signal.SIGKILL)\n"
        "        except ProcessLookupError:\n"
        "            pass\n"
        "        except Exception:\n"
        "            pass\n"
        "        try:\n"
        "            proc.wait(timeout=2)\n"
        "        except Exception:\n"
        "            pass\n"
        "        raise\n"
        "    finally:\n"
        "        try:\n"
        "            os.killpg(proc.pid, signal.SIGKILL)\n"
        "        except ProcessLookupError:\n"
        "            pass\n"
        "        except Exception:\n"
        "            pass\n"
        "    t_out.join(timeout=5)\n"
        "    t_err.join(timeout=5)\n"
        "    elapsed = round(time.monotonic() - t0, 3)\n"
        "    shutil.rmtree(run_dir, ignore_errors=True)\n"
        "    meta = {'returncode': int(rc), 'timed_out': timed_out, 'elapsed_sec': elapsed, 'gpu': _probe_gpu()}\n"
        "    sys.stdout.write('\\n' + _SPEC['meta_prefix'] + json.dumps(meta) + '\\n')\n"
        "    sys.stdout.flush()\n"
        "_run()\n"
    )


@dataclass
class _ColabCleanupState:
    """Mutable cleanup state owned by `weakref.finalize` (holds no reference to `ColabCliSandbox`)."""

    config: ColabCliConfig
    colab_bin: str | None
    cli_env: dict[str, str]
    state_file: Path | None = None
    ephemeral_state_file: bool = False
    active_session: str | None = None
    owns_session: bool = False
    pending_stop_sessions: list[str] = field(default_factory=list)
    pending_stop_state_files: dict[str, Path | None] = field(default_factory=dict)
    session_endpoints: dict[str, str] = field(default_factory=dict)
    ephemeral_state_files_to_clean: set[Path] = field(default_factory=set)
    lock: threading.RLock = field(
        default_factory=threading.RLock, repr=False, compare=False
    )


def _resolve_stop_target(
    sess: str,
    *,
    owned_ep: str | None,
    state_file_path: Path | None,
    is_ephemeral_store: bool,
    allow_endpoint_fallback: bool,
) -> tuple[str, str | None, bool]:
    """Choose a rebound-safe `colab stop -s <target>` argument.

    Returns `(target, fallback_ep, allow_fallback)`:
    - If `owned_ep` is known and the store currently maps `sess` to a DIFFERENT endpoint
      (rebound by user), targets `owned_ep` directly with fallback disabled so the rebound
      VM is never killed and our owned VM is stopped.
    - If `owned_ep` is known in a non-ephemeral shared store backed by a real sessions file
      on disk, targets `owned_ep` directly to eliminate TOCTOU rebind races while still
      letting `colab stop` clean matching store keys.
    - Otherwise stops by `sess` with `fallback_ep` retained for 0.8.1 pruned-store fallback.
    """
    if not allow_endpoint_fallback:
        return sess, None, False
    store_ep = _read_session_endpoint_from_state_file(state_file_path, sess)
    if owned_ep and owned_ep != sess:
        if store_ep is not None and store_ep != owned_ep:
            return owned_ep, None, False
        state_target = _effective_state_file_path(state_file_path)
        if not is_ephemeral_store and state_target.is_file():
            return owned_ep, None, False
        return sess, owned_ep, True
    return sess, store_ep, True


def _stop_session_for_state(
    state: _ColabCleanupState,
    sess: str,
    *,
    timeout_sec: float = 45.0,
    state_file_override: object = _UNSET_STATE,
    _allow_endpoint_fallback: bool = True,
) -> bool:
    colab_bin = state.colab_bin
    if not colab_bin:
        return False
    eff_state = (
        state.state_file
        if state_file_override is _UNSET_STATE
        else state_file_override
    )
    eff_state_path = eff_state if isinstance(eff_state, Path) else None
    is_ephem = bool(
        eff_state_path is not None
        and (
            (state.ephemeral_state_file and eff_state_path == state.state_file)
            or eff_state_path in state.ephemeral_state_files_to_clean
        )
    )
    owned_ep = state.session_endpoints.get(sess)
    target, fallback_ep, allow_fallback = _resolve_stop_target(
        sess,
        owned_ep=owned_ep,
        state_file_path=eff_state_path,
        is_ephemeral_store=is_ephem,
        allow_endpoint_fallback=_allow_endpoint_fallback,
    )
    cmd = [
        *ColabCliSandbox._base_global_args(
            colab_bin,
            state.config,
            state_file=eff_state_path,
        ),
        "stop",
        "-s",
        target,
    ]
    manual_cmd = shlex.join(cmd)
    try:
        cp = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=state.cli_env,
            timeout=timeout_sec,
            check=False,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Failed to stop Colab session %s during finalization (%s). Manual cleanup: %s",
            target,
            _redact_colab_secrets(str(exc)),
            manual_cmd,
        )
        return False
    diag = _redact_colab_secrets(f"{cp.stdout}\n{cp.stderr}".strip())
    diag_lower = diag.lower()
    if any(tok in diag_lower for tok in _AUTH_PROMPT_TOKENS):
        logger.warning(
            "Failed to stop Colab session %s during finalization (not authenticated, rc=%d: %s). Manual cleanup: %s",
            target,
            cp.returncode,
            diag[-240:],
            manual_cmd,
        )
        return False
    if cp.returncode == 0:
        logger.info("Finalizer stopped Colab session %s", target)
        return True
    if (
        allow_fallback
        and fallback_ep
        and fallback_ep != target
        and _is_friendly_name_not_found(target, diag_lower)
    ):
        logger.info(
            "Finalizer stop for pruned Colab session %s returned not found; retrying via endpoint %s",
            target,
            fallback_ep,
        )
        return _stop_session_for_state(
            state,
            fallback_ep,
            timeout_sec=timeout_sec,
            state_file_override=state_file_override,
            _allow_endpoint_fallback=False,
        )
    if _is_session_already_gone(target, diag_lower):
        logger.info("Finalizer stopped Colab session %s", target)
        return True
    logger.warning(
        "Failed to stop Colab session %s during finalization (rc=%d: %s). Manual cleanup: %s",
        target,
        cp.returncode,
        diag[-240:],
        manual_cmd,
    )
    return False


def _finalize_colab_cli_state(state: _ColabCleanupState) -> None:
    """Deterministic GC / `atexit` teardown for owned Colab sessions and ephemeral state files."""
    with _defer_sigterm_exit(), state.lock:
        _finalize_colab_cli_state_unlocked(state)


def _finalize_colab_cli_state_unlocked(state: _ColabCleanupState) -> None:
    sess = state.active_session
    owns = state.owns_session
    state.active_session = None
    state.owns_session = False

    to_stop: list[str] = [
        target
        for target in state.pending_stop_sessions
        if not (state.config.keep_alive and sess and target == sess)
    ]
    if sess and owns and not state.config.keep_alive and sess not in to_stop:
        to_stop.append(sess)

    remaining_failed: list[str] = []
    if to_stop:
        if not state.colab_bin:
            remaining_failed.extend(to_stop)
        else:
            for target in to_stop:
                target_sf = state.pending_stop_state_files.get(
                    target, state.state_file
                )
                if not _stop_session_for_state(
                    state,
                    target,
                    timeout_sec=45.0,
                    state_file_override=target_sf,
                ):
                    remaining_failed.append(target)
                    if target not in state.pending_stop_state_files:
                        state.pending_stop_state_files[target] = target_sf
                else:
                    state.pending_stop_state_files.pop(target, None)

    state.pending_stop_sessions = remaining_failed
    pending_sf_refs = {
        state.pending_stop_state_files.get(t, state.state_file)
        for t in remaining_failed
    }

    ephem_candidates: set[Path] = set(state.ephemeral_state_files_to_clean)
    if (
        state.state_file is not None
        and state.ephemeral_state_file
        and not state.config.keep_alive
    ):
        ephem_candidates.add(state.state_file)

    for sf_path in list(ephem_candidates):
        if sf_path in pending_sf_refs:
            continue
        for p in (
            sf_path,
            Path(f"{sf_path}.lock"),
            Path(f"{sf_path}.sandbox.lock"),
        ):
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass
        state.ephemeral_state_files_to_clean.discard(sf_path)


class ColabCliSandbox:
    """Execute experiments on Google Colab GPUs/TPUs via `google-colab-cli` (`colab`)."""

    def __init__(self, config: ColabCliConfig, workdir: Path) -> None:
        raw_sess = getattr(config, "session_name", "") or ""
        if raw_sess != "":
            validate_colab_session_name(raw_sess)
        self.config = config
        self.workdir = workdir.resolve()
        self.workdir.mkdir(parents=True, exist_ok=True)
        self._run_counter = 0
        colab_bin = resolve_colab_binary(config.colab_binary)
        cli_env = build_colab_cli_env(config)
        explicit_state = (getattr(config, "state_file", "") or "").strip()
        if explicit_state:
            self._use_default_store = False
            state_file: Path | None = Path(explicit_state).expanduser().resolve()
            ephemeral_state_file = False
        elif config.keep_alive:
            self._use_default_store = True
            state_file = None
            ephemeral_state_file = False
        else:
            self._use_default_store = False
            state_file = self.workdir / f"_colab_cli_sessions_{uuid.uuid4().hex[:6]}.json"
            ephemeral_state_file = True
        self._cleanup_state = _ColabCleanupState(
            config=config,
            colab_bin=colab_bin,
            cli_env=cli_env,
            state_file=state_file,
            ephemeral_state_file=ephemeral_state_file,
        )
        self._session_lock = self._cleanup_state.lock
        self._session_generation: int = 0
        self._ensure_bound_session: tuple[str, int] | None = None
        self._session_setup_done: bool = False
        self._allocated_hardware: str = ""
        self._invalidated_attached_sessions: set[str] = set()
        self._invalidated_owned_sessions: set[str] = set()
        self._provisioned_sessions: list[str] = []
        self._finalizer = weakref.finalize(
            self, _finalize_colab_cli_state, self._cleanup_state
        )

    @property
    def _colab_bin(self) -> str | None:
        return self._cleanup_state.colab_bin

    @_colab_bin.setter
    def _colab_bin(self, value: str | None) -> None:
        self._cleanup_state.colab_bin = value

    @property
    def _cli_env(self) -> dict[str, str]:
        return self._cleanup_state.cli_env

    @_cli_env.setter
    def _cli_env(self, value: dict[str, str]) -> None:
        self._cleanup_state.cli_env = value

    @property
    def _state_file(self) -> Path | None:
        return self._cleanup_state.state_file

    @_state_file.setter
    def _state_file(self, value: Path | None) -> None:
        self._cleanup_state.state_file = value

    @property
    def _ephemeral_state_file(self) -> bool:
        return self._cleanup_state.ephemeral_state_file

    @_ephemeral_state_file.setter
    def _ephemeral_state_file(self, value: bool) -> None:
        self._cleanup_state.ephemeral_state_file = value

    @property
    def _active_session(self) -> str | None:
        return self._cleanup_state.active_session

    @_active_session.setter
    def _active_session(self, value: str | None) -> None:
        self._cleanup_state.active_session = value
        if value is not None:
            self._session_generation += 1

    @property
    def _owns_session(self) -> bool:
        return self._cleanup_state.owns_session

    @_owns_session.setter
    def _owns_session(self, value: bool) -> None:
        self._cleanup_state.owns_session = value

    @property
    def _pending_stop_sessions(self) -> list[str]:
        return self._cleanup_state.pending_stop_sessions

    @_pending_stop_sessions.setter
    def _pending_stop_sessions(self, value: list[str]) -> None:
        self._cleanup_state.pending_stop_sessions = value

    @property
    def _pending_stop_state_files(self) -> dict[str, Path | None]:
        return self._cleanup_state.pending_stop_state_files

    @_pending_stop_state_files.setter
    def _pending_stop_state_files(self, value: dict[str, Path | None]) -> None:
        self._cleanup_state.pending_stop_state_files = value

    @property
    def _session_endpoints(self) -> dict[str, str]:
        return self._cleanup_state.session_endpoints

    @_session_endpoints.setter
    def _session_endpoints(self, value: dict[str, str]) -> None:
        self._cleanup_state.session_endpoints = value

    @property
    def _ephemeral_state_files_to_clean(self) -> set[Path]:
        return self._cleanup_state.ephemeral_state_files_to_clean

    @_ephemeral_state_files_to_clean.setter
    def _ephemeral_state_files_to_clean(self, value: set[Path]) -> None:
        self._cleanup_state.ephemeral_state_files_to_clean = value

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
        try:
            env = build_colab_cli_env(config)
        except ValueError as exc:
            return False, str(exc)
        proxy_used = _redact_proxy_url(_select_proxy_from_env(env))
        explicit_state = (getattr(config, "state_file", "") or "").strip()
        state_fp = Path(explicit_state).expanduser().resolve() if explicit_state else None
        cmd = [*cls._base_global_args(colab_bin, config, state_file=state_fp), "sessions"]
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
            return False, f"Failed to invoke Colab CLI: {_redact_colab_secrets(str(exc))}"

        combined = _redact_colab_secrets(f"{cp.stdout}\n{cp.stderr}".strip())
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
        summary = _redact_colab_secrets(clean_out.strip()) or "0 active sessions"
        via = f", proxy={proxy_used}" if proxy_used else ""
        return True, f"Colab CLI ready ({colab_bin}{via}): {summary.splitlines()[0][:200]}"

    @classmethod
    def query_usage(cls, config: ColabCliConfig) -> dict[str, object]:
        """Query Google AI Ultra / Colab Pro+ compute-unit balance via `colab usage`."""
        colab_bin = resolve_colab_binary(config.colab_binary)
        if not colab_bin:
            return {"ok": False, "error": f"Colab CLI binary not found: {config.colab_binary!r}"}
        try:
            env = build_colab_cli_env(config)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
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
            return {"ok": False, "error": _redact_colab_secrets(str(exc))}
        clean_out, _ = _clean_colab_stdout(cp.stdout)
        combined_lower = f"{cp.stdout}\n{cp.stderr}".lower()
        if any(tok in combined_lower for tok in _AUTH_PROMPT_TOKENS):
            return {
                "ok": False,
                "returncode": cp.returncode,
                "error": f"not yet authenticated: {_combine_colab_diag(clean_out, cp.stderr, max_chars=300)}",
            }
        if cp.returncode != 0:
            return {
                "ok": False,
                "returncode": cp.returncode,
                "error": _combine_colab_diag(clean_out, cp.stderr, max_chars=400),
            }
        text_stripped = _redact_colab_secrets(clean_out.strip())
        bal_match = re.search(
            r"(?mi)^(?:Current\s+)?balance:\s*([0-9]+(?:\.[0-9]+)?)",
            text_stripped,
        )
        rate_match = re.search(
            r"(?mi)^Usage\s+rate:\s*([0-9]+(?:\.[0-9]+)?)",
            text_stripped,
        )
        assign_match = re.search(
            r"(?mi)^Active\s+assignments:\s*(\d+)",
            text_stripped,
        )
        return {
            "ok": True,
            "usage_text": text_stripped,
            "current_balance": float(bal_match.group(1)) if bal_match else None,
            "usage_rate_hourly": float(rate_match.group(1)) if rate_match else None,
            "active_assignments": int(assign_match.group(1)) if assign_match else None,
        }

    @classmethod
    def query_whoami(
        cls, config: ColabCliConfig, *, use_cache: bool = False
    ) -> dict[str, object]:
        """Non-interactively query `colab whoami` for authenticated Google account email."""
        colab_bin = resolve_colab_binary(config.colab_binary)
        if not colab_bin:
            return {"ok": False, "email": "", "error": f"Colab CLI binary not found: {config.colab_binary!r}"}
        try:
            env = build_colab_cli_env(config)
        except ValueError as exc:
            return {"ok": False, "email": "", "error": str(exc)}
        proxy_eff = _select_proxy_from_env(env)
        cache_key = (
            colab_bin,
            (config.auth or "oauth2").strip().lower(),
            proxy_eff,
            config.public_api,
        )
        if use_cache and cache_key in _WHOAMI_CACHE:
            return dict(_WHOAMI_CACHE[cache_key])
        cmd = [*cls._base_global_args(colab_bin, config), "whoami"]
        try:
            cp = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=12,
                check=False,
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "email": "", "error": _redact_colab_secrets(str(exc))}
        clean_out, _ = _clean_colab_stdout(cp.stdout)
        combined_lower = f"{cp.stdout}\n{cp.stderr}".lower()
        if any(tok in combined_lower for tok in _AUTH_PROMPT_TOKENS):
            return {
                "ok": False,
                "email": "",
                "returncode": cp.returncode,
                "error": f"not yet authenticated: {_combine_colab_diag(clean_out, cp.stderr, max_chars=300)}",
            }
        if cp.returncode != 0:
            return {
                "ok": False,
                "email": "",
                "returncode": cp.returncode,
                "error": _combine_colab_diag(clean_out, cp.stderr, max_chars=300),
            }
        email_match = re.search(r"(?m)^Email:\s*(.+)$", clean_out)
        raw_email = email_match.group(1).strip() if email_match else ""
        email = raw_email if ("@" in raw_email and not raw_email.startswith("<")) else ""
        res_ok: dict[str, object] = {
            "ok": True,
            "email": email,
            "whoami_text": _redact_colab_secrets(clean_out.strip()),
        }
        if email:
            _WHOAMI_CACHE[cache_key] = res_ok
        return dict(res_ok)

    @classmethod
    def stop_named_session(
        cls,
        config: ColabCliConfig,
        session_name: str,
        *,
        fallback_endpoint: str | None = None,
        _allow_endpoint_fallback: bool = True,
    ) -> bool:
        """Stop an explicitly named Colab session in the active session store.

        Returns True when `colab stop` succeeds or confirms the session is already absent,
        and False (with an actionable warning) when teardown fails so callers can preserve
        the state file for retry. When stopping by friendly name returns `not found`
        (e.g. after `google-colab-cli` pruned `sessions.json` on 401/404), falls back to
        stopping by backend `fallback_endpoint` if known.
        """
        colab_bin = resolve_colab_binary(config.colab_binary)
        if not colab_bin or not session_name:
            return False
        validate_colab_session_name(session_name)
        try:
            env = build_colab_cli_env(config)
        except ValueError as exc:
            logger.warning("Failed to stop Colab session %s: %s", session_name, exc)
            return False
        explicit_state = (getattr(config, "state_file", "") or "").strip()
        state_fp = Path(explicit_state).expanduser().resolve() if explicit_state else None
        owned_ep: str | None = None
        if isinstance(fallback_endpoint, str) and fallback_endpoint.strip():
            owned_ep = fallback_endpoint.strip()
            validate_colab_session_name(owned_ep)
        target, fb_ep, allow_fallback = _resolve_stop_target(
            session_name,
            owned_ep=owned_ep,
            state_file_path=state_fp,
            is_ephemeral_store=False,
            allow_endpoint_fallback=_allow_endpoint_fallback,
        )
        cmd = [*cls._base_global_args(colab_bin, config, state_file=state_fp), "stop", "-s", target]
        manual_cmd = shlex.join(cmd)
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
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Failed to stop Colab session %s (%s). Manual cleanup: %s",
                target,
                _redact_colab_secrets(str(exc)),
                manual_cmd,
            )
            return False
        diag = _redact_colab_secrets(f"{cp.stdout}\n{cp.stderr}".strip())
        diag_lower = diag.lower()
        if any(tok in diag_lower for tok in _AUTH_PROMPT_TOKENS):
            logger.warning(
                "Failed to stop Colab session %s (not authenticated, rc=%d: %s). Manual cleanup: %s",
                target,
                cp.returncode,
                diag[-240:],
                manual_cmd,
            )
            return False
        if cp.returncode == 0:
            logger.info("Stopped Colab session %s", target)
            return True
        if (
            allow_fallback
            and fb_ep
            and fb_ep != target
            and _is_friendly_name_not_found(target, diag_lower)
        ):
            logger.info(
                "Colab session %s returned not found during stop; retrying via backend endpoint %s",
                target,
                fb_ep,
            )
            return cls.stop_named_session(
                config, fb_ep, fallback_endpoint=None, _allow_endpoint_fallback=False
            )
        if _is_session_already_gone(target, diag_lower):
            logger.info("Colab session %s already absent during stop (%s)", target, diag[-160:])
            return True
        logger.warning(
            "Failed to stop Colab session %s (rc=%d: %s). Manual cleanup: %s",
            target,
            cp.returncode,
            diag[-240:],
            manual_cmd,
        )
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

    def _format_manual_stop_cmd(
        self, sess: str, *, state_file_override: object = _UNSET_STATE
    ) -> str:
        colab_bin = self._colab_bin or self.config.colab_binary or "colab"
        eff_state = (
            self._state_file
            if state_file_override is _UNSET_STATE
            else state_file_override
        )
        cmd = [
            *self._base_global_args(
                colab_bin,
                self.config,
                state_file=eff_state if isinstance(eff_state, Path) else None,
            ),
            "stop",
            "-s",
            sess,
        ]
        return shlex.join(cmd)

    def _record_pending_stop(
        self,
        sess: str,
        *,
        state_file: object = _UNSET_STATE,
        is_ephemeral: bool | None = None,
    ) -> None:
        eff_state = (
            self._state_file if state_file is _UNSET_STATE else state_file
        )
        eff_ephem = (
            self._ephemeral_state_file if is_ephemeral is None else bool(is_ephemeral)
        )
        if sess not in self._pending_stop_sessions:
            self._pending_stop_sessions.append(sess)
        self._pending_stop_state_files[sess] = (
            eff_state if isinstance(eff_state, Path) else None
        )
        if eff_ephem and isinstance(eff_state, Path):
            self._ephemeral_state_files_to_clean.add(eff_state)

    def _clear_pending_stop(self, sess: str) -> None:
        self._pending_stop_sessions = [
            s for s in self._pending_stop_sessions if s != sess
        ]
        self._pending_stop_state_files.pop(sess, None)

    def _capture_session_endpoint(
        self,
        sess_name: str,
        *,
        state_file_override: object = _UNSET_STATE,
        entries: list[tuple[str, str, str]] | None = None,
        query_cli_fallback: bool = True,
    ) -> str | None:
        """Capture backend `endpoint` for *sess_name* from `sessions.json` or `colab sessions`."""
        if not sess_name:
            return None
        eff_state = (
            self._state_file
            if state_file_override is _UNSET_STATE
            else state_file_override
        )
        eff_state_path = eff_state if isinstance(eff_state, Path) else None
        ep = _read_session_endpoint_from_state_file(eff_state_path, sess_name)
        if not ep and entries:
            ep = next(
                (e for n, e, _hw in entries if n == sess_name and e and e != "?"),
                None,
            )
        if not ep and query_cli_fallback:
            queried = self._list_session_entries(state_file_override=state_file_override)
            if queried:
                ep = next(
                    (e for n, e, _hw in queried if n == sess_name and e and e != "?"),
                    None,
                )
        if ep:
            ep_clean = ep.strip()
            try:
                validate_colab_session_name(ep_clean)
            except ValueError:
                return None
            self._session_endpoints[sess_name] = ep_clean
            return ep_clean
        return None

    def _stop_session_checked(
        self,
        sess: str,
        *,
        timeout_sec: float = 45.0,
        state_file_override: object = _UNSET_STATE,
        _allow_endpoint_fallback: bool = True,
    ) -> bool:
        """Stop `sess` and return True iff confirmed stopped or already absent."""
        eff_state = (
            self._state_file
            if state_file_override is _UNSET_STATE
            else state_file_override
        )
        eff_state_path = eff_state if isinstance(eff_state, Path) else None
        is_ephem = bool(
            eff_state_path is not None
            and (
                (self._ephemeral_state_file and eff_state_path == self._state_file)
                or eff_state_path in self._ephemeral_state_files_to_clean
            )
        )
        owned_ep = self._session_endpoints.get(sess)
        target, fallback_ep, allow_fallback = _resolve_stop_target(
            sess,
            owned_ep=owned_ep,
            state_file_path=eff_state_path,
            is_ephemeral_store=is_ephem,
            allow_endpoint_fallback=_allow_endpoint_fallback,
        )
        manual_cmd = self._format_manual_stop_cmd(
            target, state_file_override=state_file_override
        )
        try:
            cp = self._run_colab(
                ["stop", "-s", target],
                timeout_sec=timeout_sec,
                state_file_override=state_file_override,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Failed to stop Colab session %s (%s); preserving state file for retry. "
                "Manual cleanup: %s",
                target,
                _redact_colab_secrets(str(exc)),
                manual_cmd,
            )
            return False
        diag = _redact_colab_secrets(f"{cp.stdout}\n{cp.stderr}".strip())
        diag_lower = diag.lower()
        if any(tok in diag_lower for tok in _AUTH_PROMPT_TOKENS):
            logger.warning(
                "Failed to stop Colab session %s (not authenticated, rc=%d: %s); preserving state file for retry. "
                "Manual cleanup: %s",
                target,
                cp.returncode,
                diag[-240:],
                manual_cmd,
            )
            return False
        if cp.returncode == 0:
            logger.info("Stopped Colab session %s", target)
            return True
        if (
            allow_fallback
            and fallback_ep
            and fallback_ep != target
            and _is_friendly_name_not_found(target, diag_lower)
        ):
            logger.info(
                "Colab session %s returned not found during stop; retrying via backend endpoint %s",
                target,
                fallback_ep,
            )
            return self._stop_session_checked(
                fallback_ep,
                timeout_sec=timeout_sec,
                state_file_override=state_file_override,
                _allow_endpoint_fallback=False,
            )
        if _is_session_already_gone(target, diag_lower):
            logger.info(
                "Colab session %s already absent during stop (%s)",
                target,
                diag[-160:],
            )
            return True
        logger.warning(
            "Failed to stop Colab session %s (rc=%d: %s); preserving state file for retry. "
            "Manual cleanup: %s",
            target,
            cp.returncode,
            diag[-240:],
            manual_cmd,
        )
        return False

    def close(self) -> None:
        """Release any agent-provisioned Colab VM so idle compute units are never burned."""
        with _defer_sigterm_exit(), self._session_lock:
            self._close_unlocked()

    def _close_if_matching(
        self,
        expected_session: str | None,
        expected_generation: int | None = None,
    ) -> bool:
        """Release the active session (or flush pending stops when idle) only if generation matches."""
        with _defer_sigterm_exit(), self._session_lock:
            if (
                expected_generation is not None
                and self._session_generation != expected_generation
            ):
                return False
            if expected_session is None:
                if self._active_session is not None:
                    return False
            elif self._active_session not in (expected_session, None):
                return False
            self._close_unlocked()
            return True

    def _close_unlocked(self) -> None:
        with self._session_lock:
            sess = self._active_session
            owns = self._owns_session
            self._active_session = None
            self._owns_session = False
            self._session_setup_done = False

            to_stop: list[str] = [
                target
                for target in self._pending_stop_sessions
                if not (self.config.keep_alive and sess and target == sess)
            ]
            if sess and owns and not self.config.keep_alive and sess not in to_stop:
                to_stop.append(sess)

            remaining_failed: list[str] = []
            if to_stop:
                if not self._colab_bin:
                    remaining_failed.extend(to_stop)
                else:
                    for target in to_stop:
                        target_sf = self._pending_stop_state_files.get(
                            target, self._state_file
                        )
                        if not self._stop_session_checked(
                            target,
                            timeout_sec=45.0,
                            state_file_override=target_sf,
                        ):
                            remaining_failed.append(target)
                            if target not in self._pending_stop_state_files:
                                self._pending_stop_state_files[target] = target_sf
                        else:
                            self._pending_stop_state_files.pop(target, None)

            self._pending_stop_sessions = remaining_failed
            pending_sf_refs = {
                self._pending_stop_state_files.get(t, self._state_file)
                for t in remaining_failed
            }

            ephem_candidates: set[Path] = set(self._ephemeral_state_files_to_clean)
            if (
                self._state_file is not None
                and self._ephemeral_state_file
                and not self.config.keep_alive
            ):
                ephem_candidates.add(self._state_file)

            for sf_path in list(ephem_candidates):
                if sf_path in pending_sf_refs:
                    continue
                for p in (
                    sf_path,
                    Path(f"{sf_path}.lock"),
                    Path(f"{sf_path}.sandbox.lock"),
                ):
                    try:
                        if p.exists():
                            p.unlink()
                    except OSError:
                        pass
                self._ephemeral_state_files_to_clean.discard(sf_path)

    def _ensure_ephemeral_state_file(self) -> None:
        """Switch to an isolated ephemeral session state file so user stores are never mutated."""
        if not self._ephemeral_state_file or self._state_file is None:
            self._use_default_store = False
            self._state_file = self.workdir / f"_colab_cli_sessions_{uuid.uuid4().hex[:6]}.json"
            self._ephemeral_state_file = True

    def _invalidate_dead_session(
        self,
        expected_session: str | None = None,
        *,
        expected_generation: int | None = None,
    ) -> None:
        """Clear cached warm-session state when the remote Colab VM has expired or disconnected."""
        with _defer_sigterm_exit(), self._session_lock:
            stale = self._active_session
            if expected_session is not None and stale != expected_session:
                return
            if (
                expected_generation is not None
                and self._session_generation != expected_generation
            ):
                return
            was_owned = self._owns_session
            self._active_session = None
            self._owns_session = False
            self._session_setup_done = False
            self._allocated_hardware = ""
            if stale and not was_owned:
                self._invalidated_attached_sessions.add(stale)
            elif stale and was_owned:
                self._invalidated_owned_sessions.add(stale)
            if stale and self._colab_bin and was_owned:
                if not self.config.keep_alive:
                    self._record_pending_stop(stale)
                    if self._stop_session_checked(stale, timeout_sec=30.0):
                        self._clear_pending_stop(stale)
                try:
                    self._run_colab(["sessions"], timeout_sec=20.0)
                except Exception:  # noqa: BLE001
                    pass
            if stale and not was_owned and not self.config.keep_alive:
                self._ensure_ephemeral_state_file()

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
        self,
        sub_args: list[str],
        *,
        timeout_sec: float = 120.0,
        state_file_override: object = _UNSET_STATE,
    ) -> subprocess.CompletedProcess[str]:
        if not self._colab_bin:
            raise RuntimeError(
                f"Colab CLI binary {self.config.colab_binary!r} not found. "
                "Install via `uv tool install google-colab-cli`."
            )
        eff_state = (
            self._state_file
            if state_file_override is _UNSET_STATE
            else state_file_override
        )
        cmd = [
            *self._base_global_args(
                self._colab_bin,
                self.config,
                state_file=eff_state if isinstance(eff_state, Path) else None,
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

    def _list_session_entries(
        self, *, state_file_override: object = _UNSET_STATE
    ) -> list[tuple[str, str, str]] | None:
        try:
            cp = self._run_colab(
                ["sessions"],
                timeout_sec=20.0,
                state_file_override=state_file_override,
            )
            if cp.returncode != 0:
                return None
            combined_lower = f"{cp.stdout}\n{cp.stderr}".lower()
            if any(tok in combined_lower for tok in _AUTH_PROMPT_TOKENS):
                return None
            clean_out, _ = _clean_colab_stdout(cp.stdout)
            return _parse_session_entries(clean_out)
        except Exception:  # noqa: BLE001
            return None

    def _fresh_session_name(
        self, *, exclude: set[str] | frozenset[str] = frozenset()
    ) -> str:
        """Generate a unique `rc-<hex>` session name not colliding with pending/invalidated/existing names."""
        while True:
            cand = f"rc-{uuid.uuid4().hex[:8]}"
            if (
                cand not in self._pending_stop_sessions
                and cand not in self._invalidated_attached_sessions
                and cand not in self._invalidated_owned_sessions
                and cand not in exclude
            ):
                return cand

    def _probe_existing_sessions_stdout(
        self, *, state_file_override: object = _UNSET_STATE
    ) -> str:
        """Probe `colab sessions` with brief retry; fail closed on persistent error/timeout."""
        last_err = "unknown error"
        max_attempts = 1 + len(_ATTACH_PROBE_RETRY_BACKOFF_SEC)
        for attempt in range(max_attempts):
            try:
                cp = self._run_colab(
                    ["sessions"],
                    timeout_sec=30.0,
                    state_file_override=state_file_override,
                )
            except subprocess.TimeoutExpired as exc:
                last_err = f"timed out after 30s ({_redact_colab_secrets(str(exc))})"
            except OSError as exc:
                last_err = f"OS error ({_redact_colab_secrets(str(exc))})"
            else:
                combined_lower = f"{cp.stdout}\n{cp.stderr}".lower()
                if any(tok in combined_lower for tok in _AUTH_PROMPT_TOKENS):
                    diag = _combine_colab_diag(cp.stdout, cp.stderr, max_chars=300)
                    raise RuntimeError(
                        f"Failed to probe existing Colab session {self.config.session_name!r}: "
                        f"not yet authenticated (rc={cp.returncode}): {diag}"
                    )
                if cp.returncode == 0:
                    clean_out, _ = _clean_colab_stdout(cp.stdout)
                    return clean_out
                diag = _combine_colab_diag(cp.stdout, cp.stderr, max_chars=300)
                last_err = f"rc={cp.returncode}: {diag}" if diag else f"rc={cp.returncode}"
            if attempt < len(_ATTACH_PROBE_RETRY_BACKOFF_SEC):
                delay = _ATTACH_PROBE_RETRY_BACKOFF_SEC[attempt]
                logger.warning(
                    "Colab attach probe `colab sessions` failed for %s (%s); retrying in %.1fs...",
                    self.config.session_name,
                    last_err,
                    delay,
                )
                if delay > 0:
                    time.sleep(delay)
        raise RuntimeError(
            f"Failed to probe existing Colab session {self.config.session_name!r} "
            f"via `colab sessions` ({last_err}); refusing to run `colab new -s "
            f"{self.config.session_name}` while session state is unknown."
        )

    def _list_orphan_endpoints(self) -> set[str] | None:
        entries = self._list_session_entries()
        if entries is None:
            return None
        return {ep for name, ep, _hw in entries if name == "?"}

    def _reconcile_timed_out_allocation(
        self,
        sess_name: str,
        pre_entries: list[tuple[str, str, str]] | None,
        *,
        requested_hw: str = "",
    ) -> bool:
        """Reconcile a timed-out `colab new` safely without killing pre-existing or `[?]` VMs.

        Only stops `sess_name` when it maps to an endpoint genuinely newly created after
        `pre_entries` in this sandbox's own session store. Pre-existing endpoints and newly
        observed `[?]` endpoints are never auto-stopped. When post-timeout inspection fails
        (`post_entries is None`), conservatively queues `sess_name` for stop (unless it was
        already present in `pre_entries`) and returns False so callers rotate `sess_name`.

        Returns False iff `sess_name` is not safe to reuse (so callers must rotate `sess_name`
        before retrying to avoid overwriting an existing or unstopped stop handle).
        """
        with _defer_sigterm_exit():
            return self._reconcile_timed_out_allocation_unlocked(
                sess_name,
                pre_entries,
                requested_hw=requested_hw,
            )

    def _reconcile_timed_out_allocation_unlocked(
        self,
        sess_name: str,
        pre_entries: list[tuple[str, str, str]] | None,
        *,
        requested_hw: str = "",
    ) -> bool:
        pre_has_sess = bool(
            pre_entries is not None
            and any(sess_name in (name, ep) for name, ep, _hw in pre_entries)
        )
        pre_eps = (
            {ep for _name, ep, _hw in pre_entries}
            if pre_entries is not None
            else set()
        )
        refuse_unverified_named = bool(
            pre_entries is None
            and sess_name == self.config.session_name
            and not self._ephemeral_state_file
        )
        raw_pre_list_ep = _read_session_endpoint_from_state_file(
            self._state_file, sess_name
        )
        post_entries = self._list_session_entries()
        if post_entries is None:
            if pre_has_sess:
                logger.warning(
                    "Timed-out `colab new -s %s` and post-check `colab sessions` failed; "
                    "%s was pre-existing so not auto-stopping it, rotating session name.",
                    sess_name,
                    sess_name,
                )
                return False
            if refuse_unverified_named:
                logger.warning(
                    "Timed-out `colab new -s %s` with both pre-snapshot and post-check unavailable; "
                    "refusing to queue potentially pre-existing named session for stop and rotating session name.",
                    sess_name,
                )
                return False
            if raw_pre_list_ep and raw_pre_list_ep in pre_eps:
                logger.warning(
                    "Timed-out `colab new -s %s` and post-check `colab sessions` failed; "
                    "state file endpoint %s was pre-existing so refusing to queue stop and rotating session name.",
                    sess_name,
                    raw_pre_list_ep,
                )
                return False
            if raw_pre_list_ep:
                self._session_endpoints[sess_name] = raw_pre_list_ep
            logger.warning(
                "Timed-out `colab new -s %s` and post-check `colab sessions` failed; "
                "conservatively queuing %s for stop and rotating session name.",
                sess_name,
                sess_name,
            )
            self._record_pending_stop(sess_name)
            return False

        owned_post = [
            (name, ep, hw)
            for name, ep, hw in post_entries
            if name == sess_name
        ]
        ep_collisions = [
            (name, ep, hw)
            for name, ep, hw in post_entries
            if ep == sess_name and name != sess_name
        ]
        if owned_post:
            ep_candidates = owned_post
            if pre_entries is not None:
                pre_pairs = {(name, ep) for name, ep, _hw in pre_entries}
                pre_eps = {ep for _name, ep, _hw in pre_entries}
                newly_created = [
                    (name, ep, hw)
                    for name, ep, hw in owned_post
                    if (name, ep) not in pre_pairs and ep not in pre_eps
                ]
                if not newly_created:
                    logger.warning(
                        "Timed-out `colab new -s %s` found only pre-existing endpoint(s) %s; "
                        "refusing to stop pre-existing session and rotating session name.",
                        sess_name,
                        [ep for _n, ep, _h in owned_post],
                    )
                    return False
                ep_candidates = newly_created
            elif sess_name == self.config.session_name and not self._ephemeral_state_file:
                logger.warning(
                    "Timed-out `colab new -s %s` with unavailable pre-snapshot; "
                    "refusing to stop potentially pre-existing named session and rotating session name.",
                    sess_name,
                )
                return False

            for _n, _ep, _hw in ep_candidates:
                if _ep and _ep != "?":
                    try:
                        validate_colab_session_name(_ep)
                        self._session_endpoints[sess_name] = _ep
                        break
                    except ValueError:
                        pass
            logger.warning(
                "Timed-out `colab new` left provably newly created session %s in store; stopping it...",
                sess_name,
            )
            self._record_pending_stop(sess_name)
            if not self._stop_session_checked(sess_name, timeout_sec=30.0):
                return False
            self._clear_pending_stop(sess_name)
            return True

        if ep_collisions:
            logger.warning(
                "Timed-out `colab new -s %s` collided with untracked/other endpoint ID %s; "
                "refusing to auto-stop it and rotating session name.",
                sess_name,
                [(n, e) for n, e, _h in ep_collisions],
            )
            return False

        if raw_pre_list_ep:
            if pre_has_sess or refuse_unverified_named or raw_pre_list_ep in pre_eps:
                logger.warning(
                    "Timed-out `colab new -s %s` had state file endpoint %s, but ownership "
                    "is pre-existing or unverified; refusing to auto-stop and rotating session name.",
                    sess_name,
                    raw_pre_list_ep,
                )
                return False
            other_named_match = [
                (name, ep, hw)
                for name, ep, hw in post_entries
                if ep == raw_pre_list_ep and name not in ("?", sess_name)
            ]
            if other_named_match:
                logger.warning(
                    "Timed-out `colab new -s %s` state file endpoint %s is owned by another "
                    "named session %s; refusing to auto-stop and rotating session name.",
                    sess_name,
                    raw_pre_list_ep,
                    [(n, e) for n, e, _h in other_named_match],
                )
                return False
            self._session_endpoints[sess_name] = raw_pre_list_ep
            still_mapped = (
                _read_session_endpoint_from_state_file(self._state_file, sess_name)
                == raw_pre_list_ep
            )
            stop_target = sess_name if still_mapped else raw_pre_list_ep
            logger.warning(
                "Timed-out `colab new -s %s` left provably newly created endpoint %s "
                "(captured from state file before `colab sessions`); stopping %s...",
                sess_name,
                raw_pre_list_ep,
                stop_target,
            )
            self._record_pending_stop(stop_target)
            stopped = (
                self._stop_session_checked(sess_name, timeout_sec=30.0)
                if still_mapped
                else self._stop_session_checked(
                    raw_pre_list_ep,
                    timeout_sec=30.0,
                    _allow_endpoint_fallback=False,
                )
            )
            if not stopped:
                return False
            self._clear_pending_stop(stop_target)
            return True

        if pre_entries is None:
            return True

        pre_all_eps = {ep for _name, ep, _hw in pre_entries}
        new_orphans = [
            (ep, hw)
            for name, ep, hw in post_entries
            if name == "?" and ep not in pre_all_eps
        ]
        if not new_orphans:
            return True

        # Exclude endpoints already tracked as named sessions in the default store.
        if self._state_file is not None:
            default_entries = self._list_session_entries(state_file_override=None)
            if default_entries is not None:
                default_named_eps = {
                    ep for name, ep, _hw in default_entries if name != "?"
                }
                new_orphans = [
                    (ep, hw) for ep, hw in new_orphans if ep not in default_named_eps
                ]

        if requested_hw:
            req_upper = requested_hw.upper()
            new_orphans = [
                (ep, hw) for ep, hw in new_orphans if req_upper in hw.upper()
            ]

        if not new_orphans:
            return True

        ep_desc = ", ".join(f"{ep} (Hardware: {hw})" for ep, hw in sorted(new_orphans))
        stop_hints = "; ".join(f"colab stop -s {ep}" for ep, _hw in sorted(new_orphans))
        logger.warning(
            "Colab `new -s %s` timed out; detected new untracked [?] endpoint(s) %s. "
            "Not auto-stopping because [?] ownership cannot be proven across concurrent/manual sessions. "
            "If orphaned, stop manually via: %s",
            sess_name,
            ep_desc,
            stop_hints,
        )
        return True

    def _hardware_candidates(self) -> list[tuple[str, str]]:
        if self.config.tpu:
            return [("tpu", self.config.tpu.strip())]
        if self.config.gpu:
            primary = self.config.gpu.strip()
            chain = [("gpu", primary)]
            seen = {primary.upper()}
            raw_fallbacks = list(self.config.gpu_fallbacks)
            if (
                primary.upper() == "H100"
                and "A100" not in {fb.strip().upper() for fb in raw_fallbacks if fb.strip()}
                and any(fb.strip().upper() == "L4" for fb in raw_fallbacks)
            ):
                l4_idx = next(
                    i for i, fb in enumerate(raw_fallbacks) if fb.strip().upper() == "L4"
                )
                raw_fallbacks.insert(l4_idx, "A100")
            for fb in raw_fallbacks:
                fb_clean = fb.strip()
                if fb_clean and fb_clean.upper() not in seen:
                    chain.append(("gpu", fb_clean))
                    seen.add(fb_clean.upper())
            return chain
        return [("cpu", "")]

    def _set_active_session_guarded(self, sess_name: str, *, owns: bool) -> None:
        prev_sess = self._active_session
        prev_owns = self._owns_session
        if (
            prev_sess
            and prev_owns
            and not self.config.keep_alive
            and prev_sess != sess_name
        ):
            self._record_pending_stop(prev_sess)
        self._active_session = sess_name
        self._owns_session = owns

    def _ensure_session(self) -> str:
        with self._session_lock:
            return self._ensure_session_locked()

    def _ensure_session_locked(self) -> str:
        if self._active_session:
            active_now = self._active_session
            active_gen = self._session_generation
            self._ensure_bound_session = (active_now, active_gen)
            try:
                self._run_session_bootstrap_once(active_now)
                return active_now
            except _SessionLostDuringBootstrapError as exc:
                logger.warning(
                    "Colab session %s lost during bootstrap (%s); invalidating...",
                    active_now,
                    _redact_colab_secrets(str(exc)),
                )
                self._invalidate_dead_session(
                    expected_session=active_now, expected_generation=active_gen
                )
                self._ensure_bound_session = None

        # Attach to an existing user-managed or round-shared session if present.
        # Fail closed if `colab sessions` cannot confirm whether `session_name` exists.
        attach_probe_entries: list[tuple[str, str, str]] | None = None
        if (
            self.config.session_name
            and self.config.session_name not in self._invalidated_attached_sessions
            and self.config.session_name not in self._invalidated_owned_sessions
            and self.config.session_name not in self._pending_stop_sessions
        ):
            validate_colab_session_name(self.config.session_name)
            explicit_state = (getattr(self.config, "state_file", "") or "").strip()
            if explicit_state:
                clean_list = self._probe_existing_sessions_stdout()
                attach_probe_entries = _parse_session_entries(clean_list)
                if _session_line_matches(clean_list, self.config.session_name):
                    self._set_active_session_guarded(
                        self.config.session_name, owns=False
                    )
                    attached_sess = self._active_session
                    assert attached_sess is not None
                    attached_gen = self._session_generation
                    self._ensure_bound_session = (attached_sess, attached_gen)
                    self._allocated_hardware = "attached"
                    self._capture_session_endpoint(
                        self.config.session_name,
                        entries=attach_probe_entries,
                        query_cli_fallback=False,
                    )
                    try:
                        self._run_session_bootstrap_once(attached_sess)
                        return attached_sess
                    except _SessionLostDuringBootstrapError as exc:
                        logger.warning(
                            "Attached Colab session %s lost during bootstrap (%s); re-provisioning isolated session...",
                            self.config.session_name,
                            _redact_colab_secrets(str(exc)),
                        )
                        self._invalidate_dead_session(
                            expected_session=attached_sess,
                            expected_generation=attached_gen,
                        )
                        self._ensure_bound_session = None
            else:
                clean_def = self._probe_existing_sessions_stdout(
                    state_file_override=None
                )
                parsed_def = _parse_session_entries(clean_def)
                if self._state_file is None and self._use_default_store:
                    attach_probe_entries = parsed_def
                elif self._ephemeral_state_file:
                    attach_probe_entries = [("?", ep, hw) for _n, ep, hw in parsed_def]
                if _session_line_matches(clean_def, self.config.session_name):
                    if (
                        not self._pending_stop_sessions
                        and self._state_file is not None
                        and self._ephemeral_state_file
                    ):
                        for p in (
                            self._state_file,
                            Path(f"{self._state_file}.lock"),
                            Path(f"{self._state_file}.sandbox.lock"),
                        ):
                            try:
                                if p.exists():
                                    p.unlink()
                            except OSError:
                                pass
                    self._use_default_store = True
                    self._state_file = None
                    self._ephemeral_state_file = False
                    self._set_active_session_guarded(
                        self.config.session_name, owns=False
                    )
                    attached_sess = self._active_session
                    assert attached_sess is not None
                    attached_gen = self._session_generation
                    self._ensure_bound_session = (attached_sess, attached_gen)
                    self._allocated_hardware = "attached"
                    self._capture_session_endpoint(
                        self.config.session_name,
                        state_file_override=None,
                        entries=parsed_def,
                        query_cli_fallback=False,
                    )
                    try:
                        self._run_session_bootstrap_once(attached_sess)
                        return attached_sess
                    except _SessionLostDuringBootstrapError as exc:
                        logger.warning(
                            "Attached Colab session %s lost during bootstrap (%s); re-provisioning isolated session...",
                            self.config.session_name,
                            _redact_colab_secrets(str(exc)),
                        )
                        self._invalidate_dead_session(
                            expected_session=attached_sess,
                            expected_generation=attached_gen,
                        )
                        self._ensure_bound_session = None

        attached_invalidated = bool(
            self.config.session_name
            and self.config.session_name in self._invalidated_attached_sessions
        )
        owned_invalidated = bool(
            self.config.session_name
            and self.config.session_name in self._invalidated_owned_sessions
        )
        if attached_invalidated and not self.config.keep_alive:
            self._ensure_ephemeral_state_file()
        candidate_sess = (
            ""
            if (attached_invalidated or owned_invalidated)
            else (self.config.session_name or "")
        )
        if not candidate_sess or candidate_sess in self._pending_stop_sessions:
            sess_name = self._fresh_session_name()
        else:
            sess_name = candidate_sess
        validate_colab_session_name(sess_name)
        candidates = self._hardware_candidates()
        errors: list[str] = []

        for idx, (hw_kind, hw_val) in enumerate(candidates):
            shape_attempts = (
                [True, False]
                if (
                    self.config.high_mem
                    and hw_kind == "gpu"
                    and hw_val.upper() in ("H100", "G4")
                )
                else [bool(self.config.high_mem)]
            )
            last_detail = ""
            for shape_idx, use_high_mem in enumerate(shape_attempts):
                registered_active = False
                reconciled_attempt = False
                timed_out_attempt = False
                lower_attempt = ""
                cp_new: subprocess.CompletedProcess[str] | None = None
                with _acquire_state_sandbox_lock(self._state_file):
                    pre_entries = self._list_session_entries()
                    if (
                        pre_entries is None
                        and idx == 0
                        and shape_idx == 0
                        and attach_probe_entries is not None
                    ):
                        pre_entries = list(attach_probe_entries)
                    pre_state_keys = _read_state_file_session_keys(self._state_file)
                    if (
                        pre_entries is not None
                        and any(
                            sess_name in (name, ep)
                            for name, ep, _hw in pre_entries
                        )
                    ) or sess_name in pre_state_keys:
                        logger.warning(
                            "Colab session %s already exists in store before `colab new`; "
                            "rotating to a fresh session name to avoid overwriting it.",
                            sess_name,
                        )
                        exclude_names: set[str] = {sess_name, *pre_state_keys}
                        if pre_entries is not None:
                            exclude_names.update(
                                tok
                                for name, ep, _hw in pre_entries
                                for tok in (name, ep)
                                if tok
                            )
                        sess_name = self._fresh_session_name(exclude=exclude_names)

                    # Clear any stale endpoint recorded from an earlier reconciled attempt
                    # before provisioning a fresh VM under `sess_name`.
                    self._session_endpoints.pop(sess_name, None)

                    new_args = ["new", "-s", sess_name]
                    if hw_kind == "gpu" and hw_val:
                        new_args.extend(["--gpu", hw_val])
                    elif hw_kind == "tpu" and hw_val:
                        new_args.extend(["--tpu", hw_val])
                    if use_high_mem:
                        new_args.append("--high-mem")

                    try:
                        try:
                            cp_new = self._run_colab(new_args, timeout_sec=180)
                        except subprocess.TimeoutExpired:
                            with _defer_sigterm_exit():
                                reusable = self._reconcile_timed_out_allocation(
                                    sess_name,
                                    pre_entries,
                                    requested_hw=hw_val or "CPU",
                                )
                                if not reusable:
                                    sess_name = self._fresh_session_name()
                                reconciled_attempt = True
                                timed_out_attempt = True
                        if not timed_out_attempt:
                            assert cp_new is not None
                            if cp_new.returncode == 0:
                                with _defer_sigterm_exit():
                                    self._set_active_session_guarded(
                                        sess_name, owns=True
                                    )
                                    self._ensure_bound_session = (
                                        sess_name,
                                        self._session_generation,
                                    )
                                    registered_active = True
                                    if sess_name not in self._provisioned_sessions:
                                        self._provisioned_sessions.append(sess_name)
                                    self._allocated_hardware = hw_val or "CPU"
                                    self._capture_session_endpoint(
                                        sess_name, query_cli_fallback=True
                                    )
                                    logger.info(
                                        "Provisioned Colab session %s (hardware=%s, high_mem=%s)",
                                        sess_name,
                                        self._allocated_hardware,
                                        use_high_mem,
                                    )
                            else:
                                with _defer_sigterm_exit():
                                    last_detail = _combine_colab_diag(
                                        cp_new.stdout, cp_new.stderr, max_chars=800
                                    )
                                    lower_attempt = last_detail.lower()
                                    pre_has_sess = bool(
                                        pre_entries is not None
                                        and any(
                                            sess_name in (name, ep)
                                            for name, ep, _hw in pre_entries
                                        )
                                    )
                                    should_reconcile = _is_new_reconcile_error(
                                        lower_attempt
                                    ) or (
                                        not pre_has_sess
                                        and _state_file_has_session(
                                            self._state_file, sess_name
                                        )
                                    )
                                    if should_reconcile:
                                        reusable = self._reconcile_timed_out_allocation(
                                            sess_name,
                                            pre_entries,
                                            requested_hw=hw_val or "CPU",
                                        )
                                        if not reusable:
                                            sess_name = self._fresh_session_name()
                                    reconciled_attempt = True
                    except BaseException:
                        with _defer_sigterm_exit():
                            if not registered_active and not reconciled_attempt:
                                pre_has_sess = bool(
                                    pre_entries is not None
                                    and any(
                                        sess_name in (name, ep)
                                        for name, ep, _hw in pre_entries
                                    )
                                )
                                pre_eps = (
                                    {ep for _name, ep, _hw in pre_entries}
                                    if pre_entries is not None
                                    else set()
                                )
                                refuse_unverified_named = bool(
                                    pre_entries is None
                                    and sess_name == self.config.session_name
                                    and not self._ephemeral_state_file
                                )
                                if not pre_has_sess and _state_file_has_session(
                                    self._state_file, sess_name
                                ):
                                    ep = _read_session_endpoint_from_state_file(
                                        self._state_file, sess_name
                                    )
                                    if not refuse_unverified_named and not (
                                        ep and ep in pre_eps
                                    ):
                                        if ep:
                                            self._session_endpoints[sess_name] = ep
                                        self._record_pending_stop(sess_name)
                                elif not pre_has_sess:
                                    reconcile_done = False
                                    try:
                                        self._reconcile_timed_out_allocation(
                                            sess_name,
                                            pre_entries,
                                            requested_hw=hw_val or "CPU",
                                        )
                                        reconcile_done = True
                                    except BaseException:
                                        if not reconcile_done and not refuse_unverified_named:
                                            ep = _read_session_endpoint_from_state_file(
                                                self._state_file, sess_name
                                            )
                                            if not (ep and ep in pre_eps):
                                                if ep:
                                                    self._session_endpoints[sess_name] = ep
                                                self._record_pending_stop(sess_name)
                        raise

                if timed_out_attempt:
                    last_detail = f"colab new timed out after 180s (high_mem={use_high_mem})"
                    shape_tag = "(high_mem)" if use_high_mem and len(shape_attempts) > 1 else ""
                    errors.append(f"{hw_kind}={hw_val or 'CPU'}{shape_tag}: {last_detail}")
                    if shape_idx == 0 and len(shape_attempts) > 1:
                        continue
                    break

                assert cp_new is not None
                if cp_new.returncode == 0:
                    if (
                        self.config.keep_alive
                        and self.config.session_name
                        and sess_name != self.config.session_name
                    ):
                        logger.warning(
                            "Colab session rotated from configured %s to %s under keep_alive=True; "
                            "manual cleanup: %s",
                            self.config.session_name,
                            sess_name,
                            self._format_manual_stop_cmd(sess_name),
                        )
                    prov_gen = self._session_generation
                    try:
                        self._run_session_bootstrap_once(sess_name)
                    except _SessionLostDuringBootstrapError as exc:
                        logger.warning(
                            "Newly provisioned Colab session %s lost during bootstrap (%s); invalidating...",
                            sess_name,
                            _redact_colab_secrets(str(exc)),
                        )
                        self._invalidate_dead_session(
                            expected_session=sess_name, expected_generation=prov_gen
                        )
                        self._ensure_bound_session = None
                        raise
                    return sess_name

                shape_tag = "(high_mem)" if use_high_mem and len(shape_attempts) > 1 else ""
                errors.append(
                    f"{hw_kind}={hw_val or 'CPU'}{shape_tag}: {last_detail[-300:]}"
                )
                if (
                    shape_idx == 0
                    and len(shape_attempts) > 1
                    and _is_high_mem_retry_error(lower_attempt)
                ):
                    logger.warning(
                        "Colab %s=%s rejected --high-mem (%s); retrying %s without --high-mem...",
                        hw_kind,
                        hw_val,
                        last_detail[-140:],
                        hw_val,
                    )
                    continue
                break

            lower = last_detail.lower()
            is_capacity = _is_capacity_error(lower)
            if not is_capacity or idx >= len(candidates) - 1:
                break
            logger.warning(
                "Colab %s=%s unavailable (%s); falling back to next accelerator...",
                hw_kind,
                hw_val,
                last_detail[-160:],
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

    def _confirm_upload_session_lost(
        self, sess_name: str, diag_lower: str
    ) -> bool:
        """Return True iff an upload error confirms *sess_name* is lost/expired."""
        if f"session '{sess_name.lower()}' not found" in diag_lower:
            return True
        if _is_ambiguous_upload_not_found(diag_lower):
            entries = self._list_session_entries()
            if entries is not None:
                return not any(name == sess_name for name, _ep, _hw in entries)
            return False
        return _is_session_lost_upload(sess_name, diag_lower)

    def _run_upload_cmd_with_retry(
        self, sess_name: str, local_path: Path, remote_path: str
    ) -> subprocess.CompletedProcess[str]:
        max_attempts = 1 + len(_UPLOAD_RETRY_BACKOFF_SEC)
        last_cp: subprocess.CompletedProcess[str] | None = None
        for attempt in range(max_attempts):
            try:
                cp = self._run_colab(
                    ["upload", "-s", sess_name, str(local_path), remote_path],
                    timeout_sec=240.0,
                )
            except subprocess.TimeoutExpired as exc:
                out_str = _decode_timeout_stream(exc.stdout)
                err_str = _decode_timeout_stream(exc.stderr).strip()
                err_detail = f"colab upload timed out after 240s: {_redact_colab_secrets(str(exc))}"
                if err_str:
                    err_detail = f"{err_detail}\n{err_str}"
                cp = subprocess.CompletedProcess(
                    args=["colab", "upload"],
                    returncode=-1,
                    stdout=out_str,
                    stderr=err_detail,
                )
            if cp.returncode == 0:
                return cp
            last_cp = cp
            diag = f"{cp.stdout}\n{cp.stderr}".lower()
            if _is_session_lost_upload(sess_name, diag) or _is_ambiguous_upload_not_found(
                diag
            ):
                return cp
            is_transient = _is_transient_upload_error(diag)
            if is_transient and attempt < len(_UPLOAD_RETRY_BACKOFF_SEC):
                delay = _UPLOAD_RETRY_BACKOFF_SEC[attempt]
                logger.warning(
                    "Transient Colab upload error on session %s (%s); retrying in %.1fs (%d/%d)...",
                    sess_name,
                    _combine_colab_diag(cp.stdout, cp.stderr, max_chars=140),
                    delay,
                    attempt + 1,
                    len(_UPLOAD_RETRY_BACKOFF_SEC),
                )
                if delay > 0:
                    time.sleep(delay)
                continue
            return cp
        assert last_cp is not None
        return last_cp

    def _upload_file(
        self,
        sess_name: str,
        local_path: Path,
        remote_path: str,
        *,
        skip_if_matching_size: bool = False,
        skip_if_exists: str = "",
    ) -> subprocess.CompletedProcess[str]:
        """Upload `local_path` to `remote_path`, automatically chunking files > 12 MiB."""
        fsize = local_path.stat().st_size
        parent_posix = Path(remote_path).parent.as_posix()
        needs_mkdir = parent_posix not in ("", ".", "/", "/content", "content")
        marker_clean = (skip_if_exists or "").strip()

        if skip_if_matching_size or marker_clean or needs_mkdir:
            prep_code = (
                "import os, pathlib\n"
                f"rp = pathlib.Path({remote_path!r})\n"
                "rp.parent.mkdir(parents=True, exist_ok=True)\n"
                "skip = False\n"
                f"if {bool(skip_if_matching_size)!r} and rp.is_file() and rp.stat().st_size == {fsize}:\n"
                "    skip = True\n"
                f"marker_raw = {marker_clean!r}\n"
                "if not skip and marker_raw:\n"
                "    mp = pathlib.Path(marker_raw)\n"
                "    if mp.is_dir():\n"
                "        skip = True\n"
                "    elif mp.is_file():\n"
                "        mtxt = mp.read_text(encoding='utf-8', errors='ignore').strip()\n"
                f"        skip = (int(mtxt) == {fsize}) if mtxt.isdigit() else bool(mtxt)\n"
                "print('__RC_SKIP_UPLOAD__:' + ('1' if skip else '0'))\n"
            )
            try:
                cp_prep = self._exec_inline_python(sess_name, prep_code, timeout_sec=60.0)
            except subprocess.TimeoutExpired as exc:
                err_str = _decode_timeout_stream(exc.stderr).strip()
                return subprocess.CompletedProcess(
                    args=["colab", "exec"],
                    returncode=-1,
                    stdout=_decode_timeout_stream(exc.stdout),
                    stderr=(
                        f"colab upload prep timed out after 60s: {_redact_colab_secrets(str(exc))}"
                        + (f"\n{err_str}" if err_str else "")
                    ),
                )
            if cp_prep.returncode != 0:
                return cp_prep
            if "__RC_SKIP_UPLOAD__:1" in cp_prep.stdout:
                return cp_prep

        if fsize <= _UPLOAD_CHUNK_BYTES:
            return self._run_upload_cmd_with_retry(sess_name, local_path, remote_path)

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
                        cp_part = self._run_upload_cmd_with_retry(
                            sess_name, local_part, remote_part
                        )
                    finally:
                        try:
                            local_part.unlink()
                        except OSError:
                            pass
                    if cp_part.returncode != 0:
                        if remote_parts:
                            self._cleanup_remote_parts(sess_name, remote_parts)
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
            try:
                return self._exec_inline_python(sess_name, assemble_code, timeout_sec=180.0)
            except subprocess.TimeoutExpired as exc:
                if remote_parts:
                    self._cleanup_remote_parts(sess_name, remote_parts)
                err_str = _decode_timeout_stream(exc.stderr).strip()
                return subprocess.CompletedProcess(
                    args=["colab", "exec"],
                    returncode=-1,
                    stdout=_decode_timeout_stream(exc.stdout),
                    stderr=(
                        f"colab chunk assembly timed out after 180s: {_redact_colab_secrets(str(exc))}"
                        + (f"\n{err_str}" if err_str else "")
                    ),
                )
        except Exception:
            if remote_parts:
                self._cleanup_remote_parts(sess_name, remote_parts)
            raise

    def _cleanup_remote_parts(self, sess_name: str, remote_parts: list[str]) -> None:
        cleanup_code = (
            "import pathlib\n"
            f"for p in {remote_parts!r}:\n"
            "    pathlib.Path(p).unlink(missing_ok=True)\n"
        )
        try:
            self._exec_inline_python(sess_name, cleanup_code, timeout_sec=30.0)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _build_inline_subproc_source(
        cmd_expr: str,
        *,
        exit_marker: str,
        remote_timeout_sec: int,
    ) -> str:
        """Build inline Python that runs a child process in its own session and pumps pipes to IOPub."""
        return (
            "import os, signal, subprocess, sys, threading\n"
            f"_cmd = {cmd_expr}\n"
            "proc = subprocess.Popen(\n"
            "    _cmd,\n"
            "    stdout=subprocess.PIPE,\n"
            "    stderr=subprocess.PIPE,\n"
            "    text=True,\n"
            "    encoding='utf-8',\n"
            "    errors='replace',\n"
            "    bufsize=1,\n"
            "    start_new_session=True,\n"
            ")\n"
            "def _pump(src, dst):\n"
            "    try:\n"
            "        for ln in src:\n"
            "            dst.write(ln)\n"
            "            dst.flush()\n"
            "    except Exception:\n"
            "        pass\n"
            "    finally:\n"
            "        try:\n"
            "            src.close()\n"
            "        except Exception:\n"
            "            pass\n"
            "t_out = threading.Thread(target=_pump, args=(proc.stdout, sys.stdout), daemon=True)\n"
            "t_err = threading.Thread(target=_pump, args=(proc.stderr, sys.stderr), daemon=True)\n"
            "t_out.start()\n"
            "t_err.start()\n"
            "try:\n"
            f"    rc = proc.wait(timeout={max(30, int(remote_timeout_sec))})\n"
            "except subprocess.TimeoutExpired:\n"
            "    rc = -1\n"
            "    try:\n"
            "        os.killpg(proc.pid, signal.SIGTERM)\n"
            "    except ProcessLookupError:\n"
            "        pass\n"
            "    except Exception:\n"
            "        pass\n"
            "    try:\n"
            "        proc.wait(timeout=5)\n"
            "    except Exception:\n"
            "        pass\n"
            "    try:\n"
            "        os.killpg(proc.pid, signal.SIGKILL)\n"
            "    except ProcessLookupError:\n"
            "        pass\n"
            "    except Exception:\n"
            "        pass\n"
            "    try:\n"
            "        proc.wait(timeout=5)\n"
            "    except Exception:\n"
            "        pass\n"
            f"    sys.stderr.write('Remote bootstrap subprocess timed out after {max(30, int(remote_timeout_sec))}s\\n')\n"
            "    sys.stderr.flush()\n"
            "except BaseException:\n"
            "    try:\n"
            "        os.killpg(proc.pid, signal.SIGKILL)\n"
            "    except ProcessLookupError:\n"
            "        pass\n"
            "    except Exception:\n"
            "        pass\n"
            "    try:\n"
            "        proc.wait(timeout=2)\n"
            "    except Exception:\n"
            "        pass\n"
            "    raise\n"
            "finally:\n"
            "    try:\n"
            "        os.killpg(proc.pid, signal.SIGKILL)\n"
            "    except ProcessLookupError:\n"
            "        pass\n"
            "    except Exception:\n"
            "        pass\n"
            "t_out.join(timeout=5)\n"
            "t_err.join(timeout=5)\n"
            f"sys.stdout.write(f'\\n{exit_marker}:{{rc}}\\n')\n"
            "sys.stdout.flush()\n"
            "sys.exit(1 if rc < 0 else rc)\n"
        )

    def _recover_kernel_after_bootstrap_timeout(
        self, sess_name: str, *, expected_generation: int | None = None
    ) -> None:
        with _defer_sigterm_exit(), self._session_lock:
            if self._active_session != sess_name or (
                expected_generation is not None
                and self._session_generation != expected_generation
            ):
                return
            if self._owns_session and not self.config.keep_alive:
                self._close_unlocked()
                return
            try:
                cp_rk = self._run_colab(
                    ["restart-kernel", "-s", sess_name], timeout_sec=30.0
                )
                if cp_rk.returncode != 0:
                    self._invalidate_dead_session(
                        expected_session=sess_name,
                        expected_generation=expected_generation,
                    )
            except Exception:  # noqa: BLE001
                self._invalidate_dead_session(
                    expected_session=sess_name,
                    expected_generation=expected_generation,
                )

    def _run_session_bootstrap_once(self, sess_name: str) -> None:
        if self._session_setup_done:
            return
        boot_gen = self._session_generation
        markers_map = dict(getattr(self.config, "bootstrap_upload_markers", ()) or ())
        for entry in getattr(self.config, "bootstrap_uploads", ()) or ():
            raw_src = entry[0]
            remote_dst = entry[1]
            entry_marker = (
                entry[2]
                if len(entry) >= 3 and entry[2]
                else markers_map.get(remote_dst, "")
            )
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
                skip_if_exists=entry_marker,
            )
            if cp_boot.returncode != 0:
                boot_diag = f"{cp_boot.stdout}\n{cp_boot.stderr}"
                boot_diag_lower = boot_diag.lower()
                msg = (
                    f"Colab bootstrap upload ({src_path.name} -> {remote_dst}) failed on {sess_name}: "
                    f"{_combine_colab_diag(cp_boot.stdout, cp_boot.stderr, max_chars=400)}"
                )
                if self._confirm_upload_session_lost(
                    sess_name, boot_diag_lower
                ) or (
                    not _is_ambiguous_upload_not_found(boot_diag_lower)
                    and _is_session_lost_exec(sess_name, boot_diag_lower)
                ):
                    raise _SessionLostDuringBootstrapError(msg)
                raise RuntimeError(msg)
        if self.config.packages:
            pkg_list = [str(p) for p in self.config.packages if str(p).strip()]
            if pkg_list:
                pkg_timeout = max(300.0, float(self.config.timeout_sec))
                pkg_code = self._build_inline_subproc_source(
                    f"[sys.executable, '-m', 'pip', 'install', '-q', *{pkg_list!r}]",
                    exit_marker="__RC_PKG_EXIT__",
                    remote_timeout_sec=max(60, int(pkg_timeout) - 30),
                )
                try:
                    cp_pkg = self._exec_inline_python(
                        sess_name,
                        pkg_code,
                        timeout_sec=pkg_timeout,
                    )
                except subprocess.TimeoutExpired as exc:
                    self._recover_kernel_after_bootstrap_timeout(
                        sess_name, expected_generation=boot_gen
                    )
                    err_s = _decode_timeout_stream(exc.stderr).strip()
                    suffix = f"\n{err_s[-300:]}" if err_s else ""
                    raise RuntimeError(
                        f"Colab package install failed on {sess_name} (timed out after {pkg_timeout:.0f}s): "
                        f"{_redact_colab_secrets(str(exc))}{suffix}"
                    ) from exc
                pkg_exit_matches = re.findall(
                    r"(?m)^__RC_PKG_EXIT__:(-?\d+)\r?$", cp_pkg.stdout
                )
                pkg_rc = int(pkg_exit_matches[-1]) if pkg_exit_matches else None
                pkg_diag = f"{cp_pkg.stdout}\n{cp_pkg.stderr}"
                pkg_diag_lower = pkg_diag.lower()
                pkg_failed = cp_pkg.returncode != 0 or pkg_rc != 0
                if pkg_failed:
                    detail = _combine_colab_diag(
                        cp_pkg.stdout, cp_pkg.stderr, max_chars=400
                    )
                    if not detail and pkg_rc is None:
                        detail = f"missing __RC_PKG_EXIT__ marker (colab exec rc={cp_pkg.returncode})"
                    msg = f"Colab package install failed on {sess_name}: {detail}"
                    pip_ran_remotely = (
                        (pkg_rc is not None and pkg_rc != 0)
                        or "calledprocesserror" in pkg_diag_lower
                    )
                    if not pip_ran_remotely and _is_session_lost_exec(
                        sess_name, pkg_diag_lower
                    ):
                        raise _SessionLostDuringBootstrapError(msg)
                    raise RuntimeError(msg)
        if self.config.setup_script.strip():
            setup_timeout = max(300.0, float(self.config.timeout_sec))
            setup_code = self._build_inline_subproc_source(
                f"['bash', '-lc', {self.config.setup_script!r}]",
                exit_marker="__RC_SETUP_EXIT__",
                remote_timeout_sec=max(60, int(setup_timeout) - 30),
            )
            try:
                cp_set = self._exec_inline_python(
                    sess_name,
                    setup_code,
                    timeout_sec=setup_timeout,
                )
            except subprocess.TimeoutExpired as exc:
                self._recover_kernel_after_bootstrap_timeout(
                    sess_name, expected_generation=boot_gen
                )
                err_s = _decode_timeout_stream(exc.stderr).strip()
                suffix = f"\n{err_s[-300:]}" if err_s else ""
                raise RuntimeError(
                    f"Colab setup_script failed on {sess_name} (timed out after {setup_timeout:.0f}s): "
                    f"{_redact_colab_secrets(str(exc))}{suffix}"
                ) from exc
            set_exit_matches = re.findall(
                r"(?m)^__RC_SETUP_EXIT__:(-?\d+)\r?$", cp_set.stdout
            )
            set_rc = int(set_exit_matches[-1]) if set_exit_matches else None
            if cp_set.returncode != 0 or set_rc != 0:
                set_diag = f"{cp_set.stdout}\n{cp_set.stderr}"
                detail = _combine_colab_diag(
                    cp_set.stdout, cp_set.stderr, max_chars=400
                )
                if not detail and set_rc is None:
                    detail = f"missing __RC_SETUP_EXIT__ marker (colab exec rc={cp_set.returncode})"
                msg = f"Colab setup_script failed on {sess_name}: {detail}"
                setup_script_exited = (set_rc is not None and set_rc != 0)
                if not setup_script_exited and _is_session_lost_exec(
                    sess_name, set_diag.lower()
                ):
                    raise _SessionLostDuringBootstrapError(msg)
                raise RuntimeError(msg)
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
        with self._session_lock:
            initial_gen = self._session_generation
        bound_session: tuple[str, int] | None = None
        try:
            for attempt in range(2):
                try:
                    with self._session_lock:
                        self._ensure_bound_session = None
                        try:
                            sess_name = self._ensure_session()
                            sess_gen = self._session_generation
                            bound_session = (sess_name, sess_gen)
                        except BaseException:
                            if self._ensure_bound_session is not None:
                                bound_session = self._ensure_bound_session
                            raise
                        finally:
                            self._ensure_bound_session = None
                except _SessionLostDuringBootstrapError as exc:
                    if attempt == 0:
                        logger.warning(
                            "Colab session lost during post-provision bootstrap (%s); retrying...",
                            _redact_colab_secrets(str(exc)),
                        )
                        continue
                    return SandboxResult(
                        returncode=-1,
                        stdout="",
                        stderr=_redact_colab_secrets(str(exc)),
                        elapsed_sec=time.monotonic() - t0,
                        metrics={},
                    )
                except Exception as exc:  # noqa: BLE001
                    return SandboxResult(
                        returncode=-1,
                        stdout="",
                        stderr=_redact_colab_secrets(str(exc)),
                        elapsed_sec=time.monotonic() - t0,
                        metrics={},
                    )

                try:
                    cp_up = self._upload_file(sess_name, bundle_local, bundle_remote)
                except subprocess.TimeoutExpired as exc:
                    err_str = _decode_timeout_stream(exc.stderr).strip()
                    return SandboxResult(
                        returncode=-1,
                        stdout=_decode_timeout_stream(exc.stdout),
                        stderr=(
                            f"Colab bundle upload failed (timed out): {_redact_colab_secrets(str(exc))}"
                            + (f"\n{err_str}" if err_str else "")
                        ),
                        elapsed_sec=time.monotonic() - t0,
                        metrics={},
                        timed_out=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    return SandboxResult(
                        returncode=-1,
                        stdout="",
                        stderr=f"Colab bundle upload failed: {_redact_colab_secrets(str(exc))}",
                        elapsed_sec=time.monotonic() - t0,
                        metrics={},
                    )
                if cp_up.returncode != 0:
                    up_diag = f"{cp_up.stdout}\n{cp_up.stderr}".lower()
                    up_diag_combined = _combine_colab_diag(
                        cp_up.stdout, cp_up.stderr, max_chars=400
                    )
                    if self._confirm_upload_session_lost(sess_name, up_diag):
                        logger.warning(
                            "Colab session %s lost during upload (%s); invalidating...",
                            sess_name,
                            up_diag_combined[-160:],
                        )
                        self._invalidate_dead_session(
                            expected_session=sess_name,
                            expected_generation=sess_gen,
                        )
                        if attempt == 0:
                            continue
                    return SandboxResult(
                        returncode=-1,
                        stdout="",
                        stderr=f"Colab bundle upload failed: {up_diag_combined}",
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
                    with _defer_sigterm_exit(), self._session_lock:
                        if (
                            self._active_session == sess_name
                            and self._session_generation == sess_gen
                        ):
                            if self._owns_session and not self.config.keep_alive:
                                self._close_unlocked()
                            else:
                                try:
                                    cp_rk = self._run_colab(
                                        ["restart-kernel", "-s", sess_name],
                                        timeout_sec=30.0,
                                    )
                                    if cp_rk.returncode != 0:
                                        self._invalidate_dead_session(
                                            expected_session=sess_name,
                                            expected_generation=sess_gen,
                                        )
                                except Exception:  # noqa: BLE001
                                    self._invalidate_dead_session(
                                        expected_session=sess_name,
                                        expected_generation=sess_gen,
                                    )
                    return SandboxResult(
                        returncode=-1,
                        stdout="",
                        stderr=f"Colab execution exceeded outer timeout ({effective_timeout + 90}s)",
                        elapsed_sec=elapsed,
                        metrics={},
                        timed_out=True,
                    )
                except OSError as exc:
                    return SandboxResult(
                        returncode=-1,
                        stdout="",
                        stderr=f"Colab exec failed: {_redact_colab_secrets(str(exc))}",
                        elapsed_sec=time.monotonic() - t0,
                        metrics={},
                    )

                elapsed = time.monotonic() - t0
                clean_stdout, meta = _clean_colab_stdout(cp_exec.stdout)
                if meta is None and cp_exec.returncode != 0:
                    exec_diag = f"{cp_exec.stdout}\n{cp_exec.stderr}".lower()
                    session_missing = _is_session_lost_exec(sess_name, exec_diag)
                    if session_missing:
                        logger.warning(
                            "Colab session %s lost before/during exec; invalidating...",
                            sess_name,
                        )
                        self._invalidate_dead_session(
                            expected_session=sess_name,
                            expected_generation=sess_gen,
                        )
                        if attempt == 0:
                            continue
                    elif any(tok in exec_diag for tok in _KERNEL_CRASH_TOKENS):
                        with _defer_sigterm_exit(), self._session_lock:
                            if (
                                self._active_session == sess_name
                                and self._session_generation == sess_gen
                            ):
                                try:
                                    cp_rk = self._run_colab(
                                        ["restart-kernel", "-s", sess_name],
                                        timeout_sec=30.0,
                                    )
                                    if cp_rk.returncode != 0:
                                        self._invalidate_dead_session(
                                            expected_session=sess_name,
                                            expected_generation=sess_gen,
                                        )
                                except Exception:  # noqa: BLE001
                                    self._invalidate_dead_session(
                                        expected_session=sess_name,
                                        expected_generation=sess_gen,
                                    )

                if meta is not None:
                    rc = int(meta.get("returncode", cp_exec.returncode))
                    timed_out = bool(meta.get("timed_out", False))
                    remote_elapsed = float(meta.get("elapsed_sec", elapsed))
                    stderr_out = _redact_colab_secrets(cp_exec.stderr)
                    if timed_out:
                        timeout_marker = (
                            f"CANDIDATE_EXECUTION_TIMEOUT: Candidate execution timed out "
                            f"after {effective_timeout}s"
                        )
                        stderr_out = (
                            f"{stderr_out.rstrip()}\n{timeout_marker}\n"
                            if stderr_out.strip()
                            else f"{timeout_marker}\n"
                        )
                else:
                    rc = -1
                    exec_diag_lower = f"{cp_exec.stdout}\n{cp_exec.stderr}".lower()
                    timed_out = (
                        "timeout waiting for" in exec_diag_lower
                        or "timed out" in exec_diag_lower
                    )
                    remote_elapsed = elapsed
                    colab_diag_lines = _extract_colab_diagnostic_lines(cp_exec.stdout)
                    diag_parts = [
                        part
                        for part in ("\n".join(colab_diag_lines).strip(), cp_exec.stderr.strip())
                        if part
                    ]
                    diag_detail = _redact_colab_secrets("\n".join(diag_parts))
                    prefix = (
                        f"Colab transport/runner error (colab exec rc={cp_exec.returncode}, "
                        "missing runner metadata)"
                    )
                    stderr_out = f"{prefix}: {diag_detail}" if diag_detail else prefix

                redacted_stdout = _redact_colab_secrets(clean_stdout)
                metrics = {} if meta is None else parse_metrics(redacted_stdout)
                return SandboxResult(
                    returncode=rc,
                    stdout=redacted_stdout,
                    stderr=stderr_out,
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
            with _defer_sigterm_exit():
                for tmp_fp in (bundle_local, runner_local):
                    try:
                        if tmp_fp.exists():
                            tmp_fp.unlink()
                    except OSError:
                        pass
                if not self.config.reuse_session:
                    if bound_session is not None:
                        self._close_if_matching(bound_session[0], bound_session[1])
                    else:
                        self._close_if_matching(None, initial_gen)
