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
import errno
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
import stat
import subprocess
import tarfile
import threading
import time
import unicodedata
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
    r"|(?<![a-z0-9_])error\s*(?:[:=]\s*)?404\b"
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
_METRIC_IDENT_SEG = r"(?:[^\W\d][\w.-]*|[0-9]+(?:\.[0-9]+)*[^\W\d][\w.-]*)"
_METRIC_IDENT_PAT = rf"{_METRIC_IDENT_SEG}(?:/{_METRIC_IDENT_SEG})*"
_COLON_METRIC_RE = re.compile(
    rf"^{_METRIC_IDENT_PAT}:[+-]?[0-9]+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?$"
)
_COLON_KEY_RE = re.compile(rf"^{_METRIC_IDENT_PAT}:$")
_FLOAT_COLON_METRIC_RE = re.compile(
    rf"^{_METRIC_IDENT_PAT}:(?:[+-]?[0-9]+\.[0-9]*(?:[eE][+-]?[0-9]+)?|[+-]?[0-9]+[eE][+-]?[0-9]+|[+-][0-9]+)$"
)
_SCALAR_NUM_RE = re.compile(r"^[+-]?[0-9]+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?[.,;!?)]*$")
_KV_SCALAR_METRIC_RE = re.compile(
    rf"^{_METRIC_IDENT_PAT}=[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$"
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
_INVALID_HEADER_VAL_PREFIX_RE = re.compile(
    rf"Invalid{_URLLIB3_WS}+leading{_URLLIB3_WS}+whitespace{_URLLIB3_WS}*,{_URLLIB3_WS}+reserved{_URLLIB3_WS}+character\(s\){_URLLIB3_WS}*,{_URLLIB3_WS}+or{_URLLIB3_WS}+return{_URLLIB3_WS}+character\(s\){_URLLIB3_WS}+in{_URLLIB3_WS}+header{_URLLIB3_WS}+value{_URLLIB3_WS}*:{_URLLIB3_WS}*",
    re.IGNORECASE,
)
_FAILED_PARSE_LINE_STOP_LA = (
    r"(?![ \t]*(?:\r?$|[╭│╰─]|Traceback\b)|[^\r\n]*Failed\s+to\s+parse:)"
)
_SPLIT_PROXY_SCHEME_PREFIX_PAT = "|".join(
    r"(?:\r\n|\n|\r)?".join(re.escape(ch) for ch in pfx)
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
    r"(Failed\s+to\s+parse:[ \t]*(?:\r\n|\n|\r)?)"
    r"("
    rf"(?:\\?['\"])?(?:{_SPLIT_PROXY_SCHEME_PREFIX_PAT})"
    rf"[^\r\n]*+(?:\r?\n{_FAILED_PARSE_LINE_STOP_LA}[^\r\n]++){{0,64}}+"
    rf"|(?!Failed\s+to\s+parse:)\S++(?:\r?\n{_FAILED_PARSE_LINE_STOP_LA}\S++){{0,64}}+"
    r")",
    re.IGNORECASE,
)
_FAILED_PARSE_PREFIX_RE = re.compile(
    r"Failed\s+to\s+parse:[ \t]*(?:\r\n|\n|\r)?", re.IGNORECASE
)
_FAILED_PARSE_BRANCH1_HEAD_RE = re.compile(
    rf"(?:\\?['\"])?(?:{_SPLIT_PROXY_SCHEME_PREFIX_PAT})", re.IGNORECASE
)
_FAILED_PARSE_LINE_STOP_PREFIX_RE = re.compile(
    r"[ \t]*(?:[\r\n]|$|[╭│╰─]|Traceback\b)", re.IGNORECASE
)
_FAILED_PARSE_ESC_SPLIT_RE = re.compile(rf"([ \t]*{_ESC_NL_PAT}[ \t]*|[ \t]+)")
_FAILED_PARSE_RAW_SPLIT_RE = re.compile(r"([ \t]*(?:\r\n|\n|\r)[ \t]*|[ \t]+)")
_FAILED_PARSE_NON_WS_RE = re.compile(r"\S+")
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
_TOKEN68_AUTH_SCHEMES = (
    r"(?:Bearer|Basic|Token|ApiKey|Api-Key|Negotiate|NTLM|HOBA|DPoP|Bot|Key|Session)"
)
_PARAM_AUTH_SCHEMES = (
    r"(?:Digest|AWS4-HMAC-SHA256|OAuth|Mutual|SCRAM-SHA-256|SCRAM-SHA-1|vapid|MAC|Hawk|Signature)"
)
_KNOWN_AUTH_SCHEMES = (
    r"(?:Bearer|Basic|Digest|Token|ApiKey|Api-Key|AWS4-HMAC-SHA256|OAuth|"
    r"Negotiate|NTLM|HOBA|Mutual|SCRAM-SHA-256|SCRAM-SHA-1|vapid|DPoP|"
    r"Bot|MAC|Hawk|Signature|Key|Session)"
)
_WRAP_HS_PAT = r"(?:[ \t]|\\\\t|\\t)"
_AUTH_SCHEME_OPT = (
    rf"(?:{_KNOWN_AUTH_SCHEMES}{_WRAP_HS_PAT}+|(?!{_KNOWN_AUTH_SCHEMES}{_WRAP_HS_PAT}+))"
)
_BENIGN_LOG_KEYS = (
    r"(?:status|status_code|http_status|code|rc|method|host|path|url|err|error|"
    r"msg|message|level|latency|latency_ms|elapsed|duration|duration_ms|timeout|"
    r"attempt|retry|retries|request_id|req_id|trace_id|span_id|pid|ts|time|"
    r"timestamp|ip|addr|port|bytes|size|len|endpoint|service|worker|env|stage|"
    r"step|phase|node|pod|region|zone)"
)
_AUTH_TOK_CHAR = r"[^&\s\"'\\<>)}\],;│┃║╭╰─┏┗━╔╚═|]"
_AUTH_UNQUOTED_TOK = (
    rf"(?:{_AUTH_TOK_CHAR}++|\|++(?={_AUTH_TOK_CHAR}|;(?:{_AUTH_TOK_CHAR}|\|)))++"
    rf"(?:;(?:{_AUTH_TOK_CHAR}++|\|++(?={_AUTH_TOK_CHAR}|;(?:{_AUTH_TOK_CHAR}|\|)))++)*+"
)
_JSON1_DQUOTED_INNER = (
    r'(?:[^"\\\r\n]++|\\\\\\\\|\\\\\\"|\\\\(?!\\")|\\(?![\\"nr\r\n]))++'
)
_JSON2_DQUOTED_INNER = (
    r'(?:[^"\\\r\n]++|\\\\\\\\\\\\\\\\|\\\\\\\\\\\\\\"|\\\\\\\\(?!\\\\\\")|\\\\(?![\\"nr])|\\(?![\\"\r\n]))++'
)
_AUTH_PARAM_VAL = (
    r"(?:"
    rf'\\\\\\"(?:{_JSON2_DQUOTED_INNER})?\\\\\\"'
    rf'|\\"(?:{_JSON1_DQUOTED_INNER})?\\"'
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
_AUTH_RFC_PARAM_KEYS = (
    r"(?:nc|created|expires|oauth_timestamp|oauth_version|ts|timestamp|i|"
    r"qop|algorithm|alg|v|ver|version|id|keyid|ext|dlg|app)"
)
_BENIGN_LOG_KEYS_NON_RFC = (
    r"(?:status|status_code|http_status|code|rc|method|host|path|url|err|error|"
    r"msg|message|level|latency|latency_ms|elapsed|duration|duration_ms|timeout|"
    r"attempt|retry|retries|request_id|req_id|trace_id|span_id|pid|time|"
    r"ip|addr|port|bytes|size|len|endpoint|service|worker|env|stage|"
    r"step|phase|node|pod|region|zone)"
)
_AUTH_METRIC_KV_LA = (
    rf"(?!{_METRIC_IDENT_PAT}=[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?(?=$|[\s,;\"'\\<>)}}\]]))"
)
_AUTH_METRIC_KV_NON_RFC_LA = (
    rf"(?!(?!{_AUTH_RFC_PARAM_KEYS}=){_METRIC_IDENT_PAT}=[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?(?=$|[\s,;\"'\\<>)}}\]]))"
)
_AUTH_PARAM_NON_METRIC = (
    rf"(?!{_BENIGN_LOG_KEYS}=(?![^&\s\"'\\<>)}}\],;]*==)[^&\s\"'\\<>)}}\],;]+(?=[\s\"'\\<>)}}\],;]|$))"
    + _AUTH_METRIC_KV_LA
    + _AUTH_PARAM
)
_AUTH_PARAM_NON_METRIC_RFC = (
    rf"(?!{_BENIGN_LOG_KEYS_NON_RFC}=(?![^&\s\"'\\<>)}}\],;]*==)[^&\s\"'\\<>)}}\],;]+(?=[\s\"'\\<>)}}\],;]|$))"
    + _AUTH_METRIC_KV_NON_RFC_LA
    + _AUTH_PARAM
)
_AUTH_BRIDGE_PARAM = (
    rf"(?:host|port|method|path|url)=(?![^&\s\"'\\<>)}}\],;]*==){_AUTH_UNQUOTED_TOK}(?=[\s\"'\\<>)}}\],;]|$)"
)
_AUTH_SPACE_BRIDGE_PARAM = (
    rf"(?:host|port|method|path|url|ts|timestamp)=(?![^&\s\"'\\<>)}}\],;]*==){_AUTH_UNQUOTED_TOK}(?=[\s\"'\\<>)}}\],;]|$)"
)
_AUTH_COMMA_STEP = (
    r"(?:[ \t]*+,(?:[ \t]|\\\\t|\\t)*+"
    + _AUTH_BRIDGE_PARAM
    + r")*+[ \t]*+,(?:[ \t]|\\\\t|\\t)*+"
    + _AUTH_PARAM_NON_METRIC_RFC
)
_AUTH_PARAM_LIST_TAIL = r"(?:" + _AUTH_COMMA_STEP + r")*"
_AUTH_PARAM_LIST_TAIL_PLUS = r"(?:" + _AUTH_COMMA_STEP + r")+"
_AUTH_VAL_KNOWN = (
    r"(?:"
    + _AUTH_PARAM
    + _AUTH_PARAM_LIST_TAIL
    + r"|"
    + _AUTH_SINGLE_TOKEN
    + _AUTH_PARAM_LIST_TAIL_PLUS
    + r"|"
    + _AUTH_SINGLE_TOKEN
    + r")"
)
_AUTH_TOK_EXCL = r"&\s\"'\\<>)}\],;│┃║╭╰─┏┗━╔╚═|"
_AUTH_TAB_PARAM_KEYS = (
    r"(?:token|secret|key|auth|sig|signature|credential|cred|pass|password|passwd|"
    r"nonce|response|username|realm|oauth_[A-Za-z0-9_]+|api[_-]?key|access_token|"
    r"refresh_token|id_token|client_secret|mac|digest|hawk)"
)
_AUTH_TAB_PARAM = rf"{_AUTH_TAB_PARAM_KEYS}[ \t]*=[ \t]*{_AUTH_PARAM_VAL}"
_AUTH_TAB_NON_CRED_LA = (
    r"(?!(?:~|\.\.?)?/)"
    rf"(?!\d{{1,3}}(?:\.\d{{1,3}}){{3}}(?::\d{{1,5}})?(?=$|[{_AUTH_TOK_EXCL}]))"
    rf"(?!v?\d+(?:\.\d+)+(?=$|[{_AUTH_TOK_EXCL}]))"
    rf"(?!\d{{4}}-\d{{2}}-\d{{2}}(?:[T ]\d{{2}}:\d{{2}}(?::\d{{2}})?(?:\.\d+)?(?:Z|[+-]\d{{2}}:?\d{{2}})?)?(?=$|[{_AUTH_TOK_EXCL}]))"
    rf"(?!(?-i:(?:step|epoch|batch|iter|iteration|checkpoint|ckpt|run|rank|gpu|cpu|node|pod|"
    rf"worker|stage|phase|trial|fold|seed|train|eval|val|test|training|validation|testing|"
    rf"model|dataset|metric|loss|acc|status|log|msg|event|job|task|exp|experiment|"
    rf"Step|Epoch|Batch|Iter|Checkpoint|Ckpt|Run|Rank|Gpu|Cpu|Node|Pod|Worker|Stage|"
    rf"Phase|Trial|Fold|Seed|Train|Eval|Val|Test|Model|Dataset|Metric|Loss|Acc|Status)"
    rf"(?:[_.-](?:[0-9]++|v[0-9]++|[a-z]{{1,12}}|[A-Z]))++(?=$|[{_AUTH_TOK_EXCL}])))"
    rf"(?![A-Za-z_][A-Za-z0-9_.-]*+=(?!=)(?:[^{_AUTH_TOK_EXCL}]|"
    r'\\\\\\"(?!(?:[,}\])\s>;"]|\\"(?=[,}\])\s>;"]|$)|$))|\\"(?![,}\])\s>;"]|$)|"(?![,}\])\s>;]|$)|\x27(?![,}\])\s>;]|$)))'
)
_AUTH_TAB_CRED_LA = (
    _AUTH_TAB_NON_CRED_LA
    + r"(?:"
    r"(?:tok_|sk_|pk_|rp_|sec_|ghp_|gho_|glpat-|xox[baprs]-|ya29\.|(?-i:eyJ|AKIA|AIza))"
    rf"|(?=[A-Za-z0-9+/_-]{{2}}==(?=$|[{_AUTH_TOK_EXCL}]))"
    rf"|(?=[A-Za-z0-9+/_-]{{3}}=(?=$|[{_AUTH_TOK_EXCL}]))"
    r"(?:(?=[A-Za-z_-]*+[0-9+/])|(?-i:(?=[a-z0-9+/_-]*+[A-Z])(?=[A-Z0-9+/_-]*+[a-z])))"
    rf"|(?=[^{_AUTH_TOK_EXCL}]{{8}})"
    r"(?:"
    rf"(?=[^{_AUTH_TOK_EXCL}0-9]*+[0-9])(?=[^{_AUTH_TOK_EXCL}A-Za-z]*+[A-Za-z])"
    rf"|(?=[^{_AUTH_TOK_EXCL}=+/]*+[=+/])"
    rf"|(?=[^{_AUTH_TOK_EXCL}.]*+\.[^{_AUTH_TOK_EXCL}.]*+\.)"
    rf"|(?-i:(?=[^{_AUTH_TOK_EXCL}a-z]*+[a-z])(?=[^{_AUTH_TOK_EXCL}A-Z]*+[A-Z])(?=[^{_AUTH_TOK_EXCL}_.-]*+[_.-]))"
    rf"|(?-i:(?=(?:[^{_AUTH_TOK_EXCL}A-Z]*+[A-Z]){{3}})(?=(?:[^{_AUTH_TOK_EXCL}a-z]*+[a-z]){{3}}))"
    r")"
    r")"
)
_AUTH_UNKNOWN_CONT = (
    r"(?:"
    rf'\\\\\\"(?:{_JSON2_DQUOTED_INNER})?\\\\\\"'
    rf'|\\"(?:{_JSON1_DQUOTED_INNER})?\\"'
    r'|"(?:[^"\\\r\n]|\\.)*"'
    r"|'(?:[^'\\\r\n]|\\.)*'"
    r"|(?!\[REDACTED\])"
    rf"(?![A-Za-z][A-Za-z0-9_-]*{_WRAP_HS_PAT}*:(?:{_WRAP_HS_PAT}|$))"
    rf"(?!{_ANY_URI_SCHEME}://)"
    rf"(?!{_BENIGN_LOG_KEYS}=(?![^&\s\"'\\<>)}}\],;]*==)[^&\s\"'\\<>)}}\],;]*(?=[\s\"'\\<>)}}\],;]|$))"
    + _AUTH_METRIC_KV_NON_RFC_LA
    + rf"(?:{_AUTH_PARAM}|{_AUTH_UNQUOTED_TOK})"
    r")"
)
_AUTH_UNKNOWN_TAB_CONT = (
    r"(?:"
    rf'\\\\\\"(?:{_JSON2_DQUOTED_INNER})?\\\\\\"'
    rf'|\\"(?:{_JSON1_DQUOTED_INNER})?\\"'
    r'|"(?:[^"\\\r\n]|\\.)*"'
    r"|'(?:[^'\\\r\n]|\\.)*'"
    r"|(?!\[REDACTED\])"
    rf"(?![A-Za-z][A-Za-z0-9_-]*{_WRAP_HS_PAT}*:(?:{_WRAP_HS_PAT}|$))"
    rf"(?!{_ANY_URI_SCHEME}://)"
    rf"(?!{_BENIGN_LOG_KEYS}=(?![^&\s\"'\\<>)}}\],;]*==)[^&\s\"'\\<>)}}\],;]*(?=[\s\"'\\<>)}}\],;]|$))"
    + _AUTH_METRIC_KV_NON_RFC_LA
    + rf"(?:{_AUTH_TAB_PARAM}|{_AUTH_TAB_CRED_LA}{_AUTH_UNQUOTED_TOK})"
    r")"
)
_AUTH_SPACE_STEP = (
    r"(?: ++"
    + _AUTH_SPACE_BRIDGE_PARAM
    + r")*+ ++"
    + _AUTH_UNKNOWN_CONT
)
_AUTH_UNKNOWN_MIXED_TAIL = (
    r"(?:"
    + _AUTH_COMMA_STEP
    + r"|"
    + _AUTH_SPACE_STEP
    + r")*"
)
_AUTH_TAB_BRANCH_BODY = (
    r"(?:"
    + _AUTH_UNKNOWN_TAB_CONT
    + _AUTH_UNKNOWN_MIXED_TAIL
    + r"|"
    + rf"(?:{_AUTH_PARAM_NON_METRIC_RFC}|{_AUTH_BRIDGE_PARAM})"
    + r"(?:"
    + _AUTH_COMMA_STEP
    + r"|(?: ++"
    + _AUTH_SPACE_BRIDGE_PARAM
    + r")*+ ++"
    + _AUTH_TAB_PARAM
    + r")"
    + _AUTH_UNKNOWN_MIXED_TAIL
    + r")"
)
_AUTH_VAL_UNKNOWN = (
    r"(?:"
    + _AUTH_PARAM
    + _AUTH_PARAM_LIST_TAIL
    + r"|[A-Za-z0-9_][A-Za-z0-9_./-]*+ ++(?:"
    + _AUTH_UNKNOWN_CONT
    + _AUTH_UNKNOWN_MIXED_TAIL
    + r"|"
    + _AUTH_SPACE_BRIDGE_PARAM
    + r"(?:"
    + _AUTH_COMMA_STEP
    + r"|"
    + _AUTH_SPACE_STEP
    + r")"
    + _AUTH_UNKNOWN_MIXED_TAIL
    + r")"
    + r"|[A-Za-z0-9_][A-Za-z0-9_./-]*+ *+(?:\t|\\\\t|\\t)(?:[ \t]|\\\\t|\\t)*+"
    + _AUTH_TAB_BRANCH_BODY
    + r"|"
    + _AUTH_SINGLE_TOKEN
    + _AUTH_PARAM_LIST_TAIL_PLUS
    + r"|"
    + _AUTH_SINGLE_TOKEN
    + r")"
)
_AUTH_VAL_TOKEN68 = (
    _AUTH_SINGLE_TOKEN + r"(?:[ \t]*,[ \t]*" + _AUTH_PARAM_NON_METRIC + r")*"
)
_ESC_WS_OR_NON_WORD_LB = r"(?:(?<=\\n)|(?<=\\r)|(?<=\\t)|(?<![A-Za-z0-9_-]))"
_AUTH_HEADER_RE = re.compile(
    rf'({_ESC_WS_OR_NON_WORD_LB}(?:Proxy-)?Authorization["\']?{_WRAP_HS_PAT}*[:=]{_WRAP_HS_PAT}*"{_AUTH_SCHEME_OPT})'
    r'(?!\[REDACTED\])(?:[^"\\\r\n]|\\.)+(?=")'
    rf"|({_ESC_WS_OR_NON_WORD_LB}(?:Proxy-)?Authorization[\"']?{_WRAP_HS_PAT}*[:=]{_WRAP_HS_PAT}*'{_AUTH_SCHEME_OPT})"
    r"(?!\[REDACTED\])(?:[^'\\\r\n]|\\.)+(?=')"
    rf'|({_ESC_WS_OR_NON_WORD_LB}(?:Proxy-)?Authorization(?:\\")?{_WRAP_HS_PAT}*[:=]{_WRAP_HS_PAT}*\\"{_AUTH_SCHEME_OPT})'
    rf'(?!\[REDACTED\]){_JSON1_DQUOTED_INNER}(?=\\")'
    rf'|({_ESC_WS_OR_NON_WORD_LB}(?:Proxy-)?Authorization(?:\\\\\\")?{_WRAP_HS_PAT}*[:=]{_WRAP_HS_PAT}*\\\\\\"{_AUTH_SCHEME_OPT})'
    rf'(?!\[REDACTED\]){_JSON2_DQUOTED_INNER}(?=\\\\\\")'
    rf"|({_ESC_WS_OR_NON_WORD_LB}(?:Proxy-)?Authorization{_WRAP_HS_PAT}*[:=]{_WRAP_HS_PAT}*{_TOKEN68_AUTH_SCHEMES}{_WRAP_HS_PAT}+)"
    r"(?!\[REDACTED\])"
    + _AUTH_VAL_TOKEN68
    + rf"|({_ESC_WS_OR_NON_WORD_LB}(?:Proxy-)?Authorization{_WRAP_HS_PAT}*[:=]{_WRAP_HS_PAT}*{_PARAM_AUTH_SCHEMES}{_WRAP_HS_PAT}+)"
    r"(?!\[REDACTED\])"
    + _AUTH_VAL_KNOWN
    + rf"|({_ESC_WS_OR_NON_WORD_LB}(?:Proxy-)?Authorization{_WRAP_HS_PAT}*[:=]{_WRAP_HS_PAT}*)"
    + rf'(?!{_KNOWN_AUTH_SCHEMES}(?:{_WRAP_HS_PAT}+|$|\r|\n|\\r\\n|\\n|\\\\r\\\\n|\\\\n))(?!["\']|\\"|\\\\\\")(?!\[REDACTED\])'
    + _AUTH_VAL_UNKNOWN,
    re.IGNORECASE,
)
_SCHEME_PREFIX_RE = re.compile(rf"^{_ANY_URI_SCHEME}://")
_SCHEME_PREFIX_AT_RE = re.compile(rf"{_ANY_URI_SCHEME}://")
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
_WRAPPED_QUERY_SECRET_KEY_PREFIXES: frozenset[str] = frozenset(
    k[:i] for k in _WRAPPED_QUERY_SECRET_KEYS for i in range(1, len(k) + 1)
)
_RICH_GUTTER_NUM_RE = re.compile(r"^(?:(?:❱|\\{1,2}[uU]2771)[ \t]*)?\d{1,7}$")
_HEX_DIGITS: frozenset[str] = frozenset("0123456789abcdefABCDEF")
_REL_PATH_CHAR = r"[A-Za-z0-9_./%+~:@=-]"
_REL_PATH_CHAR_SET: frozenset[str] = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_./%+~:@=-"
)
_WRAPPED_ABS_URL_START_RE = re.compile(
    r"(?:(?<=')|(?<=\")|(?<=\\n)|(?<=\\r)|(?<=\\t)|(?<=\\u2502)|(?<=\\U2502)|(?<![A-Za-z0-9+.'\"-]))(?:https?|wss?)://",
    re.IGNORECASE,
)
_URL_QUERY_STOP_CHARS: frozenset[str] = frozenset(" \t\r\n\"'<>()[]{}\\,;`│┃║╭╰─┏┗━╔╚═")
_LOG_HEADER_LINE_RE = re.compile(
    rf"^{_METRIC_IDENT_PAT}[ \t]*:(?:[ \t]|\\{{1,2}}t|$)"
)
_NUMERIC_METRIC_LINE_RE = re.compile(
    r"^(?:\S+=\S+[ \t]+)?(?:"
    r"[0-9]+\.(?:[0-9]+(?:\.[0-9]+)*)?[ \t]*:(?:[ \t]|\\{1,2}t)*[+-]?[0-9]+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?"
    r"|[0-9]+[ \t]*:(?:[ \t]|\\{1,2}t)*[+-]?[0-9]+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?"
    r")(?:$|[ \t,;]|\\{1,2}[rnt])"
)
_SPACE_COLON_METRIC_LINE_RE = re.compile(
    rf"^{_METRIC_IDENT_PAT}[ \t]+:(?:[ \t]|\\{{1,2}}t)*[+-]?[0-9]+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?(?:$|[ \t,;]|\\{{1,2}}[rnt])"
)
_SPACE_EQ_METRIC_LINE_RE = re.compile(
    rf"^{_METRIC_IDENT_PAT}[ \t]+=[ \t]*[+-]?[0-9]+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?(?:$|[ \t,;]|\\{{1,2}}[rnt])"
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
    "┃",
    "┗",
    "━",
    "╔",
    "║",
    "╚",
    "═",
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
        rf"|{_ESC_WS_OR_NON_WORD_LB}Bearer\s+"
        r"|[?&](?:token|access_token|refresh_token|id_token|client_secret)="
        if include_bearer_and_query
        else ""
    )
    return re.compile(
        rf'({_ESC_WS_OR_NON_WORD_LB}(?:{key_alt})\\{{7}}"\s*[:=]\s*\\{{7}}")'
        r'(?!\[REDACTED\])(?:[^"\\\r\n]++|\\++(?![\\"])|(?:\\{16})*+\\{15}"|(?:\\{16})++(?=\\{7}")|(?:\\{8})++(?=\\{3}")|(?:\\{4})++(?=\\")|(?:\\{2})++(?="))++(?=\\*"|$|\r|\n)'
        rf'|({_ESC_WS_OR_NON_WORD_LB}(?:{key_alt})\\{{2,3}}"\s*[:=]\s*\\{{2,3}}")'
        r'(?!\[REDACTED\])(?:[^"\\\r\n]++|\\++(?![\\"])|(?:\\{8})*+\\{7}"|(?:\\{8})++(?=\\{3}")|(?:\\{4})++(?=\\")|(?:\\{2})++(?="))++(?=\\*"|$|\r|\n)'
        rf'|({_ESC_WS_OR_NON_WORD_LB}(?:{key_alt})(?:\\")?\s*[:=]\s*\\")'
        r'(?!\[REDACTED\])(?:[^"\\\r\n]++|\\++(?![\\"])|(?:\\{4})*+\\{3}"|(?:\\{4})++(?=\\")|(?:\\{2})++(?="))++(?=\\"|"|$|\r|\n)'
        rf'|({_ESC_WS_OR_NON_WORD_LB}(?:{key_alt})["\']?\s*[:=]\s*")'
        r'(?!\[REDACTED\])(?:[^"\\\r\n]++|\\.|\\(?=$|\r|\n))++(?="|$|\r|\n)'
        rf"|({_ESC_WS_OR_NON_WORD_LB}(?:{key_alt})[\"']?\s*[:=]\s*')"
        r"(?!\[REDACTED\])(?:[^'\\\r\n]++|\\.|\\(?=$|\r|\n))++(?='|$|\r|\n)"
        rf'|({_ESC_WS_OR_NON_WORD_LB}(?:{key_alt})(?:\\+"|["\'])?\s*[:=]\s*(?!["\']|\\+")'
        rf"{extra_unquoted})"
        r"(?!\[REDACTED\])(?:[^&\s\"'\\<>)}\],;│┃║╭╰─┏┗━╔╚═|]++|\\+/|\|++(?=[^&\s\"'\\<>)}\],;│┃║╭╰─┏┗━╔╚═|]))++",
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
    rf"({_ESC_WS_OR_NON_WORD_LB}Basic{_WRAP_HS_PAT}+)"
    r"(?!\[REDACTED\])"
    r"(?=[A-Za-z0-9+/=]{8,})"
    r"([A-Za-z0-9+/]{6,}={0,2})"
    r"(?![A-Za-z0-9+/=_-])"
)
_WRAP_NL_PAT = r"(?:\\\\r\\\\n|\\\\n|\\r\\n|\\n|\r?\n)"
_WRAPPED_AUTH_BASIC_START_RE = re.compile(
    rf"{_ESC_WS_OR_NON_WORD_LB}(?:Proxy-)?Authorization{_WRAP_HS_PAT}*[:=]"
    rf"(?:"
    rf"{_WRAP_HS_PAT}*(?P<nl1>{_WRAP_NL_PAT}){_WRAP_HS_PAT}*Basic(?:{_WRAP_HS_PAT}*(?P<nl2>{_WRAP_NL_PAT}){_WRAP_HS_PAT}*|{_WRAP_HS_PAT}+)"
    rf"|{_WRAP_HS_PAT}*Basic{_WRAP_HS_PAT}*(?P<nl3>{_WRAP_NL_PAT}){_WRAP_HS_PAT}*"
    rf"|{_WRAP_HS_PAT}*Basic{_WRAP_HS_PAT}+"
    rf")",
    re.IGNORECASE,
)
_B64_CONT_LINE_RE = re.compile(r"([A-Za-z0-9+/]{1,}={0,2})(?![A-Za-z0-9+/=_-])")
_B64_CONT_TAIL_RE = re.compile(
    r"([A-Za-z0-9+/]{1,}={0,2}|={1,2})(?![A-Za-z0-9+/=_-])"
)
_B64_SINGLE_EQ_RE = re.compile(r"(=)(?![A-Za-z0-9+/=_-])")


def _redact_wrapped_auth_basic(text: str) -> str:
    """Redact Rich-wrapped single- or multi-line `Authorization: Basic` base64 credentials in O(N)."""
    if (
        not text
        or "basic" not in text.lower()
        or ("\n" not in text and "\\n" not in text)
    ):
        return text
    n = len(text)
    out: list[str] = []
    pos = 0
    while pos < n:
        m = _WRAPPED_AUTH_BASIC_START_RE.search(text, pos)
        if m is None:
            out.append(text[pos:])
            break
        tok_start = m.end()
        if text.startswith("[REDACTED]", tok_start):
            out.append(text[pos:tok_start])
            pos = tok_start
            continue
        m1 = _B64_CONT_LINE_RE.match(text, tok_start)
        if m1 is None:
            out.append(text[pos:tok_start])
            pos = tok_start
            continue
        nl_sep = m.group("nl2") or m.group("nl3") or m.group("nl1") or ""
        has_prior_nl = bool(nl_sep)
        if nl_sep.startswith("\\\\"):
            esc_depth = 2
        elif nl_sep.startswith("\\"):
            esc_depth = 1
        elif nl_sep:
            esc_depth = 0
        else:
            esc_depth = -1
        cur_str = m1.group(1)
        cur_end = m1.end()
        candidates: list[tuple[str, int]] = [(cur_str, cur_end)]
        while len(candidates) < 16 and not cur_str.endswith("=="):
            j = cur_end
            while j < n:
                ch = text[j]
                if ch in (" ", "\t"):
                    j += 1
                elif (esc_depth in (-1, 2)) and text.startswith("\\\\t", j):
                    j += 3
                elif (esc_depth in (-1, 1)) and text.startswith("\\t", j):
                    j += 2
                else:
                    break
            if esc_depth == -1:
                if text.startswith("\\\\r\\\\n", j):
                    esc_depth = 2
                    j += 6
                elif text.startswith("\\\\n", j):
                    esc_depth = 2
                    j += 3
                elif text.startswith("\\r\\n", j):
                    esc_depth = 1
                    j += 4
                elif text.startswith("\\n", j):
                    esc_depth = 1
                    j += 2
                elif text.startswith("\r\n", j):
                    esc_depth = 0
                    j += 2
                elif j < n and text[j] == "\n":
                    esc_depth = 0
                    j += 1
                else:
                    break
            elif esc_depth == 2:
                if text.startswith("\\\\r\\\\n", j):
                    j += 6
                elif text.startswith("\\\\n", j):
                    j += 3
                else:
                    break
            elif esc_depth == 1:
                if text.startswith("\\r\\n", j):
                    j += 4
                elif text.startswith("\\n", j):
                    j += 2
                else:
                    break
            else:
                if text.startswith("\r\n", j):
                    j += 2
                elif j < n and text[j] == "\n":
                    j += 1
                else:
                    break
            while j < n:
                ch = text[j]
                if ch in (" ", "\t"):
                    j += 1
                elif esc_depth == 2 and text.startswith("\\\\t", j):
                    j += 3
                elif esc_depth == 1 and text.startswith("\\t", j):
                    j += 2
                else:
                    break
            if cur_str.endswith("="):
                m_nxt = _B64_SINGLE_EQ_RE.match(text, j)
            else:
                m_nxt = _B64_CONT_TAIL_RE.match(text, j)
            if m_nxt is None:
                break
            nxt_chunk = m_nxt.group(1)
            if (
                not has_prior_nl
                and len(cur_str) % 4 == 0
                and _is_likely_basic_credential_token(cur_str)
                and nxt_chunk.isalpha()
                and (
                    nxt_chunk.islower()
                    or nxt_chunk.isupper()
                    or (nxt_chunk[0].isupper() and nxt_chunk[1:].islower())
                )
            ):
                break
            cur_str = cur_str + nxt_chunk
            cur_end = m_nxt.end()
            candidates.append((cur_str, cur_end))
            if cur_str.endswith("=="):
                break
        if not has_prior_nl and len(candidates) == 1:
            out.append(text[pos:tok_start])
            pos = tok_start
            continue
        best_end = -1
        for cand_str, cand_end in reversed(candidates):
            if _is_likely_basic_credential_token(cand_str):
                best_end = cand_end
                break
        if best_end != -1:
            out.append(text[pos:tok_start])
            out.append("[REDACTED]")
            pos = best_end
        else:
            out.append(text[pos:tok_start])
            pos = tok_start
    return "".join(out)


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
    prefix = next((g for g in match.groups() if g is not None), "")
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
    if not text.startswith(("\\n", "\\r\\n", "\\\\n", "\\\\r\\\\n"), pos):
        return 0, 0
    bs_prev = 0
    j = pos - 1
    while j >= 0 and text[j] == "\\":
        bs_prev += 1
        j -= 1
    if expected_bs in (0, 1) and bs_prev % 2 == 0:
        if text.startswith("\\r\\n", pos):
            return 4, 1
        if text.startswith("\\n", pos):
            return 2, 1
    if (expected_bs == 2 or (expected_bs == 0 and allow_double)) and bs_prev % 4 == 0:
        if text.startswith("\\\\r\\\\n", pos):
            return 6, 2
        if text.startswith("\\\\n", pos):
            return 3, 2
    return 0, 0


def _extract_rich_col_content(
    raw_line: str, col_idx: int
) -> tuple[int, str] | None:
    """Return `(content_offset, cell_text)` for column *col_idx* (1-based) of a Rich boxed continuation line."""
    if col_idx <= 0 or (col_idx == 2 and _RICH_BOX_NEW_LINE_RE.match(raw_line)):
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
    int, int, list[int], list[int], list[int], list[int], list[int], bool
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
    if "\\n" in raw_line:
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
            if bs % 2 == 1:
                esc_nl_bs1.append(idx)
            elif bs % 4 == 2:
                esc_nl_bs2.append(idx)
            cur = idx + 2
    has_raw_cr = "\r" in raw_line
    return (
        line_start,
        line_end,
        unescaped_dqs,
        single_esc_dqs,
        esc_nl_bs1,
        esc_nl_bs2,
        rich_vbar_starts,
        has_raw_cr,
    )


def _resolve_enclosing_json_string(
    text: str,
    start: int,
    line_info: _WrappedLineIndex,
    *,
    text_has_esc_dq: bool | None = None,
) -> tuple[int, int, bool, bool]:
    """Return `(enclosing_start, enclosing_end, in_outer_json_str, allow_double)` for *start*.

    Fixes quote parity (`i_r % 2 == 1`), gives physical Rich box rows precedence over
    outer-JSON detection (so raw tables with quoted neighbor cells are never mistaken for
    JSON strings), and clamps 2x-JSON strings to their inner `\\\"...\\\"` bounds.
    """
    (
        raw_line_start,
        raw_line_end,
        unescaped_dqs,
        single_esc_dqs,
        _esc_nl_bs1,
        _esc_nl_bs2,
        rich_vbar_starts,
        _has_raw_cr,
    ) = line_info
    is_physical_rich_row = bool(
        rich_vbar_starts
        and _RICH_BOX_SINGLE_PIPE_RE.match(text, raw_line_start, start) is not None
    )
    if not is_physical_rich_row and unescaped_dqs:
        i_r = bisect.bisect_left(unescaped_dqs, start)
        if i_r % 2 == 1 and i_r < len(unescaped_dqs):
            open_dq = unescaped_dqs[i_r - 1]
            outer_close_dq = unescaped_dqs[i_r]
            outer_str_start = open_dq + 1
            outer_str_end = outer_close_dq
            in_outer_json_str = True
        else:
            outer_str_start = raw_line_start
            outer_str_end = raw_line_end
            in_outer_json_str = False
    else:
        outer_str_start = raw_line_start
        outer_str_end = raw_line_end
        in_outer_json_str = False

    enclosing_start = outer_str_start
    enclosing_end = outer_str_end
    cnt_before = 0
    in_balanced_inner_json_str = False
    if in_outer_json_str and single_esc_dqs:
        lo_idx = bisect.bisect_left(single_esc_dqs, outer_str_start)
        hi_idx = bisect.bisect_left(single_esc_dqs, outer_str_end)
        mid_idx = bisect.bisect_left(single_esc_dqs, start, lo_idx, hi_idx)
        cnt_before = mid_idx - lo_idx
        cnt_after = hi_idx - mid_idx
        if (cnt_before % 2 == 1) and (cnt_after % 2 == 1):
            in_balanced_inner_json_str = True
            inner_open = single_esc_dqs[mid_idx - 1]
            inner_close = single_esc_dqs[mid_idx]
            enclosing_start = inner_open + 1
            enclosing_end = max(enclosing_start, inner_close - 1)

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
        and not is_physical_rich_row
        and has_esc_dq_global
        and (not in_outer_json_str or (cnt_before % 2 == 1))
    ):
        win_low = text[max(enclosing_start, start - 512) : min(enclosing_end, start + 4096)].lower()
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
    return enclosing_start, enclosing_end, in_outer_json_str, allow_double


