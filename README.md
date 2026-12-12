# ig-watch

Telegram bot. Watches Instagram usernames until the public profile is reachable again, then pings the Telegram user who added it.

## Access

`OWNER_IDS` (env) are the only accounts that can grant or revoke access.

- `/allow 123456789` grants that Telegram user id
- `/deny 123456789` revokes it
- `/id` replies with the sender's Telegram user id so they can hand it to an owner

Everyone else gets "No access" plus their id. Watches are stored per Telegram id. One user cannot read another's list.

## Commands

Send `@user`, `user`, or `instagram.com/user`. First line `client: Name` tags that batch.

| Command | What it does |
|---|---|
| `/check username` | One profile, no watch |
| `/checkall` + list | One-shot bulk, no watch |
| `/status` | Unbanned so far, grouped by client |
| `/list` | Still pending |
| `/stats` | checks / blocked / errors |
| `/discord <webhook>` | Also POST unban alerts to Discord. `/discord off` clears it |
| `/remove username` | Stop one watch |
| `/clear` | Drop completed, keep pending |
| `/over` | Wipe that user's watches, stats, and webhook |
| `/help` | Command list |

## Instagram check

Three public requests, no login session:

1. `GET /api/v1/oembed/?url=https://www.instagram.com/{user}/`
2. `GET /api/v1/users/web_profile_info/?username={user}` with `X-IG-App-ID: 936619743392459`
3. HTML `GET /{user}/` looking for `og:type=profile` versus the "page isn't available" copy

Results: `live`, `unavailable`, `blocked`, `error`. Only `live` flips a watch to unbanned and fires the alert. `blocked` and `error` leave the watch pending. Adding an account that is already live alerts immediately.

Worker default: every ~180s (jitter 0.85–1.15), up to 25 accounts, 2.5s gap between requests.

## Railway

1. Create a bot with [@BotFather](https://t.me/BotFather). Copy the token.
2. New Railway project, root directory `igwatch` (or deploy this folder).
3. Variables:

```
BOT_TOKEN=...
OWNER_IDS=your_telegram_id
CHECK_INTERVAL=180
```

4. Start command is `python bot.py`. Health check path `/health`.
5. Message the bot `/id` if you do not know your id. Put that number in `OWNER_IDS` and redeploy if you guessed wrong. Then `/allow` other ids.

SQLite file `igwatch.db` lives on the container disk. Attach a Railway volume mounted at the working directory if you want the list to survive rebuilds. Set `DB_PATH` to a path on that volume.

## Proxies

Instagram blocks datacenter IPs, so Instagram requests rotate through a pool of free public HTTP proxies (refreshed every 10 min, dead ones dropped, working ones preferred). Free proxies are slow and often dead, so expect retries. Env: `USE_PROXIES=0` to go direct, `PROXY_TRIES` (8), `PROXY_TIMEOUT` (8s), `PROXY_REFRESH` (600s), `PROXY_URL` for your own proxy, tried first.
