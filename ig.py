# python3, ig.py, CPython 3.11+, Railway / any host
"""Public Instagram profile reachability check — no login.

Strategy (late 2026):
  1. HTML profile page first (most resilient signal)
  2. i.instagram.com web_profile_info (still works more often than www)
  3. www oembed as last cheap probe

Returns one of:
  live         – profile is publicly reachable
  unavailable  – Instagram explicitly says the page does not exist
  blocked      – rate-limit / challenge / login wall (do not change watch state)
  error        – transport / ambiguous (do not change watch state)
"""

from __future__ import annotations

import asyncio
import random
import re
from typing import Optional

import aiohttp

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
    "this account is private",
)

LIVE_HTML = re.compile(
    r'property=["\']og:type["\']\s+content=["\']profile["\']|'
    r'"profilePage_|'
    r'"logging_page_id"\s*:\s*"profilePage_|'
    r'"username"\s*:\s*"[^"]+"|'
    r'"is_private"\s*:\s*(true|false)|'
    r'content=["\']https://www\.instagram\.com/[^"\']+/["\']',
    re.I,
)

LOGIN_WALL = re.compile(
    r"/accounts/login|/challenge/|login_required|auth_platform|"
    r"please wait a few minutes before you try again",
    re.I,
)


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


async def _get(
    session: aiohttp.ClientSession,
    url: str,
    headers: dict[str, str],
    timeout: float = 18.0,
) -> tuple[Optional[int], str, str]:
    try:
        async with session.get(
            url,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout),
            allow_redirects=True,
            ssl=False,
        ) as resp:
            text = await resp.text(errors="replace")
            return resp.status, text, str(resp.url)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
        return None, "", ""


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


async def check_username(session: aiohttp.ClientSession, username: str) -> str:
    username = username.lower().strip().lstrip("@").strip(".")
    if not username or len(username) > 30:
        return "error"

    page_url = f"https://www.instagram.com/{username}/"
    status, body, final = await _get(session, page_url, _headers(username, api=False))
    low = body.lower() if body else ""

    if any(m in low for m in UNAVAILABLE_MARKERS) and "is_private" not in low:
        if "is_private" not in body and '"username"' not in body:
            return "unavailable"

    if status == 200 and LIVE_HTML.search(body):
        return "live"

    if LOGIN_WALL.search(final) or LOGIN_WALL.search(body):
        return "blocked"

    gated = _status_bucket(status)
    if gated == "unavailable":
        return "unavailable"
    html_blocked = gated == "blocked"

    info_url = (
        f"https://i.instagram.com/api/v1/users/web_profile_info/?username={username}"
    )
    status, body, _ = await _get(session, info_url, _headers(username, api=True))
    gated = _status_bucket(status)

    if status == 200 and ('"username"' in body and '"id"' in body):
        return "live"
    if gated == "unavailable":
        return "unavailable"
    if gated == "blocked":
        html_blocked = True

    oembed_url = (
        "https://www.instagram.com/api/v1/oembed/"
        f"?url=https://www.instagram.com/{username}/"
    )
    status, body, _ = await _get(session, oembed_url, _headers(username, api=True))
    gated = _status_bucket(status)

    if status == 200 and ('"author_name"' in body or '"author_id"' in body):
        return "live"
    if gated == "unavailable":
        return "unavailable"
    if gated == "blocked":
        html_blocked = True

    if html_blocked:
        return "blocked"
    if status is None:
        return "error"
    return "error"


async def check_with_retry(
    session: aiohttp.ClientSession,
    username: str,
    retries: int = 2,
    base_delay: float = 1.4,
) -> str:
    last = "error"
    for attempt in range(retries + 1):
        last = await check_username(session, username)
        if last != "error":
            return last
        if attempt < retries:
            await asyncio.sleep(
                base_delay * (1.3 ** attempt) + random.uniform(0.2, 0.9)
            )
    return last