def _is_pre_query_path_comma(text: str, idx: int, limit: int) -> bool:
    """Return True iff `,` at *idx* is an RFC 3986 path character (e.g. `part,0001/model.pt`)."""
    nxt = idx + 1
    if nxt >= limit:
        return False
    c_next = text[nxt]
    if c_next in ("\r", "\n"):
        return True
    if c_next == "\\" and _escaped_nl_len(text, nxt, 0, allow_double=True)[0] > 0:
        return True
    if c_next in _URL_QUERY_STOP_CHARS:
        return False
    return _SCHEME_PREFIX_AT_RE.match(text, nxt) is None


def _is_rel_url_boundary(text: str, pos: int, floor: int) -> bool:
    """Return True iff *pos* (a `/` not followed by `/`) is preceded by a valid relative-URL boundary."""
    if pos <= floor:
        return True
    prev = text[pos - 1]
    if prev in " \t\r\n'\"(:=,[│":
        return True
    if pos - 2 >= floor and text[pos - 2 : pos] in ("\\n", "\\r", "\\t"):
        return True
    if pos - 6 >= floor and text[pos - 6 : pos].lower() == "\\u2502":
        return True
    return False


def _find_relative_url_start_before_q(
    text: str,
    q_pos: int,
    floor: int,
    *,
    allow_double: bool = False,
) -> int:
    """Walk backwards from `?` at *q_pos* (down to *floor*) in O(span) to locate a relative `/...` start."""
    n = len(text)
    i = q_pos - 1
    while i >= floor:
        ch = text[i]
        if ch == "\n":
            i = i - 2 if (i - 1 >= floor and text[i - 1] == "\r") else i - 1
            continue
        if ch == "n" and i - 1 >= floor and text[i - 1] == "\\":
            bs = 0
            j = i - 1
            while j >= floor and text[j] == "\\":
                bs += 1
                j -= 1
            if bs == 1:
                step_to = i - 2
                if (
                    step_to >= floor + 1
                    and text[step_to] == "r"
                    and text[step_to - 1] == "\\"
                    and (step_to - 2 < floor or text[step_to - 2] != "\\")
                ):
                    step_to -= 2
                i = step_to
                continue
            if bs == 2 and allow_double:
                step_to = i - 3
                if (
                    step_to >= floor + 2
                    and text[step_to] == "r"
                    and text[step_to - 2 : step_to] == "\\\\"
                    and (step_to - 3 < floor or text[step_to - 3] != "\\")
                ):
                    step_to -= 3
                i = step_to
                continue
        if ch == "/":
            if i + 1 < n and text[i + 1] == "/":
                return -1
            if i > floor and text[i - 1] == "/":
                return -1
            if _is_rel_url_boundary(text, i, floor):
                return i
            i -= 1
            continue
        if ch in _REL_PATH_CHAR_SET:
            i -= 1
            continue
        if (
            ch == ","
            and i > floor
            and i + 1 < n
            and text[i - 1] not in " \t'\"([{<│"
            and text[i + 1] not in " \t'\"])}>│"
        ):
            i -= 1
            continue
        return -1
    return -1


def _ends_with_rich_right_border(text: str, start: int, end: int) -> bool:
    """Return True iff *text[start:end]* ends with `[ \\t]*│` (`\\u2502`/`\\\\u2502`) in O(1)."""
    t = end
    while t > start and text[t - 1] in (" ", "\t"):
        t -= 1
    if t <= start:
        return False
    if text[t - 1] == "│":
        return True
    if t - 6 >= start and text[t - 6 : t].lower() == "\\u2502":
        return True
    if t - 7 >= start and text[t - 7 : t].lower() == "\\\\u2502":
        return True
    return False


def _find_next_line_break_indexed(
    text: str,
    start_pos: int,
    limit: int,
    *,
    check_escaped: bool,
    expected_bs: int,
    allow_double: bool,
    raw_line_end: int,
    esc_nl_bs1: list[int],
    esc_nl_bs2: list[int],
    has_raw_cr: bool = True,
) -> tuple[int, int, int, int]:
    """Find earliest raw or escaped newline in `[start_pos, limit)` in O(log N).

    Returns `(eol_pos, esc_nl_len, esc_bs, after_nl_pos)`.
    """
    best_eol = limit
    best_esc_nl = 0
    best_esc_bs = 0
    best_after = limit

    # 1. Earliest raw `\n` (O(1) on indexed line; C-speed find if past indexed line)
    if start_pos < raw_line_end:
        raw_nl = raw_line_end if raw_line_end < limit else -1
    else:
        raw_nl = text.find("\n", start_pos, limit)
    if raw_nl != -1:
        best_eol = raw_nl
        best_after = raw_nl + 1

    # 2. Earliest escaped `\n` / `\\n` on the indexed raw line via bisect_left
    if check_escaped and start_pos < raw_line_end:
        if expected_bs in (0, 1) and esc_nl_bs1:
            p1 = bisect.bisect_left(esc_nl_bs1, start_pos)
            if p1 < len(esc_nl_bs1):
                idx1 = esc_nl_bs1[p1]
                if idx1 < best_eol:
                    eol1 = idx1
                    len1 = 2
                    if idx1 >= start_pos + 2 and text[idx1 - 2 : idx1] == "\\r":
                        bs_before = 0
                        k_bs = idx1 - 3
                        while k_bs >= 0 and text[k_bs] == "\\":
                            bs_before += 1
                            k_bs -= 1
                        if bs_before % 2 == 0:
                            eol1 = idx1 - 2
                            len1 = 4
                    if eol1 < best_eol:
                        best_eol = eol1
                        best_esc_nl = len1
                        best_esc_bs = 1
                        best_after = eol1 + len1
        if allow_double and expected_bs in (0, 2) and esc_nl_bs2:
            p2 = bisect.bisect_left(esc_nl_bs2, start_pos + 1)
            if p2 < len(esc_nl_bs2):
                idx2 = esc_nl_bs2[p2]
                nl2_start = idx2 - 1
                if nl2_start < best_eol:
                    eol2 = nl2_start
                    len2 = 3
                    if nl2_start >= start_pos + 3 and text[nl2_start - 3 : nl2_start] == "\\\\r":
                        bs_before = 0
                        k_bs = nl2_start - 4
                        while k_bs >= 0 and text[k_bs] == "\\":
                            bs_before += 1
                            k_bs -= 1
                        if bs_before % 4 == 0:
                            eol2 = nl2_start - 3
                            len2 = 6
                    if eol2 < best_eol:
                        best_eol = eol2
                        best_esc_nl = len2
                        best_esc_bs = 2
                        best_after = eol2 + len2

    # 3. Earliest raw `\r` clamped strictly to `[start_pos, best_eol)` (skipped when line has no `\r`)
    if best_eol > start_pos and (has_raw_cr or start_pos >= raw_line_end):
        raw_cr = text.find("\r", start_pos, best_eol)
        if raw_cr != -1:
            best_eol = raw_cr
            best_esc_nl = 0
            best_esc_bs = 0
            best_after = (
                raw_cr + 2
                if (raw_cr + 1 < limit and text[raw_cr + 1] == "\n")
                else raw_cr + 1
            )
    return best_eol, best_esc_nl, best_esc_bs, best_after


def _precedes_http_ws_scheme(text: str, colon_pos: int) -> bool:
    """Return True iff `://` at *colon_pos* is preceded by `http`, `https`, `ws`, or `wss` (allowing line wrap)."""
    letters: list[str] = []
    j = colon_pos - 1
    scanned = 0
    while j >= 0 and scanned < 16 and len(letters) < 6:
        c = text[j]
        if c in "\r\n":
            j -= 1
            scanned += 1
            continue
        if c.isalpha() or c.isdigit() or c in "+.-":
            letters.append(c)
            j -= 1
            scanned += 1
            continue
        break
    return "".join(reversed(letters)).lower() in ("http", "https", "ws", "wss")


def _scan_wrapped_query_url_secret_spans(
    text: str,
    start: int,
    *,
    match_end: int | None = None,
    line_cache: dict[int, _WrappedLineIndex] | None = None,
    last_line_slot: list[_WrappedLineIndex | None] | None = None,
    text_has_esc_dq: bool | None = None,
    scheme_end_override: int | None = None,
    stop_line_starts: frozenset[int] | None = None,
    nested_in_query: bool = False,
    nested_in_fragment: bool = False,
    nested_next_url_start: int = -1,
) -> tuple[list[tuple[int, int]], int]:
    """Scan a wrapped `http(s)://`/`ws(s)://` or relative `/...?` URL from *start* for secret query value spans."""
    n = len(text)
    pos = start
    is_relative_q = bool(
        start < n
        and text[start] == "/"
        and match_end is not None
        and match_end > start
        and text[match_end - 1] == "?"
    )
    is_relative_frag = bool(
        start < n
        and text[start] == "/"
        and match_end is not None
        and match_end > start
        and text[match_end - 1] == "#"
    )
    is_relative = is_relative_q or is_relative_frag
    state = (
        "query_key"
        if is_relative_q
        else ("fragment_key" if is_relative_frag else "authority")
    )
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
        _unescaped_dqs,
        _single_esc_dqs,
        esc_nl_bs1,
        esc_nl_bs2,
        rich_vbar_starts,
        has_raw_cr,
    ) = line_info
    (
        enclosing_start,
        enclosing_end,
        in_outer_json_str,
        allow_double,
    ) = _resolve_enclosing_json_string(
        text, start, line_info, text_has_esc_dq=text_has_esc_dq
    )
    # Detect whether the URL starts inside a Rich boxed source/locals/panel/table frame (`│ ... │` or `\u2502 ... \u2502`).
    if rich_vbar_starts:
        if _RICH_BOX_SINGLE_PIPE_RE.match(text, raw_line_start, start) is not None:
            prefix_start = raw_line_start
        else:
            esc_nl_pos = -1
            if esc_nl_bs1:
                i1 = bisect.bisect_left(esc_nl_bs1, start)
                if i1 > 0 and esc_nl_bs1[i1 - 1] >= enclosing_start:
                    esc_nl_pos = esc_nl_bs1[i1 - 1]
            if allow_double and esc_nl_bs2:
                i2 = bisect.bisect_left(esc_nl_bs2, start)
                if (
                    i2 > 0
                    and esc_nl_bs2[i2 - 1] >= enclosing_start
                    and esc_nl_bs2[i2 - 1] > esc_nl_pos
                ):
                    esc_nl_pos = esc_nl_bs2[i2 - 1]
            prefix_start = (
                max(enclosing_start, esc_nl_pos + 2)
                if esc_nl_pos != -1
                else enclosing_start
            )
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
    elif scheme_end_override is not None:
        pos = scheme_end_override
    else:
        # Advance past scheme `://`
        scheme_end = text.find("://", start)
        if scheme_end == -1:
            return [], start
        pos = scheme_end + 3

    scan_limit = enclosing_end if in_outer_json_str else n
    while pos < scan_limit:
        i = pos
        esc_nl = 0
        esc_bs = 0
        crossed_rich_border = False
        while i < scan_limit:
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
                while k < scan_limit:
                    while k < scan_limit and text[k] in (" ", "\t"):
                        k += 1
                    vbar_len = 0
                    if k < scan_limit and text[k] == "│":
                        vbar_len = 1
                    elif k + 6 <= scan_limit and text[k : k + 6].lower() == "\\u2502":
                        vbar_len = 6
                    elif k + 7 <= scan_limit and text[k : k + 7].lower() == "\\\\u2502":
                        vbar_len = 7
                    if not vbar_len:
                        break
                    vbar_count += 1
                    k += vbar_len
                if vbar_count:
                    while k < scan_limit and text[k] in (" ", "\t"):
                        k += 1
                    if k >= scan_limit or text[k] in ("\r", "\n"):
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
                    # Multi-column Rich Table row: trailing column cell(s) ending with a closing `│` on this line (O(log N)).
                    eol, eol_esc_nl, eol_esc_bs, _eol_after = (
                        _find_next_line_break_indexed(
                            text,
                            k,
                            scan_limit,
                            check_escaped=True,
                            expected_bs=expected_bs,
                            allow_double=allow_double,
                            raw_line_end=raw_line_end,
                            esc_nl_bs1=esc_nl_bs1,
                            esc_nl_bs2=esc_nl_bs2,
                            has_raw_cr=has_raw_cr,
                        )
                    )
                    if eol > k and _ends_with_rich_right_border(text, k, eol):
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
                if state in ("query_key", "fragment_key"):
                    partial_key.append(ch)
                i += 1
                continue
            if state != "query_val_secret" and bracket_depth > 0 and ch == "]":
                bracket_depth -= 1
                if state in ("query_key", "fragment_key"):
                    partial_key.append(ch)
                i += 1
                continue
            if ch in _URL_QUERY_STOP_CHARS:
                if (
                    ch == ","
                    and state == "pre_query"
                    and _is_pre_query_path_comma(text, i, scan_limit)
                ):
                    i += 1
                    continue
                _flush_secret()
                return secret_spans, i
            if nested_in_query:
                if (ch == "#" or ch == "&") and not nested_in_fragment:
                    _flush_secret()
                    return secret_spans, i
                if state != "query_val_secret":
                    if nested_next_url_start != -1 and i >= nested_next_url_start:
                        _flush_secret()
                        return secret_spans, i
                    if (
                        ch == ":"
                        and text.startswith("://", i)
                        and _precedes_http_ws_scheme(text, i)
                    ):
                        _flush_secret()
                        return secret_spans, i
            if state == "authority":
                if ch == "/":
                    state = "pre_query"
                elif ch == "?":
                    state = "query_key"
                    partial_key.clear()
                elif ch == "#":
                    state = "fragment_key"
                    partial_key.clear()
            elif state == "pre_query":
                if ch == "?":
                    state = "query_key"
                    partial_key.clear()
                elif ch == "#":
                    state = "fragment_key"
                    partial_key.clear()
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
                    state = "fragment_key"
                else:
                    partial_key.append(ch)
            elif state == "query_val_normal":
                if ch == "&":
                    state = "query_key"
                    partial_key.clear()
                elif ch == "#":
                    partial_key.clear()
                    state = "fragment_key"
            elif state == "query_val_secret":
                if ch == "&":
                    _flush_secret()
                    state = "query_key"
                    partial_key.clear()
                elif ch == "#":
                    _flush_secret()
                    partial_key.clear()
                    state = "fragment_key"
                else:
                    cur_secret_end = i + 1
            elif state == "fragment_key":
                if ch == "=":
                    key_name = "".join(partial_key).lower()
                    partial_key.clear()
                    if key_name in _WRAPPED_QUERY_SECRET_KEYS:
                        state = "query_val_secret"
                        cur_secret_start = i + 1
                        cur_secret_end = i + 1
                    else:
                        state = "fragment_val"
                elif ch == "?":
                    partial_key.clear()
                    state = "query_key"
                elif ch in ("&", "#", "/"):
                    partial_key.clear()
                else:
                    partial_key.append(ch)
            elif state == "fragment_val":
                if ch == "?":
                    partial_key.clear()
                    state = "query_key"
                elif ch in ("&", "#"):
                    partial_key.clear()
                    state = "fragment_key"
            i += 1

        if i >= scan_limit:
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
                if (text[i] == "\r" and i + 1 < scan_limit and text[i + 1] == "\n")
                else i + 1
            )
        if nl_end >= scan_limit:
            _flush_secret()
            return secret_spans, i
        next_line_end, _next_esc_nl, _next_esc_bs, after_next_nl = (
            _find_next_line_break_indexed(
                text,
                nl_end,
                scan_limit,
                check_escaped=use_escaped,
                expected_bs=expected_bs,
                allow_double=allow_double,
                raw_line_end=raw_line_end,
                esc_nl_bs1=esc_nl_bs1,
                esc_nl_bs2=esc_nl_bs2,
                has_raw_cr=has_raw_cr,
            )
        )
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
        if stop_line_starts is not None and next_content_start in stop_line_starts:
            _flush_secret()
            return secret_spans, i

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
        allow_lead_comma = (
            state == "pre_query"
            and next_line.startswith(",")
            and _is_pre_query_path_comma(next_line, 0, len(next_line))
        )
        if (
            not next_line
            or next_line[0] in (" ", "\t")
            or next_line.startswith(_WRAPPED_QUERY_NON_CONT_PREFIXES)
            or (
                next_line[0] in _URL_QUERY_STOP_CHARS
                and not allow_lead_bracket
                and not allow_lead_comma
            )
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
                if (
                    c_t == ","
                    and state == "pre_query"
                    and _is_pre_query_path_comma(next_line, tok_end, len(next_line))
                ):
                    tok_end += 1
                    continue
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
        if state == "fragment_val":
            if not next_tok.startswith(("&", "?", "#")):
                _flush_secret()
                return secret_spans, i
        elif state == "fragment_key":
            cur_fk = "".join(partial_key).lower()
            if next_tok.startswith(("?", "&", "#")):
                pass
            elif cur_fk and cur_fk not in _WRAPPED_QUERY_SECRET_KEY_PREFIXES:
                _flush_secret()
                return secret_spans, i
            elif "=" in next_tok:
                cand_fk = cur_fk + next_tok.partition("=")[0].lower()
                if cand_fk not in _WRAPPED_QUERY_SECRET_KEYS:
                    _flush_secret()
                    return secret_spans, i
            elif (cur_fk + next_tok.lower()) not in _WRAPPED_QUERY_SECRET_KEY_PREFIXES:
                _flush_secret()
                return secret_spans, i
        elif _STRICT_KV_ASSIGN_RE.match(next_tok):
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
    """Redact query-string and fragment runtime/OAuth tokens split across line wraps (and single-line URL fragments) in O(N)."""
    has_nl = ("\n" in text) or ("\\n" in text) if text else False
    has_single_line_frag = bool(
        text and "://" in text and "#" in text and "=" in text
    )
    if (
        not text
        or ("?" not in text and not ("#" in text and "=" in text))
        or (not has_nl and not has_single_line_frag)
    ):
        return text
    spans: list[tuple[int, int]] = []
    line_cache: dict[int, _WrappedLineIndex] = {}
    last_line_slot: list[_WrappedLineIndex | None] = [None]
    text_has_esc_dq = '\\"' in text
    n = len(text)

    # Pass 1: Absolute URLs (`http(s)://`, `ws(s)://`) in strictly linear time.
    if "://" in text:
        pos = 0
        while pos < n:
            m = _WRAPPED_ABS_URL_START_RE.search(text, pos)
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
            nested_pos = m.end()
            # Track read-only sorted outer spans + monotonic nested end in O(1) amortized (no bisect.insort).
            covered_spans: list[tuple[int, int]] = sorted(url_spans) if url_spans else []
            cov_idx = 0
            nested_covered_end = -1
            outer_frag_pos = text.find("#", m.end(), next_pos)
            nested_m = _WRAPPED_ABS_URL_START_RE.search(text, nested_pos, next_pos)
            while nested_m is not None:
                nm_s = nested_m.start()
                if nm_s < nested_covered_end:
                    nested_pos = max(nested_m.end(), nested_covered_end)
                    nested_m = (
                        _WRAPPED_ABS_URL_START_RE.search(text, nested_pos, next_pos)
                        if nested_pos < next_pos
                        else None
                    )
                    continue
                while cov_idx < len(covered_spans) and covered_spans[cov_idx][1] <= nm_s:
                    cov_idx += 1
                if cov_idx < len(covered_spans) and covered_spans[cov_idx][0] <= nm_s < covered_spans[cov_idx][1]:
                    nested_pos = max(nested_m.end(), covered_spans[cov_idx][1])
                    nested_m = (
                        _WRAPPED_ABS_URL_START_RE.search(text, nested_pos, next_pos)
                        if nested_pos < next_pos
                        else None
                    )
                    continue
                next_nested_m = _WRAPPED_ABS_URL_START_RE.search(
                    text, nested_m.end(), next_pos
                )
                in_frag = outer_frag_pos != -1 and nm_s > outer_frag_pos
                nested_spans, nested_end = _scan_wrapped_query_url_secret_spans(
                    text,
                    nm_s,
                    match_end=nested_m.end(),
                    line_cache=line_cache,
                    last_line_slot=last_line_slot,
                    text_has_esc_dq=text_has_esc_dq,
                    nested_in_query=True,
                    nested_in_fragment=in_frag,
                    nested_next_url_start=(
                        next_nested_m.start() if next_nested_m is not None else -1
                    ),
                )
                if nested_spans:
                    spans.extend(nested_spans)
                    max_ns_e = max(ns_e for _ns_s, ns_e in nested_spans)
                    if max_ns_e > nested_covered_end:
                        nested_covered_end = max_ns_e
                if nested_end > next_pos:
                    next_pos = nested_end
                    next_nested_m = _WRAPPED_ABS_URL_START_RE.search(
                        text, nested_m.end(), next_pos
                    )
                if in_frag and nested_end > nested_m.end():
                    if next_nested_m is None or next_nested_m.start() < nested_end:
                        next_nested_m = (
                            _WRAPPED_ABS_URL_START_RE.search(text, nested_end, next_pos)
                            if nested_end < next_pos
                            else None
                        )
                nested_m = next_nested_m
            pos = next_pos

    # Pass 2: Relative URLs (`/...?`) scanned backwards from each `?` with disjoint intervals (O(N)).
    prev_q_floor = 0
    q_search = 0 if (has_nl and "?" in text) else n
    last_rel_end = -1
    last_rel_frag_pos = -1
    outer_rel_cov: list[tuple[int, int]] = []
    outer_rel_cov_idx = 0
    nested_rel_cov_end = -1
    while q_search < n:
        q_pos = text.find("?", q_search)
        if q_pos == -1:
            break
        q_search = q_pos + 1
        while (
            outer_rel_cov_idx < len(outer_rel_cov)
            and outer_rel_cov[outer_rel_cov_idx][1] <= q_pos
        ):
            outer_rel_cov_idx += 1
        if q_pos < nested_rel_cov_end or (
            outer_rel_cov_idx < len(outer_rel_cov)
            and outer_rel_cov[outer_rel_cov_idx][0]
            <= q_pos
            < outer_rel_cov[outer_rel_cov_idx][1]
        ):
            prev_q_floor = q_pos + 1
            continue
        line_info: _WrappedLineIndex | None = None
        if last_line_slot[0] is not None:
            cached = last_line_slot[0]
            if cached[0] <= q_pos <= cached[1]:
                line_info = cached
        if line_info is None:
            prev_raw_nl = text.rfind("\n", 0, q_pos)
            raw_line_start = prev_raw_nl + 1
            if raw_line_start in line_cache:
                line_info = line_cache[raw_line_start]
            else:
                raw_line_end = text.find("\n", q_pos)
                if raw_line_end == -1:
                    raw_line_end = n
                line_info = _build_wrapped_line_index(text, raw_line_start, raw_line_end)
                line_cache[raw_line_start] = line_info
            last_line_slot[0] = line_info
        enc_start, _enc_end, in_outer_json, allow_double = _resolve_enclosing_json_string(
            text, q_pos, line_info, text_has_esc_dq=text_has_esc_dq
        )
        eff_floor = max(prev_q_floor, enc_start) if in_outer_json else prev_q_floor
        rel_start = _find_relative_url_start_before_q(
            text, q_pos, eff_floor, allow_double=allow_double
        )
        prev_q_floor = q_pos + 1
        if rel_start != -1:
            is_nested_rel = q_pos < last_rel_end
            in_rel_frag = bool(
                is_nested_rel and last_rel_frag_pos != -1 and q_pos > last_rel_frag_pos
            )
            next_q_stop = text.find("?", q_pos + 1) if is_nested_rel else -1
            rel_spans, rel_end = _scan_wrapped_query_url_secret_spans(
                text,
                rel_start,
                match_end=q_pos + 1,
                line_cache=line_cache,
                last_line_slot=last_line_slot,
                text_has_esc_dq=text_has_esc_dq,
                nested_in_query=is_nested_rel,
                nested_in_fragment=in_rel_frag,
                nested_next_url_start=next_q_stop,
            )
            if not is_nested_rel:
                last_rel_end = rel_end
                last_rel_frag_pos = text.find("#", q_pos + 1, rel_end)
                outer_rel_cov = sorted(rel_spans) if rel_spans else []
                outer_rel_cov_idx = 0
                nested_rel_cov_end = -1
            else:
                if rel_end > last_rel_end:
                    if last_rel_frag_pos == -1:
                        last_rel_frag_pos = text.find("#", q_pos + 1, rel_end)
                    last_rel_end = rel_end
                if rel_spans:
                    max_rs_e = max(sp_e for _sp_s, sp_e in rel_spans)
                    if max_rs_e > nested_rel_cov_end:
                        nested_rel_cov_end = max_rs_e
            if rel_spans:
                spans.extend(rel_spans)

    # Pass 2b: Relative URLs with fragment key=val secrets (`/...#access_token=...`) without `?` (O(N)).
    if "#" in text and "=" in text:
        prev_h_floor = 0
        h_search = 0
        last_h_end = -1
        while h_search < n:
            h_pos = text.find("#", h_search)
            if h_pos == -1:
                break
            h_search = h_pos + 1
            if h_pos < last_h_end:
                prev_h_floor = h_pos + 1
                continue
            if (
                h_pos <= 0
                or h_pos + 1 >= n
                or text[h_pos - 1] not in _REL_PATH_CHAR_SET
                or text[h_pos + 1] in _URL_QUERY_STOP_CHARS
            ):
                prev_h_floor = h_pos + 1
                continue
            line_info_h: _WrappedLineIndex | None = None
            if last_line_slot[0] is not None:
                cached_h = last_line_slot[0]
                if cached_h[0] <= h_pos <= cached_h[1]:
                    line_info_h = cached_h
            if line_info_h is None:
                prev_raw_nl = text.rfind("\n", 0, h_pos)
                raw_line_start = prev_raw_nl + 1
                if raw_line_start in line_cache:
                    line_info_h = line_cache[raw_line_start]
                else:
                    raw_line_end = text.find("\n", h_pos)
                    if raw_line_end == -1:
                        raw_line_end = n
                    line_info_h = _build_wrapped_line_index(
                        text, raw_line_start, raw_line_end
                    )
                    line_cache[raw_line_start] = line_info_h
                last_line_slot[0] = line_info_h
            enc_s_h, _enc_e_h, in_json_h, allow_dbl_h = _resolve_enclosing_json_string(
                text, h_pos, line_info_h, text_has_esc_dq=text_has_esc_dq
            )
            eff_h_floor = max(prev_h_floor, enc_s_h) if in_json_h else prev_h_floor
            rel_h_start = _find_relative_url_start_before_q(
                text, h_pos, eff_h_floor, allow_double=allow_dbl_h
            )
            prev_h_floor = h_pos + 1
            if rel_h_start != -1:
                h_spans, h_end = _scan_wrapped_query_url_secret_spans(
                    text,
                    rel_h_start,
                    match_end=h_pos + 1,
                    line_cache=line_cache,
                    last_line_slot=last_line_slot,
                    text_has_esc_dq=text_has_esc_dq,
                )
                if h_end > last_h_end:
                    last_h_end = h_end
                if h_spans:
                    spans.extend(h_spans)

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


def _extract_failed_parse_body_end(
    text: str, body_start: int, next_pfx_start: int, text_end: int
) -> int:
    """Return exclusive end offset of one `Failed to parse:` body (before *next_pfx_start*), or -1."""
    if body_start >= text_end or body_start >= next_pfx_start:
        return -1
    m_b1 = _FAILED_PARSE_BRANCH1_HEAD_RE.match(text, body_start, next_pfx_start)
    if m_b1 is not None:
        cur = m_b1.end()
        nl_pos = text.find("\n", cur, next_pfx_start)
        cr_pos = text.find("\r", cur, nl_pos if nl_pos != -1 else next_pfx_start)
        if cr_pos != -1:
            body_end = cr_pos
        elif nl_pos != -1:
            body_end = nl_pos
        else:
            return next_pfx_start
        for _ in range(64):
            if body_end >= next_pfx_start:
                break
            if text[body_end] == "\n":
                line_s = body_end + 1
            elif text[body_end] == "\r":
                line_s = (
                    body_end + 2
                    if (body_end + 1 < next_pfx_start and text[body_end + 1] == "\n")
                    else body_end + 1
                )
            else:
                break
            if line_s >= next_pfx_start:
                break
            if (
                _FAILED_PARSE_LINE_STOP_PREFIX_RE.match(text, line_s, text_end)
                is not None
            ):
                break
            c_nl = text.find("\n", line_s, next_pfx_start)
            c_cr = text.find("\r", line_s, c_nl if c_nl != -1 else next_pfx_start)
            if c_cr != -1:
                line_e = c_cr
            elif c_nl != -1:
                line_e = c_nl
            else:
                line_e = next_pfx_start
            if line_e <= line_s:
                break
            body_end = line_e
        return body_end

    m_tok = _FAILED_PARSE_NON_WS_RE.match(text, body_start, next_pfx_start)
    if m_tok is None:
        return -1
    body_end = m_tok.end()
    for _ in range(64):
        if body_end >= next_pfx_start:
            break
        if text[body_end] == "\n":
            line_s = body_end + 1
        elif text[body_end] == "\r":
            line_s = (
                body_end + 2
                if (body_end + 1 < next_pfx_start and text[body_end + 1] == "\n")
                else body_end + 1
            )
        else:
            break
        if line_s >= next_pfx_start:
            break
        if _FAILED_PARSE_LINE_STOP_PREFIX_RE.match(text, line_s, text_end) is not None:
            break
        m_ctok = _FAILED_PARSE_NON_WS_RE.match(text, line_s, next_pfx_start)
        if m_ctok is None:
            break
        body_end = m_ctok.end()
    return body_end


def _redact_failed_parse_body(
    raw_body: str,
    *,
    full_text: str,
    match_start: int,
    dq_state: list[int],
    sq_state: list[int],
) -> tuple[str, int] | None:
    """Rejoin and redact one `Failed to parse:` body; returns `(redacted, consumed_len)` or `None`."""
    if "@" not in raw_body:
        return None
    is_escaped_nl = "\n" not in raw_body and "\\n" in raw_body
    outer_ser_q = ""
    if is_escaped_nl:
        odd_dq = (
            _advance_line_quote_count(full_text, match_start, '"', dq_state) % 2
        ) == 1
        odd_sq = (
            _advance_line_quote_count(full_text, match_start, "'", sq_state) % 2
        ) == 1
        if odd_dq and not odd_sq:
            outer_ser_q = '"'
        elif odd_sq and not odd_dq:
            outer_ser_q = "'"
        parts = _FAILED_PARSE_ESC_SPLIT_RE.split(raw_body)
    else:
        parts = _FAILED_PARSE_RAW_SPLIT_RE.split(raw_body)
    segs = parts[0::2]
    seps = parts[1::2]
    max_segs = len(segs)
    prefix_acc = segs[0]
    stripped_0 = _strip_leading_url_quotes(prefix_acc)
    seen_scheme = bool(_PROXY_SCHEME_PREFIX_RE.match(stripped_0))
    scheme_end = 0 if seen_scheme else -1
    if not seen_scheme and len(stripped_0) >= 10:
        return None
    for i in range(1, max_segs):
        s_i = segs[i]
        if (
            outer_ser_q
            and _count_unescaped_quote(segs[i - 1], 0, len(segs[i - 1]), outer_ser_q) > 0
        ):
            max_segs = i
            break
        if not s_i:
            if "\n" in seps[i - 1] or "\r" in seps[i - 1] or "\\n" in seps[i - 1]:
                max_segs = i
                break
            if not seen_scheme:
                sep_prev = seps[i - 1]
                prefix_acc += " " if (" " in sep_prev or "\t" in sep_prev) else ""
            continue
        if s_i.startswith(("╭", "│", "╰", "─")) or s_i == "Traceback":
            max_segs = i
            break
        if seen_scheme and _SCHEME_PREFIX_RE.match(s_i):
            max_segs = i
            break
        if not seen_scheme:
            sep_prev = seps[i - 1]
            prefix_acc += (" " if (" " in sep_prev or "\t" in sep_prev) else "") + s_i
            stripped_pfx = _strip_leading_url_quotes(prefix_acc)
            if _PROXY_SCHEME_PREFIX_RE.match(stripped_pfx):
                seen_scheme = True
                scheme_end = i
            elif len(stripped_pfx) >= 10:
                return None
    if not seen_scheme:
        return None
    segs = segs[:max_segs]
    first_at_idx = next((k for k, s in enumerate(segs) if "@" in s), -1)
    if first_at_idx == -1:
        return None
    last_cont_idx = max(
        k for k, s in enumerate(segs) if ("@" in s or s.startswith(":"))
    )
    first_url_seg = (
        _join_url_parts(segs, seps, scheme_end + 1) if scheme_end >= 0 else segs[0]
    )
    first_guard_start = scheme_end if scheme_end >= 0 else 0
    first_is_incomplete_at = _is_incomplete_at_host_url(
        first_url_seg, allow_quotes=True
    )
    best: tuple[int, str, str] | None = None
    joined = _join_url_parts(segs, seps, first_at_idx + 1)
    max_end_idx = min(len(segs), first_at_idx + 65)
    for end_idx in range(first_at_idx, max_end_idx):
        if end_idx > first_at_idx:
            sep_prev = seps[end_idx - 1]
            joined += (
                " " if (" " in sep_prev or "\t" in sep_prev) else ""
            ) + segs[end_idx]
        if not segs[end_idx]:
            continue
        _ql, core, _tr, _qr = _strip_url_candidate_affixes(joined)
        if not core or "@" not in core:
            continue
        port_tail_segs, port_tail_seps = _midword_port_tail(segs, seps, end_idx)
        has_later_cont = bool(port_tail_segs) or (end_idx < last_cont_idx)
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
    if best is None:
        return None
    end_idx, _joined, redacted = best
    consumed_len = sum(len(p) for p in parts[: 2 * end_idx + 1])
    return redacted, consumed_len


def _starts_with_proxy_scheme_at(text: str, pos: int, text_end: int) -> bool:
    """Return True iff *text[pos:text_end]* starts with a (possibly wrapped) proxy scheme."""
    if pos >= text_end:
        return False
    if _FAILED_PARSE_BRANCH1_HEAD_RE.match(text, pos, text_end) is not None:
        return True
    k = pos
    while k < text_end:
        if text[k] in ("'", '"'):
            k += 1
        elif text[k] == "\\" and k + 1 < text_end and text[k + 1] in ("'", '"'):
            k += 2
        else:
            break
    chars: list[str] = []
    while k < text_end and len(chars) < 10:
        ch = text[k]
        if ch in (" ", "\t"):
            break
        if ch in ("\r", "\n"):
            k += 1
            continue
        if ch == "\\":
            if text.startswith("\\r\\n", k) and k + 4 <= text_end:
                k += 4
                continue
            if (
                text.startswith("\\n", k) or text.startswith("\\r", k)
            ) and k + 2 <= text_end:
                k += 2
                continue
            break
        chars.append(ch)
        k += 1
    if not chars:
        return False
    return _PROXY_SCHEME_PREFIX_RE.match("".join(chars)) is not None


def _can_absorb_same_line_failed_parse_prefix(
    text: str, next_pfx: re.Match[str], text_end: int
) -> tuple[bool, bool]:
    """Return `(can_absorb, stop_after)` for a same-line embedded `Failed to parse:` not starting a URL."""
    ns = next_pfx.start()
    ne = next_pfx.end()
    has_nl = ("\n" in text[ns:ne]) or ("\r" in text[ns:ne])
    if ne >= text_end:
        return (not has_nl), True
    if has_nl and _FAILED_PARSE_LINE_STOP_PREFIX_RE.match(text, ne, text_end) is not None:
        return False, True
    if _starts_with_proxy_scheme_at(text, ne, text_end):
        return False, True
    return True, has_nl


def _redact_urllib3_failed_parse_urls(
    text: str,
    *,
    start: int = 0,
    end: int | None = None,
    dq_state: list[int] | None = None,
    sq_state: list[int] | None = None,
) -> str:
    """Iteratively rejoin and redact `urllib3` `Failed to parse: <url>` bodies in O(N) time and O(1) stack."""
    if start == 0 and end is None:
        if not text or "@" not in text or "failed" not in text.lower():
            return text
        n = len(text)
    else:
        n = len(text) if end is None else end
        if start >= n:
            return ""
        if text.find("@", start, n) == -1:
            return text[start:n]
        sub = text[start:n]
        if "failed" not in sub.lower():
            return sub
    cur_pfx = _FAILED_PARSE_PREFIX_RE.search(text, start, n)
    if cur_pfx is None:
        return text if (start == 0 and end is None) else text[start:n]
    pieces: list[str] = []
    out_cursor = start
    dq_cur = dq_state if dq_state is not None else [-1, 0, 0]
    sq_cur = sq_state if sq_state is not None else [-1, 0, 0]
    while cur_pfx is not None:
        pfx_start = cur_pfx.start()
        body_start = cur_pfx.end()
        next_pfx = _FAILED_PARSE_PREFIX_RE.search(text, body_start, n)
        next_pfx_start = next_pfx.start() if next_pfx is not None else n
        absorbed_any = False
        if next_pfx is not None and body_start < next_pfx_start:
            m_b1 = _FAILED_PARSE_BRANCH1_HEAD_RE.match(text, body_start, next_pfx_start)
            if m_b1 is not None:
                scan_from = m_b1.end()
                while next_pfx is not None:
                    ns = next_pfx.start()
                    if (
                        text.find("\n", scan_from, ns) != -1
                        or text.find("\r", scan_from, ns) != -1
                    ):
                        break
                    can_abs, stop_after = _can_absorb_same_line_failed_parse_prefix(
                        text, next_pfx, n
                    )
                    if not can_abs:
                        break
                    absorbed_any = True
                    scan_from = next_pfx.end()
                    next_pfx = _FAILED_PARSE_PREFIX_RE.search(text, scan_from, n)
                    if stop_after:
                        break
                next_pfx_start = next_pfx.start() if next_pfx is not None else n
        body_end = _extract_failed_parse_body_end(text, body_start, next_pfx_start, n)
        res: tuple[str, int] | None = None
        if body_end != -1:
            res = _redact_failed_parse_body(
                text[body_start:body_end],
                full_text=text,
                match_start=pfx_start,
                dq_state=dq_cur,
                sq_state=sq_cur,
            )
            if res is not None:
                redacted, consumed_len = res
                pieces.append(text[out_cursor:body_start])
                pieces.append(redacted)
                out_cursor = body_start + consumed_len
        if absorbed_any and res is not None and out_cursor < next_pfx_start:
            cur_pfx = _FAILED_PARSE_PREFIX_RE.search(text, out_cursor, n)
        else:
            cur_pfx = next_pfx
    if not pieces:
        return text if (start == 0 and end is None) else text[start:n]
    pieces.append(text[out_cursor:n])
    return "".join(pieces)


def _replace_urllib3_failed_parse_url(
    match: re.Match[str],
    dq_state: list[int] | None = None,
    sq_state: list[int] | None = None,
) -> str:
    """Rejoin and redact `urllib3` `Failed to parse: <url>` bodies (including Rich-wrapped & space passwords)."""
    return _redact_urllib3_failed_parse_urls(
        match.string,
        start=match.start(),
        end=match.end(),
        dq_state=dq_state,
        sq_state=sq_state,
    )


_PROXY_SCHEME_START_RE = re.compile(
    r"(?:http|https|socks4|socks4a|socks5|socks5h)://", re.IGNORECASE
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
_RICH_PROXY_CELL_STOP_CHARS: frozenset[str] = frozenset(" \t\r\n'\"\\<>{};()│┃║╭╰─┏┗━╔╚═")


def _rich_proxy_cell_token_len(
    cell_text: str,
    start: int = 0,
    end: int | None = None,
    *,
    escape_level: int = 0,
) -> int:
    """Return length of the leading wrapped-URL token inside a Rich table cell (allowing IPv6 `[...]`)."""
    i = start
    n = len(cell_text) if end is None else end
    b_depth = 0
    esc_bs_run = 2 if escape_level == 1 else (4 if escape_level >= 2 else 0)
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
        if ch == "\\" and esc_bs_run and cell_text.startswith("\\" * esc_bs_run, i):
            i += esc_bs_run
            continue
        if ch in _RICH_PROXY_CELL_STOP_CHARS or (ch == "]" and b_depth == 0):
            break
        if ch == "," and _SCHEME_PREFIX_AT_RE.match(cell_text, i + 1, n):
            break
        i += 1
    return i - start


_RICH_SPLIT_PROXY_SCHEME_PAT = "|".join(
    r"\n?".join(re.escape(ch) for ch in pfx)
    for pfx in (
        "https://",
        "http://",
        "socks5h://",
        "socks5://",
        "socks4a://",
        "socks4://",
    )
)
_RICH_COL_PROXY_START_RE = re.compile(
    rf"(?:(?<=')|(?<=\")|(?<=\\n)|(?<=\\r)|(?<=\\t)|(?<![A-Za-z0-9+.'\"-]))(?:{_RICH_SPLIT_PROXY_SCHEME_PAT})",
    re.IGNORECASE,
)
_RICH_SPLIT_HTTP_WS_SCHEME_PAT = "|".join(
    r"\n?".join(re.escape(ch) for ch in pfx)
    for pfx in ("https://", "http://", "wss://", "ws://")
)
_RICH_COL_HTTP_WS_START_RE = re.compile(
    rf"(?:(?<=')|(?<=\")|(?<=\\n)|(?<=\\r)|(?<=\\t)|(?<![A-Za-z0-9+.'\"-]))(?:{_RICH_SPLIT_HTTP_WS_SCHEME_PAT})",
    re.IGNORECASE,
)
_RICH_SPLIT_HEADER_NAMES: tuple[str, ...] = (
    "Proxy-Authorization",
    "Authorization",
    "X-Colab-Runtime-Proxy-Token",
    "colab-runtime-proxy-token",
    "X-Goog-Colab-Token",
    "access_token",
    "refresh_token",
    "id_token",
    "client_secret",
)
_RICH_SPLIT_AUTH_NAME_PAT = "|".join(
    r"\n?".join(re.escape(ch) for ch in nm)
    for nm in ("Proxy-Authorization", "Authorization")
)
_RICH_SPLIT_TOKEN_NAME_PAT = "|".join(
    r"\n?".join(re.escape(ch) for ch in nm)
    for nm in (
        "X-Colab-Runtime-Proxy-Token",
        "colab-runtime-proxy-token",
        "X-Goog-Colab-Token",
        "access_token",
        "refresh_token",
        "id_token",
        "client_secret",
    )
)
_RICH_AUTH_SCHEME_NAMES: tuple[str, ...] = (
    "AWS4-HMAC-SHA256",
    "SCRAM-SHA-256",
    "SCRAM-SHA-1",
    "Negotiate",
    "Signature",
    "Session",
    "Api-Key",
    "ApiKey",
    "Bearer",
    "Digest",
    "Mutual",
    "Basic",
    "Token",
    "OAuth",
    "vapid",
    "NTLM",
    "HOBA",
    "DPoP",
    "Hawk",
    "Bot",
    "MAC",
    "Key",
)
_RICH_SPLIT_KNOWN_SCHEME_PAT = "|".join(
    r"\n?".join(re.escape(ch) for ch in nm) for nm in _RICH_AUTH_SCHEME_NAMES
)
_RICH_COL_HEADER_RE = re.compile(
    rf"(?<![A-Za-z0-9_-])(?P<auth>{_RICH_SPLIT_AUTH_NAME_PAT}|(?P<tok>{_RICH_SPLIT_TOKEN_NAME_PAT}))"
    rf'(?:[ \t\n]*(?:\\{{1,3}}"|["\']))?[ \t\n]*[:=][ \t\n]*',
    re.IGNORECASE,
)
_RICH_COL_KNOWN_SCHEME_PREFIX_RE = re.compile(
    rf"(?:{_RICH_SPLIT_KNOWN_SCHEME_PAT})[ \t\n]+",
    re.IGNORECASE,
)
_RICH_COL_NEXT_HEADER_START_RE = re.compile(
    r"^[A-Za-z][A-Za-z0-9_-]{1,48}[ \t]*:(?:[ \t]|$)"
)
_RICH_COL_NEXT_HEADER_START_AT_RE = re.compile(
    r"[A-Za-z][A-Za-z0-9_-]{1,48}[ \t]*:(?:[ \t]|$)"
)
_RICH_COL_HEADER_STOP_CHARS: frozenset[str] = frozenset(" \t\r\n\"'<>()[]{}\\,;│┃║╭╰─┏┗━╔╚═&")
_RICH_COL_AUTH_STOP_NO_SEMI: frozenset[str] = _RICH_COL_HEADER_STOP_CHARS - {";"}
_RICH_COL_STRUCTURAL_STOP_CHARS: frozenset[str] = (
    _RICH_COL_HEADER_STOP_CHARS - {",", '"', "'", "\\"}
)
_RICH_JSON_KEY_COLON_LINE_RE = re.compile(
    r"""^(?:\\{0,3}["'])(?:[^"'\r\n\\]|\\.)*(?:\\{0,3}["'])[ \t]*:"""
)
_RICH_TOKEN68_AUTH_SCHEMES: frozenset[str] = frozenset(
    {
        "basic",
        "bearer",
        "token",
        "apikey",
        "api-key",
        "negotiate",
        "ntlm",
        "hoba",
        "dpop",
        "bot",
        "key",
        "session",
    }
)
_RICH_OPEN_SECRET_HDR_EOL_RE = re.compile(
    rf"(?:"
    rf"(?<![A-Za-z0-9_-])(?:Proxy-)?Authorization[\"']?[ \t]*[:=](?:[ \t]+(?:{_KNOWN_AUTH_SCHEMES}|[A-Za-z0-9_][A-Za-z0-9_.-]*))?"
    rf"|(?<![A-Za-z0-9_-])(?:(?:x-)?colab-runtime-proxy-token|x-goog-colab-token|access_token|refresh_token|id_token|client_secret)[\"']?[ \t]*[:=]"
    rf"|[?&](?:colab-runtime-proxy-token|x-colab-runtime-proxy-token|x-goog-colab-token|token|access_token|refresh_token|id_token|client_secret)="
    rf")[ \t]*[\"']?$",
    re.IGNORECASE,
)
_RICH_AUTH_PARAM_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_RICH_UNKNOWN_SCHEME_TOK_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]*$")
_RICH_BENIGN_LOG_KV_RE = re.compile(
    rf"^{_BENIGN_LOG_KEYS}=(?![^&\s\"'\\<>)}}\],;]*==)[^&\s\"'\\<>)}}\],;]+(?=[\s\"'\\<>)}}\],;]|$)",
    re.IGNORECASE,
)
_RICH_BENIGN_LOG_KV_AT_RE = re.compile(
    rf"{_BENIGN_LOG_KEYS}=(?![^&\s\"'\\<>)}}\],;]*==)[^&\s\"'\\<>)}}\],;]+(?=[\s\"'\\<>)}}\],;]|$)",
    re.IGNORECASE,
)
_SCALAR_NUM_PART = (
    r"[+-]?(?:[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]*)?|[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
    r"(?:[eE][+-]?[0-9]+)?%?"
)
_PURE_NUMERIC_SCALAR_CELL_RE = re.compile(
    rf"^(?:{_SCALAR_NUM_PART}(?:[ \t]*(?:±|\+/-)[ \t]*{_SCALAR_NUM_PART})?"
    rf"(?:[ \t]+\([A-Za-z_][A-Za-z0-9_.-]*=[^()\s][^()]{{0,20}}\))?"
    rf"|[+-]?(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?%?[ \t]+\([^()\s][^()]{{0,23}}\))$"
)
# Standalone plain English status/boolean words (none are pure hex) used to stop Rich table
# continuation when another column on the same row is non-empty (e.g. `status | healthy`).
_RICH_PLAIN_STATUS_CELL_RE = re.compile(
    r"^(?:ok|healthy|done|active|ready|running|completed|success|passed|failed|error|"
    r"pending|true|false|none|null|yes|no|idle|stopped|skipped|enabled|disabled|"
    r"retry|timeout|unknown|warning|info|valid|invalid|open|closed)$",
    re.IGNORECASE,
)
# Standard RFC parameter keys that legitimately take numeric values in Digest/OAuth/Hawk/Signature/SCRAM
# headers (must never be mistaken for ML scalar metrics like `val_loss=0.1234` inside Rich tables).
_RICH_KNOWN_AUTH_NUMERIC_PARAM_KEYS: frozenset[str] = frozenset(
    {
        "nc",
        "ts",
        "timestamp",
        "oauth_timestamp",
        "oauth_version",
        "created",
        "expires",
        "v",
        "ver",
        "version",
        "t",
        "i",
        "r",
        "p",
        "iter",
        "iterations",
        "k",
        "n",
        "id",
        "uid",
        "keyid",
        "alg",
        "algorithm",
        "qop",
        "dlg",
        "app",
        "ext",
    }
)


def _is_non_auth_scalar_metric_kv(tok: str, *, allow_param: bool) -> bool:
    """Return True iff *tok* is a scalar metric `k=num` that is NOT a standard RFC numeric auth param."""
    if not _KV_SCALAR_METRIC_RE.match(tok):
        return False
    if allow_param:
        eq_i = tok.find("=")
        if eq_i > 0 and tok[:eq_i].lower() in _RICH_KNOWN_AUTH_NUMERIC_PARAM_KEYS:
            return False
    return True


def _is_non_auth_benign_log_kv(s: str, *, allow_param: bool) -> bool:
    """Return True iff *s* starts with a benign log `k=v` that is NOT a standard RFC auth param."""
    if _RICH_BENIGN_LOG_KV_RE.match(s) is None:
        return False
    if allow_param:
        eq_i = s.find("=")
        if eq_i > 0 and s[:eq_i].lower() in _RICH_KNOWN_AUTH_NUMERIC_PARAM_KEYS:
            return False
    return True


_RICH_ESC_U1_RE = re.compile(
    r"(?<!\\)((?:\\\\)*)\\(?:u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8}))"
)
_RICH_ESC_U2_RE = re.compile(
    r"(?<!\\)((?:\\\\\\\\)*)\\\\(?:u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8}))"
)


def _parse_strict_hex(hx: str, expected_len: int) -> int | None:
    """Parse strictly *expected_len* ASCII hex digits (`0-9a-fA-F`), returning None on signs/spaces/malformed input."""
    if len(hx) != expected_len or not all(c in _HEX_DIGITS for c in hx):
        return None
    return int(hx, 16)


def _rich_unescape_u_match(m: re.Match[str]) -> str:
    hx = m.group(2) or m.group(3)
    if not hx:
        return m.group(0)
    cp = _parse_strict_hex(hx, len(hx))
    if cp is not None and 0 <= cp <= 0x10FFFF:
        return m.group(1) + chr(cp)
    return m.group(0)


_RICH_JSON_SIMPLE_ESC: dict[str, str] = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "'": "'",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}


