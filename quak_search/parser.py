"""HTML, Table, Chart/SVG, and PDF parser producing addressable slices."""

from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass
from typing import Iterable

import pdfplumber
import tiktoken
from bs4 import BeautifulSoup, Tag

from quak_search.models import SliceKind, WarningItem
from quak_search.security import sanitize_html_and_detect_injections

MAX_SLICES = 200
MAX_SECTION_TOKENS = 900

try:
    _ENCODING = tiktoken.get_encoding("cl100k_base")
except Exception:  # pragma: no cover - offline fallback
    _ENCODING = None

_ISO_DATE_RE = re.compile(r"(?<!\d)(19\d{2}|20\d{2})-(\d{2})-(\d{2})(?!\d)")
_MONTH_DATE_RE = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|November|December|"
    r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\s+(\d{1,2}),?\s+(19\d{2}|20\d{2})\b",
    re.I,
)
_MONTHS = {
    "jan": "01", "january": "01", "feb": "02", "february": "02",
    "mar": "03", "march": "03", "apr": "04", "april": "04",
    "may": "05", "jun": "06", "june": "06", "jul": "07", "july": "07",
    "aug": "08", "august": "08", "sep": "09", "sept": "09", "september": "09",
    "oct": "10", "october": "10", "nov": "11", "november": "11",
    "dec": "12", "december": "12",
}
_OUTDATED_RE = re.compile(
    r"\b(?:deprecated|archived|superseded|no longer maintained|outdated version|legacy docs|end of life)\b",
    re.I,
)
_LOGIN_TEXT_RE = re.compile(
    r"\b(?:sign in to continue|log in to view|login required|authentication required|members only|please log in)\b",
    re.I,
)
_SPA_EMPTY_ROOT_RE = re.compile(
    r'<div[^>]+id=["\'](?:root|app|__next)["\'][^>]*>\s*</div>',
    re.I,
)
_SLUG_RE = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class ParsedSlice:
    slice_id: str
    kind: SliceKind
    title: str
    content: str
    tokens: int
    score: float = 0.0


@dataclass(frozen=True)
class PageDocument:
    url: str
    title: str
    date: str | None
    slices: tuple[ParsedSlice, ...]
    warnings: tuple[WarningItem, ...]


def count_tokens(text: str) -> int:
    """Count tokens accurately using tiktoken with deterministic fallback."""
    if not text:
        return 0
    if _ENCODING is not None:
        return len(_ENCODING.encode(text))
    return max(1, len(text) // 4)


def parse_date_string(raw: str | None) -> str | None:
    """Normalize common date strings to YYYY-MM-DD if valid."""
    if not raw:
        return None
    iso_match = _ISO_DATE_RE.search(raw)
    if iso_match:
        year, month, day = iso_match.groups()
        if 1 <= int(month) <= 12 and 1 <= int(day) <= 31:
            return f"{year}-{month}-{day}"
    month_match = _MONTH_DATE_RE.search(raw)
    if month_match:
        month_name, day_str, year = month_match.groups()
        month_num = _MONTHS.get(month_name.lower())
        day_num = int(day_str)
        if month_num and 1 <= day_num <= 31:
            return f"{year}-{month_num}-{day_num:02d}"
    return None


def needs_js_render(html_text: str) -> bool:
    """Detect client-rendered SPA shells that need headless JS execution."""
    if not html_text:
        return False
    soup = BeautifulSoup(html_text, "lxml")
    has_scripts = len(soup.find_all("script")) > 0
    noscript_text = " ".join(ns.get_text(" ", strip=True) for ns in soup.find_all("noscript")).lower()
    if has_scripts and "javascript" in noscript_text:
        return True
    for tag in soup.find_all(["script", "style", "noscript"]):
        tag.decompose()
    visible = " ".join(soup.get_text(" ", strip=True).split())
    if _SPA_EMPTY_ROOT_RE.search(html_text) and len(visible) < 120:
        return True
    if has_scripts and len(visible) < 60:
        return True
    return False


def _extract_date_from_soup(soup: BeautifulSoup) -> str | None:
    meta_keys = (
        ("property", "article:modified_time"),
        ("property", "article:published_time"),
        ("property", "og:updated_time"),
        ("name", "last-modified"),
        ("name", "date"),
        ("name", "pubdate"),
        ("name", "dc.date"),
        ("itemprop", "dateModified"),
        ("itemprop", "datePublished"),
    )
    for attr, key in meta_keys:
        tag = soup.find("meta", attrs={attr: re.compile(f"^{re.escape(key)}$", re.I)})
        if tag and tag.get("content"):
            parsed = parse_date_string(str(tag["content"]))
            if parsed:
                return parsed

    for ld_script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw_json = ld_script.string or ld_script.get_text()
        if not raw_json:
            continue
        try:
            payload = json.loads(raw_json)
        except json.JSONDecodeError:
            continue
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            if isinstance(item, dict):
                for field in ("dateModified", "datePublished"):
                    parsed = parse_date_string(str(item.get(field) or ""))
                    if parsed:
                        return parsed

    for time_tag in soup.find_all("time"):
        parsed = parse_date_string(str(time_tag.get("datetime") or time_tag.get_text(" ", strip=True)))
        if parsed:
            return parsed

    head_text = soup.get_text(" ", strip=True)[:1500]
    return parse_date_string(head_text)


def _slugify(text: str, prefix: str, used: set[str]) -> str:
    base = _SLUG_RE.sub("-", text.lower()).strip("-")[:120] or prefix
    candidate = base
    idx = 2
    while candidate in used:
        suffix = f"-{idx}"
        candidate = f"{base[: 190 - len(suffix)]}{suffix}"
        idx += 1
    used.add(candidate)
    return candidate


def _format_table_markdown(table: Tag) -> tuple[str, str]:
    caption_tag = table.find("caption")
    title = caption_tag.get_text(" ", strip=True) if caption_tag else ""
    rows: list[list[str]] = []
    for tr in table.find_all("tr"):
        cells = tr.find_all(["th", "td"])
        if not cells:
            continue
        row: list[str] = []
        for cell in cells:
            text = " ".join(cell.get_text(" ", strip=True).split()).replace("|", "\\|")
            colspan = int(cell.get("colspan") or 1)
            row.append(text)
            for _ in range(max(0, min(colspan, 10) - 1)):
                row.append("")
        if any(row):
            rows.append(row)
    if not rows:
        return title, ""
    width = max(len(r) for r in rows)
    normalized = [r + [""] * (width - len(r)) for r in rows]
    header = normalized[0]
    if not title:
        title = " | ".join(c for c in header if c)[:100] or "Data table"
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join("---" for _ in header) + " |",
    ]
    for r in normalized[1:]:
        lines.append("| " + " | ".join(r) + " |")
    return title, "\n".join(lines)


