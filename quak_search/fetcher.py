"""Async HTTP fetcher with caching, origin-scoped auth, and headless JS fallback."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from quak_search.cache import CachedPage, PageCache, build_account_fingerprint
from quak_search.models import AccountCredentials
from quak_search.parser import needs_js_render
from quak_search.security import UrlBlockedError, redact_account_text, validate_target_url

USER_AGENT = "QuakAgentSearch/0.1 (HackTheFlame; +https://github.com/animeshadk10-ops/quak-search)"
DEFAULT_TIMEOUT_SECONDS = 12.0


class FetchError(RuntimeError):
    """Structured fetch failure mapped to agent-search/1 error codes."""

    def __init__(self, code: str, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass
class _SessionState:
    cookies: dict[str, str]


def _same_origin(url_a: str, url_b: str) -> bool:
    if not url_a or not url_b:
        return False
    a, b = urlsplit(url_a), urlsplit(url_b)
    return (a.scheme.lower(), a.netloc.lower()) == (b.scheme.lower(), b.netloc.lower())


def _find_browser_executable() -> str | None:
    candidates = [
        shutil.which("msedge"),
        shutil.which("chrome"),
        shutil.which("chromium"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


async def _render_with_headless_browser(url: str, timeout_seconds: float = 10.0) -> str | None:
    browser = _find_browser_executable()
    if not browser:
        return None
    proc = await asyncio.create_subprocess_exec(
        browser,
        "--headless=new",
        "--disable-gpu",
        "--no-sandbox",
        "--virtual-time-budget=3500",
        "--dump-dom",
        url,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return None
    if proc.returncode != 0 or not stdout:
        return None
    return stdout.decode("utf-8", errors="replace")


class Fetcher:
    """Fetches web pages safely with in-memory TTL caching and optional account login."""

    def __init__(
        self,
        cache: PageCache | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        allow_private_urls: bool = False,
        enable_browser_fallback: bool = True,
    ) -> None:
        self.cache = cache or PageCache()
        self._transport = transport
        self._allow_private_urls = allow_private_urls
        self._enable_browser_fallback = enable_browser_fallback and transport is None
        self._sessions: dict[str, dict[str, str]] = {}

    def _build_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self._transport,
            headers={"User-Agent": USER_AGENT},
            timeout=DEFAULT_TIMEOUT_SECONDS,
            follow_redirects=False,
        )

    def _cookie_header_for_url(self, url: str, account: AccountCredentials | None, cache_key: str) -> str:
        if account is None:
            return ""
        # Scope explicit account cookie to the login_url origin (or first target if login_url is empty)
        allowed_origin = account.login_url or url
        if not _same_origin(url, allowed_origin):
            return ""
        session_cookies = self._sessions.get(cache_key, {})
        parts: list[str] = []
        if account.cookie:
            parts.append(account.cookie.strip())
        if session_cookies:
            parts.append("; ".join(f"{k}={v}" for k, v in session_cookies.items()))
        return "; ".join(p for p in parts if p)

    async def _login_with_account(
        self,
        client: httpx.AsyncClient,
        account: AccountCredentials,
        cache_key: str,
    ) -> bool:
        if not account.login_url or not account.username:
            return False
        login_url = validate_target_url(account.login_url, allow_private_urls=self._allow_private_urls)
        get_resp = await client.get(login_url)
        cookies = dict(get_resp.cookies)

        soup = BeautifulSoup(get_resp.text, "lxml")
        form = soup.find("form")
        action = urljoin(login_url, str(form.get("action") or login_url)) if form else login_url
        if not _same_origin(action, login_url):
            return False

        payload: dict[str, str] = {}
        user_field = "username"
        pass_field = "password"
        if form:
            for inp in form.find_all("input"):
                name = str(inp.get("name") or "").strip()
                if not name:
                    continue
                itype = str(inp.get("type") or "text").lower()
                if itype == "hidden":
                    payload[name] = str(inp.get("value") or "")
                elif itype == "password":
                    pass_field = name
                elif itype in {"text", "email"} or "user" in name.lower() or "email" in name.lower():
                    user_field = name
        payload[user_field] = account.username
        payload[pass_field] = account.password

        post_headers = {"Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())} if cookies else {}
        post_resp = await client.post(action, data=payload, headers=post_headers)
        merged = {**cookies, **dict(post_resp.cookies)}
        if merged:
            self._sessions[cache_key] = merged
            return True
        return post_resp.status_code < 400

    async def _get_with_safe_redirects(
        self,
        client: httpx.AsyncClient,
        url: str,
        account: AccountCredentials | None,
        cache_key: str,
        max_redirects: int = 5,
    ) -> httpx.Response:
        current = url
        for _ in range(max_redirects + 1):
            headers: dict[str, str] = {}
            cookie_hdr = self._cookie_header_for_url(current, account, cache_key)
            if cookie_hdr:
                headers["Cookie"] = cookie_hdr
            response = await client.get(current, headers=headers)
            if response.status_code in {301, 302, 303, 307, 308} and response.headers.get("location"):
                nxt = urljoin(current, response.headers["location"])
                current = validate_target_url(nxt, allow_private_urls=self._allow_private_urls)
                continue
            return response
        raise FetchError("blocked", "Too many redirects while fetching target URL.")

    async def fetch(
        self,
        raw_url: str,
        account: AccountCredentials | None = None,
        *,
        use_cache: bool = True,
    ) -> CachedPage:
        try:
            url = validate_target_url(raw_url, allow_private_urls=self._allow_private_urls)
        except UrlBlockedError as exc:
            raise FetchError("blocked", str(exc), status_code=403) from exc

        acct_key = (
            build_account_fingerprint(account.username, account.login_url, account.cookie)
            if account
            else "anon"
        )
        if use_cache:
            cached = self.cache.get(url, acct_key)
            if cached is not None:
                return cached

        try:
            async with self._build_client() as client:
                response = await self._get_with_safe_redirects(client, url, account, acct_key)
                if account and (
                    response.status_code in {401, 403}
                    or (
                        "text/html" in response.headers.get("content-type", "").lower()
                        and re.search(r'type\s*=\s*["\']?password\b', response.text, re.I) is not None
                        and not self._sessions.get(acct_key)
                    )
                ):
                    if await self._login_with_account(client, account, acct_key):
                        response = await self._get_with_safe_redirects(client, url, account, acct_key)
        except FetchError:
            raise
        except httpx.HTTPError as exc:
            pw = account.password if account else ""
            ck = account.cookie if account else ""
            safe_msg = redact_account_text(str(exc), password=pw, cookie=ck)
            raise FetchError("internal", f"Upstream request failed: {safe_msg}", status_code=502) from exc

        if response.status_code == 404:
            raise FetchError("not_found", f"Upstream returned 404 for {url}", status_code=404)

        content_type = response.headers.get("content-type", "text/html")
        body_bytes = response.content
        rendered_via_js = False

        if (
            self._enable_browser_fallback
            and "text/html" in content_type.lower()
            and needs_js_render(response.text)
        ):
            dom = await _render_with_headless_browser(str(response.url))
            if dom:
                body_bytes = dom.encode("utf-8")
                rendered_via_js = True

        page = CachedPage(
            url=url,
            final_url=str(response.url),
            status_code=response.status_code,
            content_type=content_type,
            body_bytes=body_bytes,
            fetched_at=time.monotonic(),
            from_cache=False,
            rendered_via_js=rendered_via_js,
        )
        if use_cache and response.status_code < 400:
            self.cache.put(page, acct_key)
        return page
