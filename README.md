## ⚡ Quick Install (copy/paste)

```bash
# with curl (recommended: -f aborts instead of saving an error page)
curl -fsSL https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/install.sh -o install.sh
bash install.sh

# with wget
wget -q https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/install.sh -O install.sh
bash install.sh
```


```bash
wget https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/uninstall.sh

bash uninstall.sh
```

Or run it without saving anything to disk:

```bash
curl -fsSL https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/install.sh | bash
# …or: wget -qO- https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/install.sh | bash
```

> ⚠️ **Download scripts from `raw.githubusercontent.com`, never from `github.com/…/blob/…`.**
> A `blob` URL is GitHub's HTML *viewer page*, so `wget …/blob/main/install.sh` stores ~700 KB of
> HTML in a file called `install.sh` — and running that fails with
> ``line 7: syntax error near unexpected token `newline'`` / `` `<!DOCTYPE html>'``.
> The same page comes back for a **renamed repository**, because `raw.githubusercontent.com`
> does not follow renames. See [Troubleshooting](#-troubleshooting).

## ⚡ Quick Uninstall (copy/paste)

```bash
curl -fsSL https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/uninstall.sh | bash
# …or: wget -qO- https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/uninstall.sh | bash
# …or, from a checkout:
bash uninstall.sh
```

The uninstaller **asks what to remove**:

| Choice | What happens |
|---|---|
| **1) Erase EVERYTHING** | Removes everything `install.sh` created: systemd service, bot process, cron entry, the whole install directory — **including `config.json` and `data.json`** |
| **2) Keep my data** | Same, but `config.json` + `data.json` (+ `.env`) are saved to a `~/p2p-bot-backup-<date>/` folder first, so a later reinstall starts where you left off |
| **3) Cancel** | Removes nothing |

Non-interactive: `bash uninstall.sh --full` (erase everything), `bash uninstall.sh --keep-data` (save the json data), add `--yes` to skip the confirmation. Without a terminal it always keeps the data. apt packages (`python3`, `git`, `curl`, …) are never removed — other software may need them.


# 🤖 P2P Merchant Price Bot

Telegram bot that watches your favourite **P2P merchants** on **Binance · Bybit · OKX · Bitget** and posts their best **sell** / **buy** prices to your Telegram group — automatically, every time the price changes.

---

## ⚡ One-Click Install