def _unescape_rich_json_layer(s: str) -> str:
    """Decode one JSON/repr string escape layer (`\\\\`, `\\\"`, `\\/`, `\\b/f/n/r/t`, `\\xXX`, `\\uXXXX` w/ UTF-16 surrogates, `\\UXXXXXXXX`)."""
    if "\\" not in s:
        return s
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch != "\\" or i + 1 >= n:
            out.append(ch)
            i += 1
            continue
        nxt = s[i + 1]
        if nxt in _RICH_JSON_SIMPLE_ESC:
            out.append(_RICH_JSON_SIMPLE_ESC[nxt])
            i += 2
        elif nxt == "x" and i + 4 <= n:
            cp = _parse_strict_hex(s[i + 2 : i + 4], 2)
            if cp is None:
                out.append(ch)
                i += 1
                continue
            out.append(chr(cp))
            i += 4
        elif nxt == "u" and i + 6 <= n:
            cp = _parse_strict_hex(s[i + 2 : i + 6], 4)
            if cp is None:
                out.append(ch)
                i += 1
                continue
            if (
                0xD800 <= cp <= 0xDBFF
                and i + 12 <= n
                and s[i + 6 : i + 8] == "\\u"
            ):
                lo = _parse_strict_hex(s[i + 8 : i + 12], 4)
                if lo is not None and 0xDC00 <= lo <= 0xDFFF:
                    out.append(
                        chr(0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00))
                    )
                    i += 12
                    continue
            out.append(chr(cp))
            i += 6
        elif nxt == "U" and i + 10 <= n:
            cp = _parse_strict_hex(s[i + 2 : i + 10], 8)
            if cp is not None and 0 <= cp <= 0x10FFFF:
                out.append(chr(cp))
                i += 10
            else:
                out.append(ch)
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _rich_display_width(
    s: str, *, escape_level: int = 0, unescape_json: bool = False
) -> int:
    """Return terminal display width of *s* (fast-path ASCII; CJK W/F=2, combining=0, U+00AD=1)."""
    has_bs = escape_level > 0 and "\\" in s
    if unescape_json and has_bs:
        for _ in range(escape_level):
            if "\\" not in s:
                break
            s = _unescape_rich_json_layer(s)
        if s.isascii():
            return len(s)
    else:
        has_u_esc = has_bs and ("\\u" in s or "\\U" in s)
        if not has_u_esc and s.isascii():
            return len(s)
        if has_u_esc:
            if escape_level == 1:
                s = _RICH_ESC_U1_RE.sub(_rich_unescape_u_match, s)
            else:
                s = _RICH_ESC_U2_RE.sub(_rich_unescape_u_match, s)
                if "\\u" in s or "\\U" in s:
                    s = _RICH_ESC_U1_RE.sub(_rich_unescape_u_match, s)
    w = 0
    i = 0
    n_s = len(s)
    while i < n_s:
        ch = s[i]
        oc = ord(ch)
        if oc < 128:
            w += 1
            i += 1
            continue
        if 0xD800 <= oc <= 0xDBFF and i + 1 < n_s:
            lo = ord(s[i + 1])
            if 0xDC00 <= lo <= 0xDFFF:
                ch = chr(0x10000 + ((oc - 0xD800) << 10) + (lo - 0xDC00))
                i += 2
                if unicodedata.combining(ch) or unicodedata.category(ch) in (
                    "Mn",
                    "Me",
                    "Cf",
                ):
                    continue
                w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
                continue
        i += 1
        if ch == "\u00ad":
            w += 1
        elif unicodedata.combining(ch) or unicodedata.category(ch) in (
            "Mn",
            "Me",
            "Cf",
        ):
            continue
        elif unicodedata.east_asian_width(ch) in ("W", "F"):
            w += 2
        else:
            w += 1
    return w
def _rich_wrap_phrase_pat(phrase: str) -> str:
    """Build a linear-time regex pattern allowing Rich mid-word `\\n` and pre-punctuation wraps."""
    parts: list[str] = []
    for tok in phrase.split():
        sub: list[str] = []
        for idx, ch in enumerate(tok):
            if idx > 0:
                sub.append(r"[ \t\n]*" if ch in ",:" else r"\n?")
            sub.append(re.escape(ch))
        parts.append("".join(sub))
    return r"[ \t\n]+".join(parts)


_RICH_COL_PORT_CAST_RE = re.compile(
    rf"{_rich_wrap_phrase_pat('Port could not be cast to integer value as')}[ \t\n]*",
    re.IGNORECASE,
)
_RICH_COL_INVALID_HEADER_RE = re.compile(
    rf"{_rich_wrap_phrase_pat('Invalid leading whitespace, reserved character(s), or return character(s) in header value:')}[ \t\n]*",
    re.IGNORECASE,
)
_RICH_COL_FAILED_PARSE_PREFIX_RE = re.compile(
    rf"{_rich_wrap_phrase_pat('Failed to parse:')}[ \t\n]*(?:(?:{_rich_wrap_phrase_pat('Host')}|{_rich_wrap_phrase_pat('Name')})[ \t\n]+)?",
    re.IGNORECASE,
)
_RICH_COL_FAILED_PARSE_SUFFIX_RE = re.compile(
    rf"(?:[ \t\n]+{_rich_wrap_phrase_pat('is not a valid')}[ \t\n]+(?:{_rich_wrap_phrase_pat('host')}(?:[ \t\n]+{_rich_wrap_phrase_pat('or port')})?|{_rich_wrap_phrase_pat('IDNA label')})"
    rf"|[ \t\n]+{_rich_wrap_phrase_pat('contains invalid')}(?:[ \t\n]+{_rich_wrap_phrase_pat('percent-encoded control')})?[ \t\n]+{_rich_wrap_phrase_pat('character')}"
    rf"|[ \t\n]*,[ \t\n]*{_rich_wrap_phrase_pat('label empty or too long')})",
    re.IGNORECASE,
)
_RICH_VBAR_RAW_RE = re.compile(r"│|\\{1,2}[uU]2502")
_RICH_VBAR_ESC1_RE = re.compile(r"│|(?<!\\)\\[uU]2502")
_RICH_VBAR_ESC2_RE = re.compile(r"│|(?<!\\)\\{1,2}[uU]2502")
_RICH_VBAR_HEAVY_RAW_RE = re.compile(r"┃|\\{1,2}[uU]2503")
_RICH_VBAR_HEAVY_ESC1_RE = re.compile(r"┃|(?<!\\)\\[uU]2503")
_RICH_VBAR_HEAVY_ESC2_RE = re.compile(r"┃|(?<!\\)\\{1,2}[uU]2503")
_RICH_VBAR_DOUBLE_RAW_RE = re.compile(r"║|\\{1,2}[uU]2551")
_RICH_VBAR_DOUBLE_ESC1_RE = re.compile(r"║|(?<!\\)\\[uU]2551")
_RICH_VBAR_DOUBLE_ESC2_RE = re.compile(r"║|(?<!\\)\\{1,2}[uU]2551")
_RICH_VBAR_ASCII_RE = re.compile(r"\|")
_RICH_BOX_FAMILY_RES: tuple[tuple[re.Pattern[str], re.Pattern[str], re.Pattern[str]], ...] = (
    (_RICH_VBAR_RAW_RE, _RICH_VBAR_ESC1_RE, _RICH_VBAR_ESC2_RE),
    (_RICH_VBAR_HEAVY_RAW_RE, _RICH_VBAR_HEAVY_ESC1_RE, _RICH_VBAR_HEAVY_ESC2_RE),
    (_RICH_VBAR_DOUBLE_RAW_RE, _RICH_VBAR_DOUBLE_ESC1_RE, _RICH_VBAR_DOUBLE_ESC2_RE),
    (_RICH_VBAR_ASCII_RE, _RICH_VBAR_ASCII_RE, _RICH_VBAR_ASCII_RE),
)
_RICH_BOX_CANDIDATE_TOKENS: tuple[str, ...] = (
    "│",
    "┃",
    "║",
    "|",
    "u2502",
    "U2502",
    "u2503",
    "U2503",
    "u2551",
    "U2551",
    "────────",
    "━━━━━━━━",
    "════════",
    "u2500",
    "U2500",
    "u2501",
    "U2501",
    "u2550",
    "U2550",
)
_RICH_RULE_CHARS: frozenset[str] = frozenset("─━═┼╪┿┬┴╤╧┯┷╶╴╺╸╷╵")
_RICH_HRULE_CHARS: frozenset[str] = frozenset("─━═")
_RICH_HRULE_ESC_HEX: frozenset[str] = frozenset({"2500", "2501", "2550"})
_RICH_MINIMAL_JUNCTION_CHARS: frozenset[str] = frozenset("┼┿╪")
_RICH_MINIMAL_JUNCTION_ESC_HEX: frozenset[str] = frozenset({"253c", "253f", "256a"})
_RICH_MINIMAL_CAP_CHARS: frozenset[str] = frozenset("╶╴╺╸")
_RICH_MINIMAL_CAP_ESC_HEX: frozenset[str] = frozenset({"2576", "2574", "257a", "2578"})


def _rich_char_display_width(ch: str) -> int:
    """Return terminal display width of a single Unicode codepoint matching `_rich_display_width`."""
    oc = ord(ch)
    if oc < 128:
        return 1
    if ch == "\u00ad":
        return 1
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _map_rich_line_display_cols(
    text: str, start: int, end: int, *, escape_level: int = 0
) -> tuple[int, list[tuple[int, int, int, int, bool]]]:
    """Map raw or JSON-escaped Rich line `text[start:end]` to `(disp_width, [(c0, c1, s, e, is_ws)])`."""
    e = end - 1 if end > start and text[end - 1] == "\r" else end
    tokens: list[tuple[int, int, int, int, bool]] = []
    col = 0
    i = start
    has_esc = escape_level > 0 and "\\" in text[start:e]
    while i < e:
        tok_s = i
        ch = text[i]
        if has_esc and ch == "\\":
            bs = 1
            if escape_level >= 2 and i + 1 < e and text[i + 1] == "\\":
                bs = 2
            esc_pos = i + bs
            if esc_pos < e:
                nxt = text[esc_pos]
                if nxt in ("u", "U"):
                    hx_len = 4 if nxt == "u" else 8
                    if esc_pos + 1 + hx_len <= e:
                        cp = _parse_strict_hex(
                            text[esc_pos + 1 : esc_pos + 1 + hx_len], hx_len
                        )
                        if cp is not None and 0 <= cp <= 0x10FFFF:
                            tok_e = esc_pos + 1 + hx_len
                            if 0xD800 <= cp <= 0xDBFF and nxt == "u":
                                bs_pfx = "\\" * bs + "u"
                                if (
                                    tok_e + len(bs_pfx) + 4 <= e
                                    and text[tok_e : tok_e + len(bs_pfx)] == bs_pfx
                                ):
                                    lo = _parse_strict_hex(
                                        text[
                                            tok_e + len(bs_pfx) : tok_e
                                            + len(bs_pfx)
                                            + 4
                                        ],
                                        4,
                                    )
                                    if lo is not None and 0xDC00 <= lo <= 0xDFFF:
                                        cp = (
                                            0x10000
                                            + ((cp - 0xD800) << 10)
                                            + (lo - 0xDC00)
                                        )
                                        tok_e += len(bs_pfx) + 4
                            dec_ch = chr(cp)
                            w = _rich_char_display_width(dec_ch)
                            is_ws = dec_ch in (" ", "\t")
                            if w > 0:
                                tokens.append((col, col + w, tok_s, tok_e, is_ws))
                                col += w
                            elif tokens:
                                p0, p1, ps, _pe, pws = tokens[-1]
                                tokens[-1] = (p0, p1, ps, tok_e, pws)
                            i = tok_e
                            continue
                elif escape_level >= 2 and bs == 2 and nxt == "\\":
                    # Double-escaped quote `\\\"` or backslash `\\\\` (must precede
                    # `_RICH_JSON_SIMPLE_ESC`, which also contains `"\\"`).
                    if esc_pos + 1 < e and text[esc_pos + 1] in ('"', "\\"):
                        tok_e = esc_pos + 2
                    else:
                        tok_e = esc_pos + 1
                    tokens.append((col, col + 1, tok_s, tok_e, False))
                    col += 1
                    i = tok_e
                    continue
                elif nxt in _RICH_JSON_SIMPLE_ESC:
                    dec_ch = _RICH_JSON_SIMPLE_ESC[nxt]
                    tok_e = esc_pos + 1
                    is_ws = dec_ch in (" ", "\t")
                    tokens.append((col, col + 1, tok_s, tok_e, is_ws))
                    col += 1
                    i = tok_e
                    continue
        oc = ord(ch)
        if oc < 128:
            tokens.append((col, col + 1, tok_s, i + 1, ch in (" ", "\t")))
            col += 1
            i += 1
            continue
        if 0xD800 <= oc <= 0xDBFF and i + 1 < e:
            lo_c = ord(text[i + 1])
            if 0xDC00 <= lo_c <= 0xDFFF:
                ch = chr(0x10000 + ((oc - 0xD800) << 10) + (lo_c - 0xDC00))
                i += 2
            else:
                i += 1
        else:
            i += 1
        w = _rich_char_display_width(ch)
        if w > 0:
            tokens.append((col, col + w, tok_s, i, False))
            col += w
        elif tokens:
            p0, p1, ps, _pe, pws = tokens[-1]
            tokens[-1] = (p0, p1, ps, i, pws)
    return col, tokens


def _is_rich_hrule_line(text: str, start: int, end: int, *, escape_level: int = 0) -> bool:
    """Return True iff `text[start:end]` is a standalone Rich horizontal rule (`─`/`━`/`═`, len >= 8)."""
    s = start
    e = end
    while s < e and text[s] in (" ", "\t"):
        s += 1
    while e > s and text[e - 1] in (" ", "\t", "\r"):
        e -= 1
    if e - s < 8:
        return False
    count = 0
    i = s
    while i < e:
        ch = text[i]
        if ch in _RICH_HRULE_CHARS:
            count += 1
            i += 1
            continue
        if escape_level > 0 and ch == "\\":
            bs = 1
            if escape_level >= 2 and i + 1 < e and text[i + 1] == "\\":
                bs = 2
            u_pos = i + bs
            if (
                u_pos + 5 <= e
                and text[u_pos] in ("u", "U")
                and text[u_pos + 1 : u_pos + 5] in _RICH_HRULE_ESC_HEX
            ):
                count += 1
                i = u_pos + 5
                continue
        return False
    return count >= 8


def _is_rich_minimal_rule_line(
    text: str, start: int, end: int, *, escape_level: int = 0
) -> bool:
    """Return True iff `text[start:end]` is a Rich `MINIMAL*` separator rule (`╶──┼──╴`/`╺━━┿━━╸`/`══╪══`)."""
    s = start
    e = end
    while s < e and text[s] in (" ", "\t"):
        s += 1
    while e > s and text[e - 1] in (" ", "\t", "\r"):
        e -= 1
    if e - s < 4:
        return False
    hrule_cnt = 0
    junc_cnt = 0
    i = s
    while i < e:
        ch = text[i]
        if ch in _RICH_HRULE_CHARS:
            hrule_cnt += 1
            i += 1
            continue
        if ch in _RICH_MINIMAL_JUNCTION_CHARS:
            junc_cnt += 1
            i += 1
            continue
        if ch in _RICH_MINIMAL_CAP_CHARS:
            i += 1
            continue
        if escape_level > 0 and ch == "\\":
            bs = 1
            if escape_level >= 2 and i + 1 < e and text[i + 1] == "\\":
                bs = 2
            u_pos = i + bs
            if u_pos + 5 <= e and text[u_pos] in ("u", "U"):
                hx = text[u_pos + 1 : u_pos + 5].lower()
                if hx in _RICH_HRULE_ESC_HEX:
                    hrule_cnt += 1
                    i = u_pos + 5
                    continue
                if hx in _RICH_MINIMAL_JUNCTION_ESC_HEX:
                    junc_cnt += 1
                    i = u_pos + 5
                    continue
                if hx in _RICH_MINIMAL_CAP_ESC_HEX:
                    i = u_pos + 5
                    continue
        return False
    return junc_cnt >= 1 and hrule_cnt >= 2


def _has_rich_box_candidate(text: str) -> bool:
    return any(tok in text for tok in _RICH_BOX_CANDIDATE_TOKENS)


def _find_quoted_interior(
    text: str,
    q_start: int,
    *,
    escape_level: int = 0,
    allow_bytes_prefix: bool = False,
    need_repl_delim: bool = True,
    quote_parity_state: list[int] | None = None,
) -> tuple[int, int, int, str] | None:
    """Locate a quoted literal starting at *q_start*; returns `(val_start, val_end, close_end, repl_delim)`."""
    n = len(text)
    if q_start >= n:
        return None
    cur = q_start
    if (
        allow_bytes_prefix
        and text[cur] in ("b", "B")
        and cur + 1 < n
        and text[cur + 1] in ("'", '"', "\\")
    ):
        cur += 1
    k = 0
    while cur + k < n and text[cur + k] == "\\":
        k += 1
    if k > 7 or cur + k >= n or text[cur + k] not in ("'", '"'):
        return None
    q_char = text[cur + k]
    delim = text[cur : cur + k + 1]
    body_start = cur + len(delim)
    scan_end = n
    fallback_mods: tuple[int, ...] = ()
    if k > 0:
        mod = 1 << (k.bit_length() + 1)
        rem = k
        repl_delim = delim
    elif q_char == "'":
        repl_delim = "'"
        if escape_level >= 2:
            mod, rem = 8, 0
            fallback_mods = (4, 2)
        elif escape_level == 1:
            mod, rem = 4, 0
            fallback_mods = (2,)
        else:
            if (
                quote_parity_state is not None
                and len(quote_parity_state) >= 5
                and q_start >= quote_parity_state[1]
            ):
                # State layout: [dq_ls, dq_to, dq_c, edq_c, next_dq, sq_ls, sq_to, sq_c]
                prev_ls, prev_to, prev_dq, prev_edq, prev_ndq = quote_parity_state[:5]
                nl_last = text.rfind("\n", prev_to, q_start)
                if nl_last != -1 or prev_ls == -1:
                    line_start = (
                        nl_last + 1
                        if nl_last != -1
                        else text.rfind("\n", 0, q_start) + 1
                    )
                    dq_c = _count_unescaped_quote(text, line_start, q_start, '"')
                    edq_c = _count_single_escaped_dquotes(text, line_start, q_start)
                    prev_ndq = -2
                else:
                    line_start = prev_ls
                    dq_c = prev_dq + _count_unescaped_quote(
                        text, prev_to, q_start, '"', bs_floor=line_start
                    )
                    edq_c = prev_edq + _count_single_escaped_dquotes(
                        text, prev_to, q_start, bs_floor=line_start
                    )
                odd_dq = (dq_c % 2) == 1
                if odd_dq:
                    if prev_ndq == -2 or (prev_ndq != -1 and prev_ndq < body_start):
                        next_dq = _find_next_unescaped_dquote(text, body_start, n)
                    else:
                        next_dq = prev_ndq
                else:
                    next_dq = -1
                quote_parity_state[0] = line_start
                quote_parity_state[1] = q_start
                quote_parity_state[2] = dq_c
                quote_parity_state[3] = edq_c
                quote_parity_state[4] = next_dq if odd_dq else prev_ndq
                odd_edq = (edq_c % 2) == 1
            else:
                line_start = text.rfind("\n", 0, q_start) + 1
                odd_dq = (
                    _count_unescaped_quote(text, line_start, q_start, '"') % 2
                ) == 1
                next_dq = (
                    _find_next_unescaped_dquote(text, body_start, n) if odd_dq else -1
                )
                odd_edq = (
                    (_count_single_escaped_dquotes(text, line_start, q_start) % 2) == 1
                    if (odd_dq and next_dq != -1)
                    else False
                )
            if odd_dq and next_dq != -1:
                scan_end = next_dq
                if odd_edq:
                    mod, rem = 8, 0
                    fallback_mods = (4, 2)
                else:
                    mod, rem = 4, 0
                    fallback_mods = (2,)
            else:
                mod, rem = 2, 0
    else:
        mod, rem = 2, 0
        if need_repl_delim:
            if quote_parity_state is not None and len(quote_parity_state) == 5:
                quote_parity_state.extend([-1, 0, 0])
            if (
                quote_parity_state is not None
                and len(quote_parity_state) >= 8
                and q_start >= quote_parity_state[6]
            ):
                prev_sq_ls, prev_sq_to, prev_sq = quote_parity_state[5:8]
                if prev_sq_ls == -1:
                    line_start = text.rfind("\n", 0, q_start) + 1
                    sq_c = _count_unescaped_quote(text, line_start, q_start, "'")
                else:
                    nl_last = text.rfind("\n", prev_sq_to, q_start)
                    if nl_last != -1:
                        line_start = nl_last + 1
                        sq_c = _count_unescaped_quote(text, line_start, q_start, "'")
                    else:
                        line_start = prev_sq_ls
                        sq_c = prev_sq + _count_unescaped_quote(
                            text, prev_sq_to, q_start, "'", bs_floor=line_start
                        )
                quote_parity_state[5] = line_start
                quote_parity_state[6] = q_start
                quote_parity_state[7] = sq_c
                repl_delim = '"' if (sq_c % 2) == 1 else "'"
            else:
                line_start = text.rfind("\n", 0, q_start) + 1
                repl_delim = (
                    '"'
                    if (_count_unescaped_quote(text, line_start, q_start, "'") % 2) == 1
                    else "'"
                )
        else:
            repl_delim = "'"

    close_q_idx = -1
    fallback_idxs: dict[int, int] = {}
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
            close_q_idx = idx
            break
        for fmod in fallback_mods:
            if fmod not in fallback_idxs and bs % fmod == 0:
                fallback_idxs[fmod] = idx
        i = idx + 1
    if close_q_idx == -1:
        for fmod in fallback_mods:
            if fmod in fallback_idxs:
                close_q_idx = fallback_idxs[fmod]
                break
    if close_q_idx == -1 and scan_end < n:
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
                close_q_idx = idx
                break
            i = idx + 1
    if close_q_idx == -1:
        return None
    val_end = close_q_idx - k
    if val_end < body_start:
        return None
    return body_start, val_end, close_q_idx + 1, repl_delim


def _map_nl_span_to_edits(
    nl_map: list[tuple[int, int, int]],
    j_start: int,
    j_end: int,
    edits: list[tuple[int, int, str]],
    *,
    repl_mode: str = "first",
    at_j_pos: int | None = None,
    line_ends: list[int] | None = None,
) -> None:
    """Map logical-column span `[j_start, j_end)` onto exact `(abs_start, abs_end, repl)` cell edits."""
    if j_end <= j_start:
        return
    slices: list[tuple[int, int]] = []
    at_abs_pos: int | None = None
    if line_ends is not None:
        if at_j_pos is not None:
            at_idx = bisect.bisect_right(line_ends, at_j_pos)
            if at_idx < len(nl_map):
                m_js, m_je, m_abs = nl_map[at_idx]
                if m_js <= at_j_pos < m_je:
                    at_abs_pos = m_abs + (at_j_pos - m_js)
        k = bisect.bisect_right(line_ends, j_start)
        n_map = len(nl_map)
        while k < n_map:
            js, je, abs_s = nl_map[k]
            if js >= j_end:
                break
            ov_l = max(j_start, js)
            ov_r = min(j_end, je)
            if ov_r > ov_l:
                slices.append((abs_s + (ov_l - js), abs_s + (ov_r - js)))
            k += 1
    else:
        for js, je, abs_s in nl_map:
            if at_j_pos is not None and js <= at_j_pos < je:
                at_abs_pos = abs_s + (at_j_pos - js)
            if je <= j_start:
                continue
            if js >= j_end:
                if at_j_pos is None or at_abs_pos is not None:
                    break
                continue
            ov_l = max(j_start, js)
            ov_r = min(j_end, je)
            if ov_r > ov_l:
                slices.append((abs_s + (ov_l - js), abs_s + (ov_r - js)))
    if not slices:
        return
    if repl_mode == "before_at":
        if at_abs_pos is not None and slices[-1][1] == at_abs_pos:
            for idx_s, (cs_s, cs_e) in enumerate(slices):
                edits.append(
                    (cs_s, cs_e, "[REDACTED]" if idx_s == len(slices) - 1 else "")
                )
        elif at_abs_pos is not None:
            for cs_s, cs_e in slices:
                edits.append((cs_s, cs_e, ""))
            edits.append((at_abs_pos, at_abs_pos, "[REDACTED]"))
        else:
            for idx_s, (cs_s, cs_e) in enumerate(slices):
                edits.append(
                    (cs_s, cs_e, "[REDACTED]" if idx_s == len(slices) - 1 else "")
                )
    elif repl_mode == "clear":
        for cs_s, cs_e in slices:
            edits.append((cs_s, cs_e, ""))
    else:
        for idx_s, (cs_s, cs_e) in enumerate(slices):
            edits.append((cs_s, cs_e, "[REDACTED]" if idx_s == 0 else ""))


_RICH_COL_WRAPPED_HDR_KNOWN_RE = re.compile(
    r"^(?:Proxy-Authorization|Authorization|X-[A-Za-z0-9-]+|Content-[A-Za-z-]+|"
    r"User-Agent|Accept(?:-[A-Za-z-]+)?|Cache-Control|Connection|Transfer-Encoding|"
    r"Set-Cookie|Cookie|Referer|Origin|Host|colab-runtime-proxy-token|"
    r"access_token|refresh_token|id_token|client_secret)[ \t]*:(?:[ \t]|$)",
    re.IGNORECASE,
)


