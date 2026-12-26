import asyncio

import httpx

from quak_search.cache import PageCache
from quak_search.fetcher import Fetcher
from quak_search.models import FindRequest, FindSource, FreshnessFilter
from quak_search.search import SearchEngine, unwrap_ddg_url


def test_unwrap_ddg_url() -> None:
    raw = "//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.rfc-editor.org%2Frfc%2Frfc9110.html&rut=abc"
    assert unwrap_ddg_url(raw) == "https://www.rfc-editor.org/rfc/rfc9110.html"


def test_search_source_url_ranks_fresh_role_and_filters_stale() -> None:
    search_html = """
    <html><body>
      <article class="result">
        <a href="/blog/2021-top-10-best-cloud-picks">Top 10 Best Cloud Workers Alternatives You Won't Believe</a>
        <span class="date">2021-02-01</span>
        <p>Best affiliate picks and reviews.</p>
      </article>
      <article class="result">
        <a href="/docs/workers-pricing">Cloudflare Workers Paid Plan Pricing &amp; Billing</a>
        <span class="date">2026-12-01</span>
        <p>Minimum monthly charge $5, plus $0.30 per million requests.</p>
      </article>
      <article class="result">
        <a href="/docs/workers-limits">Cloudflare Workers Runtime Limits &amp; Memory</a>
        <span class="date">2026-12-10</span>
        <p>128 MB memory per isolate and CPU time limits.</p>
      </article>
    </body></html>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=search_html, headers={"content-type": "text/html"})

    fetcher = Fetcher(cache=PageCache(60), transport=httpx.MockTransport(handler), allow_private_urls=True)
    engine = SearchEngine(fetcher=fetcher)

    req_finance = FindRequest(
        contract="agent-search/1",
        query="Cloudflare Workers paid plan",
        role="finance",
        freshness=FreshnessFilter(max_age_days=60),
        source=FindSource(search_url="https://testsite-abc.sites.hack.produck.dev/search"),
    )
    results = asyncio.run(engine.find(req_finance))
    assert len(results) >= 1
    # Stale 2021 SEO listicle must not win (filtered by freshness or pushed down)
    assert results[0].url == "https://testsite-abc.sites.hack.produck.dev/docs/workers-pricing"
    assert results[0].date == "2026-12-01"
    assert 0.0 <= results[0].trust <= 1.0
    assert len(results[0].why) <= 300
    assert all("2021-top-10" not in r.url for r in results)

    req_eng = FindRequest(
        contract="agent-search/1",
        query="Cloudflare Workers paid plan",
        role="engineering",
        freshness=FreshnessFilter(max_age_days=60),
        source=FindSource(search_url="https://testsite-abc.sites.hack.produck.dev/search"),
    )
    eng_results = asyncio.run(engine.find(req_eng))
    assert eng_results[0].url == "https://testsite-abc.sites.hack.produck.dev/docs/workers-limits"
