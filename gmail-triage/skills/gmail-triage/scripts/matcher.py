"""Deterministic email metadata parser and rule matching engine.

Never downloads email attachments — inspects message headers, MIME part
metadata (attachment filenames, MIME types, attachment IDs), labels, and
inline plain-text body only.
"""

from __future__ import annotations

import base64
import datetime
import email.header
import email.utils
import fnmatch
import html
import re
from dataclasses import dataclass, field
from typing import Any

from config import TriageRule


@dataclass
class AttachmentMeta:
    filename: str
    mime_type: str
    attachment_id: str
    size: int = 0


@dataclass
class EmailMessage:
    id: str
    thread_id: str
    from_header: str = ""
    to_header: str = ""
    cc_header: str = ""
    subject: str = ""
    date_header: str = ""
    internal_date_ms: int = 0
    label_ids: list[str] = field(default_factory=list)
    label_names: list[str] = field(default_factory=list)
    snippet: str = ""
    body_text: str = ""
    attachments: list[AttachmentMeta] = field(default_factory=list)

    @property
    def has_attachment(self) -> bool:
        return len(self.attachments) > 0

    @property
    def received_iso(self) -> str:
        if self.internal_date_ms:
            try:
                dt = datetime.datetime.fromtimestamp(
                    self.internal_date_ms / 1000.0, tz=datetime.timezone.utc
                ).astimezone()
                return dt.strftime("%Y-%m-%d %H:%M:%S %Z")
            except (ValueError, OSError):
                pass
        return self.date_header or "unknown"


def decode_mime_header(value: str) -> str:
    if not value or "=?" not in value:
        return value
    chunks: list[str] = []
    for part, charset in email.header.decode_header(value):
        if isinstance(part, bytes):
            chunks.append(part.decode(charset or "utf-8", errors="replace"))
        else:
            chunks.append(part)
    return "".join(chunks)


def _decode_b64url(data: str) -> str:
    if not data:
        return ""
    padded = data + "=" * (-len(data) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii")).decode(
            "utf-8", errors="replace"
        )
    except Exception:
        return ""


def _strip_html(raw_html: str) -> str:
    cleaned = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", raw_html)
    cleaned = re.sub(r"(?i)<br\s*/?>", "\n", cleaned)
    cleaned = re.sub(r"(?i)</(p|div|li|tr|h[1-6])>", "\n", cleaned)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _extract_parts(
    payload: dict[str, Any],
) -> tuple[list[AttachmentMeta], list[str], list[str]]:
    attachments: list[AttachmentMeta] = []
    plain_chunks: list[str] = []
    html_chunks: list[str] = []

    def walk(part: dict[str, Any]) -> None:
        filename = decode_mime_header(str(part.get("filename") or "").strip())
        mime_type = str(part.get("mimeType") or "").lower()
        body = part.get("body") or {}
        att_id = body.get("attachmentId")
        size = int(body.get("size") or 0)

        headers = {
            str(h.get("name") or "").lower(): str(h.get("value") or "")
            for h in (part.get("headers") or [])
            if isinstance(h, dict)
        }
        disposition = headers.get("content-disposition", "").lower()

        is_attachment = bool(att_id) or (
            bool(filename) and ("attachment" in disposition or not mime_type.startswith("text/"))
        )
        if is_attachment:
            attachments.append(
                AttachmentMeta(
                    filename=filename or "unnamed_attachment",
                    mime_type=mime_type or "application/octet-stream",
                    attachment_id=str(att_id or ""),
                    size=size,
                )
            )
        elif body.get("data"):
            decoded = _decode_b64url(str(body["data"]))
            if mime_type == "text/plain":
                plain_chunks.append(decoded)
            elif mime_type == "text/html":
                html_chunks.append(decoded)

        for sub in part.get("parts") or []:
            if isinstance(sub, dict):
                walk(sub)

    walk(payload)
    return attachments, plain_chunks, html_chunks


def parse_gmail_message(
    raw: dict[str, Any], label_id_to_name: dict[str, str] | None = None
) -> EmailMessage:
    """Convert raw `gmail readonly get --json` payload into an EmailMessage."""
    payload = raw.get("payload") or {}
    headers: dict[str, str] = {}
    for h in payload.get("headers") or []:
        if isinstance(h, dict):
            name = str(h.get("name") or "").lower()
            if name and name not in headers:
                headers[name] = decode_mime_header(str(h.get("value") or ""))

    attachments, plain_chunks, html_chunks = _extract_parts(payload)
    if plain_chunks:
        body_text = "\n\n".join(c.strip() for c in plain_chunks if c.strip())
    elif html_chunks:
        body_text = _strip_html("\n".join(html_chunks))
    else:
        body_text = str(raw.get("snippet") or "")

    label_ids = [str(x) for x in (raw.get("labelIds") or [])]
    id_map = label_id_to_name or {}
    label_names = [id_map.get(lid, lid) for lid in label_ids]

    internal_ms = 0
    try:
        internal_ms = int(raw.get("internalDate") or 0)
    except (ValueError, TypeError):
        internal_ms = 0

    return EmailMessage(
        id=str(raw.get("id") or ""),
        thread_id=str(raw.get("threadId") or ""),
        from_header=headers.get("from", ""),
        to_header=headers.get("to", ""),
        cc_header=headers.get("cc", ""),
        subject=headers.get("subject", ""),
        date_header=headers.get("date", ""),
        internal_date_ms=internal_ms,
        label_ids=label_ids,
        label_names=label_names,
        snippet=str(raw.get("snippet") or ""),
        body_text=body_text,
        attachments=attachments,
    )


