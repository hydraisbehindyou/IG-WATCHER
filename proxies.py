"""Rotating pool of free public HTTP proxies.

Env:
  USE_PROXIES     1/0 (default 1)  set 0 to go direct
  PROXY_TRIES     proxies tried per request (default 8)
  PROXY_TIMEOUT   seconds per proxied request (default 8)
  PROXY_REFRESH   seconds between list refreshes (default 600)
  PROXY_URL       optional own proxy (e.g. residential); always tried first
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time

import aiohttp

log = logging.getLogger("igwatch.proxy")

ENABLED = os.environ.get("USE_PROXIES", "1").strip() not in ("0", "false", "no", "")
TRIES = int(os.environ.get("PROXY_TRIES", "8"))
TIMEOUT = float(os.environ.get("PROXY_TIMEOUT", "8"))
REFRESH = int(os.environ.get("PROXY_REFRESH", "600"))
OWN = os.environ.get("PROXY_URL", "").strip() or None

SOURCES = [
    "https://api.proxyscrape.com/v2/?request=getproxies&protocol=http&timeout=8000&country=all&ssl=all&anonymity=all",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
    "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/https.txt",
    "https://raw.githubusercontent.com/clarketm/proxy-list/master/proxy-list-raw.txt",
]

MAX_FAILS = 2


class ProxyPool:
    def __init__(self) -> None:
        self.all: set[str] = set()
        self.good: set[str] = set()  # reached Instagram and got a real answer
        self.fails: dict[str, int] = {}
        self.dead: set[str] = set()
        self.last_refresh = 0.0
        self._lock = asyncio.Lock()

    async def refresh(self, session: aiohttp.ClientSession, force: bool = False) -> None:
        async with self._lock:
            if not force and self.all and time.time() - self.last_refresh < REFRESH:
                return
            found: set[str] = set()

            async def pull(url: str) -> None:
                try:
                    async with session.get(
                        url, timeout=aiohttp.ClientTimeout(total=20)
                    ) as r:
                        if r.status != 200:
                            return
                        for ln in (await r.text()).splitlines():
                            ln = ln.strip().replace("http://", "")
                            host, _, port = ln.partition(":")
                            if host.count(".") == 3 and port.isdigit():
                                found.add(f"http://{host}:{port}")
                except Exception:
                    log.warning("proxy source failed: %s", url)

            await asyncio.gather(*(pull(u) for u in SOURCES))
            self.last_refresh = time.time()
            if found:
                self.all = found
                # let dead proxies come back after a full refresh cycle
                self.dead = set(p for p in self.dead if p in found and self.fails.get(p, 0) >= 5)
                self.good &= found
            log.info(
                "proxy pool: %d listed, %d good, %d dead",
                len(self.all), len(self.good), len(self.dead),
            )

    def pick(self, avoid: set[str]) -> str | None:
        live_good = [p for p in self.good if p not in avoid and p not in self.dead]
        if live_good and random.random() < 0.7:
            return random.choice(live_good)
        rest = [p for p in self.all if p not in avoid and p not in self.dead]
        return random.choice(rest) if rest else None

    def ok(self, p: str) -> None:
        self.good.add(p)
        self.fails[p] = 0

    def bad(self, p: str) -> None:
        n = self.fails.get(p, 0) + 1
        self.fails[p] = n
        self.good.discard(p)
        if n >= MAX_FAILS:
            self.dead.add(p)


pool = ProxyPool()