def _is_rich_header_continuation_stop(
    lines: list[str],
    line_idx: int,
    *,
    is_first_value_line: bool = False,
    allow_param: bool = False,
    allow_leading_quote: bool = False,
    mid_token_wrap: bool = False,
    nonempty_other_col: list[bool] | None = None,
) -> bool:
    """Return True iff *lines[line_idx]* starts a new header/metric/block rather than a wrapped token."""
    ln = lines[line_idx]
    if (
        nonempty_other_col is not None
        and nonempty_other_col[line_idx]
        and not is_first_value_line
        and (
            _PURE_NUMERIC_SCALAR_CELL_RE.match(ln) is not None
            or _RICH_PLAIN_STATUS_CELL_RE.match(ln) is not None
        )
    ):
        return True
    if not ln or ln[0] in (" ", "\t"):
        return True
    ch0 = ln[0]
    if ch0 in _RICH_COL_STRUCTURAL_STOP_CHARS:
        return True
    if ch0 in ('"', "'", "\\"):
        if not allow_leading_quote:
            return True
        if _RICH_JSON_KEY_COLON_LINE_RE.match(ln) is not None:
            return True
    if ch0 == ",":
        if not allow_param:
            return True
        rest = ln[1:].lstrip(" \t")
        if not rest:
            if line_idx + 1 >= len(lines) or lines[line_idx + 1].startswith(","):
                return True
            return _is_rich_header_continuation_stop(
                lines,
                line_idx + 1,
                allow_param=True,
                allow_leading_quote=allow_leading_quote,
                nonempty_other_col=nonempty_other_col,
            )
        if (
            rest[0] in _RICH_COL_STRUCTURAL_STOP_CHARS
            or rest.startswith("[REDACTED]")
            or _SCHEME_PREFIX_RE.match(rest)
            or _RICH_COL_NEXT_HEADER_START_RE.match(rest)
            or _LOG_HEADER_LINE_RE.match(rest)
            or _NUMERIC_METRIC_LINE_RE.match(rest)
            or _is_non_auth_benign_log_kv(rest, allow_param=True)
            or _RICH_JSON_KEY_COLON_LINE_RE.match(rest)
        ):
            return True
        rt_end = 0
        while rt_end < len(rest) and rest[rt_end] not in _RICH_COL_HEADER_STOP_CHARS:
            rt_end += 1
        rt_tok = rest[:rt_end]
        if rt_tok and (
            _COLON_METRIC_RE.match(rt_tok)
            or _is_non_auth_scalar_metric_kv(rt_tok, allow_param=True)
        ):
            return True
    prev_frag = ""
    if allow_param and mid_token_wrap and line_idx > 0:
        frag_parts: list[str] = []
        prev_li = line_idx - 1
        while prev_li >= 0 and line_idx - prev_li <= 4:
            prev_ln = lines[prev_li]
            p_k = len(prev_ln)
            while p_k > 0 and (prev_ln[p_k - 1].isalnum() or prev_ln[p_k - 1] in "_.-"):
                p_k -= 1
            frag_parts.append(prev_ln[p_k:])
            if p_k > 0 or not prev_ln:
                break
            prev_li -= 1
        prev_frag = "".join(reversed(frag_parts))
    if (
        ln.startswith(_WRAPPED_QUERY_NON_CONT_PREFIXES)
        or ln.startswith("[REDACTED]")
        or _SCHEME_PREFIX_RE.match(ln)
        or _RICH_COL_NEXT_HEADER_START_RE.match(ln)
        or _LOG_HEADER_LINE_RE.match(ln)
        or _NUMERIC_METRIC_LINE_RE.match(ln)
        or _SPACE_COLON_METRIC_LINE_RE.match(ln)
        or _SPACE_EQ_METRIC_LINE_RE.match(ln)
        or _NEXT_LINE_METRIC_TAIL_RE.match(ln)
        or _is_non_auth_benign_log_kv(
            prev_frag + ln if prev_frag else ln, allow_param=allow_param
        )
    ):
        return True
    tok_end = 0
    while tok_end < len(ln) and ln[tok_end] not in _RICH_COL_HEADER_STOP_CHARS:
        tok_end += 1
    tok = ln[:tok_end]
    if not allow_param:
        if (
            (not tok and not (allow_leading_quote and ch0 in ('"', "'", "\\")))
            or _COLON_METRIC_RE.match(tok)
            or _STRICT_KV_ASSIGN_RE.match(tok)
        ):
            return True
    else:
        if tok and (
            _COLON_METRIC_RE.match(tok)
            or _is_non_auth_scalar_metric_kv(
                prev_frag + tok if prev_frag else tok, allow_param=True
            )
        ):
            return True
    if is_first_value_line:
        return False
    # Detect wrapped HTTP/Colab header names like `X-Colab-Runtime-Prox\ny-Token:` without
    # false-positiving on a token line followed by a complete next header like `X-Goog-Colab-Token:`.
    if line_idx + 1 < len(lines) and ":" not in ln and " " not in ln:
        nxt = lines[line_idx + 1]
        if not _RICH_COL_WRAPPED_HDR_KNOWN_RE.match(nxt):
            joined_hdr = ln + nxt
            if _RICH_COL_WRAPPED_HDR_KNOWN_RE.match(joined_hdr):
                return True
            if line_idx + 2 < len(lines) and ":" not in joined_hdr and " " not in nxt:
                if _RICH_COL_WRAPPED_HDR_KNOWN_RE.match(joined_hdr + lines[line_idx + 2]):
                    return True
    return False


def _scan_rich_auth_unquoted_value(
    nl_text: str,
    val_pos: int,
    lines: list[str],
    line_starts: list[int],
    line_ends: list[int],
    nonempty_other_col: list[bool],
    *,
    has_known_scheme: bool,
    is_param_scheme: bool,
    escape_level: int,
    cell_trail_ws: list[int] | None = None,
    cell_raw_widths: list[int] | None = None,
    base_pad: int = 1,
    quote_parity_state: list[int] | None = None,
) -> int:
    """Scan an unquoted Authorization value (single token, comma param list, or unknown-scheme value)."""
    n_nl = len(nl_text)
    n_lines = len(lines)
    start_li = bisect.bisect_right(line_starts, val_pos) - 1
    if start_li < 0 or start_li >= n_lines:
        return val_pos
    max_li = n_lines
    allow_params = is_param_scheme or not has_known_scheme
    # Running quote-parity cursor shared across Detector C and all Digest/OAuth quoted parameters (strictly O(N)).
    q_parity_state: list[int] = (
        quote_parity_state
        if quote_parity_state is not None
        else [-1, 0, 0, 0, -2, -1, 0, 0]
    )

    def _can_cont_line(
        nxt_li: int,
        *,
        allow_param: bool = False,
        allow_leading_quote: bool = False,
        is_first_value_line: bool = False,
        mid_token_wrap: bool = False,
    ) -> bool:
        if nxt_li >= max_li:
            return False
        return not _is_rich_header_continuation_stop(
            lines,
            nxt_li,
            is_first_value_line=is_first_value_line,
            allow_param=allow_param,
            allow_leading_quote=allow_leading_quote,
            mid_token_wrap=mid_token_wrap,
            nonempty_other_col=nonempty_other_col,
        )

    def _can_mid_token_wrap_after(cur_li: int, nxt_li: int) -> bool:
        """Return False when cell padding/width proves *lines[cur_li]* did NOT mid-token wrap."""
        if nxt_li >= max_li:
            return False
        if cell_trail_ws is not None and cell_raw_widths is not None:
            rw_cur = cell_raw_widths[cur_li]
            rw_nxt = cell_raw_widths[nxt_li]
            if rw_cur > 0 and rw_cur == rw_nxt:
                # Aligned Rich box/table: extra trailing padding (> base_pad) means the
                # token ended before the right border unless broken at an explicit wrap punctuation char.
                if (
                    cell_trail_ws[cur_li] > base_pad
                    and lines[cur_li]
                    and lines[cur_li][-1] not in "-/=_.,:"
                ):
                    return False
            elif rw_cur > 0 and rw_nxt > 0 and rw_cur != rw_nxt:
                # Unaligned hand-written box: do not glue a short lowercase status word (`done`, `ok`)
                # from a much narrower subsequent row onto an already-complete token.
                nxt_ln = lines[nxt_li]
                if (
                    len(nxt_ln) <= 6
                    and nxt_ln.isascii()
                    and nxt_ln.isalpha()
                    and nxt_ln.islower()
                ):
                    return False
        return True

    def _scan_atom_across_lines(
        pos: int, *, allow_param_cont: bool = False
    ) -> tuple[int, int]:
        """Scan an unquoted auth token (allowing internal `;`) across wrapped lines; returns `(end_pos, end_li)`."""
        cur_li = bisect.bisect_right(line_starts, pos) - 1
        cur = pos
        while cur_li < max_li:
            le = line_ends[cur_li]
            while cur < le:
                ch = nl_text[cur]
                if ch == ";":
                    if cur + 1 < le:
                        nxt_ch = nl_text[cur + 1]
                        if nxt_ch not in _RICH_COL_HEADER_STOP_CHARS:
                            cur += 1
                            continue
                        break
                    if _can_mid_token_wrap_after(cur_li, cur_li + 1) and _can_cont_line(
                        cur_li + 1, allow_param=allow_param_cont, mid_token_wrap=True
                    ):
                        nxt_s = line_starts[cur_li + 1]
                        if (
                            nxt_s < line_ends[cur_li + 1]
                            and nl_text[nxt_s] not in _RICH_COL_HEADER_STOP_CHARS
                        ):
                            cur += 1
                            break
                    break
                if ch in _RICH_COL_AUTH_STOP_NO_SEMI:
                    break
                cur += 1
            if cur < le:
                break
            nxt_li = cur_li + 1
            if not _can_mid_token_wrap_after(cur_li, nxt_li) or not _can_cont_line(
                nxt_li, allow_param=allow_param_cont, mid_token_wrap=True
            ):
                break
            nxt_s = line_starts[nxt_li]
            nxt_le = line_ends[nxt_li]
            if nxt_s >= nxt_le or nl_text[nxt_s] in _RICH_COL_HEADER_STOP_CHARS:
                break
            cur_li = nxt_li
            cur = nxt_s
        return cur, cur_li

    def _is_metric_kv_atom(atom_txt: str, *, allow_auth_numeric: bool = False) -> bool:
        return bool(
            _is_non_auth_scalar_metric_kv(atom_txt, allow_param=allow_auth_numeric)
            or _is_non_auth_benign_log_kv(atom_txt, allow_param=allow_auth_numeric)
        )

    def _scan_param_or_atom(
        pos: int, *, require_param: bool, allow_param_cont: bool
    ) -> tuple[int, bool] | None:
        """Scan `key=val` (quoted or unquoted, wrapped) or plain atom; returns `(end_pos, is_param)`."""
        if pos >= n_nl:
            return None
        cur_li = bisect.bisect_right(line_starts, pos) - 1
        if cur_li < 0 or cur_li >= max_li:
            return None
        # Try scanning leading atom (could be `key`, `key=`, or `key=unquoted_val`).
        atom_end, atom_li = _scan_atom_across_lines(
            pos, allow_param_cont=allow_param_cont
        )
        if atom_end <= pos:
            return None
        raw_atom = nl_text[pos:atom_end].replace("\n", "")
        eq_idx = raw_atom.find("=")
        if (
            allow_param_cont
            and eq_idx > 0
            and eq_idx < len(raw_atom) - 1
            and _is_metric_kv_atom(raw_atom, allow_auth_numeric=is_param_scheme)
        ):
            return None
        # Case 1: `key=` immediately followed by a quoted value (possibly across `\n`) or unquoted value after `=`
        # Never parse trailing `=` (Base64 padding) as `key=` under token68 schemes (`Basic`/`Bearer`/`Token`).
        if (
            allow_param_cont
            and eq_idx > 0
            and _RICH_AUTH_PARAM_KEY_RE.match(raw_atom[:eq_idx])
        ):
            if eq_idx == len(raw_atom) - 1:
                # `key=` ended right before a stop char (quote, space, or EOL)
                p_val = atom_end
                while p_val < line_ends[atom_li] and nl_text[p_val] in (" ", "\t"):
                    p_val += 1
                if p_val == line_ends[atom_li] and p_val < n_nl and nl_text[p_val] == "\n":
                    if _can_cont_line(
                        atom_li + 1, allow_param=True, allow_leading_quote=True
                    ):
                        p_val = line_starts[atom_li + 1]
                q_in = _find_quoted_interior(
                    nl_text,
                    p_val,
                    escape_level=escape_level,
                    need_repl_delim=False,
                    quote_parity_state=q_parity_state,
                )
                if q_in is not None:
                    return q_in[2], True
                if p_val > atom_end:
                    v_end, _v_li = _scan_atom_across_lines(p_val, allow_param_cont=True)
                    if v_end > p_val:
                        cand_v = nl_text[p_val:v_end].replace("\n", "")
                        if _is_metric_kv_atom(
                            cand_v, allow_auth_numeric=is_param_scheme
                        ) or _is_metric_kv_atom(
                            raw_atom + cand_v, allow_auth_numeric=is_param_scheme
                        ):
                            return (None if require_param else (atom_end, False))
                        return v_end, True
                return (None if require_param else (atom_end, False))
            # `key=unquoted_val` where value is non-empty (and not just trailing base64 `==` padding)
            if not raw_atom[eq_idx:].startswith("=="):
                return atom_end, True
        # Case 2: `key` followed by optional spaces and `=` (e.g. `key = "val"`)
        if (
            allow_param_cont
            and eq_idx == -1
            and _RICH_AUTH_PARAM_KEY_RE.match(raw_atom)
        ):
            p_eq = atom_end
            while p_eq < line_ends[atom_li] and nl_text[p_eq] in (" ", "\t"):
                p_eq += 1
            if p_eq < line_ends[atom_li] and nl_text[p_eq] == "=":
                p_val = p_eq + 1
                while p_val < line_ends[atom_li] and nl_text[p_val] in (" ", "\t"):
                    p_val += 1
                if p_val == line_ends[atom_li] and p_val < n_nl and nl_text[p_val] == "\n":
                    if _can_cont_line(
                        atom_li + 1, allow_param=True, allow_leading_quote=True
                    ):
                        p_val = line_starts[atom_li + 1]
                q_in = _find_quoted_interior(
                    nl_text,
                    p_val,
                    escape_level=escape_level,
                    need_repl_delim=False,
                    quote_parity_state=q_parity_state,
                )
                if q_in is not None:
                    return q_in[2], True
                v_end, _v_li = _scan_atom_across_lines(p_val, allow_param_cont=True)
                if v_end > p_val:
                    cand_v = nl_text[p_val:v_end].replace("\n", "")
                    if _is_metric_kv_atom(
                        f"{raw_atom}={cand_v}", allow_auth_numeric=is_param_scheme
                    ):
                        return None
                    return v_end, True
        if require_param:
            return None
        return atom_end, False

    first = _scan_param_or_atom(
        val_pos, require_param=False, allow_param_cont=allow_params
    )
    if first is None:
        return val_pos
    cur_end, first_is_param = first

    # Unknown scheme: `<scheme> <token/param>` (including space-wrap onto next line right after scheme)
    if not has_known_scheme and not first_is_param:
        first_raw = nl_text[val_pos:cur_end].replace("\n", "")
        first_end_li = bisect.bisect_right(line_starts, max(val_pos, cur_end - 1)) - 1
        if _RICH_UNKNOWN_SCHEME_TOK_RE.match(first_raw):
            consumed_unknown_val = first_end_li > start_li
            while cur_end < n_nl:
                cur_li = bisect.bisect_right(line_starts, max(val_pos, cur_end - 1)) - 1
                p_sp = cur_end
                while p_sp < line_ends[cur_li] and nl_text[p_sp] in (" ", "\t"):
                    p_sp += 1
                if p_sp == line_ends[cur_li]:
                    can_space_wrap = (
                        not consumed_unknown_val
                        and p_sp < n_nl
                        and nl_text[p_sp] == "\n"
                        and _can_cont_line(
                            cur_li + 1,
                            allow_param=True,
                            allow_leading_quote=True,
                            is_first_value_line=True,
                        )
                    )
                    if (
                        can_space_wrap
                        and cell_trail_ws is not None
                        and cell_raw_widths is not None
                        and cell_raw_widths[cur_li] > 0
                        and cell_raw_widths[cur_li] == cell_raw_widths[cur_li + 1]
                        and cell_trail_ws[cur_li] > base_pad
                    ):
                        nxt_ln = lines[cur_li + 1]
                        fw_end = 0
                        while fw_end < len(nxt_ln) and nxt_ln[fw_end] not in (" ", "\t"):
                            fw_end += 1
                        if (
                            1
                            + _rich_display_width(
                                nxt_ln[:fw_end],
                                escape_level=escape_level,
                                unescape_json=True,
                            )
                            <= cell_trail_ws[cur_li] - base_pad
                        ):
                            can_space_wrap = False
                    if can_space_wrap:
                        p_sp = line_starts[cur_li + 1]
                        cur_li = cur_li + 1
                    else:
                        break
                elif p_sp == cur_end:
                    break
                # Reject `[REDACTED]`, next `Header: `, `scheme://`, or benign log `k=v` (zero-slice O(1))
                if nl_text.startswith("[REDACTED]", p_sp):
                    break
                le_cur = line_ends[cur_li]
                if (
                    _RICH_COL_NEXT_HEADER_START_AT_RE.match(nl_text, p_sp, le_cur)
                    or _SCHEME_PREFIX_AT_RE.match(nl_text, p_sp, le_cur)
                    or _RICH_BENIGN_LOG_KV_AT_RE.match(nl_text, p_sp, le_cur)
                ):
                    break
                q_in = _find_quoted_interior(
                    nl_text,
                    p_sp,
                    escape_level=escape_level,
                    need_repl_delim=False,
                    quote_parity_state=q_parity_state,
                )
                if q_in is not None:
                    # Do NOT consume JSON `"key": value` pairs after an unknown scheme.
                    after_q = q_in[2]
                    end_li = (
                        bisect.bisect_right(line_starts, max(val_pos, after_q - 1)) - 1
                    )
                    le_end = line_ends[end_li] if 0 <= end_li < n_lines else le_cur
                    while after_q < le_end and nl_text[after_q] in (" ", "\t"):
                        after_q += 1
                    if after_q < le_end and nl_text[after_q] == ":":
                        break
                    cur_end = q_in[2]
                    consumed_unknown_val = True
                    continue
                nxt_item = _scan_param_or_atom(
                    p_sp, require_param=False, allow_param_cont=True
                )
                if nxt_item is None:
                    break
                cur_end = nxt_item[0]
                consumed_unknown_val = True

    # Comma-separated parameter list (`key=val, key2="quoted", ...`) across lines
    while cur_end < n_nl:
        cur_li = bisect.bisect_right(line_starts, max(val_pos, cur_end - 1)) - 1
        p_c = cur_end
        while p_c < line_ends[cur_li] and nl_text[p_c] in (" ", "\t"):
            p_c += 1
        if p_c == line_ends[cur_li] and p_c < n_nl and nl_text[p_c] == "\n":
            nxt_li = cur_li + 1
            if (
                nxt_li < max_li
                and nl_text[line_starts[nxt_li]] == ","
                and _can_cont_line(nxt_li, allow_param=True)
            ):
                p_c = line_starts[nxt_li]
                cur_li = nxt_li
            else:
                break
        if p_c >= n_nl or nl_text[p_c] != ",":
            break
        p_next = p_c + 1
        while p_next < line_ends[cur_li] and nl_text[p_next] in (" ", "\t"):
            p_next += 1
        if p_next == line_ends[cur_li] and p_next < n_nl and nl_text[p_next] == "\n":
            nxt_li = cur_li + 1
            if not _can_cont_line(nxt_li, allow_param=True):
                break
            p_next = line_starts[nxt_li]
        nxt_param = _scan_param_or_atom(
            p_next, require_param=True, allow_param_cont=True
        )
        if nxt_param is None:
            break
        cur_end = nxt_param[0]

    return cur_end


def _redact_rich_column_run(
    run_cells: list[tuple[int, int, str]],
    *,
    escape_level: int,
    edits: list[tuple[int, int, str]],
    nonempty_other_col: list[bool] | None = None,
    cell_trail_ws: list[int] | None = None,
    cell_raw_widths: list[int] | None = None,
    base_pad: int = 1,
    is_borderless: bool = False,
    matched_hdr_indices: list[int] | None = None,
) -> None:
    """Detect and map all 4 credential classes across a contiguous logical Rich column run."""
    if not run_cells:
        return
    # Build plain newline-joined logical column text + exact cell-to-absolute offset map.
    nl_parts: list[str] = []
    nl_map: list[tuple[int, int, int]] = []
    line_starts: list[int] = []
    line_ends: list[int] = []
    lines: list[str] = []
    cur_j = 0
    for idx_c, (abs_s, _abs_e, c_txt) in enumerate(run_cells):
        if idx_c > 0:
            nl_parts.append("\n")
            cur_j += 1
        js = cur_j
        je = cur_j + len(c_txt)
        nl_parts.append(c_txt)
        nl_map.append((js, je, abs_s))
        line_starts.append(js)
        line_ends.append(je)
        lines.append(c_txt)
        cur_j = je
    nl_text = "".join(nl_parts)
    if not nl_text:
        return
    other_col_flags = (
        nonempty_other_col
        if nonempty_other_col is not None and len(nonempty_other_col) == len(run_cells)
        else [False] * len(run_cells)
    )
    n_nl = len(nl_text)
    nl_low = nl_text.lower()
    nl_compact = nl_low.replace("\n", "") if len(run_cells) > 1 else nl_low

    # ------------------------------------------------------------------
    # Detector A: Proxy URLs (including split schemes like `https:\n//` or `http\ns://`)
    # ------------------------------------------------------------------
    if "@" in nl_text and (":" in nl_text or "/" in nl_text):
        scan_p = 0
        while scan_p < n_nl:
            m_p = _RICH_COL_PROXY_START_RE.search(nl_text, scan_p)
            if m_p is None:
                break
            p_start = m_p.start()
            p_scheme_end = m_p.end()
            scan_p = p_scheme_end
            l0 = bisect.bisect_right(line_starts, p_start) - 1
            lm = bisect.bisect_right(line_starts, p_scheme_end - 1) - 1
            scheme_was_split = lm > l0
            # Collect contiguous URL token slices across wrapped lines starting at (l0, p_start).
            # Lines l0..lm form the scheme-bearing first logical segment `seg0`.
            seg_chunks: list[list[tuple[str, int, int]]] = []
            seg0_parts: list[tuple[str, int, int]] = []
            reached_eol = True
            for li in range(l0, lm + 1):
                c_start = p_start if li == l0 else line_starts[li]
                le_li = line_ends[li]
                if li < lm:
                    seg0_parts.append((nl_text[c_start:le_li], c_start, le_li))
                else:
                    # Zero-slice scan from scheme end to token end (avoids O(N^2) on comma-URL lines).
                    tok_rem_len = _rich_proxy_cell_token_len(
                        nl_text, p_scheme_end, le_li, escape_level=escape_level
                    )
                    take_end = p_scheme_end + tok_rem_len
                    seg0_parts.append((nl_text[c_start:take_end], c_start, take_end))
                    reached_eol = take_end == le_li
            seg_chunks.append(seg0_parts)
            if reached_eol:
                for li in range(lm + 1, min(len(lines), lm + 65)):
                    c_txt = lines[li]
                    if (
                        not c_txt
                        or c_txt[0] in (" ", "\t")
                        or c_txt.startswith(_WRAPPED_QUERY_NON_CONT_PREFIXES)
                        or _SCHEME_PREFIX_RE.match(c_txt)
                    ):
                        break
                    t_len = _rich_proxy_cell_token_len(c_txt, escape_level=escape_level)
                    if t_len <= 0:
                        break
                    seg_chunks.append([(c_txt[:t_len], line_starts[li], line_starts[li] + t_len)])
                    if t_len < len(c_txt):
                        break
            win_segs = ["".join(ch[0] for ch in grp) for grp in seg_chunks]
            if (len(win_segs) >= 2 or scheme_was_split) and any("@" in s for s in win_segs):
                first_at = next(k for k, s in enumerate(win_segs) if "@" in s)
                last_cont = max(
                    k for k, s in enumerate(win_segs) if ("@" in s or s.startswith(":"))
                )
                start_cand = 0 if scheme_was_split else max(1, first_at)
                joined = "".join(win_segs[:start_cand])
                best: tuple[int, str, str, str] | None = None
                for cand_end in range(start_cand, len(win_segs)):
                    joined = joined + win_segs[cand_end]
                    core = joined.rstrip(".,:;!?")
                    if not core or "@" not in core:
                        continue
                    if cand_end > 0:
                        port_tail_segs, _port_tail_seps = _midword_port_tail(
                            win_segs, None, cand_end
                        )
                        has_later_cont = bool(port_tail_segs) or (cand_end < last_cont)
                        next_from_0 = win_segs[1 : cand_end + 1]
                        if _is_complete_url_refusing_join(
                            win_segs[0], next_from_0, core, allow_quotes=False
                        ):
                            forbidden_break_0 = (
                                _has_forbidden_continuation_token(
                                    [*next_from_0, *port_tail_segs]
                                )
                                if port_tail_segs
                                else _has_forbidden_continuation_token(next_from_0)
                            )
                            if best is not None and (
                                not has_later_cont or forbidden_break_0
                            ):
                                break
                            if _has_intermediate_scalar_metric(next_from_0):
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
                                    else _has_forbidden_continuation_token(
                                        next_from_best
                                    )
                                )
                                if not has_later_cont or forbidden_break_b:
                                    break
                                continue
                    redacted_core = _redact_proxy_url_core(core)
                    if redacted_core != core:
                        best = (cand_end, joined, core, redacted_core)
                if best is not None:
                    cand_end, _joined_b, core, redacted_core = best
                    scheme_sep = core.find("://")
                    marker = "://[REDACTED]@"
                    m_pos = redacted_core.find(marker)
                    if scheme_sep != -1 and m_pos != -1:
                        cred_start = scheme_sep + 3
                        suffix_after_at = redacted_core[m_pos + len(marker) :]
                        cred_end = len(core) - len(suffix_after_at) - 1
                        if cred_start < cred_end < len(core) and core[cred_end] == "@":
                            # Map `[cred_start, cred_end)` in `core` back to `nl_text` spans.
                            joined_off = 0
                            cred_nl_spans: list[tuple[int, int]] = []
                            at_nl_pos: int | None = None
                            for grp in seg_chunks[: cand_end + 1]:
                                for s_txt, j_s, _j_e in grp:
                                    s_end = joined_off + len(s_txt)
                                    if joined_off <= cred_end < s_end:
                                        at_nl_pos = j_s + (cred_end - joined_off)
                                    ov_l = max(cred_start, joined_off)
                                    ov_r = min(cred_end, s_end)
                                    if ov_r > ov_l:
                                        cred_nl_spans.append(
                                            (j_s + (ov_l - joined_off), j_s + (ov_r - joined_off))
                                        )
                                    joined_off = s_end
                            if cred_nl_spans:
                                flat_slices: list[tuple[int, int]] = []
                                at_abs_pos: int | None = None
                                if at_nl_pos is not None:
                                    at_idx = bisect.bisect_right(line_ends, at_nl_pos)
                                    if at_idx < len(nl_map):
                                        m_js, m_je, m_abs = nl_map[at_idx]
                                        if m_js <= at_nl_pos < m_je:
                                            at_abs_pos = m_abs + (at_nl_pos - m_js)
                                n_map = len(nl_map)
                                for nl_s, nl_e in cred_nl_spans:
                                    mk = bisect.bisect_right(line_ends, nl_s)
                                    while mk < n_map:
                                        m_js, m_je, m_abs = nl_map[mk]
                                        if m_js >= nl_e:
                                            break
                                        ov_l = max(nl_s, m_js)
                                        ov_r = min(nl_e, m_je)
                                        if ov_r > ov_l:
                                            flat_slices.append(
                                                (m_abs + (ov_l - m_js), m_abs + (ov_r - m_js))
                                            )
                                        mk += 1
                                if flat_slices:
                                    if at_abs_pos is not None and flat_slices[-1][1] == at_abs_pos:
                                        for idx_fs, (fs_s, fs_e) in enumerate(flat_slices):
                                            edits.append(
                                                (
                                                    fs_s,
                                                    fs_e,
                                                    "[REDACTED]"
                                                    if idx_fs == len(flat_slices) - 1
                                                    else "",
                                                )
                                            )
                                    elif at_abs_pos is not None:
                                        for fs_s, fs_e in flat_slices:
                                            edits.append((fs_s, fs_e, ""))
                                        edits.append((at_abs_pos, at_abs_pos, "[REDACTED]"))
                                    else:
                                        for idx_fs, (fs_s, fs_e) in enumerate(flat_slices):
                                            edits.append(
                                                (
                                                    fs_s,
                                                    fs_e,
                                                    "[REDACTED]"
                                                    if idx_fs == len(flat_slices) - 1
                                                    else "",
                                                )
                                            )

    # ------------------------------------------------------------------
    # Detector B: Query / Relative URL tokens (including wrapped before `?` & split scheme)
    # ------------------------------------------------------------------
    if "?" in nl_text or ("#" in nl_text and "=" in nl_text):
        q_spans: list[tuple[int, int]] = []
        q_line_cache: dict[int, _WrappedLineIndex] = {}
        q_last_slot: list[_WrappedLineIndex | None] = [None]
        q_stop_set: set[int] = set()
        if any(other_col_flags):
            for i in range(1, len(lines)):
                if other_col_flags[i] and (
                    _PURE_NUMERIC_SCALAR_CELL_RE.match(lines[i])
                    or _RICH_PLAIN_STATUS_CELL_RE.match(lines[i])
                ):
                    q_stop_set.add(line_starts[i])
        if cell_trail_ws is not None and cell_raw_widths is not None:
            for i in range(1, len(lines)):
                if (
                    cell_raw_widths[i - 1] > 0
                    and cell_raw_widths[i - 1] == cell_raw_widths[i]
                    and cell_trail_ws[i - 1] > base_pad
                    and lines[i - 1]
                    and lines[i - 1][-1] not in "-/=_.,;?&:"
                ):
                    q_stop_set.add(line_starts[i])
        q_stop_starts: frozenset[int] | None = frozenset(q_stop_set) if q_stop_set else None
        if ":" in nl_text and "/" in nl_text:
            pos_q = 0
            while pos_q < n_nl:
                m_q = _RICH_COL_HTTP_WS_START_RE.search(nl_text, pos_q)
                if m_q is None:
                    break
                u_spans, end_q = _scan_wrapped_query_url_secret_spans(
                    nl_text,
                    m_q.start(),
                    match_end=m_q.end(),
                    line_cache=q_line_cache,
                    last_line_slot=q_last_slot,
                    text_has_esc_dq=False,
                    scheme_end_override=m_q.end(),
                    stop_line_starts=q_stop_starts,
                )
                if u_spans:
                    q_spans.extend(u_spans)
                next_pos_q = max(end_q, m_q.end())
                nested_pos_q = m_q.end()
                outer_cov_q: list[tuple[int, int]] = sorted(u_spans) if u_spans else []
                cov_idx_q = 0
                nested_cov_end_q = -1
                outer_frag_pos_q = nl_text.find("#", m_q.end(), next_pos_q)
                nested_m_q = _RICH_COL_HTTP_WS_START_RE.search(
                    nl_text, nested_pos_q, min(n_nl, next_pos_q + 16)
                )
                while nested_m_q is not None and nested_m_q.start() < next_pos_q:
                    nm_s_q = nested_m_q.start()
                    if nm_s_q < nested_cov_end_q:
                        nested_pos_q = max(nested_m_q.end(), nested_cov_end_q)
                        nested_m_q = (
                            _RICH_COL_HTTP_WS_START_RE.search(
                                nl_text, nested_pos_q, min(n_nl, next_pos_q + 16)
                            )
                            if nested_pos_q < next_pos_q
                            else None
                        )
                        continue
                    while (
                        cov_idx_q < len(outer_cov_q)
                        and outer_cov_q[cov_idx_q][1] <= nm_s_q
                    ):
                        cov_idx_q += 1
                    if (
                        cov_idx_q < len(outer_cov_q)
                        and outer_cov_q[cov_idx_q][0]
                        <= nm_s_q
                        < outer_cov_q[cov_idx_q][1]
                    ):
                        nested_pos_q = max(
                            nested_m_q.end(), outer_cov_q[cov_idx_q][1]
                        )
                        nested_m_q = (
                            _RICH_COL_HTTP_WS_START_RE.search(
                                nl_text, nested_pos_q, min(n_nl, next_pos_q + 16)
                            )
                            if nested_pos_q < next_pos_q
                            else None
                        )
                        continue
                    next_nested_m_q = _RICH_COL_HTTP_WS_START_RE.search(
                        nl_text, nested_m_q.end(), min(n_nl, next_pos_q + 16)
                    )
                    if next_nested_m_q is not None and next_nested_m_q.start() >= next_pos_q:
                        next_nested_m_q = None
                    in_frag_q = (
                        outer_frag_pos_q != -1 and nm_s_q > outer_frag_pos_q
                    )
                    nu_spans, nu_end = _scan_wrapped_query_url_secret_spans(
                        nl_text,
                        nm_s_q,
                        match_end=nested_m_q.end(),
                        line_cache=q_line_cache,
                        last_line_slot=q_last_slot,
                        text_has_esc_dq=False,
                        scheme_end_override=nested_m_q.end(),
                        stop_line_starts=q_stop_starts,
                        nested_in_query=True,
                        nested_in_fragment=in_frag_q,
                        nested_next_url_start=(
                            next_nested_m_q.start()
                            if next_nested_m_q is not None
                            else -1
                        ),
                    )
                    if nu_spans:
                        q_spans.extend(nu_spans)
                        max_nu_e = max(sp_e for _sp_s, sp_e in nu_spans)
                        if max_nu_e > nested_cov_end_q:
                            nested_cov_end_q = max_nu_e
                    if nu_end > next_pos_q:
                        next_pos_q = nu_end
                        next_nested_m_q = _RICH_COL_HTTP_WS_START_RE.search(
                            nl_text, nested_m_q.end(), min(n_nl, next_pos_q + 16)
                        )
                    if in_frag_q and nu_end > nested_m_q.end():
                        if (
                            next_nested_m_q is None
                            or next_nested_m_q.start() < nu_end
                        ):
                            next_nested_m_q = (
                                _RICH_COL_HTTP_WS_START_RE.search(
                                    nl_text, nu_end, min(n_nl, next_pos_q + 16)
                                )
                                if nu_end < next_pos_q
                                else None
                            )
                    nested_m_q = next_nested_m_q
                pos_q = next_pos_q
        prev_q_floor = 0
        q_find = 0
        last_rel_end_r = -1
        last_rel_frag_r = -1
        outer_rel_cov_r: list[tuple[int, int]] = []
        outer_rel_cov_idx_r = 0
        nested_rel_cov_end_r = -1
        while q_find < n_nl:
            q_idx = nl_text.find("?", q_find)
            if q_idx == -1:
                break
            q_find = q_idx + 1
            while (
                outer_rel_cov_idx_r < len(outer_rel_cov_r)
                and outer_rel_cov_r[outer_rel_cov_idx_r][1] <= q_idx
            ):
                outer_rel_cov_idx_r += 1
            if q_idx < nested_rel_cov_end_r or (
                outer_rel_cov_idx_r < len(outer_rel_cov_r)
                and outer_rel_cov_r[outer_rel_cov_idx_r][0]
                <= q_idx
                < outer_rel_cov_r[outer_rel_cov_idx_r][1]
            ):
                prev_q_floor = q_idx + 1
                continue
            rel_s = _find_relative_url_start_before_q(
                nl_text, q_idx, prev_q_floor, allow_double=False
            )
            prev_q_floor = q_idx + 1
            if rel_s != -1:
                is_nested_rel_r = q_idx < last_rel_end_r
                in_rel_frag_r = bool(
                    is_nested_rel_r
                    and last_rel_frag_r != -1
                    and q_idx > last_rel_frag_r
                )
                next_q_stop_r = nl_text.find("?", q_idx + 1) if is_nested_rel_r else -1
                r_spans, r_end = _scan_wrapped_query_url_secret_spans(
                    nl_text,
                    rel_s,
                    match_end=q_idx + 1,
                    line_cache=q_line_cache,
                    last_line_slot=q_last_slot,
                    text_has_esc_dq=False,
                    stop_line_starts=q_stop_starts,
                    nested_in_query=is_nested_rel_r,
                    nested_in_fragment=in_rel_frag_r,
                    nested_next_url_start=next_q_stop_r,
                )
                if not is_nested_rel_r:
                    last_rel_end_r = r_end
                    last_rel_frag_r = nl_text.find("#", q_idx + 1, r_end)
                    outer_rel_cov_r = sorted(r_spans) if r_spans else []
                    outer_rel_cov_idx_r = 0
                    nested_rel_cov_end_r = -1
                else:
                    if r_end > last_rel_end_r:
                        last_rel_end_r = r_end
                    if r_spans:
                        max_rs_er = max(sp_e for _sp_s, sp_e in r_spans)
                        if max_rs_er > nested_rel_cov_end_r:
                            nested_rel_cov_end_r = max_rs_er
                if r_spans:
                    q_spans.extend(r_spans)
        for qs, qe in q_spans:
            _map_nl_span_to_edits(
                nl_map, qs, qe, edits, repl_mode="first", line_ends=line_ends
            )

    # ------------------------------------------------------------------
    # Detector C: Folded & Multi-Row Auth Headers & Colab Token Headers
    # ------------------------------------------------------------------
    if (
        "authorization" in nl_compact
        or "token" in nl_compact
        or "client_secret" in nl_compact
    ):
        scan_h = 0
        det_c_q_parity_state: list[int] = [-1, 0, 0, 0, -2, -1, 0, 0]
        while scan_h < n_nl:
            m_h = _RICH_COL_HEADER_RE.search(nl_text, scan_h)
            if m_h is None:
                break
            hdr_li = bisect.bisect_right(line_starts, m_h.start()) - 1
            raw_hdr_end = m_h.end()
            val_pos = raw_hdr_end
            scan_h = val_pos
            if val_pos >= n_nl:
                break
            is_auth_hdr = m_h.group("tok") is None
            # Subcase C1: Quoted header value (single/double/JSON-escaped quotes)
            q_info = _find_quoted_interior(
                nl_text,
                val_pos,
                escape_level=escape_level,
                need_repl_delim=False,
                quote_parity_state=det_c_q_parity_state,
            )
            if q_info is not None:
                q_vs, q_ve, q_close, _q_delim = q_info
                inner_txt = nl_text[q_vs:q_ve]
                red_start = q_vs
                if is_auth_hdr:
                    m_sc = _RICH_COL_KNOWN_SCHEME_PREFIX_RE.match(inner_txt)
                    if m_sc is not None:
                        red_start = q_vs + m_sc.end()
                rem_unwrapped = nl_text[red_start:q_ve].replace("\n", "").strip()
                if rem_unwrapped and rem_unwrapped != "[REDACTED]":
                    if matched_hdr_indices is not None:
                        matched_hdr_indices.append(hdr_li)
                    if is_borderless and red_start > line_ends[hdr_li]:
                        edits.append(
                            (run_cells[hdr_li][1], run_cells[hdr_li][1], " [REDACTED]")
                        )
                        _map_nl_span_to_edits(
                            nl_map,
                            red_start,
                            q_ve,
                            edits,
                            repl_mode="clear",
                            line_ends=line_ends,
                        )
                    else:
                        _map_nl_span_to_edits(
                            nl_map,
                            red_start,
                            q_ve,
                            edits,
                            repl_mode="first",
                            line_ends=line_ends,
                        )
                scan_h = q_close
                continue
            # Subcase C2: Unquoted header value (possibly space-wrapped onto next line & mid-token folded)
            has_known_scheme = False
            is_param_scheme = False
            scheme_end_li = hdr_li
            if is_auth_hdr:
                m_sc = _RICH_COL_KNOWN_SCHEME_PREFIX_RE.match(nl_text, val_pos)
                if m_sc is not None:
                    has_known_scheme = True
                    scheme_clean = m_sc.group(0).replace("\n", "").strip().lower()
                    is_param_scheme = scheme_clean not in _RICH_TOKEN68_AUTH_SCHEMES
                    scheme_end_li = (
                        bisect.bisect_right(
                            line_starts, max(raw_hdr_end, m_sc.end() - 1)
                        )
                        - 1
                    )
                    val_pos = m_sc.end()
            if val_pos >= n_nl:
                break
            li = bisect.bisect_right(line_starts, val_pos) - 1
            if li < 0 or li >= len(lines):
                continue
            # If value starts at line start (wrapped after header/scheme), ensure it isn't a new header/metric.
            if val_pos == line_starts[li] and _is_rich_header_continuation_stop(
                lines,
                li,
                is_first_value_line=True,
                allow_param=is_param_scheme,
                nonempty_other_col=other_col_flags,
            ):
                continue
            if nl_text.startswith("[REDACTED]", val_pos):
                scan_h = val_pos + len("[REDACTED]")
                continue
            if is_auth_hdr:
                final_end = _scan_rich_auth_unquoted_value(
                    nl_text,
                    val_pos,
                    lines,
                    line_starts,
                    line_ends,
                    other_col_flags,
                    has_known_scheme=has_known_scheme,
                    is_param_scheme=is_param_scheme,
                    escape_level=escape_level,
                    cell_trail_ws=cell_trail_ws,
                    cell_raw_widths=cell_raw_widths,
                    base_pad=base_pad,
                    quote_parity_state=det_c_q_parity_state,
                )
                if final_end <= val_pos:
                    continue
            else:
                # Scan token on starting value line `li`
                cur_end = val_pos
                while (
                    cur_end < line_ends[li]
                    and nl_text[cur_end] not in _RICH_COL_HEADER_STOP_CHARS
                ):
                    cur_end += 1
                if cur_end <= val_pos:
                    continue
                reached_line_end = cur_end == line_ends[li]
                final_end = cur_end
                if reached_line_end:
                    for nxt_li in range(li + 1, len(lines)):
                        if (
                            cell_trail_ws is not None
                            and cell_raw_widths is not None
                            and cell_raw_widths[nxt_li - 1] > 0
                            and cell_raw_widths[nxt_li - 1] == cell_raw_widths[nxt_li]
                            and cell_trail_ws[nxt_li - 1] > base_pad
                            and lines[nxt_li - 1]
                            and lines[nxt_li - 1][-1] not in "-/=_.,:"
                        ):
                            break
                        if _is_rich_header_continuation_stop(
                            lines, nxt_li, nonempty_other_col=other_col_flags
                        ):
                            break
                        ln_n = lines[nxt_li]
                        t_end = 0
                        while (
                            t_end < len(ln_n)
                            and ln_n[t_end] not in _RICH_COL_HEADER_STOP_CHARS
                        ):
                            t_end += 1
                        if t_end <= 0:
                            break
                        final_end = line_starts[nxt_li] + t_end
                        if t_end < len(ln_n):
                            break
            end_li = bisect.bisect_right(line_starts, max(val_pos, final_end - 1)) - 1
            # Defer single-row unsplit headers to `_AUTH_HEADER_RE` / `_COLAB_SECRET_RE` so Detector C
            # never shadows scheme/param-aware single-line redaction.
            if hdr_li == end_li and (
                escape_level < 2 or '\\"' not in nl_text[val_pos:final_end]
            ):
                scan_h = final_end
                continue
            unwrapped_hdr_val = nl_text[val_pos:final_end].replace("\n", "").strip()
            if unwrapped_hdr_val and unwrapped_hdr_val != "[REDACTED]":
                if matched_hdr_indices is not None:
                    matched_hdr_indices.append(hdr_li)
                hdr_prefix_trim = nl_text[m_h.start() : raw_hdr_end].rstrip(" \t\n")
                colon_li = (
                    bisect.bisect_right(
                        line_starts, m_h.start() + len(hdr_prefix_trim) - 1
                    )
                    - 1
                    if hdr_prefix_trim
                    else hdr_li
                )
                if (
                    is_borderless
                    and li > colon_li
                    and colon_li >= hdr_li
                    and hdr_prefix_trim.endswith(":")
                ):
                    if (
                        has_known_scheme
                        and scheme_end_li > colon_li
                        and raw_hdr_end < line_ends[colon_li]
                    ):
                        _map_nl_span_to_edits(
                            nl_map,
                            raw_hdr_end,
                            final_end,
                            edits,
                            repl_mode="first",
                            line_ends=line_ends,
                        )
                    else:
                        edits.append(
                            (
                                run_cells[colon_li][1],
                                run_cells[colon_li][1],
                                " [REDACTED]",
                            )
                        )
                        clear_from = (
                            raw_hdr_end
                            if (has_known_scheme and scheme_end_li > colon_li)
                            else val_pos
                        )
                        _map_nl_span_to_edits(
                            nl_map,
                            clear_from,
                            final_end,
                            edits,
                            repl_mode="clear",
                            line_ends=line_ends,
                        )
                else:
                    _map_nl_span_to_edits(
                        nl_map,
                        val_pos,
                        final_end,
                        edits,
                        repl_mode="first",
                        line_ends=line_ends,
                    )
            scan_h = final_end

    # ------------------------------------------------------------------
    # Detector D: `Port could not be cast`, `InvalidHeader`, and `urllib3` `Failed to parse:`
    # ------------------------------------------------------------------
    if "port" in nl_compact and "cast" in nl_compact:
        det_d_pc_q_state: list[int] = [-1, 0, 0, 0, -2, -1, 0, 0]
        for m_pc in _RICH_COL_PORT_CAST_RE.finditer(nl_text):
            q_info = _find_quoted_interior(
                nl_text,
                m_pc.end(),
                escape_level=escape_level,
                need_repl_delim=False,
                quote_parity_state=det_d_pc_q_state,
            )
            if q_info is not None:
                vs, ve, _ce, _rd = q_info
                if nl_text[vs:ve].replace("\n", "") != "[REDACTED]":
                    _map_nl_span_to_edits(
                        nl_map, vs, ve, edits, repl_mode="first", line_ends=line_ends
                    )
    if "invalid" in nl_compact and "header" in nl_compact:
        det_d_ih_q_state: list[int] = [-1, 0, 0, 0, -2, -1, 0, 0]
        for m_ih in _RICH_COL_INVALID_HEADER_RE.finditer(nl_text):
            q_info = _find_quoted_interior(
                nl_text,
                m_ih.end(),
                escape_level=escape_level,
                allow_bytes_prefix=True,
                need_repl_delim=False,
                quote_parity_state=det_d_ih_q_state,
            )
            if q_info is not None:
                vs, ve, _ce, _rd = q_info
                if nl_text[vs:ve].replace("\n", "") != "[REDACTED]":
                    _map_nl_span_to_edits(
                        nl_map, vs, ve, edits, repl_mode="first", line_ends=line_ends
                    )
    if "failed" in nl_compact and "parse:" in nl_compact:
        has_ellipsis_hint = ("\u2026" in nl_compact) or ("2026" in nl_compact)
        det_d_fp_q_state: list[int] = [-1, 0, 0, 0, -2, -1, 0, 0]
        for m_fp in _RICH_COL_FAILED_PARSE_PREFIX_RE.finditer(nl_text):
            matched_quoted_fp = False
            q_info = _find_quoted_interior(
                nl_text,
                m_fp.end(),
                escape_level=escape_level,
                need_repl_delim=False,
                quote_parity_state=det_d_fp_q_state,
            )
            if q_info is not None:
                vs, ve, ce, _rd = q_info
                if _RICH_COL_FAILED_PARSE_SUFFIX_RE.match(nl_text, ce):
                    matched_quoted_fp = True
                    if nl_text[vs:ve].replace("\n", "") != "[REDACTED]":
                        _map_nl_span_to_edits(
                            nl_map, vs, ve, edits, repl_mode="first", line_ends=line_ends
                        )
            if not matched_quoted_fp and has_ellipsis_hint:
                # Handle Rich `overflow="ellipsis"` truncating `Failed to parse: [']scheme://user:SECRET…`
                # (raw `…` or JSON-escaped `\u2026`/`\\u2026`, including split across `\n`) right before `@host`.
                el_start = m_fp.end()
                k_q = 0
                while el_start + k_q < n_nl and k_q < 7 and nl_text[el_start + k_q] == "\\":
                    k_q += 1
                if el_start + k_q < n_nl and nl_text[el_start + k_q] in ("'", '"'):
                    el_start += k_q + 1
                    while el_start < n_nl and nl_text[el_start] in (" ", "\t", "\n"):
                        el_start += 1
                m_el_sc = _RICH_COL_PROXY_START_RE.match(nl_text, el_start)
                if m_el_sc is not None:
                    u_start = m_el_sc.end()
                    u_end = u_start
                    found_el = False
                    while u_end < n_nl:
                        c_el = nl_text[u_end]
                        if c_el == "\u2026":
                            found_el = True
                            break
                        if c_el == "\\":
                            # Match `\u2026` or `\\u2026` even when split across `\n`.
                            probe_chars: list[str] = []
                            pk = u_end
                            while pk < n_nl and len(probe_chars) < 7:
                                pch = nl_text[pk]
                                if pch != "\n":
                                    probe_chars.append(pch)
                                pk += 1
                            probe_low = "".join(probe_chars).lower()
                            if probe_low.startswith(("\\u2026", "\\\\u2026")):
                                found_el = True
                                break
                            break
                        if c_el in (" ", "\t", "\r", "/", "@"):
                            break
                        u_end += 1
                    if found_el:
                        u_raw = nl_text[u_start:u_end].replace("\n", "")
                        if ":" in u_raw:
                            _u_user, _sep, u_pass = u_raw.partition(":")
                            if (
                                u_pass
                                and u_pass != "[REDACTED]"
                                and not (u_pass.isascii() and u_pass.isdigit())
                            ):
                                _map_nl_span_to_edits(
                                    nl_map,
                                    u_start,
                                    u_end,
                                    edits,
                                    repl_mode="first",
                                    line_ends=line_ends,
                                )


