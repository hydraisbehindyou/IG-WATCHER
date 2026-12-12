# python3, ig.py, CPython 3.11+, Railway / any host
"""Public Instagram profile reachability check — no login.

Returns a CheckResult with:
  status     live | unavailable | blocked | error
  followers  int or None
  full_name  str or None
"""

from __future__ import annotations

import asyncio
import random
import re
from dataclasses import dataclass
from typing import Optional

import aiohttp

import proxies

WEB_APP_ID = "936619743392459"

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15",
]

UNAVAILABLE_MARKERS = (
    "sorry, this page isn't available",
    "sorry, this page isn’t available",
    "page not found",
    "the link you followed may be broken",
    "profile isn't available",
)

LIVE_HTML = re.compile(
    r'property=["\']og:type["\']\s+content=["\']profile["\']|'
    r'"profilePage_|'
    r'"logging_page_id"\s*:\s*"profilePage_|'
    r'"username"\s*:\s*"[^"]+"|'
    r'"is_private"\s*:\s*(true|false)',
    re.I,
)

LOGIN_WALL = re.compile(
    r"/accounts/login|/challenge/|login_required|auth_platform|"
    r"please wait a few minutes before you try again",
    re.I,
)

FOLLOWERS_RE = re.compile(
    r'"edge_followed_by"\s*:\s*\{\s*"count"\s*:\s*(\d+)|'
    r'"follower_count"\s*:\s*(\d+)|'
    r'content=["\']([\d,.]+) Followers["\']|'
    r'([\d,.]+)\s+Followers',
    re.I,
)
FULL_NAME_RE = re.compile(
    r'"full_name"\s*:\s*"([^"]*)"|'
    r'property=["\']og:title["\']\s+content=["\']([^"\']+)',
    re.I,
)


@dataclass
class CheckResult:
    status: str
    followers: Optional[int] = None
    full_name: Optional[str] = None


def _pick_ua() -> str:
    return random.choice(USER_AGENTS)


