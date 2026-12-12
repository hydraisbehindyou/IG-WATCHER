# python3, bot.py, CPython 3.11+, Railway
"""ig-watcher — Telegram bot that watches Instagram usernames until they are
publicly reachable again, then notifies the owner.

Env:
  BOT_TOKEN          BotFather token (required)
  OWNER_IDS          comma-separated Telegram user ids that can /allow /deny
  CHECK_INTERVAL     seconds between worker passes (default 60)
  CHECK_BATCH        pending accounts per pass (default 20)
  CHECK_GAP          seconds between individual Instagram requests (default 3.2)
  PORT               health server port (Railway sets this)
  DB_PATH            sqlite file path (default igwatch.db)
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
from collections import defaultdict
from datetime import datetime, timezone

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import Message

from db import DB
from ig import CheckResult, check_with_retry

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("igwatch")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
OWNER_IDS = {
    int(x)
    for x in os.environ.get("OWNER_IDS", "").replace(" ", "").split(",")
    if x.isdigit()
}
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "60"))
CHECK_BATCH = int(os.environ.get("CHECK_BATCH", "20"))
CHECK_GAP = float(os.environ.get("CHECK_GAP", "3.2"))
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
◈  *IG WATCHER*
_Silent monitoring for Instagram recoveries_

────────────────────
*Access*
`/allow` `/deny` `/allowed` `/id`

*Monitor*
Just drop usernames or links
`/watch` · `/unwatch` · `/check` · `/checkall`

*Reports*
`/status` · `/list` · `/stats`

*Alerts*
`/discord` · `/discord off`

*Cleanup*
`/clear` · `/over` · `/help`
────────────────────
`client: Name` on first line tags a batch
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
    stripped = URL_RE.sub(" ", body)
    stripped = AT_RE.sub(" ", stripped)
    for m in TOKEN_RE.finditer(stripped):
        push(m.group(1))
    return client, found


def fmt_followers(n: int | None) -> str:
    if n is None:
        return "—"
    return f"{n:,}"


def elapsed_str(added_at: str | None) -> str:
    if not added_at:
        return "—"
    try:
        start = datetime.strptime(added_at, "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
        delta = datetime.now(timezone.utc) - start
        total = max(0, int(delta.total_seconds()))
        h, rem = divmod(total, 3600)
        m, s = divmod(rem, 60)
        return f"{h}h {m}m {s}s"
    except Exception:
        return "—"


async def deny_if_locked(message: Message) -> bool:
    uid = message.from_user.id
    if uid in OWNER_IDS or await db.is_allowed(uid):
        return False
    if message.text and message.text.startswith("/"):
        await message.answer(
            f"◇  *Access restricted*\n\n"
            f"Your ID: `{uid}`\n"
            f"_Send this to an owner to request access._",
            parse_mode="Markdown",
        )
    return True


def is_owner(message: Message) -> bool:
    return message.from_user is not None and message.from_user.id in OWNER_IDS


async def apply_result(
    bot: Bot, row, result: CheckResult, announce: bool
) -> str:
    owner_id = row["owner_id"]
    await db.bump_stats(owner_id, "check")
    status = result.status
    if status == "blocked":
        await db.bump_stats(owner_id, "blocked")
        await db.mark_checked(row["id"], "blocked", became_live=False)
        return "blocked"
    if status == "error":
        await db.bump_stats(owner_id, "error")
        await db.mark_checked(row["id"], "error", became_live=False)
        return "error"
    if status == "live":
        await db.mark_checked(row["id"], "live", became_live=True)
        if announce:
            await notify_recovery(
                bot,
                owner_id,
                row["username"],
                row["client_name"],
                row["added_at"],
                result.followers,
            )
        return "live"
    await db.mark_checked(row["id"], "unavailable", became_live=False)
    return "unavailable"


async def notify_recovery(
    bot: Bot,
    owner_id: int,
    username: str,
    client: str | None,
    added_at: str | None,
    followers: int | None,
) -> None:
    elapsed = elapsed_str(added_at)
    fol = fmt_followers(followers)

    text = (
        f"✦  *USERNAME UNBANNED*\n"
        f"────────────────────\n"
        f"◈  [@{username}](https://www.instagram.com/{username}/)\n"
        f"◈  Status · *Active*\n"
        f"◈  Followers · `{fol}`\n"
        f"◈  Elapsed · `{elapsed}`\n"
    )
    if client:
        text += f"◈  Client · `{client}`\n"
    text += (
        f"────────────────────\n"
        f"[View Profile](https://www.instagram.com/{username}/)"
    )

    try:
        await bot.send_message(
            owner_id,
            text,
            parse_mode="Markdown",
            disable_web_page_preview=False,
        )
    except Exception:
        log.exception("telegram notify failed owner=%s", owner_id)

    hook = await db.get_webhook(owner_id)
    if hook and http:
        plain = (
            f"✦ USERNAME UNBANNED\n"
            f"@{username} is active again\n"
            f"Followers: {fol} · Elapsed: {elapsed}\n"
            f"https://www.instagram.com/{username}/"
        )
        if client:
            plain += f"\nClient: {client}"
        try:
            async with http.post(
                hook,
                json={"content": plain},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status >= 300:
                    log.warning("discord webhook %s for owner %s", resp.status, owner_id)
        except Exception:
            log.exception("discord notify failed owner=%s", owner_id)


async def worker(bot: Bot) -> None:
    assert http
    await asyncio.sleep(4)
    while True:
        try:
            rows = await db.pending_batch(CHECK_BATCH)
            for row in rows:
                result = await check_with_retry(http, row["username"])
                label = await apply_result(bot, row, result, announce=True)
                log.info("watch @%s → %s", row["username"], label)
                await asyncio.sleep(CHECK_GAP + random.uniform(0.3, 1.1))
        except Exception:
            log.exception("worker pass failed")
        jitter = CHECK_INTERVAL * random.uniform(0.85, 1.15)
        await asyncio.sleep(jitter)


async def cmd_start(message: Message) -> None:
    if await deny_if_locked(message):
        return
    await message.answer(HELP, parse_mode="Markdown")


async def cmd_help(message: Message) -> None:
    if await deny_if_locked(message):
        return
    await message.answer(HELP, parse_mode="Markdown")


async def cmd_id(message: Message) -> None:
    await message.answer(
        f"◈  *Your Telegram ID*\n`{message.from_user.id}`",
        parse_mode="Markdown",
    )


async def cmd_allow(message: Message, command: CommandObject) -> None:
    if not is_owner(message):
        await message.answer("◇  Owners only.", parse_mode="Markdown")
        return
    raw = (command.args or "").strip()
    if not raw.isdigit():
        await message.answer("◇  Usage: `/allow <telegram_id>`", parse_mode="Markdown")
        return
    tid = int(raw)
    fresh = await db.allow(tid, message.from_user.id)
    if fresh:
        await message.answer(f"✦  Access granted\n`{tid}`", parse_mode="Markdown")
    else:
        await message.answer(f"◈  Already allowed\n`{tid}`", parse_mode="Markdown")


async def cmd_deny(message: Message, command: CommandObject) -> None:
    if not is_owner(message):
        await message.answer("◇  Owners only.", parse_mode="Markdown")
        return
    raw = (command.args or "").strip()
    if not raw.isdigit():
        await message.answer("◇  Usage: `/deny <telegram_id>`", parse_mode="Markdown")
        return
    tid = int(raw)
    if tid in OWNER_IDS:
        await message.answer(
            "◇  That ID is an owner.\n_Remove it from `OWNER_IDS` instead._",
            parse_mode="Markdown",
        )
        return
    removed = await db.deny(tid)
    if removed:
        await message.answer(f"✦  Access removed\n`{tid}`", parse_mode="Markdown")
    else:
        await message.answer(f"◈  Not in list\n`{tid}`", parse_mode="Markdown")


async def cmd_allowed(message: Message) -> None:
    if not is_owner(message):
        await message.answer("◇  Owners only.", parse_mode="Markdown")
        return
    rows = await db.list_allowed()
    if not rows:
        await message.answer("◈  No users allowed yet.", parse_mode="Markdown")
        return
    lines = ["◈  *Allowed Users*", "────────────────────"]
    for r in rows:
        tag = "  · owner" if r["telegram_id"] in OWNER_IDS else ""
        lines.append(f"`{r['telegram_id']}`{tag}")
    await message.answer("\n".join(lines), parse_mode="Markdown")


async def cmd_check(message: Message, command: CommandObject) -> None:
    if await deny_if_locked(message):
        return
    _, names = parse_batch(command.args or "")
    if len(names) != 1:
        await message.answer("◇  Usage: `/check username`", parse_mode="Markdown")
        return
    assert http
    wait = await message.answer(
        f"◈  Checking `@{names[0]}`…", parse_mode="Markdown"
    )
    result = await check_with_retry(http, names[0])
    await db.bump_stats(message.from_user.id, "check")
    if result.status == "blocked":
        await db.bump_stats(message.from_user.id, "blocked")
    elif result.status == "error":
        await db.bump_stats(message.from_user.id, "error")

    if result.status == "live":
        fol = fmt_followers(result.followers)
        text = (
            f"✦  `@{names[0]}`\n"
            f"────────────────────\n"
            f"Status · *Active*\n"
            f"Followers · `{fol}`"
        )
    elif result.status == "unavailable":
        text = (
            f"◇  `@{names[0]}`\n"
            f"────────────────────\n"
            f"Status · *Unavailable*"
        )
    elif result.status == "blocked":
        text = (
            f"◇  `@{names[0]}`\n"
            f"────────────────────\n"
            f"Status · *Rate-limited*\n"
            f"_Try again in a moment_"
        )
    else:
        text = (
            f"◇  `@{names[0]}`\n"
            f"────────────────────\n"
            f"Status · *Error*"
        )
    await wait.edit_text(text, parse_mode="Markdown")


async def cmd_checkall(message: Message, command: CommandObject) -> None:
    if await deny_if_locked(message):
        return
    _, names = parse_batch(command.args or "")
    if not names:
        await message.answer(
            "◇  Usage: `/checkall` + usernames", parse_mode="Markdown"
        )
        return
    assert http
    wait = await message.answer(
        f"◈  Checking *{len(names)}* accounts…", parse_mode="Markdown"
    )
    buckets: dict[str, list[str]] = defaultdict(list)
    for name in names:
        result = await check_with_retry(http, name)
        await db.bump_stats(message.from_user.id, "check")
        if result.status == "blocked":
            await db.bump_stats(message.from_user.id, "blocked")
        elif result.status == "error":
            await db.bump_stats(message.from_user.id, "error")
        if result.status == "live":
            fol = fmt_followers(result.followers)
            buckets["live"].append(f"`@{name}`  ·  {fol}")
        else:
            buckets[result.status].append(f"`@{name}`")
        await asyncio.sleep(CHECK_GAP)

    lines = [f"◈  *Checked {len(names)} accounts*", "────────────────────"]
    order = [
        ("live", "✦ Active"),
        ("unavailable", "◇ Unavailable"),
        ("blocked", "◇ Rate-limited"),
        ("error", "◇ Error"),
    ]
    for key, title in order:
        group = buckets.get(key) or []
        if not group:
            continue
        lines.append(f"\n{title}  ({len(group)})")
        lines.extend(group)
    await wait.edit_text("\n".join(lines)[:4000], parse_mode="Markdown")


async def cmd_status(message: Message) -> None:
    if await deny_if_locked(message):
        return
    rows = await db.list_unbanned(message.from_user.id)
    if not rows:
        await message.answer(
            "◈  *Unbanned Accounts*\n"
            "────────────────────\n"
            "_None have come back yet._",
            parse_mode="Markdown",
        )
        return
    groups: dict[str, list[str]] = defaultdict(list)
    for r in rows:
        key = r["client_name"] or "General"
        groups[key].append(f"`@{r['username']}`  ·  {r['unbanned_at']}")
    lines = [
        f"✦  *Unbanned Accounts*  ·  {len(rows)}",
        "────────────────────",
    ]
    for client, items in groups.items():
        lines.append(f"\n◈  *{client}*")
        lines.extend(items)
    await message.answer("\n".join(lines)[:4000], parse_mode="Markdown")


async def cmd_list(message: Message) -> None:
    if await deny_if_locked(message):
        return
    rows = await db.list_pending(message.from_user.id)
    if not rows:
        await message.answer(
            "◈  *Watching*\n"
            "────────────────────\n"
            "_Nothing yet — drop some usernames or links._",
            parse_mode="Markdown",
        )
        return
    lines = [
        f"◈  *Watching*  ·  {len(rows)}",
        "────────────────────",
    ]
    for r in rows:
        client = f"  ·  {r['client_name']}" if r["client_name"] else ""
        last = r["last_result"] or "pending"
        if last == "blocked":
            last = "rate-limited"
        elif last == "live":
            last = "active"
        lines.append(f"`@{r['username']}`{client}\n    ↳ {last}")
    await message.answer("\n".join(lines)[:4000], parse_mode="Markdown")


async def cmd_stats(message: Message) -> None:
    if await deny_if_locked(message):
        return
    s = await db.get_stats(message.from_user.id)
    pending = await db.list_pending(message.from_user.id)
    done = await db.list_unbanned(message.from_user.id)
    await message.answer(
        "◈  *Stats*\n"
        "────────────────────\n"
        f"Watching · `{len(pending)}`\n"
        f"Unbanned · `{len(done)}`\n"
        f"Checks · `{s['checks']}`\n"
        f"Rate-limited · `{s['blocked']}`\n"
        f"Errors · `{s['errors']}`\n"
        f"Interval · `~{CHECK_INTERVAL}s`",
        parse_mode="Markdown",
    )


async def cmd_discord(message: Message, command: CommandObject) -> None:
    if await deny_if_locked(message):
        return
    arg = (command.args or "").strip()
    if arg.lower() in {"off", "clear", "none"}:
        await db.set_webhook(message.from_user.id, None)
        await message.answer("◈  Discord alerts disabled.", parse_mode="Markdown")
        return
    if not (
        arg.startswith("https://discord.com/api/webhooks/")
        or arg.startswith("https://discordapp.com/api/webhooks/")
    ):
        await message.answer(
            "◇  Usage\n"
            "`/discord <webhook_url>`\n"
            "`/discord off`",
            parse_mode="Markdown",
        )
        return
    await db.set_webhook(message.from_user.id, arg)
    await message.answer(
        "✦  Discord webhook saved\n_Recoveries will post there too._",
        parse_mode="Markdown",
    )


async def cmd_remove(message: Message, command: CommandObject) -> None:
    if await deny_if_locked(message):
        return
    _, names = parse_batch(command.args or "")
    if len(names) != 1:
        await message.answer(
            "◇  Usage: `/unwatch username`", parse_mode="Markdown"
        )
        return
    ok = await db.remove_watch(message.from_user.id, names[0])
    if ok:
        await message.answer(
            f"✦  Stopped watching `@{names[0]}`", parse_mode="Markdown"
        )
    else:
        await message.answer(
            f"◈  Not watching `@{names[0]}`", parse_mode="Markdown"
        )


async def _add_and_check(
    message: Message, bot: Bot, client: str | None, names: list[str]
) -> None:
    added, rewatch, exists = [], [], []
    for name in names:
        state = await db.add_watch(message.from_user.id, name, client)
        if state == "added":
            added.append(name)
        elif state == "rewatch":
            rewatch.append(name)
        else:
            exists.append(name)

    assert http
    for name in added + rewatch:
        row = await db.get_watch(message.from_user.id, name)
        if not row:
            continue
        result = await check_with_retry(http, name)
        await apply_result(bot, row, result, announce=True)
        await asyncio.sleep(CHECK_GAP)

    watching = added + rewatch
    if watching:
        count = len(watching)
        names_fmt = "  ".join(f"`@{n}`" for n in watching)
        text = (
            f"✦  *Now Monitoring*  ·  {count}\n"
            f"────────────────────\n"
            f"{names_fmt}\n\n"
            f"_I'll ping you the moment it's active._\n"
            f"Checking every `~{CHECK_INTERVAL}s`"
        )
        if client:
            text = f"◈  Client · *{client}*\n\n" + text
        await message.answer(text, parse_mode="Markdown")
    elif exists:
        names_fmt = "  ".join(f"`@{n}`" for n in exists)
        await message.answer(
            f"◈  Already watching\n{names_fmt}",
            parse_mode="Markdown",
        )


async def cmd_watch(message: Message, command: CommandObject, bot: Bot) -> None:
    if await deny_if_locked(message):
        return
    client, names = parse_batch(command.args or "")
    if not names:
        await message.answer(
            "◇  Usage: `/watch user1 user2 …`\n"
            "_or just send the usernames without a command._",
            parse_mode="Markdown",
        )
        return
    await _add_and_check(message, bot, client, names)


async def cmd_clear(message: Message) -> None:
    if await deny_if_locked(message):
        return
    n = await db.clear_done(message.from_user.id)
    await message.answer(
        f"✦  Cleared `{n}` recovered\n_Pending watches remain._",
        parse_mode="Markdown",
    )


async def cmd_over(message: Message) -> None:
    if await deny_if_locked(message):
        return
    n = await db.wipe(message.from_user.id)
    await message.answer(
        f"✦  Wiped `{n}` watches\n_Stats and Discord webhook cleared._",
        parse_mode="Markdown",
    )


async def on_text(message: Message, bot: Bot) -> None:
    if not message.text or message.text.startswith("/"):
        return
    if await deny_if_locked(message):
        return
    client, names = parse_batch(message.text)
    if not names:
        await message.answer(
            "◇  No usernames found in that message.", parse_mode="Markdown"
        )
        return
    await _add_and_check(message, bot, client, names)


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
    http = aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(limit=12, ttl_dns_cache=300),
        trust_env=True,
    )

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
    dp.message.register(cmd_watch, Command("watch"))
    dp.message.register(cmd_remove, Command("remove"))
    dp.message.register(cmd_remove, Command("unwatch"))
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
    log.info(
        "health on :%s  owners=%s  interval=%ss  batch=%s",
        PORT,
        sorted(OWNER_IDS),
        CHECK_INTERVAL,
        CHECK_BATCH,
    )

    asyncio.create_task(worker(bot))
    try:
        await dp.start_polling(bot)
    finally:
        await http.close()
        await db.close()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