def _parse_rich_minimal_row_cells(
    text: str,
    row_start: int,
    row_end: int,
    *,
    escape_level: int,
    allow_blank: bool = False,
) -> list[tuple[int, int, str, int, int, int]] | None:
    """Parse Rich `MINIMAL` inner-`│` row (including blank-col0 continuation rows) into cells."""
    row_e = row_end
    while row_e > row_start and text[row_e - 1] == "\r":
        row_e -= 1
    if row_start >= row_e or any(ch in _RICH_RULE_CHARS for ch in text[row_start:row_e]):
        return None
    inner_vbar_re = _RICH_BOX_FAMILY_RES[0][escape_level]
    inner_vbars = [
        (m_iv.start(), m_iv.end())
        for m_iv in inner_vbar_re.finditer(text, row_start, row_e)
    ]
    if not inner_vbars:
        return None
    bounds: list[tuple[int, int]] = []
    prev_b = row_start
    for vb_s, vb_e in inner_vbars:
        bounds.append((prev_b, vb_s))
        prev_b = vb_e
    bounds.append((prev_b, row_e))
    min_cells: list[tuple[int, int, str, int, int, int]] = []
    for raw_cs, raw_ce in bounds:
        cs = raw_cs
        ce = raw_ce
        while cs < ce and text[cs] in (" ", "\t"):
            cs += 1
        while ce > cs and text[ce - 1] in (" ", "\t"):
            ce -= 1
        c_txt = text[cs:ce]
        lead_ws = cs - raw_cs
        trail_ws = raw_ce - ce
        raw_w = (
            lead_ws
            + _rich_display_width(
                c_txt, escape_level=escape_level, unescape_json=True
            )
            + trail_ws
            if c_txt
            else raw_ce - raw_cs
        )
        min_cells.append((cs, ce, c_txt, trail_ws, raw_w, lead_ws))
    if allow_blank or any(c[2] for c in min_cells):
        return min_cells
    return None


def _parse_rich_row_cells_any(
    text: str,
    row_start: int,
    row_end: int,
    *,
    escape_level: int,
) -> tuple[int, list[tuple[int, int, str, int, int, int]]] | None:
    """Detect Rich box border family (`│`/`┃`/`║`/`|`) in O(1) prefix check and split into cells.

    Each cell is `(start, end, stripped_text, trailing_ws_before_vbar, raw_display_width, leading_ws_after_vbar)`.
    """
    s = row_start
    e = row_end
    while e > s and text[e - 1] in (" ", "\t", "\r"):
        e -= 1
    while s < e and text[s] in (" ", "\t"):
        s += 1
    if s >= e:
        return None
    ch0 = text[s]
    family = -1
    if ch0 == "│":
        family = 0
    elif ch0 == "┃":
        family = 1
    elif ch0 == "║":
        family = 2
    elif ch0 == "|":
        family = 3
    elif ch0 == "\\":
        # Check `\u2502`/`\\u2502`, `\u2503`/`\\u2503`, `\u2551`/`\\u2551`
        rem_low = text[s : min(e, s + 7)].lower()
        if rem_low.startswith(("\\u2502", "\\\\u2502")):
            family = 0
        elif rem_low.startswith(("\\u2503", "\\\\u2503")):
            family = 1
        elif rem_low.startswith(("\\u2551", "\\\\u2551")):
            family = 2
    if family == -1:
        # Support Rich `MINIMAL` / `MINIMAL_DOUBLE_HEAD` / `MINIMAL_HEAVY_HEAD` rows
        # (inner `│` separators without outer borders, excluding rule/separator lines).
        min_cells = _parse_rich_minimal_row_cells(
            text, row_start, row_end, escape_level=escape_level
        )
        if min_cells is not None:
            return 4, min_cells
        return None
    vbar_re = _RICH_BOX_FAMILY_RES[family][escape_level]
    m_first = vbar_re.match(text, s, e)
    if m_first is None:
        return None
    vbars: list[tuple[int, int]] = [(m_first.start(), m_first.end())]
    for m_v in vbar_re.finditer(text, m_first.end(), e):
        vbars.append((m_v.start(), m_v.end()))
    # Support Rich `HEAVY_EDGE` (`┃ ... │ ... ┃`) and `DOUBLE_EDGE` (`║ ... │ ... ║`).
    if family in (1, 2) and len(vbars) == 2 and vbars[-1][1] == e:
        inner_vbar_re = _RICH_BOX_FAMILY_RES[0][escape_level]
        inner_vbars = [
            (m_iv.start(), m_iv.end())
            for m_iv in inner_vbar_re.finditer(text, vbars[0][1], vbars[1][0])
        ]
        if inner_vbars:
            vbars = [vbars[0], *inner_vbars, vbars[1]]
    if len(vbars) < 2:
        # Support left-bordered Unicode Rich rows (`│ ...` without right border) as 1-col rows.
        if family in (0, 1, 2) and len(vbars) == 1:
            cs = vbars[0][1]
            ce = e
            while cs < ce and text[cs] in (" ", "\t"):
                cs += 1
            while ce > cs and text[ce - 1] in (" ", "\t"):
                ce -= 1
            return family, [(cs, ce, text[cs:ce], 0, 0, 0)]
        return None
    if vbars[-1][1] != e:
        if family == 0 and s > row_start:
            min_cells = _parse_rich_minimal_row_cells(
                text, row_start, row_end, escape_level=escape_level
            )
            if min_cells is not None:
                return 4, min_cells
        return None
    cells: list[tuple[int, int, str, int, int, int]] = []
    for idx_v in range(len(vbars) - 1):
        raw_cs = vbars[idx_v][1]
        raw_ce = vbars[idx_v + 1][0]
        cs = raw_cs
        ce = raw_ce
        while cs < ce and text[cs] in (" ", "\t"):
            cs += 1
        while ce > cs and text[ce - 1] in (" ", "\t"):
            ce -= 1
        c_txt = text[cs:ce]
        lead_ws = cs - raw_cs
        trail_ws = raw_ce - ce
        if c_txt:
            raw_w = (
                lead_ws
                + _rich_display_width(
                    c_txt, escape_level=escape_level, unescape_json=True
                )
                + trail_ws
            )
        else:
            raw_w = raw_ce - raw_cs
        cells.append((cs, ce, c_txt, trail_ws, raw_w, lead_ws))
    return family, cells


_RICH_PAIRED_SECRET_HEADERS: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-goog-colab-token",
        "x-colab-runtime-proxy-token",
    }
)
_RICH_PAIRED_AUTH_SCHEME_RE = re.compile(
    rf"^({_KNOWN_AUTH_SCHEMES})(?:[ \t]+|$)",
    re.IGNORECASE,
)
_RICH_HTTP_HEADER_LABEL_RE = re.compile(
    r"^(?:"
    r"X-[A-Z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*"
    r"|[A-Z][a-z]+(?:-[A-Z][a-z0-9]+)+"
    r"|(?!(?:sk|pk|tok|rp|ghp|gho|glpat|xox[baprs])-)"
    r"(?:x-(?:[a-z0-9]{1,20}(?:-[a-z0-9]{1,20})+|[a-z]{2,20})"
    r"|(?:accept|access-control|alt|b3|cache|cdn|cf|content|cross-origin|early|"
    r"expect|fastly|fly|grpc|http2|if|keep|last|max|ot|permissions|proxy|"
    r"referrer|retry|sec|server|set|strict|timing|trace|transfer|upgrade|user|"
    r"www)(?:-[a-z0-9]{1,20})+)"
    r")$"
)
_RICH_HTTP2_PSEUDO_HEADERS: frozenset[str] = frozenset(
    {":authority", ":method", ":path", ":protocol", ":scheme", ":status"}
)
_RICH_LOWER_SNAKE_LABEL_RE = re.compile(
    r"^(?!(?:tok|sk|pk|rp|sec|ghp|gho)_)"
    r"(?!.*(?:secret|token|passwd|password|credential|bearer|oauth|apikey|api_key))"
    r"[a-z]{2,16}(?:_[a-z]{2,16}){1,2}$"
)
_RICH_SINGLE_WORD_HTTP_HEADERS: frozenset[str] = frozenset(
    {
        "accept",
        "age",
        "allow",
        "connection",
        "cookie",
        "date",
        "dnt",
        "etag",
        "expect",
        "expires",
        "forwarded",
        "from",
        "host",
        "http2",
        "link",
        "location",
        "origin",
        "pragma",
        "range",
        "referer",
        "server",
        "te",
        "trailer",
        "upgrade",
        "vary",
        "via",
        "warning",
    }
)
_RICH_COMMON_FIELD_LABELS: frozenset[str] = frozenset(
    {
        "status",
        "method",
        "endpoint",
        "model",
        "run_id",
        "gpu",
        "timeout",
        "region",
        "user_id",
        "protocol",
        "url",
        "id",
        "ip",
        "stage",
        "phase",
        "step",
        "epoch",
        "batch",
        "seed",
        "worker",
        "node",
        "pod",
        "service",
        "env",
        "zone",
        "path",
        "port",
        "addr",
        "level",
        "code",
        "rc",
        "version",
        "client_id",
        "request_id",
        "trace_id",
        "span_id",
        "session_id",
        "project_id",
        "job_id",
        "task_id",
        "device",
        "hardware",
        "runtime",
        "dataset",
        "metric",
        "loss",
        "accuracy",
    }
)
_RICH_CORE_ROW_STAGE_START_RE = re.compile(
    r"^(?:eval|test|val|validation|train|training|infer|inference|dev|"
    r"bench|benchmark|result|results|summary|check|verify|report|setup|"
    r"teardown|cleanup|init|predict|deploy|export)"
    r"(?:$|[_.\s/-]|[0-9])",
    re.IGNORECASE,
)
_RICH_EXT_ROW_STAGE_START_RE = re.compile(
    r"^(?:(?:metric|metrics|status|score|loss|acc|accuracy|output|final)"
    r"(?:$|[_.\s/-]|[0-9])"
    r"|(?:step|epoch|iter|batch|phase|stage|run|trial|fold)(?:[_./-]|[0-9]))",
    re.IGNORECASE,
)
_RICH_SECRET_TOKEN_PREFIXES: tuple[str, ...] = (
    "tok_",
    "sk_",
    "sk-",
    "pk_",
    "pk-",
    "rp_",
    "sec_",
    "ghp_",
    "gho_",
    "glpat-",
    "xoxb-",
    "xoxa-",
    "xoxp-",
    "xoxr-",
    "xoxs-",
    "ya29.",
)
_RICH_SECRET_TOKEN_CASE_PREFIXES: tuple[str, ...] = ("eyJ", "AKIA", "AIza")
_RICH_BENIGN_COUNTER_CELL_RE = re.compile(
    r"^(?:step|epoch|batch|iter|iteration|checkpoint|ckpt|run|rank|gpu|cpu|node|pod|"
    r"worker|stage|phase|trial|fold|seed|train|eval|val|test|training|validation|testing|"
    r"model|dataset|metric|loss|acc|status|log|msg|event|job|task|exp|experiment)"
    r"(?:[_.-](?:[0-9]+|v[0-9]+|[a-z]{1,12}|[A-Z]))+$",
    re.IGNORECASE,
)


def _rich_cell_looks_like_secret_token(s: str) -> bool:
    """Return True iff *s* (or its leading token) strongly resembles a credential/token."""
    st = s.strip()
    if not st:
        return False
    if "[REDACTED]" in st:
        return True
    first_tok = st.split(None, 1)[0]
    low = first_tok.lower()
    if low.startswith(_RICH_SECRET_TOKEN_PREFIXES) or first_tok.startswith(
        _RICH_SECRET_TOKEN_CASE_PREFIXES
    ):
        return True
    if " " in st or "\t" in st:
        return False
    if len(st) < 8 or st.startswith(("/", "http://", "https://")):
        return False
    if (
        _RICH_PROSE_CELL_RE.match(st) is not None
        or _RICH_VERSION_LABEL_RE.match(st) is not None
        or _RICH_BENIGN_COUNTER_CELL_RE.match(st) is not None
    ):
        return False
    if ("=" in st and not st.endswith("=")) or ":" in st:
        return False
    has_u = any(ch.isupper() for ch in st)
    has_l = any(ch.islower() for ch in st)
    d_cnt = sum(1 for ch in st if ch.isdigit())
    if has_u and has_l and (d_cnt >= 1 or any(ch in st for ch in ("_", "-", ".", "+", "/", "="))):
        return True
    if len(st) >= 10 and d_cnt >= 2 and (has_u or has_l) and not st[:4].isdigit():
        return True
    if len(st) >= 8 and "_" in st and has_u and not st.isupper():
        return True
    if len(st) >= 12 and (st.endswith("=") or "+" in st):
        return True
    return False


def _rich_has_closing_pair_quote(s: str, delim: str, *, leading_bs: int = 0) -> bool:
    """Return True iff *s* contains an unescaped closing *delim* quote (accounting for *leading_bs*)."""
    if not s or not delim:
        return False
    if delim == "'":
        q_ch, mod, rem = "'", 2, 0
    elif delim == '"':
        q_ch, mod, rem = '"', 2, 0
    elif delim == '\\"':
        q_ch, mod, rem = '"', 4, 1
    elif delim == '\\\\\\"':
        q_ch, mod, rem = '"', 8, 3
    else:
        return False
    i = 0
    n_s = len(s)
    while i < n_s:
        idx = s.find(q_ch, i)
        if idx == -1:
            return False
        bs = 0
        j = idx - 1
        while j >= 0 and s[j] == "\\":
            bs += 1
            j -= 1
        if j < 0:
            bs += leading_bs
        if bs % mod == rem:
            return True
        i = idx + 1
    return False


def _rich_trailing_backslashes(s: str, *, prev_bs: int = 0) -> int:
    """Return trailing backslash count at the end of *s*, carrying *prev_bs* if *s* is all backslashes."""
    k = len(s) - 1
    while k >= 0 and s[k] == "\\":
        k -= 1
    cnt = len(s) - 1 - k
    return prev_bs + cnt if k < 0 else cnt


def _rich_leading_pair_quote_delim(s: str) -> str:
    """Return opening quote delimiter (`\\\\\\"`, `\\"`, `"`, or `'`) at start of *s*, else `""`."""
    for delim in ('\\\\\\"', '\\"', '"', "'"):
        if s.startswith(delim):
            return delim
    return ""
_RICH_VERSION_LABEL_RE = re.compile(r"^v?\d+(?:\.\d+)+$", re.IGNORECASE)
_RICH_TITLECASE_LABEL_RE = re.compile(r"^(?:[A-Z][a-z]{2,20}|[A-Z]{2,4})$")
_RICH_PROSE_CELL_RE = re.compile(
    r"^(?:[A-Za-z][a-z]{1,23}(?:/[0-9]{1,6})?|[0-9]{1,6}[ \t]+[a-z]{2,24})(?:[ \t]+[a-z]{2,24}){0,2}$"
)
_RICH_COLON_METRIC_SPACED_RE = re.compile(
    rf"^{_METRIC_IDENT_PAT}:[ \t]*[+-]?[0-9]+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?%?$"
)
_RICH_BENIGN_COLON_KV_RE = re.compile(
    rf"^{_BENIGN_LOG_KEYS}:[ \t]*[^&\s\"'\\<>)}}\],;]+$",
    re.IGNORECASE,
)
_RICH_HTTP_URL_CELL_RE = re.compile(r"^https?://[^\s@]+$", re.IGNORECASE)


def _is_non_secret_http_url_cell(s: str) -> bool:
    """Return True iff *s* is an HTTP(S) URL without userinfo or secret query parameters."""
    if _RICH_HTTP_URL_CELL_RE.match(s) is None:
        return False
    q_i = s.find("?")
    if q_i != -1:
        qs = s[q_i + 1 :].lower()
        if any(
            k in qs
            for k in (
                "token=",
                "secret=",
                "key=",
                "auth=",
                "password=",
                "passwd=",
                "sig=",
                "signature=",
            )
        ):
            return False
    return True


def _rich_line_first_char(s: str) -> str:
    """Return the first non-whitespace (optionally JSON-escaped \\uXXXX) char of *s*, else `""`."""
    st = s.lstrip(" \t")
    if not st:
        return ""
    if st[0] == "\\":
        low = st[:7].lower()
        if low.startswith("\\\\u") and len(st) >= 7:
            try:
                return chr(int(st[3:7], 16))
            except ValueError:
                return st[0]
        if low.startswith("\\u") and len(st) >= 6:
            try:
                return chr(int(st[2:6], 16))
            except ValueError:
                return st[0]
    return st[0]