def _extract_chart_text(tag: Tag) -> tuple[str, str]:
    caption = ""
    if tag.name == "figure":
        figcap = tag.find("figcaption")
        if figcap:
            caption = " ".join(figcap.get_text(" ", strip=True).split())
    svg_texts = [
        " ".join(t.get_text(" ", strip=True).split())
        for t in tag.find_all("text")
        if t.get_text(strip=True)
    ]
    aria = str(tag.get("aria-label") or tag.get("title") or "").strip()
    img_alts = [str(img.get("alt") or "").strip() for img in tag.find_all("img") if img.get("alt")]
    data_attrs = [
        f"{k}={v}"
        for k, v in tag.attrs.items()
        if str(k).startswith("data-") and isinstance(v, str) and len(v) < 500
    ]
    parts = [p for p in [caption, aria, *img_alts, " | ".join(svg_texts), " ".join(data_attrs)] if p]
    title = caption or aria or (img_alts[0] if img_alts else "Chart")
    return title[:120], "\n".join(parts)


def _score_slice(title: str, content: str, kind: SliceKind, query_terms: list[str]) -> float:
    if not query_terms:
        return 0.0
    title_l = title.lower()
    body_l = content.lower()
    score = 0.0
    for term in query_terms:
        weight = 2.0 if term.isdigit() else 1.0
        if term in title_l:
            score += 3.0 * weight
        if term in body_l:
            score += 1.5 * weight
    if kind == "table" and any(k in query_terms for k in ("table", "total", "millions", "percent", "count", "medals", "goals", "price", "assets", "plan")):
        score += 1.0
    return score


