import asyncio

import httpx

from quak_search.cache import PageCache
from quak_search.fetcher import Fetcher
from quak_search.models import AccountCredentials


def test_fetcher_caches_response_and_sends_cookie_same_origin_only() -> None:
    seen_headers: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append((str(request.url), dict(request.headers)))
        if request.url.host == "portal.example.org":
            cookie = request.headers.get("cookie", "")
            if "auth=ok" in cookie:
                return httpx.Response(200, text="<html><body><h1>Private Fix</h1><p>Reset relay.</p></body></html>", headers={"content-type": "text/html"})
            return httpx.Response(401, text="Login required")
        return httpx.Response(200, text="<html><body><p>Other</p></body></html>", headers={"content-type": "text/html"})

    transport = httpx.MockTransport(handler)
    cache = PageCache(ttl_seconds=60)
    fetcher = Fetcher(cache=cache, transport=transport, allow_private_urls=True)
    account = AccountCredentials(
        username="u",
        password="p",
        login_url="https://portal.example.org/login",
        cookie="auth=ok",
    )

    first = asyncio.run(fetcher.fetch("https://portal.example.org/thread", account=account))
    second = asyncio.run(fetcher.fetch("https://portal.example.org/thread", account=account))
    assert first.status_code == 200
    assert "Private Fix" in first.body_bytes.decode("utf-8")
    assert second.from_cache is True
    assert len(seen_headers) == 1

    # Different origin must NOT receive portal's account cookie
    asyncio.run(fetcher.fetch("https://other.example.com/public", account=account))
    assert "cookie" not in seen_headers[1][1]


def test_fetcher_logs_in_via_login_url_when_cookie_empty() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login" and request.method == "GET":
            return httpx.Response(
                200,
                text='<form method="post" action="/login"><input type="hidden" name="csrf" value="tok123"><input name="username"><input type="password"></form>',
                headers={"content-type": "text/html"},
            )
        if request.url.path == "/login" and request.method == "POST":
            body = request.content.decode("utf-8")
            if "csrf=tok123" in body and "username=alice" in body:
                return httpx.Response(
                    200,
                    text="OK",
                    headers={"set-cookie": "sid=logged_in_99; Path=/", "content-type": "text/html"},
                )
            return httpx.Response(403, text="Bad credentials")
        if request.url.path == "/topic/1":
            if "sid=logged_in_99" in request.headers.get("cookie", ""):
                return httpx.Response(200, text="<html><body><h1>Topic 1</h1><p>Replace capacitor C4.</p></body></html>", headers={"content-type": "text/html"})
            return httpx.Response(200, text="<html><body><p>Please sign in</p><form action='/login'><input type='password'></form></body></html>", headers={"content-type": "text/html"})
        return httpx.Response(404)

    fetcher = Fetcher(cache=PageCache(ttl_seconds=60), transport=httpx.MockTransport(handler), allow_private_urls=True)
    account = AccountCredentials(
        username="alice",
        password="secret",
        login_url="https://forum.example.org/login",
        cookie="",
    )
    res = asyncio.run(fetcher.fetch("https://forum.example.org/topic/1", account=account))
    assert "Replace capacitor C4." in res.body_bytes.decode("utf-8")