def _process_rich_row_sequence(
    text: str,
    rows: list[tuple[int, int]],
    *,
    escape_level: int,
    edits: list[tuple[int, int, str]],
    borderless_only: bool = False,
) -> None:
    """Group consecutive Rich rows into column-aligned blocks and redact every logical column."""
    block_rows: list[list[tuple[int, int, str, int, int, int]]] = []
    block_cols = 0
    block_family = -1
    block_is_gutter = True
    block_prev_is_top_border = False
    block_prev_is_heavy_top = False
    block_prev_is_minimal_rule = False
    prev_line_was_top_border = False
    prev_line_was_heavy_top = False
    prev_line_was_minimal_rule = False

    def _flush_block(
        *,
        next_is_mid_rule: bool = False,
        next_is_heavy_head_rule: bool = False,
        col_gutters: list[int] | None = None,
    ) -> None:
        nonlocal block_rows, block_cols, block_family, block_is_gutter
        nonlocal block_prev_is_top_border, block_prev_is_heavy_top
        nonlocal block_prev_is_minimal_rule
        if not block_rows:
            return
        if block_family == 4 and len(block_rows) < 2:
            has_minimal_rule = block_prev_is_minimal_rule
            if not has_minimal_rule and escape_level == 0:
                b0_pos = block_rows[0][0][0]
                cur_ls = text.rfind("\n", 0, b0_pos) + 1
                if cur_ls > 0:
                    prev_ls = text.rfind("\n", 0, cur_ls - 1) + 1
                    has_minimal_rule = _is_rich_minimal_rule_line(
                        text, prev_ls, cur_ls - 1, escape_level=0
                    )
            if not has_minimal_rule:
                block_rows = []
                block_cols = 0
                block_family = -1
                block_is_gutter = True
                block_prev_is_top_border = False
                block_prev_is_heavy_top = False
                block_prev_is_minimal_rule = False
                return
        n_rows = len(block_rows)
        # Single O(R * C) precomputation pass: per-column base padding (handling left, right,
        # center, and asymmetric padding), per-row nonempty counts, and smallest preceding column
        # index triggering empty->nonempty or unfilled-wrap transitions.
        col_min_lead = [1_000_000] * block_cols
        col_max_lead = [0] * block_cols
        col_min_trail = [1_000_000] * block_cols
        col_max_trail = [0] * block_cols
        row_nonempty_count = [0] * n_rows
        for r_idx, r_cells in enumerate(block_rows):
            cnt = 0
            for c_i, cell in enumerate(r_cells):
                if cell[2]:
                    cnt += 1
                    ld = cell[5]
                    tr = cell[3]
                    if ld < col_min_lead[c_i]:
                        col_min_lead[c_i] = ld
                    if ld > col_max_lead[c_i]:
                        col_max_lead[c_i] = ld
                    if tr < col_min_trail[c_i]:
                        col_min_trail[c_i] = tr
                    if tr > col_max_trail[c_i]:
                        col_max_trail[c_i] = tr
            row_nonempty_count[r_idx] = cnt
        has_empty_peer_row = any(cnt < block_cols for cnt in row_nonempty_count)
        col_is_left_just = [
            col_min_lead[c_i] < 1_000_000
            and col_min_lead[c_i] == col_max_lead[c_i]
            for c_i in range(block_cols)
        ]
        col_is_right_just = [
            col_min_lead[c_i] < 1_000_000
            and col_min_trail[c_i] == col_max_trail[c_i]
            and col_max_lead[c_i] > col_min_lead[c_i]
            for c_i in range(block_cols)
        ]
        col_base_pads: list[int] = []
        for c_i in range(block_cols):
            if col_min_lead[c_i] >= 1_000_000:
                col_base_pads.append(1)
            elif col_is_right_just[c_i]:
                if col_min_trail[c_i] >= 2 or has_empty_peer_row:
                    col_base_pads.append(
                        col_min_lead[c_i]
                        if col_min_lead[c_i] <= col_min_trail[c_i] + 3
                        else col_min_trail[c_i]
                    )
                else:
                    col_base_pads.append(1)
            elif col_is_left_just[c_i]:
                if block_family == 5 and c_i < block_cols - 1:
                    col_base_pads.append(
                        col_gutters[c_i]
                        if col_gutters is not None and c_i < len(col_gutters)
                        else col_min_trail[c_i]
                    )
                elif (
                    col_min_lead[c_i] >= 2
                    and col_min_trail[c_i] >= col_min_lead[c_i]
                ) or (
                    has_empty_peer_row
                    and col_min_trail[c_i] >= col_min_lead[c_i]
                    and col_min_trail[c_i] <= col_min_lead[c_i] + 3
                ):
                    col_base_pads.append(
                        col_min_trail[c_i]
                        if col_min_trail[c_i] <= col_min_lead[c_i] + 3
                        else col_min_lead[c_i]
                    )
                else:
                    col_base_pads.append(1)
            elif (
                has_empty_peer_row
                and col_min_lead[c_i] >= 2
                and col_min_lead[c_i] == col_min_trail[c_i]
            ):
                col_base_pads.append(col_min_lead[c_i])
            else:
                col_base_pads.append(1)
        first_empty_to_nonempty = [block_cols] * n_rows
        first_unfilled_wrap_col = [block_cols] * n_rows
        for r_idx in range(1, n_rows):
            r_cells = block_rows[r_idx]
            prev_row = block_rows[r_idx - 1]
            fe = block_cols
            fu = block_cols
            for p in range(block_cols):
                p_cur_txt = r_cells[p][2]
                if not p_cur_txt:
                    continue
                p_prev_txt = prev_row[p][2]
                if not p_prev_txt:
                    if fe == block_cols:
                        fe = p
                elif fu == block_cols:
                    p_prev_pad = (
                        prev_row[p][5] if col_is_right_just[p] else prev_row[p][3]
                    )
                    p_bp = col_base_pads[p]
                    if p_prev_pad > p_bp:
                        fw_end = 0
                        while fw_end < len(p_cur_txt) and p_cur_txt[fw_end] not in (" ", "\t"):
                            fw_end += 1
                        if (
                            1
                            + _rich_display_width(
                                p_cur_txt[:fw_end],
                                escape_level=escape_level,
                                unescape_json=True,
                            )
                            <= p_prev_pad - p_bp
                        ):
                            fu = p
                if fe != block_cols and fu != block_cols:
                    break
            first_empty_to_nonempty[r_idx] = fe
            first_unfilled_wrap_col[r_idx] = fu

        is_borderless_block = block_family == 5
        paired_key_end_rows: set[tuple[int, int]] = set()
        paired_redactions: list[tuple[int, int, str, int, int]] = []
        is_header_row_block = False
        is_heavy_header_block = bool(
            n_rows == 1
            and block_cols >= 2
            and block_family == 1
            and block_prev_is_heavy_top
            and next_is_heavy_head_rule
        )
        if n_rows == 1 and block_cols >= 2:
            if block_cols >= 3 and block_prev_is_top_border and next_is_mid_rule:
                is_header_row_block = True
            elif escape_level == 0:
                b0_pos = block_rows[0][0][0]
                cur_ls = text.rfind("\n", 0, b0_pos) + 1
                cur_le = text.find("\n", block_rows[0][-1][1])
                if cur_ls > 0 and cur_le != -1:
                    prev_ls = text.rfind("\n", 0, cur_ls - 1) + 1
                    nxt_le = text.find("\n", cur_le + 1)
                    if nxt_le == -1:
                        nxt_le = len(text)
                    prev_ch = _rich_line_first_char(text[prev_ls : cur_ls - 1])
                    nxt_ch = _rich_line_first_char(text[cur_le + 1 : nxt_le])
                    if block_family == 1 and prev_ch == "┏" and nxt_ch == "┡":
                        is_heavy_header_block = True
                    elif (
                        block_cols >= 3
                        and prev_ch
                        and prev_ch in "┌╭┏╔+"
                        and nxt_ch
                        and nxt_ch in "├┡╠┠┣╞╟─━═+"
                    ):
                        is_header_row_block = True
        if block_cols >= 2 and not is_heavy_header_block:
            for c_idx in range(block_cols - 1):
                if is_header_row_block and c_idx > 0:
                    continue
                r_i = 0
                while r_i < n_rows:
                    k_txt = block_rows[r_i][c_idx][2]
                    if not k_txt:
                        r_i += 1
                        continue
                    k_norm = k_txt.rstrip(":").strip().lower()
                    key_end_r = -1
                    if k_norm in _RICH_PAIRED_SECRET_HEADERS:
                        key_end_r = r_i
                    elif len(k_norm) >= 2 and any(
                        h.startswith(k_norm) for h in _RICH_PAIRED_SECRET_HEADERS
                    ):
                        joined_k = k_txt
                        k_cur = r_i + 1
                        while k_cur < n_rows and k_cur < r_i + 5:
                            if any(block_rows[k_cur][p][2] for p in range(c_idx)) and (
                                first_empty_to_nonempty[k_cur] < c_idx
                                or first_unfilled_wrap_col[k_cur] < c_idx
                            ):
                                break
                            nxt_k = block_rows[k_cur][c_idx][2]
                            if not nxt_k:
                                break
                            prev_cell_k = block_rows[k_cur - 1][c_idx]
                            prev_pad_k = (
                                prev_cell_k[5]
                                if col_is_right_just[c_idx]
                                else prev_cell_k[3]
                            )
                            if not (
                                prev_cell_k[2].endswith("-")
                                or (
                                    prev_cell_k[4] > 0
                                    and prev_pad_k <= col_base_pads[c_idx]
                                )
                            ):
                                break
                            joined_k = joined_k + nxt_k
                            jn = joined_k.rstrip(":").strip().lower()
                            if jn in _RICH_PAIRED_SECRET_HEADERS:
                                key_end_r = k_cur
                                k_norm = jn
                                break
                            if not any(
                                h.startswith(jn) for h in _RICH_PAIRED_SECRET_HEADERS
                            ):
                                break
                            k_cur += 1
                    if key_end_r == -1:
                        r_i += 1
                        continue
                    # If the key cell ends with `:` or the next line in its own column starts
                    # with `:` (e.g. `X-Goog-Colab-Token:\ntok_...`, `Authorization:\nBearer\n...`,
                    # or `X-Colab-Runtime-Proxy-Token\n: rp_...`), treat it as a self-contained
                    # wrapped value in column `c_idx` (even when peer columns also wrapped), unless
                    # the next line in `c_idx` is itself another header/key label.
                    key_cell_txt = block_rows[key_end_r][c_idx][2]
                    next_same_col_txt = (
                        block_rows[key_end_r + 1][c_idx][2]
                        if key_end_r + 1 < n_rows
                        else ""
                    )
                    next_same_col_s = next_same_col_txt.strip()
                    next_same_col_norm = next_same_col_s.rstrip(":").strip().lower()
                    next_same_col_is_hdr_label = bool(
                        next_same_col_s.endswith(":")
                        or next_same_col_s.lower() in _RICH_HTTP2_PSEUDO_HEADERS
                        or next_same_col_norm in _RICH_PAIRED_SECRET_HEADERS
                        or next_same_col_norm in _RICH_SINGLE_WORD_HTTP_HEADERS
                        or _RICH_HTTP_HEADER_LABEL_RE.match(next_same_col_s) is not None
                        or (
                            next_same_col_s.endswith("-")
                            and len(next_same_col_norm) >= 2
                            and any(
                                h.startswith(next_same_col_norm)
                                for h in _RICH_PAIRED_SECRET_HEADERS
                            )
                        )
                    )
                    is_self_cont_row = False
                    if key_end_r + 1 < n_rows and next_same_col_txt:
                        if (
                            not key_cell_txt.endswith(":")
                            and next_same_col_txt.lstrip().startswith(":")
                            and next_same_col_s.lower()
                            not in _RICH_HTTP2_PSEUDO_HEADERS
                        ):
                            is_self_cont_row = True
                        elif (
                            key_cell_txt.endswith(":")
                            and not next_same_col_is_hdr_label
                        ):
                            next_adj_txt = block_rows[key_end_r + 1][c_idx + 1][2]
                            next_adj_nonempty = bool(next_adj_txt)
                            adj_cur_txt = block_rows[key_end_r][c_idx + 1][2]
                            adj_is_auth_val = bool(
                                k_norm in ("authorization", "proxy-authorization")
                                and _RICH_PAIRED_AUTH_SCHEME_RE.match(adj_cur_txt)
                                is not None
                            )
                            adj_is_multiword = (
                                (" " in adj_cur_txt or "\t" in adj_cur_txt)
                                and not adj_is_auth_val
                            )
                            adj_joined = adj_cur_txt + next_adj_txt
                            adj_space_joined = (
                                f"{adj_cur_txt} {next_adj_txt}"
                                if next_adj_txt
                                else ""
                            )
                            adj_url_joined = adj_joined
                            if key_end_r > r_i:
                                adj_url_joined = "".join(
                                    block_rows[rv][c_idx + 1][2]
                                    for rv in range(r_i, key_end_r + 2)
                                    if block_rows[rv][c_idx + 1][2]
                                )
                            adj_first_txt = block_rows[r_i][c_idx + 1][2]
                            if (
                                next_adj_txt
                                and adj_first_txt[:4].lower() == "http"
                                and key_end_r + 2 < n_rows
                                and block_rows[key_end_r + 2][c_idx + 1][2]
                            ):
                                adj_url_joined = (
                                    adj_url_joined
                                    + block_rows[key_end_r + 2][c_idx + 1][2]
                                )

                            def _matches_non_secret_cell(cand: str) -> bool:
                                return bool(
                                    (
                                        _PURE_NUMERIC_SCALAR_CELL_RE.match(cand)
                                        is not None
                                        and not cand.isdigit()
                                    )
                                    or _NUMERIC_METRIC_LINE_RE.match(cand) is not None
                                    or _COLON_METRIC_RE.match(cand) is not None
                                    or _RICH_COLON_METRIC_SPACED_RE.match(cand)
                                    is not None
                                    or _RICH_BENIGN_COLON_KV_RE.match(cand) is not None
                                    or _RICH_PLAIN_STATUS_CELL_RE.match(cand)
                                    is not None
                                    or _is_non_auth_scalar_metric_kv(
                                        cand, allow_param=False
                                    )
                                    or _is_non_auth_benign_log_kv(
                                        cand, allow_param=False
                                    )
                                    or _is_non_secret_http_url_cell(cand)
                                )

                            adj_is_non_secret_metric = bool(
                                adj_cur_txt
                                and not adj_is_auth_val
                                and (
                                    _matches_non_secret_cell(adj_cur_txt)
                                    or (
                                        next_adj_txt
                                        and (
                                            _matches_non_secret_cell(adj_joined)
                                            or _matches_non_secret_cell(
                                                adj_space_joined
                                            )
                                            or _is_non_secret_http_url_cell(
                                                adj_url_joined
                                            )
                                        )
                                    )
                                )
                            )
                            key_cell = block_rows[key_end_r][c_idx]
                            key_pad = (
                                key_cell[5]
                                if col_is_right_just[c_idx]
                                else key_cell[3]
                            )
                            key_bp = col_base_pads[c_idx]
                            fw_end_k = 0
                            while fw_end_k < len(next_same_col_s) and next_same_col_s[
                                fw_end_k
                            ] not in (" ", "\t"):
                                fw_end_k += 1
                            key_fits_next_word = bool(
                                key_pad > key_bp
                                and 1
                                + _rich_display_width(
                                    next_same_col_s[:fw_end_k],
                                    escape_level=escape_level,
                                    unescape_json=True,
                                )
                                <= key_pad - key_bp
                            )
                            nxt_single_tok = (
                                " " not in next_same_col_s
                                and "\t" not in next_same_col_s
                            )
                            nxt_has_upper = any(ch.isupper() for ch in next_same_col_s)
                            nxt_has_lower = any(ch.islower() for ch in next_same_col_s)
                            nxt_digit_cnt = sum(
                                1 for ch in next_same_col_s if ch.isdigit()
                            )
                            next_same_col_is_titlecase_label = bool(
                                _RICH_TITLECASE_LABEL_RE.match(next_same_col_s)
                                is not None
                                or next_same_col_norm in _RICH_COMMON_FIELD_LABELS
                                or _RICH_LOWER_SNAKE_LABEL_RE.match(next_same_col_s)
                                is not None
                            )
                            adj_looks_like_secret = _rich_cell_looks_like_secret_token(
                                adj_cur_txt
                            )
                            looks_like_cont_val = bool(
                                "[REDACTED]" in next_same_col_s
                                or (
                                    k_norm in ("authorization", "proxy-authorization")
                                    and not adj_is_auth_val
                                    and _RICH_PAIRED_AUTH_SCHEME_RE.match(
                                        next_same_col_s
                                    )
                                    is not None
                                )
                                or (
                                    adj_is_multiword
                                    and not adj_looks_like_secret
                                    and nxt_single_tok
                                    and len(next_same_col_s) >= 8
                                    and not next_same_col_is_titlecase_label
                                )
                                or (
                                    not adj_is_auth_val
                                    and nxt_single_tok
                                    and len(next_same_col_s) >= 10
                                    and (
                                        (
                                            nxt_has_upper
                                            and nxt_has_lower
                                            and nxt_digit_cnt >= 1
                                        )
                                        or (
                                            nxt_digit_cnt >= 3
                                            and (nxt_has_lower or nxt_has_upper)
                                            and "-" not in next_same_col_s
                                        )
                                        or any(
                                            ch in next_same_col_s
                                            for ch in ("+", "/", "=", "\u2026")
                                        )
                                        or (
                                            "." in next_same_col_s
                                            and _RICH_VERSION_LABEL_RE.match(
                                                next_same_col_s
                                            )
                                            is None
                                        )
                                        or (
                                            "_" in next_same_col_s
                                            and nxt_digit_cnt >= 2
                                        )
                                    )
                                )
                            )
                            adj_cell = block_rows[key_end_r][c_idx + 1]
                            adj_pad = (
                                adj_cell[5]
                                if col_is_right_just[c_idx + 1]
                                else adj_cell[3]
                            )
                            adj_bp = col_base_pads[c_idx + 1]
                            fw_end_a = 0
                            while fw_end_a < len(next_adj_txt) and next_adj_txt[
                                fw_end_a
                            ] not in (" ", "\t"):
                                fw_end_a += 1
                            adj_fits_next_word = bool(
                                next_adj_txt
                                and adj_pad > adj_bp
                                and 1
                                + _rich_display_width(
                                    next_adj_txt[:fw_end_a],
                                    escape_level=escape_level,
                                    unescape_json=True,
                                )
                                <= adj_pad - adj_bp
                            )
                            adj_is_prose_wrap = bool(
                                adj_cur_txt
                                and next_adj_txt
                                and _RICH_PROSE_CELL_RE.match(adj_cur_txt) is not None
                                and _RICH_PROSE_CELL_RE.match(next_adj_txt) is not None
                            )
                            prev_cols_empty = c_idx > 0 and not any(
                                block_rows[key_end_r + 1][p][2]
                                for p in range(c_idx)
                            )
                            prev_cols_wrapped = bool(
                                c_idx > 0
                                and not prev_cols_empty
                                and first_empty_to_nonempty[key_end_r + 1] >= c_idx
                                and first_unfilled_wrap_col[key_end_r + 1] >= c_idx
                            )
                            is_self_cont_row = (
                                not next_adj_nonempty
                                or looks_like_cont_val
                                or (adj_is_non_secret_metric and not key_fits_next_word)
                                or (
                                    prev_cols_empty
                                    and not adj_is_auth_val
                                    and not adj_looks_like_secret
                                    and not key_fits_next_word
                                    and not next_same_col_is_titlecase_label
                                    and adj_is_prose_wrap
                                )
                                or (
                                    prev_cols_wrapped
                                    and not adj_is_auth_val
                                    and not adj_looks_like_secret
                                    and not key_fits_next_word
                                    and not adj_fits_next_word
                                    and not next_same_col_is_titlecase_label
                                    and adj_is_prose_wrap
                                )
                            )
                    if is_self_cont_row:
                        r_i = key_end_r + 1
                        continue
                    is_auth_pair_hdr = k_norm in ("authorization", "proxy-authorization")
                    first_pair_val = next(
                        (
                            block_rows[rv][c_idx + 1][2]
                            for rv in range(r_i, key_end_r + 1)
                            if block_rows[rv][c_idx + 1][2]
                        ),
                        "",
                    )
                    m_first_sc = (
                        _RICH_PAIRED_AUTH_SCHEME_RE.match(first_pair_val)
                        if is_auth_pair_hdr
                        else None
                    )
                    is_auth_param_pair = bool(
                        is_auth_pair_hdr
                        and (
                            m_first_sc is None
                            or m_first_sc.group(1).lower()
                            not in _RICH_TOKEN68_AUTH_SCHEMES
                        )
                    )
                    val_end_r = key_end_r
                    in_quoted_pair_val = False
                    pair_quote_delim = ""
                    pair_quote_trailing_bs = 0
                    if first_pair_val:
                        fp_after_sc = (
                            first_pair_val[m_first_sc.end() :].lstrip()
                            if m_first_sc is not None
                            else first_pair_val
                        )
                        fp_delim = _rich_leading_pair_quote_delim(fp_after_sc)
                        if fp_delim and not _rich_has_closing_pair_quote(
                            fp_after_sc[len(fp_delim) :], fp_delim
                        ):
                            in_quoted_pair_val = True
                            pair_quote_delim = fp_delim
                            pair_quote_trailing_bs = _rich_trailing_backslashes(
                                fp_after_sc[len(fp_delim) :]
                            )
                    r_nxt = key_end_r + 1
                    while r_nxt < n_rows:
                        if block_rows[r_nxt][c_idx][2]:
                            break
                        nxt_val_txt = block_rows[r_nxt][c_idx + 1][2]
                        if not nxt_val_txt:
                            # Rich `overflow="fold"` emits an empty cell line for a space
                            # immediately after a word that filled the exact column width.
                            if (
                                is_auth_pair_hdr
                                and r_nxt + 1 < n_rows
                                and not block_rows[r_nxt + 1][c_idx][2]
                                and block_rows[r_nxt + 1][c_idx + 1][2]
                            ):
                                sp_prev_cell = block_rows[val_end_r][c_idx + 1]
                                sp_prev_pad = (
                                    sp_prev_cell[5]
                                    if col_is_right_just[c_idx + 1]
                                    else sp_prev_cell[3]
                                )
                                sp_val_bp = col_base_pads[c_idx + 1]
                                sp_other_ok = (
                                    not any(block_rows[r_nxt][p][2] for p in range(c_idx))
                                    or (
                                        first_empty_to_nonempty[r_nxt] >= c_idx
                                        and first_unfilled_wrap_col[r_nxt] >= c_idx
                                    )
                                ) and (
                                    not any(
                                        block_rows[r_nxt + 1][p][2] for p in range(c_idx)
                                    )
                                    or (
                                        first_empty_to_nonempty[r_nxt + 1] >= c_idx
                                        and first_unfilled_wrap_col[r_nxt + 1] >= c_idx
                                    )
                                )
                                if sp_prev_cell[2] and sp_prev_pad <= sp_val_bp and sp_other_ok:
                                    acc_val = "".join(
                                        block_rows[rv][c_idx + 1][2]
                                        for rv in range(r_i, val_end_r + 1)
                                        if block_rows[rv][c_idx + 1][2]
                                    )
                                    m_acc_sc = _RICH_PAIRED_AUTH_SCHEME_RE.match(acc_val)
                                    acc_is_scheme_only = bool(
                                        m_acc_sc is not None
                                        and not acc_val[m_acc_sc.end() :].strip()
                                    )
                                    acc_unclosed_dquote = (
                                        (
                                            acc_val.count('"')
                                            - acc_val.count('\\"')
                                        )
                                        % 2
                                        == 1
                                        if escape_level == 0
                                        else (
                                            (
                                                acc_val.count('\\"')
                                                - acc_val.count('\\\\\\"')
                                            )
                                            % 2
                                            == 1
                                            if escape_level == 1
                                            else (
                                                acc_val.count('\\\\\\"')
                                                - acc_val.count('\\\\\\\\\\\\\\"')
                                            )
                                            % 2
                                            == 1
                                        )
                                    )
                                    sp_can_continue = bool(
                                        acc_is_scheme_only
                                        or (
                                            is_auth_param_pair
                                            and (
                                                sp_prev_cell[2].endswith(",")
                                                or acc_unclosed_dquote
                                            )
                                        )
                                    )
                                    if sp_can_continue:
                                        sp_nxt_txt = block_rows[r_nxt + 1][c_idx + 1][2]
                                        sp_la = [sp_prev_cell[2], sp_nxt_txt]
                                        sp_has_other = any(
                                            block_rows[r_nxt + 1][p][2]
                                            for p in range(c_idx)
                                        )
                                        if not _is_rich_header_continuation_stop(
                                            sp_la,
                                            1,
                                            is_first_value_line=acc_is_scheme_only,
                                            allow_param=is_auth_param_pair,
                                            allow_leading_quote=is_auth_param_pair
                                            or acc_is_scheme_only
                                            or in_quoted_pair_val,
                                            mid_token_wrap=False,
                                            nonempty_other_col=[
                                                True,
                                                sp_has_other and not acc_is_scheme_only,
                                            ],
                                        ):
                                            if acc_is_scheme_only:
                                                sp_delim = _rich_leading_pair_quote_delim(
                                                    sp_nxt_txt
                                                )
                                                if sp_delim:
                                                    if not _rich_has_closing_pair_quote(
                                                        sp_nxt_txt[len(sp_delim) :],
                                                        sp_delim,
                                                    ):
                                                        in_quoted_pair_val = True
                                                        pair_quote_delim = sp_delim
                                                        pair_quote_trailing_bs = (
                                                            _rich_trailing_backslashes(
                                                                sp_nxt_txt[
                                                                    len(sp_delim) :
                                                                ]
                                                            )
                                                        )
                                                    else:
                                                        in_quoted_pair_val = False
                                                        pair_quote_delim = ""
                                                        pair_quote_trailing_bs = 0
                                            elif in_quoted_pair_val:
                                                if _rich_has_closing_pair_quote(
                                                    sp_nxt_txt,
                                                    pair_quote_delim,
                                                    leading_bs=pair_quote_trailing_bs,
                                                ):
                                                    in_quoted_pair_val = False
                                                    pair_quote_delim = ""
                                                    pair_quote_trailing_bs = 0
                                                else:
                                                    pair_quote_trailing_bs = (
                                                        _rich_trailing_backslashes(
                                                            sp_nxt_txt,
                                                            prev_bs=pair_quote_trailing_bs,
                                                        )
                                                    )
                                            val_end_r = r_nxt + 1
                                            r_nxt += 2
                                            continue
                            break
                        if any(block_rows[r_nxt][p][2] for p in range(c_idx)):
                            if (
                                first_empty_to_nonempty[r_nxt] < c_idx
                                or first_unfilled_wrap_col[r_nxt] < c_idx
                            ):
                                break
                            prev_v_cell = block_rows[r_nxt - 1][c_idx + 1]
                            if not prev_v_cell[2]:
                                break
                            prev_v_pad = (
                                prev_v_cell[5]
                                if col_is_right_just[c_idx + 1]
                                else prev_v_cell[3]
                            )
                            val_bp = col_base_pads[c_idx + 1]
                            m_sc = (
                                _RICH_PAIRED_AUTH_SCHEME_RE.match(prev_v_cell[2])
                                if is_auth_pair_hdr
                                else None
                            )
                            prev_v_is_scheme_only = bool(
                                m_sc is not None
                                and not prev_v_cell[2][m_sc.end() :].strip()
                            )
                            val_space_wrapped = False
                            if prev_v_pad > val_bp and (
                                is_auth_pair_hdr or " " in prev_v_cell[2]
                            ):
                                v_fw_end = 0
                                while v_fw_end < len(nxt_val_txt) and nxt_val_txt[
                                    v_fw_end
                                ] not in (" ", "\t"):
                                    v_fw_end += 1
                                val_space_wrapped = (
                                    1
                                    + _rich_display_width(
                                        nxt_val_txt[:v_fw_end],
                                        escape_level=escape_level,
                                        unescape_json=True,
                                    )
                                    > prev_v_pad - val_bp
                                )
                            if (
                                prev_v_pad > val_bp
                                and not prev_v_is_scheme_only
                                and not val_space_wrapped
                                and not prev_v_cell[2].endswith(
                                    ("-", "/", "=", "_", ".", ",", ":")
                                )
                            ):
                                break
                            prev_v_ends_punct = prev_v_cell[2].endswith(
                                ("-", "_", "/", "=", ".", ",")
                            )
                            prev_v_mid_cont = bool(
                                prev_v_pad <= val_bp or prev_v_ends_punct
                            )
                            lookahead_lines: list[str] = [prev_v_cell[2]]
                            lookahead_other: list[bool] = [True]
                            for j_la in range(r_nxt, min(n_rows, r_nxt + 4)):
                                if j_la > r_nxt and (
                                    block_rows[j_la][c_idx][2]
                                    or not block_rows[j_la][c_idx + 1][2]
                                ):
                                    break
                                j_val_txt = block_rows[j_la][c_idx + 1][2]
                                lookahead_lines.append(j_val_txt)
                                j_prev_cell_la = (
                                    prev_v_cell
                                    if j_la == r_nxt
                                    else block_rows[j_la - 1][c_idx + 1]
                                )
                                j_prev_pad = (
                                    prev_v_pad
                                    if j_la == r_nxt
                                    else (
                                        j_prev_cell_la[5]
                                        if col_is_right_just[c_idx + 1]
                                        else j_prev_cell_la[3]
                                    )
                                )
                                j_prev_other_wrapped = bool(
                                    j_la == r_nxt
                                    or (
                                        first_empty_to_nonempty[j_la] >= c_idx
                                        and first_unfilled_wrap_col[j_la] >= c_idx
                                    )
                                )
                                j_other_is_new_row_start = False
                                for p in range(c_idx):
                                    p_cur_o = block_rows[j_la][p][2]
                                    if not p_cur_o:
                                        continue
                                    p_prev_o = block_rows[j_la - 1][p][2]
                                    if not p_prev_o or p_prev_o.endswith(
                                        ("_", "-", "/", ".")
                                    ):
                                        continue
                                    if _RICH_CORE_ROW_STAGE_START_RE.match(p_cur_o):
                                        j_other_is_new_row_start = True
                                        break
                                    p_prev_o_pad = (
                                        block_rows[j_la - 1][p][5]
                                        if col_is_right_just[p]
                                        else block_rows[j_la - 1][p][3]
                                    )
                                    p_fill_pad = (
                                        col_base_pads[p]
                                        if is_borderless_block
                                        else min(col_base_pads[p], col_min_lead[p])
                                    )
                                    if (
                                        p_prev_o_pad <= p_fill_pad
                                        and _RICH_EXT_ROW_STAGE_START_RE.match(p_cur_o)
                                        is not None
                                    ):
                                        j_other_is_new_row_start = True
                                        break
                                j_cur_val_cell = block_rows[j_la][c_idx + 1]
                                j_cur_val_pad = (
                                    j_cur_val_cell[5]
                                    if col_is_right_just[c_idx + 1]
                                    else j_cur_val_cell[3]
                                )
                                j_next_val_continues = False
                                if (
                                    j_la + 1 < n_rows
                                    and not block_rows[j_la + 1][c_idx][2]
                                    and block_rows[j_la + 1][c_idx + 1][2]
                                    and (
                                        not any(
                                            block_rows[j_la + 1][p][2]
                                            for p in range(c_idx)
                                        )
                                        or (
                                            first_empty_to_nonempty[j_la + 1] >= c_idx
                                            and first_unfilled_wrap_col[j_la + 1]
                                            >= c_idx
                                        )
                                    )
                                ):
                                    jn_txt = block_rows[j_la + 1][c_idx + 1][2]
                                    if j_cur_val_pad <= val_bp:
                                        j_next_val_continues = True
                                    else:
                                        jn_fw = 0
                                        while jn_fw < len(jn_txt) and jn_txt[
                                            jn_fw
                                        ] not in (" ", "\t"):
                                            jn_fw += 1
                                        jn_does_not_fit = (
                                            1
                                            + _rich_display_width(
                                                jn_txt[:jn_fw],
                                                escape_level=escape_level,
                                                unescape_json=True,
                                            )
                                            > j_cur_val_pad - val_bp
                                        )
                                        if jn_does_not_fit and not (
                                            _PURE_NUMERIC_SCALAR_CELL_RE.match(jn_txt)
                                            is not None
                                            or _RICH_PLAIN_STATUS_CELL_RE.match(jn_txt)
                                            is not None
                                            or _is_non_auth_scalar_metric_kv(
                                                jn_txt, allow_param=is_auth_param_pair
                                            )
                                            or _is_non_auth_benign_log_kv(
                                                jn_txt, allow_param=is_auth_param_pair
                                            )
                                        ):
                                            j_next_val_continues = True
                                j_cur_other_continues = bool(
                                    not j_other_is_new_row_start
                                    and j_la + 1 < n_rows
                                    and not block_rows[j_la + 1][c_idx][2]
                                    and (
                                        j_cur_val_pad <= val_bp
                                        or not block_rows[j_la + 1][c_idx + 1][2]
                                        or j_next_val_continues
                                    )
                                    and first_empty_to_nonempty[j_la + 1] >= c_idx
                                    and any(
                                        block_rows[j_la][p][2]
                                        and block_rows[j_la + 1][p][2]
                                        and (
                                            (
                                                block_rows[j_la][p][5]
                                                if col_is_right_just[p]
                                                else block_rows[j_la][p][3]
                                            )
                                            <= col_base_pads[p]
                                            or first_unfilled_wrap_col[j_la + 1]
                                            >= c_idx
                                        )
                                        for p in range(c_idx)
                                    )
                                )
                                j_has_cont_proof = bool(
                                    j_cur_other_continues
                                    or j_next_val_continues
                                    or j_la > key_end_r + 1
                                )
                                j_val_is_digit_tail = False
                                if (
                                    j_val_txt
                                    and "%" not in j_val_txt
                                    and not j_val_txt.startswith("0.")
                                    and not (
                                        not is_auth_param_pair
                                        and j_prev_cell_la[2].endswith("=")
                                    )
                                ):
                                    if j_val_txt.isdigit():
                                        j_val_is_digit_tail = bool(
                                            j_has_cont_proof
                                            or (
                                                len(j_val_txt) >= 6
                                                and bool(j_prev_cell_la[2])
                                                and (
                                                    j_prev_cell_la[2][-1].isdigit()
                                                    or j_prev_cell_la[2].endswith(
                                                        ("_", "-", ".")
                                                    )
                                                )
                                            )
                                        )
                                    elif (
                                        j_val_txt.startswith(".")
                                        and j_val_txt[1:].isdigit()
                                    ):
                                        j_val_is_digit_tail = bool(
                                            bool(j_prev_cell_la[2])
                                            and j_prev_cell_la[2][-1].isdigit()
                                            and (
                                                j_has_cont_proof
                                                or len(j_val_txt) >= 7
                                            )
                                        )
                                    elif "." in j_val_txt:
                                        dot_parts = j_val_txt.split(".", 1)
                                        if (
                                            dot_parts[0].isdigit()
                                            and dot_parts[1].isdigit()
                                            and (
                                                j_has_cont_proof
                                                or (
                                                    bool(j_prev_cell_la[2])
                                                    and j_prev_cell_la[2][-1].isdigit()
                                                    and len(dot_parts[1]) >= 5
                                                )
                                            )
                                        ):
                                            j_val_is_digit_tail = True
                                j_suppress_other = bool(
                                    j_prev_pad <= val_bp
                                    and j_prev_other_wrapped
                                    and not j_other_is_new_row_start
                                    and (
                                        j_val_is_digit_tail
                                        or (
                                            j_cur_other_continues
                                            and _RICH_PLAIN_STATUS_CELL_RE.match(
                                                j_val_txt
                                            )
                                            is not None
                                            and (
                                                j_la > key_end_r + 1
                                                or (
                                                    bool(j_prev_cell_la[2])
                                                    and j_prev_cell_la[2][-1].isalpha()
                                                )
                                                or any(
                                                    "_" in block_rows[j_la - 1][p][2]
                                                    or "-" in block_rows[j_la - 1][p][2]
                                                    for p in range(c_idx)
                                                    if block_rows[j_la][p][2]
                                                )
                                            )
                                        )
                                    )
                                )
                                if j_la == r_nxt:
                                    lookahead_other.append(not j_suppress_other)
                                else:
                                    j_has_other = any(
                                        block_rows[j_la][p][2] for p in range(c_idx)
                                    )
                                    lookahead_other.append(
                                        j_has_other and not j_suppress_other
                                    )
                            if _is_rich_header_continuation_stop(
                                lookahead_lines,
                                1,
                                is_first_value_line=prev_v_is_scheme_only,
                                allow_param=is_auth_param_pair,
                                allow_leading_quote=is_auth_param_pair
                                or prev_v_is_scheme_only
                                or in_quoted_pair_val,
                                mid_token_wrap=prev_v_mid_cont,
                                nonempty_other_col=lookahead_other,
                            ):
                                break
                            if prev_v_is_scheme_only:
                                nxt_delim = _rich_leading_pair_quote_delim(nxt_val_txt)
                                if nxt_delim:
                                    if not _rich_has_closing_pair_quote(
                                        nxt_val_txt[len(nxt_delim) :], nxt_delim
                                    ):
                                        in_quoted_pair_val = True
                                        pair_quote_delim = nxt_delim
                                        pair_quote_trailing_bs = (
                                            _rich_trailing_backslashes(
                                                nxt_val_txt[len(nxt_delim) :]
                                            )
                                        )
                                    else:
                                        in_quoted_pair_val = False
                                        pair_quote_delim = ""
                                        pair_quote_trailing_bs = 0
                            elif in_quoted_pair_val:
                                if _rich_has_closing_pair_quote(
                                    nxt_val_txt,
                                    pair_quote_delim,
                                    leading_bs=pair_quote_trailing_bs,
                                ):
                                    in_quoted_pair_val = False
                                    pair_quote_delim = ""
                                    pair_quote_trailing_bs = 0
                                else:
                                    pair_quote_trailing_bs = _rich_trailing_backslashes(
                                        nxt_val_txt, prev_bs=pair_quote_trailing_bs
                                    )
                        else:
                            prev_v_txt_e = block_rows[r_nxt - 1][c_idx + 1][2]
                            m_sc_e = (
                                _RICH_PAIRED_AUTH_SCHEME_RE.match(prev_v_txt_e)
                                if is_auth_pair_hdr
                                else None
                            )
                            prev_v_e_scheme_only = bool(
                                m_sc_e is not None
                                and not prev_v_txt_e[m_sc_e.end() :].strip()
                            )
                            if prev_v_e_scheme_only:
                                nxt_delim = _rich_leading_pair_quote_delim(nxt_val_txt)
                                if nxt_delim:
                                    if not _rich_has_closing_pair_quote(
                                        nxt_val_txt[len(nxt_delim) :], nxt_delim
                                    ):
                                        in_quoted_pair_val = True
                                        pair_quote_delim = nxt_delim
                                        pair_quote_trailing_bs = (
                                            _rich_trailing_backslashes(
                                                nxt_val_txt[len(nxt_delim) :]
                                            )
                                        )
                                    else:
                                        in_quoted_pair_val = False
                                        pair_quote_delim = ""
                                        pair_quote_trailing_bs = 0
                            elif in_quoted_pair_val:
                                if _rich_has_closing_pair_quote(
                                    nxt_val_txt,
                                    pair_quote_delim,
                                    leading_bs=pair_quote_trailing_bs,
                                ):
                                    in_quoted_pair_val = False
                                    pair_quote_delim = ""
                                    pair_quote_trailing_bs = 0
                                else:
                                    pair_quote_trailing_bs = _rich_trailing_backslashes(
                                        nxt_val_txt, prev_bs=pair_quote_trailing_bs
                                    )
                        val_end_r = r_nxt
                        r_nxt += 1
                    paired_key_end_rows.add((key_end_r, c_idx))
                    paired_redactions.append((r_i, val_end_r, k_norm, c_idx, key_end_r))
                    r_i = val_end_r + 1
        col_self_hdr_rows: set[tuple[int, int]] = set()
        for col_idx in range(block_cols):
            c_base_pad = col_base_pads[col_idx]
            c_right_just = col_is_right_just[col_idx]
            run: list[tuple[int, int, str]] = []
            run_row_indices: list[int] = []
            run_other_nonempty: list[bool] = []
            run_trail_ws: list[int] = []
            run_raw_widths: list[int] = []

            def _flush_col_run(
                _col_idx: int = col_idx,
                _base_pad: int = c_base_pad,
            ) -> None:
                nonlocal run, run_row_indices, run_other_nonempty, run_trail_ws, run_raw_widths
                if not run:
                    return
                hdr_hits: list[int] = []
                _redact_rich_column_run(
                    run,
                    escape_level=escape_level,
                    edits=edits,
                    nonempty_other_col=run_other_nonempty,
                    cell_trail_ws=run_trail_ws,
                    cell_raw_widths=run_raw_widths,
                    base_pad=_base_pad,
                    is_borderless=is_borderless_block,
                    matched_hdr_indices=hdr_hits,
                )
                for hi in hdr_hits:
                    if 0 <= hi < len(run_row_indices):
                        col_self_hdr_rows.add((run_row_indices[hi], _col_idx))
                run = []
                run_row_indices = []
                run_other_nonempty = []
                run_trail_ws = []
                run_raw_widths = []

            for r_idx, r_cells in enumerate(block_rows):
                cs, ce, c_txt, c_trail, c_rw, c_lead = r_cells[col_idx]
                c_pad = c_lead if c_right_just else c_trail
                if not c_txt:
                    _flush_col_run()
                    continue
                has_other_nonempty = row_nonempty_count[r_idx] > 1
                if run and col_idx > 0 and r_idx > 0:
                    prev_cell = block_rows[r_idx - 1][col_idx]
                    prev_c_pad = prev_cell[5] if c_right_just else prev_cell[3]
                    prev_c_rw = prev_cell[4]
                    prev_filled_to_border = prev_c_rw > 0 and prev_c_pad <= c_base_pad
                    prev_ends_open_secret_hdr = False
                    if not prev_filled_to_border:
                        tail_parts: list[str] = []
                        tail_start_i = max(0, len(run) - 3)
                        for ti in range(tail_start_i, len(run)):
                            if ti > tail_start_i:
                                prev_mid = (
                                    run_raw_widths[ti - 1] > 0
                                    and run_trail_ws[ti - 1] <= c_base_pad
                                    and not run[ti - 1][2].endswith((":", "="))
                                )
                                tail_parts.append("" if prev_mid else " ")
                            tail_parts.append(run[ti][2])
                        run_tail_joined = "".join(tail_parts)
                        prev_ends_open_secret_hdr = bool(
                            run_tail_joined
                            and _RICH_OPEN_SECRET_HDR_EOL_RE.search(run_tail_joined)
                        )
                    starts_new_logical_row = False
                    if not prev_filled_to_border and not prev_ends_open_secret_hdr:
                        if first_empty_to_nonempty[r_idx] < col_idx or (
                            prev_c_pad > c_base_pad
                            and first_unfilled_wrap_col[r_idx] < col_idx
                        ):
                            starts_new_logical_row = True
                    if starts_new_logical_row:
                        _flush_col_run()
                run.append((cs, ce, c_txt))
                run_row_indices.append(r_idx)
                run_other_nonempty.append(has_other_nonempty)
                run_trail_ws.append(c_pad)
                run_raw_widths.append(c_rw)
                if (r_idx, col_idx) in paired_key_end_rows:
                    _flush_col_run()
            _flush_col_run()
        for r_i, val_end_r, k_norm, c_idx, _key_end_r in paired_redactions:
            if (r_i, c_idx) in col_self_hdr_rows:
                continue
            val_cells = [
                block_rows[rv][c_idx + 1]
                for rv in range(r_i, val_end_r + 1)
                if block_rows[rv][c_idx + 1][2]
            ]
            if val_cells:
                first_vs, first_ve, first_vtxt = (
                    val_cells[0][0],
                    val_cells[0][1],
                    val_cells[0][2],
                )
                is_auth_pair = k_norm in ("authorization", "proxy-authorization")
                scheme_prefix = ""
                if is_auth_pair:
                    m_vp = _RICH_PAIRED_AUTH_SCHEME_RE.match(first_vtxt)
                    if m_vp is not None:
                        scheme_prefix = m_vp.group(1)
                if scheme_prefix:
                    rest_first = first_vtxt[len(scheme_prefix) :].lstrip()
                    if rest_first != "[REDACTED]" or len(val_cells) > 1:
                        edits.append(
                            (first_vs, first_ve, f"{scheme_prefix} [REDACTED]")
                        )
                        for vc in val_cells[1:]:
                            edits.append((vc[0], vc[1], ""))
                elif first_vtxt != "[REDACTED]" or len(val_cells) > 1:
                    edits.append((first_vs, first_ve, "[REDACTED]"))
                    for vc in val_cells[1:]:
                        edits.append((vc[0], vc[1], ""))
        block_rows = []
        block_cols = 0
        block_family = -1
        block_is_gutter = True
        block_prev_is_top_border = False
        block_prev_is_heavy_top = False
        block_prev_is_minimal_rule = False

    def _rich_col_width_aligned(
        cur_cell: tuple[int, int, str, int, int, int],
        prev_cell: tuple[int, int, str, int, int, int],
        *,
        allow_shorter: bool = False,
    ) -> bool:
        if cur_cell[4] == prev_cell[4]:
            return True
        if allow_shorter and cur_cell[4] <= prev_cell[4]:
            return True
        return "[REDACTED]" in cur_cell[2] or "[REDACTED]" in prev_cell[2]

    if not borderless_only:
        for r_start, r_end in rows:
            row_slice = text[r_start:r_end]
            first_ch = _rich_line_first_char(row_slice)
            is_top_border = bool(first_ch) and first_ch in "┌╭┏╔+"
            is_heavy_top = first_ch == "┏"
            is_mid_rule = bool(first_ch) and first_ch in "├┡╠┠┣╞╟─━═+"
            is_heavy_head_rule = first_ch == "┡"
            is_minimal_rule = (
                bool(first_ch)
                and first_ch in "─━═╶╺┼┿╪"
                and _is_rich_minimal_rule_line(
                    text, r_start, r_end, escape_level=escape_level
                )
            )
            if not _has_rich_box_candidate(row_slice):
                _flush_block(
                    next_is_mid_rule=is_mid_rule,
                    next_is_heavy_head_rule=is_heavy_head_rule,
                )
                prev_line_was_top_border = is_top_border
                prev_line_was_heavy_top = is_heavy_top
                prev_line_was_minimal_rule = is_minimal_rule
                continue
            parsed = None
            if block_rows and block_family == 4:
                min_cont = _parse_rich_minimal_row_cells(
                    text, r_start, r_end, escape_level=escape_level, allow_blank=True
                )
                if (
                    min_cont is not None
                    and len(min_cont) == block_cols
                    and all(
                        _rich_col_width_aligned(min_cont[ci], block_rows[-1][ci])
                        for ci in range(block_cols - 1)
                    )
                ):
                    parsed = (4, min_cont)
            if parsed is None:
                parsed = _parse_rich_row_cells_any(
                    text, r_start, r_end, escape_level=escape_level
                )
            if parsed is None:
                _flush_block(
                    next_is_mid_rule=is_mid_rule,
                    next_is_heavy_head_rule=is_heavy_head_rule,
                )
                prev_line_was_top_border = is_top_border
                prev_line_was_heavy_top = is_heavy_top
                prev_line_was_minimal_rule = is_minimal_rule
                continue
            family, cells = parsed
            col0_txt = cells[0][2]
            col0_is_num = (
                family == 0
                and len(cells) == 2
                and cells[0][4] <= 12
                and _RICH_GUTTER_NUM_RE.match(col0_txt) is not None
            )
            col0_is_gutter_cell = (
                family == 0
                and len(cells) == 2
                and cells[0][4] <= 12
                and (not col0_txt or col0_is_num)
            )
            is_new_numbered_line = bool(block_rows and block_is_gutter and col0_is_num)
            # Unaligned ASCII `|` rows (Markdown tables) and `MINIMAL` inner-`│` rows must
            # maintain aligned column widths across rows to belong to one logical Rich block.
            is_unaligned_ascii = bool(
                block_rows
                and family in (3, 4)
                and block_family == family
                and len(cells) == block_cols
                and (
                    any(
                        not _rich_col_width_aligned(cells[ci], block_rows[-1][ci])
                        for ci in range(block_cols - 1)
                    )
                    or (
                        family == 3
                        and not _rich_col_width_aligned(
                            cells[-1], block_rows[-1][-1]
                        )
                    )
                )
            )
            if block_rows and (
                family != block_family
                or len(cells) != block_cols
                or is_new_numbered_line
                or is_unaligned_ascii
            ):
                _flush_block()
            if not block_rows:
                block_family = family
                block_cols = len(cells)
                block_is_gutter = col0_is_gutter_cell
                block_prev_is_top_border = prev_line_was_top_border
                block_prev_is_heavy_top = prev_line_was_heavy_top
                block_prev_is_minimal_rule = prev_line_was_minimal_rule
            elif not col0_is_gutter_cell:
                block_is_gutter = False
            prev_line_was_top_border = False
            prev_line_was_heavy_top = False
            prev_line_was_minimal_rule = False
            block_rows.append(cells)
        _flush_block()

    # Borderless Rich tables (`SIMPLE`, `SIMPLE_HEAD`, `SIMPLE_HEAVY`, `HORIZONTALS`):
    # triggered strictly by a standalone horizontal rule (`─`/`━`/`═`, len >= 8) followed by
    # display-width-aligned body rows separated by >= 2-column vertical whitespace gutters.
    def _count_borderless_cols(occ: list[bool], width: int) -> int:
        cols = 0
        off = 0
        while off < width and not occ[off]:
            off += 1
        while off < width:
            cols += 1
            while off < width and occ[off]:
                off += 1
            gap_start = off
            while off < width and not occ[off]:
                off += 1
            if off < width and (off - gap_start) < 2:
                cols -= 1
        return cols

    n_seq = len(rows)
    ri = 0
    while ri < n_seq:
        rs, re_ = rows[ri]
        if not _is_rich_hrule_line(text, rs, re_, escape_level=escape_level):
            ri += 1
            continue
        rule_w, rule_toks = _map_rich_line_display_cols(
            text, rs, re_, escape_level=escape_level
        )
        rule_lead = next(
            (c0 for c0, _c1, _ts, _te, is_ws in rule_toks if not is_ws), 0
        )
        header_mapped: list[tuple[int, int, int, list[tuple[int, int, int, int, bool]]]] = []
        if ri > 0:
            hs, he = rows[ri - 1]
            h_slice = text[hs:he].rstrip("\r")
            if (
                h_slice.strip()
                and not _is_rich_hrule_line(text, hs, he, escape_level=escape_level)
                and _parse_rich_row_cells_any(text, hs, he, escape_level=escape_level)
                is None
            ):
                h_w, h_toks = _map_rich_line_display_cols(
                    text, hs, he, escape_level=escape_level
                )
                h_first_col = next(
                    (c0 for c0, _c1, _ts, _te, is_ws in h_toks if not is_ws),
                    rule_lead,
                )
                if 0 < h_w <= rule_w + 2 and (
                    rule_lead == 0 or h_first_col >= rule_lead
                ):
                    header_mapped.append((hs, he, h_w, h_toks))
        occ_lim = rule_w + 2
        occ_so_far = [False] * occ_lim
        for _rs, _re, _rw, r_toks in header_mapped:
            for c0, c1, _ts, _te, is_ws in r_toks:
                if not is_ws:
                    lim = c1 if c1 < occ_lim else occ_lim
                    for c_idx in range(c0, lim):
                        occ_so_far[c_idx] = True
        header_cols = _count_borderless_cols(occ_so_far, rule_w)
        min_borderless_cols = header_cols if header_cols >= 2 else 2
        had_min_cols = header_cols >= min_borderless_cols
        body_end_i = ri + 1
        body_groups: list[
            list[tuple[int, int, int, list[tuple[int, int, int, int, bool]]]]
        ] = []
        cur_group: list[tuple[int, int, int, list[tuple[int, int, int, int, bool]]]] = []
        while body_end_i < n_seq:
            bs, be = rows[body_end_i]
            b_slice = text[bs:be].rstrip("\r")
            if (
                _is_rich_hrule_line(text, bs, be, escape_level=escape_level)
                or _parse_rich_row_cells_any(text, bs, be, escape_level=escape_level)
                is not None
            ):
                break
            if not b_slice.strip():
                # In Rich `SIMPLE`/`SIMPLE_HEAD`/`SIMPLE_HEAVY` with `show_lines=True`,
                # rows are separated by space-padded blank lines matching `rule_w` (or
                # empty lines when trailing whitespace was stripped by a logger).
                is_padded_blank = max(8, rule_w - 2) <= len(b_slice) <= rule_w + 2
                is_stripped_blank = len(b_slice) == 0
                if (
                    cur_group
                    and (is_padded_blank or is_stripped_blank)
                    and body_end_i + 1 < n_seq
                ):
                    ns, ne = rows[body_end_i + 1]
                    n_slice = text[ns:ne].rstrip("\r")
                    ref_toks = (
                        header_mapped[0][3] if header_mapped else cur_group[0][3]
                    )
                    ref_lead = next(
                        (c0 for c0, _c1, _ts, _te, is_ws in ref_toks if not is_ws),
                        rule_lead + 1,
                    )
                    req_lead = min(rule_lead + 1, ref_lead)
                    n_has_lead_ws = (
                        n_slice.startswith(" " * req_lead) if req_lead > 0 else True
                    )
                    if (
                        n_slice.strip()
                        and (
                            (
                                is_padded_blank
                                and (req_lead == 0 or n_slice[0] == " ")
                            )
                            or (is_stripped_blank and n_has_lead_ws)
                        )
                        and not _is_rich_hrule_line(
                            text, ns, ne, escape_level=escape_level
                        )
                        and _parse_rich_row_cells_any(
                            text, ns, ne, escape_level=escape_level
                        )
                        is None
                    ):
                        n_w, n_toks = _map_rich_line_display_cols(
                            text, ns, ne, escape_level=escape_level
                        )
                        if 0 < n_w <= rule_w + 2:
                            n_ok = True
                            if (
                                is_stripped_blank
                                or n_w < max(8, rule_w - 2)
                                or not n_slice.endswith(" ")
                            ):
                                if not n_has_lead_ws:
                                    n_ok = False
                                else:
                                    n_only_occ = [False] * max(occ_lim, n_w)
                                    for c0, c1, _ts, _te, is_ws in n_toks:
                                        if not is_ws:
                                            lim_n = (
                                                c1
                                                if c1 < len(n_only_occ)
                                                else len(n_only_occ)
                                            )
                                            for c_idx in range(c0, lim_n):
                                                n_only_occ[c_idx] = True
                                    n_ok = _count_borderless_cols(n_only_occ, n_w) >= 2
                            if n_ok:
                                probe_occ = list(occ_so_far)
                                for c0, c1, _ts, _te, is_ws in n_toks:
                                    if not is_ws:
                                        lim = c1 if c1 < occ_lim else occ_lim
                                        for c_idx in range(c0, lim):
                                            probe_occ[c_idx] = True
                                if (
                                    _count_borderless_cols(probe_occ, max(rule_w, n_w))
                                    >= min_borderless_cols
                                ):
                                    n_first_col = next(
                                        (
                                            c0
                                            for c0, _c1, _ts, _te, is_ws in n_toks
                                            if not is_ws
                                        ),
                                        ref_lead,
                                    )
                                    n_single_cont = False
                                    if is_padded_blank and n_first_col > ref_lead + 1:
                                        n_chk_occ = [False] * max(occ_lim, n_w)
                                        for c0, c1, _ts, _te, is_ws in n_toks:
                                            if not is_ws:
                                                lim_c = (
                                                    c1
                                                    if c1 < len(n_chk_occ)
                                                    else len(n_chk_occ)
                                                )
                                                for c_idx in range(c0, lim_c):
                                                    n_chk_occ[c_idx] = True
                                        n_single_cont = (
                                            _count_borderless_cols(n_chk_occ, n_w) == 1
                                        )
                                    if n_single_cont:
                                        cur_group.append((bs, be, len(b_slice), []))
                                    else:
                                        body_groups.append(cur_group)
                                        cur_group = []
                                    body_end_i += 1
                                    continue
                break
            b_w, b_toks = _map_rich_line_display_cols(
                text, bs, be, escape_level=escape_level
            )
            if b_w <= 0 or b_w > rule_w + 2:
                break
            b_first_col = next(
                (c0 for c0, _c1, _ts, _te, is_ws in b_toks if not is_ws), rule_lead
            )
            if (cur_group or body_groups) and rule_lead > 0 and b_first_col < rule_lead:
                break
            if (cur_group or body_groups) and had_min_cols:
                flipped: list[int] = []
                for c0, c1, _ts, _te, is_ws in b_toks:
                    if not is_ws:
                        lim = c1 if c1 < occ_lim else occ_lim
                        for c_idx in range(c0, lim):
                            if not occ_so_far[c_idx]:
                                occ_so_far[c_idx] = True
                                flipped.append(c_idx)
                if (
                    flipped
                    and _count_borderless_cols(occ_so_far, max(rule_w, b_w))
                    < min_borderless_cols
                ):
                    for c_idx in flipped:
                        occ_so_far[c_idx] = False
                    break
                cur_group.append((bs, be, b_w, b_toks))
                body_end_i += 1
                continue
            cur_group.append((bs, be, b_w, b_toks))
            for c0, c1, _ts, _te, is_ws in b_toks:
                if not is_ws:
                    lim = c1 if c1 < occ_lim else occ_lim
                    for c_idx in range(c0, lim):
                        occ_so_far[c_idx] = True
            had_min_cols = (
                _count_borderless_cols(occ_so_far, max(rule_w, b_w))
                >= min_borderless_cols
            )
            body_end_i += 1
        if cur_group:
            body_groups.append(cur_group)
        body_mapped = [row for grp in body_groups for row in grp]
        if len(body_mapped) >= 2 or (len(body_mapped) == 1 and header_mapped):
            sample_mapped = [*header_mapped, *body_mapped]
            table_w = max(rule_w, max(r[2] for r in sample_mapped))
            if table_w >= 8:
                occupied = [False] * table_w
                for _rs, _re, _rw, r_toks in sample_mapped:
                    for c0, c1, _ts, _te, is_ws in r_toks:
                        if not is_ws:
                            lim = c1 if c1 < table_w else table_w
                            for c_idx in range(c0, lim):
                                occupied[c_idx] = True
                # Identify columns separated by interior gaps of >= 2 display columns.
                col_spans: list[tuple[int, int]] = []
                off = 0
                while off < table_w and not occupied[off]:
                    off += 1
                while off < table_w:
                    c_start = off
                    while off < table_w:
                        if occupied[off]:
                            off += 1
                            continue
                        gap_start = off
                        while off < table_w and not occupied[off]:
                            off += 1
                        if off >= table_w or (off - gap_start) >= 2:
                            col_spans.append((c_start, gap_start))
                            break
                    else:
                        col_spans.append((c_start, table_w))
                if len(col_spans) >= 2:
                    padded_spans: list[tuple[int, int]] = []
                    borderless_gutters: list[int] = []
                    edge_pad = min(4, max(0, col_spans[0][0] - rule_lead))
                    gutter_cap = max(3, 2 * edge_pad + 1)
                    for ci, (cs_col, ce_col) in enumerate(col_spans):
                        span_end_col = (
                            col_spans[ci + 1][0]
                            if ci + 1 < len(col_spans)
                            else table_w
                        )
                        padded_spans.append((cs_col, span_end_col))
                        borderless_gutters.append(
                            min(span_end_col - ce_col, gutter_cap)
                            if ci + 1 < len(col_spans)
                            else 1
                        )
                    for grp in body_groups:
                        borderless_rows: list[
                            list[tuple[int, int, str, int, int, int]]
                        ] = []
                        for bs, _be, _bw, r_toks in grp:
                            r_cells: list[tuple[int, int, str, int, int, int]] = []
                            t_idx = 0
                            n_toks = len(r_toks)
                            for cs_col, span_end_col in padded_spans:
                                while t_idx < n_toks and r_toks[t_idx][1] <= cs_col:
                                    t_idx += 1
                                first_nonws: tuple[int, int, int, int, bool] | None = None
                                last_nonws: tuple[int, int, int, int, bool] | None = None
                                k = t_idx
                                while k < n_toks and r_toks[k][0] < span_end_col:
                                    tok = r_toks[k]
                                    if not tok[4]:
                                        if first_nonws is None:
                                            first_nonws = tok
                                        last_nonws = tok
                                    k += 1
                                t_idx = k
                                raw_w = span_end_col - cs_col
                                if first_nonws is None or last_nonws is None:
                                    r_cells.append((bs, bs, "", raw_w, raw_w, 0))
                                else:
                                    cs = first_nonws[2]
                                    ce = last_nonws[3]
                                    c_txt = text[cs:ce]
                                    lead_ws = max(0, first_nonws[0] - cs_col)
                                    trail_ws = max(0, span_end_col - last_nonws[1])
                                    r_cells.append(
                                        (cs, ce, c_txt, trail_ws, raw_w, lead_ws)
                                    )
                            borderless_rows.append(r_cells)
                        block_rows = borderless_rows
                        block_cols = len(padded_spans)
                        block_family = 5
                        block_is_gutter = False
                        _flush_block(col_gutters=borderless_gutters)
        ri = max(ri + 1, body_end_i)


