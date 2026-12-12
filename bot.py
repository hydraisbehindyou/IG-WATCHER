# python3, bot.py, CPython 3.10+, Railway
"""ig-watch Telegram bot.

Env:
  BOT_TOKEN            from BotFather
  OWNER_IDS            comma-separated Telegram user ids who can /allow and /deny
  CHECK_INTERVAL       seconds between worker passes (default 180)
  CHECK_BATCH          pending accounts per pass (default 25)
  CHECK_GAP            seconds between individual Instagram requests (default 2.5)
  PORT                 health server port (Railway sets this)
  DB_PATH              sqlite file (default igwatch.db)
"""
from __future__ import annotations

import asyncio
import logging
import os
import random
import re
from collections import defaultdict

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import Message

from db import DB
from ig import check_username

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("igwatch")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
OWNER_IDS = {
    int(x) for x in os.environ.get("OWNER_IDS", "").replace(" ", "").split(",") if x.isdigit()
}
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "180"))
CHECK_BATCH = int(os.environ.get("CHECK_BATCH", "25"))
CHECK_GAP = float(os.environ.get("CHECK_GAP", "2.5"))
PORT = int(os.environ.get("PORT", "8080"))

USER_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?instagram\.com/([A-Za-z0-9._]{1,30})[^\s]*",
    re.I,
)
AT_RE = re.compile(r"@([A-Za-z0-9._]{1,30})")
TOKEN_RE = re.compile(r"(?<![A-Za-z0-9._])([A-Za-z0-9._]{1,30})(?![A-Za-z0-9._])")
CLIENT_RE = re.compile(r"^client:\s*(.+?)\s*$", re.I)
SKIP_TOKENS = {
    "client", "http", "https", "www", "instagram", "com", "www.instagram.com",
}

HELP = """\
ig-watch

Send usernames or links and each one is watched until it is reachable again.
Your list is private to your Telegram id.

Access (owners only)
/allow <telegram_id> — grant access
/deny <telegram_id> — revoke access
/allowed — who can use the bot

Add / watch
just send usernames or links (@user, user, instagram.com/user)
client: Name on the first line tags the batch
/check <username> — one-shot, no watch
/checkall then a list — one-shot, no watch

Reports
/status — unbanned so far, grouped by client
/list — still pending
/stats — checks / blocked / errors

Notifications
/discord <webhook url> — also post unban alerts to Discord
/discord off — stop Discord posts

Manage
/remove <username>
/clear — drop completed, keep pending
/over — wipe your watches, stats, and Discord webhook
/help — this list
/id — your Telegram user id
"""

db = DB()
http: aiohttp.ClientSession | None = None


def parse_batch(text: str) -> tuple[str | None, list[str]]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    client = None
    if lines and CLIENT_RE.match(lines[0]):
        client = CLIENT_RE.match(lines[0]).group(1)[:80]
        lines = lines[1:]
    body = "\n".join(lines)
    found: list[str] = []
    seen: set[str] = set()

    def push(name: str) -> None:
        name = name.lower().strip(".")
        if not USER_RE.match(name) or name in SKIP_TOKENS or name in seen:
            return
        seen.add(name)
        found.append(name)

    for m in URL_RE.finditer(body):
        push(m.group(1))
    for m in AT_RE.finditer(body):
        push(m.group(1))
    # bare tokens only when the message is not mostly a URL dump already handled
    stripped = URL_RE.sub(" ", body)
    stripped = AT_RE.sub(" ", stripped)
    for m in TOKEN_RE.finditer(stripped):
        push(m.group(1))
    return client, found


async def deny_if_locked(message: Message) -> bool:
    uid = message.from_user.id
    if uid in OWNER_IDS or await db.is_allowed(uid):
        return False
    if message.text and message.text.startswith("/"):
        await message.answer(
            f"No access.\nYour Telegram id: {uid}\nSend that id to the owner."
        )
    return True


def is_owner(message: Message) -> bool:
    return message.from_user is not None and message.from_user.id in OWNER_IDS