def _extract_email_addresses(header_value: str) -> list[str]:
    if not header_value:
        return []
    addrs = [addr for _, addr in email.utils.getaddresses([header_value]) if addr]
    return addrs


def pattern_matches(pattern: str, text: str, *, also_check: list[str] | None = None) -> bool:
    """Match a pattern against text using regex, glob, or case-insensitive substring.

    Pattern syntax:
      - `/regex/flags` (e.g. `/invoice #\\d+/i`) -> regex search (flags: i, m, s, x)
      - `regex:<expr>` -> case-insensitive Unicode regex search
      - `glob:<pattern>` or contains `*` / `?` -> case-insensitive glob match
      - plain string -> case-insensitive substring match
    """
    candidates = [text]
    if also_check:
        candidates.extend(also_check)

    raw = pattern.strip()
    if not raw:
        return False

    # Explicit regex: prefix
    if raw.startswith("regex:"):
        compiled = re.compile(raw[len("regex:") :], re.IGNORECASE | re.UNICODE)
        return any(bool(compiled.search(c)) for c in candidates)

    # /pattern/flags syntax
    if len(raw) >= 2 and raw.startswith("/"):
        last_slash = raw.rfind("/")
        if last_slash > 0:
            expr = raw[1:last_slash]
            flag_str = raw[last_slash + 1 :]
            if all(ch in "imsx" for ch in flag_str):
                flags = re.UNICODE
                if "i" in flag_str:
                    flags |= re.IGNORECASE
                if "m" in flag_str:
                    flags |= re.MULTILINE
                if "s" in flag_str:
                    flags |= re.DOTALL
                if "x" in flag_str:
                    flags |= re.VERBOSE
                compiled = re.compile(expr, flags)
                return any(bool(compiled.search(c)) for c in candidates)

    # Glob syntax
    if raw.startswith("glob:"):
        glob_pat = raw[len("glob:") :].lower()
        return any(fnmatch.fnmatchcase(c.lower(), glob_pat) for c in candidates)

    if "*" in raw or "?" in raw:
        glob_pat = raw.lower()
        return any(fnmatch.fnmatchcase(c.lower(), glob_pat) for c in candidates)

    # Default: case-insensitive substring
    needle = raw.lower()
    return any(needle in c.lower() for c in candidates)


def match_rule(msg: EmailMessage, rule: TriageRule) -> tuple[bool, list[str]]:
    """Evaluate a single TriageRule against an EmailMessage.

    All specified criteria in `rule.match` are ANDed; multiple values inside a
    criterion list are ORed.
    """
    if not rule.enabled:
        return False, []

    m = rule.match
    reasons: list[str] = []

    if m.from_patterns:
        addrs = _extract_email_addresses(msg.from_header)
        hit = next(
            (p for p in m.from_patterns if pattern_matches(p, msg.from_header, also_check=addrs)),
            None,
        )
        if not hit:
            return False, []
        reasons.append(f"from~={hit}")

    if m.to_patterns:
        addrs = _extract_email_addresses(msg.to_header)
        hit = next(
            (p for p in m.to_patterns if pattern_matches(p, msg.to_header, also_check=addrs)),
            None,
        )
        if not hit:
            return False, []
        reasons.append(f"to~={hit}")

    if m.cc_patterns:
        addrs = _extract_email_addresses(msg.cc_header)
        hit = next(
            (p for p in m.cc_patterns if pattern_matches(p, msg.cc_header, also_check=addrs)),
            None,
        )
        if not hit:
            return False, []
        reasons.append(f"cc~={hit}")

    if m.subject_patterns:
        hit = next((p for p in m.subject_patterns if pattern_matches(p, msg.subject)), None)
        if not hit:
            return False, []
        reasons.append(f"subject~={hit}")

    if m.has_attachment is not None:
        if msg.has_attachment != m.has_attachment:
            return False, []
        reasons.append(f"has_attachment={m.has_attachment}")

    if m.attachment_filename:
        filenames = [a.filename for a in msg.attachments]
        if not filenames:
            return False, []
        hit = next(
            (
                p
                for p in m.attachment_filename
                if any(pattern_matches(p, fn) for fn in filenames)
            ),
            None,
        )
        if not hit:
            return False, []
        reasons.append(f"attachment_filename~={hit}")

    msg_labels_lower = {x.lower() for x in [*msg.label_ids, *msg.label_names]}

    if m.has_label:
        hit = next((lbl for lbl in m.has_label if lbl.lower() in msg_labels_lower), None)
        if not hit:
            return False, []
        reasons.append(f"has_label={hit}")

    if m.exclude_label:
        for lbl in m.exclude_label:
            if lbl.lower() in msg_labels_lower:
                return False, []
        reasons.append("exclude_label=ok")

    if m.body_regex:
        haystack = f"{msg.body_text}\n{msg.snippet}"
        hit = next(
            (
                rx
                for rx in m.body_regex
                if re.search(rx, haystack, re.IGNORECASE | re.UNICODE)
            ),
            None,
        )
        if not hit:
            return False, []
        reasons.append(f"body_regex~={hit}")

    return True, reasons


def evaluate_message(
    msg: EmailMessage, rules: list[TriageRule], match_policy: str = "first"
) -> list[tuple[TriageRule, list[str]]]:
    """Return ordered list of `(rule, reasons)` that match `msg`."""
    ordered = sorted(
        enumerate(rules),
        key=lambda pair: (pair[1].priority, pair[0]),
    )
    matches: list[tuple[TriageRule, list[str]]] = []
    for _, rule in ordered:
        matched, reasons = match_rule(msg, rule)
        if matched:
            matches.append((rule, reasons))
            if match_policy == "first" and not rule.continue_matching:
                break
    return matches