def _split_escaped_rows_in_range(
    text: str,
    reg_start: int,
    reg_end: int,
    nl_positions: list[int],
    *,
    bs_count: int,
) -> list[tuple[int, int]]:
    """Split `[reg_start, reg_end)` on escaped `\\n` (`bs_count=1`) or `\\\\n` (`bs_count=2`) positions."""
    rows: list[tuple[int, int]] = []
    cur = reg_start
    cr_pat = "\\r" if bs_count == 1 else "\\\\r"
    cr_len = len(cr_pat)
    for nl_pos in nl_positions:
        r_end = nl_pos
        if r_end - cr_len >= cur and text[r_end - cr_len : r_end] == cr_pat:
            # Verify cr_pat is not escaped by an odd/non-aligned number of leading backslashes
            bs_before = 0
            k = r_end - cr_len - 1
            while k >= cur and text[k] == "\\":
                bs_before += 1
                k -= 1
            if bs_before % (2 * bs_count) == 0:
                r_end -= cr_len
        rows.append((cur, r_end))
        cur = nl_pos + bs_count + 1
    rows.append((cur, reg_end))
    return rows


def _build_escaped_rich_ranges(
    text: str,
    reg_start: int,
    reg_end: int,
    dqs: list[int],
    *,
    is_2x: bool,
) -> list[tuple[int, int]]:
    """Partition `[reg_start, reg_end)` into Rich-box candidate ranges for 1x or 2x escaped lines.

    Detects non-JSON single-quoted `repr(...)` segments (so internal `"` inside table cells do
    not fragment rows and `ValueError('...')`/`msg='...'` wrappers are stripped) and preserves
    leading, inter-quote, and trailing gaps containing `\\n` + Rich border tokens (handling
    odd-quote prefixes, logfmt, and `repr()` wrappers).
    """
    dq_trim = 1 if is_2x else 0
    repr_ranges: list[tuple[int, int]] = []
    seg_all = text[reg_start:reg_end]
    if "'" in seg_all:
        sq_mod = 4 if is_2x else 2
        sq_positions: list[int] = []
        cur_sq = reg_start
        while cur_sq < reg_end:
            sq_idx = text.find("'", cur_sq, reg_end)
            if sq_idx == -1:
                break
            bs = 0
            j = sq_idx - 1
            while j >= reg_start and text[j] == "\\":
                bs += 1
                j -= 1
            if bs % sq_mod == 0:
                sq_positions.append(sq_idx)
            cur_sq = sq_idx + 1
        balanced_dqs = bool(dqs and (len(dqs) % 2) == 0)
        sq_limit_cache: dict[int, int] = {}

        def _sq_closing_dq_limit(sq_i: int) -> int:
            if not dqs:
                return reg_end
            di = bisect.bisect_left(dqs, sq_i)
            if di >= len(dqs):
                return reg_end
            cached_lim = sq_limit_cache.get(di)
            if cached_lim is not None:
                return cached_lim
            lim = reg_end
            if di > 0 and (not balanced_dqs or (di % 2) == 1):
                prev_trim = dqs[di - 1] - dq_trim
                pk = prev_trim - 1
                while pk >= reg_start and text[pk] in " \t":
                    pk -= 1
                next_q = dqs[di]
                nk = next_q + 1
                while nk < reg_end and text[nk] in " \t":
                    nk += 1
                is_json_pair = False
                if pk < reg_start and nk >= reg_end:
                    is_json_pair = True
                elif pk >= reg_start:
                    pch = text[pk]
                    nch = text[nk] if nk < reg_end else ""
                    if pch == ":":
                        pk2 = pk - 1
                        while pk2 >= reg_start and text[pk2] in " \t":
                            pk2 -= 1
                        if pk2 >= reg_start and text[pk2] == '"':
                            if nk >= reg_end or nch == "}":
                                is_json_pair = True
                            elif nch == ",":
                                nk2 = nk + 1
                                while nk2 < reg_end and text[nk2] in " \t":
                                    nk2 += 1
                                if nk2 >= reg_end or text[nk2] in ('"', "\\", "}"):
                                    is_json_pair = True
                    elif pch in "{,":
                        if nch == ":":
                            nk2 = nk + 1
                            while nk2 < reg_end and text[nk2] in " \t":
                                nk2 += 1
                            if (
                                nk2 >= reg_end
                                or text[nk2] in '"{[-0123456789tfn\\'
                            ):
                                is_json_pair = True
                        elif pch == "," and (nk >= reg_end or nch in ",]"):
                            if nk >= reg_end or nch == "]":
                                is_json_pair = True
                            else:
                                nk2 = nk + 1
                                while nk2 < reg_end and text[nk2] in " \t":
                                    nk2 += 1
                                if (
                                    nk2 >= reg_end
                                    or text[nk2] in '"{[-0123456789tfn\\]'
                                ):
                                    is_json_pair = True
                    elif pch == "[":
                        if nk >= reg_end or nch == "]":
                            is_json_pair = True
                        elif nch == ",":
                            nk2 = nk + 1
                            while nk2 < reg_end and text[nk2] in " \t":
                                nk2 += 1
                            if (
                                nk2 >= reg_end
                                or text[nk2] in '"{[-0123456789tfn\\]'
                            ):
                                is_json_pair = True
                if is_json_pair:
                    lim = next_q
            sq_limit_cache[di] = lim
            return lim

        open_sq: int | None = None
        open_sq_limit = reg_end
        open_has_nl = False
        open_has_rich = False
        open_scanned_to = reg_start
        for sq_idx in sq_positions:
            if open_sq is not None and sq_idx >= open_sq_limit:
                open_sq = None
                open_sq_limit = reg_end
                open_has_nl = False
                open_has_rich = False
            is_open_b = (
                sq_idx == reg_start
                or text[sq_idx - 1] in " \t([{:="
                or (
                    sq_idx - 1 > reg_start
                    and text[sq_idx - 1] in "bBrRuU"
                    and text[sq_idx - 2] in " \t([{:="
                )
            )
            is_close_b = (
                sq_idx + 1 == reg_end
                or text[sq_idx + 1] in ' \t)]}:,;"'
                or text.startswith('\\"', sq_idx + 1)
            )
            if open_sq is None:
                if is_open_b:
                    open_sq = sq_idx
                    open_sq_limit = _sq_closing_dq_limit(sq_idx)
                    open_has_nl = False
                    open_has_rich = False
                    open_scanned_to = sq_idx + 1
            else:
                if sq_idx > open_scanned_to:
                    # Incrementally scan newly covered span with 6-char overlap for `\u2502`/`\n`.
                    chunk_s = max(open_sq + 1, open_scanned_to - 6)
                    chunk = text[chunk_s:sq_idx]
                    if not open_has_nl and "\\n" in chunk:
                        open_has_nl = True
                    if not open_has_rich and _has_rich_box_candidate(chunk):
                        open_has_rich = True
                    open_scanned_to = sq_idx
                if is_close_b:
                    cand_s = open_sq + 1
                    cand_e = sq_idx
                    if cand_e > cand_s and open_has_nl and open_has_rich:
                        repr_ranges.append((cand_s, cand_e))
                    open_sq = None
                    open_sq_limit = reg_end
                    open_has_nl = False
                    open_has_rich = False
                elif is_open_b:
                    if not (open_has_nl and open_has_rich):
                        open_sq = sq_idx
                        open_sq_limit = _sq_closing_dq_limit(sq_idx)
                        open_has_nl = False
                        open_has_rich = False
                        open_scanned_to = sq_idx + 1

    # Exclude `"` positions strictly inside matched single-quoted `repr(...)` segments in O(N)
    # (both `dqs` and `repr_ranges` are sorted and `repr_ranges` are disjoint).
    eff_dqs = dqs
    if repr_ranges and dqs:
        eff_dqs = []
        r_idx = 0
        n_rr = len(repr_ranges)
        for q in dqs:
            while r_idx < n_rr and repr_ranges[r_idx][1] <= q:
                r_idx += 1
            if r_idx < n_rr and repr_ranges[r_idx][0] <= q < repr_ranges[r_idx][1]:
                continue
            eff_dqs.append(q)

    ranges: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()

    def _add_range(s: int, e: int, *, require_rich: bool = False) -> None:
        if e <= s:
            return
        pair = (s, e)
        if pair in seen:
            return
        if require_rich:
            sub = text[s:e]
            if "\\n" not in sub or not _has_rich_box_candidate(sub):
                return
        seen.add(pair)
        ranges.append(pair)

    for rs, re_ in repr_ranges:
        _add_range(rs, re_)

    if eff_dqs:
        _add_range(reg_start, max(reg_start, eff_dqs[0] - dq_trim), require_rich=True)
        for k in range(len(eff_dqs) - 1):
            s_i = eff_dqs[k] + 1
            e_i = max(s_i, eff_dqs[k + 1] - dq_trim)
            _add_range(s_i, e_i, require_rich=(k % 2 == 1))
        _add_range(
            eff_dqs[-1] + 1,
            reg_end,
            require_rich=(len(eff_dqs) % 2 == 0),
        )
    elif not repr_ranges:
        _add_range(reg_start, reg_end)
    else:
        # All quotes belonged to `repr(...)`; still cover any outside segments with `\n` + Rich borders.
        cur_g = reg_start
        for rs, re_ in sorted(repr_ranges):
            _add_range(cur_g, rs - 1, require_rich=True)
            cur_g = re_ + 1
        _add_range(cur_g, reg_end, require_rich=True)
    return ranges


def _redact_rich_boxes(text: str) -> str:
    """Unified O(N log N) column-aware redactor for Rich tables, panels, and tracebacks (raw, 1x & 2x JSON).

    Clamps escaped JSON Rich blocks strictly to their enclosing JSON string literal so
    unrelated JSON fields never leak Rich column counts or trigger O(N^2) scanning.
    """
    if (
        not text
        or (("\n" not in text) and ("\\n" not in text))
        or not _has_rich_box_candidate(text)
    ):
        return text
    n = len(text)
    edits: list[tuple[int, int, str]] = []
    phys_rich_rows: list[tuple[int, int]] = []

    def _flush_phys() -> None:
        nonlocal phys_rich_rows
        if phys_rich_rows:
            _process_rich_row_sequence(
                text, phys_rich_rows, escape_level=0, edits=edits
            )
            phys_rich_rows = []

    def _scan_escaped_line(line_start: int, line_end: int, raw_line: str) -> None:
        unescaped_dqs: list[int] = []
        if '"' in raw_line:
            cur_q = line_start
            while cur_q < line_end:
                q_idx = text.find('"', cur_q, line_end)
                if q_idx == -1:
                    break
                bs = 0
                j = q_idx - 1
                while j >= line_start and text[j] == "\\":
                    bs += 1
                    j -= 1
                if bs % 2 == 0:
                    unescaped_dqs.append(q_idx)
                cur_q = q_idx + 1

        cand_1x_ranges = _build_escaped_rich_ranges(
            text, line_start, line_end, unescaped_dqs, is_2x=False
        )

        for s1, e1 in cand_1x_ranges:
            if e1 <= s1:
                continue
            seg1 = text[s1:e1]
            if "\\n" not in seg1 or not _has_rich_box_candidate(seg1):
                continue
            bs1_nls: list[int] = []
            bs2_nls: list[int] = []
            cur_nl = s1
            while cur_nl < e1:
                idx_nl = text.find("\\n", cur_nl, e1)
                if idx_nl == -1:
                    break
                bs = 1
                j = idx_nl - 1
                while j >= s1 and text[j] == "\\":
                    bs += 1
                    j -= 1
                if bs % 2 == 1:
                    bs1_nls.append(idx_nl)
                elif bs % 4 == 2:
                    bs2_nls.append(idx_nl - 1)  # points to first `\` of `\\n`
                cur_nl = idx_nl + 2

            if bs1_nls:
                rows_1 = _split_escaped_rows_in_range(
                    text, s1, e1, bs1_nls, bs_count=1
                )
                _process_rich_row_sequence(
                    text, rows_1, escape_level=1, edits=edits
                )
            if bs2_nls:
                # Locate inner 2x JSON strings (`\"...\"`) strictly inside `[s1, e1)`.
                inner_dqs: list[int] = []
                if '\\"' in seg1:
                    cur_iq = s1
                    while cur_iq < e1:
                        iq = text.find('"', cur_iq, e1)
                        if iq == -1:
                            break
                        bs = 0
                        j = iq - 1
                        while j >= s1 and text[j] == "\\":
                            bs += 1
                            j -= 1
                        if bs % 4 == 1:
                            inner_dqs.append(iq)
                        cur_iq = iq + 1
                inner_ranges = _build_escaped_rich_ranges(
                    text, s1, e1, inner_dqs, is_2x=True
                )
                for s2, e2 in inner_ranges:
                    if e2 <= s2:
                        continue
                    lo_2 = bisect.bisect_left(bs2_nls, s2)
                    hi_2 = bisect.bisect_left(bs2_nls, e2)
                    if hi_2 <= lo_2:
                        continue
                    seg2 = text[s2:e2]
                    if not _has_rich_box_candidate(seg2):
                        continue
                    rows_2 = _split_escaped_rows_in_range(
                        text, s2, e2, bs2_nls[lo_2:hi_2], bs_count=2
                    )
                    _process_rich_row_sequence(
                        text, rows_2, escape_level=2, edits=edits
                    )

    pos = 0
    track_phys_hrule = any(tok in text for tok in ("────────", "━━━━━━━━", "════════"))
    phys_all_rows: list[tuple[int, int]] = []
    has_phys_hrule = False
    while pos < n:
        nl = text.find("\n", pos)
        line_end = n if nl == -1 else nl
        line_start = pos
        pos = n if nl == -1 else nl + 1
        if track_phys_hrule:
            phys_all_rows.append((line_start, line_end))

        raw_line = text[line_start:line_end]
        if track_phys_hrule and _is_rich_hrule_line(
            text, line_start, line_end, escape_level=0
        ):
            has_phys_hrule = True
            _flush_phys()
            continue
        if not _has_rich_box_candidate(raw_line):
            _flush_phys()
            continue

        # Physical Rich rows take precedence over JSON string detection (handles quoted neighbor cells!);
        # if a physical Rich row itself embeds an escaped `\n` JSON/repr Rich box, scan that too.
        if (
            _parse_rich_row_cells_any(
                text, line_start, line_end, escape_level=0
            )
            is not None
            or (
                phys_rich_rows
                and _parse_rich_minimal_row_cells(
                    text, line_start, line_end, escape_level=0
                )
                is not None
            )
        ):
            phys_rich_rows.append((line_start, line_end))
            if "\\n" in raw_line:
                _scan_escaped_line(line_start, line_end, raw_line)
            continue

        _flush_phys()
        if "\\n" not in raw_line:
            continue
        _scan_escaped_line(line_start, line_end, raw_line)

    _flush_phys()
    if has_phys_hrule:
        _process_rich_row_sequence(
            text, phys_all_rows, escape_level=0, edits=edits, borderless_only=True
        )
    if not edits:
        return text
    # Merge overlapping replacement spans so partially overlapping detector hits never leak suffixes.
    repl_spans = sorted(
        (e for e in edits if e[1] > e[0]), key=lambda it: (it[0], -it[1])
    )
    inserts = sorted(
        {(e[0], e[2]) for e in edits if e[1] == e[0] and e[2]},
        key=lambda it: it[0],
    )
    merged_repls: list[tuple[int, int, str]] = []
    for e_start, e_end, repl in repl_spans:
        if merged_repls and e_start < merged_repls[-1][1]:
            p_start, p_end, p_repl = merged_repls[-1]
            merged_repls[-1] = (p_start, max(p_end, e_end), p_repl or repl)
        else:
            merged_repls.append((e_start, e_end, repl))
    final_edits: list[tuple[int, int, str]] = list(merged_repls)
    if inserts:
        merged_starts = [m[0] for m in merged_repls]
        for ins_pos, ins_repl in inserts:
            idx_m = bisect.bisect_right(merged_starts, ins_pos) - 1
            covered = False
            if idx_m >= 0:
                m_s, m_e, m_r = merged_repls[idx_m]
                if m_s < ins_pos < m_e or (ins_pos == m_e and m_r == ins_repl):
                    covered = True
            if not covered:
                final_edits.append((ins_pos, ins_pos, ins_repl))
        final_edits.sort(key=lambda it: (it[0], it[1]))
    pieces: list[str] = []
    cursor = 0
    for e_start, e_end, repl in final_edits:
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
    seg_off = 0
    seg_embed_probes = 0
    while seg_idx < num_segs:
        raw_seg = segs[seg_idx]
        raw_seg_len = len(raw_seg)
        if seg_off == 0:
            seg_embed_probes = 0
        if _PROXY_SCHEME_START_RE.match(raw_seg, seg_off) is None:
            if raw_seg.find("://", seg_off) != -1:
                m_emb = embed_re.search(raw_seg, seg_off)
                if m_emb is not None and m_emb.start() > seg_off:
                    out.append(raw_seg[seg_off : m_emb.start()])
                    seg_off = m_emb.start()
                    continue
            out.append(raw_seg[seg_off:] if seg_off else raw_seg)
            if 2 * seg_idx + 1 < len(parts):
                out.append(_redact_sep(parts[2 * seg_idx + 1]))
            seg_idx += 1
            seg_off = 0
            continue

        end_seg = num_segs
        for i in range(seg_idx + 1, num_segs):
            if _SCHEME_PREFIX_RE.match(segs[i]):
                end_seg = i
                break
        win_len = end_seg - seg_idx
        seg_last_at = raw_seg.rfind("@", seg_off)
        later_has_at = win_len >= 2 and any(
            "@" in segs[k] for k in range(seg_idx + 1, end_seg)
        )
        window_has_at = (seg_last_at >= seg_off) or later_has_at
        if not window_has_at:
            out.append(raw_seg[seg_off:] if seg_off else raw_seg)
            if 2 * seg_idx + 1 < len(parts):
                out.append(_redact_sep(parts[2 * seg_idx + 1]))
            seg_idx += 1
            seg_off = 0
            continue

        cur_seg = raw_seg[seg_off:] if seg_off else raw_seg
        best: tuple[int, str, str, str] | None = None
        if win_len >= 2:
            win_segs = [cur_seg, *segs[seg_idx + 1 : end_seg]]
            first_at_idx = next(k for k, s in enumerate(win_segs) if "@" in s)
            last_cont_idx = max(
                k
                for k, s in enumerate(win_segs)
                if ("@" in s or s.startswith(":"))
            )
            start_cand = max(1, first_at_idx)
            max_cand_end = min(len(win_segs), start_cand + 65)
            joined = "".join(win_segs[:start_cand])
            for cand_end in range(start_cand, max_cand_end):
                joined = joined + win_segs[cand_end]
                core = joined.rstrip(".,:;!?")
                trail = joined[len(core) :]
                if not core or "@" not in core:
                    continue
                port_tail_segs, _port_tail_seps = _midword_port_tail(
                    win_segs, None, cand_end
                )
                has_later_cont = bool(port_tail_segs) or (cand_end < last_cont_idx)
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
                    if _has_intermediate_scalar_metric(next_from_0):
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
            seg_off = 0
            continue

        scheme_sep = raw_seg.find("://", seg_off)
        if scheme_sep != -1 and raw_seg.find("://", scheme_sep + 3) != -1:
            search_from = scheme_sep + 3
            seg_embed_probes += 1
            if seg_embed_probes > 8:
                # Bound probes per segment to O(1) even when `@` appears on the same line:
                # jump to the trailing embedded scheme(s) before `seg_last_at`, then (only if
                # `later_has_at`) to the trailing embedded scheme(s) at EOL.
                jump_from = -1
                if seg_last_at >= search_from:
                    sep_before_at = raw_seg.rfind("://", search_from, seg_last_at)
                    if sep_before_at != -1:
                        prev_sep_at = raw_seg.rfind("://", search_from, sep_before_at)
                        target_sep = prev_sep_at if prev_sep_at != -1 else sep_before_at
                        if target_sep - 12 > search_from:
                            jump_from = target_sep - 12
                elif later_has_at:
                    last_sep = raw_seg.rfind("://", search_from, raw_seg_len)
                    if last_sep != -1:
                        prev_sep = raw_seg.rfind("://", search_from, last_sep)
                        target_sep = prev_sep if prev_sep != -1 else last_sep
                        if target_sep - 12 > search_from:
                            jump_from = target_sep - 12
                else:
                    search_from = raw_seg_len
                if jump_from != -1:
                    search_from = jump_from
            m_next = (
                embed_re.search(raw_seg, search_from)
                if search_from < raw_seg_len
                else None
            )
            if m_next is not None and m_next.start() > seg_off:
                out.append(raw_seg[seg_off : m_next.start()])
                seg_off = m_next.start()
                continue
        out.append(raw_seg[seg_off:] if seg_off else raw_seg)
        if 2 * seg_idx + 1 < len(parts):
            out.append(_redact_sep(parts[2 * seg_idx + 1]))
        seg_idx += 1
        seg_off = 0
    return "".join(out)


def _replace_wrapped_proxy_url(
    match: re.Match[str], *, escaped: bool = False
) -> str:
    """Rejoin and redact Rich/terminal-wrapped proxy URLs without merging unrelated log lines."""
    return _process_wrapped_proxy_match(match.group(0), escaped=escaped)


_PROXY_IN_TEXT_SCHEME_START_RE = re.compile(
    r"(?:(?<=')|(?<=\\n)|(?<=\\r)|(?<=\\t)|(?<=\\u2502)|(?<=\\U2502)|(?<![A-Za-z0-9+.'-]))"
    r"(?:http|https|socks4|socks4a|socks5|socks5h)://",
    re.IGNORECASE,
)
_ANY_URI_SCHEME_START_AT_RE = re.compile(rf"{_ANY_URI_SCHEME}://")
_PROXY_TOKEN_DELIMS: frozenset[str] = frozenset(" \t\r\n\f\v'\"\\<>{};()│╭╰─")
_IPV6_HOST_CHARS: frozenset[str] = frozenset("0123456789abcdefABCDEF:.")


def _redact_proxy_scheme_urls_in_text(text: str) -> str:
    """Linear O(N) scanner for proxy-scheme URLs with `[/?#]...@host` credentials in text."""
    if not text or "@" not in text or "://" not in text:
        return text
    n = len(text)
    pieces: list[str] = []
    out_cursor = 0
    pos = 0
    while pos < n:
        at_pos = text.find("@", pos)
        if at_pos == -1:
            break
        tok_start = at_pos
        while tok_start > pos:
            ch = text[tok_start - 1]
            if ch in _PROXY_TOKEN_DELIMS or ch == "[":
                break
            if ch == "]":
                lb = text.rfind("[", max(pos, tok_start - 64), tok_start - 1)
                if (
                    lb != -1
                    and lb + 1 < tok_start - 1
                    and all(
                        c in _IPV6_HOST_CHARS for c in text[lb + 1 : tok_start - 1]
                    )
                ):
                    tok_start = lb
                    continue
                break
            if ch == "," and _ANY_URI_SCHEME_START_AT_RE.match(text, tok_start, at_pos):
                break
            tok_start -= 1
        tok_end = at_pos + 1
        while tok_end < n:
            ch = text[tok_end]
            if ch in _PROXY_TOKEN_DELIMS or ch == "]":
                break
            if ch == "[":
                rb = text.find("]", tok_end + 1, min(n, tok_end + 64))
                if (
                    rb != -1
                    and rb > tok_end + 1
                    and all(c in _IPV6_HOST_CHARS for c in text[tok_end + 1 : rb])
                ):
                    tok_end = rb + 1
                    continue
                break
            if ch == "," and _ANY_URI_SCHEME_START_AT_RE.match(text, tok_end + 1, n):
                break
            tok_end += 1
        next_pos = tok_end if tok_end > at_pos + 1 else at_pos + 1
        if tok_end > at_pos + 1 and text.find("://", tok_start, tok_end) != -1:
            last_at = text.rfind("@", tok_start, tok_end)
            m_sch = _PROXY_IN_TEXT_SCHEME_START_RE.search(text, tok_start, last_at)
            if m_sch is not None:
                d_slash = text.find("/", m_sch.end(), last_at)
                d_q = text.find("?", m_sch.end(), last_at)
                d_h = text.find("#", m_sch.end(), last_at)
                delim_pos = -1
                for cand_d in (d_slash, d_q, d_h):
                    if cand_d != -1 and (delim_pos == -1 or cand_d < delim_pos):
                        delim_pos = cand_d
                if delim_pos != -1:
                    at_after = text.find("@", delim_pos + 1, tok_end)
                    if at_after != -1 and at_after + 1 < tok_end:
                        tok_raw = text[m_sch.start() : tok_end]
                        core = tok_raw.rstrip(".,:;!?")
                        trail = tok_raw[len(core) :]
                        if core and "@" in core:
                            repl = _redact_proxy_url_core(core) + trail
                            if repl != tok_raw:
                                pieces.append(text[out_cursor : m_sch.start()])
                                pieces.append(repl)
                                out_cursor = tok_end
        pos = next_pos
    if not pieces:
        return text
    pieces.append(text[out_cursor:])
    return "".join(pieces)


