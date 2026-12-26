"""Search and ranking engine for /find (benchmark source + open web)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, quote_plus, urlencode, urljoin, urlsplit, urlunsplit

import httpx
import tldextract
from bs4 import BeautifulSoup

from quak_search.fetcher import USER_AGENT, FetchError, Fetcher
from quak_search.models import AccountCredentials, FindRequest, FindResult
from quak_search.parser import parse_date_string

_STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "how", "in",
        "is", "it", "of", "on", "or", "that", "the", "to", "was", "what", "when",
        "where", "which", "who", "with",
    }
)

_ROLE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "finance": ("pricing", "price", "cost", "charge", "billing", "fee", "free", "million", "usd", "budget", "balance", "assets"),
    "engineering": ("memory", "cpu", "limit", "runtime", "api", "latency", "architecture", "spec", "sdk", "timeout", "vcpu", "gib", "mb"),
    "security": ("security", "isolation", "isolate", "encrypt", "encryption", "kms", "key", "sandbox", "v8", "compliance", "advisory", "patch"),
    "sales": ("customer", "enterprise", "plan", "discount", "roi", "sla", "case study"),
}

_HIGH_TRUST_DOMAINS = frozenset(
    {
        "rfc-editor.org", "iana.org", "sec.gov", "peps.python.org", "docs.python.org",
        "python.org", "djangoproject.com", "go.dev", "ruby-lang.org", "sqlite.org",
        "postgresql.org", "developers.cloudflare.com", "cloudflare.com",
        "docs.aws.amazon.com", "aws.amazon.com", "cloud.google.com",
        "aclanthology.org", "wikipedia.org", "census.gov", "statcan.gc.ca",
        "nobelprize.org", "olympics.com", "fifa.com", "supremecourt.gov",
        "law.cornell.edu", "courtlistener.com", "justia.com",
    }
)

_SPAM_SIGNALS = (
    "top 10", "best alternatives", "you won't believe", "affiliate", "coupon",
    "promo code", "sponsored", "click here", "ultimate guide to",
)

_RFC_RE = re.compile(r"\brfc\s*(\d{3,5})\b", re.I)
_PEP_RE = re.compile(r"\bpep\s*(\d{3,4})\b", re.I)


@dataclass(frozen=True)
class CandidateLink:
    url: str
    title: str
    snippet: str
    date: str | None
    base_trust: float


def unwrap_ddg_url(href: str) -> str:
    """Extract the destination URL from a DuckDuckGo redirect href."""
    if not href:
        return ""
    if href.startswith("//"):
        href = "https:" + href
    parsed = urlsplit(href)
    if "duckduckgo.com" in parsed.netloc and parsed.path.startswith("/l/"):
        qs = parse_qs(parsed.query)
        uddg = qs.get("uddg")
        if uddg:
            return uddg[0]
    return href


def _extract_terms(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", text.lower()) if len(t) > 1 and t not in _STOPWORDS]


def _domain_trust(url: str) -> float:
    host = urlsplit(url).hostname or ""
    if host.endswith(".sites.hack.produck.dev"):
        return 0.85
    ext = tldextract.extract(host)
    reg_domain = f"{ext.domain}.{ext.suffix}" if ext.suffix else ext.domain
    if host in _HIGH_TRUST_DOMAINS or reg_domain in _HIGH_TRUST_DOMAINS:
        return 0.94
    if ext.suffix in {"gov", "edu", "mil"} or ext.suffix.startswith("gov."):
        return 0.92
    if reg_domain in {"github.com", "arxiv.org", "w3.org", "ietf.org"}:
        return 0.86
    if any(bad in url.lower() for bad in ("seo", "listicle", "coupon", "buzz")):
        return 0.35
    return 0.65


def _days_old(date_str: str | None, today: dt.date | None = None) -> int | None:
    if not date_str:
        return None
    try:
        parsed = dt.date.fromisoformat(date_str)
    except ValueError:
        return None
    ref = today or dt.date.today()
    return max(0, (ref - parsed).days)


def _score_and_explain(
    candidate: CandidateLink,
    query: str,
    role: str | None,
    max_age_days: int | None,
) -> tuple[float, FindResult]:
    q_terms = _extract_terms(query)
    haystack = f"{candidate.title} {candidate.snippet} {candidate.url}".lower()

    matched_q = [t for t in q_terms if t in haystack]
    rel_score = (len(matched_q) / max(1, len(q_terms))) * 3.0

    # Role alignment
    role_terms: list[str] = []
    if role:
        r_low = role.lower().strip()
        role_terms.extend(_extract_terms(r_low))
        for key, kws in _ROLE_KEYWORDS.items():
            if key in r_low:
                role_terms.extend(kws)
    matched_role = [t for t in dict.fromkeys(role_terms) if t in haystack]
    role_score = min(2.0, len(matched_role) * 0.45)

    # Spam & trust
    trust = candidate.base_trust
    if any(sig in haystack for sig in _SPAM_SIGNALS):
        trust = min(trust, 0.32)
        rel_score -= 1.2

    # Freshness handling
    age = _days_old(candidate.date)
    fresh_score = 0.0
    if max_age_days is not None and age is not None:
        if age > max_age_days:
            fresh_score = -10.0
        else:
            fresh_score = 1.5 * (1.0 - (age / max(1, max_age_days)))
    elif age is not None:
        fresh_score = max(0.0, 0.6 - (age / 3650.0))

    total = rel_score + role_score + (trust * 2.0) + fresh_score

    reasons: list[str] = []
    if matched_q:
        reasons.append(f"Matches {', '.join(matched_q[:4])}")
    if role and matched_role:
        reasons.append(f"fits {role} focus ({', '.join(matched_role[:3])})")
    if candidate.date:
        reasons.append(f"dated {candidate.date}")
    if not reasons:
        reasons.append(candidate.snippet[:180] or candidate.title)
    why = "; ".join(reasons)
    return total, FindResult(
        url=candidate.url,
        title=candidate.title or candidate.url,
        date=candidate.date,
        trust=trust,
        why=why,
    )


def _append_query_param(url: str, query: str) -> str:
    parts = urlsplit(url)
    existing = parse_qs(parts.query, keep_blank_values=True)
    existing["q"] = [query]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(existing, doseq=True), ""))


def _parse_source_results(raw_bytes: bytes, content_type: str, base_url: str) -> list[CandidateLink]:
    text = raw_bytes.decode("utf-8", errors="replace")
    if "application/json" in content_type.lower():
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            items = payload.get("results") or payload.get("items") or payload.get("hits") or []
        elif isinstance(payload, list):
            items = payload
        else:
            items = []
        out: list[CandidateLink] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_link = str(item.get("url") or item.get("href") or item.get("link") or "").strip()
            if not raw_link:
                continue
            abs_url = urljoin(base_url, raw_link)
            title = str(item.get("title") or abs_url)
            snippet = str(item.get("snippet") or item.get("why") or item.get("description") or "")
            date_val = parse_date_string(str(item.get("date") or item.get("updated_at") or ""))
            out.append(CandidateLink(abs_url, title, snippet, date_val, _domain_trust(abs_url)))
        return out

    soup = BeautifulSoup(text, "lxml")
    candidates: list[CandidateLink] = []
    seen: set[str] = set()

    containers = soup.find_all(["article", "li", "div"], class_=re.compile(r"result|item|card|entry", re.I))
    anchors_and_ctx: list[tuple[str, str, str]] = []
    if containers:
        for box in containers:
            a = box.find("a", href=True)
            if a:
                anchors_and_ctx.append((str(a["href"]), " ".join(a.get_text(" ", strip=True).split()), " ".join(box.get_text(" ", strip=True).split())))
    else:
        for a in soup.find_all("a", href=True):
            parent_text = " ".join(a.parent.get_text(" ", strip=True).split()) if a.parent else ""
            anchors_and_ctx.append((str(a["href"]), " ".join(a.get_text(" ", strip=True).split()), parent_text))

    for href, title, ctx in anchors_and_ctx:
        if href.startswith("#") or href.startswith("javascript:"):
            continue
        abs_url = urljoin(base_url, href)
        if not abs_url.startswith(("http://", "https://")) or abs_url in seen or abs_url == base_url:
            continue
        seen.add(abs_url)
        date_val = parse_date_string(ctx)
        candidates.append(
            CandidateLink(
                url=abs_url,
                title=title or abs_url,
                snippet=ctx[:350],
                date=date_val,
                base_trust=_domain_trust(abs_url),
            )
        )
    return candidates


class SearchEngine:
    """Executes /find queries across benchmark source endpoints and open web."""

    def __init__(self, fetcher: Fetcher) -> None:
        self.fetcher = fetcher

    async def _find_from_source(self, req: FindRequest) -> list[CandidateLink]:
        assert req.source is not None
        search_url = _append_query_param(req.source.search_url, req.query)
        try:
            page = await self.fetcher.fetch(search_url, account=req.account, use_cache=False)
            if page.status_code >= 400:
                page = await self.fetcher.fetch(req.source.search_url, account=req.account, use_cache=False)
        except FetchError:
            page = await self.fetcher.fetch(req.source.search_url, account=req.account, use_cache=False)
        return _parse_source_results(page.body_bytes, page.content_type, page.final_url)

    async def _search_ddg(self, query: str) -> list[CandidateLink]:
        url = f"https://html.duckduckgo.com/html/?q={quote_plus(query)}"
        async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=7.0, follow_redirects=True) as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                return []
        soup = BeautifulSoup(resp.text, "lxml")
        out: list[CandidateLink] = []
        for res in soup.select(".result"):
            a = res.select_one("a.result__a")
            if not a or not a.get("href"):
                continue
            target = unwrap_ddg_url(str(a["href"]))
            if not target.startswith(("http://", "https://")):
                continue
            title = " ".join(a.get_text(" ", strip=True).split())
            snip_tag = res.select_one(".result__snippet")
            snippet = " ".join(snip_tag.get_text(" ", strip=True).split()) if snip_tag else ""
            out.append(
                CandidateLink(
                    url=target,
                    title=title,
                    snippet=snippet,
                    date=parse_date_string(f"{title} {snippet}"),
                    base_trust=_domain_trust(target),
                )
            )
            if len(out) >= 12:
                break
        return out

    async def _search_sec_edgar(self, query: str) -> list[CandidateLink]:
        if not any(k in query.lower() for k in ("10-k", "balance sheet", "financial position", "goodwill", "assets")):
            return []
        url = f"https://efts.sec.gov/LATEST/search-index?q={quote_plus(query)}&forms=10-K"
        async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=6.0) as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                return []
            data = resp.json()
        hits = data.get("hits", {}).get("hits", [])[:5]
        out: list[CandidateLink] = []
        for h in hits:
            src = h.get("_source", {})
            ciks = src.get("ciks") or []
            adsh = str(src.get("adsh") or "").replace("-", "")
            raw_id = str(h.get("_id") or "")
            filename = raw_id.split(":", 1)[1] if ":" in raw_id else ""
            if ciks and adsh and filename:
                cik_num = str(int(ciks[0]))
                filing_url = f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{adsh}/{filename}"
                names = ", ".join(src.get("display_names") or ["SEC Filing"])
                fdate = parse_date_string(str(src.get("file_date") or ""))
                out.append(
                    CandidateLink(
                        url=filing_url,
                        title=f"{names} Form 10-K ({src.get('file_date', '')})",
                        snippet=f"Official SEC Form 10-K filing dated {src.get('file_date', '')}",
                        date=fdate,
                        base_trust=0.96,
                    )
                )
        return out

    def _direct_primary_candidates(self, query: str) -> list[CandidateLink]:
        out: list[CandidateLink] = []
        for m in _RFC_RE.finditer(query):
            num = m.group(1)
            out.append(
                CandidateLink(
                    url=f"https://www.rfc-editor.org/rfc/rfc{num}.html",
                    title=f"RFC {num}",
                    snippet=f"Official IETF RFC {num} specification",
                    date=None,
                    base_trust=0.98,
                )
            )
        for m in _PEP_RE.finditer(query):
            num = int(m.group(1))
            out.append(
                CandidateLink(
                    url=f"https://peps.python.org/pep-{num:04d}/",
                    title=f"PEP {num}",
                    snippet=f"Official Python Enhancement Proposal {num}",
                    date=None,
                    base_trust=0.98,
                )
            )
        q_low = query.lower()
        if "iana" in q_low and "status code" in q_low:
            out.append(
                CandidateLink(
                    url="https://www.iana.org/assignments/http-status-codes/http-status-codes.xhtml",
                    title="IANA HTTP Status Code Registry",
                    snippet="Official IANA registry of HTTP status codes",
                    date=None,
                    base_trust=0.98,
                )
            )
        if "iana" in q_low and "character set" in q_low:
            out.append(
                CandidateLink(
                    url="https://www.iana.org/assignments/character-sets/character-sets.xhtml",
                    title="IANA Character Sets Registry",
                    snippet="Official IANA registry of character sets and MIBenum values",
                    date=None,
                    base_trust=0.98,
                )
            )
        return out

    async def _find_open_web(self, req: FindRequest) -> list[CandidateLink]:
        direct = self._direct_primary_candidates(req.query)
        ddg_task = self._search_ddg(f"{req.query} {req.role}" if req.role else req.query)
        sec_task = self._search_sec_edgar(req.query)
        ddg_res, sec_res = await asyncio.gather(ddg_task, sec_task, return_exceptions=True)

        merged: list[CandidateLink] = list(direct)
        for res in (sec_res, ddg_res):
            if isinstance(res, list):
                merged.extend(res)
        return merged

    async def find(self, req: FindRequest) -> list[FindResult]:
        if req.source and req.source.search_url:
            candidates = await self._find_from_source(req)
        else:
            candidates = await self._find_open_web(req)

        deduped: dict[str, CandidateLink] = {}
        for c in candidates:
            if c.url not in deduped:
                deduped[c.url] = c

        max_age = req.freshness.max_age_days if req.freshness else None
        scored = [
            _score_and_explain(c, req.query, req.role, max_age)
            for c in deduped.values()
        ]

        # If freshness filter is active and we have fresh/undated results, drop definitely stale ones
        if max_age is not None:
            fresh_or_undated = [(s, r) for s, r in scored if s > -5.0]
            if fresh_or_undated:
                scored = fresh_or_undated

        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [r for _, r in scored[:10]]