async def apply_result(bot: Bot, row, result: str, announce: bool) -> str:
    """Persist a check. Returns a short label for the caller."""
    owner_id = row["owner_id"]
    await db.bump_stats(owner_id, "check")
    if result == "blocked":
        await db.bump_stats(owner_id, "blocked")
        await db.mark_checked(row["id"], "blocked", became_live=False)
        return "blocked"
    if result == "error":
        await db.bump_stats(owner_id, "error")
        await db.mark_checked(row["id"], "error", became_live=False)
        return "error"
    if result == "live":
        await db.mark_checked(row["id"], "live", became_live=True)
        if announce:
            await notify_unban(bot, owner_id, row["username"], row["client_name"])
        return "live"
    await db.mark_checked(row["id"], "unavailable", became_live=False)
    return "unavailable"


async def notify_unban(bot: Bot, owner_id: int, username: str, client: str | None) -> None:
    lines = [f"unbanned: @{username}"]
    if client:
        lines.append(f"client: {client}")
    lines.append(f"https://www.instagram.com/{username}/")
    text = "\n".join(lines)
    try:
        await bot.send_message(owner_id, text)
    except Exception:
        log.exception("telegram notify failed owner=%s", owner_id)
    hook = await db.get_webhook(owner_id)
    if hook and http:
        try:
            async with http.post(hook, json={"content": text}, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status >= 300:
                    log.warning("discord webhook %s for owner %s", resp.status, owner_id)
        except Exception:
            log.exception("discord notify failed owner=%s", owner_id)


async def worker(bot: Bot) -> None:
    assert http
    await asyncio.sleep(5)
    while True:
        try:
            rows = await db.pending_batch(CHECK_BATCH)
            for row in rows:
                result = await check_username(http, row["username"])
                label = await apply_result(bot, row, result, announce=True)
                log.info("watch @%s -> %s (%s)", row["username"], result, label)
                await asyncio.sleep(CHECK_GAP + random.uniform(0, 0.8))
        except Exception:
            log.exception("worker pass failed")
        jitter = CHECK_INTERVAL * random.uniform(0.85, 1.15)
        await asyncio.sleep(jitter)


async def cmd_start(message: Message) -> None:
    if await deny_if_locked(message):
        return
    await message.answer(HELP)


async def cmd_help(message: Message) -> None:
    if await deny_if_locked(message):
        return
    await message.answer(HELP)


async def cmd_id(message: Message) -> None:
    await message.answer(str(message.from_user.id))


async def cmd_allow(message: Message, command: CommandObject) -> None:
    if not is_owner(message):
        await message.answer("Owners only.")
        return
    raw = (command.args or "").strip()
    if not raw.isdigit():
        await message.answer("Usage: /allow <telegram user id>")
        return
    tid = int(raw)
    fresh = await db.allow(tid, message.from_user.id)
    if fresh:
        await message.answer(f"Access granted: {tid}")
    else:
        await message.answer(f"Already allowed: {tid}")


async def cmd_deny(message: Message, command: CommandObject) -> None:
    if not is_owner(message):
        await message.answer("Owners only.")
        return
    raw = (command.args or "").strip()
    if not raw.isdigit():
        await message.answer("Usage: /deny <telegram user id>")
        return
    tid = int(raw)
    if tid in OWNER_IDS:
        await message.answer("That id is an owner. Remove it from OWNER_IDS instead.")
        return
    removed = await db.deny(tid)
    await message.answer(f"Access removed: {tid}" if removed else f"Not in the list: {tid}")


async def cmd_allowed(message: Message) -> None:
    if not is_owner(message):
        await message.answer("Owners only.")
        return
    rows = await db.list_allowed()
    if not rows:
        await message.answer("Nobody allowed.")
        return
    lines = []
    for r in rows:
        tag = " owner" if r["telegram_id"] in OWNER_IDS else ""
        lines.append(f"{r['telegram_id']}{tag}  added {r['added_at']}")
    await message.answer("Allowed:\n" + "\n".join(lines))


async def cmd_check(message: Message, command: CommandObject) -> None:
    if await deny_if_locked(message):
        return
    _, names = parse_batch(command.args or "")
    if len(names) != 1:
        await message.answer("Usage: /check username")
        return
    assert http
    wait = await message.answer(f"checking @{names[0]}…")
    result = await check_username(http, names[0])
    await db.bump_stats(message.from_user.id, "check")
    if result == "blocked":
        await db.bump_stats(message.from_user.id, "blocked")
    elif result == "error":
        await db.bump_stats(message.from_user.id, "error")
    await wait.edit_text(f"@{names[0]}: {result}")


async def cmd_checkall(message: Message, command: CommandObject) -> None:
    if await deny_if_locked(message):
        return
    _, names = parse_batch(command.args or "")
    if not names:
        await message.answer("Usage: /checkall then usernames or links")
        return
    assert http
    wait = await message.answer(f"checking {len(names)}…")
    buckets: dict[str, list[str]] = defaultdict(list)
    for name in names:
        result = await check_username(http, name)
        await db.bump_stats(message.from_user.id, "check")
        if result == "blocked":
            await db.bump_stats(message.from_user.id, "blocked")
        elif result == "error":
            await db.bump_stats(message.from_user.id, "error")
        buckets[result].append(name)
        await asyncio.sleep(CHECK_GAP)
    lines = [f"checked {len(names)}"]
    for key in ("live", "unavailable", "blocked", "error"):
        group = buckets.get(key) or []
        if not group:
            continue
        lines.append(f"\n{key} ({len(group)})")
        lines.extend(f"@{n}" for n in group)
    await wait.edit_text("\n".join(lines)[:4000])


async def cmd_status(message: Message) -> None:
    if await deny_if_locked(message):
        return
    rows = await db.list_unbanned(message.from_user.id)
    if not rows:
        await message.answer("No unbanned accounts yet.")
        return
    groups: dict[str, list[str]] = defaultdict(list)
    for r in rows:
        key = r["client_name"] or "(no client)"
        groups[key].append(f"@{r['username']}  {r['unbanned_at']}")
    lines = [f"unbanned: {len(rows)}"]
    for client, items in groups.items():
        lines.append(f"\n{client}")
        lines.extend(items)
    text = "\n".join(lines)
    await message.answer(text[:4000])


async def cmd_list(message: Message) -> None:
    if await deny_if_locked(message):
        return
    rows = await db.list_pending(message.from_user.id)
    if not rows:
        await message.answer("Nothing pending.")
        return
    lines = [f"pending: {len(rows)}"]
    for r in rows:
        client = f" [{r['client_name']}]" if r["client_name"] else ""
        last = r["last_result"] or "not checked"
        lines.append(f"@{r['username']}{client} — {last}")
    await message.answer("\n".join(lines)[:4000])


async def cmd_stats(message: Message) -> None:
    if await deny_if_locked(message):
        return
    s = await db.get_stats(message.from_user.id)
    pending = await db.list_pending(message.from_user.id)
    done = await db.list_unbanned(message.from_user.id)
    await message.answer(
        "\n".join(
            [
                f"pending: {len(pending)}",
                f"unbanned: {len(done)}",
                f"checks: {s['checks']}",
                f"blocked: {s['blocked']}",
                f"errors: {s['errors']}",
                f"interval: ~{CHECK_INTERVAL}s",
            ]
        )
    )


async def cmd_discord(message: Message, command: CommandObject) -> None:
    if await deny_if_locked(message):
        return
    arg = (command.args or "").strip()
    if arg.lower() in {"off", "clear", "none"}:
        await db.set_webhook(message.from_user.id, None)
        await message.answer("Discord alerts off.")
        return
    if not arg.startswith("https://discord.com/api/webhooks/") and not arg.startswith(
        "https://discordapp.com/api/webhooks/"
    ):
        await message.answer("Usage: /discord https://discord.com/api/webhooks/…\n/discord off")
        return
    await db.set_webhook(message.from_user.id, arg)
    await message.answer("Discord webhook saved. Unban alerts will post there too.")


async def cmd_remove(message: Message, command: CommandObject) -> None:
    if await deny_if_locked(message):
        return
    _, names = parse_batch(command.args or "")
    if len(names) != 1:
        await message.answer("Usage: /remove username")
        return
    ok = await db.remove_watch(message.from_user.id, names[0])
    await message.answer(f"Removed @{names[0]}" if ok else f"Not watching @{names[0]}")


async def cmd_clear(message: Message) -> None:
    if await deny_if_locked(message):
        return
    n = await db.clear_done(message.from_user.id)
    await message.answer(f"Dropped {n} completed. Pending watches stay.")


async def cmd_over(message: Message) -> None:
    if await deny_if_locked(message):
        return
    n = await db.wipe(message.from_user.id)
    await message.answer(f"Wiped {n} watches, stats, and Discord webhook.")


async def on_text(message: Message, bot: Bot) -> None:
    if not message.text or message.text.startswith("/"):
        return
    if await deny_if_locked(message):
        return
    client, names = parse_batch(message.text)
    if not names:
        await message.answer("No usernames in that message.")
        return
    added, rewatch, exists = [], [], []
    for name in names:
        state = await db.add_watch(message.from_user.id, name, client)
        if state == "added":
            added.append(name)
        elif state == "rewatch":
            rewatch.append(name)
        else:
            exists.append(name)
    # immediate check so an already-live account pings now
    assert http
    live_now = []
    for name in added + rewatch:
        row = await db.get_watch(message.from_user.id, name)
        result = await check_username(http, name)
        label = await apply_result(bot, row, result, announce=True)
        if label == "live":
            live_now.append(name)
        await asyncio.sleep(CHECK_GAP)
    lines = []
    if client:
        lines.append(f"client: {client}")
    if added:
        lines.append("watching: " + ", ".join(f"@{n}" for n in added))
    if rewatch:
        lines.append("re-armed: " + ", ".join(f"@{n}" for n in rewatch))
    if exists:
        lines.append("already pending: " + ", ".join(f"@{n}" for n in exists))
    if live_now:
        lines.append("already live (alert sent): " + ", ".join(f"@{n}" for n in live_now))
    await message.answer("\n".join(lines)[:4000])


async def health(_request: web.Request) -> web.Response:
    return web.Response(text="ok")


async def main() -> None:
    global http
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN is not set")
    if not OWNER_IDS:
        raise SystemExit("OWNER_IDS is not set (comma-separated Telegram user ids)")
    await db.open()
    await db.seed_owners(OWNER_IDS)
    http = aiohttp.ClientSession()

    bot = Bot(BOT_TOKEN)
    dp = Dispatcher()

    dp.message.register(cmd_start, CommandStart())
    dp.message.register(cmd_help, Command("help"))
    dp.message.register(cmd_id, Command("id"))
    dp.message.register(cmd_allow, Command("allow"))
    dp.message.register(cmd_deny, Command("deny"))
    dp.message.register(cmd_allowed, Command("allowed"))
    dp.message.register(cmd_check, Command("check"))
    dp.message.register(cmd_checkall, Command("checkall"))
    dp.message.register(cmd_status, Command("status"))
    dp.message.register(cmd_list, Command("list"))
    dp.message.register(cmd_stats, Command("stats"))
    dp.message.register(cmd_discord, Command("discord"))
    dp.message.register(cmd_remove, Command("remove"))
    dp.message.register(cmd_clear, Command("clear"))
    dp.message.register(cmd_over, Command("over"))
    dp.message.register(on_text, F.text)

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("health on :%s  owners=%s  interval=%ss", PORT, sorted(OWNER_IDS), CHECK_INTERVAL)

    asyncio.create_task(worker(bot))
    try:
        await dp.start_polling(bot)
    finally:
        await http.close()
        await db.close()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
