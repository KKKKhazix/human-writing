"""Opt-in, disabled-by-default Claude-Mem (:37777 & MCP) memory bridge.

Pure Python stdlib implementation (``urllib.request`` only; zero new runtime
dependencies). Disabled by default (``enabled=False``, ``allow_save=False``,
``allow_remote=False``) so standalone ``check_prose.py`` CLI runs perform zero
startup work, zero timers, and zero network calls unless explicitly opted in.
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

DEFAULT_WORKER_URL = "http://127.0.0.1:37777"
USER_AGENT = "claude-mem-human-writing/0.1.0"
MAX_RESPONSE_BYTES = 1_048_576  # 1 MiB hard read cap
MAX_JSON_INT_DIGITS = 4300
MAX_JSON_DEPTH = 64
MAX_METADATA_DEPTH = 32
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_SCAN_CHARS = 262_144
DEFAULT_MAX_SCAN_OPS = 1_048_576
DEFAULT_MAX_SCRUB_PASSES = 8
SEMANTIC_MIN_QUERY_CHARS = 20

LOCAL_MCP_COMMAND: tuple[str, ...] = ("npx", "-y", "claude-mem@17.18.1", "mcp")
HOSTED_MCP_URL = "https://cmem.ai/api/mcp"
HOSTED_OAUTH_REGISTER_URL = "https://cmem.ai/oauth/register"

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_PROJECT_SLUG_RE = re.compile(r"[^a-z0-9-]+")

_TABLE_OBS_ID_RE = re.compile(r"^\s*\|\s*#(\d+)\s*\|")
_STRUCTURAL_OBS_ID_RE = re.compile(
    r"^\s*(?:#{1,6}\s*(?:(?:\*\*|__)?Observation\s+)?|"
    r"[-*+]\s+(?:\*\*|__)?(?:Observation\s+)?|"
    r"\d+\.\s+(?:\*\*|__)?(?:Observation\s+)?|"
    r"(?:\*\*|__)(?:Observation\s+)?|"
    r"Observation\s+)#(\d+)\b(?!\s*Prompt)",
    re.IGNORECASE,
)
_USER_PROMPT_RE = re.compile(
    r"^\s*(?:#{1,6}\s*|[-*+]\s+)?(?:\*\*|__)?User\s+Prompt\s+#\d+\b",
    re.IGNORECASE,
)
_SECTION_BREAK_RE = re.compile(
    r"^\s*(?:#{1,6}\s+(?!\s*(?:\*\*|__)?User\s+Prompt\b)|---\s*$|"
    r"\|\s*#\d+\s*\||(?:\*\*|__)?Observation\s+#\d+\b)",
    re.IGNORECASE,
)

_SECURITY_OR_CONFIG_ERRORS = frozenset(
    {
        "disabled",
        "invalid_project",
        "project_mismatch",
        "invalid_token",
        "invalid_worker_url",
        "remote_worker_disallowed",
        "remote_https_required",
        "redirect_blocked",
        "response_too_large",
        "invalid_content_length",
        "invalid_json",
        "truncated_response",
        "malformed_response",
        "http_protocol_error",
    }
)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?"
            r"(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)",
            re.IGNORECASE,
        ),
        "[REDACTED PRIVATE KEY]",
    ),
    (
        re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE),
        "Bearer [REDACTED]",
    ),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b", re.IGNORECASE), "[REDACTED]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b", re.IGNORECASE), "[REDACTED]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{12,}\b", re.IGNORECASE), "[REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\bA[SK]IA[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"\bxox[bpasr]-[0-9A-Za-z-]{10,}\b", re.IGNORECASE), "[REDACTED]"),
)

_SENSITIVE_KEY_RE = re.compile(
    r"(?:authorization|api[_-]?key|token|secret|pass(?:word|wd)?|"
    r"private[_-]?key|bearer|cookie|credential|x-claude-mem-token)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ScrubResult:
    """Result of linear-time ``<private>`` tag scrubbing."""

    text: str
    truncated: bool = False
    pass_exhausted: bool = False
    ops_used: int = 0


@dataclass
class ClaudeMemConfig:
    """Configuration for the opt-in Claude-Mem worker client.

    Disabled by default: ``enabled=False``, ``allow_save=False``, and
    ``allow_remote=False``. Tokens are hidden in ``repr``.
    """

    enabled: bool = False
    worker_url: str = DEFAULT_WORKER_URL
    project: str = ""
    token: str = field(default="", repr=False)
    allow_save: bool = False
    allow_remote: bool = False
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_scan_chars: int = DEFAULT_MAX_SCAN_CHARS
    max_scan_ops: int = DEFAULT_MAX_SCAN_OPS
    max_scrub_passes: int = DEFAULT_MAX_SCRUB_PASSES
    locked_project: str = ""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all HTTP 3xx redirects without following them."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"HTTP redirects are disabled ({code})",
            headers,
            fp,
        )


def _truthy_env(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _bounded_parse_int(raw: str) -> int:
    digits = raw.lstrip("+-")
    if len(digits) > MAX_JSON_INT_DIGITS:
        raise ValueError("JSON integer exceeds maximum allowed digits")
    return int(raw)


def _exceeds_json_depth(value: Any, max_depth: int = MAX_JSON_DEPTH) -> bool:
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        curr, depth = stack.pop()
        if isinstance(curr, list):
            if depth + 1 > max_depth:
                return True
            for item in curr:
                if isinstance(item, (list, dict)):
                    stack.append((item, depth + 1))
        elif isinstance(curr, dict):
            if depth + 1 > max_depth:
                return True
            for v in curr.values():
                if isinstance(v, (list, dict)):
                    stack.append((v, depth + 1))
    return False


def derive_project_id(workspace_dir: str | Path) -> str:
    """Derive a deterministic ``<basename>-<sha256_8>`` project identifier."""
    resolved = Path(workspace_dir).expanduser().resolve()
    raw_name = resolved.name.lower() or "workspace"
    slug = _PROJECT_SLUG_RE.sub("-", raw_name).strip("-") or "workspace"
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:8]
    return f"{slug[:48]}-{digest}"


def validate_project(project: str | None) -> str | None:
    """Validate project identifier; return stripped string or ``None`` if invalid."""
    if not isinstance(project, str):
        return None
    if _CTRL_RE.search(project):
        return None
    cleaned = project.strip()
    if not cleaned or len(cleaned) > 128:
        return None
    return cleaned


def is_loopback_host(hostname: str | None) -> bool:
    """Return True only for explicit loopback hosts (no decimal/hex/octal/% tricks)."""
    if not hostname:
        return False
    host = hostname.strip().lower()
    if "%" in host:
        return False
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    host = host.rstrip(".")
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


def validate_worker_url(
    raw_url: str | None,
    *,
    allow_remote: bool = False,
    has_token: bool = False,
) -> tuple[str | None, str | None]:
    """Validate ``worker_url`` per request.

    Returns ``(normalized_base_url, error_code)``.
    """
    err: str | None = None
    normalized: str | None = None
    if not isinstance(raw_url, str) or not raw_url.strip() or _CTRL_RE.search(raw_url):
        return None, "invalid_worker_url"
    try:
        parsed = urllib.parse.urlsplit(raw_url.strip())
    except ValueError:
        return None, "invalid_worker_url"

    scheme = parsed.scheme.lower()
    invalid_parts = (
        scheme not in {"http", "https"}
        or parsed.username is not None
        or parsed.password is not None
        or bool(parsed.query)
        or bool(parsed.fragment)
        or not parsed.netloc
        or not parsed.hostname
        or "%" in parsed.netloc
    )
    if invalid_parts:
        err = "invalid_worker_url"
    elif not is_loopback_host(parsed.hostname):
        if not allow_remote:
            err = "remote_worker_disallowed"
        elif scheme != "https" and (has_token or allow_remote):
            err = "remote_https_required"
    if err is None:
        normalized = urllib.parse.urlunsplit(
            (scheme, parsed.netloc, parsed.path.rstrip("/"), "", "")
        )
    return normalized, err


def _validate_token(raw_token: str | None) -> tuple[str, bool]:
    if not isinstance(raw_token, str):
        return "", True
    if _CTRL_RE.search(raw_token):
        return "", False
    return raw_token.strip(), True


def _is_ascii_ws(ch: str) -> bool:
    return ch in {" ", "\t", "\n", "\r", "\f"}


def _matches_private_boundary(
    text: str,
    pos: int,
    tag_len: int,
    *,
    allow_slash: bool,
) -> bool:
    if pos + tag_len >= len(text):
        return True
    nxt = text[pos + tag_len]
    if nxt == ">" or _is_ascii_ws(nxt):
        return True
    return allow_slash and nxt == "/"


def _check_nested_private_lt(text: str, pos: int) -> bool:
    tail = text[pos : pos + 10].lower()
    if tail.startswith("<private") and _matches_private_boundary(
        text, pos, 8, allow_slash=True
    ):
        return True
    return tail.startswith("</private") and _matches_private_boundary(
        text, pos, 9, allow_slash=False
    )


def _find_tag_end(
    text: str,
    start: int,
    ops: list[int],
    max_ops: int,
    *,
    allow_self_closing: bool,
) -> tuple[bool, bool, int, bool, bool]:
    """Scan a ``<private ...>`` or ``</private ...>`` tag respecting quotes.

    Breaks on a nested ``<private`` / ``</private`` boundary inside an unclosed
    opener header so nested tags cannot leak past an outer closer.
    Returns ``(op_capped, closed, next_pos, self_closing, hit_lt)``.
    """
    n = len(text)
    quote: str | None = None
    i = start
    prev_non_space = ""
    while i < n:
        ops[0] += 1
        if ops[0] > max_ops:
            return True, False, i, False, False
        ch = text[i]
        if quote is not None:
            if ch == quote:
                quote = None
        elif ch in {"'", '"'}:
            quote = ch
            prev_non_space = ch
        elif ch == ">":
            return (
                False,
                True,
                i + 1,
                allow_self_closing and prev_non_space == "/",
                False,
            )
        elif ch == "<" and _check_nested_private_lt(text, i):
            return False, False, i, False, True
        elif not _is_ascii_ws(ch):
            prev_non_space = ch
        i += 1
    return False, False, i, False, False


def _is_reconstructed(orig_index: list[int], start: int, end_exclusive: int) -> bool:
    if end_exclusive <= start:
        return False
    return (
        orig_index[end_exclusive - 1] - orig_index[start] != (end_exclusive - 1) - start
    )


def _append_range(
    chars_out: list[str],
    idx_out: list[int],
    text: str,
    orig_index: list[int],
    start: int,
    end: int,
) -> None:
    if start < 0 or end <= start:
        return
    chars_out.extend(text[start:end])
    idx_out.extend(orig_index[start:end])


def _handle_closer_tag(
    text: str,
    orig_index: list[int],
    lt: int,
    ops: list[int],
    max_ops: int,
    frames: list[bool],
    chars_out: list[str],
    idx_out: list[int],
    keep_start: int,
) -> tuple[bool, int, int, bool, bool]:
    op_capped, closed, tag_pos, _, _ = _find_tag_end(
        text, lt + 9, ops, max_ops, allow_self_closing=False
    )
    if op_capped:
        return True, len(text), keep_start, False, False
    removed = False
    removed_closed = False
    if closed:
        if not frames:
            _append_range(chars_out, idx_out, text, orig_index, keep_start, lt)
            keep_start = tag_pos
            removed = True
            removed_closed = True
        else:
            closer_reconstructed = _is_reconstructed(orig_index, lt, tag_pos)
            top_reconstructed = frames[-1]
            # Reconstructed </private> closers must never pop an original outer scope.
            if top_reconstructed or not closer_reconstructed:
                frames.pop()
                if not frames:
                    keep_start = tag_pos
                    removed = True
                    removed_closed = True
    return False, tag_pos, keep_start, removed, removed_closed


def _handle_opener_tag(
    text: str,
    orig_index: list[int],
    lt: int,
    ops: list[int],
    max_ops: int,
    frames: list[bool],
    chars_out: list[str],
    idx_out: list[int],
    keep_start: int,
) -> tuple[bool, int, int, bool, bool]:
    op_capped, closed, tag_pos, self_closing, hit_lt = _find_tag_end(
        text, lt + 8, ops, max_ops, allow_self_closing=True
    )
    if op_capped:
        return True, len(text), keep_start, False, False
    if closed:
        removed_closed = False
        if not frames:
            _append_range(chars_out, idx_out, text, orig_index, keep_start, lt)
        if not self_closing:
            frames.append(_is_reconstructed(orig_index, lt, tag_pos))
            keep_start = -1
        elif not frames:
            keep_start = tag_pos
            removed_closed = True
        return False, tag_pos, keep_start, True, removed_closed
    if not frames:
        _append_range(chars_out, idx_out, text, orig_index, keep_start, lt)
    if hit_lt:
        frames.append(_is_reconstructed(orig_index, lt, tag_pos))
        next_cursor = tag_pos
    else:
        next_cursor = len(text)
    return False, next_cursor, -1, True, False


def _single_pass_private_strip(
    text: str,
    orig_index: list[int],
    ops: list[int],
    max_ops: int,
) -> tuple[str, list[int], bool, bool, bool]:
    """Strip ``<private>...</private>`` blocks in O(n) time without regexes.

    Returns ``(stripped_text, next_orig_index, removed, removed_closed, op_capped)``.
    """
    n = len(text)
    chars_out: list[str] = []
    idx_out: list[int] = []
    frames: list[bool] = []
    keep_start = 0
    cursor = 0
    removed = False
    removed_closed = False

    while cursor < n:
        lt = text.find("<", cursor)
        if lt == -1:
            ops[0] += n - cursor
            if ops[0] > max_ops:
                return "", [], True, False, True
            break
        ops[0] += (lt - cursor) + 1
        if ops[0] > max_ops:
            return "", [], True, False, True

        next_ch = text[lt + 1] if lt + 1 < n else ""
        step_res: tuple[bool, int, int, bool, bool] | None = None
        if (
            next_ch == "/"
            and text[lt + 2 : lt + 9].lower() == "private"
            and _matches_private_boundary(text, lt, 9, allow_slash=False)
        ):
            step_res = _handle_closer_tag(
                text,
                orig_index,
                lt,
                ops,
                max_ops,
                frames,
                chars_out,
                idx_out,
                keep_start,
            )
        elif (
            next_ch in {"p", "P"}
            and text[lt + 1 : lt + 8].lower() == "private"
            and _matches_private_boundary(text, lt, 8, allow_slash=True)
        ):
            step_res = _handle_opener_tag(
                text,
                orig_index,
                lt,
                ops,
                max_ops,
                frames,
                chars_out,
                idx_out,
                keep_start,
            )

        if step_res is not None:
            op_capped, cursor, keep_start, step_removed, step_removed_closed = step_res
            if op_capped:
                return "", [], True, False, True
            removed = removed or step_removed
            removed_closed = removed_closed or step_removed_closed
            continue

        cursor = lt + 1

    if not frames and keep_start != -1:
        _append_range(chars_out, idx_out, text, orig_index, keep_start, n)
    elif frames:
        removed = True

    return "".join(chars_out), idx_out, removed, removed_closed, False


def scrub_private_tags(
    text: str,
    *,
    max_scan_chars: int = DEFAULT_MAX_SCAN_CHARS,
    max_scan_ops: int = DEFAULT_MAX_SCAN_OPS,
    max_passes: int = DEFAULT_MAX_SCRUB_PASSES,
) -> ScrubResult:
    """Linear-time, quote-aware ``<private>`` scrubber with fail-closed guards.

    Prevents reconstructed ``</private>`` closers from popping original outer
    scopes, breaks on nested ``<private`` / ``</private`` inside unclosed opener
    headers, enforces ``max_scan_chars`` and ``max_scan_ops`` (``truncated=True``
    with empty output), and fails closed (empty output, ``pass_exhausted=True``)
    if ``max_passes`` is exhausted.
    """
    if not text:
        return ScrubResult(text="")
    if max_scan_chars <= 0 or len(text) > max_scan_chars or max_scan_ops <= 0:
        return ScrubResult(text="", truncated=True, pass_exhausted=False, ops_used=0)
    if max_passes <= 0:
        return ScrubResult(text="", truncated=False, pass_exhausted=True, ops_used=0)

    current = text
    orig_index = list(range(len(text)))
    ops = [0]
    for _ in range(max_passes):
        stripped, next_idx, _, removed_closed, op_capped = _single_pass_private_strip(
            current, orig_index, ops, max_scan_ops
        )
        if op_capped:
            return ScrubResult(
                text="", truncated=True, pass_exhausted=False, ops_used=ops[0]
            )
        current = stripped
        orig_index = next_idx
        if not current or not removed_closed:
            return ScrubResult(text=current, ops_used=ops[0])

    _, _, still_removed, _, op_capped = _single_pass_private_strip(
        current, orig_index, ops, max_scan_ops
    )
    if op_capped:
        return ScrubResult(
            text="", truncated=True, pass_exhausted=False, ops_used=ops[0]
        )
    if still_removed:
        return ScrubResult(
            text="", truncated=False, pass_exhausted=True, ops_used=ops[0]
        )
    return ScrubResult(text=current, ops_used=ops[0])


def strip_private_tags(
    text: str,
    *,
    max_scan_chars: int = DEFAULT_MAX_SCAN_CHARS,
    max_scan_ops: int = DEFAULT_MAX_SCAN_OPS,
    max_passes: int = DEFAULT_MAX_SCRUB_PASSES,
) -> str:
    """Return scrubbed text, failing closed to ``""`` on truncation or exhaustion."""
    return scrub_private_tags(
        text,
        max_scan_chars=max_scan_chars,
        max_scan_ops=max_scan_ops,
        max_passes=max_passes,
    ).text


def redact_secrets(text: str) -> str:
    """Redact Bearer tokens, API keys, and PEM private key blocks."""
    if not text:
        return ""
    cleaned = text
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def _scrub_and_redact_text(
    text: str,
    *,
    max_scan_chars: int = DEFAULT_MAX_SCAN_CHARS,
    max_scan_ops: int = DEFAULT_MAX_SCAN_OPS,
    max_passes: int = DEFAULT_MAX_SCRUB_PASSES,
) -> tuple[str, ScrubResult]:
    res = scrub_private_tags(
        text,
        max_scan_chars=max_scan_chars,
        max_scan_ops=max_scan_ops,
        max_passes=max_passes,
    )
    if res.truncated or res.pass_exhausted:
        return "", res
    return redact_secrets(res.text), res


def _redact_metadata_detailed(
    metadata: Mapping[str, Any] | None,
    *,
    max_scan_chars: int = DEFAULT_MAX_SCAN_CHARS,
    max_scan_ops: int = DEFAULT_MAX_SCAN_OPS,
    max_passes: int = DEFAULT_MAX_SCRUB_PASSES,
) -> tuple[dict[str, Any], bool, bool]:
    """Scrub ``<private>`` tags and redact secrets across metadata keys & values.

    Returns ``(sanitized_dict, truncated, pass_exhausted)``.
    """
    if metadata is None:
        return {}, False, False
    budget = [max_scan_chars, max_scan_ops]
    return _sanitize_mapping(
        metadata,
        budget=budget,
        max_passes=max_passes,
        depth=0,
        seen=set(),
    )


def redact_metadata(
    metadata: Mapping[str, Any] | None,
    *,
    max_scan_chars: int = DEFAULT_MAX_SCAN_CHARS,
    max_scan_ops: int = DEFAULT_MAX_SCAN_OPS,
    max_passes: int = DEFAULT_MAX_SCRUB_PASSES,
) -> tuple[dict[str, Any], bool]:
    """Scrub ``<private>`` tags and redact secrets across metadata keys & values.

    Returns ``(sanitized_dict, aborted)`` where ``aborted`` is True if any field
    hits the scan cap, depth/cycle limit, or pass exhaustion.
    """
    clean, truncated, pass_exhausted = _redact_metadata_detailed(
        metadata,
        max_scan_chars=max_scan_chars,
        max_scan_ops=max_scan_ops,
        max_passes=max_passes,
    )
    return clean, truncated or pass_exhausted


def _sanitize_value(
    value: Any,
    *,
    budget: list[int],
    max_passes: int,
    depth: int,
    seen: set[int],
) -> tuple[Any, bool, bool]:
    if isinstance(value, str):
        cleaned, res = _scrub_and_redact_text(
            value,
            max_scan_chars=budget[0],
            max_scan_ops=budget[1],
            max_passes=max_passes,
        )
        budget[0] -= len(value)
        budget[1] -= res.ops_used
        truncated = res.truncated or budget[0] < 0 or budget[1] < 0
        if truncated or res.pass_exhausted:
            return "", truncated, res.pass_exhausted
        return cleaned, False, False
    if isinstance(value, Mapping):
        return _sanitize_mapping(
            value,
            budget=budget,
            max_passes=max_passes,
            depth=depth + 1,
            seen=seen,
        )
    if isinstance(value, (list, tuple)):
        if depth >= MAX_METADATA_DEPTH:
            return [], True, False
        obj_id = id(value)
        if obj_id in seen:
            return [], True, False
        seen.add(obj_id)
        try:
            items: list[Any] = []
            for elem in value:
                sanitized, truncated, pass_exhausted = _sanitize_value(
                    elem,
                    budget=budget,
                    max_passes=max_passes,
                    depth=depth + 1,
                    seen=seen,
                )
                if truncated or pass_exhausted:
                    return [], truncated, pass_exhausted
                items.append(sanitized)
            return items, False, False
        finally:
            seen.discard(obj_id)
    return value, False, False


def _sanitize_mapping(
    mapping: Mapping[str, Any],
    *,
    budget: list[int],
    max_passes: int,
    depth: int,
    seen: set[int],
) -> tuple[dict[str, Any], bool, bool]:
    if depth >= MAX_METADATA_DEPTH:
        return {}, True, False
    obj_id = id(mapping)
    if obj_id in seen:
        return {}, True, False
    seen.add(obj_id)
    try:
        out: dict[str, Any] = {}
        for raw_key, val in mapping.items():
            key_str = str(raw_key)
            clean_key, key_res = _scrub_and_redact_text(
                key_str,
                max_scan_chars=budget[0],
                max_scan_ops=budget[1],
                max_passes=max_passes,
            )
            budget[0] -= len(key_str)
            budget[1] -= key_res.ops_used
            key_truncated = key_res.truncated or budget[0] < 0 or budget[1] < 0
            if key_truncated or key_res.pass_exhausted:
                return {}, key_truncated, key_res.pass_exhausted
            if _SENSITIVE_KEY_RE.search(key_str) or _SENSITIVE_KEY_RE.search(clean_key):
                out[clean_key or "[REDACTED_KEY]"] = "[REDACTED]"
                continue
            clean_val, val_truncated, val_pass_exhausted = _sanitize_value(
                val,
                budget=budget,
                max_passes=max_passes,
                depth=depth,
                seen=seen,
            )
            if val_truncated or val_pass_exhausted:
                return {}, val_truncated, val_pass_exhausted
            out[clean_key] = clean_val
        return out, False, False
    finally:
        seen.discard(obj_id)


def filter_project_rows(
    rows: Sequence[Any], expected_project: str
) -> list[dict[str, Any]]:
    """Defensively drop any row missing, nulling, or mismatching ``project``."""
    filtered: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        row_project = row.get("project")
        if not isinstance(row_project, str) or row_project != expected_project:
            continue
        filtered.append(dict(row))
    return filtered


def _is_payload_refusal(payload: Any) -> bool:
    if not isinstance(payload, Mapping):
        return False
    return (
        payload.get("isError") is True
        or payload.get("ok") is False
        or payload.get("success") is False
    )


def _iter_timeline_texts(payload: Mapping[str, Any]) -> list[str]:
    texts: list[str] = []
    content_items = payload.get("content")
    if isinstance(content_items, list):
        for item in content_items:
            if isinstance(item, Mapping) and isinstance(item.get("text"), str):
                texts.append(item["text"])
    if isinstance(payload.get("text"), str):
        texts.append(payload["text"])
    return texts


def _extract_observation_ids(text: str) -> list[int]:
    """Extract structural observation IDs while ignoring User Prompt & prose refs."""
    ids: list[int] = []
    seen: set[int] = set()
    in_user_prompt = False
    for line in text.splitlines():
        if _USER_PROMPT_RE.match(line):
            in_user_prompt = True
            continue
        if in_user_prompt:
            if not _SECTION_BREAK_RE.match(line):
                continue
            in_user_prompt = False
        match = _TABLE_OBS_ID_RE.match(line) or _STRUCTURAL_OBS_ID_RE.match(line)
        if not match:
            continue
        raw_digits = match.group(1)
        if len(raw_digits) > 20:
            continue
        obs_id = int(raw_digits)
        if obs_id > 0 and obs_id not in seen:
            seen.add(obs_id)
            ids.append(obs_id)
    return ids


def _extract_row_obs_id(row: Mapping[str, Any]) -> int | None:
    raw = row.get("obs_id") if row.get("obs_id") is not None else row.get("id")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return None


def resolve_config(
    *,
    workspace_dir: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> ClaudeMemConfig:
    """Build a disabled-by-default ``ClaudeMemConfig`` from environment variables."""
    env = os.environ if environ is None else environ
    enabled = _truthy_env(env.get("CLAUDE_MEM_ENABLED"))
    allow_save = _truthy_env(env.get("CLAUDE_MEM_ALLOW_SAVE"))
    allow_remote = _truthy_env(env.get("CLAUDE_MEM_ALLOW_REMOTE"))
    worker_url = (env.get("CLAUDE_MEM_WORKER_URL") or DEFAULT_WORKER_URL).strip()
    token = env.get("CLAUDE_MEM_TOKEN") or ""

    raw_env_project = env.get("CLAUDE_MEM_PROJECT")
    locked_project = ""
    project = ""
    if raw_env_project is not None:
        valid_env_project = validate_project(raw_env_project)
        locked_project = (
            valid_env_project if valid_env_project is not None else "__INVALID__"
        )
        project = valid_env_project or ""
    elif workspace_dir is not None:
        project = derive_project_id(workspace_dir)

    return ClaudeMemConfig(
        enabled=enabled,
        worker_url=worker_url,
        project=project,
        token=token,
        allow_save=allow_save,
        allow_remote=allow_remote,
        locked_project=locked_project,
    )


def build_mcp_preset(
    transport: Literal["stdio", "http"] = "stdio",
    *,
    project: str | None = None,
) -> dict[str, Any]:
    """Return a pinned MCP server configuration snippet (opt-in only)."""
    if transport == "http":
        return {
            "mcpServers": {
                "claude-mem": {
                    "type": "http",
                    "url": HOSTED_MCP_URL,
                    "oauth": {
                        "registrationUrl": HOSTED_OAUTH_REGISTER_URL,
                        "pkce": True,
                    },
                }
            }
        }
    if transport != "stdio":
        raise ValueError(f"Unsupported MCP transport: {transport}")

    server_cfg: dict[str, Any] = {
        "command": LOCAL_MCP_COMMAND[0],
        "args": list(LOCAL_MCP_COMMAND[1:]),
    }
    valid = validate_project(project)
    if valid is not None:
        server_cfg["env"] = {"CLAUDE_MEM_PROJECT": valid}
    return {"mcpServers": {"claude-mem": server_cfg}}


def format_writing_observation(
    summary: str,
    *,
    genre: str = "",
    issues: Sequence[str] = (),
    warnings: Sequence[str] = (),
    han_chars: int = 0,
    source: str = "",
) -> tuple[str, str, dict[str, Any]]:
    """Build a concise ``(title, text, metadata)`` payload for writing sessions."""
    genre_label = genre.strip() or "general"
    source_label = source.strip() or "draft"
    title = f"human-writing note ({genre_label}): {source_label}"
    parts: list[str] = [summary.strip()] if summary.strip() else []
    if han_chars > 0:
        parts.append(f"han_chars={han_chars}")
    if issues:
        parts.append("issues=" + "; ".join(str(x).strip() for x in issues if str(x).strip()))
    if warnings:
        parts.append(
            "warnings=" + "; ".join(str(x).strip() for x in warnings if str(x).strip())
        )
    body = " | ".join(parts)
    metadata: dict[str, Any] = {
        "genre": genre_label,
        "source": source_label,
        "han_chars": max(0, int(han_chars)),
        "issue_count": len(list(issues)),
        "warning_count": len(list(warnings)),
    }
    return title, body, metadata


def format_prose_check_observation(
    checker_output: str,
    *,
    source: str = "draft",
    genre: str = "",
) -> tuple[str, str, dict[str, Any]]:
    """Parse ``check_prose.py`` stdout into a ``(title, text, metadata)`` snapshot."""
    han_chars = 0
    issues: list[str] = []
    warnings: list[str] = []
    section = ""
    summary_line = ""
    for raw_line in checker_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("汉字数 "):
            tail = line[4:].strip()
            if tail.isdigit():
                han_chars = int(tail)
            continue
        if line == "需要修改":
            section = "issues"
            continue
        if line == "需要人工判断":
            section = "warnings"
            continue
        if line.startswith("- "):
            item = line[2:].strip()
            if section == "issues":
                issues.append(item)
            elif section == "warnings":
                warnings.append(item)
            continue
        if not summary_line and "翻案句" in line:
            summary_line = line

    summary = summary_line or (
        "clean prose check" if not issues and not warnings else "prose check findings"
    )
    return format_writing_observation(
        summary,
        genre=genre,
        issues=issues,
        warnings=warnings,
        han_chars=han_chars,
        source=source,
    )


class ClaudeMemClient:
    """Hardened, opt-in client for the ``claude-mem`` ``:37777`` local worker."""

    def __init__(self, config: ClaudeMemConfig | None = None) -> None:
        self.config = config if config is not None else ClaudeMemConfig()

    def __repr__(self) -> str:
        return f"ClaudeMemClient(config={self.config!r})"

    def _effective_project(
        self, caller_project: str | None = None
    ) -> tuple[str | None, str | None]:
        if self.config.locked_project == "__INVALID__":
            return None, "invalid_project"
        if self.config.locked_project:
            if (
                caller_project is not None
                and caller_project.strip() != self.config.locked_project
            ):
                return None, "project_mismatch"
            return self.config.locked_project, None

        configured = validate_project(self.config.project)
        if configured is None:
            return None, "invalid_project"
        if caller_project is not None and caller_project.strip() != configured:
            return None, "project_mismatch"
        return configured, None

    def _revalidate_request_target(
        self,
        *,
        include_auth: bool,
    ) -> tuple[str | None, dict[str, str], str | None]:
        if not self.config.enabled:
            return None, {}, "disabled"

        token, token_ok = _validate_token(self.config.token)
        if not token_ok:
            return None, {}, "invalid_token"

        base_url, url_err = validate_worker_url(
            self.config.worker_url,
            allow_remote=self.config.allow_remote,
            has_token=bool(token),
        )
        if url_err is not None or base_url is None:
            return None, {}, url_err or "invalid_worker_url"

        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        if include_auth and token:
            headers["X-Claude-Mem-Token"] = token
            headers["Authorization"] = f"Bearer {token}"
        return base_url, headers, None

    def _request_json(
        self,
        method: str,
        path_and_query: str,
        *,
        body: Mapping[str, Any] | None = None,
        include_auth: bool = True,
    ) -> dict[str, Any]:
        base_url, headers, err = self._revalidate_request_target(
            include_auth=include_auth
        )
        if err is not None or base_url is None:
            return {"ok": False, "offline": False, "error": err or "invalid_config"}

        url = f"{base_url}{path_and_query}"
        payload_bytes: bytes | None = None
        if body is not None:
            payload_bytes = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(
            url,
            data=payload_bytes,
            headers=headers,
            method=method,
        )
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        )
        try:
            with opener.open(req, timeout=self.config.timeout_seconds) as resp:
                status = getattr(resp, "status", 200)
                if isinstance(status, int) and 300 <= status < 400:
                    return {
                        "ok": False,
                        "offline": False,
                        "status": status,
                        "error": "redirect_blocked",
                    }
                return self._decode_response(resp)
        except urllib.error.HTTPError as exc:
            status = exc.code
            if 300 <= status < 400:
                return {
                    "ok": False,
                    "offline": False,
                    "status": status,
                    "error": "redirect_blocked",
                }
            return {
                "ok": False,
                "offline": False,
                "status": status,
                "error": f"http_{status}",
            }
        except http.client.IncompleteRead:
            return {"ok": False, "offline": False, "error": "truncated_response"}
        except http.client.HTTPException:
            return {"ok": False, "offline": False, "error": "http_protocol_error"}
        except (urllib.error.URLError, TimeoutError, OSError):
            return {"ok": False, "offline": True, "error": "worker_offline"}

    def _parse_content_length(self, resp: Any) -> tuple[int | None, str | None]:
        headers = getattr(resp, "headers", None)
        if headers is None:
            return None, None
        if hasattr(headers, "get_all"):
            raw_values = headers.get_all("Content-Length") or []
        else:
            single = headers.get("Content-Length")
            raw_values = [single] if single is not None else []
        if not raw_values:
            return None, None

        parsed_lengths: set[int] = set()
        for raw_cl in raw_values:
            cleaned = str(raw_cl).strip()
            if (
                not cleaned
                or len(cleaned) > 4096
                or not (cleaned.isascii() and cleaned.isdigit())
            ):
                return None, "invalid_content_length"
            normalized = cleaned.lstrip("0") or "0"
            if len(normalized) > 20:
                return None, "invalid_content_length"
            declared_len = int(normalized)
            if declared_len > MAX_RESPONSE_BYTES:
                return None, "response_too_large"
            parsed_lengths.add(declared_len)
        if len(parsed_lengths) > 1:
            return None, "invalid_content_length"
        return next(iter(parsed_lengths)), None

    def _decode_response(self, resp: Any) -> dict[str, Any]:
        status = getattr(resp, "status", 200)
        declared_len, cl_err = self._parse_content_length(resp)
        if cl_err is not None:
            return {"ok": False, "offline": False, "status": status, "error": cl_err}

        raw = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            return {
                "ok": False,
                "offline": False,
                "status": status,
                "error": "response_too_large",
            }
        if declared_len is not None and len(raw) != declared_len:
            return {
                "ok": False,
                "offline": False,
                "status": status,
                "error": "truncated_response",
            }
        if not raw:
            return {"ok": True, "offline": False, "status": status, "data": {}}
        try:
            parsed = json.loads(raw.decode("utf-8"), parse_int=_bounded_parse_int)
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
            return {
                "ok": False,
                "offline": False,
                "status": status,
                "error": "invalid_json",
            }
        if _exceeds_json_depth(parsed, MAX_JSON_DEPTH):
            return {
                "ok": False,
                "offline": False,
                "status": status,
                "error": "invalid_json",
            }
        return {"ok": True, "offline": False, "status": status, "data": parsed}

    # ------------------------------------------------------------------
    # Verified :37777 Routes
    # ------------------------------------------------------------------

    def health(self) -> dict[str, Any]:
        """Call ``GET /api/health`` with zero auth headers."""
        res = self._request_json("GET", "/api/health", include_auth=False)
        if not res["ok"]:
            return res
        data = res["data"]
        if not isinstance(data, Mapping):
            return {
                "ok": False,
                "offline": False,
                "status": res["status"],
                "error": "malformed_response",
            }
        if _is_payload_refusal(data):
            return {
                "ok": False,
                "offline": False,
                "status": res["status"],
                "is_error": True,
                "error": "health_error",
            }
        return {
            "ok": True,
            "offline": False,
            "status": res["status"],
            "health": dict(data),
        }

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        obs_type: str | None = None,
        result_type: str | None = None,
        project: str | None = None,
    ) -> dict[str, Any]:
        """Call ``GET /api/search?format=json`` with strict project isolation."""
        eff_project, proj_err = self._effective_project(project)
        if proj_err is not None or eff_project is None:
            return {
                "ok": False,
                "offline": False,
                "error": proj_err,
                "observations": [],
            }

        trimmed = (query or "").strip()
        if not trimmed:
            return {"ok": True, "offline": False, "empty": True, "observations": []}

        params: dict[str, str] = {
            "format": "json",
            "query": trimmed,
            "project": eff_project,
            "limit": str(max(1, min(limit, 50))),
        }
        if obs_type and obs_type.strip():
            params["obs_type"] = obs_type.strip()
        if result_type and result_type.strip():
            params["type"] = result_type.strip()

        qs = urllib.parse.urlencode(params)
        res = self._request_json("GET", f"/api/search?{qs}", include_auth=True)
        if not res["ok"]:
            return {**res, "observations": []}

        payload = res["data"]
        if _is_payload_refusal(payload):
            return {
                "ok": False,
                "offline": False,
                "is_error": True,
                "error": "search_error",
                "observations": [],
            }

        raw_rows: Sequence[Any] = []
        if isinstance(payload, list):
            raw_rows = payload
        elif isinstance(payload, Mapping):
            candidate = None
            for key in ("observations", "results", "items"):
                if key in payload and payload[key] is not None:
                    candidate = payload[key]
                    break
            if candidate is not None:
                if not isinstance(candidate, list):
                    return {
                        "ok": False,
                        "offline": False,
                        "error": "malformed_response",
                        "observations": [],
                    }
                raw_rows = candidate
        else:
            return {
                "ok": False,
                "offline": False,
                "error": "malformed_response",
                "observations": [],
            }

        rows = filter_project_rows(raw_rows, eff_project)
        return {
            "ok": True,
            "offline": False,
            "project": eff_project,
            "observations": rows,
        }

    def semantic_context(
        self,
        query: str,
        *,
        limit: int = 10,
        project: str | None = None,
    ) -> dict[str, Any]:
        """Query ``POST /api/context/semantic`` for ``>= 20`` code points; fallback otherwise."""
        eff_project, proj_err = self._effective_project(project)
        if proj_err is not None or eff_project is None:
            return {
                "ok": False,
                "offline": False,
                "error": proj_err,
                "context": "",
                "count": 0,
                "observations": [],
                "observation_ids": [],
            }

        trimmed = (query or "").strip()
        if not trimmed:
            return {
                "ok": True,
                "offline": False,
                "empty": True,
                "context": "",
                "count": 0,
                "observations": [],
                "observation_ids": [],
            }

        if len(trimmed) < SEMANTIC_MIN_QUERY_CHARS:
            fallback = self.search(trimmed, limit=limit, project=eff_project)
            obs_ids = [
                oid
                for row in fallback.get("observations", [])
                if (oid := _extract_row_obs_id(row)) is not None
            ]
            return {
                **fallback,
                "fallback": "search",
                "fallback_reason": "query_below_semantic_threshold",
                "context": "",
                "count": len(fallback.get("observations", [])),
                "observation_ids": obs_ids,
            }

        res = self._request_json(
            "POST",
            "/api/context/semantic",
            body={
                "q": trimmed,
                "project": eff_project,
                "limit": max(1, min(limit, 50)),
            },
            include_auth=True,
        )
        if not res["ok"]:
            if res.get("error") in _SECURITY_OR_CONFIG_ERRORS:
                return {
                    **res,
                    "context": "",
                    "count": 0,
                    "observations": [],
                    "observation_ids": [],
                }
            fallback = self.search(trimmed, limit=limit, project=eff_project)
            obs_ids = [
                oid
                for row in fallback.get("observations", [])
                if (oid := _extract_row_obs_id(row)) is not None
            ]
            return {
                **fallback,
                "fallback": "search",
                "fallback_reason": "semantic_endpoint_unavailable",
                "semantic_error": res.get("error"),
                "context": "",
                "count": len(fallback.get("observations", [])),
                "observation_ids": obs_ids,
            }

        payload = res["data"]
        if not isinstance(payload, Mapping):
            return {
                "ok": False,
                "offline": False,
                "error": "malformed_response",
                "context": "",
                "count": 0,
                "observations": [],
                "observation_ids": [],
            }
        if _is_payload_refusal(payload):
            fallback = self.search(trimmed, limit=limit, project=eff_project)
            obs_ids = [
                oid
                for row in fallback.get("observations", [])
                if (oid := _extract_row_obs_id(row)) is not None
            ]
            return {
                **fallback,
                "fallback": "search",
                "fallback_reason": "semantic_endpoint_error",
                "semantic_error": "is_error",
                "context": "",
                "count": len(fallback.get("observations", [])),
                "observation_ids": obs_ids,
            }

        raw_context = payload.get("context")
        context_text = raw_context if isinstance(raw_context, str) else ""
        raw_count = payload.get("count")
        count = (
            raw_count
            if isinstance(raw_count, int) and not isinstance(raw_count, bool)
            else 0
        )
        raw_obs = payload.get("observations")
        rows = (
            filter_project_rows(raw_obs, eff_project)
            if isinstance(raw_obs, list)
            else []
        )
        extracted_ids = _extract_observation_ids(context_text)
        for row in rows:
            row_id = _extract_row_obs_id(row)
            if row_id is not None and row_id not in extracted_ids:
                extracted_ids.append(row_id)

        return {
            "ok": True,
            "offline": False,
            "project": eff_project,
            "context": context_text,
            "count": count,
            "observations": rows,
            "observation_ids": extracted_ids,
        }

    @staticmethod
    def _extract_timeline_payload(
        payload: Any,
        eff_project: str,
    ) -> tuple[list[dict[str, Any]], list[int], str | None]:
        rows: list[dict[str, Any]] = []
        obs_ids: list[int] = []
        if isinstance(payload, str):
            return rows, _extract_observation_ids(payload), None
        if not isinstance(payload, Mapping):
            return rows, obs_ids, "malformed_response"

        raw_obs = payload.get("observations")
        if raw_obs is None:
            raw_obs = payload.get("items")
        if raw_obs is not None:
            if not isinstance(raw_obs, list):
                return [], [], "malformed_response"
            rows = filter_project_rows(raw_obs, eff_project)
            for row in rows:
                row_id = _extract_row_obs_id(row)
                if row_id is not None and row_id not in obs_ids:
                    obs_ids.append(row_id)
        for text_chunk in _iter_timeline_texts(payload):
            for oid in _extract_observation_ids(text_chunk):
                if oid not in obs_ids:
                    obs_ids.append(oid)
        return rows, obs_ids, None

    def timeline(
        self,
        *,
        anchor: int | None = None,
        query: str | None = None,
        depth_before: int = 3,
        depth_after: int = 3,
        project: str | None = None,
    ) -> dict[str, Any]:
        """Call ``GET /api/timeline`` enforcing ``anchor`` XOR ``query``."""
        eff_project, proj_err = self._effective_project(project)
        if proj_err is not None or eff_project is None:
            return {
                "ok": False,
                "offline": False,
                "error": proj_err,
                "observations": [],
                "observation_ids": [],
            }

        has_anchor = anchor is not None
        if has_anchor and (
            isinstance(anchor, bool) or not isinstance(anchor, int) or anchor <= 0
        ):
            return {
                "ok": False,
                "offline": False,
                "error": "invalid_anchor",
                "observations": [],
                "observation_ids": [],
            }
        trimmed_query = (query or "").strip() if query is not None else ""
        if has_anchor == bool(trimmed_query):
            return {
                "ok": False,
                "offline": False,
                "error": "anchor_xor_query_required",
                "observations": [],
                "observation_ids": [],
            }

        params: dict[str, str] = {
            "project": eff_project,
            "depth_before": str(max(0, min(depth_before, 20))),
            "depth_after": str(max(0, min(depth_after, 20))),
        }
        if has_anchor and anchor is not None:
            params["anchor"] = str(anchor)
        else:
            params["query"] = trimmed_query

        qs = urllib.parse.urlencode(params)
        res = self._request_json("GET", f"/api/timeline?{qs}", include_auth=True)
        if not res["ok"]:
            return {**res, "observations": [], "observation_ids": []}

        payload = res["data"]
        if _is_payload_refusal(payload):
            return {
                "ok": False,
                "offline": False,
                "is_error": True,
                "error": "timeline_error",
                "observations": [],
                "observation_ids": [],
            }

        rows, obs_ids, shape_err = self._extract_timeline_payload(payload, eff_project)
        if shape_err is not None:
            return {
                "ok": False,
                "offline": False,
                "error": shape_err,
                "observations": [],
                "observation_ids": [],
            }
        return {
            "ok": True,
            "offline": False,
            "project": eff_project,
            "observations": rows,
            "observation_ids": obs_ids,
        }

    def get_observations(
        self,
        ids: Sequence[int],
        *,
        project: str | None = None,
    ) -> dict[str, Any]:
        """Call ``POST /api/observations/batch`` with ``countAccess: false``."""
        eff_project, proj_err = self._effective_project(project)
        if proj_err is not None or eff_project is None:
            return {
                "ok": False,
                "offline": False,
                "error": proj_err,
                "observations": [],
            }

        clean_ids = [
            i for i in ids if isinstance(i, int) and not isinstance(i, bool) and i > 0
        ]
        if not clean_ids:
            return {"ok": True, "offline": False, "empty": True, "observations": []}

        res = self._request_json(
            "POST",
            "/api/observations/batch",
            body={"ids": clean_ids, "project": eff_project, "countAccess": False},
            include_auth=True,
        )
        if not res["ok"]:
            return {**res, "observations": []}

        payload = res["data"]
        if _is_payload_refusal(payload):
            return {
                "ok": False,
                "offline": False,
                "is_error": True,
                "error": "batch_error",
                "observations": [],
            }

        raw_rows: Sequence[Any] = []
        if isinstance(payload, list):
            raw_rows = payload
        elif isinstance(payload, Mapping):
            candidate = None
            for key in ("observations", "items", "results"):
                if key in payload and payload[key] is not None:
                    candidate = payload[key]
                    break
            if candidate is not None:
                if not isinstance(candidate, list):
                    return {
                        "ok": False,
                        "offline": False,
                        "error": "malformed_response",
                        "observations": [],
                    }
                raw_rows = candidate
        else:
            return {
                "ok": False,
                "offline": False,
                "error": "malformed_response",
                "observations": [],
            }

        requested_set = set(clean_ids)
        rows = [
            row
            for row in filter_project_rows(raw_rows, eff_project)
            if (rid := _extract_row_obs_id(row)) is not None and rid in requested_set
        ]
        return {
            "ok": True,
            "offline": False,
            "project": eff_project,
            "observations": rows,
        }

    def _prepare_save_body(
        self,
        text: str,
        title: str,
        obs_type: str,
        metadata: Mapping[str, Any] | None,
        eff_project: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        clean_text, text_res = _scrub_and_redact_text(
            text or "",
            max_scan_chars=self.config.max_scan_chars,
            max_scan_ops=self.config.max_scan_ops,
            max_passes=self.config.max_scrub_passes,
        )
        if text_res.truncated or text_res.pass_exhausted:
            return None, {
                "ok": False,
                "saved": False,
                "offline": False,
                "truncated": text_res.truncated,
                "pass_exhausted": text_res.pass_exhausted,
                "error": "private_scan_refused",
            }
        if not clean_text.strip():
            return None, {
                "ok": False,
                "saved": False,
                "offline": False,
                "error": "empty_after_redaction",
            }

        clean_title, title_res = _scrub_and_redact_text(
            title or "",
            max_scan_chars=self.config.max_scan_chars,
            max_scan_ops=self.config.max_scan_ops,
            max_passes=self.config.max_scrub_passes,
        )
        clean_obs_type, obs_type_res = _scrub_and_redact_text(
            obs_type or "",
            max_scan_chars=self.config.max_scan_chars,
            max_scan_ops=self.config.max_scan_ops,
            max_passes=self.config.max_scrub_passes,
        )
        clean_meta, meta_truncated, meta_pass_exhausted = _redact_metadata_detailed(
            metadata,
            max_scan_chars=self.config.max_scan_chars,
            max_scan_ops=self.config.max_scan_ops,
            max_passes=self.config.max_scrub_passes,
        )
        if (
            title_res.truncated
            or title_res.pass_exhausted
            or obs_type_res.truncated
            or obs_type_res.pass_exhausted
            or meta_truncated
            or meta_pass_exhausted
        ):
            return None, {
                "ok": False,
                "saved": False,
                "offline": False,
                "truncated": (
                    title_res.truncated or obs_type_res.truncated or meta_truncated
                ),
                "pass_exhausted": (
                    title_res.pass_exhausted
                    or obs_type_res.pass_exhausted
                    or meta_pass_exhausted
                ),
                "error": "private_scan_refused",
            }

        body: dict[str, Any] = {
            "text": clean_text.strip(),
            "title": clean_title.strip(),
            "type": clean_obs_type.strip() or "discovery",
            "project": eff_project,
        }
        if clean_meta:
            body["metadata"] = clean_meta
        return body, None

    def save_memory(
        self,
        text: str,
        *,
        title: str = "",
        obs_type: str = "discovery",
        metadata: Mapping[str, Any] | None = None,
        project: str | None = None,
    ) -> dict[str, Any]:
        """Opt-in ``POST /api/memory/save`` with pre-flight scrubbing and redaction."""
        if not self.config.enabled:
            return {"ok": False, "saved": False, "offline": False, "error": "disabled"}
        if not self.config.allow_save:
            return {
                "ok": False,
                "saved": False,
                "offline": False,
                "error": "save_disabled",
            }

        eff_project, proj_err = self._effective_project(project)
        if proj_err is not None or eff_project is None:
            return {"ok": False, "saved": False, "offline": False, "error": proj_err}

        body, prep_err = self._prepare_save_body(
            text, title, obs_type, metadata, eff_project
        )
        if prep_err is not None or body is None:
            return prep_err or {
                "ok": False,
                "saved": False,
                "offline": False,
                "error": "invalid_payload",
            }

        res = self._request_json(
            "POST", "/api/memory/save", body=body, include_auth=True
        )
        return self._interpret_save_response(res, eff_project)

    @staticmethod
    def _interpret_save_response(
        res: dict[str, Any], eff_project: str
    ) -> dict[str, Any]:
        if not res["ok"]:
            return {**res, "saved": False}

        payload = res["data"]
        if not isinstance(payload, Mapping):
            return {
                "ok": False,
                "saved": False,
                "offline": False,
                "status": res["status"],
                "error": "malformed_response",
            }
        refused = (
            payload.get("success") is False
            or payload.get("saved") is False
            or payload.get("ok") is False
            or payload.get("isError") is True
        )
        if refused:
            return {
                "ok": False,
                "saved": False,
                "offline": False,
                "status": res["status"],
                "error": str(payload.get("error") or "save_refused"),
            }
        return {
            "ok": True,
            "saved": True,
            "offline": False,
            "status": res["status"],
            "project": eff_project,
            "response": dict(payload),
        }

    def recall(
        self,
        query: str,
        *,
        limit: int = 5,
        depth_before: int = 2,
        depth_after: int = 2,
        project: str | None = None,
    ) -> dict[str, Any]:
        """Run 3-step progressive disclosure (semantic/search -> timeline -> batch)."""
        sem = self.semantic_context(query, limit=limit, project=project)
        if not sem.get("ok"):
            return sem

        ids: list[int] = list(sem.get("observation_ids", []))
        if not ids:
            tl = self.timeline(
                query=query,
                depth_before=depth_before,
                depth_after=depth_after,
                project=project,
            )
            if tl.get("ok"):
                ids = list(tl.get("observation_ids", []))

        if not ids:
            return {
                "ok": True,
                "offline": False,
                "context": sem.get("context", ""),
                "observations": sem.get("observations", []),
            }

        batch = self.get_observations(ids[:limit], project=project)
        if not batch.get("ok"):
            return {**batch, "context": sem.get("context", "")}
        return {
            "ok": True,
            "offline": False,
            "context": sem.get("context", ""),
            "observations": batch.get("observations", []),
        }

    def record_writing_note(
        self,
        summary: str,
        *,
        genre: str = "",
        issues: Sequence[str] = (),
        warnings: Sequence[str] = (),
        han_chars: int = 0,
        source: str = "",
        project: str | None = None,
    ) -> dict[str, Any]:
        """Opt-in helper to save a sanitized writing-session note."""
        title, text, metadata = format_writing_observation(
            summary,
            genre=genre,
            issues=issues,
            warnings=warnings,
            han_chars=han_chars,
            source=source,
        )
        return self.save_memory(
            text,
            title=title,
            obs_type="discovery",
            metadata=metadata,
            project=project,
        )

    def record_prose_check(
        self,
        checker_output: str,
        *,
        source: str = "draft",
        genre: str = "",
        project: str | None = None,
    ) -> dict[str, Any]:
        """Opt-in helper to save a sanitized ``check_prose.py`` summary."""
        title, text, metadata = format_prose_check_observation(
            checker_output,
            source=source,
            genre=genre,
        )
        return self.save_memory(
            text,
            title=title,
            obs_type="discovery",
            metadata=metadata,
            project=project,
        )