def _build_section_slices(
    title: str,
    lines: list[str],
    used_ids: set[str],
    query_terms: list[str],
) -> list[ParsedSlice]:
    body = "\n\n".join(lines).strip()
    if not body:
        return []
    tokens = count_tokens(body)
    if tokens <= MAX_SECTION_TOKENS:
        sid = _slugify(title, "section", used_ids)
        return [
            ParsedSlice(
                slice_id=sid,
                kind="section",
                title=title,
                content=body,
                tokens=tokens,
                score=_score_slice(title, body, "section", query_terms),
            )
        ]

    chunks: list[ParsedSlice] = []
    buf: list[str] = []
    buf_tokens = 0
    part = 1
    for line in lines:
        ltok = count_tokens(line)
        if buf and buf_tokens + ltok > MAX_SECTION_TOKENS:
            text_chunk = "\n\n".join(buf)
            part_title = f"{title} (part {part})"
            chunks.append(
                ParsedSlice(
                    slice_id=_slugify(part_title, "section", used_ids),
                    kind="section",
                    title=part_title,
                    content=text_chunk,
                    tokens=count_tokens(text_chunk),
                    score=_score_slice(part_title, text_chunk, "section", query_terms),
                )
            )
            buf = [line]
            buf_tokens = ltok
            part += 1
        else:
            buf.append(line)
            buf_tokens += ltok
    if buf:
        text_chunk = "\n\n".join(buf)
        part_title = f"{title} (part {part})" if part > 1 else title
        chunks.append(
            ParsedSlice(
                slice_id=_slugify(part_title, "section", used_ids),
                kind="section",
                title=part_title,
                content=text_chunk,
                tokens=count_tokens(text_chunk),
                score=_score_slice(part_title, text_chunk, "section", query_terms),
            )
        )
    return chunks


def _is_chart_tag(tag: Tag) -> bool:
    if tag.name in {"svg", "canvas"}:
        return True
    if tag.name == "figure" and (tag.find("svg") or tag.find("canvas") or tag.find("img")):
        return True
    classes = " ".join(tag.get("class") or []).lower()
    return "chart" in classes or tag.has_attr("data-chart")


def _extract_html_slices(
    soup: BeautifulSoup,
    page_title: str,
    query_terms: list[str],
) -> list[ParsedSlice]:
    root = soup.find("main") or soup.find("article") or soup.body or soup
    for noise in root.find_all(["nav", "footer", "aside", "script", "style", "noscript"]):
        noise.decompose()

    used_ids: set[str] = set()
    slices: list[ParsedSlice] = []
    current_title = page_title or "Overview"
    current_lines: list[str] = []

    def flush_section() -> None:
        if current_lines:
            slices.extend(_build_section_slices(current_title, current_lines, used_ids, query_terms))
            current_lines.clear()

    def walk(node: Tag) -> None:
        nonlocal current_title
        for child in node.children:
            if not isinstance(child, Tag):
                continue
            if child.name in {"h1", "h2", "h3", "h4"}:
                heading = " ".join(child.get_text(" ", strip=True).split())
                if heading:
                    flush_section()
                    current_title = heading[:160]
            elif child.name == "table":
                flush_section()
                t_title, t_md = _format_table_markdown(child)
                if t_md:
                    slices.append(
                        ParsedSlice(
                            slice_id=_slugify(f"table-{t_title}", "table", used_ids),
                            kind="table",
                            title=t_title,
                            content=t_md,
                            tokens=count_tokens(t_md),
                            score=_score_slice(t_title, t_md, "table", query_terms),
                        )
                    )
            elif _is_chart_tag(child):
                flush_section()
                c_title, c_text = _extract_chart_text(child)
                if c_text:
                    slices.append(
                        ParsedSlice(
                            slice_id=_slugify(f"chart-{c_title}", "chart", used_ids),
                            kind="chart",
                            title=c_title,
                            content=c_text,
                            tokens=count_tokens(c_text),
                            score=_score_slice(c_title, c_text, "chart", query_terms),
                        )
                    )
            elif child.name in {"p", "ul", "ol", "pre", "blockquote", "dl"}:
                text = " ".join(child.get_text(" ", strip=True).split())
                if text:
                    current_lines.append(text)
            else:
                # Recurse into container divs/sections if they contain headings/tables/blocks
                if child.find(["h1", "h2", "h3", "h4", "table", "svg", "canvas", "figure", "p", "ul", "ol", "pre"]):
                    walk(child)
                else:
                    text = " ".join(child.get_text(" ", strip=True).split())
                    if len(text) > 15:
                        current_lines.append(text)

    walk(root)
    flush_section()

    if not slices:
        fallback = " ".join(root.get_text(" ", strip=True).split())
        if fallback:
            slices.extend(_build_section_slices(current_title, [fallback], used_ids, query_terms))

    return slices


