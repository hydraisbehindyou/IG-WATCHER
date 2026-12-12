# python3, ig.py, CPython 3.10+, Railway
"""Public Instagram existence check.

Layered, no login cookie:
  1. oEmbed  — 200 + author_name means the profile is reachable.
  2. web_profile_info with the public web app id.
  3. HTML profile page (og:type=profile vs the not-available copy).

Returns one of: live, unavailable, blocked, error.
live        = profile is publicly reachable (treat as unbanned).
unavailable = Instagram says the page does not exist (banned or never created).
blocked     = rate-limit / login wall. Do not flip watch state.
error       = transport or ambiguous body. Do not flip watch state.
"""
from __future__ import annotations

import re

import aiohttp

WEB_APP_ID = "936619743392459"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

UNAVAILABLE_MARKERS = (
    "sorry, this page isn't available",
    "sorry, this page isn’t available",
    "page not found",
    "profile isn't available",
)

LIVE_HTML = re.compile(
    r'property="og:type"\s+content="profile"|'
    r'"profilePage_|'
    r'"logging_page_id":"profilePage_',
    re.I,
)


def _headers(username: str, api: bool) -> dict[str, str]:
    h = {
        "User-Agent": UA,
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": f"https://www.instagram.com/{username}/",
    }
    if api:
        h["Accept"] = "*/*"
        h["X-IG-App-ID"] = WEB_APP_ID
        h["X-Requested-With"] = "XMLHttpRequest"
    else:
        h["Accept"] = "text/html,application/xhtml+xml"
    return h


async def _get(session: aiohttp.ClientSession, url: str, headers: dict, timeout: int = 20):
    try:
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout), allow_redirects=True) as resp:
            text = await resp.text(errors="replace")
            return resp.status, text, str(resp.url)
    except (aiohttp.ClientError, TimeoutError):
        return None, "", ""


def _classify_status(status: int | None) -> str | None:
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
    username = username.lower().strip().lstrip("@")

    # 1) oEmbed. Cheap and often answers 404 for dead profiles.
    oembed = (
        "https://www.instagram.com/api/v1/oembed/"
        f"?url=https://www.instagram.com/{username}/"
    )
    status, body, _ = await _get(session, oembed, _headers(username, api=True))
    gated = _classify_status(status)
    if status == 200 and ('"author_name"' in body or '"author_id"' in body):
        return "live"
    if gated == "unavailable":
        # oEmbed 404 is a strong "no such profile" signal. Confirm once below
        # only if the body is empty of an explicit error — still trust 404.
        return "unavailable"
    if gated == "blocked":
        # fall through; a later layer may still answer
        pass

    # 2) web_profile_info
    info = (
        "https://www.instagram.com/api/v1/users/web_profile_info/"
        f"?username={username}"
    )
    status, body, _ = await _get(session, info, _headers(username, api=True))
    gated = _classify_status(status)
    if status == 200 and '"username"' in body and '"id"' in body:
        return "live"
    if gated == "unavailable":
        return "unavailable"
    blocked_hit = gated == "blocked"

    # 3) HTML
    page = f"https://www.instagram.com/{username}/"
    status, body, final = await _get(session, page, _headers(username, api=False))
    gated = _classify_status(status)
    low = body.lower()
    if any(m in low for m in UNAVAILABLE_MARKERS):
        return "unavailable"
    if status == 200 and LIVE_HTML.search(body):
        return "live"
    if "/accounts/login" in final and status in (200, 302):
        return "blocked"
    if gated == "blocked" or blocked_hit:
        return "blocked"
    if gated == "unavailable":
        return "unavailable"
    return "error"