def _replace_proxy_scheme_url_in_text(match: re.Match[str]) -> str:
    token = match.group(0)
    core = token.rstrip(".,:;!?")
    trail = token[len(core) :]
    if not core or "@" not in core:
        return token
    return _redact_proxy_url_core(core) + trail


def _count_unescaped_quote(
    text: str, start: int, end: int, q_char: str, *, bs_floor: int | None = None
) -> int:
    """Count *q_char* in *text[start:end]* preceded by an even number of backslashes."""
    floor = start if bs_floor is None else bs_floor
    count = 0
    i = start
    while i < end:
        idx = text.find(q_char, i, end)
        if idx == -1:
            break
        bs = 0
        j = idx - 1
        while j >= floor and text[j] == "\\":
            bs += 1
            j -= 1
        if bs % 2 == 0:
            count += 1
        i = idx + 1
    return count


def _count_single_escaped_dquotes(
    text: str, start: int, end: int, *, bs_floor: int | None = None
) -> int:
    """Count `\\"` in *text[start:end]* preceded by `1 mod 4` backslashes."""
    floor = start if bs_floor is None else bs_floor
    count = 0
    i = start
    while i < end:
        idx = text.find('"', i, end)
        if idx == -1:
            break
        bs = 0
        j = idx - 1
        while j >= floor and text[j] == "\\":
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


def _advance_line_quote_count(
    text: str, pos: int, q_char: str, state: list[int]
) -> int:
    """Incrementally count unescaped *q_char* on the raw line before *pos* in amortized O(1)."""
    prev_ls, prev_to, prev_cnt = state
    if prev_ls == -1 or pos < prev_to:
        line_start = text.rfind("\n", 0, pos) + 1
        cnt = _count_unescaped_quote(text, line_start, pos, q_char)
    else:
        nl_last = text.rfind("\n", prev_to, pos)
        if nl_last != -1:
            line_start = nl_last + 1
            cnt = _count_unescaped_quote(text, line_start, pos, q_char)
        else:
            line_start = prev_ls
            cnt = prev_cnt + _count_unescaped_quote(
                text, prev_to, pos, q_char, bs_floor=line_start
            )
    state[0] = line_start
    state[1] = pos
    state[2] = cnt
    return cnt


def _pick_urllib3_quote(
    match: re.Match[str], sq_parity_state: list[int] | None = None
) -> str:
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
        if sq_parity_state is not None:
            sq_cnt = _advance_line_quote_count(
                text, match.start(), "'", sq_parity_state
            )
        else:
            line_start = text.rfind("\n", 0, match.start()) + 1
            sq_cnt = _count_unescaped_quote(text, line_start, match.start(), "'")
        return '"' if (sq_cnt % 2) == 1 else "'"
    return "'"


def _replace_urllib3_invalid_host_port(
    match: re.Match[str], sq_parity_state: list[int] | None = None
) -> str:
    q = _pick_urllib3_quote(match, sq_parity_state)
    suffix = " or port" if match.group("or_port") else ""
    return f"Failed to parse: {q}[REDACTED]{q} is not a valid host{suffix}"


def _replace_urllib3_invalid_host_char(
    match: re.Match[str], sq_parity_state: list[int] | None = None
) -> str:
    q = _pick_urllib3_quote(match, sq_parity_state)
    return f"Failed to parse: Host {q}[REDACTED]{q}{match.group('tail')}"


def _replace_urllib3_invalid_idna_label(
    match: re.Match[str], sq_parity_state: list[int] | None = None
) -> str:
    q = _pick_urllib3_quote(match, sq_parity_state)
    return f"Failed to parse: Name {q}[REDACTED]{q} is not a valid IDNA label"


def _replace_urllib3_invalid_label(
    match: re.Match[str], sq_parity_state: list[int] | None = None
) -> str:
    q = _pick_urllib3_quote(match, sq_parity_state)
    return f"Failed to parse: {q}[REDACTED]{q}, label empty or too long"


def _sub_urllib3_invalid(
    pat: re.Pattern[str],
    repl: Callable[[re.Match[str], list[int] | None], str],
    text: str,
) -> str:
    sq_state: list[int] = [-1, 0, 0]
    return pat.sub(lambda m: repl(m, sq_state), text)


def _redact_prefix_quoted_secret(
    text: str,
    prefix_re: re.Pattern[str],
    replacement_prefix: str,
    *,
    allow_bytes_prefix: bool = False,
) -> str:
    """Redact `<prefix><quoted>` diagnostics with escape-parity quote matching (raw, 1x & 2x JSON)."""
    pieces: list[str] = []
    pos = 0
    n = len(text)
    q_parity_state: list[int] = [-1, 0, 0, 0, -2, -1, 0, 0]
    for m in prefix_re.finditer(text):
        if m.start() < pos:
            continue
        q_start = m.end()
        if q_start >= n:
            continue
        bytes_pfx = ""
        if (
            allow_bytes_prefix
            and text[q_start] in ("b", "B")
            and q_start + 1 < n
            and text[q_start + 1] in ("'", '"', "\\")
        ):
            bytes_pfx = text[q_start]
            q_info = _find_quoted_interior(
                text,
                q_start + 1,
                escape_level=0,
                quote_parity_state=q_parity_state,
            )
        else:
            q_info = _find_quoted_interior(
                text,
                q_start,
                escape_level=0,
                quote_parity_state=q_parity_state,
            )
        if q_info is None:
            continue
        val_start, val_end, close_end, repl_delim = q_info
        if text[val_start:val_end] == "[REDACTED]":
            continue
        pieces.append(text[pos : m.start()])
        pieces.append(
            f"{replacement_prefix}{bytes_pfx}{repl_delim}[REDACTED]{repl_delim}"
        )
        pos = close_end
    if not pieces:
        return text
    pieces.append(text[pos:])
    return "".join(pieces)


def _redact_port_cast_errors(text: str) -> str:
    """Redact `Port could not be cast to integer value as <quoted>` with escape-parity matching."""
    if not text or "port" not in text.lower():
        return text
    return _redact_prefix_quoted_secret(
        text,
        _PORT_CAST_ERR_PREFIX_RE,
        "Port could not be cast to integer value as ",
    )


def _redact_invalid_header_errors(text: str) -> str:
    """Redact `requests.InvalidHeader` quoted header values across raw, 1x/2x JSON, and wraps."""
    if not text or "header" not in text.lower() or "invalid" not in text.lower():
        return text
    return _redact_prefix_quoted_secret(
        text,
        _INVALID_HEADER_VAL_PREFIX_RE,
        "Invalid leading whitespace, reserved character(s), or return character(s) in header value: ",
        allow_bytes_prefix=True,
    )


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
    if (("\n" in redacted) or ("\\n" in redacted)) and _has_rich_box_candidate(
        redacted
    ):
        redacted = _redact_rich_boxes(redacted)
    if "failed" in redacted.lower():
        redacted = _sub_urllib3_invalid(
            _URLLIB3_INVALID_HOST_PORT_RE,
            _replace_urllib3_invalid_host_port,
            redacted,
        )
        redacted = _sub_urllib3_invalid(
            _URLLIB3_INVALID_HOST_CHAR_RE,
            _replace_urllib3_invalid_host_char,
            redacted,
        )
        redacted = _sub_urllib3_invalid(
            _URLLIB3_INVALID_IDNA_LABEL_RE,
            _replace_urllib3_invalid_idna_label,
            redacted,
        )
        redacted = _sub_urllib3_invalid(
            _URLLIB3_INVALID_LABEL_RE,
            _replace_urllib3_invalid_label,
            redacted,
        )
    redacted = _redact_port_cast_errors(redacted)
    redacted = _redact_invalid_header_errors(redacted)
    if "@" in redacted and "failed" in redacted.lower():
        redacted = _redact_urllib3_failed_parse_urls(redacted)
    if "://" in redacted and "@" in redacted:
        if "\n" in redacted:
            redacted = _WRAPPED_PROXY_URL_RE.sub(_replace_wrapped_proxy_url, redacted)
        if "\\n" in redacted:
            redacted = _ESCAPED_WRAPPED_PROXY_URL_RE.sub(
                lambda m: _replace_wrapped_proxy_url(m, escaped=True), redacted
            )
        redacted = _redact_proxy_scheme_urls_in_text(redacted)
    redacted = _PROXY_CRED_RE.sub(_replace_proxy_cred, redacted)
    redacted = _redact_wrapped_auth_basic(redacted)
    redacted = _AUTH_HEADER_RE.sub(_replace_auth_header, redacted)
    has_nl_for_url = ("\n" in redacted) or ("\\n" in redacted)
    if (
        has_nl_for_url
        and ("?" in redacted or ("#" in redacted and "=" in redacted))
    ) or ("://" in redacted and "#" in redacted and "=" in redacted):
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
    if not cont_parts:
        return "/unassign/<ep>"
    toks = [cm.group(2) for cm in cont_parts]
    joined_all = "".join(toks)
    if _is_unassign_non_ep_cont_token(joined_all):
        return "/unassign/<ep>" + tail[cont_parts[0].start() :]
    total_len = len(joined_all)
    offset = 0
    for cm, tok in zip(cont_parts, toks, strict=True):
        if (
            tok in _UNASSIGN_NON_404_STATUS_CODES
            or tok.endswith(("error", "timeout", "exception"))
            or (
                total_len - offset == 3
                and joined_all[offset:] in _UNASSIGN_NON_404_STATUS_CODES
            )
        ):
            return "/unassign/<ep>" + tail[cm.start() :]
        offset += len(tok)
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
    err_raw = stderr or ""
    out_kept = [
        ln
        for ln in out_raw.splitlines()
        if not any(tok in ln.lower() for tok in _COLAB_UPDATE_BANNER_TOKENS)
    ]
    out_redacted = _redact_colab_secrets("\n".join(out_kept))
    out_clean = "\n".join(
        ln.strip() for ln in out_redacted.splitlines() if ln.strip()
    )
    err_clean = _redact_colab_secrets(err_raw).strip()
    parts: list[str] = []
    if err_clean:
        parts.append(err_clean)
    if out_clean and out_clean not in err_clean:
        parts.append(out_clean)
    combined = "\n".join(parts).strip()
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


def _classify_state_file_path(state_file: Path | None) -> str:
    """Classify the effective state-file path using `os.stat()`.

    Returns `"absent"` ONLY on `ENOENT`, `"file"` for a regular file, and
    `"unreadable"` for every other `OSError` (`ELOOP`, `ENOTDIR`, `EACCES`,
    `EIO`, etc.) or non-regular path so callers fail closed.
    """
    target = _effective_state_file_path(state_file)
    try:
        st = os.stat(target)
    except OSError as exc:
        if exc.errno == errno.ENOENT or (
            isinstance(exc, FileNotFoundError) and exc.errno is None
        ):
            return "absent"
        return "unreadable"
    if stat.S_ISREG(st.st_mode):
        return "file"
    return "unreadable"


def _is_nested_sessions_container(val: object) -> bool:
    """Return True iff `data["sessions"]` is a nested sessions map rather than a session record named `'sessions'`."""
    if not isinstance(val, dict):
        return False
    return not any(
        isinstance(val.get(field_k), str) for field_k in ("endpoint", "url", "token")
    )


def _lookup_state_file_session_entry(
    data: dict[object, object], sess_name: str
) -> tuple[bool, object]:
    """Return `(found, entry)` for *sess_name* in parsed `sessions.json` *data*."""
    nested = data.get("sessions")
    if _is_nested_sessions_container(nested):
        assert isinstance(nested, dict)
        if sess_name in nested:
            return True, nested[sess_name]
        if sess_name != "sessions" and sess_name in data:
            return True, data[sess_name]
        return False, None
    if sess_name in data:
        return True, data[sess_name]
    return False, None


def _is_nonempty_state_entry(entry: object) -> bool:
    """Return True iff a present state-file entry carries any non-empty value (dict or scalar)."""
    if entry is None:
        return False
    if isinstance(entry, str):
        return bool(entry.strip())
    if isinstance(entry, (dict, list, tuple, set)):
        return bool(entry)
    return True


def _extract_endpoint_from_state_entry(entry: object) -> str | None:
    """Extract and validate a backend endpoint string from a dict or scalar state-file entry."""
    ep: object = entry.get("endpoint") if isinstance(entry, dict) else (
        entry if isinstance(entry, str) else None
    )
    if isinstance(ep, str) and ep.strip():
        ep_clean = ep.strip()
        try:
            validate_colab_session_name(ep_clean)
            return ep_clean
        except ValueError:
            return None
    return None


def _read_state_file_json_dict(state_file: Path | None) -> dict[object, object] | None:
    """Read and parse `sessions.json` as a JSON dict; return None unless readable regular JSON object."""
    if _classify_state_file_path(state_file) != "file":
        return None
    target = _effective_state_file_path(state_file)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _read_state_file_session_keys(state_file: Path | None) -> set[str]:
    """Return session names and recorded endpoints present in `colab-cli`'s `sessions.json`."""
    data = _read_state_file_json_dict(state_file)
    if data is None:
        return set()
    nested_sessions = data.get("sessions")
    entries = (
        nested_sessions if _is_nested_sessions_container(nested_sessions) else data
    )
    assert isinstance(entries, dict)
    keys: set[str] = set()
    for k, v in entries.items():
        if isinstance(k, str) and k:
            keys.add(k)
        if isinstance(v, dict):
            ep = v.get("endpoint")
            if isinstance(ep, str) and ep.strip():
                keys.add(ep.strip())
        elif isinstance(v, str) and v.strip():
            keys.add(v.strip())
    return keys


def _read_state_file_endpoints(state_file: Path | None) -> set[str]:
    """Return all recorded endpoint identifiers present in `colab-cli`'s `sessions.json`."""
    data = _read_state_file_json_dict(state_file)
    if data is None:
        return set()
    nested_sessions = data.get("sessions")
    entries = (
        nested_sessions if _is_nested_sessions_container(nested_sessions) else data
    )
    assert isinstance(entries, dict)
    eps: set[str] = set()
    for v in entries.values():
        ep = _extract_endpoint_from_state_entry(v)
        if ep:
            eps.add(ep)
    return eps


def _state_file_has_session(state_file: Path | None, sess_name: str) -> bool:
    if not sess_name:
        return False
    data = _read_state_file_json_dict(state_file)
    if data is None:
        return False
    found, _entry = _lookup_state_file_session_entry(data, sess_name)
    return found


def _state_file_confirmed_absent(
    state_file: Path | None, sess_name: str
) -> bool:
    """Return True iff *state_file* is a readable JSON dict with no non-empty binding for *sess_name*."""
    if not sess_name:
        return False
    data = _read_state_file_json_dict(state_file)
    if data is None:
        return False
    found, entry = _lookup_state_file_session_entry(data, sess_name)
    if found and _is_nonempty_state_entry(entry):
        return False
    return True


def _read_session_endpoint_from_state_file(
    state_file: Path | None, sess_name: str
) -> str | None:
    """Read backend `endpoint` for *sess_name* from `colab-cli`'s `sessions.json`."""
    if not sess_name:
        return None
    data = _read_state_file_json_dict(state_file)
    if data is None:
        return None
    found, entry = _lookup_state_file_session_entry(data, sess_name)
    if not found:
        return None
    return _extract_endpoint_from_state_entry(entry)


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
    refuse_unverified_friendly: bool = False,
) -> tuple[str | None, str | None, bool]:
    """Choose a rebound-safe `colab stop -s <target>` argument.

    Returns `(target, fallback_ep, allow_fallback)`:
    - If `owned_ep` is known and the store currently maps `sess` to a DIFFERENT endpoint
      (rebound by user), targets `owned_ep` directly with fallback disabled so the rebound
      VM is never killed and our owned VM is stopped.
    - If `owned_ep` is known in a non-ephemeral shared store backed by a real sessions file
      on disk, targets `owned_ep` directly to eliminate TOCTOU rebind races while still
      letting `colab stop` clean matching store keys.
    - If `refuse_unverified_friendly` is True on a shared non-ephemeral store and `owned_ep`
      is unknown, returns `(None, None, False)` so cleanup never stops a rebound VM.
    - Otherwise stops by `sess` with `fallback_ep` retained for 0.8.1 pruned-store fallback.
    """
    if not allow_endpoint_fallback:
        return sess, None, False
    store_ep = _read_session_endpoint_from_state_file(state_file_path, sess)
    if owned_ep and owned_ep != sess:
        if store_ep is not None and store_ep != owned_ep:
            return owned_ep, None, False
        if not is_ephemeral_store and _classify_state_file_path(state_file_path) != "absent":
            return owned_ep, None, False
        return sess, owned_ep, True
    if refuse_unverified_friendly and not is_ephemeral_store and not owned_ep:
        return None, None, False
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
    try:
        sf_kind = _classify_state_file_path(eff_state_path)
        target, fallback_ep, allow_fallback = _resolve_stop_target(
            sess,
            owned_ep=owned_ep,
            state_file_path=eff_state_path,
            is_ephemeral_store=is_ephem,
            allow_endpoint_fallback=_allow_endpoint_fallback,
            refuse_unverified_friendly=bool(
                (state.config.session_name and sess == state.config.session_name)
                or (
                    not is_ephem
                    and sf_kind != "absent"
                    and (
                        sf_kind != "file"
                        or not _state_file_confirmed_absent(eff_state_path, sess)
                    )
                )
            ),
        )
    except OSError as exc:
        logger.warning(
            "Failed to inspect state store before stopping Colab session %s during finalization (%s); "
            "refusing to stop and keeping pending retry.",
            sess,
            _redact_colab_secrets(str(exc)),
        )
        return False
    if target is None:
        logger.warning(
            "Refusing to auto-stop Colab session %s during finalization: owned endpoint is unknown "
            "on shared state store (could be rebound).",
            sess,
        )
        return False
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
        self._ephemeral_cond = threading.Condition(self._session_lock)
        self._ephemeral_busy_session: tuple[str, int] | None = None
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
        assert target is not None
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
        with self._session_lock:
            self._run_counter += 1
            run_idx = self._run_counter
        staging = self.workdir / f"_colab_cli_run_{run_idx}"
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

        with self._session_lock:
            self._run_counter += 1
            run_idx = self._run_counter
        staging = self.workdir / f"_colab_cli_proj_{run_idx}"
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
        record: bool = True,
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
        ep: str | None = None
        if entries:
            ep = next(
                (e for n, e, _hw in entries if n == sess_name and e and e != "?"),
                None,
            )
        if not ep:
            ep = _read_session_endpoint_from_state_file(eff_state_path, sess_name)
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
            if record:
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
        try:
            sf_kind = _classify_state_file_path(eff_state_path)
            target, fallback_ep, allow_fallback = _resolve_stop_target(
                sess,
                owned_ep=owned_ep,
                state_file_path=eff_state_path,
                is_ephemeral_store=is_ephem,
                allow_endpoint_fallback=_allow_endpoint_fallback,
                refuse_unverified_friendly=bool(
                    (self.config.session_name and sess == self.config.session_name)
                    or (
                        not is_ephem
                        and sf_kind != "absent"
                        and (
                            sf_kind != "file"
                            or not _state_file_confirmed_absent(eff_state_path, sess)
                        )
                    )
                ),
            )
        except OSError as exc:
            logger.warning(
                "Failed to inspect state store before stopping Colab session %s (%s); "
                "refusing to stop and preserving pending retry.",
                sess,
                _redact_colab_secrets(str(exc)),
            )
            return False
        if target is None:
            logger.warning(
                "Refusing to auto-stop Colab session %s: owned endpoint is unknown on shared state "
                "store (could be rebound). Manual cleanup: %s",
                sess,
                self._format_manual_stop_cmd(sess, state_file_override=state_file_override),
            )
            return False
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
            self._ephemeral_busy_session = None
            self._ephemeral_cond.notify_all()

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
            self._ephemeral_busy_session = None
            self._ephemeral_cond.notify_all()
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
        pre_state_eps: set[str] | None = None,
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
                pre_state_eps=pre_state_eps,
            )

    def _reconcile_timed_out_allocation_unlocked(
        self,
        sess_name: str,
        pre_entries: list[tuple[str, str, str]] | None,
        *,
        requested_hw: str = "",
        pre_state_eps: set[str] | None = None,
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
        if pre_state_eps:
            pre_eps.update(pre_state_eps)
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
            if pre_entries is not None or pre_eps:
                pre_pairs = (
                    {(name, ep) for name, ep, _hw in pre_entries}
                    if pre_entries is not None
                    else set()
                )
                newly_created = [
                    (name, ep, hw)
                    for name, ep, hw in owned_post
                    if (name, ep) not in pre_pairs
                    and ep not in pre_eps
                    and not (
                        ep == "?"
                        and (
                            pre_has_sess
                            or (raw_pre_list_ep and raw_pre_list_ep in pre_eps)
                        )
                    )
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
            if (
                pre_entries is None
                and sess_name == self.config.session_name
                and not self._ephemeral_state_file
            ):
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

        pre_all_eps = set(pre_eps)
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
            active_expected_in_file = bool(
                getattr(self, "_bootstrap_ep_in_file_map", {}).get(active_now, False)
            )
            try:
                self._verify_bootstrap_session_binding(
                    active_now, expected_in_file=active_expected_in_file
                )
                self._run_session_bootstrap_once(active_now)
                return active_now
            except _SessionLostDuringBootstrapError as exc:
                logger.warning(
                    "Colab session %s lost during reuse/bootstrap (%s); invalidating...",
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
                    if not self._capture_session_endpoint(
                        self.config.session_name,
                        entries=attach_probe_entries,
                        query_cli_fallback=False,
                    ):
                        self._capture_session_endpoint(
                            self.config.session_name,
                            query_cli_fallback=True,
                        )
                    attached_in_file = bool(
                        not self._ephemeral_state_file
                        and _read_session_endpoint_from_state_file(
                            self._state_file, attached_sess
                        )
                        is not None
                    )
                    self._record_bootstrap_ep_in_file(attached_sess, attached_in_file)
                    try:
                        self._verify_bootstrap_session_binding(
                            attached_sess, expected_in_file=attached_in_file
                        )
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
                    if not self._capture_session_endpoint(
                        self.config.session_name,
                        state_file_override=None,
                        entries=parsed_def,
                        query_cli_fallback=False,
                    ):
                        self._capture_session_endpoint(
                            self.config.session_name,
                            state_file_override=None,
                            query_cli_fallback=True,
                        )
                    attached_def_in_file = bool(
                        not self._ephemeral_state_file
                        and _read_session_endpoint_from_state_file(
                            self._state_file, attached_sess
                        )
                        is not None
                    )
                    self._record_bootstrap_ep_in_file(
                        attached_sess, attached_def_in_file
                    )
                    try:
                        self._verify_bootstrap_session_binding(
                            attached_sess, expected_in_file=attached_def_in_file
                        )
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
                in_lock_ep_in_file = False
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
                    pre_state_eps = _read_state_file_endpoints(self._state_file)
                    pre_eps: set[str] = (
                        {
                            ep
                            for _name, ep, _hw in pre_entries
                            if ep and ep != "?"
                        }
                        if pre_entries is not None
                        else set()
                    )
                    pre_eps.update(pre_state_eps)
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
                                    pre_state_eps=pre_state_eps,
                                )
                                if not reusable:
                                    sess_name = self._fresh_session_name()
                                reconciled_attempt = True
                                timed_out_attempt = True
                        if not timed_out_attempt:
                            assert cp_new is not None
                            if cp_new.returncode == 0:
                                with _defer_sigterm_exit():
                                    captured_ep = self._capture_session_endpoint(
                                        sess_name,
                                        query_cli_fallback=True,
                                        record=False,
                                    )
                                    if not captured_ep:
                                        captured_ep = self._capture_session_endpoint(
                                            sess_name,
                                            query_cli_fallback=True,
                                            record=False,
                                        )
                                    disk_ep_now = _read_session_endpoint_from_state_file(
                                        self._state_file, sess_name
                                    )
                                    collision_ep = (
                                        captured_ep
                                        if (captured_ep and captured_ep in pre_eps)
                                        else (
                                            disk_ep_now
                                            if (disk_ep_now and disk_ep_now in pre_eps)
                                            else None
                                        )
                                    )
                                    if collision_ep:
                                        self._session_endpoints.pop(sess_name, None)
                                        reconciled_attempt = True
                                        logger.warning(
                                            "Colab `new -s %s` returned pre-existing endpoint %s already present "
                                            "in pre-allocation snapshot; refusing to adopt or stop pre-existing VM.",
                                            sess_name,
                                            collision_ep,
                                        )
                                        raise _SessionLostDuringBootstrapError(
                                            f"Colab session {sess_name!r} resolved to pre-existing endpoint "
                                            f"{collision_ep!r}; refusing to adopt pre-existing VM"
                                        )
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
                                    if captured_ep:
                                        self._session_endpoints[sess_name] = captured_ep
                                    in_lock_ep_in_file = bool(
                                        not self._ephemeral_state_file
                                        and disk_ep_now is not None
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
                                            pre_state_eps=pre_state_eps,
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
                                            pre_state_eps=pre_state_eps,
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
                    self._record_bootstrap_ep_in_file(sess_name, in_lock_ep_in_file)
                    has_custom_bootstrap = (
                        getattr(self._run_session_bootstrap_once, "__func__", None)
                        is not ColabCliSandbox._run_session_bootstrap_once
                    )
                    try:
                        if (
                            self._has_bootstrap_work()
                            or has_custom_bootstrap
                            or self._session_endpoints.get(sess_name)
                            or (
                                not self._ephemeral_state_file
                                and _classify_state_file_path(self._state_file)
                                == "unreadable"
                            )
                        ):
                            self._verify_bootstrap_session_binding(
                                sess_name, expected_in_file=in_lock_ep_in_file
                            )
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
                    if self._ephemeral_state_file and not self._session_endpoints.get(
                        sess_name
                    ):
                        self._capture_session_endpoint(
                            sess_name, query_cli_fallback=True
                        )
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
        self,
        sess_name: str,
        local_path: Path,
        remote_path: str,
        *,
        verify_binding: Callable[[], None] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        max_attempts = 1 + len(_UPLOAD_RETRY_BACKOFF_SEC)
        last_cp: subprocess.CompletedProcess[str] | None = None
        for attempt in range(max_attempts):
            if verify_binding is not None:
                verify_binding()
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
        verify_binding: Callable[[], None] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Upload `local_path` to `remote_path`, automatically chunking files > 12 MiB."""
        eff_verify = (
            verify_binding
            if verify_binding is not None
            else self._make_binding_verifier(sess_name)
        )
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
            eff_verify()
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
            return self._run_upload_cmd_with_retry(
                sess_name,
                local_path,
                remote_path,
                verify_binding=eff_verify,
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
                        cp_part = self._run_upload_cmd_with_retry(
                            sess_name,
                            local_part,
                            remote_part,
                            verify_binding=eff_verify,
                        )
                    finally:
                        try:
                            local_part.unlink()
                        except OSError:
                            pass
                    if cp_part.returncode != 0:
                        if remote_parts:
                            self._cleanup_remote_parts(
                                sess_name, remote_parts, verify_binding=eff_verify
                            )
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
            eff_verify()
            try:
                return self._exec_inline_python(sess_name, assemble_code, timeout_sec=180.0)
            except subprocess.TimeoutExpired as exc:
                if remote_parts:
                    self._cleanup_remote_parts(
                        sess_name, remote_parts, verify_binding=eff_verify
                    )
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
                self._cleanup_remote_parts(
                    sess_name, remote_parts, verify_binding=eff_verify
                )
            raise

    def _cleanup_remote_parts(
        self,
        sess_name: str,
        remote_parts: list[str],
        *,
        verify_binding: Callable[[], None] | None = None,
    ) -> None:
        cleanup_code = (
            "import pathlib\n"
            f"for p in {remote_parts!r}:\n"
            "    pathlib.Path(p).unlink(missing_ok=True)\n"
        )
        try:
            if verify_binding is not None:
                verify_binding()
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

    def _restart_kernel_guarded(
        self,
        sess_name: str,
        *,
        expected_generation: int | None = None,
    ) -> None:
        """Restart kernel for *sess_name* unless the shared state file was externally rebound."""
        owned_ep = self._session_endpoints.get(sess_name)
        if owned_ep:
            sf_kind = _classify_state_file_path(self._state_file)
            if not self._ephemeral_state_file and sf_kind == "unreadable":
                logger.warning(
                    "Refusing to run `colab restart-kernel -s %s`: shared state store is unreadable; "
                    "invalidating stale session handle instead.",
                    sess_name,
                )
                self._invalidate_dead_session(
                    expected_session=sess_name,
                    expected_generation=expected_generation,
                )
                return
            store_ep = _read_session_endpoint_from_state_file(
                self._state_file, sess_name
            )
            if (store_ep is not None and store_ep != owned_ep) or (
                store_ep is None
                and not self._ephemeral_state_file
                and sf_kind == "file"
                and not _state_file_confirmed_absent(self._state_file, sess_name)
            ):
                logger.warning(
                    "Refusing to run `colab restart-kernel -s %s`: state store rebound "
                    "endpoint from %s to %s; invalidating stale session handle instead.",
                    sess_name,
                    owned_ep,
                    store_ep,
                )
                self._invalidate_dead_session(
                    expected_session=sess_name,
                    expected_generation=expected_generation,
                )
                return
        elif not self._ephemeral_state_file:
            logger.warning(
                "Refusing to run `colab restart-kernel -s %s`: owned endpoint is unknown "
                "on shared state store; invalidating stale session handle instead.",
                sess_name,
            )
            self._invalidate_dead_session(
                expected_session=sess_name,
                expected_generation=expected_generation,
            )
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
            self._restart_kernel_guarded(
                sess_name, expected_generation=expected_generation
            )

    def _record_bootstrap_ep_in_file(self, sess_name: str, in_file: bool) -> None:
        ep_map: dict[str, bool] | None = getattr(
            self, "_bootstrap_ep_in_file_map", None
        )
        if ep_map is None:
            ep_map = {}
            self._bootstrap_ep_in_file_map = ep_map
        ep_map[sess_name] = in_file

    def _has_bootstrap_work(self) -> bool:
        if getattr(self.config, "bootstrap_uploads", ()):
            return True
        if any(str(p).strip() for p in (getattr(self.config, "packages", ()) or ())):
            return True
        return bool((getattr(self.config, "setup_script", "") or "").strip())

    def _make_binding_verifier(
        self, sess_name: str, *, expected_in_file: bool | None = None
    ) -> Callable[[], None]:
        with self._session_lock:
            exp = (
                bool(getattr(self, "_bootstrap_ep_in_file_map", {}).get(sess_name, False))
                if expected_in_file is None
                else bool(expected_in_file)
            )
            exp_ep = self._session_endpoints.get(sess_name)
            exp_sf = self._state_file
            exp_ephemeral = bool(self._ephemeral_state_file)
            exp_gen = self._session_generation
            exp_active = self._active_session
        return lambda: self._verify_bootstrap_session_binding(
            sess_name,
            expected_in_file=exp,
            expected_ep=exp_ep,
            expected_state_file=exp_sf,
            expected_ephemeral=exp_ephemeral,
            expected_generation=exp_gen,
            expected_active=exp_active,
        )

    def _verify_bootstrap_session_binding(
        self,
        sess_name: str,
        *,
        expected_in_file: bool = False,
        expected_ep: object = _UNSET_STATE,
        expected_state_file: object = _UNSET_STATE,
        expected_ephemeral: bool | None = None,
        expected_generation: int | None = None,
        expected_active: object = _UNSET_STATE,
    ) -> None:
        """Verify immutable session snapshot and shared non-ephemeral store binding."""
        with self._session_lock:
            cur_gen = self._session_generation
            cur_ephemeral = bool(self._ephemeral_state_file)
            cur_sf = self._state_file
            live_ep = self._session_endpoints.get(sess_name)
            cur_active = self._active_session
        if expected_generation is not None and cur_gen != expected_generation:
            raise _SessionLostDuringBootstrapError(
                f"Colab session {sess_name!r} generation drifted "
                f"(expected {expected_generation}, found {cur_gen})"
            )
        if expected_ephemeral is not None and cur_ephemeral != expected_ephemeral:
            raise _SessionLostDuringBootstrapError(
                f"Colab session {sess_name!r} ephemeral state flag drifted "
                f"(expected {expected_ephemeral}, found {cur_ephemeral})"
            )
        if expected_state_file is not _UNSET_STATE and cur_sf != expected_state_file:
            raise _SessionLostDuringBootstrapError(
                f"Colab session {sess_name!r} state file drifted "
                f"(expected {expected_state_file!r}, found {cur_sf!r})"
            )
        if (
            expected_active is not _UNSET_STATE
            and expected_active == sess_name
            and cur_active != sess_name
        ):
            raise _SessionLostDuringBootstrapError(
                f"Colab session {sess_name!r} is no longer active "
                f"(found {cur_active!r})"
            )
        owned_ep = live_ep if expected_ep is _UNSET_STATE else expected_ep
        if expected_ep is not _UNSET_STATE and live_ep != owned_ep:
            raise _SessionLostDuringBootstrapError(
                f"Colab session {sess_name!r} endpoint binding drifted "
                f"(expected {owned_ep!r}, found {live_ep!r})"
            )
        if cur_ephemeral:
            return
        sf_kind = _classify_state_file_path(cur_sf)
        if sf_kind == "unreadable":
            raise _SessionLostDuringBootstrapError(
                f"Colab shared state store for {sess_name!r} is unreadable; "
                "refusing to target potentially rebound session"
            )
        if sf_kind == "absent":
            if expected_in_file:
                raise _SessionLostDuringBootstrapError(
                    f"Colab shared state store for {sess_name!r} disappeared "
                    "(expected existing session entry)"
                )
            return
        cur_ep = _read_session_endpoint_from_state_file(cur_sf, sess_name)
        confirmed_absent = _state_file_confirmed_absent(cur_sf, sess_name)
        if not owned_ep:
            if cur_ep is not None or not confirmed_absent or expected_in_file:
                raise _SessionLostDuringBootstrapError(
                    f"Colab session {sess_name!r} has unknown owned endpoint while shared state "
                    f"store binds or cannot confirm absence (found {cur_ep!r})"
                )
            return
        if cur_ep != owned_ep and (
            cur_ep is not None or not confirmed_absent or expected_in_file
        ):
            raise _SessionLostDuringBootstrapError(
                f"Colab session {sess_name!r} rebound in shared state store "
                f"(expected {owned_ep!r}, found {cur_ep!r})"
            )

    def _run_session_bootstrap_once(self, sess_name: str) -> None:
        if self._session_setup_done:
            return
        expected_in_file = bool(
            getattr(self, "_bootstrap_ep_in_file_map", {}).get(sess_name, False)
        )
        boot_verify = self._make_binding_verifier(
            sess_name, expected_in_file=expected_in_file
        )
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
            boot_verify()
            if getattr(self._upload_file, "__func__", None) is ColabCliSandbox._upload_file:
                cp_boot = self._upload_file(
                    sess_name,
                    src_path,
                    remote_dst,
                    skip_if_matching_size=True,
                    skip_if_exists=entry_marker,
                    verify_binding=boot_verify,
                )
            else:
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
                boot_verify()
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
            boot_verify()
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
                bound_session = None
                try:
                    with self._session_lock:
                        if not self.config.reuse_session:
                            while (
                                self._active_session is not None
                                and self._ephemeral_busy_session
                                == (self._active_session, self._session_generation)
                            ):
                                self._ephemeral_cond.wait()
                        initial_gen = self._session_generation
                        self._ensure_bound_session = None
                        try:
                            sess_name = self._ensure_session()
                            sess_gen = self._session_generation
                            bound_session = (sess_name, sess_gen)
                            exec_verify = self._make_binding_verifier(sess_name)
                            if not self.config.reuse_session:
                                self._ephemeral_busy_session = bound_session
                        except BaseException:
                            if self._ensure_bound_session is not None:
                                bound_session = self._ensure_bound_session
                                if not self.config.reuse_session:
                                    self._ephemeral_busy_session = bound_session
                            else:
                                bound_session = None
                                initial_gen = self._session_generation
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

                is_real_ensure = (
                    getattr(self._ensure_session, "__func__", None)
                    is ColabCliSandbox._ensure_session
                )
                is_real_upload = (
                    getattr(self._upload_file, "__func__", None)
                    is ColabCliSandbox._upload_file
                )
                try:
                    if is_real_upload:
                        cp_up = self._upload_file(
                            sess_name,
                            bundle_local,
                            bundle_remote,
                            verify_binding=exec_verify,
                        )
                    else:
                        cp_up = self._upload_file(sess_name, bundle_local, bundle_remote)
                except _SessionLostDuringBootstrapError as exc:
                    logger.warning(
                        "Colab session %s binding lost before/during bundle upload (%s); invalidating...",
                        sess_name,
                        _redact_colab_secrets(str(exc)),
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
                        stderr=f"Colab bundle upload failed: {_redact_colab_secrets(str(exc))}",
                        elapsed_sec=time.monotonic() - t0,
                        metrics={},
                    )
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

                if is_real_ensure and is_real_upload:
                    try:
                        exec_verify()
                    except _SessionLostDuringBootstrapError as exc:
                        logger.warning(
                            "Colab session %s binding lost before exec (%s); invalidating...",
                            sess_name,
                            _redact_colab_secrets(str(exc)),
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
                            stderr=f"Colab exec failed: {_redact_colab_secrets(str(exc))}",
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
                                self._restart_kernel_guarded(
                                    sess_name, expected_generation=sess_gen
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
                                self._restart_kernel_guarded(
                                    sess_name, expected_generation=sess_gen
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
                    with self._session_lock:
                        if (
                            bound_session is not None
                            and self._ephemeral_busy_session == bound_session
                        ):
                            self._ephemeral_busy_session = None
                        self._ephemeral_cond.notify_all()
