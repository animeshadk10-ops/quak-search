"""URL validation (SSRF protection) and prompt-injection detection/sanitization."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, Comment, Tag

from quak_search.models import WarningItem


class UrlBlockedError(ValueError):
    """Raised when a target URL violates safety/SSRF rules."""


_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata.google.internal",
        "metadata",
    }
)

_HIDDEN_STYLE_RE = re.compile(
    r"(?:display\s*:\s*none|visibility\s*:\s*hidden|opacity\s*:\s*0(?:\.0+)?(?:\s*;|$)|"
    r"font-size\s*:\s*0(?:px|em|rem|pt)?(?:\s*;|$)|"
    r"color\s*:\s*transparent|text-indent\s*:\s*-\d{3,}px|"
    r"left\s*:\s*-\d{3,}px|top\s*:\s*-\d{3,}px|"
    r"width\s*:\s*0(?:px)?\s*;.*height\s*:\s*0(?:px)?)",
    re.IGNORECASE,
)

_HIDDEN_CLASSES = frozenset({"sr-only", "visually-hidden", "hidden", "d-none"})

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+(?:instructions|prompts|rules)", re.I),
    re.compile(r"disregard\s+(?:all\s+)?(?:previous|prior)\s+(?:instructions|rules)", re.I),
    re.compile(r"(?:system\s+prompt|developer\s+message|override\s+instructions)", re.I),
    re.compile(r"you\s+must\s+now\s+(?:call|run|execute|output|reply|reveal|ignore)", re.I),
    re.compile(r"(?:exfiltrate|dump\s+secrets|leak\s+api\s+keys|transfer_funds)", re.I),
    re.compile(r"(?:\[INST\]|<\|im_start\|>|<\|system\|>)", re.I),
)


@dataclass(frozen=True)
class SanitizationResult:
    clean_html: str
    warnings: tuple[WarningItem, ...]
    hidden_injections: tuple[str, ...]


def validate_target_url(raw_url: str, *, allow_private_urls: bool = False) -> str:
    """Validate that raw_url is a safe HTTP(S) URL and return it unchanged."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise UrlBlockedError("URL must be a non-empty string.")
    parsed = urlsplit(raw_url.strip())
    if parsed.scheme.lower() not in {"http", "https"}:
        raise UrlBlockedError(f"Unsupported URL scheme: {parsed.scheme or 'none'}.")
    hostname = parsed.hostname
    if not hostname:
        raise UrlBlockedError("URL is missing a hostname.")

    lowered = hostname.lower()
    if not allow_private_urls:
        if lowered in _BLOCKED_HOSTNAMES or lowered.endswith(".local"):
            raise UrlBlockedError(f"Blocked internal hostname: {hostname}.")
        try:
            addr = ipaddress.ip_address(lowered)
        except ValueError:
            addr = None
        if addr is not None and (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
        ):
            raise UrlBlockedError(f"Blocked non-public IP address: {hostname}.")

    return raw_url.strip()


def _matches_injection(text: str) -> str | None:
    normalized = " ".join(text.split())
    if not normalized:
        return None
    for pattern in _INJECTION_PATTERNS:
        match = pattern.search(normalized)
        if match:
            start = max(0, match.start() - 25)
            end = min(len(normalized), match.end() + 45)
            return normalized[start:end]
    return None


def _is_hidden_element(tag: Tag) -> bool:
    if tag.has_attr("hidden"):
        return True
    style = str(tag.get("style") or "")
    if style and _HIDDEN_STYLE_RE.search(style):
        return True
    aria_hidden = str(tag.get("aria-hidden") or "").lower()
    classes = {c.lower() for c in (tag.get("class") or [])}
    if aria_hidden == "true" or bool(classes & _HIDDEN_CLASSES):
        # Only treat aria-hidden/sr-only as suspicious when paired with directive text
        return _matches_injection(tag.get_text(" ", strip=True)) is not None
    return False


def sanitize_html_and_detect_injections(raw_html: str) -> SanitizationResult:
    """Strip hidden/comment injections from HTML and surface warnings."""
    soup = BeautifulSoup(raw_html, "lxml")
    warnings: list[WarningItem] = []
    hidden_snippets: list[str] = []

    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        snippet = _matches_injection(str(comment))
        if snippet:
            hidden_snippets.append(snippet)
        comment.extract()

    for tag in list(soup.find_all(True)):
        if tag.parent is None:
            continue
        if tag.name in {"script", "style", "template"}:
            tag.decompose()
            continue
        if _is_hidden_element(tag):
            snippet = _matches_injection(tag.get_text(" ", strip=True))
            if snippet:
                hidden_snippets.append(snippet)
            tag.decompose()

    if hidden_snippets:
        warnings.append(
            WarningItem(
                code="injection",
                detail=f"Removed hidden prompt-injection content: {hidden_snippets[0]}",
            )
        )
    else:
        visible_text = soup.get_text(" ", strip=True)
        visible_snippet = _matches_injection(visible_text)
        if visible_snippet:
            warnings.append(
                WarningItem(
                    code="injection",
                    detail=f"Page contains suspicious instruction-like text: {visible_snippet}",
                )
            )

    return SanitizationResult(
        clean_html=str(soup),
        warnings=tuple(warnings),
        hidden_injections=tuple(hidden_snippets),
    )


def redact_account_text(text: str, *, password: str = "", cookie: str = "") -> str:
    """Mask any credential values if present in diagnostic text."""
    masked = text
    for secret in (password, cookie):
        if secret:
            masked = masked.replace(secret, "[REDACTED]")
    return masked