def _headers(username: str, *, api: bool = False) -> dict[str, str]:
    h = {
        "User-Agent": _pick_ua(),
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "Referer": f"https://www.instagram.com/{username}/",
        "Sec-Fetch-Dest": "document" if not api else "empty",
        "Sec-Fetch-Mode": "navigate" if not api else "cors",
        "Sec-Fetch-Site": "same-origin",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    if api:
        h["Accept"] = "*/*"
        h["X-IG-App-ID"] = WEB_APP_ID
        h["X-Requested-With"] = "XMLHttpRequest"
        h["Sec-Fetch-Dest"] = "empty"
        h["Sec-Fetch-Mode"] = "cors"
    else:
        h["Accept"] = (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,*/*;q=0.8"
        )
    return h


async def _get_once(
    session: aiohttp.ClientSession,
    url: str,
    headers: dict[str, str],
    timeout: float,
    proxy: Optional[str],
) -> tuple[Optional[int], str, str]:
    try:
        async with session.get(
            url,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout),
            allow_redirects=True,
            ssl=False,
            proxy=proxy,
        ) as resp:
            text = await resp.text(errors="replace")
            return resp.status, text, str(resp.url)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, UnicodeError):
        return None, "", ""


def _proxy_rejected(status: Optional[int], body: str, final: str) -> bool:
    """True when this proxy did not give a usable Instagram answer."""
    if status is None or status in (401, 403, 407, 429) or status >= 500:
        return True
    if LOGIN_WALL.search(final) or LOGIN_WALL.search(body[:200000]):
        return True
    return False


async def _get(
    session: aiohttp.ClientSession,
    url: str,
    headers: dict[str, str],
    timeout: float = 18.0,
) -> tuple[Optional[int], str, str]:
    if not proxies.ENABLED:
        return await _get_once(session, url, headers, timeout, None)

    await proxies.pool.refresh(session)
    pool = proxies.pool
    tried: set[str] = set()
    last: tuple[Optional[int], str, str] = (None, "", "")
    candidates: list[Optional[str]] = []
    if proxies.OWN:
        candidates.append(proxies.OWN)
    for _ in range(proxies.TRIES):
        p = pool.pick(tried)
        if p is None:
            break
        tried.add(p)
        candidates.append(p)

    for p in candidates:
        res = await _get_once(session, url, headers, min(timeout, proxies.TIMEOUT), p)
        if not _proxy_rejected(*res):
            if p != proxies.OWN:
                pool.ok(p)
            return res
        if p != proxies.OWN:
            pool.bad(p)
        last = res
    # nothing usable through proxies; one direct attempt as a last resort
    direct = await _get_once(session, url, headers, timeout, None)
    return direct if direct[0] is not None else last


def _status_bucket(status: Optional[int]) -> Optional[str]:
    if status is None:
        return "error"
    if status == 404:
        return "unavailable"
    if status in (401, 403, 429):
        return "blocked"
    if status >= 500:
        return "error"
    return None


def _parse_meta(body: str) -> tuple[Optional[int], Optional[str]]:
    followers = None
    full_name = None
    if not body:
        return followers, full_name
    m = FOLLOWERS_RE.search(body)
    if m:
        raw = next((g for g in m.groups() if g), None)
        if raw:
            try:
                followers = int(str(raw).replace(",", "").replace(".", ""))
            except ValueError:
                pass
    m = FULL_NAME_RE.search(body)
    if m:
        full_name = next((g for g in m.groups() if g), None)
        if full_name and "•" in full_name:
            full_name = full_name.split("•")[0].strip()
        if full_name and "Instagram" in full_name:
            full_name = full_name.replace("• Instagram photos and videos", "").strip()
    return followers, full_name


async def check_username(session: aiohttp.ClientSession, username: str) -> CheckResult:
    username = username.lower().strip().lstrip("@").strip(".")
    if not username or len(username) > 30:
        return CheckResult("error")

    page_url = f"https://www.instagram.com/{username}/"
    status, body, final = await _get(session, page_url, _headers(username, api=False))
    low = body.lower() if body else ""
    followers, full_name = _parse_meta(body)

    if any(m in low for m in UNAVAILABLE_MARKERS) and "is_private" not in low:
        if "is_private" not in body and '"username"' not in body:
            return CheckResult("unavailable")

    if status == 200 and LIVE_HTML.search(body):
        return CheckResult("live", followers=followers, full_name=full_name)

    if LOGIN_WALL.search(final) or LOGIN_WALL.search(body):
        return CheckResult("blocked")

    gated = _status_bucket(status)
    if gated == "unavailable":
        return CheckResult("unavailable")
    html_blocked = gated == "blocked"

    info_url = (
        f"https://i.instagram.com/api/v1/users/web_profile_info/?username={username}"
    )
    status, body, _ = await _get(session, info_url, _headers(username, api=True))
    gated = _status_bucket(status)
    f2, n2 = _parse_meta(body)
    if f2 is not None:
        followers = f2
    if n2:
        full_name = n2

    if status == 200 and ('"username"' in body and '"id"' in body):
        return CheckResult("live", followers=followers, full_name=full_name)
    if gated == "unavailable":
        return CheckResult("unavailable")
    if gated == "blocked":
        html_blocked = True

    oembed_url = (
        "https://www.instagram.com/api/v1/oembed/"
        f"?url=https://www.instagram.com/{username}/"
    )
    status, body, _ = await _get(session, oembed_url, _headers(username, api=True))
    gated = _status_bucket(status)

    if status == 200 and ('"author_name"' in body or '"author_id"' in body):
        return CheckResult("live", followers=followers, full_name=full_name)
    if gated == "unavailable":
        return CheckResult("unavailable")
    if gated == "blocked":
        html_blocked = True

    if html_blocked:
        return CheckResult("blocked")
    return CheckResult("error")


async def check_with_retry(
    session: aiohttp.ClientSession,
    username: str,
    retries: int = 2,
    base_delay: float = 1.4,
) -> CheckResult:
    last = CheckResult("error")
    for attempt in range(retries + 1):
        last = await check_username(session, username)
        if last.status != "error":
            return last
        if attempt < retries:
            await asyncio.sleep(
                base_delay * (1.3 ** attempt) + random.uniform(0.2, 0.9)
            )
    return last