def parse_pdf_bytes(
    url: str,
    pdf_bytes: bytes,
    query: str = "",
) -> PageDocument:
    """Extract per-page sections and tables from a PDF document."""
    query_terms = [t for t in re.findall(r"[a-z0-9]+", query.lower()) if len(t) > 1]
    used_ids: set[str] = set()
    slices: list[ParsedSlice] = []
    warnings: list[WarningItem] = []

    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page_idx, page in enumerate(pdf.pages, start=1):
                for tbl_idx, raw_table in enumerate(page.extract_tables() or [], start=1):
                    clean_rows = [
                        [(" ".join(str(c or "").split())).replace("|", "\\|") for c in row]
                        for row in raw_table
                        if row and any(c for c in row)
                    ]
                    if not clean_rows:
                        continue
                    header = clean_rows[0]
                    lines = [
                        "| " + " | ".join(header) + " |",
                        "| " + " | ".join("---" for _ in header) + " |",
                    ] + ["| " + " | ".join(r) + " |" for r in clean_rows[1:]]
                    md = "\n".join(lines)
                    title = f"Page {page_idx} Table {tbl_idx}"
                    slices.append(
                        ParsedSlice(
                            slice_id=_slugify(title, "table", used_ids),
                            kind="table",
                            title=title,
                            content=md,
                            tokens=count_tokens(md),
                            score=_score_slice(title, md, "table", query_terms),
                        )
                    )
                text = (page.extract_text() or "").strip()
                if text:
                    p_title = f"Page {page_idx}"
                    slices.extend(_build_section_slices(p_title, [text], used_ids, query_terms))
    except Exception as exc:
        warnings.append(WarningItem(code="partial", detail=f"PDF parse error: {exc}"))

    ordered = sorted(slices, key=lambda s: s.score, reverse=True)[:MAX_SLICES]
    return PageDocument(
        url=url,
        title=url.rsplit("/", 1)[-1] or "PDF Document",
        date=None,
        slices=tuple(ordered),
        warnings=tuple(warnings),
    )


def _detect_page_warnings(soup: BeautifulSoup, body_text: str, status_code: int) -> list[WarningItem]:
    warnings: list[WarningItem] = []
    if status_code in {401, 403} or soup.find("input", attrs={"type": "password"}) or _LOGIN_TEXT_RE.search(body_text):
        warnings.append(
            WarningItem(code="login_required", detail="Page appears to require authentication or login.")
        )
    if _OUTDATED_RE.search(body_text[:4000]):
        warnings.append(
            WarningItem(code="outdated", detail="Page contains deprecated/archived/superseded notice.")
        )
    return warnings


def parse_document(
    url: str,
    content_bytes: bytes,
    content_type: str = "text/html",
    query: str = "",
    status_code: int = 200,
) -> PageDocument:
    """Parse HTML, PDF, or plain text bytes into an immutable PageDocument."""
    lowered_ct = (content_type or "").lower()
    if "application/pdf" in lowered_ct or url.lower().split("?")[0].endswith(".pdf"):
        return parse_pdf_bytes(url, content_bytes, query=query)

    text = content_bytes.decode("utf-8", errors="replace")
    query_terms = [t for t in re.findall(r"[a-z0-9]+", query.lower()) if len(t) > 1]

    if "text/plain" in lowered_ct and "<html" not in text[:500].lower():
        used: set[str] = set()
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
        slices = _build_section_slices("Document", paragraphs or [text], used, query_terms)
        ordered = sorted(slices, key=lambda s: s.score, reverse=True)[:MAX_SLICES]
        return PageDocument(
            url=url,
            title=url.rsplit("/", 1)[-1] or url,
            date=parse_date_string(text[:1500]),
            slices=tuple(ordered),
            warnings=(),
        )

    raw_soup = BeautifulSoup(text, "lxml")
    doc_date = _extract_date_from_soup(raw_soup)
    page_title = (
        " ".join(raw_soup.title.get_text(" ", strip=True).split())
        if raw_soup.title
        else url
    )

    sanitized = sanitize_html_and_detect_injections(text)
    clean_soup = BeautifulSoup(sanitized.clean_html, "lxml")
    body_text = " ".join(clean_soup.get_text(" ", strip=True).split())

    warnings = list(sanitized.warnings)
    warnings.extend(_detect_page_warnings(clean_soup, body_text, status_code))

    slices = _extract_html_slices(clean_soup, page_title, query_terms)
    if len(slices) > MAX_SLICES:
        warnings.append(WarningItem(code="partial", detail=f"Outline capped at {MAX_SLICES} slices."))

    # Rank matching slices higher when query is supplied, preserving tie order
    if query_terms:
        ordered = sorted(slices, key=lambda s: s.score, reverse=True)[:MAX_SLICES]
    else:
        ordered = slices[:MAX_SLICES]

    return PageDocument(
        url=url,
        title=page_title,
        date=doc_date,
        slices=tuple(ordered),
        warnings=tuple(warnings),
    )