Pick the installer that matches your machine — all four ask for your **bot token** (from [@BotFather](https://t.me/BotFather) → `/newbot`) and your **Telegram ID** (from [@userinfobot](https://t.me/userinfobot)), then start the bot.

| Installer | Best for | What it does |
|---|---|---|
| `install.sh` | Ubuntu/Debian **VPS with systemd** | venv + systemd service (auto-restart & reboot-safe) |
| `install-docker.sh` | Any machine **with Docker**, incl. macOS | Docker Compose container (`restart: unless-stopped`) |
| `install-local.sh` | **macOS / Linux without systemd / WSL** | venv + nohup + launchd (macOS) or cron `@reboot` autostart |
| **python3 one-liner** | **Any machine with Python 3** (no curl / wget needed) | Downloads + runs `install-local.sh` in one command |
| **Vercel** — [Option E](#option-e--vercel-serverless-nothing-to-keep-running) | **Serverless hosting, nothing to keep running** (free plan) | Webhook + Vercel Cron (`api/`, `vercel.json`), state in a KV/Redis store |

> **curl or wget — your choice.** Every one-liner below is shown with both `curl` and `wget`; they are interchangeable. Inside the scripts the same applies: downloads automatically use **curl → wget → python3**, whichever exists on the box, and `git` is optional (a tarball is fetched instead when git is missing). Force a specific tool with `DOWNLOADER=wget`.

### Choose the state database

Set `P2P_STATE_BACKEND` in `.env` (or as an environment variable) to choose where
**groups, merchants, settings and last prices** are stored:

| Value | Behaviour | Best for |
|---|---|---|
| `auto` (default) | Uses Redis/KV when a complete REST URL + token is configured; otherwise uses `data.json`. | Most installs; keeps backwards-compatible automatic selection. |
| `file` | Uses the local `data.json`, even if deployment-managed Redis credentials exist. A Telegram-selected custom database takes priority until reset. | A single VPS/Docker bot that must stay local. |
| `redis` | Requires a Redis-compatible REST store (Vercel KV or Upstash). It does **not** fall back to a separate file if credentials are missing: the bot starts, but remembers nothing until the pair exists (or `/database` connects one). | Vercel, multiple bot instances, or shared durable state. |

```env
# Local / Docker JSON file
P2P_STATE_BACKEND=file
P2P_DATA_DIR=/var/lib/p2p-bot

# Or a shared Vercel KV / Upstash Redis store
P2P_STATE_BACKEND=redis
KV_REST_API_URL=https://your-store.upstash.io
KV_REST_API_TOKEN=your-token

# Upstash's own names work too (copy the two lines the dashboard shows)
UPSTASH_REDIS_REST_URL=https://superb-xxxxx.upstash.io
UPSTASH_REDIS_REST_TOKEN=gQAA…
```

With `auto` (the default) either pair is picked up with no other setting, and the
same two lines can be pasted in a private Telegram chat instead of a redeploy —
see [Add or switch a custom database in Telegram](#add-or-switch-a-custom-database-in-telegram).
In Docker the pair goes in `.env` next to the compose file
(`docker compose` reads it); the container image ships every module `/database`
needs.

The setup page intentionally has **no database selector or credential fields**.
Use `P2P_STATE_BACKEND` in the deployment environment or
`python setup_cli.py --state-backend file|redis` to choose a backend.
`python setup_cli.py` also asks, after the bot settings, which database to connect —
SQLite, MySQL / MariaDB, PostgreSQL, MongoDB or Redis — one question at a time, and
tests it before saving. Press **0** to skip it and connect one later in Telegram. Keep the
Redis REST pair in `.env` / deployment environment; for Vercel, the terminal
wizard can push provided values with `--vercel-env` (then redeploy). The
`P2P_STORAGE_BACKEND` alias is accepted.

#### First start: the two steps the bot needs

The bot can start with almost nothing, but it cannot **post prices** with
nothing — so while that is still true, `/start` in a private chat with an admin
opens a short checklist **instead of** the panel. It is the whole reply: two
required steps and one optional store, with nothing else on screen to read past.

1. **⬜ Where prices go** — add the bot to your group (or channel), then tap
   👥 **Set group** / 📢 **Set channel**. Either destination is enough; the bot
   posts to both when both are set.
2. **⬜ At least one merchant** — paste the merchant's **public profile link**
   in the chat (OKX, Binance, Bybit or Bitget); ➕ **Add merchant** shows the
   example. Prices come from the merchants you add this way.
3. **⬜ Database** — *recommended, not required*: without one a restart forgets
   the group, merchants and prices. Connect one with ⚡ **Quick connect** (or
   `/database`); on Vercel this is the difference between remembering and not.

The checklist is the start screen until steps 1 and 2 are done: every `/start`
re-opens it (so a half-finished setup is always one command away, and nothing is
missed on a host that forgot the state). **🎛 Open panel** at the bottom is the way
to the full panel, which also keeps a **🚀 Finish setup (N left)** button, and
**📊 Post prices now** / **🟢 Auto** refuse to start — they answer with the
checklist and name the exact missing step instead of doing nothing. **🔄 Re-check**
refreshes it after a step is completed elsewhere (for example after `/setgroup`
inside the group). Once the two required steps are complete `/start` answers with
the panel again, and the optional database question is asked ahead of it — once.

#### Start with no database at all

A database is **not required to start**. With only `BOT_TOKEN` and `ADMIN_IDS`
the bot comes up on every host, including Vercel, and a store is connected
whenever you want from Telegram:

* once the required first-start steps above are done, `/start` → the bot **asks
  you to add database support** and offers every database type as a button:
  MySQL / MariaDB, PostgreSQL, MongoDB, Redis, SQLite, or a Redis REST endpoint
  (Upstash / Vercel KV). Tap one, send the connection URI, and the bot tests it
  before switching — or tap **⏳ Later** and the bot keeps running as it is (the
  ask is made once; the panel shows **🗄 Database: NOT connected ⚠️** and what
  that costs while nothing is connected).
* `/database` → **➕ Add / change database** opens the same type chooser at any
  time; nothing has to be redeployed. **⚡ Quick connect** is the shortcut for the
  common services (Neon, Supabase, Railway, Atlas, Upstash, Redis Cloud, or a
  local server): the provider's port, database, user and TLS are pre-filled, so
  only the endpoint host and the password are left to send.

On a host whose filesystem cannot survive a request (Vercel) the bot keeps the
values it needs — including the database you connect later — in a **pinned
message of the admin chat**: the message is sealed with your bot token (the chat
shows ciphertext, never the token) and is read back with `getChat` on the next
start, so a recycled instance reconnects by itself. The bot verifies the copy
after writing it and says so if it cannot read it back. `P2P_TELEGRAM_SETTINGS`
controls that behaviour:

| Value | Behaviour |
|---|---|
| `auto` (default) | Use the pinned chat copy only where a local settings file cannot survive (Vercel). |
| `on` | Always use it (any host) — one pinned message per admin chat. |
| `off` | Never; settings live in `runtime_config.json` (temporary on Vercel). |

> The chat copy holds **settings**, not state: the group, the merchants and the
> prices still need a real database to be shared and durable. Deleting the pinned
> message (or changing the bot token) makes the bot forget a Telegram-connected
> database; a KV/REST pair in the deployment environment remains the permanent,
> preferred place for heavy use.

#### Add or switch a custom database in Telegram

An admin can manage the shared store from a private chat with the bot — **all
database types are supported**:

1. Send `/database` (or open **⚙️ Settings → 🗄 Database**).
2. Tap **➕ Add / change database** and pick the type. The bot asks for one
   connection URI (SQLite: a file path) and tests it before switching:

   | Type | Example connection URI |
   |---|---|
   | 🐬 MySQL / MariaDB | `mysql://user:password@db-host:3306/p2p` (or `mariadb://…`) |
   | 🐘 PostgreSQL | `postgres://user:password@db-host:5432/p2p` (or `postgresql://…`) |
   | 🍃 MongoDB | `mongodb://user:password@db-host:27017/p2p` (or `mongodb+srv://…`) |
   | 🔴 Redis | `redis://user:password@db-host:6379/0` (or `rediss://…`) |
   | 🗃 SQLite | `sqlite:///home/user/p2p-bot.db` (or the plain file path) |
   | ⚡ Redis REST | `https://…` REST URL **and** its token (Upstash / Vercel KV) |

3. The bot tests the connection before switching and copies the live group,
   merchants and settings to the new store. Passwords and tokens are never
   repeated in the bot's reply.

**One tap: provider presets.** **⚡ Quick connect** — and, after picking a type,
the preset buttons above the URI prompt — lists the services people actually use — Neon, Supabase, Railway (PostgreSQL and MySQL), MongoDB Atlas,
Upstash and Redis Cloud, plus a *local* preset for a server on the same machine or
Docker network. A preset already knows that provider's port, database name, user
and TLS requirement (`sslmode=require`, `rediss://`, `mongodb+srv://`), so the bot
asks only for what is unique to your instance — normally the endpoint host (copied
from the provider dashboard) and the password:

| Preset | You send | The preset fills in |
|---|---|---|
| 🟢 Neon | endpoint host + password | port 5432, `neondb`, user `neondb_owner`, TLS |
| 🟩 Supabase | direct host + password | port 5432, `postgres`, TLS |
| 🚂 Railway Postgres / MySQL | host, port, password | database `railway`, user `postgres` / `root` |
| 🍃 MongoDB Atlas | cluster host, user, password | `mongodb+srv://`, database `p2p` |
| ⚡ Upstash Redis (TCP) | endpoint host + password | port 6379, user `default`, `rediss://` |
| 🔴 Redis Cloud | host, port, password | user `default`, `rediss://` |
| 🖥 Local PostgreSQL / MySQL / MongoDB / Redis | host (or just the password) | standard port, `p2p` database and user |

Tap **⏭ Use suggested** to keep a value the prompt offers, and **⚡ Pick another
provider** on any question to change your mind. The connection is tested (and
your current data carried over) before anything is switched, exactly like the
step-by-step form. Every preset is a shortcut, not a limitation: the full URI
form below still reaches any host.

**No URI to write? Use the step-by-step form.** Tap **🧩 Enter details step by step**
instead of pasting a URI (MySQL / MariaDB, PostgreSQL, MongoDB or Redis). The bot asks
one question at a time — server address, port (suggested), database name, user, password —
and builds the connection itself, so a password with `@`, `/`, `#` or `%` needs no
escaping. Tap **⏭ Use suggested** (or **⏭ Skip**) to keep a suggested value, `/cancel` to stop.
The password is never kept in the bot's draft. A failed test starts again at the first question
with your answers kept as suggestions.

For a single-machine install, **🗃 SQLite → ✅ Use default file** connects a local database
in one tap, at `p2p-bot.db` next to the bot's data (or in `P2P_DATA_DIR`). It is not offered on
Vercel, which discards local files.

**Hosted providers work as they publish themselves.** The TLS options a
provider puts on the connection string are read and honoured instead of
making the URI unusable: `?sslmode=require` (Neon, Supabase, RDS),
`?ssl=true` / `sslmode=required` (PlanetScale and friends), `?sslmode=verify-full`
+ `?sslrootcert=…` to check the server's certificate, `?sslmode=disabled` to
force the plain connection. A PostgreSQL URI without any option follows libpq's
own default and **tries TLS first**, falling back to a plaintext connection only
when the server says it has none; MongoDB keeps working with `mongodb+srv://…`
(TLS implied) or an explicit `?tls=true`. When a connection fails, the bot's
reply now carries the driver's actual reason — so *"did not answer"* comes with
`password authentication failed`, `Connection refused` or `Server refuses SSL`
attached instead of a shrug, and never with the password.

**No need to tap a button first.** A connection pasted into the private chat is
recognized on its own — the URI names its own type — and so is the two-line
snippet every Redis-REST provider hands out:

```
UPSTASH_REDIS_REST_URL="https://superb-xxxxx.upstash.io"
UPSTASH_REDIS_REST_TOKEN="gQAA…"
```

Paste both lines in one message (or just the URL, then the token) and the bot
tests and switches. `KV_REST_API_URL` + `KV_REST_API_TOKEN` (Vercel KV) and
`REDIS_REST_URL` + `REDIS_REST_TOKEN` are recognized the same way, quotes and a
leading `export` included. `/database <uri>` works for a single-line URI too.
This also means the type chooser cannot be broken by a host that recycles the
instance between the button tap and the URI (Vercel): the URI alone is enough.

The custom database overrides the deployment's normal store without changing
those environment variables (it is remembered as `P2P_CUSTOM_DB_URL` in the
bot's runtime settings — the same value can be set in the deployment
environment to skip the chat flow). **↩️ Use deployment database** verifies the
fallback store before switching back. Credentials are stored in the bot's
runtime settings, not in the browser UI. The drivers ship with the bot
(`PyMySQL`, `pg8000`, `pymongo`, `redis`); if a deployment is missing one, the
bot says which `pip install` line fixes it.

> **Vercel:** you do not need to create anything before deploying. Open the bot,
> send `/database`, and connect the store there — the credentials are kept in a
> pinned message of that chat so a restarted instance finds them again. Connecting
> Upstash for Redis in **Vercel → Storage** (which writes `KV_REST_API_URL` +
> `KV_REST_API_TOKEN` into the environment) and redeploying works just as well and
> is preferred for heavy use. The setup and status web pages show read-only
> database health; they do not accept database credentials. `python setup_cli.py`
> remains the terminal alternative.

### Option A — VPS with systemd (recommended)

Paste this on a fresh Ubuntu VPS (20.04 / 22.04 / 24.04):

```bash
# with curl
curl -fsSL https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/install.sh | bash

# with wget
wget -qO- https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/install.sh | bash
```

### Option B — Docker (macOS, Windows, any Linux)

```bash
# with curl
curl -fsSL https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/install-docker.sh | bash

# with wget
wget -qO- https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/install-docker.sh | bash
```

The script checks/installs Docker, creates `config.json` + `.env`, and runs `docker compose up -d --build`.

### Option C — Local / no systemd (laptops, WSL, shared hosting)

```bash
# with curl
curl -fsSL https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/install-local.sh | bash

# with wget
wget -qO- https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/install-local.sh | bash
```

### Option D — Python 3 (no curl / no wget)

One-click install with nothing but **Python 3** installed. It downloads `install-local.sh` and runs it:

```bash
python3 -c "import urllib.request as u;print(u.urlopen('https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/install-local.sh').read().decode())" | bash
```

> This is the same local / no-systemd install as **Option C**, just launched by Python instead of `curl` or `wget`.

### Option E — Vercel (serverless, nothing to keep running)

[![Deploy with Vercel](https://vercel.com/button)](https://vercel.com/new/clone?repository-url=https%3A%2F%2Fgithub.com%2Fsarakmacbook%2FOKX_Telegram_P2P_Price_Bot&env=BOT_TOKEN,ADMIN_IDS&envDescription=BOT_TOKEN%20and%20ADMIN_IDS%20are%20required%3B%20no%20database%20needed%20to%20start%20%E2%80%94%20connect%20one%20later%20with%20%2Fdatabase%20in%20Telegram%2C%20or%20Upstash%20for%20Redis%20in%20Vercel%20Storage&project-name=p2p-price-bot)

Vercel has no long-running process, so there the bot runs in **webhook mode**:
Telegram pushes every update to `/api/webhook` and a **Vercel Cron** calls
`/api/tick` to post the prices — the same bot, the same panel, the same handlers.

1. **Import** this repository into Vercel ([deploy button](https://vercel.com/new/clone?repository-url=https%3A%2F%2Fgithub.com%2Fsarakmacbook%2FOKX_Telegram_P2P_Price_Bot) or `npx vercel`).
2. **Set `BOT_TOKEN` + `ADMIN_IDS`** — that is all that is required. A KV/Redis store is **optional at first**: with Vercel → Storage → *Upstash for Redis* → connect to the project it is wired up before the first request; without it the bot still starts and you connect a store later with `/database` in Telegram.
3. **Deploy**, then open `https://<your-app>.vercel.app/`. The first-start web UI shows a redacted checklist and a form for the Telegram token/admin IDs and optional bot settings; it does **not** expose database controls or credentials. The database line explains what a missing store costs and how to connect one later, and the page registers the Telegram webhook once the token and admin id are there. Custom database changes are made in Telegram with `/database`. Once running, that same page is the health page: it registers/re-checks the webhook, **knocks on the deployment's own public URL to confirm Telegram can reach it**, and shows **Last cron run** — so "registered but unreachable" (Vercel Deployment Protection answering `401`, a domain answering `404`) can no longer look healthy while the bot stays silent.
4. Prefer a terminal? `python setup_cli.py` can configure the bot and state backend in the same settings store. Every question can be skipped with **Enter** — and `python setup_cli.py --skip` prints the web UI address, so you can finish the bot settings in the browser later (`--show` prints stored values redacted).
5. In Telegram: `/start` → **👥 Set group** → paste a merchant URL → **🟢 Auto: ON**.

> 🌍 The functions run in `fra1` (EU): the exchange P2P APIs geo-block US IPs
> (Binance answers HTTP 451 there), so Vercel's default US region serves no
> prices. [`vercel.json`](vercel.json) already sets this for you.
>
> ⏰ **Free (Hobby) plan**: crons may only run **once a day** — a faster schedule
> fails the deployment. On **Pro** set `"schedule": "* * * * *"` in
> [`vercel.json`](vercel.json) for live prices, or keep the free plan and let an
> external scheduler call `/api/tick` (see [VERCEL.md](VERCEL.md#5-the-cron--how-often-prices-are-checked)).
> The status page and the Telegram panel show when the cron last ran, so a
> schedule that never fired is visible instead of silent.

Full walkthrough, environment variables, endpoints and troubleshooting:
**[VERCEL.md](VERCEL.md)**.

#### Reconfiguring a running deployment

Change the bot token, admins, asset/fiat pair and interval through the setup
form (with `/setup` or the one-time reconfigure link). Database management is
separate: send `/database` in a private Telegram chat to add, replace or remove
a custom Redis REST endpoint. The bot verifies the new connection and migrates
its current state before switching.

The web checklist reports a missing or unreachable database but does not accept
its credentials. Nothing has to be fixed in the Vercel dashboard first: the bot
runs with its token and admin id alone, and `/database` connects (or replaces) a
store from Telegram — including on a deployment that never had one. A KV/Redis
pair in the deployment environment is still the better answer for heavy use; the
checklist says which variables to set when it detects one.

<details>
<summary>No curl and no wget? (python3 / PowerShell / manual)</summary>

**python3 (any Linux/macOS with Python 3):** use **Option D** above — one command, no curl/wget needed.

**Windows PowerShell** (then run it with WSL or Git Bash):

```powershell
Invoke-WebRequest https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/install-local.sh -OutFile install-local.sh
bash install-local.sh
```

**Fully manual — download the archive, no git needed:**

```bash
mkdir -p ~/exchange && wget -qO- https://codeload.github.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/tar.gz/refs/heads/main | tar -xz --strip-components=1 -C ~/exchange
cd ~/exchange && bash install-local.sh        # or: sudo bash install.sh
```

(With curl instead of wget: `curl -fsSL https://codeload.github.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/tar.gz/refs/heads/main | tar -xz --strip-components=1 -C ~/exchange`)
</details>

<details>
<summary>No prompts (for automation) — any installer</summary>

```bash
# curl
curl -fsSL https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/install.sh | bash -s -- \
  --token "123456:ABC-your-token" --admins "123456789" --asset USDT --fiat USD --interval 60

# wget
wget -qO- https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/install.sh | bash -s -- \
  --token "123456:ABC-your-token" --admins "123456789" --asset USDT --fiat USD --interval 60
```
</details>

<details>
<summary>Docker without the installer</summary>

```bash
git clone https://github.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot.git && cd OKX_Telegram_P2P_Price_Bot
cp .env.example .env && nano .env      # BOT_TOKEN + ADMIN_IDS
docker compose up -d --build
```
</details>

---

## 📱 Setup in Telegram (1 minute)

1. Open your bot → `/start`
2. Tap **👥 Set group** → pick your group → done. The bot joins and registers the group automatically.
3. **Paste a merchant URL** into the bot chat to add it:
   - `https://p2p.binance.com/en/advertiserDetail?advertiserNo=…`
   - `https://www.bybit.com/en/fiat/trade/otc/profile/…`
   - `https://www.okx.com/p2p/ads-merchant?publicUserId=…`
   - `https://www.bitget.com/p2p/merchant/…`
4. Tap **🟢 Auto: ON** — prices are posted whenever they change.
5. Optional: **📢 Set channel** to post into a channel too — pick one of the
   channels the bot has joined, send its **link** (`t.me/name`, `@name`, a private
   `t.me/c/…` link or its `-100…` id), or let **📲** add the bot for you. New posts
   from that channel are also auto-forwarded into the configured group by default;
   toggle this with **⚙️ Settings → ↪️ Channel → group**, and pick *which* channels
   or groups to forward from in **⚙️ Settings → ↪️ Forward from** — tap one of the
   chats the bot has joined (**🗂**), send its **link**, or **forward a post** from
   it (the way for a private channel), then tap **➕**. Check **🛡 Anti-scam** so
   newcomers have to type a random word before they can post, and tune the
   **🚪 join check** in ⚙️ Settings — the question a stranger answers in a private
   chat before the bot sends them the links to your channel and group.

### Panel buttons

| Button | What it does |
|---|---|
| 📊 **Post prices now** | Posts all merchant prices to the group **and the channel** immediately |
| 🟢/🔴 **Auto** | Toggle automatic posting on price change |
| 📋 **Merchants** | List merchants — tap one to remove |
| 👥 **Set group** | One click: choose the group that receives updates |
| 📢 **Set channel** | The price channel: **pick one the bot has joined** (public or private), **add one by link** (`t.me/name`, `@name`, `t.me/+hash`, a private `t.me/c/…` link or a `-100…` id), or use **📲** to let Telegram add the bot with the rights it needs — see [📢 Post to a channel](#-post-to-a-channel-in-addition-to-the-group) |
| 🛡 **Anti-scam** | Mute newcomers until they type a random word — see [🛡 Anti-scam verification](#-anti-scam-verification) |
| ⚙️ **Settings** | Liquidity, **📈 price movement** (▲▼ badge + minimum move), Buy/Sell buttons, auto-delete timers, **🧹 group cleanup** (join notices + the useless messages), **📤 private-message forwarding**, **↪️ forwarding into the group + which chats to forward from** (by deep link, by pasting a link, or by forwarding a post — private channels included), **🖼 button icons & post banner**, 🚪 **join check** (the question a new user answers) |
| 🔘 **Manage buttons** | Add custom buttons, remove/restore Buy or Sell, and edit labels + links |
| 📝 **Custom Msg** | Customize the **full** post: header, body (per-merchant template), footer — or pick a ready-made **🎨 Message template** |
| 👁 **Preview** | See exactly how the group post will look |
| 🔄 **Refresh** | Refresh the panel |

### 📝 Custom message — header, body & footer

Tap **📝 Custom Msg** (or ⚙️ Settings → Edit) to fully customize the group post:

- **Header** — shown once on top (default: `📊 P2P {ASSET}/{FIAT}`).
- **Body** — a template repeated **once per merchant**. Leave it default or write your own.
- **Footer** — shown once at the bottom (default: none).

**Body placeholders** (also `{ASSET}`, `{FIAT}`, `{PAIR}` work everywhere):

| Placeholder | Replaced with |
|---|---|
| `{ICON}` | Exchange emoji (🟡 🟣 ⚫ 🔵) |
| `{EXCHANGE}` | Exchange name, e.g. `Binance` |
| `{NICK}` | Merchant nickname |
| `{LINK}` | Clickable merchant name (`<a>` to the profile) |
| `{URL}` | Public merchant profile URL (canonical profile route for OKX) |
| `{SELL}` / `{BUY}` | Best sell / buy price |
| `{SELL_AMOUNT}` / `{BUY_AMOUNT}` | Available liquidity (if the merchant has ads) |
| `{SELL_URL}` / `{BUY_URL}` | Selected link target: merchant profile by default, or optional ad link |
| `{SELL_LINK}` / `{BUY_LINK}` | The price itself as a clickable link |
| `{SELL_AD_ID}` / `{BUY_AD_ID}` | The ad ids the prices came from |
| `{SELL_CHANGE}` / `{BUY_CHANGE}` | Move since the last post, e.g. `📈 +0.42%` (`➖ 0.00%` when flat) |
| `{SELL_MOVE}` / `{BUY_MOVE}` | The same move without the arrow, e.g. `+0.42%` — handy in a sentence |
| `{ERROR}` | Fetch error text, if any |

HTML (`<b>`, `<i>`, `<code>`, `<a href>`) and new lines are supported. Example 3-line body:

```
{ICON} <b>{EXCHANGE}</b> · {LINK}
🔴 Sell: <b>{SELL}</b> 💧 {SELL_AMOUNT} {ASSET}
🟢 Buy: <b>{BUY}</b> 💧 {BUY_AMOUNT} {ASSET}
```

Use **👁 Preview** to check the result before it goes to the group.

### 📈 Price movement — how far it moved, and when it is worth a post

Two related settings live under **⚙️ Settings → 📈 Price movement**.

**▲▼ badge** — every price in the post can carry its move since the last post the group received:

```
🟡 Binance · <a href="…">Fast_sonic</a>
   🟢 Best BUY  (you sell): 1.0012  📈 +0.31%
   🔴 Best SELL (you buy): 0.9991  📉 -0.24%
```

📈 up, 📉 down, ➖ unchanged. The first post of an install — and a merchant that
had no price before — shows no badge, because there is nothing to compare yet.
In a **custom body** the badge is not automatic: ask for it with `{SELL_CHANGE}` /
`{BUY_CHANGE}` (with the arrow) or `{SELL_MOVE}` / `{BUY_MOVE}` (bare percentage).

**⛔ Minimum move** — by default any change is posted, which is what the bot always did.
Set it to *≥ 0.25%*, *≥ 0.5%*, *≥ 1%* or *≥ 2%* and a smaller move stops making a message
of its own: it **stays pending** and appears in the next post that is big enough. That
keeps a busy group readable when a price wobbles by a fraction of a cent, and it saves
your daily Vercel cron from spending itself on a 0.01% move.

The badge always measures from the **last post the group really received**, not from the
last check — so three suppressed 0.4% moves show up as `📈 +1.20%` in the fourth post,
wherever the prices happen to be. What is **never** held back, whatever the minimum says:

- a new merchant, a removed merchant, or a price that appeared / disappeared;
- any wording change (header, body, footer), the buttons, the banner, button icons;
- **📊 Post prices now** — an explicit order always posts.

The group and the channel are judged separately: a channel added later gets its own post
even while the group is quiet.

### 🎨 Message templates — one tap, ready-made looks

Writing a header, body and footer by hand is optional. **📝 Custom Msg → 🎨 Message templates**
(or **⚙️ Settings → 🎨 Message templates**) lists ready-made looks for the whole post. Tap one
to see a preview rendered with sample values and the raw template, then **✅ Use this template**:
it replaces the header, body and footer at once. Nothing is posted — the next
**📊 Post prices now** (or the automatic update) uses the new look.

| Template | Look |
|---|---|
| 🎨 **Classic** | The default three-line post: exchange · merchant, 🔴 sell and 🟢 buy with liquidity |
| 🎨 **Compact** | One line per merchant (`{ICON} {LINK} · 🔴 … · 🟢 …`) — a long merchant list stays short |
| 🎨 **Detailed** | Exchange, merchant, clickable prices and liquidity on separate lines |
| 🎨 **Minimal** | Just the merchant and both prices, no header clutter, no footer |
| 🎨 **Khmer · ខ្មែរ** | Bilingual Khmer/English labels (🔴 លក់ / Sell, 🟢 ទិញ / Buy) |
| 🎨 **Promo** | A bold 🔥 headline for a busy group |

The template that matches the current text is marked **✅**, and **↩️ Built-in default** clears
the three fields again (same as **🗑 Clear Custom Msg**). Applying a template is not a lock:
every field stays editable with 📝 Edit Header / Body / Footer, and any custom text of your own
is reported as **✏️ Your own text** on the templates screen.

### 🔘 Manage buttons — add, remove, labels & links

Under every group post the bot shows configurable URL buttons for each merchant. By default it is
**🟢 BUY on the left · 🔴 SELL on the right**. In the bot's **private admin chat**, tap
**🔘 Manage buttons** on the panel (or **⚙️ Settings → 🔘 Manage buttons**). You can keep both,
remove either or both, and add your own buttons. **Buy and Sell still open the merchant's public
P2P profile by default**, where users can choose an ad themselves.

| Menu item | What it does |
|---|---|
| 🔘 **All buttons: ON/OFF** | Show or hide all configured buttons, including extras |
| 🔄 **Order** | Switch between `🟢 Buy ⬅️ \| Sell ➡️ 🔴` and `🔴 Sell ⬅️ \| Buy ➡️ 🟢` (the price lines in the text follow the same order) |
| 🟢 **Edit BUY label** | Send your own caption for the Buy button |
| 🔴 **Edit SELL label** | Send your own caption for the Sell button |
| 🗑 **Remove BUY / SELL** | Remove either built-in button from the post without losing its label or link |
| ➕ **Restore BUY / SELL** | Bring a removed built-in button back |
| ➕ **Add button** | Create an extra button: send its label, then its link |
| 🧩 **Extra buttons** | Select an extra button to edit its label/link or delete it (with confirmation) |
| 🎯 **Target** | Switch between **the merchant profile page** (default) and optional ad-link templates |
| 🔗 **BUY / SELL link** | Optional custom URL — overrides the target for that side (`{AD_URL}`, `{AD_ID}`, `{PRICE}`, `{URL}`, `{NICK}`, … available) |
| 🔗 **Ad link templates** | Edit the deep-link template of each exchange (Binance / Bybit / OKX / Bitget) |
| 🖼 **Button icons** | Put a custom-emoji image (and a colour) in front of any button label — see below |
| 🖼 **Post banner** | Post a photo **or a GIF** — with the prices in its caption and the media at its own full-HD size — see below |
| ♻️ **Reset buttons to default** | Restore both Buy/Sell buttons and profile links, clear extras and overrides, and turn buttons ON; asks for confirmation if extras would be deleted |

Defaults:

```
🟢 BUY {PRICE} {NICK}      🔴 SELL {PRICE} {NICK}
```

**Buy/Sell label placeholders** (extra-button labels are plain text)

| Placeholder | Replaced with |
|---|---|
| `{PRICE}` | Best price for that side |
| `{NICK}` / `{FULLNICK}` | Merchant nickname (max 14 chars) / full nickname |
| `{EXCHANGE}` / `{ICON}` | Exchange name / emoji (🟡 🟣 ⚫ 🔵) |
| `{AMOUNT}` | Available liquidity for that side |
| `{ASSET}` / `{FIAT}` / `{PAIR}` | e.g. `USDT`, `USD`, `USDT/USD` |
| `{SIDE}` | `BUY` or `SELL` |

Telegram limits a button caption to ~64 characters — if your template renders longer, the bot drops
the nickname automatically and truncates as a last resort. Link placeholders: `{AD_URL}` (the
exact ad), `{AD_ID}`, `{URL}` (merchant profile), `{PRICE}`, `{NICK}`, `{EXCHANGE}`, `{ASSET}`,
`{FIAT}`, `{SIDE}`. Send `default` while editing to restore the
default label/link, or `/cancel` to abort. Use **👁 Preview** to see the real buttons before posting.

#### Add your own buttons or replace Buy/Sell

1. Open **🔘 Manage buttons → ➕ Add button**.
2. Send a label, such as `👤 My P2P profile`, `💬 Support` or `📢 Channel` (1–60 characters).
3. Send its public `https://`, `http://` or `tg://` link (up to 2048 characters).
   Send **`{URL}`** (or `{PROFILE_URL}`) instead to use each merchant's P2P profile automatically.
4. Use **👁 Preview**, then **📊 Post prices now** to publish the updated buttons.

For a single **My P2P profile** button instead of Buy and Sell, remove **BUY** and **SELL**,
then add a button named `👤 My P2P profile` with link `{URL}`. Removing buttons does not remove
the prices from the message. If you remove both defaults and all extras, no keyboard is sent.

Extra buttons appear in their creation order after the remaining Buy/Sell buttons **for each
merchant**, laid out two per row. You can add up to **8 extra buttons**. The bot caps the full
post's keyboard at **100 buttons**; with many merchants, reduce the number of extras/merchants
if some buttons are omitted. The **All buttons** switch hides everything without deleting it.

A new button is saved only after both a valid label and link have been provided. Send `/cancel`
or tap **Cancel** to discard a draft. Drafts and completed buttons use the shared state store,
so they survive restarts and Vercel requests; two admins' drafts are kept separate. Only IDs
in `ADMIN_IDS` can manage the buttons. Extra labels are literal plain text (not HTML or templates),
and extra links support only a full URL or the exact `{URL}` / `{PROFILE_URL}` placeholder.

To change or remove an extra button, open **🧩 Extra buttons**, select it, then **Edit label**,
**Edit link**, or **Delete button**. Deletion asks for confirmation. Changes apply to the next
post (including auto-posts even when prices have not changed); existing Telegram messages keep
their old buttons until replaced.

### 🖼 Button icons — an image in front of a button label

Telegram can draw a **custom emoji** (a premium, often animated emoji image) before a button's
label, and colour the button **green / red / blue** (Bot API 9.4). Open
**⚙️ Settings → 🖼 Button icons** (or **🔘 Manage buttons → 🖼 Button icons**).

The icon is chosen by **the emoji the label starts with**, so one entry covers every button that
uses it — the group post, the panel and every menu:

| Set an icon for | …and it appears on |
|---|---|
| `🟢` | `🟢 BUY {PRICE} …`, `🟢 Edit BUY label`, and every other 🟢 button |
| `🔴` | `🔴 SELL {PRICE} …`, `🔴 Edit SELL label`, … |
| `⚙️`, `📋`, `👁`, `🖼` … | the matching buttons in the panel and the menus |

Tap an emoji, then set its icon in either of two ways:

1. **Forward (or send) the custom emoji** — a message that contains it, or the emoji as a
   premium sticker. The bot reads its id.
2. **Paste the numeric id** — e.g. `5368324170671202286`.

**🎨 Colour** cycles that emoji's buttons through *green → red → blue → default*, and
**🗑 Remove icon** clears the entry. A plain emoji like 😀 has no id — only Telegram *custom*
emoji do.

> ⚠️ Telegram only shows these icons for bots that bought a username on **Fragment**, or when the
> bot owner has **Telegram Premium**; other clients simply show the plain emoji. If your Telegram
> refuses the icons, the bot notices once, logs it, and keeps posting with plain buttons — a price
> post is never lost because of a decoration.

### 🖼 Post banner — a photo **or a GIF** in full HD, with the prices in its caption

**⚙️ Settings → 🖼 Post banner** puts a picture (your logo, a banner, a rate card — or an
animated GIF) above the prices: the post is then sent as a **photo or animation whose caption is
the report**, with the buttons under it.

* **📤 Send a photo or GIF** — send it in the chat; the bot stores Telegram's `file_id` (no
  re-uploading on every post). A GIF is posted with `sendAnimation`, so Telegram **plays it in
  the post**; send it as a GIF or as a `.gif` file, both work.
* **🔗 Use an image URL** — an `https://` JPG/PNG link instead (a link ending in `.gif` is posted
  as an animation automatically).
* **🎞 Use a GIF URL** — an `https://` GIF (or silent MP4) link, always posted as an animation.
* **📐 Post in full HD** — ON by default, and it is what makes an uploaded GIF stay sharp: the
  bot remembers the `width`, `height` and `duration` of the file you sent and passes them to
  `sendAnimation`, so Telegram renders the animation **at its own size** instead of picking a
  smaller preview. A photo banner needs no such fields — the bot always keeps the **largest** copy
  Telegram made of your upload. Turn 📐 off if you would rather Telegram choose the display size.
* **📎 A GIF sent as a file never loses the banner** — sending a GIF *without compression* keeps
  every byte of it, but the id Telegram gives that upload is a **document** id, and
  `sendAnimation` does not always play one. When it refuses, the bot posts the **file itself**
  with the prices in its caption: a banner that the client opens on a tap still beats a price
  post with no banner at all. 👁 Send a test tells you which of the two the group received.
* **👁 Send a test** / **👁 Preview** — see exactly what the group will get, including the size the
  GIF went out at.
* **🗑 Remove banner** — back to a plain text post.

> 📐 **What full HD does and does not do.** The bot never re-encodes, resamples or crops your
> media: it posts the file Telegram already has, at the size that file measures. What Telegram did
> to the upload *before* the bot could see it (a GIF sent as media is converted to a silent MP4,
> and a very large picture is downscaled into its photo copies) is out of the bot's hands — so
> upload the banner at the size you want your group to see, and tap 👁 Send a test to confirm.

Telegram caps a **caption at 1024 characters** (photo, animation or file alike), so a longer
report is posted as a plain text message and the banner is skipped (logged, and the test tells
you). A banner Telegram refuses for good — a deleted file, a dead URL, an upload that has gone
from its storage — also falls back to the text post. Deleting the previous message
(**🗑 Auto-delete prev**) and the `N`-hour auto-delete both cover the banner message too.

> 🎞 Switching a photo banner for a GIF (or back), or turning **📐 full HD** on or off, counts as a
> change, so the next price post goes out again even if the prices have not moved.

### 👤 Buy/Sell buttons open the **merchant profile**

Both **BUY** and **SELL** open the public P2P profile of the merchant in that row. For OKX,
the bot builds `https://www.okx.com/p2p/ads-merchant?publicUserId=…` from the saved merchant's
public ID. This also fixes older saved marketplace-style URLs; you do not need to re-add
the merchant. Linked prices and the merchant name use the same profile destination.

Users select an ad and complete the trade on OKX themselves. The bot does **not** automatically
click Buy/Sell or place an order, and it does not force the OKX app to open: app/browser
handling depends on the user's device and Telegram settings.

Existing installations switch from the old ad target to the profile target once on upgrade.
Custom BUY/SELL link overrides are preserved and still take priority. To clear one without
changing extra buttons, edit its **BUY / SELL link** and send `default`.
**🔘 Manage buttons → ♻️ Reset buttons to default** restores both built-in buttons and the
profile target, but also deletes extra buttons after confirmation.
After restarting/redeploying, use **📊 Post prices now** to publish the new links (old Telegram
messages retain their original buttons).

```
📊 P2P USDT/USD

⚫ Okx · Fast_sonic
   🟢 Best BUY  (you sell): 1.001          ← button → merchant profile
   🔴 Best SELL (you buy):  0.999          ← button → merchant profile
[🟢 BUY 1.001 Fast_sonic] [🔴 SELL 0.999 Fast_sonic]
```

* ⚙️ **Settings → 🎯 Exact ad links** can opt back into ad-link templates. It is **OFF**
  by default, so buttons and linked prices open the **merchant profile**. A choice made
  after the upgrade survives restarts and serverless requests.
* ⚙️ **Settings → 🔗 Link prices** makes the prices inside the post clickable too.
* ⚙️ **Settings → 🔗 Ad link templates** — one template per exchange, editable from Telegram
  (or via the `AD_LINK_TEMPLATES` env var). Placeholders: `{AD_ID}` `{ASSET}` `{ASSET_LOWER}`
  `{FIAT}` `{FIAT_LOWER}` `{SIDE}` `{TAKER_SIDE}` `{ACTION_TYPE}` `{URL}` `{NICK}`.

#### Optional ad-link templates

The bot still remembers the IDs behind each price (the cheapest merchant SELL ad and highest
merchant BUY ad). If you explicitly enable ad links, these templates are used instead of the
profile. They are also available as a fallback when no profile URL can be resolved.

Built-in templates and how precise they are:

| Exchange | Template | Opens |
|---|---|---|
| 🟡 **Binance** | `c2c.binance.com/en/adv?code={AD_ID}` | **the exact ad** (Binance's documented ad link) |
| ⚫ **OKX** | `okx.com/p2p-markets/{FIAT}/{TAKER_SIDE}-{ASSET}?adId={AD_ID}` | the right market/side/pair + ad hint |
| 🟣 **Bybit** | `bybit.com/en/p2p/{TAKER_SIDE}/{ASSET}/{FIAT}?actionType=…&adId={AD_ID}` | the right market/side/pair + ad hint |
| 🔵 **Bitget** | `bitget.com/p2p-trade?fiatName={FIAT}&coinName={ASSET}&advId={AD_ID}` | the right market/pair + ad hint |

The exchanges that do not document an ad-level parameter simply ignore the extra `adId` / `advId`
hint, so the link still lands on the correct side and pair — and you can paste your own working
template in **🔗 Ad link templates** at any time (no code change, no redeploy). Bybit's own share
links expire after 30 minutes, which is why its default template points at the market page.

### 🧹 Group cleanup — remove the join notices and every useless message

Your group is a price board, so the bot keeps it clean: it removes the messages
nobody needs and the price post stays the last thing anybody reads. Open the bot →
⚙️ **Settings → 🧹 Group cleanup** (or send `/cleanup`, alias `/clean`) — one switch
per rule, plus a master switch that turns the whole thing off:

| Rule | What disappears | Default |
|---|---|---|
| 🚪 **Join/left notices** | Telegram’s **“X joined the group”** / **“X left the group”** service messages — including people accepted **via a join request** | **ON** ✅ |
| 🧾 **Other service notices** | changed title/photo, pinned messages, invite links, video chats, forum topics, “group upgraded”… | OFF |
| 🔗 **Links & @usernames** | any member message holding a URL, a `t.me` link or an `@username` | OFF |
| 🖼 **Media & stickers** | stickers, GIFs, photos, videos, voice notes, audio, files, polls, locations | OFF |
| ↩️ **Forwarded messages** | anything forwarded from another chat, channel or bot | OFF |
| ⌨️ **Commands** | `/something` typed by an ordinary member | OFF |
| 🔇 **Strict: members post nothing** | **every** message from an ordinary member — the group reads like a channel | OFF |

**Never removed**, whatever you switch on:

- the bot’s own posts — the price report, the 🛡 anti-scam challenge, ↪️ relayed
  channel posts and anything you 📤 forwarded from the private chat;
- your messages, the other bot admins’, and the **group administrators’** (their
  list is read once and remembered for 10 minutes, so it costs no extra call per
  message);
- a new member who is answering the 🛡 **anti-scam check** — that flow owns their
  messages until it is done with them, so a verification answer is never eaten by
  🔇 strict mode.

**After a removal** the bot can stay **silent 🤫** (default), post a **short warning
in the group 💬** that deletes itself after 20 seconds, or **tell the admins 📩** in
private. The 🧹 screen also counts what it removed and shows the last reason.

- ⚠️ The bot must be a **group admin** with the **Delete messages** permission,
  otherwise it cannot remove anything (it says so in the log).
- Cleanup runs in your **registered group** only, and it looks at every message
  *next to* the other handlers — a photo the 🖼 banner editor also sees, or an
  answer the 🛡 check already took, is handled by both without fighting over it.
- Telegram only lets a bot delete messages younger than **48 hours**, so this
  cleans what arrives from now on; it cannot purge old history.
- With **↪️ Group → channel** switched on, a member’s message is mirrored into the
  channel *first* and then removed from the group — the channel keeps the post,
  the group stays clean.

---

## 📢 Post to a channel (in addition to the group)

The same price post can go to a **channel** as well as to your group — handy when
you want a public rate channel and a discussion group.

Open your bot → `/start` → **📢 Set channel** and choose one of the three ways:

| Way | What to do |
|---|---|
| 🗂 **Pick a channel the bot has joined** | The menu lists every channel the bot was added to — **public and private** — with its link or id under the name. Tap one and it is the price channel. |
| 🔗 **Add by link** | Tap **🔗 Add by link** and send the channel's link: `t.me/name`, `@name`, `t.me/name/12`, `t.me/s/name`, an invite (`t.me/+hash`), a **private** channel's `t.me/c/1234/5` link (*Copy link* on any post) or its `-100…` id. `/setchannel t.me/name` does the same in one line. |
| 📲 **Add the bot to a channel** | The deep link makes Telegram add the bot to any channel of yours with the rights it needs, and it registers itself — the way for a channel the bot is **not** in yet. |

*Prefer the terminal?* Add the bot to the channel as an admin yourself, then send
`/setchannel` inside the channel. That is it: from now on **every price post goes
to both** chats.

| | |
|---|---|
| Independent | The group and the channel each keep their **own** last message — the previous post is deleted in each chat separately, and the ⏰ auto-delete timer applies to both. |
| Adding later | Setting a channel does **not** repost to the group; only the new chat gets a post. |
| Removing | Remove the bot from a chat and it is unset automatically — or tap **🗑 Unset the channel** in that menu (the chat stays in the pick-list). |
| Permissions | In a channel the bot must be an **admin** with the right to post and delete messages. A channel named by link is checked first: the bot says so when it is not a member yet, or when it is a member that may not post. |
| Which chats are listed | Every channel or group the bot is added to, plus the ones already in use (the group, the channel, the ↪️ sources) — so a chat registered before this menu existed is listed too. A bot can only see **its own** chats: Telegram has no way to list the channels *you* joined. |

### ↪️ Forward posts into the group — you pick from where

New messages in the chats **you select** are forwarded into your group. This is
separate from the private-chat **📤 Auto-forward** option below.

**Every relayed message carries the channel name.** `📢 Channel` (or `👥 Group`)
is written above the text or the media caption, so the group always sees where a
post came from. Content Telegram refuses to copy that way (stickers, polls,
protected posts) goes out as a real forward instead — Telegram's own
"Forwarded from" header then shows the name.

| | |
|---|---|
| Switch | **⚙️ Settings → ↪️ Channel → group** (ON by default) |
| Pick the chats | **⚙️ Settings → ↪️ Forward from** — lists every selected chat, tap one to remove it (up to 10) |
| Default | Nothing selected → the **configured price channel** is relayed, which is what the bot did before this option existed |
| Add a channel | **📢 Add a channel** in that menu (a deep link that adds the bot as an admin), or send `/forwardfrom` inside the channel |
| Add a group | **👥 Add a group** in that menu, or send `/forwardfrom` inside the group |
| Pick one the bot has joined | **🗂 Pick a chat the bot has joined** in that menu — every channel *and* group the bot was added to, **public and private**, one tap each |
| Add by link | Send the chat's **public link** to the bot in its private chat — `t.me/name`, `@name`, `t.me/name/12`, `t.me/s/name` or an invite (`t.me/+hash`). The bot looks the chat up and answers with **➕ Forward from …** |
| Add a private channel | A private channel has **no public link**: send its `t.me/c/…` link (*Copy link* on a post) **or forward any of its posts** to the bot's private chat — the post itself names the channel. The bot answers with the same ➕ button |
| Confirming | ➕ starts the relay (and switches it ON if it was OFF); **📢 Post prices into channel** (a link to a channel) makes it the [price channel](#-post-to-a-channel-in-addition-to-the-group) instead; **📤 Post it instead** sends the message the classic 📤 way (nothing is selected); **✖️ Nothing** does neither. An offer stays valid for an hour — the message is never posted or dropped without an answer |
| Stop | `/stopforward` inside that chat, or tap it in the menu |
| One tap | **📢 Use the price channel** adds the channel the prices go to |

Requirements — the bot has to be able to **read** the source chat and **write** to
the group:

- In a **channel** the bot must be an **administrator**: Telegram only sends
  channel posts to admins.
- In a **group** the bot must be an **admin** as well, *or* privacy mode must be
  off (@BotFather → `/setprivacy` → **Disable**) — otherwise it never sees the
  messages it should relay.
- The **destination group itself** cannot be a source (its messages stay with the
  🛡 anti-scam handler), and the relay can be turned off without losing the list.

When a chat is named by link or by a forwarded post, the bot checks its own
rights there first and says exactly what is missing — *“Add the bot to that
channel as an admin first”* — so a source that cannot deliver anything is never
silently selected. A link that is not a chat at all (a `t.me/bot?start…` deep
link, a sticker set, an exchange URL) keeps its ordinary meaning and is posted by
**📤 Auto-forward** like any other message.

Never relayed: **commands** (`/forwardfrom`, `/setchannel`, …), the bot's **own
price reports** and its **“✅ forwarding from here”** confirmations — so nothing
is echoed back into the group.

---

### ↪️ Forward group posts to the channel

In **⚙️ Settings → ↪️ Group → channel**, turn on the independent group-to-channel relay (OFF by default). Ordinary text and media from the configured group are copied to the configured price channel with the group name above them. Commands, join/leave notices, verification answers, and the bot’s own posts are not relayed. Both directions may be enabled at once without echoing the bot’s relayed copies. The bot needs permission to read group messages (admin or privacy mode disabled) and post in the channel.

## 📤 Auto-forward what you send the bot

Anything you send to the bot in your **private chat** that the menus did not ask for
is reposted to your group / channel — text, photo, video, sticker, file, voice note…

1. Send the message (or **forward** one into the bot chat).
2. The bot copies it into the destination and answers with a **🗑 Undo** button —
   tap it to delete the copy again (the undo stays available for 48 hours).
3. Choose where it goes in ⚙️ **Settings → 📤 Auto-forward**, which cycles:

| Setting | Meaning |
|---|---|
| `GROUP` (default) | Everything you send is reposted to the group |
| `CHANNEL` | Reposted to the channel instead |
| `GROUP + CHANNEL` | Reposted to both |
| `OFF` | Nothing is reposted — the bot only answers your menus again |

Not forwarded: **commands** (`/start`, `/cancel`, …), answers the bot asked for
(a banner photo or GIF, a button label, an edited header…) and **merchant URLs**, which are
still added as merchants.

One answer comes *before* the copy: a message **forwarded from a channel or a group** (or a
chat **link**) is understood as “relay from this chat?” — the bot replies with **➕ Forward
from … · 📤 Post it instead · ✖️ Nothing**. 📤 posts that message exactly as this section
describes, so forwarding a post into the bot still works the way it always did.

> 📋 An **album** (several photos sent as one message) is reposted photo by photo;
> everything else keeps its caption and formatting.

---

## 🛡 Anti-scam verification

Scammer bots join P2P groups in waves and post “admin”, “support” and fake-deal
links within seconds. Turn the check on and **every new member is muted until they
type a random word**:

1. Someone joins → the bot mutes them (they can still **type**, but links, photos,
   stickers and polls are blocked) and posts a challenge with a random word.
2. They type the word → the bot unmutes them, deletes the challenge and welcomes them.
3. Wrong word → their message is deleted at once and the challenge shows how many
   attempts are left.
4. Out of attempts or out of time → the bot applies what you configured and **asks
   you** what to do with a ✅ **Approve** / 🚫 **Kick** message.

Open the bot → **🛡 Anti-scam**:

| Setting | Values |
|---|---|
| Verification | ON ✅ / OFF ❌ |
| Wrong words allowed | 1 · 2 · **3** · 5 · 10 |
| Time limit | 1 · 2 · **5** · 10 · 30 minutes |
| On failure | **Mute until I approve** 🔇 · Kick (they can rejoin) 👢 · Ban permanently 🚫 |

### Your own challenge message

Tap **📝 Edit challenge message** and write anything you like — it must contain
`{WORD}`, that is where the random word goes:

| Placeholder | Replaced with |
|---|---|
| `{WORD}` | The random word the member has to type (required) |
| `{MENTION}` | A clickable mention of the new member |
| `{NAME}` | Their name as plain text |
| `{GROUP}` | The group title |
| `{MINUTES}` | The time limit |
| `{LEFT}` / `{ATTEMPTS}` | Attempts left / total attempts |
| `{ASSET}` `{FIAT}` `{PAIR}` | e.g. `USDT`, `USD`, `USDT/USD` |

Default:

```
🛡 Anti-scam check

{MENTION} welcome to {GROUP}! Scammer bots are everywhere, so type this word to unlock the group:

{WORD}

⏳ You have {MINUTES} minutes · {LEFT} attempts left.
```

Send `default` while editing to go back to it. **👁 Preview challenge** shows you the
exact message with a sample word.

⚠️ The bot must be a **group admin** with **Restrict members** (to mute) and
**Delete messages** (to remove wrong answers). Without them it logs a warning and
simply skips the check instead of failing. Admins of the bot and other bots are
never challenged.

> 🚪 This check guards the **group**. The **private chat** has its own one — see
> [🚪 Join check](#-join-check-what-a-new-user-is-asked) below.

---

## 🚪 Join check (what a new user is asked)

The bot belongs to its owner, so somebody who finds it and sends `/start` is not
left with a bare “⛔ not authorised”. They are **asked one short question first**
— and only an answer opens the bot:

1. A stranger sends `/start` → the bot asks a question (a random sum by default).
2. The right answer → the bot remembers them and sends the **links to your price
   channel and group** ➡️, so a newcomer lands where the prices are.
3. A wrong answer → their message is deleted and the question shows how many
   attempts are left.
4. Out of attempts → a **cooldown** (15 minutes by default), then they may try again.
5. Every `/start` **until they answer** asks again; `/verify` brings the question
   (or the links, once it is answered) back at any time.

The bot's admins are never asked, and the check is **ON out of the box** — switch
it off in one tap if your bot is meant to be public.

Open the bot → **⚙️ Settings → 🚪 Join check** (or send `/joincheck`):

| Setting | Values |
|---|---|
| Join check | **ON ✅** / OFF ❌ |
| Question | **➕ A maths sum** · 🔤 Type the word · ✍️ My own question |
| Wrong answers allowed | 1 · 2 · **3** · 5 |
| Answer within | 2 · 5 · **10** · 30 minutes |
| Cooldown after failing | 5 min · **15 min** · 1 hour · 12 hours |

### Your own question

Tap **✍️ Set my own question** and send the question **and** its answer in one
message, separated by `|`:

```
Which exchange is this bot for? | okx
```

The answer ignores capitals, spaces and punctuation — `OKX`, `okx!` and ` ok x `
all pass. Send `default` while editing to go back to the same built-in sum.

### The welcome they get

**📝 Edit welcome** rewrites the message a verified member receives; it is sent
together with a ➡️ button for each chat the prices go to:

| Placeholder | Replaced with |
|---|---|
| `{NAME}` | Their name |
| `{WHERE}` | “The prices are posted in …” (empty when no chat is set) |
| `{CHANNEL}` / `{GROUP}` | The channel / group title |
| `{ASSET}` `{FIAT}` `{PAIR}` | e.g. `USDT`, `USD`, `USDT/USD` |

**👁 Preview** sends you exactly what a stranger is asked and what a verified
member receives — the answer included, so you can try it yourself.

### The ➡️ buttons

A public chat gets `https://t.me/<name>`. A **private** channel or group has no
public link, so the bot creates one **invite link** the first time it is needed
and reuses it (♻️ **Refresh invite links** makes a fresh set). It needs the
**Invite users** right there; without it the welcome is simply sent without that
button.

**🗑 Forget verified** empties the list, so everybody answers again — useful after
changing the question. **👥 Verified** shows how many members passed.

> ℹ️ The check only ever asks: it cannot mute or remove anybody in a private chat.
> Banning in the group is still the [🛡 anti-scam](#-anti-scam-verification) check.

---

## 🧯 Troubleshooting

### ``syntax error near unexpected token `newline'`` / `` `<!DOCTYPE html>' ``

```
./install.sh: line 7: syntax error near unexpected token `newline'
./install.sh: line 7:
`<!DOCTYPE html>'
```

Your `install.sh` is not a shell script at all — it is a saved **GitHub web page** (the file is
~700 KB of HTML, and `<!DOCTYPE html>` lands on line 7). That happens when:

| Cause | Why it breaks |
|---|---|
| `wget https://github.com/OWNER/REPO/blob/main/install.sh` | `/blob/main/…` is GitHub's HTML *viewer* page, not the file — use `raw.githubusercontent.com` (or add `?raw=true`) |
| the repository was **renamed** | `github.com` redirects, but `raw.githubusercontent.com` answers with a 404 page |
| a proxy / login wall returned a page | any HTML body looks like this once bash parses it |

Confirm it in one second:

```bash
head -n 1 install.sh    # correct: #!/usr/bin/env bash      · broken: blank / <!DOCTYPE html>
file install.sh         # "HTML document text" = wrong file, "shell script text" = fine
```

Then re-download it properly — `curl -f` (or `wget -q`) aborts instead of saving an error page:

```bash
rm -f install.sh uninstall.sh
curl -fsSL https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/install.sh | bash
# …or: wget -qO- https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/install.sh | bash
```

If you want the file on disk first (so you can read it before running it), keep the raw URL and
run it with `bash`, not `./` — then no `chmod` is needed either:

```bash
curl -fsSL https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/install.sh -o install.sh
bash install.sh
```

All three installers now verify every download: an HTML/error body is rejected and deleted with
an explanation instead of being written into the install directory.

### `Could not fetch the bot source into …`

`git clone` and the archive download both failed — usually no network or no `git`/`curl`/`wget`.
Install one of them, or point the scripts at a fork/renamed repo without editing them:

```bash
P2P_REPO_SLUG=your-name/your-repo bash install.sh
```

### The bot forgot its group / merchants, but every page says the database is fine

The database credentials are set, so the checklist *used* to show a green tick —
while `RedisStore.load()` was quietly returning "nothing saved" because the store
stopped answering (deleted or rotated Upstash database, wrong region, expired
token). The bot then starts from an empty state on every request.

`/api/setup` probes the store instead of trusting the variables and shows
**Not responding** with a connection error; the web page is read-only for
database settings. The bot still runs — send `/database` in Telegram to switch to
a store that answers, or restore the KV/Redis credentials in the deployment
environment and redeploy. On a VPS/Docker install, `python bot.py` logs the same;
use `python setup_cli.py --show` to inspect settings.

### The bot connected a database in Telegram, but forgot it after a restart

That is the pinned chat copy at work — and it is the failure it exists to prevent.
The bot writes the connection into a **pinned message of the admin chat**, sealed
with the current `BOT_TOKEN`, and reads it back with `getChat` on the next start.
It forgets the credentials if:

* the pinned message was deleted or edited (send `/database` → **➕ Add / change
  database** again),
* `BOT_TOKEN` changed after the copy was written (a different token cannot open
  the seal), or
* the deployment has a KV/Redis pair *and* you expect the chat copy to win — the
  deployment-managed pair always takes priority.

`/database` shows the settings copy's state (`📌 … pinned message` when it is
readable). For a permanent connection that does not depend on a chat message, set
`KV_REST_API_URL` + `KV_REST_API_TOKEN` in the deployment environment, or
`BOT_TOKEN` + `ADMIN_IDS` (which is what allows the copy to be written at all).

### The bot answers “The … database did not answer — …”

The reply now ends with the driver's own reason — read it first, it usually
names the fix:

| Reason in the reply | What is wrong |
|---|---|
| `password authentication failed` / `Access denied` | wrong user or password in the URI |
| `Connection refused` / `Can't connect to …` | no server on that host/port — is the database running, and is the host reachable from the bot? (in Docker: use the service name, e.g. `mysql://user:pass@db:3306/p2p`, not `localhost`) |
| `Server refuses SSL` (PostgreSQL) | the URI asked for `sslmode=require`/`verify-*` but that server has no TLS — use `?sslmode=prefer` or `?sslmode=disable` |
| `requires TLS` (MongoDB) | Atlas needs TLS: append `?tls=true`, or use the `mongodb+srv://…` form |
| `no … driver yet — run pip install …` | install that one package in the bot's environment and restart |
| `unable to open database file` (SQLite) | the path is not writable by the bot — pick a directory the bot owns |

SQLite needs no server at all (`/database` → **🗃 SQLite** with a file path) and
the bot creates the parent directory itself, so it is also the quickest way to
confirm the database flow end to end.

### I picked a database type, sent the connection, and nothing happened

The prompt answers a question the bot asked in an earlier update, and on a
serverless host (Vercel) that update may have been handled by an instance that is
already gone — so a remembered draft cannot be relied on. Nothing is lost: send
the connection again. A URI is recognized on its own (`mysql://…`, `postgres://…`,
`mongodb://…`, `redis://…`, `sqlite://…` or a `.db` file path), the two provider
lines can be pasted together in one message, and `/database <uri>` connects from
the command itself. If the bot answers *“Not a supported merchant URL”*, the
message was not recognized as a database at all — check for a typo in the variable
name (`UPSTASH_REDIS_REST_URL`, `KV_REST_API_URL`, `REDIS_REST_URL`) or send the
plain URI instead.

### Docker: `/database` fails with `No module named 'runtime_config'`

Fixed in the image itself (the Dockerfile copies every module the bot imports,
including the database adapters and the settings store). Rebuild so the image
matches the code:

```bash
docker compose build --no-cache && docker compose up -d
```

Until then the container starts with `${P2P_CUSTOM_DB_URL}` set but refuses to
boot (`No module named 'database_adapters'`), and connecting a database from
Telegram cannot be saved.

---

## 🧪 Tests

```bash
pip install -r requirements.txt pytest
python -m pytest tests -q
```

The suite covers the ad-link templates, the 🎨 message templates (every preset renders with the
placeholders the bot actually fills), the Buy/Sell button targets, clickable prices, the
group/channel destinations, 📤 auto-forward, the ↪️ forward-source selection, the 🗂 channel
picker (adding a channel by link or picking one the bot has joined), the 🛡 anti-scam
check and the state backends — no Telegram calls are made.

---

## 🛠️ Manage

**systemd (Option A):**

```bash
sudo systemctl status p2p-bot     # is it running?
sudo journalctl -u p2p-bot -f     # live logs
sudo systemctl restart p2p-bot    # restart
sudo bash install.sh --reconfigure   # change token / pair / interval
sudo bash install.sh --update        # pull latest + restart
```

**Docker (Option B):**

```bash
docker compose ps             # status
docker compose logs -f        # live logs
docker compose restart        # restart
bash install-docker.sh --reconfigure   # change token / pair / interval
bash install-docker.sh --update        # pull latest + rebuild + restart
bash install-docker.sh --down          # stop container (keep data)
```

**Local / no systemd (Option C):**

```bash
tail -f ~/exchange-local/bot.log   # live logs (or $INSTALL_DIR/bot.log)
bash install-local.sh --stop       # stop (start again by re-running install-local.sh)
bash install-local.sh --reconfigure  # change token / pair / interval
bash install-local.sh --update        # pull latest + restart
bash install-local.sh --uninstall     # stop + remove autostart (keep data)
```

**Vercel (Option E):**

```bash
npx vercel logs <deployment-url>            # live logs
npx vercel --prod                           # redeploy (after changing env vars)
curl -s https://<your-app>.vercel.app/api/webhook          # status page + (re)register the webhook
curl -s https://<your-app>.vercel.app/api/health           # is this deployment reachable at all? (static)
curl -s -H "Authorization: Bearer $CRON_SECRET" \
     https://<your-app>.vercel.app/api/tick                # run the cron job by hand
```

Prices are checked whenever the cron in `vercel.json` runs (once a day on the free
plan, every minute on Pro) — details in [VERCEL.md](VERCEL.md).

**Uninstall (asks: erase everything or keep your data):**

```bash
# systemd install — asks 1) erase EVERYTHING  2) keep config.json + data.json  3) cancel
curl -fsSL https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/uninstall.sh | bash
# …or the same with wget
wget -qO- https://raw.githubusercontent.com/sarakmacbook/OKX_Telegram_P2P_Price_Bot/main/uninstall.sh | bash
# …or non-interactive:
bash uninstall.sh --full          # erase everything (incl. config.json + data.json)
bash uninstall.sh --keep-data     # erase everything but save the json data first
# docker install
bash install-docker.sh --down
# local install
bash install-local.sh --uninstall
```

With **2) Keep my data** the json files are copied to `~/p2p-bot-backup-<date>/` before the install directory is removed — reinstall later and drop them back in:

```bash
cp ~/p2p-bot-backup-*/config.json ~/p2p-bot-backup-*/data.json <install-dir>/
```

---

## 📁 Files

| File | Purpose |
|---|---|
| `bot.py` | Telegram bot (panel, buttons, auto-poster) |
| `exchanges.py` | Binance / Bybit / OKX / Bitget adapters + URL parser |
| `adlinks.py` | Exact-ad deep-link templates (Binance / Bybit / OKX / Bitget) |
| `storage.py` | State backends: `data.json` file, Upstash/Vercel-KV/Redis REST, read-only fallback |
| `database_adapters.py` | The database types `/database` can connect (SQLite, MySQL/MariaDB, PostgreSQL, MongoDB, Redis), the one-tap provider presets (Neon, Supabase, Railway, Atlas, Upstash, Redis Cloud, local), and recognition of pasted URIs / provider env lines |
| `runtime_config.py` | The settings the setup page / `setup_cli.py` store (KV key, pinned chat message, or `runtime_config.json`), validated and applied before `bot.py` starts |
| `telegram_store.py` | The settings copy in a pinned admin-chat message (sealed with the bot token) that lets a diskless deployment reconnect its database after a restart |
| `setup_cli.py` | Terminal setup wizard — every question skippable (`--skip`, `--show`, `--clear`, `--vercel-env`) |
| `serverless.py` | Serverless mode: ASGI glue, first-start setup UI + settings form, webhook + cron helpers, one PTB app per warm container |
| `api/app.py` | Vercel entry point: one ASGI app that routes `/api/webhook`, `/api/setup`, `/api/tick`, `/api/health` and `/` |
| `api/webhook.py` | Telegram updates (`POST`) + status page (`GET /api/webhook`: webhook check, reachability knock, cron heartbeat) |
| `api/setup.py` | First-start page + the form that stores the required settings (`GET`/`POST /api/setup`) |
| `api/tick.py` | The cron round that replaces the JobQueue (`/api/tick`) |
| `vercel.json` | Vercel config: function limits + the `/api/tick` cron schedule |
| `pyproject.toml` | Vercel build config: the Python entry point + dependencies (mirrors `requirements.txt`) |
| `VERCEL.md` | Step-by-step Vercel deployment guide |
| `tests/` | pytest suite (links, buttons, storage, serverless/webhook mode) |
| `.github/workflows/` | CI (tests) |
| `install.sh` | One-click installer — systemd VPS |
| `install-docker.sh` | One-click installer — Docker Compose |
| `install-local.sh` | One-click installer — macOS / no systemd |
| `uninstall.sh` | Interactive uninstaller — asks: erase everything or keep your data |
| `Dockerfile` / `docker-compose.yml` | Docker alternative |
| `config.json` | Auto-created: token, admins, pair, interval |
| `data.json` | Auto-created: group, merchants, last prices |

All three installers download what they need with **curl, wget or python3** (first one found — override with `DOWNLOADER=wget`), and fall back to the GitHub tarball when `git` is not installed.

## 📄 License

MIT
