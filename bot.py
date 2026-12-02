"""Telegram bot: P2P merchant price feed."""

from __future__ import annotations

import os, sys, json, asyncio, logging, argparse, signal, time, re, secrets
from copy import deepcopy
from dataclasses import asdict
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit
from pathlib import Path
import httpx
from telegram import (Update, ChatPermissions, BotCommand, BotCommandScopeAllPrivateChats,
                      BotCommandScopeChat, InlineKeyboardButton as _TelegramButton,
                      InlineKeyboardMarkup as KB)
from telegram.ext import (Application, CommandHandler, CallbackQueryHandler,
                          MessageHandler, ChatMemberHandler, ContextTypes, filters)
from exchanges import Merchant, parse_url, fetch, HEADERS
from adlinks import (EXCHANGE_NAMES, AD_LINK_TEMPLATES, ad_link, market_link,
                     resolve_templates, render_template, template_is_exact, taker_side)
import storage
from storage import build_store, database_connected, probe_store

# ── paths: always relative to this file (works with systemd WorkingDirectory) ──
# P2P_CONFIG_FILE / P2P_STATE_FILE override them (tests, or installs that keep
# their data outside the code directory).
BASE_DIR = Path(__file__).resolve().parent
CONFIG = Path(os.getenv("P2P_CONFIG_FILE") or (BASE_DIR / "config.json"))
DB = BASE_DIR / "data.json"

# ── state store ──
# Apply stored bot settings and Telegram-selected custom DB credentials before
# selecting the state store. The setup page contributes bot settings only; the
# terminal wizard/deployment environment select the backend, while /database in
# Telegram stores and activates a custom REST pair.
try:
    import runtime_config
    runtime_config.apply(BASE_DIR)
except Exception as e:                            # setup storage must never stop the bot
    logging.getLogger("p2p-bot").warning("Stored settings unavailable before state setup: %s", e)

# data.json is the default; P2P_STATE_BACKEND can explicitly select file,
# Redis, or auto detection (see storage.py).
STORE = build_store(BASE_DIR)

ICON = {"binance": "🟡", "bybit": "🟣", "okx": "⚫", "bitget": "🔵"}
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
log = logging.getLogger("p2p-bot")


def _fatal(msg: str):
    """Log the fatal problem and exit."""
    log.error(msg)
    sys.exit(1)


def _write_config(cfg: dict) -> bool:
    """Persist config.json when possible — never fatal (read-only hosts)."""
    try:
        json.dump(cfg, open(CONFIG, "w"), indent=1)
        try: os.chmod(CONFIG, 0o600)
        except Exception: pass
        return True
    except Exception as e:
        log.info("config.json not writable (%s) — using environment configuration", e)
        return False

# ── CLI / ENV ──
def parse_cli():
    p = argparse.ArgumentParser(description="P2P Merchant Price Bot", add_help=True)
    p.add_argument("--setup", action="store_true", help="Re-run interactive setup wizard")
    p.add_argument("--reconfigure", action="store_true", help="Alias for --setup")
    p.add_argument("--token", help="Bot token from @BotFather")
    p.add_argument("--admins", help="Telegram user ID(s), comma-separated")
    p.add_argument("--asset", help="Asset, e.g. USDT")
    p.add_argument("--fiat", help="Fiat, e.g. USD")
    p.add_argument("--interval", type=int, help="Check interval seconds")
    # parse_known_args: never die on foreign argv (pytest, process managers, runtimes)
    args, _unknown = p.parse_known_args()
    return args

CLI = parse_cli()
if CLI.reconfigure:
    CLI.setup = True

# ── config helpers ──
def ask(q, default=None, check=None):
    while True:
        v = input(f"{q}{f' [{default}]' if default else ''}: ").strip() or (default or "")
        if v and (check is None or check(v)): return v
        print("  ❌ Invalid, try again.")

def env_or_cli(name_envs, cli_val, default=None):
    for n in name_envs:
        v = os.getenv(n)
        if v: return v.strip()
    if cli_val: return str(cli_val).strip()
    return default

def setup_interactive(existing=None):
    print("\n🤖 P2P Price Bot — first-time setup\n" + "-" * 40)
    print("  Get token from @BotFather → /newbot")
    print("  Get your ID from @userinfobot\n")
    def prefill(key, envs, cli_v, fallback):
        if existing and existing.get(key): return str(existing[key])
        v = env_or_cli(envs, cli_v, None)
        return v if v else fallback
    cfg = {
        "token":    ask("Bot token from @BotFather",
                        prefill("token", ["BOT_TOKEN","TELEGRAM_BOT_TOKEN","TOKEN"], CLI.token, None),
                        check=lambda v: ":" in v),
        "admins":   ask("Your Telegram user ID(s), comma-separated (from @userinfobot)",
                        prefill("admins", ["ADMIN_IDS","ADMINS"], CLI.admins, None),
                        check=lambda v: all(x.strip().isdigit() for x in v.split(","))),
        "asset":    ask("Asset", prefill("asset", ["ASSET"], CLI.asset, "USDT")).upper(),
        "fiat":     ask("Fiat currency", prefill("fiat", ["FIAT"], CLI.fiat, "USD")).upper(),
        "interval": int(ask("Check prices every N seconds",
                            str(prefill("interval", ["INTERVAL"], CLI.interval, "60")), check=str.isdigit)),
    }
    _write_config(cfg)
    print(f"✅ Saved to {CONFIG}. Re-run with  python bot.py --setup  to change.\n")
    return cfg

def load_config():
    # Settings saved on the setup page (/api/setup) or by `python setup_cli.py`
    # live in the state store; copy whatever the environment does not provide
    # into it before anything below reads the values.
    try:
        import runtime_config
        runtime_config.apply(BASE_DIR)
    except Exception as e:
        log.warning("Stored settings unavailable: %s", e)

    file_cfg = {}
    if CONFIG.exists():
        try: file_cfg = json.loads(CONFIG.read_text())
        except Exception as e:
            log.warning("config.json unreadable: %s — will recreate", e)
            file_cfg = {}

    env_token = env_or_cli(["BOT_TOKEN","TELEGRAM_BOT_TOKEN","TOKEN"], CLI.token)
    env_admins = env_or_cli(["ADMIN_IDS","ADMINS"], CLI.admins)
    env_asset = env_or_cli(["ASSET"], CLI.asset)
    env_fiat = env_or_cli(["FIAT"], CLI.fiat)
    env_interval = env_or_cli(["INTERVAL"], CLI.interval)

    if CLI.setup:
        merged = dict(file_cfg)
        if env_token: merged["token"] = env_token
        if env_admins: merged["admins"] = env_admins
        if env_asset: merged["asset"] = env_asset.upper()
        if env_fiat: merged["fiat"] = env_fiat.upper()
        if env_interval: merged["interval"] = int(str(env_interval).strip())
        return setup_interactive(merged)

    if not file_cfg and env_token and env_admins:
        log.info("Creating config.json from environment variables")
        cfg = {
            "token": env_token,
            "admins": env_admins.replace(" ", ""),
            "asset": (env_asset or "USDT").upper(),
            "fiat": (env_fiat or "USD").upper(),
            "interval": int(str(env_interval or "60").strip()),
        }
        if ":" not in cfg["token"]:
            _fatal("BOT_TOKEN invalid (missing ':')")
        _write_config(cfg)
        return cfg

    if file_cfg:
        dirty = False
        if env_token and env_token != file_cfg.get("token"):
            file_cfg["token"] = env_token; dirty = True; log.info("Overriding token from env")
        if env_admins and env_admins.replace(" ","") != file_cfg.get("admins"):
            file_cfg["admins"] = env_admins.replace(" ",""); dirty = True; log.info("Overriding admins from env")
        if env_asset and env_asset.upper() != file_cfg.get("asset"):
            file_cfg["asset"] = env_asset.upper(); dirty = True
        if env_fiat and env_fiat.upper() != file_cfg.get("fiat"):
            file_cfg["fiat"] = env_fiat.upper(); dirty = True
        if env_interval and str(env_interval) != str(file_cfg.get("interval")):
            try: file_cfg["interval"] = int(str(env_interval).strip()); dirty=True
            except: pass
        if dirty:
            _write_config(file_cfg)
        return file_cfg

    if sys.stdin.isatty():
        return setup_interactive(file_cfg)
    _fatal("No configuration found. Set the BOT_TOKEN and ADMIN_IDS environment "
           "variables (and ASSET/FIAT/INTERVAL), or create config.json with "
           "`python bot.py --setup`.")

cfg = load_config()

TOKEN, ASSET, FIAT, INTERVAL = cfg["token"], cfg["asset"], cfg["fiat"], int(cfg["interval"])
try:
    ADMINS = {int(x.strip()) for x in cfg["admins"].split(",") if x.strip()}
except Exception:
    _fatal(f"admins field invalid: {cfg.get('admins')!r} — should be comma-separated IDs")
    raise

if ":" not in TOKEN:
    _fatal("token invalid — should contain ':'")

# ── state ──
# default look of the inline Buy / Sell buttons under the group post
DEFAULT_BUY_LABEL = "🟢 BUY {PRICE} {NICK}"
DEFAULT_SELL_LABEL = "🔴 SELL {PRICE} {NICK}"

# Persisted separately so the old ad-link default is migrated only once.
LINK_TARGET_VERSION = 1
MAX_EXTRA_BUTTONS = 8
MAX_REPORT_BUTTONS = 100
PROFILE_BUTTON_URLS = ("{URL}", "{PROFILE_URL}")

# ── destinations: the price post goes to every chat that is set ─────────────
# "group" is the classic group/supergroup; "channel" is an optional extra
# channel the bot posts the same report into.  Both keep their own last message
# id (auto-delete / cleanup) and their own change snapshot.
DESTINATIONS = ("group", "channel")
LAST_ID = {"group": "last_msg_id", "channel": "channel_last_msg_id"}
LAST_TIME = {"group": "last_msg_time", "channel": "channel_last_msg_time"}
SNAPSHOT = {"group": "last", "channel": "channel_last"}
CHAT_ID = {"group": "group", "channel": "channel"}
CHAT_TITLE = {"group": "group_title", "channel": "channel_title"}

# ── auto-forward: repost what an admin sends in the private chat ────────────
FORWARD_TARGETS = ("off", "group", "channel", "both")
FORWARD_LABELS = {"off": "OFF", "group": "GROUP", "channel": "CHANNEL", "both": "GROUP + CHANNEL"}
MAX_FORWARD_HISTORY = 20          # how many 📤 Undo buttons stay valid
FORWARD_HISTORY_TTL = 48 * 3600   # …and for how long (seconds)
MAX_CAPTCHA_LENGTH = 1000         # the custom anti-scam challenge text

# ── ↪️ relay: which chats are forwarded *into* the group ────────────────────
# The admin picks the source chats: any channel or group the bot can read.
# With nothing picked the configured channel is relayed, which is what the bot
# did before this option existed — an upgrade changes nobody's setup.
FORWARD_SOURCE_TYPES = ("channel", "group", "supergroup")
FORWARD_SOURCE_ICONS = {"channel": "📢", "group": "👥", "supergroup": "👥"}
MAX_FORWARD_SOURCES = 10          # how many chats may be relayed at once
MAX_SOURCE_TITLE = 120            # titles are only ever shown in a menu
OWN_MESSAGE_LIMIT = 30            # bot messages in a source chat not to relay back
# /start payloads that register a chat (deep links: startgroup= / startchannel=)
SETUP_ACTIONS = ("setgroup", "setchannel", "forwardfrom")

# ➕ Adding a source without a deep link: a **public** channel or group is named
# by its link (``t.me/name``, ``@name``) and the bot looks it up itself.  A
# **private** channel has no link Telegram will resolve for a bot — but a post
# the admin forwards to the bot carries the chat it came from, and the t.me/c/…
# link Telegram offers in "Copy link" names the chat id directly (‑100 + id).
# Either way the admin confirms with one ➕ tap, so nothing starts being relayed
# before they said so — and the chat is checked for readability first.
SOURCE_OFFER_TTL = 3600           # how long "➕ Forward from this chat?" stays valid
MAX_SOURCE_OFFERS = 20            # unanswered offers kept (one small record each)
CHAT_LINK_HOSTS = ("t.me", "telegram.me", "telegram.dog", "www.t.me")
#: t.me/<first part> values that are a Telegram feature, never a chat
CHAT_LINK_RESERVED = frozenset((
    "joinchat", "addstickers", "addemoji", "addtheme", "share", "proxy", "socks",
    "login", "iv", "setlanguage", "bg", "giftcode", "boost", "confirmphone",
    "contact", "web", "k"))
#: t.me/s/<name> is the public *web preview* of a channel — the name follows
CHAT_LINK_PREVIEW = "s"
#: t.me/c/<internal id>/<message> — the link of a private chat, so the id is
#: the chat id Telegram uses once ``-100`` is put in front of it
PRIVATE_LINK_PREFIX = "-100"
MAX_PRIVATE_LINK_DIGITS = 15      # Telegram's own ids stop well before this

# ── 🗂 the chats the bot has been added to (public *and* private) ────────────
# Telegram's Bot API has no way to list the channels an admin joined — a bot
# only ever sees the chats it is itself a member of.  Every chat the bot learns
# about is therefore remembered here: the ones an admin added it to, the ones a
# link or a forwarded post named, and the ones already in use.  That list is
# what 📢 Set channel and ↪️ Forward from offer to pick from, so a channel can be
# added with a tap instead of a deep link — public or private, either way.
KNOWN_CHAT_TYPES = FORWARD_SOURCE_TYPES
MAX_KNOWN_CHATS = 60              # remembered chats: the picker stays scrollable
MAX_KNOWN_TITLE = 120             # a title is only ever shown in a menu
MAX_KNOWN_LABEL = 46              # a button label, icon and ✅ marker included
#: a bare ``-1001234567890`` names a chat just like a link does
CHAT_ID_RE = re.compile(r"^-\d{6,20}$")

# ── 📈 price movement ───────────────────────────────────────────────────────
# The post can say how far each price moved since the group last saw one, and
# it can stay quiet while the move is smaller than the owner allows.
# 0 = "any change", which is what every install did before this existed.
MOVE_CHOICES = (0.0, 0.25, 0.5, 1.0, 2.0)          # percent
MOVE_TITLES = {0.0: "any change", 0.25: "≥ 0.25%", 0.5: "≥ 0.5%",
               1.0: "≥ 1%", 2.0: "≥ 2%"}
# below this the badge says "➖" instead of a hair-thin ±0.00%
MOVE_FLAT = 0.005

# ── anti-scam verification (captcha) ────────────────────────────────────────
# A new member is muted and has to type a random word.  While pending they may
# only send plain text (no links, media or stickers), so a scammer cannot post
# anything useful even before the bot removes them.
CAPTCHA_ATTEMPT_CHOICES = (1, 2, 3, 5, 10)
CAPTCHA_TIMEOUT_CHOICES = (1, 2, 5, 10, 30)        # minutes
CAPTCHA_ACTIONS = ("restrict", "kick", "ban")
CAPTCHA_ACTION_TITLES = {"restrict": "mute until I approve 🔇",
                         "kick": "kick (they can rejoin) 👢",
                         "ban": "ban permanently 🚫"}
CAPTCHA_ACTION_SHORT = {"restrict": "Mute", "kick": "Kick", "ban": "Ban"}
CAPTCHA_LOCK_TTL = 48 * 3600      # how long a failed record stays for the admin
DEFAULT_CAPTCHA_MESSAGE = (
    "🛡 <b>Anti-scam check</b>\\n\\n"
    "{MENTION} welcome to <b>{GROUP}</b>! Scammer bots are everywhere, so type this word "
    "to unlock the group:\\n\\n"
    "<code>{WORD}</code>\\n\\n"
    "⏳ You have {MINUTES} minutes · {LEFT} attempts left."
)
# Short, unambiguous words: the challenge must be easy to type on a phone.
CAPTCHA_WORDS = (
    "amber", "anchor", "apple", "beacon", "bison", "blossom", "bridge", "canyon",
    "cedar", "cobalt", "comet", "coral", "crystal", "dahlia", "delta", "desert",
    "ember", "falcon", "fjord", "forest", "garden", "glacier", "harbor", "hazel",
    "horizon", "iris", "ivory", "jade", "jungle", "kettle", "lagoon", "lantern",
    "lilac", "meadow", "mesa", "mint", "moss", "nectar", "nimbus", "ocean",
    "olive", "onyx", "orchid", "panda", "pebble", "pepper", "petal", "pine",
    "prairie", "quartz", "quiver", "raven", "reef", "river", "saffron", "sage",
    "savanna", "scarlet", "sierra", "silver", "summit", "sunset", "thunder",
    "tiger", "topaz", "tulip", "tundra", "valley", "velvet", "willow", "zephyr",
)

# Chat permissions used by the anti-scam check.  ``PENDING`` deliberately keeps
# plain text enabled — Telegram mutes *everything* when can_send_messages is
# False, and then nobody could ever type the word.
PENDING_PERMISSIONS = ChatPermissions(can_send_messages=True)
MUTED_PERMISSIONS = ChatPermissions.no_permissions()
MEMBER_PERMISSIONS = ChatPermissions(
    can_send_messages=True, can_send_audios=True, can_send_documents=True,
    can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
    can_send_voice_notes=True, can_send_polls=True, can_send_other_messages=True,
    can_add_web_page_previews=True, can_invite_users=True,
)

# ── 🚪 join check: the question a stranger answers before the bot opens ──────
# The bot belongs to its owner, so a stranger who finds it is not left with a
# bare "not authorised": the bot asks a short question first — a random sum by
# default, or the owner's own question — and only then hands over the links to
# the channel/group the prices are published in.  The question comes again on
# every /start until it is answered, so nobody gets in by simply walking away.
JOIN_CHECK_KINDS = ("math", "word", "custom")
#: kind → what the admin screen calls it
JOIN_KIND_TITLES = {"math": "➕ A maths sum",
                    "word": "🔤 Type the word",
                    "custom": "✍️ My own question"}
#: kind → the short name a button shows
JOIN_KIND_SHORT = {"math": "Maths sum", "word": "Word", "custom": "My question"}
JOIN_ATTEMPT_CHOICES = (1, 2, 3, 5)
JOIN_TIMEOUT_CHOICES = (2, 5, 10, 30)          # minutes to answer
JOIN_LOCK_CHOICES = (5, 15, 60, 720)           # minutes to wait after failing
JOIN_LOCK_TITLES = {5: "5 min", 15: "15 min", 60: "1 hour", 720: "12 hours"}
JOIN_MAX_VERIFIED = 5000          # remembered members; the oldest records fall off
JOIN_MAX_PENDING = 2000           # unanswered questions kept in the state
JOIN_CHALLENGE_TTL = 7 * 24 * 3600    # …and for how long (a question nobody answered)
JOIN_MAX_QUESTION = 300           # a custom question, in characters
JOIN_MAX_ANSWER = 100             # its answer — long enough for a short sentence
JOIN_MAX_WELCOME = 1000           # the message sent once the question is answered
DEFAULT_JOIN_QUESTION = (
    "🚪 <b>One quick question</b>\n\n"
    "Hi {NAME}! To keep bots out, answer this one before I open:\n\n"
    "{QUESTION}\n\n"
    "⏳ {MINUTES} minutes · {LEFT} attempt(s) left."
)
DEFAULT_JOIN_WELCOME = (
    "✅ <b>Verified — welcome!</b>\n\n"
    "Thanks {NAME}, you answered the question. {WHERE}"
    "This chat only runs the check; the prices are posted by the bot's owner."
)

# ── 🧹 group cleanup: remove join notices and every useless message ─────────
# The group is a price board, not a chat room: "X joined the group" notices and
# member spam push the price post off the screen.  Each rule below is its own
# switch, so the admin chooses exactly how strict the group is — from "only the
# join/left notices" (what the bot always did) to 🔇 strict, where an ordinary
# member cannot leave anything standing at all.
#
# Three kinds of sender are *never* touched, whatever is switched on:
#   • the bot itself (the price post, the 🛡 challenge, ↪️ relayed messages),
#   • the bot's admins and the group's own administrators,
#   • a member who is answering the 🛡 anti-scam check — that flow owns them.
CLEANUP_RULES = (
    ("delete_join_left", "🚪 Join/left notices",
     "\"X joined the group\" and \"X left the group\" service messages"),
    ("cleanup_service", "🧾 Other service notices",
     "changed title/photo, pinned messages, invite links, video chats, topics"),
    ("cleanup_links", "🔗 Links & @usernames",
     "any message holding a URL, a t.me link or an @username"),
    ("cleanup_media", "🖼 Media & stickers",
     "stickers, GIFs, photos, videos, voice notes, audio and files"),
    ("cleanup_forwards", "↩️ Forwarded messages",
     "messages forwarded from another chat, channel or bot"),
    ("cleanup_commands", "⌨️ Commands",
     "\"/something\" typed by an ordinary member"),
    ("cleanup_strict", "🔇 Strict: members post nothing",
     "every message from an ordinary member is removed"),
)
CLEANUP_RULE_KEYS = tuple(key for key, _label, _about in CLEANUP_RULES)
CLEANUP_RULE_LABELS = {key: label for key, label, _about in CLEANUP_RULES}
CLEANUP_RULE_ABOUT = {key: about for key, _label, about in CLEANUP_RULES}
# What the log, the admin DM and the group warning say about a removal.
CLEANUP_REASONS = {
    "delete_join_left": "it is a join/left notice",
    "cleanup_service": "it is a Telegram service notice",
    "cleanup_links": "it holds a link or an @username",
    "cleanup_media": "it is media or a sticker",
    "cleanup_forwards": "it was forwarded",
    "cleanup_commands": "it is a command",
    "cleanup_strict": "members cannot post in this group",
}
# The order the rules are tested (and reported) in — 🔇 strict says it best.
CLEANUP_ORDER = ("cleanup_strict", "cleanup_service", "cleanup_links", "cleanup_media",
                 "cleanup_forwards", "cleanup_commands")
CLEANUP_NOTIFY = ("off", "group", "admin")
CLEANUP_NOTIFY_TITLES = {"off": "silent 🤫",
                         "group": "a short warning in the group 💬",
                         "admin": "a private message to the admins 📩"}
CLEANUP_NOTIFY_SHORT = {"off": "Silent", "group": "Warn", "admin": "Tell admins"}
CLEANUP_NOTICE_SECONDS = 20        # how long a group warning stays visible
CLEANUP_NOTICE_LIMIT = 10          # …and how many are remembered for the sweep
CLEANUP_ADMIN_TTL = 600            # the group's admin list is read at most every 10 min
CLEANUP_SKIP_LIMIT = 200           # message ids another handler already dealt with
CLEANUP_MASTER_KEY = "cleanup_enabled"

# Service messages other than join/leave: Telegram sets exactly one of these on
# the message it posts into the chat, which makes them easy to recognise.
SERVICE_MESSAGE_ATTRS = (
    "new_chat_title", "new_chat_photo", "delete_chat_photo", "group_chat_created",
    "supergroup_chat_created", "channel_chat_created", "pinned_message",
    "message_auto_delete_timer_changed", "migrate_to_chat_id", "migrate_from_chat_id",
    "video_chat_scheduled", "video_chat_started", "video_chat_ended",
    "video_chat_participants_invited", "proximity_alert_triggered",
    "forum_topic_created", "forum_topic_edited", "forum_topic_closed",
    "forum_topic_reopened", "general_forum_topic_hidden", "general_forum_topic_unhidden",
    "write_access_allowed", "chat_shared", "users_shared", "bot_allowed",
    "chat_background_set", "boost_added", "giveaway_created", "giveaway",
    "giveaway_winners", "giveaway_completed", "invoice", "successful_payment",
    "refunded_payment",
)
# Anything of these makes a member's message "media" for the 🖼 rule.
MEDIA_MESSAGE_ATTRS = (
    "photo", "video", "animation", "document", "audio", "voice", "video_note",
    "sticker", "contact", "location", "venue", "poll", "dice", "game",
    "paid_media",
)
# Entity types that mean the message carries a link or points at another user.
LINK_ENTITY_TYPES = ("url", "text_link", "mention")
LINK_PATTERN = re.compile(
    r"(?:https?://|www\.|t\.me/|(?:^|[\s(<\[])[@][A-Za-z][A-Za-z0-9_]{3,})", re.IGNORECASE)

DEFAULT_SETTINGS = {
    "show_liquidity": False,
    # ── 📈 price movement: what the post says, and when it is sent ──
    # show_change puts the move since the last post next to every price
    # (📈 +0.42%); min_move suppresses a repost unless a price moved at least
    # that much (0 = post on any change, the behaviour every install had).
    "show_change": True,
    "min_move": 0.0,
    "show_buttons": True,
    "custom_header": "",
    "custom_body": "",     # per-merchant line template for the group post
    "custom_footer": "",
    "auto_delete": True,  # delete previous group message on new post
    "delete_after_hours": 24,  # auto delete after 24h
    "delete_join_left": True,  # delete Telegram "X joined/left the group" service messages
    # ── 🧹 group cleanup: which useless messages the bot removes ──
    # The master switch is ON so the join/left rule above keeps behaving exactly
    # as it always did; every other rule starts OFF and is opt-in.
    "cleanup_enabled": True,
    "cleanup_service": False,    # other service notices (title/photo, pins, invites…)
    "cleanup_links": False,      # messages with a URL, t.me link or @username
    "cleanup_media": False,      # stickers, GIFs, photos, video, voice, files
    "cleanup_forwards": False,   # forwarded messages
    "cleanup_commands": False,   # "/command" typed by an ordinary member
    "cleanup_strict": False,     # nothing from ordinary members stays at all
    "cleanup_notify": "off",     # "off" | "group" (a warning) | "admin" (a DM)
    # ── Buy / Sell buttons (editable from the private bot chat) ──
    "buttons_order": "buy_sell",   # "buy_sell" = Buy left / Sell right, "sell_buy" = the opposite
    "btn_buy_enabled": True,      # remove/restore either built-in button independently
    "btn_sell_enabled": True,
    "extra_buttons": [],          # {id, label, url}; appended per merchant, two per row
    "btn_buy_label": "",           # empty = DEFAULT_BUY_LABEL
    "btn_sell_label": "",          # empty = DEFAULT_SELL_LABEL
    "btn_buy_url": "",             # empty = selected target (profile by default)
    "btn_sell_url": "",            # empty = selected target (profile by default)
    # ── where the buttons/prices point ──
    "btn_link_mode": "profile",    # "profile" = merchant profile, "ad" = optional ad-link templates
    "ad_link_templates": {},       # per-exchange deep-link overrides (see adlinks.py)
    "price_links": True,           # also make the prices in the post clickable
    # ── look of the buttons and the post ──
    "button_icons": {},            # {"🟢": {"icon": "<custom emoji id>", "style": "success"}}
    "post_photo": "",              # banner for the group post: file_id or https URL
    "post_photo_kind": "photo",    # how to send it: "photo" (send_photo) | "animation" (GIF)
    "post_photo_size": {},         # what the uploaded file measures: {width, height, duration}
    "post_photo_hd": True,         # deliver the banner at its own size (📐 Full HD)
    "post_photo_raw": False,       # the GIF came in as a file → its id is a document id
    # ── reposting what the admin sends in the private chat ──
    "forward_target": "group",     # "off" | "group" | "channel" | "both"
    # ── ↪️ reposting new messages from the selected chats into the group ──
    # which chats: state["forward_sources"] (empty = the configured channel)
    "channel_to_group": True,
    "group_to_channel": False,     # opt in: ordinary group posts to price channel
    # ── anti-scam verification for new members ──
    "captcha_enabled": True,       # mute new members until they type a random word
    "captcha_message": "",         # empty = DEFAULT_CAPTCHA_MESSAGE
    "captcha_attempts": 3,         # wrong words before the member is muted/removed
    "captcha_timeout": 5,          # minutes before a pending challenge expires
    "captcha_action": "restrict",  # what happens then: "restrict" | "kick" | "ban"
    # ── 🚪 join check: the question a new user answers in the private chat ──
    "join_check_enabled": True,     # ask strangers a question before answering them
    "join_check_kind": "math",      # "math" | "word" | "custom"
    "join_check_attempts": 3,       # wrong answers before the cooldown
    "join_check_timeout": 10,       # minutes a question stays answerable
    "join_lock_minutes": 15,        # minutes to wait after running out
    "join_question": "",            # the owner's own question (kind == "custom")
    "join_answer": "",              # its answer, matched case-insensitively
    "join_welcome": "",             # empty = DEFAULT_JOIN_WELCOME
}

def clean_extra_button_label(value) -> str:
    """Custom captions are plain text, not HTML or price templates."""
    if not isinstance(value, str):
        return ""
    label = " ".join(value.split())
    return label if 0 < len(label) <= 60 and not any(ord(ch) < 32 or ord(ch) == 127 for ch in label) else ""


def valid_extra_button_url(value) -> bool:
    if not isinstance(value, str) or not value or len(value) > 2048:
        return False
    if value in PROFILE_BUTTON_URLS:
        return True
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in '<>"{}\\' for ch in value):
        return False
    try:
        parsed = urlsplit(value)
        # Read .port too: urllib rejects malformed ports here, not at urlsplit().
        port = parsed.port
        return bool(parsed.scheme in ("https", "http", "tg") and parsed.hostname
                    and parsed.username is None and parsed.password is None
                    and (port is None or port > 0))
    except ValueError:
        return False


def normalize_extra_buttons(value) -> list[dict]:
    """Copy valid saved records; malformed state must not break a group post."""
    if not isinstance(value, list):
        return []
    result, seen = [], set()
    for item in value:
        if not isinstance(item, dict):
            continue
        ident = item.get("id")
        label = clean_extra_button_label(item.get("label"))
        url = item.get("url")
        url = url.strip() if isinstance(url, str) else ""
        if (not isinstance(ident, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,24}", ident)
                or ident in seen or not label or not valid_extra_button_url(url)):
            continue
        result.append({"id": ident, "label": label, "url": url})
        seen.add(ident)
        if len(result) == MAX_EXTRA_BUTTONS:
            break
    return result


# ── button icons (custom emoji images) & the post banner ────────────────────
# Telegram can show a custom emoji — a premium, often animated "image" — in
# front of a button label, and colour the button (Bot API 9.4).  Only PTB 22.7
# names those fields, but 21.6 forwards them verbatim through ``api_kwargs``, so
# the pinned dependency already supports them.
#
# The icon is chosen by the emoji a label starts with: an admin sets it once for
# 🟢 and every button whose label starts with 🟢 shows it.  That is what makes
# this work for *every* button in the bot — the group post, the panel, the menus
# — without a per-button setting for each of them.
BUTTON_STYLES = ("success", "danger", "primary")
STYLE_TITLES = {"success": "green 🟢", "danger": "red 🔴", "primary": "blue 🔵"}
CAPTION_LIMIT = 1024              # Telegram's limit for a photo caption

# Leading emoji of a label, including the variation selectors and ZWJ sequences
# Telegram builds emoji from ("⚙️" is U+2699 U+FE0F, "👁" is a lone pictograph).
_EMOJI_RUN_RE = re.compile(
    r"^((?:[0-9#*]\uFE0F?\u20E3"
    r"|[\U0001F000-\U0001FAFF\u2300-\u23FF\u2460-\u24FF\u25A0-\u25FF"
    r"\u2600-\u27BF\u2B00-\u2BFF\u2190-\u21FF\u2900-\u297F"
    r"\u00A9\u00AE\u203C\u2049\u2122\u2139\u3030\u303D\u3297\u3299"
    r"\uFE0F\u200D\u20E3\U000E0020-\U000E007F])+)\s*",
    re.UNICODE,
)


def leading_emoji(text: str) -> str:
    """The emoji a button label starts with (``"⚙️ Settings"`` → ``"⚙️"``)."""
    match = _EMOJI_RUN_RE.match((text or "").lstrip())
    return match.group(1) if match else ""


def icon_key(value: str) -> str:
    """The lookup key for a label or a stored emoji — ``""`` when unusable.

    Also keeps the key small enough for ``callback_data`` (64 bytes), which is
    where it travels while an admin edits it.
    """
    key = leading_emoji(value)
    return key if key and len(key.encode()) <= 48 else ""


def clean_icon_id(value) -> str:
    """A custom emoji id — a plain number, exactly as Telegram reports it."""
    text = str(value or "").strip()
    return text if text.isdigit() and 1 <= len(text) <= 25 else ""


def normalize_button_icons(value) -> dict:
    """Copy the valid saved icon records; malformed state must not break a post."""
    if not isinstance(value, dict):
        return {}
    result = {}
    for key, entry in value.items():
        key = icon_key(key) if isinstance(key, str) else ""
        if not key:
            continue
        if isinstance(entry, str):                     # tolerate a bare id
            entry = {"icon": entry}
        if not isinstance(entry, dict):
            continue
        icon = clean_icon_id(entry.get("icon"))
        style = entry.get("style")
        style = style if style in BUTTON_STYLES else ""
        if icon or style:
            result[key] = {"icon": icon, "style": style}
    return result


def button_icons() -> dict:
    return normalize_button_icons(get_settings().get("button_icons"))


def button_icon(label: str, override: str | None = None) -> tuple[str, str]:
    """``(custom emoji id, style)`` for a label — ``("", "")`` when nothing is set."""
    key = icon_key(override) if override is not None else icon_key(label)
    entry = button_icons().get(key) if key else None
    return (entry["icon"], entry["style"]) if entry else ("", "")


# Telegram only shows button icons to bots with a Fragment username, or in
# messages sent to chats when the bot owner has Premium.  A server that refuses
# them must not cost us the price post: remember the refusal for this process
# and keep sending plain buttons (the price post matters more than its looks).
# The memory is the icon map that failed, so editing 🖼 Button icons tries again
# instead of staying plain until a restart.
_rejected_icons: dict | None = None


def icons_available() -> bool:
    """Whether buttons may carry icons — False while the refused set is unchanged."""
    if _rejected_icons is None:
        return True
    try:
        return button_icons() != _rejected_icons
    except Exception:                                  # pragma: no cover - defensive
        return False


def disable_button_icons(reason) -> None:
    global _rejected_icons
    if _rejected_icons is None:
        log.warning("Telegram refused the button icons (%s) — sending plain buttons from now "
                    "on. Remove the icon in 🖼 Button icons, or get the bot a Fragment username "
                    "/ a Premium owner.", reason)
    try:
        _rejected_icons = button_icons()
    except Exception:                                  # pragma: no cover - defensive
        _rejected_icons = {}


def _looks_like_icon_refusal(error) -> bool:
    text = str(error).lower()
    return ("icon_custom_emoji" in text or "custom emoji" in text
            or ("button" in text and "emoji" in text))


def B(text, *, icon=None, style=None, **kwargs):
    """``InlineKeyboardButton`` plus the configured custom-emoji icon / colour.

    Every button in the bot is built through this wrapper, so one 🖼 Button icons
    entry restyles every button that starts with that emoji — group post and
    admin panel alike.  Never raises: a broken setting leaves a plain button.
    """
    try:
        icon_id, saved_style = button_icon(text, icon)
    except Exception as e:                             # pragma: no cover - defensive
        log.warning("Button icon lookup failed (%s) — using a plain button", e)
        icon_id, saved_style = "", ""
    extras = {}
    if icons_available():
        if icon_id:
            extras["icon_custom_emoji_id"] = icon_id
        chosen = style or saved_style
        if chosen in BUTTON_STYLES:
            extras["style"] = chosen
    if extras:
        kwargs["api_kwargs"] = {**(kwargs.get("api_kwargs") or {}), **extras}
    return _TelegramButton(text, **kwargs)


# ── the post banner ─────────────────────────────────────────────────────────
#: how a banner is delivered — a still picture goes out with ``send_photo``, a
#: GIF (or any other silent animation) with ``send_animation``, which Telegram
#: plays inline in the post.  ``post_photo`` holds *what* to send,
#: ``post_photo_kind`` *how* — an animation file id only works with the method
#: it came from — and ``post_photo_size`` *how big*, so the post shows the file
#: at the size it was uploaded at instead of a preview (📐 Full HD).
BANNER_KINDS = ("photo", "animation")
BANNER_KIND_LABELS = {"photo": "photo", "animation": "GIF"}
#: the ``awaiting_custom`` keys the banner screens use (``banner_photo`` is the
#: old name of ``banner_media``, still honoured for a prompt left open across
#: an upgrade)
BANNER_AWAITING = ("banner_media", "banner_photo", "banner_url", "banner_gif_url")
#: a URL ending in one of these is delivered as an animation
ANIMATION_URL_SUFFIXES = (".gif", ".mp4")


def valid_photo_url(value: str) -> bool:
    """An http(s) image URL Telegram can download for ``send_photo``."""
    if not isinstance(value, str) or not value or len(value) > 2048:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in '<>"\\' for ch in value):
        return False
    try:
        parsed = urlsplit(value)
        return bool(parsed.scheme in ("http", "https") and parsed.hostname
                    and parsed.username is None and parsed.password is None)
    except ValueError:
        return False


def clean_banner(value) -> str:
    """A banner is a Telegram file id or an http(s) image URL — nothing else."""
    text = str(value or "").strip()
    if not text or len(text) > 2048:
        return ""
    if text.startswith(("http://", "https://")):
        return text if valid_photo_url(text) else ""
    return text if re.fullmatch(r"[A-Za-z0-9_\-=]{10,200}", text) else ""


def clean_banner_kind(value) -> str:
    """``"animation"`` for a GIF, ``"photo"`` for anything else (the default)."""
    kind = str(value or "").strip().lower()
    return kind if kind in BANNER_KINDS else "photo"


def banner_kind() -> str:
    """How the current banner has to be sent: ``"photo"`` or ``"animation"``."""
    return clean_banner_kind(get_settings().get("post_photo_kind"))


def banner_kind_label(kind: str = "") -> str:
    """``"GIF"`` or ``"photo"`` — what the admin is shown for the current banner."""
    return BANNER_KIND_LABELS.get(clean_banner_kind(kind or banner_kind()), "photo")


def banner_kind_from_url(url) -> str:
    """A link that ends in ``.gif`` / ``.mp4`` is an animation, the rest a photo."""
    try:
        path = urlsplit(str(url or "")).path.lower()
    except ValueError:
        return "photo"
    return "animation" if path.endswith(ANIMATION_URL_SUFFIXES) else "photo"


#: An HD banner is delivered with the measurements of the file the admin sent:
#: ``sendAnimation`` then plays the GIF at its own size, instead of the small
#: preview Telegram picks for an animation that carries no size info.  A still
#: photo needs nothing (``sendPhoto`` always uses the largest copy of the
#: upload) and a URL — like a GIF that arrived as a plain file — has no
#: measured size here, so no size is claimed for it: a wrong one, shown as a
#: stretched or letterboxed banner, is worse than none.
BANNER_SIZE_LIMITS = {"width": (1, 10000), "height": (1, 10000)}
#: how long a silent GIF/MP4 may claim to play for — a decoration, so an absurd
#: value is dropped instead of throwing the whole size away
BANNER_DURATION_LIMIT = 600


def _size_number(raw, low: int, high: int):
    """One field of a banner size: an int inside its bounds, ``0`` when absent.

    ``None`` means *unusable* — the caller then drops the whole size.
    """
    if raw is None or raw == "":
        return 0 if low == 0 else None
    if isinstance(raw, bool):
        return None
    try:
        number = int(round(float(raw)))
    except (TypeError, ValueError):
        return None
    return number if low <= number <= high else None


def clean_banner_size(value) -> dict:
    """A believable ``{width, height, duration}`` — or nothing at all."""
    if not isinstance(value, dict):
        return {}
    size = {}
    for key, (low, high) in BANNER_SIZE_LIMITS.items():
        number = _size_number(value.get(key), low, high)
        if number is None:
            return {}                      # half a size is worse than none
        size[key] = number
    duration = _size_number(value.get("duration"), 0, BANNER_DURATION_LIMIT)
    size["duration"] = duration or 0                       # only the play length, so never fatal
    return size


def banner_size() -> dict:
    """What the current banner measures (``{}`` when nothing is known about it)."""
    return clean_banner_size(get_settings().get("post_photo_size"))


def banner_hd() -> bool:
    """Post the banner at its own size — on, unless the admin turned it off."""
    return bool(get_settings().get("post_photo_hd", True))


def banner_hd_label() -> str:
    """``"ON ✅"`` / ``"OFF ❌"`` — how the 📐 switch reads on the banner screen."""
    return "ON ✅" if banner_hd() else "OFF ❌"


def toggle_banner_hd() -> bool:
    """📐 Full HD on/off for every future post; returns the new state."""
    state["settings"]["post_photo_hd"] = not banner_hd()
    save()
    return banner_hd()


def banner_size_label(size: dict = None) -> str:
    """``"1080×640"`` for the banner screen, ``""`` when the size is unknown."""
    size = banner_size() if size is None else clean_banner_size(size)
    return f"{size['width']}×{size['height']}" if size else ""


def clean_banner_raw(value, banner: str, kind: str) -> bool:
    """Whether a banner id may have to go out as a file — and whether it may at all.

    Only a GIF the admin sent *as a file* has a document id, the one id type
    ``sendAnimation`` sometimes refuses.  A URL is downloaded by Telegram itself
    (sending it as a document would only fetch the same link again) and a photo
    has its own method, so the flag is dropped for both.
    """
    if not value or not banner or clean_banner_kind(kind) != "animation":
        return False
    return not banner.startswith(("http://", "https://"))


def banner_raw() -> bool:
    """Whether the stored GIF id came from a file the admin sent (uncompressed).

    ``sendAnimation`` does not always accept a document id — the post then sends
    the file itself rather than losing the banner.
    """
    return bool(get_settings().get("post_photo_raw"))


def banner_send_kwargs(kind: str = "") -> dict:
    """The ``sendAnimation`` fields that keep the banner in full HD.

    Empty when the banner is a photo (the API has no size field there), when 📐
    Full HD is off, or when nothing is known about the file's size.
    """
    if clean_banner_kind(kind or banner_kind()) != "animation" or not banner_hd():
        return {}
    size = banner_size()
    if not size:
        return {}
    kwargs = {"width": size["width"], "height": size["height"]}
    if size["duration"]:
        kwargs["duration"] = size["duration"]
    return kwargs


def set_banner(value, kind: str = "photo", size=None, raw: bool = False) -> None:
    """Store a banner, *how* it is delivered and *what it measures* (state only)."""
    banner = clean_banner(value)
    kind = clean_banner_kind(kind) if banner else "photo"
    state["settings"]["post_photo"] = banner
    state["settings"]["post_photo_kind"] = kind
    state["settings"]["post_photo_size"] = clean_banner_size(size) if banner else {}
    # only a GIF that came in as a file has a document id to worry about
    state["settings"]["post_photo_raw"] = clean_banner_raw(raw, banner, kind)


def post_banner() -> str:
    return clean_banner(get_settings().get("post_photo"))


# ── destinations: the group and the optional channel ────────────────────────
def chat_of(kind: str):
    """The chat id set for a destination (``"group"`` / ``"channel"``), or None."""
    return state.get(CHAT_ID.get(kind, "group"))

def chat_title_of(kind: str) -> str:
    return state.get(CHAT_TITLE.get(kind, "group_title")) or ""

def unset_destination(kind: str, chat_id=None) -> None:
    """Forget a destination: its chat, title, last message and price snapshot.

    The bot being removed from a chat and an admin unsetting one in 📢 Set channel
    are the same change, so both go through here — and the 🛡 records of a group
    that is no longer registered are dropped with it.
    """
    state[CHAT_ID[kind]] = None
    state[CHAT_TITLE[kind]] = ""
    state[LAST_ID[kind]] = None
    state[LAST_TIME[kind]] = None
    state[SNAPSHOT[kind]] = {}
    if chat_id is not None:
        forget_captchas(chat_id)
    save()

def post_targets() -> list[tuple[str, int]]:
    """Every chat the price report is posted to, in order."""
    out = []
    for kind in DESTINATIONS:
        chat_id = chat_of(kind)
        # a group and its linked channel share nothing here: both are posted to
        if isinstance(chat_id, int) and chat_id not in [c for _, c in out]:
            out.append((kind, chat_id))
    return out

def destination_label(kind: str) -> str:
    """A human name for a destination, e.g. ``"channel @p2p_rates"``."""
    title = chat_title_of(kind)
    return f"{kind} {title}" if title else kind


# ── auto-forward: where an admin's private message is reposted ───────────────
def forward_target() -> str:
    target = get_settings().get("forward_target")
    return target if target in FORWARD_TARGETS else DEFAULT_SETTINGS["forward_target"]

def channel_to_group_enabled() -> bool:
    value = get_settings().get("channel_to_group")
    return value if isinstance(value, bool) else DEFAULT_SETTINGS["channel_to_group"]

def toggle_channel_to_group() -> bool:
    enabled = not channel_to_group_enabled()
    state["settings"]["channel_to_group"] = enabled
    save()
    return enabled

def group_to_channel_enabled() -> bool:
    value = get_settings().get("group_to_channel")
    return value if isinstance(value, bool) else DEFAULT_SETTINGS["group_to_channel"]

def toggle_group_to_channel() -> bool:
    enabled = not group_to_channel_enabled()
    state["settings"]["group_to_channel"] = enabled
    save()
    return enabled


# ── ↪️ relay sources: which channel/group is forwarded into the group ────────
def normalize_forward_sources(value) -> dict:
    """Keep the usable source records — a broken one must never stop a relay."""
    clean: dict = {}
    if not isinstance(value, dict):
        return clean
    for key, record in value.items():
        if not isinstance(record, dict) or record.get("type") not in FORWARD_SOURCE_TYPES:
            continue
        try:
            chat_id = int(record.get("chat_id", key))
        except (TypeError, ValueError):
            continue
        title = str(record.get("title") or "").strip()[:MAX_SOURCE_TITLE]
        try:
            added = int(record.get("added") or 0)
        except (TypeError, ValueError):
            added = 0
        clean[str(chat_id)] = {"chat_id": chat_id, "title": title,
                               "type": record["type"], "added": added}
        if len(clean) >= MAX_FORWARD_SOURCES:
            break
    return clean

def forward_sources() -> dict:
    """The chats the admin selected, keyed by chat id ({} = relay the channel)."""
    return normalize_forward_sources(state.get("forward_sources"))

def forward_source_records() -> list[dict]:
    """The selected sources in the order they were added (oldest first)."""
    records = list(forward_sources().values())
    records.sort(key=lambda r: r.get("added") or 0)
    return records

def forward_source_ids() -> set[int]:
    """Every chat whose messages are relayed into the group."""
    ids = {record["chat_id"] for record in forward_sources().values()}
    if not ids and isinstance(state.get("channel"), int):
        ids = {state["channel"]}      # nothing chosen yet → the classic behaviour
    return ids

def is_forward_source(chat_id) -> bool:
    """Whether messages from this chat are relayed — also the PTB filter's answer.

    The destination group is never a source: relaying it into itself is
    pointless, and matching it here would take its messages away from the
    🛡 anti-scam handler (PTB runs only the first handler that matches).
    """
    if not channel_to_group_enabled() or not isinstance(state.get("group"), int):
        return False
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        return False
    return chat_id != state["group"] and chat_id in forward_source_ids()

def add_forward_source(chat_id, title="", kind="") -> bool:
    """Select a channel/group to forward from; False when it already was one."""
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        return False
    sources = forward_sources()
    if str(chat_id) in sources:
        return False
    if len(sources) >= MAX_FORWARD_SOURCES:
        log.warning("Forward source limit reached (%s) — %s was not added",
                    MAX_FORWARD_SOURCES, chat_id)
        return False
    sources[str(chat_id)] = {"chat_id": chat_id, "title": str(title or "").strip()[:MAX_SOURCE_TITLE],
                             "type": kind if kind in FORWARD_SOURCE_TYPES else "channel",
                             "added": int(time.time())}
    state["forward_sources"] = sources
    # 🗂 a chat the admin picked is a chat the picker remembers (the save below
    # writes both — the rights stay whatever a link or a join already recorded)
    remember_chat(chat_id, title, sources[str(chat_id)]["type"], save_now=False)
    save()
    return True

def remove_forward_source(chat_id) -> bool:
    """Stop forwarding from a chat; False when it was not selected."""
    sources = forward_sources()
    try:
        removed = sources.pop(str(int(chat_id)), None) is not None
    except (TypeError, ValueError):
        return False
    state["forward_sources"] = sources
    save()                      # the chat itself stays in 🗂 — it can be picked again
    return removed

def source_selected(chat_id) -> bool:
    """Whether this chat was picked by the admin (not just the channel default)."""
    try:
        return str(int(chat_id)) in forward_sources()
    except (TypeError, ValueError):
        return False


# ── 🗂 the chats the bot knows: pick-list behind 📢 Set channel / ↪️ Forward ──
class ChatRef:
    """A chat the picker knows by id — everything ``_set_channel`` and friends need.

    The registry stores ids, titles and usernames, not PTB ``Chat`` objects, so
    a tap on a remembered chat rebuilds one without asking Telegram again (which
    matters on a serverless instance, and for a private chat the bot left).
    """

    def __init__(self, chat_id, title="", kind="channel", username=""):
        self.id = chat_id
        self.title = title
        self.type = kind
        self.username = username


def normalize_known_chats(value) -> dict:
    """The remembered chats — newest sighting first, malformed records dropped."""
    clean: dict = {}
    if not isinstance(value, dict):
        return clean
    now = int(time.time())
    for key, record in value.items():
        if not isinstance(record, dict) or record.get("type") not in KNOWN_CHAT_TYPES:
            continue
        try:
            chat_id = int(record.get("chat_id", key))
        except (TypeError, ValueError):
            continue
        # a record with no usable timestamp sorts last — it is the first to fall
        # off when the list is longer than MAX_KNOWN_CHATS
        seen = _clean_optional_int(record.get("seen")) or 0
        added = _clean_optional_int(record.get("added")) or seen or now
        clean[str(chat_id)] = {
            "chat_id": chat_id,
            "title": str(record.get("title") or "").strip()[:MAX_KNOWN_TITLE],
            "type": record["type"],
            "username": _clean_username(record.get("username")),
            "member": bool(record.get("member", True)),
            "admin": bool(record.get("admin", False)),
            "added": added,
            "seen": seen,
        }
    newest = sorted(clean.items(), key=lambda item: item[1]["seen"], reverse=True)
    return dict(newest[:MAX_KNOWN_CHATS])


def chats_in_use() -> list[tuple[int, str, str]]:
    """The chats already registered: the group, the channel and every ↪️ source.

    A group's exact type (``group`` or ``supergroup``) is not stored, so it is
    listed as a supergroup — both are a 👥 and neither is offered as the price
    channel, which is the only place the difference would show.
    """
    in_use = []
    for kind, chat_id, title in (("supergroup", state.get("group"), state.get("group_title")),
                                 ("channel", state.get("channel"), state.get("channel_title"))):
        if isinstance(chat_id, int):
            in_use.append((chat_id, str(title or ""), kind))
    for record in forward_sources().values():
        in_use.append((int(record["chat_id"]), str(record.get("title") or ""),
                       str(record.get("type") or "channel")))
    return in_use


def known_chats() -> dict:
    """Every chat the bot remembers, keyed by chat id (newest sighting first).

    The chats already in use are merged in even when they were registered before
    the pick-list existed — or while the bot was down and never saw the
    ``my_chat_member`` update — so an upgrade never shows an empty menu and a
    chat that is posting prices can always be picked (or unset) again.
    """
    records = normalize_known_chats(state.get("known_chats"))
    now = int(time.time())
    for chat_id, title, kind in chats_in_use():
        if str(chat_id) in records:
            continue
        records[str(chat_id)] = {"chat_id": chat_id, "title": title, "type": kind,
                                 "username": "", "member": True, "admin": False,
                                 "added": now, "seen": now}
    return normalize_known_chats(records)


def known_chat(chat_id):
    """One remembered chat's record — ``None`` when the bot never saw it."""
    try:
        return known_chats().get(str(int(chat_id)))
    except (TypeError, ValueError):
        return None


def remember_chat(chat_id, title="", kind="", username="", *, member=None, admin=None,
                  save_now=True) -> bool:
    """Store (or refresh) a chat the bot learned about; True when it changed.

    ``member``/``admin`` are ``None`` when the caller does not know: what was
    remembered before is kept, so adding a chat as a ↪️ source never claims
    rights nobody checked.  A title or a username that arrives empty keeps the
    one already stored — the id-only callers must not erase what a link knew.
    """
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        return False
    if not chat_id:
        return False
    records = known_chats()
    old = records.get(str(chat_id)) or {}
    kind = kind if kind in KNOWN_CHAT_TYPES else str(old.get("type") or "")
    if kind not in KNOWN_CHAT_TYPES:
        return False
    now = int(time.time())
    record = {
        "chat_id": chat_id,
        "title": str(title or "").strip()[:MAX_KNOWN_TITLE] or str(old.get("title") or ""),
        "type": kind,
        "username": _clean_username(username) or str(old.get("username") or ""),
        "member": bool(member) if member is not None else bool(old.get("member", True)),
        "admin": bool(admin) if admin is not None else bool(old.get("admin", False)),
        "added": _clean_optional_int(old.get("added")) or now,
        "seen": now,
    }
    if all(old.get(field) == value for field, value in record.items() if field != "seen"):
        return False                              # nothing but the timestamp moved
    records[str(chat_id)] = record
    state["known_chats"] = normalize_known_chats(records)
    if save_now:
        save()
    return True


def remember_known_chat(chat, *, member=None, admin=None, save_now=True) -> bool:
    """The same, straight from a PTB ``Chat`` (or anything shaped like one)."""
    kind = str(getattr(chat, "type", "") or "")
    if kind not in KNOWN_CHAT_TYPES:
        return False                              # a private user chat is no chat to pick
    return remember_chat(getattr(chat, "id", None), getattr(chat, "title", "") or "", kind,
                         getattr(chat, "username", "") or "", member=member, admin=admin,
                         save_now=save_now)


def forget_known_chat(chat_id, *, save_now=True) -> bool:
    """Drop a chat — the bot was removed from it, so it cannot be picked again."""
    records = known_chats()
    try:
        gone = records.pop(str(int(chat_id)), None) is not None
    except (TypeError, ValueError):
        return False
    if not gone:
        return False
    state["known_chats"] = records
    if save_now:
        save()
    return True


def known_chat_records(*, kinds=KNOWN_CHAT_TYPES, members_only=True) -> list[dict]:
    """The pick-list: newest first, only chats of these kinds the bot is in."""
    records = [record for record in known_chats().values()
               if record["type"] in kinds and (record["member"] or not members_only)]
    records.sort(key=lambda record: record.get("seen") or 0, reverse=True)
    return records


def known_chat_link(record: dict) -> str:
    """``t.me/newsroom`` for a public chat, ``private · -100…`` for one without."""
    if record.get("username"):
        return f"t.me/{record['username']}"
    return f"private · {record.get('chat_id')}"


def known_chat_label(record: dict, *, limit: int = MAX_KNOWN_LABEL, mark: str = "") -> str:
    """``📢 News (@newsroom)`` — a button label, shortened to fit Telegram's 64.

    A long title is cut before the @handle is, because the name is what an admin
    recognizes; the handle survives only when there is room for it.
    """
    icon = FORWARD_SOURCE_ICONS.get(record.get("type"), "💬")
    title = str(record.get("title") or "").strip() or str(record.get("chat_id"))
    public = f" (@{record['username']})" if record.get("username") else ""
    prefix, suffix = f"{mark}{icon} ", "" if record.get("member", True) else " ⚠️"
    room = max(8, limit - len(prefix) - len(suffix) - len(public))
    if len(title) > room:
        title, public = title[:room - 1] + "…", ""
    label = f"{prefix}{title}{public}{suffix}"
    return label if len(label) <= limit else label[:limit - 1] + "…"


def chat_ref(chat_id) -> ChatRef | None:
    """A remembered chat as an object the destination setters accept."""
    record = known_chat(chat_id)
    if not record:
        return None
    return ChatRef(record["chat_id"], record.get("title"), record.get("type"),
                   record.get("username"))


# ── ➕ naming a chat by link (public) or by a forwarded post (private) ───────
USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{5,32}$")


def _clean_username(value) -> str:
    """A Telegram @username (5–32 letters, digits, ``_``) — or ``""``."""
    name = str(value or "").strip().lstrip("@")
    return name if USERNAME_RE.fullmatch(name) else ""


def _invite_target(hash_value):
    """``t.me/+Hash`` / ``t.me/joinchat/Hash`` → look the invite up as a chat."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", str(hash_value or "")):
        return None
    return {"kind": "invite", "hash": str(hash_value)}


def _private_link_target(internal_id):
    """``t.me/c/1234/56`` → the chat id of that private channel/supergroup."""
    text = str(internal_id or "")
    if not re.fullmatch(rf"\d{{5,{MAX_PRIVATE_LINK_DIGITS}}}", text):
        return None
    return {"kind": "chat_id", "chat_id": int(f"{PRIVATE_LINK_PREFIX}{text}")}


def parse_source_link(value):
    """Read a chat a link names — ``{kind, …}`` for the lookup, else ``None``.

    ``@name``, ``t.me/name``, ``https://t.me/name/12`` (a message link),
    ``https://t.me/s/name`` (the web preview) and ``https://t.me/+hash`` are all
    accepted, and so is ``https://t.me/c/1234/56`` — the link Telegram gives for
    a **private** channel.  Anything that is not a chat at all (a bot deep link
    like ``t.me/bot?startgroup=…``, a sticker set, an exchange URL, an ordinary
    sentence) gives ``None``, so the message keeps its normal meaning.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 512 or re.search(r"\s", text):
        return None
    if text.startswith("@"):
        username = _clean_username(text)
        return {"kind": "username", "username": username} if username else None
    raw = text if re.match(r"^[a-z][a-z0-9+.\-]*://", text, re.I) else "https://" + text
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    if (parsed.scheme not in ("http", "https")
            or (parsed.hostname or "").lower() not in CHAT_LINK_HOSTS
            or parsed.username or parsed.password):
        return None
    parts = [part for part in (parsed.path or "").split("/") if part]
    if not parts:
        return None
    # a deep link into a bot carries a payload — that is the bot's own link
    if (parsed.query or "").lower().startswith(("start", "startgroup", "startchannel")):
        return None
    first = parts[0]
    if first.lower() == "joinchat" and len(parts) > 1:
        return _invite_target(parts[1])
    if first.startswith("+") and len(first) > 1:
        return _invite_target(first[1:])
    if first.lower() == "c" and len(parts) > 1:
        return _private_link_target(parts[1])
    if first.lower() == CHAT_LINK_PREVIEW and len(parts) > 1:
        first = parts[1]                           # t.me/s/<name> — the preview
    elif first.lower() in CHAT_LINK_RESERVED:
        return None
    username = _clean_username(first)
    return {"kind": "username", "username": username} if username else None


def source_link_label(target) -> str:
    """``@news`` / ``t.me/+Hash`` / ``‑100…`` — what the link names, for a reply."""
    if target.get("kind") == "username":
        return f"@{target.get('username')}"
    if target.get("kind") == "invite":
        return f"t.me/+{target.get('hash')}"
    return str(target.get("chat_id"))


def parse_chat_reference(value):
    """A link **or** a bare chat id naming a chat — ``{kind, …}``, else ``None``.

    ``/setchannel -1001234567890`` and the 🔗 Add-by-link prompt both accept the
    id of a private channel as it stands, which is what the bot's own menus print
    for a chat that has no public link.  A positive id is a user, never a chat,
    so it is refused here.
    """
    target = parse_source_link(value)
    if target:
        return target
    text = str(value or "").strip()
    if CHAT_ID_RE.fullmatch(text):
        return {"kind": "chat_id", "chat_id": int(text)}
    return None


async def resolve_source_chat(bot, target):
    """Ask Telegram for the chat a link points at: ``(chat, error message)``.

    The bot has to be able to see the chat — a public channel or group is
    resolvable through its username, an invite link or a ``t.me/c/…`` id only
    when the bot is already a member.
    """
    if bot is None or not isinstance(target, dict):
        return None, "The bot could not look that up — try again in a moment."
    try:
        if target.get("kind") == "username":
            return await bot.get_chat(f"@{target['username']}"), ""
        if target.get("kind") == "invite":
            # a chat_id parameter accepts an invite link the bot can already use
            return await bot.get_chat(f"https://t.me/+{target['hash']}"), ""
        return await bot.get_chat(int(target["chat_id"])), ""
    except Exception as e:
        return None, source_link_error(target, e)


def source_link_error(target, error) -> str:
    """Why the link could not be opened — and the way that does work."""
    detail = html_escape(str(error))
    if target.get("kind") == "username":
        return (f"Telegram could not open <code>{html_escape(source_link_label(target))}</code> "
                f"({detail}).\n\nA <b>private</b> channel has no public link — forward any of its "
                "posts here instead, or add the bot there and use 📢 Add a channel.")
    return ("The bot is not in that chat, so Telegram will not let it look the chat up "
            f"({detail}).\n\nAdd the bot there as an <b>admin</b> and send the link again — or "
            "forward any post from the chat here, which needs no link at all.")


def source_offers() -> dict:
    records = state.get("source_offers")
    return records if isinstance(records, dict) else {}


def normalize_source_offers(value) -> dict:
    """Offers waiting for a ➕ tap: one small record per admin, expired ones gone."""
    clean: dict = {}
    if not isinstance(value, dict):
        return clean
    now = int(time.time())
    for key, record in value.items():
        if not isinstance(record, dict) or record.get("type") not in FORWARD_SOURCE_TYPES:
            continue
        try:
            user_id, chat_id = int(key), int(record.get("chat_id"))
            offered = int(record.get("ts") or 0)
        except (TypeError, ValueError):
            continue
        if now - offered > SOURCE_OFFER_TTL:
            continue
        clean[str(user_id)] = {"chat_id": chat_id, "type": record["type"],
                               "title": str(record.get("title") or "")[:MAX_SOURCE_TITLE],
                               "username": _clean_username(record.get("username")),
                               "ts": offered,
                               "message_id": _clean_optional_int(record.get("message_id")),
                               "from_chat_id": _clean_optional_int(record.get("from_chat_id"))}
    # newest first — an old offer is the one that expires next
    newest = sorted(clean.items(), key=lambda item: item[1]["ts"], reverse=True)
    return dict(newest[:MAX_SOURCE_OFFERS])


def _clean_optional_int(value):
    """An int, or ``None`` when there is none — for the ids of an offer."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def remember_source_offer(user_id, chat, message=None) -> None:
    """Remember the chat an admin pointed at until they tap ➕ (or it expires).

    ``message`` is what they sent (the link, or the forwarded post): keeping its
    id lets 📤 Post it instead do exactly what would have happened without the
    offer — so asking the question never swallows a message.
    """
    try:
        user_id, chat_id = int(user_id), int(getattr(chat, "id", 0))
    except (TypeError, ValueError):
        return
    if not user_id or not chat_id:
        return
    offers = dict(source_offers())
    offers[str(user_id)] = {"chat_id": chat_id,
                            "title": str(getattr(chat, "title", "") or "")[:MAX_SOURCE_TITLE],
                            "username": _clean_username(getattr(chat, "username", "")),
                            "type": source_kind(chat)[0],
                            "ts": int(time.time()),
                            "message_id": _clean_optional_int(getattr(message, "message_id", None)),
                            "from_chat_id": _clean_optional_int(getattr(message, "chat_id", None))}
    # writing is also the moment to drop what expired — the block stays tiny
    state["source_offers"] = normalize_source_offers(offers)
    save()


def source_offer(user_id):
    """The admin's still-valid offer (``None`` once it expired or was used)."""
    try:
        record = source_offers().get(str(int(user_id)))
    except (TypeError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    if int(time.time()) - int(record.get("ts") or 0) > SOURCE_OFFER_TTL:
        return None
    return record


def forget_source_offer(user_id) -> None:
    """Drop an offer — after ➕, after ✖️, and when it lapsed."""
    offers = dict(source_offers())
    try:
        offers.pop(str(int(user_id)), None)
    except (TypeError, ValueError):
        return
    state["source_offers"] = offers
    save()


def source_kind(chat) -> tuple:
    """``("channel", "📢", "channel")`` — the type, icon and the noun to print."""
    kind = getattr(chat, "type", "") or ""
    if kind not in FORWARD_SOURCE_TYPES:
        kind = "channel"
    return kind, FORWARD_SOURCE_ICONS.get(kind, "💬"), "channel" if kind == "channel" else "group"


async def chat_access(bot, chat_id) -> dict:
    """What the bot may do in a chat: ``{status, member, admin, can_post, can_send}``.

    One ``getChatMember`` call answers every question the menus ask — is the bot
    in that chat at all (a public channel is resolvable by link without being a
    member), may it post there, and is it an admin.  Never raises: a chat the
    bot cannot see simply comes back as "not a member".
    """
    access = {"status": "", "member": False, "admin": False, "can_post": False,
              "can_send": False}
    if bot is None or not chat_id:
        return access
    try:
        member = await bot.get_chat_member(chat_id, getattr(bot, "id", 0))
    except Exception as e:                     # not a member, chat gone, no rights
        log.debug("Cannot check the bot's rights in %s: %s", chat_id, e)
        return access
    status = str(getattr(member, "status", "") or "")
    access["status"] = status
    access["member"] = status in ("member", "restricted", "administrator", "creator")
    access["admin"] = status in ("administrator", "creator")
    # ``None`` (the owner, or a right Telegram did not report) is not a refusal
    access["can_post"] = getattr(member, "can_post_messages", None) is not False
    access["can_send"] = getattr(member, "can_send_messages", None) is not False
    return access


def can_write_in(access: dict, kind: str) -> bool:
    """May the bot write there? A channel needs the admin's posting right."""
    if not access.get("member"):
        return False
    if kind == "channel":
        return bool(access.get("admin")) and bool(access.get("can_post", True))
    return bool(access.get("admin")) or bool(access.get("can_send", True))


async def source_access_note(bot, chat, access: dict | None = None) -> str:
    """One line: can the bot already read that chat, or does it have to be added?"""
    _, _, noun = source_kind(chat)
    chat_id = getattr(chat, "id", None)
    why = ("Telegram only sends channel posts to admins" if noun == "channel"
           else "the bot reads a group's messages as an admin, or with privacy mode off")
    if access is None:
        access = await chat_access(bot, chat_id)
    if access.get("admin"):
        return "✅ The bot is already an <b>admin</b> there — new messages are relayed right away."
    return (f"⚠️ Note: add the bot to that {noun} as an <b>admin</b> first — {why}, so until "
            "then nothing arrives to relay.")


async def source_offer_text(bot, chat, can_post: bool = False, *, as_source: bool = True,
                            as_channel: bool = False, access: dict | None = None,
                            missing: str = "") -> str:
    """The ➕/📢 question: what the chat would be used for, and can the bot read it?"""
    _, icon, noun = source_kind(chat)
    title = html_escape(str(getattr(chat, "title", "") or getattr(chat, "id", "")))
    where = html_escape(group_label() or str(state.get("group")))
    note = await source_access_note(bot, chat, access)
    lines = [f"{icon} <b>{title}</b>"]
    head = (f"➕ <b>Forward from this {noun}?</b>" if as_source
            else f"📢 <b>Use this {noun}?</b>")
    if as_source:
        lines.append(f"New messages there are copied into <b>{where}</b>, with the {noun}'s name "
                     "above them.")
    if as_channel:
        lines.append("📢 <b>Post prices here</b> makes it the channel every price report goes to"
                     + (" — no group is set yet, so the channel would be the only destination."
                        if not state.get("group") else "."))
    actions = ([("➕ relays from that chat from now on" if as_source else None),
                ("📢 posts the prices into it" if as_channel else None),
                ("📤 posts just this message" if can_post else None), "✖️ does neither"])
    how = ("<i>The offer is valid for an hour — "
           + ", ".join(part for part in actions if part) + ".</i>")
    return f"{head}\n\n" + "\n".join(lines) + f"\n\n{note}{missing}\n\n{how}"


def source_offer_kb(chat, can_post: bool = False, *, as_source: bool = True,
                    as_channel: bool = False):
    """The ➕ / 📢 / 📤 / ✖️ buttons under the offer — how the admin answers it."""
    _, icon, _noun = source_kind(chat)
    title = str(getattr(chat, "title", "") or getattr(chat, "id", ""))
    if len(title) > 24:
        title = title[:23] + "…"
    rows = []
    if as_source:
        rows.append([B(f"➕ Forward from {icon} {title}".rstrip(), callback_data="fwd_src_offer_add")])
    if as_channel:                # the same chat can become the price channel
        rows.append([B("📢 Post prices here", callback_data="fwd_src_offer_channel")])
    if can_post:                 # the message can still be posted the classic way
        rows.append([B("📤 Post it instead", callback_data="fwd_src_offer_post"),
                     B("✖️ Nothing", callback_data="fwd_src_offer_no")])
    else:
        rows.append([B("✖️ Not now", callback_data="fwd_src_offer_no")])
    return KB(rows)


def source_added_text(title, kind: str = "channel", turned_on: bool = False) -> str:
    """``✅ New messages in 📢 News are forwarded to …`` — one source, confirmed."""
    icon = FORWARD_SOURCE_ICONS.get(kind, "💬")
    where = html_escape(group_label() or str(state.get("group")))
    note = "\n↪️ Forwarding was OFF — it is ON now." if turned_on else ""
    return (f"✅ New messages in {icon} <b>{html_escape(str(title))}</b> are forwarded to "
            f"<b>{where}</b>.{note}\n\n"
            f"⚙️ <b>↪️ Forward from</b> lists every source and removes one again.")


def source_added_kb():
    """The buttons that follow a confirmed source: the list, and the way out."""
    return KB([[B("⚙️ ↪️ Forward from", callback_data="forward_sources")]])


async def offer_forward_source(u, c, chat, *, forwarded: bool = False) -> bool:
    """A chat the admin pointed at (a link, or a forwarded post): offer or explain it.

    Returns True when the message was answered here.  One chat can be used two
    ways and the offer says which: ➕ relay its new messages into the group and —
    for a channel named by a **link** — 📢 make it the channel the prices go to.
    A *forwarded* message that cannot become a source keeps its ordinary 📤
    meaning, so nothing an admin sends is ever swallowed by accident; forwarding
    a post is how they publish it, not how they pick a destination, which is why
    no 📢 is offered for one.
    """
    consume = not forwarded                  # a link was meant to name a chat
    message = u.message if getattr(u, "message", None) else message_of(u)
    chat_id, chat_type = getattr(chat, "id", None), getattr(chat, "type", "")
    title = html_escape(str(getattr(chat, "title", "") or chat_id))
    if chat_type not in FORWARD_SOURCE_TYPES:
        if consume:
            await message.reply_html(f"❌ <b>{title}</b> is a user chat, not a channel or a "
                                     "group — only those can be relayed.")
        return consume
    as_channel = consume and chat_type == "channel" and chat_id != state.get("channel")
    as_source = (state.get("group") is not None and chat_id != state.get("group")
                 and not source_selected(chat_id)
                 and len(forward_sources()) < MAX_FORWARD_SOURCES)
    if not as_source and not as_channel:
        if not consume:
            return False                     # already relayed → keep the ordinary 📤 meaning
        if state.get("group") is None:
            await message.reply_html("⚠️ Set the destination group first — 👥 <b>Set group</b> in "
                                     "the bot, or <code>/setgroup</code> inside that group.")
        elif chat_id == state["group"]:
            await message.reply_html(f"⚠️ <b>{title}</b> is the group messages are forwarded "
                                     "<b>into</b> — choose another channel or group.")
        elif source_selected(chat_id):
            await message.reply_html(f"ℹ️ Already forwarding from <b>{title}</b>.\n\n"
                                     + forward_sources_text(), reply_markup=forward_sources_kb())
        else:
            await message.reply_html(f"⚠️ The limit of {MAX_FORWARD_SOURCES} forward sources is "
                                     "reached — remove one in ⚙️ Settings → ↪️ Forward from.")
        return True
    missing = ""
    if not as_source:
        # only 📢 is on offer — say in one line what ➕ would need
        if state.get("group") is None:
            missing = ("\n⚠️ Set the destination group first — 👥 <b>Set group</b> in the bot, or "
                       "<code>/setgroup</code> inside that group — and ➕ is offered too.")
        elif source_selected(chat_id):
            missing = "\nℹ️ Already forwarding from this chat, so there is nothing to add."
        else:
            missing = (f"\n⚠️ The limit of {MAX_FORWARD_SOURCES} forward sources is reached — "
                       "remove one in ⚙️ Settings → ↪️ Forward from.")
    can_post = bool(forward_targets())
    access = await chat_access(getattr(c, "bot", None), chat_id)
    # 🗂 a chat named by a link or by a post joins the pick-list, rights included
    remember_known_chat(chat, member=access["member"], admin=access["admin"], save_now=False)
    remember_source_offer(u.effective_user.id if u.effective_user else 0, chat, message)
    await message.reply_html(await source_offer_text(getattr(c, "bot", None), chat, can_post,
                                                     as_source=as_source, as_channel=as_channel,
                                                     access=access, missing=missing),
                             reply_markup=source_offer_kb(chat, can_post=can_post,
                                                          as_source=as_source,
                                                          as_channel=as_channel))
    return True


def forwarded_source_chat(msg):
    """The channel/group a forwarded message came from — ``None`` for a user.

    ``forward_origin`` (Bot API 7+) names the ``sender_chat``/``chat`` even when
    the bot is not a member, which is the only way a **private** channel can be
    named at all; the older ``forward_from_chat`` field is read too.
    """
    origin = getattr(msg, "forward_origin", None)
    sender = (getattr(origin, "sender_chat", None) or getattr(origin, "chat", None)
              or getattr(msg, "forward_from_chat", None))
    if sender is None or getattr(sender, "type", "") not in FORWARD_SOURCE_TYPES:
        return None
    return sender


# The bot answers inside a source chat ("✅ forwarding from here"), and Telegram
# hands that answer back as an ordinary update — without a note of who sent it,
# because a channel post has no ``from_user``.  So the ids the bot posted itself
# are remembered for a moment and skipped by the relay.
def own_messages() -> dict:
    records = state.get("own_messages")
    return records if isinstance(records, dict) else {}

def remember_own_message(chat_id, message_id) -> None:
    """Note a message the bot posted into a ↪️ source chat."""
    try:
        key = f"{int(chat_id)}:{int(message_id)}"
    except (TypeError, ValueError):
        return
    records = own_messages()
    records[key] = int(time.time())
    for old in sorted(records, key=lambda k: records[k])[:-OWN_MESSAGE_LIMIT]:
        records.pop(old, None)
    state["own_messages"] = records
    save()

def is_own_message(chat_id, message_id) -> bool:
    try:
        return f"{int(chat_id)}:{int(message_id)}" in own_messages()
    except (TypeError, ValueError):
        return False

def forward_source_label(record: dict) -> str:
    """``"📢 Rates channel"`` — or the chat id when Telegram gave no title."""
    icon = FORWARD_SOURCE_ICONS.get(record.get("type"), "💬")
    title = record.get("title") or ""
    return f"{icon} {title or record.get('chat_id')}"

def forward_source_summary() -> str:
    """Short answer to "from where?" for a button label."""
    sources = forward_sources()
    if not sources:
        return "the channel" if state.get("channel") else "none"
    if len(sources) == 1:
        record = next(iter(sources.values()))
        title = record.get("title") or str(record.get("chat_id"))
        return title if len(title) <= 22 else title[:21] + "…"
    return f"{len(sources)} chats"

def relay_header(chat) -> str:
    """``📢 <b>News</b>`` — the source chat's name, written atop every relay.

    "Forward from channel to group with channel name": the name is part of the
    message the group receives, not only Telegram's own "Forwarded from" note.
    The live title from the update wins; the stored ones are the fallback.
    """
    record = forward_sources().get(str(getattr(chat, "id", ""))) or {}
    title = str(getattr(chat, "title", "") or "").strip()
    if not title:
        title = str(record.get("title") or "").strip()
    if not title and getattr(chat, "id", None) == state.get("channel"):
        title = str(state.get("channel_title") or "").strip()
    icon = FORWARD_SOURCE_ICONS.get(getattr(chat, "type", "") or record.get("type", ""), "💬")
    return f"{icon} <b>{html_escape(title or str(getattr(chat, 'id', '')))}</b>"

def cycle_forward_target() -> str:
    """📤 Auto-forward button: group → channel → both → off."""
    order = ("group", "channel", "both", "off")
    chosen = order[(order.index(forward_target()) + 1) % len(order)]
    state["settings"]["forward_target"] = chosen
    save()
    return chosen

def forward_targets() -> list[tuple[str, int]]:
    """Where a forwarded admin message goes (empty = forwarding is off)."""
    target = forward_target()
    wanted = {"group": ("group",), "channel": ("channel",), "both": DESTINATIONS}.get(target, ())
    return [(kind, chat_id) for kind, chat_id in post_targets() if kind in wanted]

def forward_label() -> str:
    return FORWARD_LABELS[forward_target()]

def remember_forward(token: str, messages: list[dict]) -> None:
    """Keep what a 📤 repost created so 🗑 Undo can delete it again."""
    history = state.setdefault("forwards", {})
    if not isinstance(history, dict):
        history = {}
    history[token] = {"messages": messages, "ts": int(time.time())}
    for old in sorted(history, key=lambda k: history[k].get("ts") or 0)[:-MAX_FORWARD_HISTORY]:
        history.pop(old, None)
    state["forwards"] = history


# ── anti-scam verification (captcha) settings ───────────────────────────────
def clean_captcha_message(value) -> str:
    """The custom challenge text: plain HTML Telegram can send, or \"\" = default."""
    text = str(value or "").strip()
    if not text or len(text) > MAX_CAPTCHA_LENGTH:
        return ""
    return text

def _clean_choice(value, choices, default):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number in choices else default

def clean_min_move(value) -> float:
    """📈 Only the offered steps are valid; anything else means "any change"."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return DEFAULT_SETTINGS["min_move"]
    for choice in MOVE_CHOICES:
        if abs(choice - number) < 1e-9:
            return choice
    return DEFAULT_SETTINGS["min_move"]

def captcha_message() -> str:
    return clean_captcha_message(get_settings().get("captcha_message")) or DEFAULT_CAPTCHA_MESSAGE

def captcha_attempts() -> int:
    return _clean_choice(get_settings().get("captcha_attempts"),
                         CAPTCHA_ATTEMPT_CHOICES, DEFAULT_SETTINGS["captcha_attempts"])

def captcha_timeout() -> int:
    """Minutes a new member gets to type the word."""
    return _clean_choice(get_settings().get("captcha_timeout"),
                         CAPTCHA_TIMEOUT_CHOICES, DEFAULT_SETTINGS["captcha_timeout"])

def captcha_action() -> str:
    action = get_settings().get("captcha_action")
    return action if action in CAPTCHA_ACTIONS else DEFAULT_SETTINGS["captcha_action"]

def captcha_enabled() -> bool:
    return get_settings().get("captcha_enabled", True) is not False

def new_captcha_word() -> str:
    """A random, easy-to-type word, e.g. ``"tiger4821"``."""
    return f"{secrets.choice(CAPTCHA_WORDS)}{secrets.randbelow(9000) + 1000}"

def captcha_key(chat_id, user_id) -> str:
    return f"{int(chat_id)}:{int(user_id)}"

def pending_captchas() -> dict:
    records = state.get("captcha")
    return records if isinstance(records, dict) else {}

def pending_captcha(chat_id, user_id) -> dict | None:
    record = pending_captchas().get(captcha_key(chat_id, user_id))
    return record if isinstance(record, dict) else None

def captcha_word_matches(answer: str, word: str) -> bool:
    """Case- and punctuation-insensitive: phones capitalise and add spaces."""
    def normalise(text):
        return "".join(ch for ch in str(text or "").lower() if ch.isalnum())
    return bool(word) and normalise(answer) == normalise(word)

def render_captcha(tpl: str, *, word: str, name: str, user_id, group: str,
                   minutes: int, left: int) -> str:
    """Fill the challenge template. Single pass — inserted text is not re-scanned."""
    mapping = {
        "WORD": word, "word": word.lower(),
        "NAME": html_escape(name), "name": name,
        "MENTION": f'<a href="tg://user?id={int(user_id)}">{html_escape(name)}</a>',
        "USER_ID": str(int(user_id)),
        "GROUP": html_escape(group or "the group"), "group": html_escape(group or "the group"),
        "MINUTES": str(minutes), "minutes": str(minutes),
        "ATTEMPTS": str(captcha_attempts()), "LEFT": str(max(left, 0)), "left": str(max(left, 0)),
    }
    keys = sorted(mapping, key=len, reverse=True)
    pattern = re.compile(r"\{(" + "|".join(re.escape(k) for k in keys) + r")\}")
    return apply_template(pattern.sub(lambda m: mapping[m.group(1)], tpl))


# ── 🚪 join check settings ──────────────────────────────────────────────────
def clean_join_text(value, limit: int) -> str:
    """Owner-written text for the join check, or ``""`` when it is unusable."""
    text = str(value or "").strip()
    return text if 0 < len(text) <= limit else ""


def _plain_text(text) -> str:
    """HTML without its tags — for showing a rendered preview inside <code>."""
    return re.sub(r"<[^>]{1,120}>", "", str(text or "")).replace("&amp;", "&")


def clean_join_question(value) -> str:
    return clean_join_text(value, JOIN_MAX_QUESTION)


def clean_join_answer(value) -> str:
    return clean_join_text(value, JOIN_MAX_ANSWER)


def clean_join_welcome(value) -> str:
    return clean_join_text(value, JOIN_MAX_WELCOME)


def join_check_enabled() -> bool:
    return get_settings().get("join_check_enabled", True) is not False


def join_check_kind_for(value) -> str:
    """A choice as stored — the pure form, for ``load()`` to use before ``state`` exists."""
    return value if value in JOIN_CHECK_KINDS else DEFAULT_SETTINGS["join_check_kind"]


def join_check_kind() -> str:
    return join_check_kind_for(get_settings().get("join_check_kind"))


def join_check_attempts() -> int:
    return _clean_choice(get_settings().get("join_check_attempts"),
                         JOIN_ATTEMPT_CHOICES, DEFAULT_SETTINGS["join_check_attempts"])


def join_check_timeout() -> int:
    """Minutes the question stays answerable."""
    return _clean_choice(get_settings().get("join_check_timeout"),
                         JOIN_TIMEOUT_CHOICES, DEFAULT_SETTINGS["join_check_timeout"])


def join_lock_minutes() -> int:
    """Minutes a member waits after running out of attempts."""
    return _clean_choice(get_settings().get("join_lock_minutes"),
                         JOIN_LOCK_CHOICES, DEFAULT_SETTINGS["join_lock_minutes"])


def join_custom_question() -> tuple[str, str]:
    """The owner's own question and answer — ``("", "")`` while it is unusable."""
    question = clean_join_question(get_settings().get("join_question"))
    answer = clean_join_answer(get_settings().get("join_answer"))
    return (question, answer) if question and answer else ("", "")


def join_question(kind: str | None = None) -> tuple[str, str]:
    """``(question_html, expected_answer)`` — a fresh question every time."""
    kind = kind if kind in JOIN_CHECK_KINDS else join_check_kind()
    if kind == "custom":
        question, answer = join_custom_question()
        if question and answer:
            return question, answer
        kind = "math"                 # chosen but never written: fall back to the sum
    if kind == "word":
        word = new_captcha_word()
        return f"🔤 <b>Type this word to continue</b>\n<code>{word}</code>", word
    first, second = secrets.randbelow(9) + 2, secrets.randbelow(9) + 2
    if secrets.randbelow(2):
        return f"➕ <b>{first} + {second} = ?</b>", str(first + second)
    high, low = max(first, second), min(first, second)
    return f"➖ <b>{high} − {low} = ?</b>", str(high - low)


def join_answer_matches(answer, expected) -> bool:
    """Numbers compare as numbers, words ignore case, spaces and punctuation."""
    given, want = str(answer or "").strip(), str(expected or "").strip()
    if not given or not want:
        return False
    if want.isdigit() and re.fullmatch(r"\d{1,6}\s*[.!]?", given):
        return int(given.rstrip(".! ")) == int(want)

    def normalise(text):
        return "".join(ch for ch in str(text or "").lower() if ch.isalnum())

    return normalise(given) == normalise(want)


# ── 🚪 join check state: pending questions + the members who answered ───────
def join_challenges() -> dict:
    records = state.get("join_check")
    return records if isinstance(records, dict) else {}


def join_challenge(user_id) -> dict | None:
    try:
        record = join_challenges().get(str(int(user_id)))
    except (TypeError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def join_verified() -> dict:
    records = state.get("join_verified")
    return records if isinstance(records, dict) else {}


def join_verified_count() -> int:
    return len(join_verified())


def join_is_verified(user_id) -> bool:
    try:
        return str(int(user_id)) in join_verified()
    except (TypeError, ValueError):
        return False


def verify_join_user(user_id, name="") -> bool:
    """Remember a member who answered; True only the first time."""
    try:
        user_id = int(user_id)
    except (TypeError, ValueError):
        return False
    if not user_id:
        return False
    records = dict(join_verified())
    known = str(user_id) in records
    records[str(user_id)] = {"name": str(name or "")[:80], "at": int(time.time())}
    if len(records) > JOIN_MAX_VERIFIED:          # the oldest records fall off
        order = sorted(records, key=lambda key: _clean_int((records.get(key) or {}).get("at")))
        for key in order[:len(records) - JOIN_MAX_VERIFIED]:
            records.pop(key, None)
    state["join_verified"] = records
    return not known


def forget_join_challenge(user_id) -> bool:
    try:
        key = str(int(user_id))
    except (TypeError, ValueError):
        return False
    records = dict(join_challenges())
    gone = records.pop(key, None) is not None
    if gone:
        state["join_check"] = records
    return gone


def forget_join_verified() -> int:
    """Every member answers again — the count that was forgotten."""
    count = join_verified_count()
    state["join_verified"] = {}
    return count


def normalize_join_challenges(value) -> dict:
    """Only answerable records survive a load: one without its answer would lock
    its member out for good."""
    records = value if isinstance(value, dict) else {}
    clean = {}
    for key, record in records.items():
        if not (isinstance(key, str) and key.isdigit() and isinstance(record, dict)):
            continue
        question = clean_join_question(record.get("question"))
        answer = clean_join_answer(record.get("answer"))
        if not question or not answer:
            continue
        kind = record.get("kind") if record.get("kind") in JOIN_CHECK_KINDS else "math"
        clean[key] = {"kind": kind, "question": question, "answer": answer,
                      "name": str(record.get("name") or "")[:80],
                      "tries": _clean_int(record.get("tries")),
                      "msg_id": _clean_optional_int(record.get("msg_id")),
                      "at": _clean_int(record.get("at")),
                      "expires": _clean_int(record.get("expires")),
                      "locked_until": _clean_int(record.get("locked_until"))}
    # a question nobody answered is noise a week later; and the count is capped
    now = int(time.time())
    fresh = {key: value for key, value in clean.items()
             if not value["at"] or now - value["at"] <= JOIN_CHALLENGE_TTL}
    newest = sorted(fresh.items(), key=lambda item: item[1]["at"])
    return dict(newest[-JOIN_MAX_PENDING:])


def normalize_join_verified(value) -> dict:
    records = value if isinstance(value, dict) else {}
    clean = {}
    for key, record in records.items():
        if not (isinstance(key, str) and key.isdigit() and key != "0"):
            continue
        entry = record if isinstance(record, dict) else {}
        clean[key] = {"name": str(entry.get("name") or "")[:80],
                      "at": _clean_int(entry.get("at"))}
    order = sorted(clean, key=lambda key: clean[key]["at"])
    return {key: clean[key] for key in order[-JOIN_MAX_VERIFIED:]}


def normalize_join_invites(value) -> dict:
    """Cached invite links: only a real t.me link for a real chat id."""
    records = value if isinstance(value, dict) else {}
    clean = {}
    for key, url in records.items():
        text = str(url or "").strip()
        if isinstance(key, str) and re.fullmatch(r"-?\d+", key) \
                and text.startswith(("https://t.me/", "http://t.me/")) and len(text) <= 200:
            clean[key] = text
    return clean


def join_target_link(kind: str) -> tuple[str, str] | None:
    """``(label, url)`` for a destination with a public link — no API call needed."""
    chat_id = chat_of(kind)
    if not isinstance(chat_id, int):
        return None
    record = known_chat(chat_id) or {}
    username = str(record.get("username") or "")
    if not username:
        return None
    title = chat_title_of(kind) or str(record.get("title") or kind.title())
    return join_link_label(kind, title), f"https://t.me/{username}"


def join_link_label(kind: str, title: str) -> str:
    label = f"{'📢' if kind == 'channel' else '👥'} Join {title}"
    return label if len(label) <= 64 else label[:63] + "…"


async def join_link_buttons(bot) -> list[list]:
    """The ➡️ buttons under the welcome: a public link, or a cached invite link."""
    rows = []
    for kind in ("channel", "group"):        # 📢 the public one first
        chat_id = chat_of(kind)
        if not isinstance(chat_id, int):
            continue
        found = join_target_link(kind)
        url = found[1] if found else ""
        if not url:
            invites = normalize_join_invites(state.get("join_invites"))
            url = invites.get(str(chat_id), "")
            if not url:
                create = getattr(bot, "create_chat_invite_link", None)
                if create is not None:      # private chats have no public link
                    try:
                        link = await create(chat_id, name="Join check")
                        url = str(getattr(link, "invite_link", "") or "")
                    except Exception as e:
                        log.debug("Could not create an invite link for %s: %s", chat_id, e)
                if url:
                    invites[str(chat_id)] = url
                    state["join_invites"] = invites
                    save()
        if not url:
            continue
        rows.append([B(join_link_label(kind, chat_title_of(kind) or f"chat {chat_id}"), url=url)])
    return rows


def render_join_question(record: dict, left: int) -> str:
    """Fill the join-question template. Single pass — inserted text is not re-scanned."""
    mapping = {
        "QUESTION": record.get("question") or "",
        "NAME": html_escape(record.get("name") or "there"),
        "MINUTES": str(join_check_timeout()),
        "ATTEMPTS": str(join_check_attempts()),
        "LEFT": str(max(left, 0)),
    }
    keys = sorted(mapping, key=len, reverse=True)
    pattern = re.compile(r"\{(" + "|".join(re.escape(k) for k in keys) + r")\}")
    return apply_template(pattern.sub(lambda m: mapping[m.group(1)], DEFAULT_JOIN_QUESTION))


def join_welcome_text(user=None) -> str:
    """The message a verified member gets — with the chats the prices go to."""
    tpl = clean_join_welcome(get_settings().get("join_welcome")) or DEFAULT_JOIN_WELCOME
    name = (getattr(user, "full_name", None) or getattr(user, "first_name", None) or "there")
    places = []
    for kind, icon in (("channel", "📢"), ("group", "👥")):
        if chat_of(kind):
            title = chat_title_of(kind) or str(chat_of(kind))
            places.append(f"{icon} <b>{html_escape(title)}</b>")
    where = ""
    if places:
        where = "The prices are posted in " + " and ".join(places) + ".\n\n"
    mapping = {"NAME": html_escape(name), "WHERE": where,
               "CHANNEL": html_escape(chat_title_of("channel") or "not set"),
               "GROUP": html_escape(chat_title_of("group") or "not set")}
    keys = sorted(mapping, key=len, reverse=True)
    pattern = re.compile(r"\{(" + "|".join(re.escape(k) for k in keys) + r")\}")
    return apply_template(pattern.sub(lambda m: mapping[m.group(1)], tpl))


def join_question_kb():
    """The two buttons under the question — a stranger may press these."""
    return KB([[B("🔄 New question", callback_data="gate_new")],
               [B("❓ What is this?", callback_data="gate_help")]])


def join_locked_text(record: dict) -> str:
    wait = int(record.get("locked_until") or 0) - int(time.time())
    minutes = max(1, (wait + 59) // 60)
    return ("⏳ <b>Too many wrong answers</b>\n\n"
            f"Try again in about <b>{minutes} minute(s)</b>.\n\n"
            "If that is a mistake, ask the bot's owner to reset the check.")


def join_cooldown_left(record: dict | None) -> int:
    """Seconds left on a cooldown — 0 when the member may answer now."""
    if not isinstance(record, dict):
        return 0
    return max(0, int(record.get("locked_until") or 0) - int(time.time()))


def custom_emoji_id(message) -> str:
    """The custom emoji id inside a message: text, caption, or emoji sticker.

    Telegram reports custom emoji as ``MessageEntity.custom_emoji_id`` (in a
    forwarded message or caption) and on premium emoji *stickers*.
    """
    for entities in (getattr(message, "entities", None),
                     getattr(message, "caption_entities", None)):
        for entity in entities or []:
            found = clean_icon_id(getattr(entity, "custom_emoji_id", ""))
            if found:
                return found
    sticker = getattr(message, "sticker", None)
    return clean_icon_id(getattr(sticker, "custom_emoji_id", "")) if sticker else ""


async def send_report(bot, chat_id, text, kb, rebuild=None):
    """Send a price post — as a banner with the report as its caption.

    The banner is a photo (``send_photo``) or a GIF (``send_animation``); the
    report becomes its caption either way.  A GIF is sent with its own
    dimensions (📐 Full HD, on by default), so Telegram plays it at full size
    instead of a downscaled preview.  Telegram caps a caption at
    :data:`CAPTION_LIMIT` characters, so a longer report is posted as a normal
    text message and the banner is skipped (logged, never silently mangled).
    A GIF the admin uploaded *as a file* carries a document id, which
    ``sendAnimation`` does not always play: then the file itself is sent with
    the same caption (``send_document``), so the banner survives at its full
    size instead of collapsing to text.  Any other banner Telegram refuses
    (deleted file, unreachable URL) falls back to the text post.

    ``rebuild`` is a callable that builds the keyboard again; it is used when
    Telegram rejects the button icons, so the post goes out with plain buttons
    instead of not going out at all.
    """
    banner, kind = post_banner(), banner_kind()
    if banner and len(text) > CAPTION_LIMIT:
        log.info("Report is %s characters — above the %s-character caption limit; "
                 "posting it without the banner", len(text), CAPTION_LIMIT)
        banner = ""

    async def deliver(keyboard):
        if banner:
            hd = banner_send_kwargs(kind)
            try:
                if kind == "animation":
                    return await bot.send_animation(chat_id, animation=banner, caption=text,
                                                    parse_mode="HTML", reply_markup=keyboard, **hd)
                return await bot.send_photo(chat_id, photo=banner, caption=text,
                                            parse_mode="HTML", reply_markup=keyboard)
            except Exception as e:
                if _looks_like_icon_refusal(e):
                    raise                                     # the buttons, not the banner
                reason = f"could not send the {kind} banner ({e})"
                if kind == "animation" and banner_raw():
                    # the GIF came in as a file, so its id is a document id and
                    # sendAnimation does not always play one: the file itself then
                    # carries the banner, at its own size, instead of a text post
                    log.info("Telegram would not play the GIF banner (%s) — trying the file "
                             "itself", e)
                    try:
                        return await bot.send_document(chat_id, document=banner, caption=text,
                                                       parse_mode="HTML", reply_markup=keyboard)
                    except Exception as file_error:
                        reason = f"neither the GIF nor the file behind it went out ({file_error})"
                log.warning("%s — falling back to a text post", reason)
        return await bot.send_message(chat_id, text, parse_mode="HTML",
                                      disable_web_page_preview=True, reply_markup=keyboard)

    try:
        return await deliver(kb)
    except Exception as e:
        if not (rebuild and icons_available() and _looks_like_icon_refusal(e)):
            raise
        disable_button_icons(e)
        return await deliver(rebuild())


# ── 🧹 group cleanup: state helpers ─────────────────────────────────────────
# Pure functions, because ``load()`` sanitises whatever the store returned
# before anything else reads it.
def _clean_int(value, default: int = 0) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number >= 0 else default


def normalize_cleanup_stats(value) -> dict:
    """The 🧹 counter block: ``{removed, reason, name, at}``."""
    stats = value if isinstance(value, dict) else {}
    return {"removed": _clean_int(stats.get("removed")),
            "reason": str(stats.get("reason") or "")[:80],
            "name": str(stats.get("name") or "")[:80],
            "at": _clean_int(stats.get("at"))}


def normalize_cleanup_notices(value) -> dict:
    """``"chat:message" → the second that group warning may go away``.

    An entry that lost its number is dropped: a warning nobody can date would
    otherwise stay in the group forever.
    """
    notices = value if isinstance(value, dict) else {}
    clean = {}
    for key, expires in notices.items():
        if not (isinstance(key, str) and re.fullmatch(r"-?\d+:\d+", key)):
            continue
        try:
            clean[key] = int(expires)
        except (TypeError, ValueError):
            continue
    # oldest first, and never more than the limit: a notice is disposable
    return dict(sorted(clean.items(), key=lambda item: item[1])[:CLEANUP_NOTICE_LIMIT])


def cleanup_stats() -> dict:
    stats = state.get("cleanup")
    if not isinstance(stats, dict):
        stats = state["cleanup"] = normalize_cleanup_stats(None)
    return stats


def cleanup_notices() -> dict:
    notices = state.get("cleanup_notices")
    if not isinstance(notices, dict):
        notices = state["cleanup_notices"] = {}
    return notices


def empty_state():
    return {"group": None, "group_title": "", "channel": None, "channel_title": "",
            "auto": False, "merchants": {}, "last": {}, "channel_last": {}, "edits": {},
            "settings": deepcopy(DEFAULT_SETTINGS), "link_target_version": LINK_TARGET_VERSION,
            # 📈 what the audience last saw, per merchant — the reference the
            # ▲/▼ badge and the "only post on a move of ≥ x%" rule compare to
            "last_prices": {},
            "last_msg_id": None, "last_msg_time": None,
            "channel_last_msg_id": None, "channel_last_msg_time": None,
            # anti-scam: {chat_id:user_id → {word, tries, msg_id, expires, …}}
            "captcha": {},
            # 🚪 join check: {user_id → {question, answer, tries, msg_id, …}} and
            # the members who already answered, plus the invite links cached for them
            "join_check": {},
            "join_verified": {},
            "join_invites": {},
            # 🧹 group cleanup: what it removed, and the warnings still on screen
            "cleanup": {"removed": 0, "reason": "", "name": "", "at": 0},
            "cleanup_notices": {},
            # 📤 Undo for messages the admin had reposted to the group/channel
            "forwards": {},
            # ↪️ chats selected as relay sources {chat_id: {chat_id, title, type}}
            "forward_sources": {},
            # 🗂 chats the bot has been added to / was pointed at — the pick-list
            "known_chats": {},
            # ➕ chats an admin pointed at by link/forward, waiting for their tap
            "source_offers": {},
            # ↪️ messages the bot itself posted into a source chat ("chat:msg" → ts)
            "own_messages": {},
            # 💾 first /start asked which database type to add (asked once)
            "db_setup_offered": False}


def load():
    try:
        data = STORE.load()
    except Exception as e:                                   # pragma: no cover - defensive
        log.warning("state backend unavailable: %s — resetting", e)
        data = None
    if not isinstance(data, dict):
        data = empty_state()
    # migration: ensure keys exist
    if "settings" not in data or not isinstance(data["settings"], dict):
        data["settings"] = deepcopy(DEFAULT_SETTINGS)
    # Older installs persisted "ad" even when the owner never chose a target.
    # Apply the profile default on upgrade, but preserve any later opt-in to ad
    # links. Custom URLs, labels, merchants and other settings are left intact.
    if data.get("link_target_version") != LINK_TARGET_VERSION:
        data["settings"]["btn_link_mode"] = DEFAULT_SETTINGS["btn_link_mode"]
        data["link_target_version"] = LINK_TARGET_VERSION
    for k, v in DEFAULT_SETTINGS.items():
        if k not in data["settings"]:
            data["settings"][k] = deepcopy(v)
    # 📈 price movement: one boolean and one choice, anything else back to default
    if not isinstance(data["settings"].get("show_change"), bool):
        data["settings"]["show_change"] = DEFAULT_SETTINGS["show_change"]
    data["settings"]["min_move"] = clean_min_move(data["settings"].get("min_move"))
    # the prices of the last post the audience saw (badge + minimum-move rule)
    if not isinstance(data.get("last_prices"), dict):
        data["last_prices"] = {}
    # sanitise the settings that are read as structured values
    data["settings"]["extra_buttons"] = normalize_extra_buttons(data["settings"].get("extra_buttons"))
    for key in ("btn_buy_enabled", "btn_sell_enabled"):
        if not isinstance(data["settings"].get(key), bool):
            data["settings"][key] = DEFAULT_SETTINGS[key]
    if not isinstance(data["settings"].get("ad_link_templates"), dict):
        data["settings"]["ad_link_templates"] = {}
    # icons and the post banner are read while building every keyboard
    data["settings"]["button_icons"] = normalize_button_icons(data["settings"].get("button_icons"))
    data["settings"]["post_photo"] = clean_banner(data["settings"].get("post_photo"))
    # a banner saved before GIF support existed is always a photo
    data["settings"]["post_photo_kind"] = clean_banner_kind(data["settings"].get("post_photo_kind"))
    # the size the banner was uploaded at, and whether it should be kept (📐 HD)
    size = clean_banner_size(data["settings"].get("post_photo_size"))
    data["settings"]["post_photo_size"] = size if data["settings"]["post_photo"] else {}
    if not isinstance(data["settings"].get("post_photo_hd"), bool):
        data["settings"]["post_photo_hd"] = DEFAULT_SETTINGS["post_photo_hd"]
    # a document id only ever belongs to a GIF that arrived as a file
    data["settings"]["post_photo_raw"] = clean_banner_raw(
        data["settings"].get("post_photo_raw"), data["settings"]["post_photo"],
        data["settings"]["post_photo_kind"])
    if data["settings"].get("btn_link_mode") not in ("ad", "profile"):
        data["settings"]["btn_link_mode"] = DEFAULT_SETTINGS["btn_link_mode"]
    # ── destinations, auto-forward and the anti-scam check ──
    if data["settings"].get("forward_target") not in FORWARD_TARGETS:
        data["settings"]["forward_target"] = DEFAULT_SETTINGS["forward_target"]
    if not isinstance(data["settings"].get("channel_to_group"), bool):
        data["settings"]["channel_to_group"] = DEFAULT_SETTINGS["channel_to_group"]
    if not isinstance(data["settings"].get("group_to_channel"), bool):
        data["settings"]["group_to_channel"] = DEFAULT_SETTINGS["group_to_channel"]
    data["settings"]["captcha_message"] = clean_captcha_message(data["settings"].get("captcha_message"))
    data["settings"]["captcha_attempts"] = _clean_choice(
        data["settings"].get("captcha_attempts"),
        CAPTCHA_ATTEMPT_CHOICES, DEFAULT_SETTINGS["captcha_attempts"])
    data["settings"]["captcha_timeout"] = _clean_choice(
        data["settings"].get("captcha_timeout"),
        CAPTCHA_TIMEOUT_CHOICES, DEFAULT_SETTINGS["captcha_timeout"])
    if data["settings"].get("captcha_action") not in CAPTCHA_ACTIONS:
        data["settings"]["captcha_action"] = DEFAULT_SETTINGS["captcha_action"]
    if not isinstance(data["settings"].get("captcha_enabled"), bool):
        data["settings"]["captcha_enabled"] = DEFAULT_SETTINGS["captcha_enabled"]
    # ── 🚪 join check: one switch, two choices, the owner's own words ──
    data["settings"]["join_check_kind"] = join_check_kind_for(data["settings"].get("join_check_kind"))
    data["settings"]["join_check_attempts"] = _clean_choice(
        data["settings"].get("join_check_attempts"),
        JOIN_ATTEMPT_CHOICES, DEFAULT_SETTINGS["join_check_attempts"])
    data["settings"]["join_check_timeout"] = _clean_choice(
        data["settings"].get("join_check_timeout"),
        JOIN_TIMEOUT_CHOICES, DEFAULT_SETTINGS["join_check_timeout"])
    data["settings"]["join_lock_minutes"] = _clean_choice(
        data["settings"].get("join_lock_minutes"),
        JOIN_LOCK_CHOICES, DEFAULT_SETTINGS["join_lock_minutes"])
    data["settings"]["join_question"] = clean_join_question(data["settings"].get("join_question"))
    data["settings"]["join_answer"] = clean_join_answer(data["settings"].get("join_answer"))
    data["settings"]["join_welcome"] = clean_join_welcome(data["settings"].get("join_welcome"))
    if not isinstance(data["settings"].get("join_check_enabled"), bool):
        data["settings"]["join_check_enabled"] = DEFAULT_SETTINGS["join_check_enabled"]
    # ── 🧹 group cleanup: booleans and one choice, anything else back to default ──
    if not isinstance(data["settings"].get(CLEANUP_MASTER_KEY), bool):
        data["settings"][CLEANUP_MASTER_KEY] = DEFAULT_SETTINGS[CLEANUP_MASTER_KEY]
    for key in CLEANUP_RULE_KEYS:
        if not isinstance(data["settings"].get(key), bool):
            data["settings"][key] = DEFAULT_SETTINGS[key]
    if data["settings"].get("cleanup_notify") not in CLEANUP_NOTIFY:
        data["settings"]["cleanup_notify"] = DEFAULT_SETTINGS["cleanup_notify"]
    if "last" not in data:
        data["last"] = {}
    if "channel_last" not in data or not isinstance(data.get("channel_last"), dict):
        data["channel_last"] = {}
    if "merchants" not in data:
        data["merchants"] = {}
    if "auto" not in data:
        data["auto"] = False
    if "group" not in data:
        data["group"] = None
    if "group_title" not in data:
        data["group_title"] = ""
    if "channel" not in data:
        data["channel"] = None
    if "channel_title" not in data:
        data["channel_title"] = ""
    if "last_msg_id" not in data:
        data["last_msg_id"] = None
    if "last_msg_time" not in data:
        data["last_msg_time"] = None
    if "channel_last_msg_id" not in data:
        data["channel_last_msg_id"] = None
    if "channel_last_msg_time" not in data:
        data["channel_last_msg_time"] = None
    if not isinstance(data.get("edits"), dict):
        data["edits"] = {}
    # Drop anything malformed: a stale record would lock a member out forever.
    clean = {}
    for key, record in (data.get("captcha") or {}).items() if isinstance(data.get("captcha"), dict) else ():
        if (isinstance(record, dict) and isinstance(key, str)
                and re.fullmatch(r"-?\d+:\d+", key) and record.get("word")):
            clean[key] = record
    data["captcha"] = clean
    # 🚪 join check: a question without its answer would lock a member out forever
    data["join_check"] = normalize_join_challenges(data.get("join_check"))
    data["join_verified"] = normalize_join_verified(data.get("join_verified"))
    data["join_invites"] = normalize_join_invites(data.get("join_invites"))
    # 🧹 group cleanup: a small counter block + the warnings still on screen
    data["cleanup"] = normalize_cleanup_stats(data.get("cleanup"))
    data["cleanup_notices"] = normalize_cleanup_notices(data.get("cleanup_notices"))
    if not isinstance(data.get("forwards"), dict):
        data["forwards"] = {}
    # ↪️ relay sources: keep the valid records, drop anything malformed
    data["forward_sources"] = normalize_forward_sources(data.get("forward_sources"))
    # 🗂 the chats the picker offers: same rule, and the oldest ones fall off
    data["known_chats"] = normalize_known_chats(data.get("known_chats"))
    # ➕ offers waiting for a tap — expired ones are dropped on every load
    data["source_offers"] = normalize_source_offers(data.get("source_offers"))
    own = data.get("own_messages")
    data["own_messages"] = {k: v for k, v in own.items()
                            if isinstance(k, str) and re.fullmatch(r"-?\d+:\d+", k)} \
        if isinstance(own, dict) else {}
    return data

def save():
    state["updated_at"] = int(time.time())
    STORE.save(state)


def refresh_state():
    """Re-read the shared state from the store (serverless: instances run in parallel)."""
    fresh = load()
    state.clear()
    state.update(fresh)
    return state

# ── in-flight edits: "tap Edit, then send the text" is two updates ──
# Serverless hosts (Vercel) may deliver those two updates to different processes,
# so the flag lives in the shared state instead of PTB's in-memory user_data.
def edits_of(u: Update) -> dict:
    user = u.effective_user
    return state.setdefault("edits", {}).setdefault(str(user.id if user else "0"), {})

def edit_get(u: Update, key: str, default=None):
    return edits_of(u).get(key, default)

def edit_set(u: Update, key: str, value):
    edits = edits_of(u)
    if key == "awaiting_custom":
        edits.pop("extra_button_label", None)  # discard an abandoned add-button draft
    edits[key] = value
    save()

def edit_pop(u: Update, key: str):
    edits = edits_of(u)
    edits.pop(key, None)
    if key == "awaiting_custom":
        edits.pop("extra_button_label", None)
    save()


state = load()


def db_is_persistent() -> bool:
    """Whether the group, merchants and prices live in a shared database."""
    return database_connected(STORE)


# A database is *configured* the moment a URL + token exist, which is not the
# same as it answering.  ``RedisStore.load()`` reports a dead store exactly like
# an empty one, so the bot used to show "connected ✅" while it had already
# forgotten everything.  The answer is cached: the panel calls it several times.
_DB_PROBE_TTL = 60.0
_db_probe: dict = {"at": 0.0, "ok": True, "detail": ""}


def db_health(force: bool = False) -> tuple[bool, str]:
    """``(answers, detail)`` for the store in use — never raises."""
    now = time.monotonic()
    if not force and now - _db_probe["at"] < _DB_PROBE_TTL:
        return bool(_db_probe["ok"]), str(_db_probe["detail"])
    ok, detail = probe_store(STORE)
    _db_probe.update(at=now, ok=ok, detail=detail)
    return bool(ok), str(detail)


def _store_config_signature() -> tuple:
    """Settings that decide which state store ``build_store`` will select."""
    return (storage.state_backend(), storage.redis_config(), storage.custom_database_uri(),
            os.getenv("P2P_STATE_KEY", ""), os.getenv("P2P_STATE_FILE", ""),
            os.getenv("P2P_DATA_DIR", ""))


_STORE_CONFIG_SIGNATURE = _store_config_signature()


def sync_store_from_config() -> bool:
    """Adopt a database selected by another serverless instance, without copying stale state."""
    global STORE, _STORE_CONFIG_SIGNATURE
    signature = _store_config_signature()
    if signature == _STORE_CONFIG_SIGNATURE:
        return False
    STORE = build_store(BASE_DIR)
    _STORE_CONFIG_SIGNATURE = signature
    refresh_state()              # the instance that changed DB already migrated current state
    _db_probe["at"] = 0.0
    log.info("State store refreshed from shared configuration: %s", STORE.describe())
    return True


def rebuild_store() -> str:
    """Re-select the state backend, carrying the in-memory state over.

    Credentials can appear after the process started — Telegram stores a custom
    pair in the shared runtime configuration, while the terminal wizard can
    update the deployment environment. Whatever this process already knows is
    written into the newly selected store
    first, so switching databases never loses the group or the merchants.  Like
    every write in ``storage.py`` this is best-effort and never raises.
    """
    global STORE, _STORE_CONFIG_SIGNATURE
    previous = STORE
    STORE = build_store(BASE_DIR)
    _STORE_CONFIG_SIGNATURE = _store_config_signature()
    if previous.describe() != STORE.describe():
        STORE.save(dict(state))
        log.info("State store switched from %s to %s", previous.describe(), STORE.describe())
    return STORE.describe()


merchants = lambda: [Merchant(**m) for m in state["merchants"].values()]
is_admin = lambda u: u.effective_user and u.effective_user.id in ADMINS
fmt = lambda p: f"{p:.4f}".rstrip("0").rstrip(".") if p is not None else "—"

def short_age(seconds: int) -> str:
    """``3700`` → ``"1h 1m"`` — a compact age for the panel's cron line.

    ``serverless.py`` carries the same helper for the status page: it is
    imported in webhook/cron requests only, where importing bot.py eagerly would
    defeat the setup preflight.
    """
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    return f"{minutes}m"

def fmt_amount(a):
    if a is None:
        return None
    try:
        if a >= 1000:
            s = f"{a:,.2f}"
        elif a >= 1:
            s = f"{a:.4f}".rstrip("0").rstrip(".")
        else:
            s = f"{a:.6f}".rstrip("0").rstrip(".")
        return s
    except:
        return str(a)

# ── 📈 price movement: the badge and the "big enough" rule ──────────────────
def min_move() -> float:
    """The configured minimum move, as one of ``MOVE_CHOICES``."""
    return clean_min_move(get_settings().get("min_move", 0.0))


def min_move_label() -> str:
    return MOVE_TITLES.get(min_move(), MOVE_TITLES[0.0])


def show_change() -> bool:
    """Whether the stock post carries the ▲/▼ badge (a custom body asks itself)."""
    return bool(get_settings().get("show_change", True))


def move_pct(new, old):
    """Percent move from ``old`` to ``new``, or ``None`` when it cannot be told.

    A missing side — the merchant had no price last time, or this is the very
    first post — has no percentage, so callers treat it as a real change.
    """
    try:
        new, old = float(new), float(old)
    except (TypeError, ValueError):
        return None
    if new <= 0 or old <= 0:
        return None
    return (new - old) / old * 100.0


def format_move(pct, *, arrow: bool = True) -> str:
    """``0.42`` → ``"📈 +0.42%"``, ``0.0`` → ``"➖ 0.00%"``, ``None`` → ``""``."""
    if pct is None:
        return ""
    if abs(pct) < MOVE_FLAT:
        badge = "➖ 0.00%"
    else:
        badge = f"{'📈' if pct > 0 else '📉'} {pct:+.2f}%"
    return badge if arrow else badge.split(" ", 1)[1]


def last_price(key: str, side: str):
    """A price from the last post the audience saw, or ``None``."""
    entry = (state.get("last_prices") or {}).get(key)
    return entry.get(side) if isinstance(entry, dict) else None


def change_badge(key: str, side: str, value) -> str:
    """``"  📈 +0.42%"`` for one price, or ``""`` when there is nothing to compare."""
    if not show_change():
        return ""
    pct = move_pct(value, last_price(key, side))
    return f"  {format_move(pct)}" if pct is not None else ""


def remember_posted_prices(prices: dict) -> None:
    """Record what this post showed — the reference for the next badge and gate."""
    state["last_prices"] = {key: {"sell": r.get("sell"), "buy": r.get("buy")}
                            for key, r in (prices or {}).items()
                            if isinstance(r, dict)}


def _snap_structure(snap: dict) -> dict:
    """A snapshot without its price numbers: wording, buttons, banner."""
    return {k: v for k, v in (snap or {}).items() if k.startswith("_")}


def _snap_merchants(snap: dict) -> set:
    return {k for k in (snap or {}) if not k.startswith("_")}


def big_enough_move(snap: dict, shown: dict) -> bool:
    """Whether ``snap`` differs from ``shown`` by enough to be posted.

    ``shown`` is the snapshot that went to *that* destination last. Any wording,
    button, banner or merchant change always counts; when only prices differ,
    the biggest relative move has to reach the configured minimum.
    """
    if _snap_structure(snap) != _snap_structure(shown):
        return True
    if _snap_merchants(snap) != _snap_merchants(shown):
        return True
    threshold = min_move()
    for key in _snap_merchants(snap):
        before_row = shown.get(key) or []
        after_row = snap.get(key) or []
        for index in (0, 1):                       # 0 = sell, 1 = buy
            before = before_row[index] if len(before_row) > index else None
            after = after_row[index] if len(after_row) > index else None
            if before is None or after is None:
                if before != after:
                    return True                    # a price appeared or vanished
                continue
            pct = move_pct(after, before)
            if pct is None or abs(pct) >= threshold:
                return True
    return False


def get_settings():
    return state.get("settings", DEFAULT_SETTINGS)


def builtin_button_enabled(side: str) -> bool:
    return get_settings().get(f"btn_{side}_enabled", True) is not False


def extra_buttons() -> list[dict]:
    return normalize_extra_buttons(get_settings().get("extra_buttons"))


def extra_button(ident: str) -> dict | None:
    return next((button for button in extra_buttons() if button["id"] == ident), None)

# ── exact-ad links ──────────────────────────────────────────────────────────
def ad_templates() -> dict:
    """Default deep-link templates merged with per-exchange overrides
    (settings ▸ 🔗 Ad links, or the AD_LINK_TEMPLATES env var as JSON)."""
    raw = get_settings().get("ad_link_templates")
    overrides = dict(raw) if isinstance(raw, dict) else {}
    env_json = os.getenv("AD_LINK_TEMPLATES")
    if env_json:
        try:
            extra = json.loads(env_json)
            if isinstance(extra, dict):
                overrides.update(extra)
        except Exception as e:
            log.warning("AD_LINK_TEMPLATES is not valid JSON: %s", e)
    return resolve_templates(overrides)

def link_mode() -> str:
    """Use merchant profiles by default; ad-link templates remain opt-in."""
    mode = get_settings().get("btn_link_mode")
    return mode if mode in ("ad", "profile") else DEFAULT_SETTINGS["btn_link_mode"]

def side_links(side: str, m: Merchant, r: dict | None = None) -> dict:
    """Every URL we know for one side of one merchant.

    ``ad``      exact advertisement the price came from (empty when unknown)
    ``profile`` public merchant profile (canonical URL for OKX)
    ``market``  exchange market page for this pair/side
    ``best``    selected target first (default: profile → ad → market)
    """
    r = r or {}
    asset, fiat = (m.asset or ASSET), (m.fiat or FIAT)
    ad_id = r.get(f"{side}_ad_id")
    exact = ad_link(m.exchange, ad_id, asset, fiat, side,
                    templates=ad_templates(), nick=m.nickname or m.merchant_id,
                    profile_url=m.profile_url or "") if ad_id else None
    profile = m.profile_url or ""
    mkt = market_link(m.exchange, asset, fiat, side) or ""
    if link_mode() == "ad":
        best = exact or profile or mkt
    else:
        best = profile or exact or mkt
    return {"ad": exact or "", "profile": profile, "market": mkt, "best": best,
            "ad_id": str(ad_id or "")}

def link_values(side: str, m: Merchant, r: dict | None = None) -> dict:
    """Placeholders available in button-URL / body templates."""
    r = r or {}
    links = side_links(side, m, r)
    price = r.get(side)
    values = {
        "URL": links["profile"], "PROFILE_URL": links["profile"],
        "AD_URL": links["ad"], "LINK_URL": links["best"],
        "AD_ID": links["ad_id"], "PRICE": fmt(price),
        "AMOUNT": fmt_amount(r.get(f"{side}_amount")) or "",
        "NICK": m.nickname or m.merchant_id or "",
        "EXCHANGE": m.exchange, "EXCHANGE_TITLE": m.exchange.title(),
        "ICON": ICON.get(m.exchange, "💱"),
        "ASSET": (m.asset or ASSET).upper(), "ASSET_LOWER": (m.asset or ASSET).lower(),
        "FIAT": (m.fiat or FIAT).upper(), "FIAT_LOWER": (m.fiat or FIAT).lower(),
        "PAIR": f"{(m.asset or ASSET)}/{(m.fiat or FIAT)}",
        "SIDE": side.upper(), "side": side,
        "TAKER_SIDE": taker_side(side).upper(),
    }
    values["LINK"] = f'<a href="{links["best"]}">{fmt(price)}</a>' if links["best"] else fmt(price)
    return values

# ── panel ──
BOT_USERNAME = None  # filled in post_init

def set_group_button():
    label = "👥 Change group" if state["group"] else "👥 Set group"
    if BOT_USERNAME:
        return B(label, url=f"https://t.me/{BOT_USERNAME}?startgroup=setgroup")
    return B(label, callback_data="setgroup_help")

def set_channel_button():
    """📢 Set channel — the picker of every channel the bot knows.

    Telegram's ``startchannel`` deep link (📲 inside that menu) still adds the bot
    to a channel with the rights it needs, but a channel the bot is *already* in
    is picked with one tap, and a public or private one can be named by its link.
    """
    label = "📢 Change channel" if state["channel"] else "📢 Set channel"
    return B(label, callback_data="channel_menu")


def channel_invite_url(action: str, rights: str = "post_messages"):
    """``t.me/<bot>?startchannel=<action>&admin=<rights>`` — None before getMe."""
    if not BOT_USERNAME:
        return None
    return f"https://t.me/{BOT_USERNAME}?startchannel={action}&admin={rights}"


def add_channel_deep_link_button():
    """📲 The link that adds the bot to a channel *and* registers it."""
    url = channel_invite_url("setchannel", "post_messages+edit_messages+delete_messages")
    if url:
        return B("📲 Add the bot to a channel", url=url)
    return B("📲 Add the bot to a channel", callback_data="setchannel_help")


def add_channel_hint() -> str:
    """How the bot gets into a channel it is not a member of yet."""
    url = channel_invite_url("setchannel", "post_messages+edit_messages+delete_messages")
    how = (f'tap <a href="{url}">📲 Add the bot to a channel</a> and Telegram does both at once'
           if url else "send <code>/setchannel</code> inside the channel")
    return ("Add the bot to that channel as an <b>admin</b> with <i>Post messages</i> "
            "(and <i>Delete messages</i> for the ⏰ auto-delete), then send the link again — or "
            f"{how}.")


def channel_menu_text() -> str:
    """📢 Set channel: the channels the bot has joined, and the ways to add one."""
    records = known_chat_records(kinds=("channel",))
    if records:
        lines = "\n".join(
            f"{index}. {html_escape(known_chat_label(record))}"
            f"{' — <b>posting here ✅</b>' if record['chat_id'] == state.get('channel') else ''}\n"
            f"   <code>{html_escape(known_chat_link(record))}</code>"
            for index, record in enumerate(records, 1))
    else:
        lines = ("<i>No channel yet — every channel the bot is added to is listed here, public "
                 "and private alike. Use 🔗 Add by link or 📲 below for the first one.</i>")
    return (
        f"📢 <b>Price channel</b>\n\n"
        f"Posting into: <code>{html_escape(channel_label() or 'not set')}</code>\n"
        f"Every price report goes to the group <b>and</b> to this channel; each keeps its own "
        f"last message and ⏰ auto-delete.\n\n"
        f"<b>Channels the bot has joined</b> — tap one:\n{lines}\n\n"
        f"• 🔗 <b>Add by link</b> — send the channel's link here: <code>t.me/name</code>, "
        f"<code>@name</code>, an invite (<code>t.me/+hash</code>), a <b>private</b> channel's "
        f"<code>t.me/c/1234/5</code> link (<i>Copy link</i> on any post) or its <code>-100…</code> "
        f"id. <code>/setchannel t.me/name</code> does the same.\n"
        f"• 📲 <b>Add the bot to a channel</b> — Telegram adds it with the rights it needs and it "
        f"registers itself; that is the way for a channel it is not in yet.\n"
        f"• In a channel the bot must be an <b>admin</b> with <i>Post messages</i> — "
        f"<i>Delete messages</i> too for the ⏰ auto-delete."
    )


def channel_menu_kb():
    """One row per channel the bot knows, then the two ways to add another."""
    rows = [[B(known_chat_label(record, mark="✅ " if record["chat_id"] == state.get("channel")
                                  else ""),
               callback_data=f"pick_channel:{record['chat_id']}")]
            for record in known_chat_records(kinds=("channel",))]
    rows.append([B("🔗 Add by link", callback_data="channel_link_ask")])
    rows.append([add_channel_deep_link_button()])
    if state.get("channel"):
        rows.append([B("🗑 Unset the channel", callback_data="channel_unset")])
    rows.append([B("⬅️ Back", callback_data="panel")])
    return KB(rows)


async def apply_price_channel(bot, chat, *, access: dict | None = None,
                              notify: bool = True) -> tuple[bool, str]:
    """Make ``chat`` the channel the price post goes to — from the private chat.

    ``(done, html)``: the admin always gets an answer, and a channel the bot was
    never added to is refused instead of silently collecting posts it cannot
    write.  Telegram lets a bot look a **public** channel up by its link without
    being a member, so membership is checked here rather than by the lookup.
    """
    kind, icon, noun = source_kind(chat)
    title = html_escape(str(getattr(chat, "title", "") or getattr(chat, "id", "")))
    if kind != "channel":
        return False, (f"❌ <b>{title}</b> is a {noun}, not a channel — the price channel has to "
                       "be a channel (a group is registered with 👥 <b>Set group</b>). It can "
                       "still be a ↪️ forward source.")
    if access is None:
        access = await chat_access(bot, getattr(chat, "id", None))
    if not access.get("member"):
        return False, (f"⚠️ The bot is not in <b>{title}</b>, so Telegram will not let it post "
                       f"there.\n\n{add_channel_hint()}")
    if state.get("channel") == getattr(chat, "id", None):
        return False, f"ℹ️ <b>{title}</b> already is the channel the prices go to."
    # 🗂 the pick-list learns the rights along with the chat; _set_channel saves both
    remember_known_chat(chat, member=True, admin=access.get("admin"), save_now=False)
    _set_channel(chat)
    where = html_escape(group_label() or "")
    lines = [f"✅ {icon} <b>{title}</b> is the channel the price post goes to."]
    lines.append(f"Every report now goes to <b>{where}</b> and to this channel — each keeps its "
                 "own last message and ⏰ auto-delete." if where else
                 "No group is set yet, so the channel is the only destination — 👥 <b>Set "
                 "group</b> adds one.")
    if not can_write_in(access, "channel"):
        lines.append("⚠️ The bot may not <b>post</b> there yet: make it an <b>admin</b> with "
                     "<i>Post messages</i> (and <i>Delete messages</i> for the ⏰ auto-delete).")
    lines.append("📊 Tap <b>Post prices now</b> to send the first report there.")
    if notify:
        await notify_admins(bot, f"✅ Channel set to <b>{title}</b>")
    return True, "\n".join(lines)


async def set_channel_by_reference(u, c, text: str) -> None:
    """🔗 Add by link: look the chat a link (or an id) names up and register it."""
    message = u.effective_message or u.message
    target = parse_chat_reference(text)
    if not target:
        return await message.reply_html(
            "❌ That is not a channel link. Send <code>t.me/name</code>, <code>@name</code>, an "
            "invite (<code>t.me/+hash</code>), a private channel's <code>t.me/c/1234/5</code> "
            "link or its <code>-100…</code> id — <code>/cancel</code> stops.",
            reply_markup=channel_menu_kb())
    chat, error = await resolve_source_chat(getattr(c, "bot", None), target)
    if error:
        # the question stays open — another link (or /cancel) is the next answer
        return await message.reply_html(
            f"❌ {error}\n\n<i>Send another link, or /cancel.</i>", reply_markup=channel_menu_kb())
    edit_pop(u, "awaiting_custom")             # the answer arrived: the question is over
    done, answer = await apply_price_channel(getattr(c, "bot", None), chat)
    return await message.reply_html(answer, reply_markup=channel_menu_kb())


def source_picker_text() -> str:
    """🗂 The chats the bot has joined, offered as ↪️ forward sources."""
    records = known_chat_records()
    if records:
        lines = "\n".join(
            f"{index}. {html_escape(known_chat_label(record))}"
            f"{' — <b>relayed ✅</b>' if source_selected(record['chat_id']) else ''}\n"
            f"   <code>{html_escape(known_chat_link(record))}</code>"
            for index, record in enumerate(records, 1))
    else:
        lines = ("<i>No chat yet — every channel or group the bot is added to is listed here, "
                 "public and private alike.</i>")
    where = html_escape(group_label() or "not set")
    return (
        f"🗂 <b>Chats the bot has joined</b>\n\n"
        f"Into the group: <code>{where}</code>\n\n"
        f"{lines}\n\n"
        f"• Tap one to forward its new messages into the group — every chat the bot was added "
        f"to is listed, <b>public and private</b> alike (tap it in ↪️ Forward from to stop "
        f"again).\n"
        f"• Not in the list? Add the bot there with 📢/👥 below, send its <b>link</b>, or forward "
        f"one of its posts — a <b>private</b> channel has no public link.\n"
        f"• In a <b>channel</b> the bot must be an <b>admin</b>; in a <b>group</b> an admin too, "
        f"or with privacy mode off (@BotFather → <i>/setprivacy</i> → <b>Disable</b>)."
    )


def source_picker_kb():
    """One row per known chat (tap = relay from it), then the other ways in."""
    rows = [[B(known_chat_label(record, mark="✅ " if source_selected(record["chat_id"]) else ""),
               callback_data=f"fwd_src_pick_add:{record['chat_id']}")]
            for record in known_chat_records()]
    rows.append([B("🔗 Add by link / forwarded post", callback_data="fwd_src_link_help")])
    rows.append([add_source_channel_button(), add_source_group_button()])
    rows.append([B("⬅️ Back", callback_data="forward_sources")])
    return KB(rows)


def add_source_channel_button():
    """Deep link that adds the bot to a channel and makes it a ↪️ relay source.

    A bot only receives channel posts when it is an **admin** of the channel, so
    the link asks Telegram for the posting right as well.
    """
    url = channel_invite_url("forwardfrom")
    if url:
        return B("📢 Add a channel", url=url)
    return B("📢 Add a channel", callback_data="fwd_src_help")

def add_source_group_button():
    """Deep link that adds the bot to a group and makes it a ↪️ relay source."""
    if BOT_USERNAME:
        return B("👥 Add a group", url=f"https://t.me/{BOT_USERNAME}?startgroup=forwardfrom")
    return B("👥 Add a group", callback_data="fwd_src_help")

def forward_sources_text() -> str:
    """The ↪️ Forward-from menu: what is relayed, and how to change it."""
    records = forward_source_records()
    group = group_label()
    lines = "\n".join(
        f"{index}. <code>{html_escape(forward_source_label(record))}</code>"
        for index, record in enumerate(records, 1))
    if not records:
        lines = ("<i>Nothing selected — new posts in the configured "
                 f"{html_escape(channel_label() or 'channel (not set)')}</i> are relayed,\n"
                 "<i>which is what the bot did before this option existed.</i>")
    return (
        f"↪️ <b>Forward from</b>\n\n"
        f"Into the group: <code>{html_escape(group or 'not set')}</code>\n"
        f"Forwarding: <b>{'ON ✅' if channel_to_group_enabled() else 'OFF ❌'}</b>\n\n"
        f"{lines}\n\n"
        f"Add the bot to any <b>channel</b> or <b>group</b> and tap a button below, or send "
        f"<code>/forwardfrom</code> inside that chat (<code>/stopforward</code> removes it again).\n"
        f"• 🗂 <b>Pick a chat the bot has joined</b> — every channel or group it was added to, "
        f"<b>public and private</b>, is listed there to tap.\n"
        f"• No deep link? Send the chat's link here — <code>t.me/name</code>, <code>@name</code>, "
        f"<code>t.me/+invite</code> — and confirm the ➕ the bot answers with.\n"
        f"• A <b>private channel</b> has no public link: forward any of its posts to the bot "
        f"here and confirm the ➕ (that also works for a public one).\n"
        f"• In a <b>channel</b> the bot must be an <b>admin</b> — Telegram only sends channel "
        f"posts to admins.\n"
        f"• In a <b>group</b> the bot must be an <b>admin</b> too, or @BotFather → "
        f"<i>/setprivacy</i> → <b>Disable</b>, otherwise it cannot read the messages.\n"
        f"• Tap a chat below to stop forwarding from it "
        f"({len(records)}/{MAX_FORWARD_SOURCES} selected).\n"
        f"• Every relayed message carries the source chat's name at the top.\n"
        f"• The price post itself is never echoed back, and the destination group cannot be a "
        f"source."
    )

def forward_sources_kb():
    """One row per selected chat (tap = remove), then the ways to add one."""
    rows = [[B(forward_source_label(record), callback_data=f"fwd_src_del:{record['chat_id']}")]
            for record in forward_source_records()]
    rows.append([add_source_channel_button(), add_source_group_button()])
    rows.append([B("🗂 Pick a chat the bot has joined", callback_data="fwd_src_pick")])
    rows.append([B("🔗 Add by link / forwarded post", callback_data="fwd_src_link_help")])
    if state.get("channel") and not source_selected(state["channel"]):
        rows.append([B("📢 Use the price channel", callback_data="fwd_src_use_channel")])
    rows.append([B(f"↪️ Forward to group: {'ON ✅' if channel_to_group_enabled() else 'OFF ❌'}",
                   callback_data="fwd_src_toggle")])
    rows.append([B("⬅️ Back", callback_data="settings")])
    return KB(rows)

def database_button():
    """Open database management in the private Telegram panel."""
    return B("🗄 Manage database", callback_data="database")

def panel():
    a = state["auto"]
    s = get_settings()
    liq_icon = "💧"
    rows = [
        [B("📊 Post prices now", callback_data="post"),
         B(f"{'🟢' if a else '🔴'} Auto: {'ON' if a else 'OFF'}", callback_data="auto")],
        [B("📋 Merchants", callback_data="list"), set_group_button()],
        [set_channel_button(), B("🛡 Anti-scam", callback_data="antiscam")],
        [B("⚙️ Settings", callback_data="settings"), B("📝 Custom Msg", callback_data="custom_menu")],
        [B(f"{liq_icon} Liquidity: {'ON' if s.get('show_liquidity') else 'OFF'}", callback_data="toggle_liquidity"),
         B(f"🔘 Buttons: {'ON' if s.get('show_buttons') else 'OFF'}", callback_data="toggle_buttons")],
        [B("🔘 Manage buttons", callback_data="buttons_menu")],
    ]
    # 🚀 Until the required steps are done the bot cannot post; the checklist is
    # the fastest way back to them.
    if not setup_ready():
        rows.append([B(f"🚀 Finish setup ({len(setup_missing())} left)",
                       callback_data="setup")])
    # No shared database means this install forgets its group, merchants and
    # prices; put the way to fix that in front of the admin, not in a manual.
    if not db_is_persistent():
        rows.append([database_button()])
    rows.append([B("👁 Preview", callback_data="preview"), B("🔄 Refresh", callback_data="panel")])
    return KB(rows)

def settings_kb():
    s = get_settings()
    return KB([
        [B(f"💧 Liquidity: {'ON ✅' if s.get('show_liquidity') else 'OFF ❌'}", callback_data="toggle_liquidity"),
         B(f"🔘 All buttons: {'ON ✅' if s.get('show_buttons') else 'OFF ❌'}", callback_data="toggle_buttons")],
        [B(f"📈 Price movement: {min_move_label()}", callback_data="move_menu")],
        [B("🔘 Manage buttons", callback_data="buttons_menu")],
        [B(f"🎯 Exact ad links: {'ON ✅' if link_mode() == 'ad' else 'OFF ❌'}", callback_data="toggle_link_mode"),
         B(f"🔗 Link prices: {'ON ✅' if s.get('price_links', True) else 'OFF ❌'}", callback_data="toggle_price_links")],
        [B("🔗 Ad link templates", callback_data="adlink_menu")],
        [B(f"🗑 Auto-delete prev: {'ON ✅' if s.get('auto_delete') else 'OFF ❌'}", callback_data="toggle_autodelete"),
         B(f"⏰ Delete after {s.get('delete_after_hours',24)}h", callback_data="toggle_delete_hours")],
        [B(f"🧹 Group cleanup: {'ON ✅' if cleanup_enabled() else 'OFF ❌'}", callback_data="cleanup_menu"),
         B(f"🚪 Del Join/Left msgs: {'ON ✅' if s.get('delete_join_left', True) else 'OFF ❌'}",
           callback_data="toggle_joinleft")],
        [B("📝 Edit Header", callback_data="edit_header"), B("📝 Edit Body", callback_data="edit_body")],
        [B("📝 Edit Footer", callback_data="edit_footer"), B("🗑 Clear Custom Msg", callback_data="clear_custom")],
        [B("🎨 Message templates", callback_data="tmpl_menu")],
        [B(f"🗄 Database: {'connected ✅' if db_is_persistent() else 'connect ⚠️'}", callback_data="database")],
        [B("🖼 Button icons", callback_data="button_icons"),
         B("🖼 Post banner", callback_data="banner_menu")],
        [set_channel_button(), B("🛡 Anti-scam", callback_data="antiscam")],
        [B(f"🚪 Join check: {'ON ✅' if join_check_enabled() else 'OFF ❌'}", callback_data="joinc"),
         B(f"👥 Verified: {join_verified_count()}", callback_data="joinc_verified")],
        [B(f"📤 Auto-forward: {forward_label()}", callback_data="toggle_forward_target")],
        [B(f"↪️ Group → channel: {'ON ✅' if group_to_channel_enabled() else 'OFF ❌'}",
           callback_data="toggle_group_to_channel")],
        [B(f"↪️ Channel → group: {'ON ✅' if channel_to_group_enabled() else 'OFF ❌'}",
           callback_data="toggle_channel_to_group"),
         B(f"↪️ Forward from: {forward_source_summary()}", callback_data="forward_sources")],
        [B("👁 Preview", callback_data="preview"), B("⬅️ Back", callback_data="panel")]
    ])

def move_menu_text():
    """📈 Price movement — the badge in the post and the minimum-move rule."""
    return (
        "📈 <b>Price movement</b>\n\n"
        f"▲▼ badge in the post: <b>{'ON ✅' if show_change() else 'OFF ❌'}</b>\n"
        "   Every price carries its move since the last post — 📈 up, 📉 down,\n"
        "   ➖ unchanged. The first post of an install, and a price that was not\n"
        "   there before, show no badge: there is nothing to compare yet.\n\n"
        f"Repost only on a move of: <b>{min_move_label()}</b>\n"
        "   A smaller move does not make a message of its own. It stays pending\n"
        "   and appears in the next post that is big enough, so the badge always\n"
        "   measures from the last post the group really received.\n"
        "   Buttons, wording, a banner, added or removed merchants and 📊 Post\n"
        "   prices now always post, whatever the minimum says.\n\n"
        "<i>Custom Msg: write {SELL_CHANGE} / {BUY_CHANGE} for 📈 +0.42%, or\n"
        "{SELL_MOVE} / {BUY_MOVE} for the bare +0.42%. The placeholders are shown\n"
        "whenever the template asks for them, badge on or off.</i>"
    )


def move_menu_kb():
    return KB([
        [B(f"📈 Show change: {'ON ✅' if show_change() else 'OFF ❌'}",
           callback_data="toggle_change")],
        [B(f"⛔ Min move: {min_move_label()}", callback_data="cycle_min_move")],
        [B("⬅️ Back", callback_data="settings")],
    ])


def database_kb():
    rows = [[B("➕ Add / change database", callback_data="db_types")],
            [B("⚡ Quick connect (one-tap providers)", callback_data="db_quick")]]
    if storage.custom_redis_config() or storage.custom_database_spec() is not None:
        rows.append([B("↩️ Use deployment database", callback_data="db_reset")])
    rows.append([B("🔄 Check connection", callback_data="db_check")])
    rows.append([B("⬅️ Back", callback_data="panel")])
    return KB(rows)


def database_provider_kb():
    """Preset providers, two per row — the host/port/TLS already known.

    Each button skips the type chooser *and* most of the questions: the preset
    fills in the port, database name, user and TLS requirement, so only the
    endpoint host and the password are left to type.
    """
    from database_adapters import providers_for
    rows, row = [], []
    for preset in providers_for():
        row.append(B(f"{preset['emoji']} {preset['label']}",
                     callback_data=f"db_preset:{preset['id']}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([B("⚡ Upstash / Vercel KV — REST pair", callback_data="db_custom")])
    rows.append([B("⬅️ Back", callback_data="db_types")])
    return KB(rows)


def database_provider_text() -> str:
    """The one-tap provider screen: what a preset answers for you."""
    return (
        "⚡ <b>Quick connect</b> — one-tap provider presets: pick the service your database "
        "runs on.\n\n"
        "The preset already knows that provider's port, database name, user and TLS setting, "
        "so you only send the endpoint host (copied from the provider's dashboard) and the "
        "password. The connection is tested before anything is switched, and your group, "
        "merchants and settings are carried over.\n\n"
        "Not listed? <b>➕ Add / change database</b> supports any host, or paste the full "
        "connection URI / provider snippet straight into this chat."
    )

# ── 🚀 first-time setup: what must be true before posting works ────────────
# The bot can start with nothing, but it cannot *post* with nothing: prices need
# a destination and at least one merchant. Those two are required, so the first
# start names them and 📊 Post / 🟢 Auto refuse to run until they are done. A
# database is recommended (a restart forgets everything without one) but the bot
# is explicitly allowed to run without it.
SETUP_REQUIRED = ("destination", "merchants")


def setup_state() -> dict:
    """Which first-start requirements are met right now."""
    return {"destination": bool(state.get("group") or state.get("channel")),
            "merchants": bool(state.get("merchants")),
            "database": db_is_persistent()}


def setup_missing() -> list[str]:
    """The required steps still missing, in checklist order."""
    steps = setup_state()
    return [name for name in SETUP_REQUIRED if not steps[name]]


def setup_ready() -> bool:
    """Whether the bot has what it needs to post prices."""
    return not setup_missing()


def _setup_where() -> str:
    """The destination(s) in words — secret-free, HTML-safe."""
    parts = []
    if state.get("group"):
        parts.append(f"group <b>{html_escape(group_label() or str(state['group']))}</b>")
    if state.get("channel"):
        parts.append(f"channel <b>{html_escape(channel_label() or str(state['channel']))}</b>")
    return " + ".join(parts)


def setup_text() -> str:
    """The checklist: required steps first, then the recommended database."""
    steps = setup_state()
    count = len(state["merchants"])
    if setup_ready():
        head = "✅ <b>Setup complete</b> — the bot has everything it needs to post prices.\n\n"
    else:
        left = len(setup_missing())
        head = (f"🚀 <b>First-time setup</b> — {left} required step"
                f"{'s' if left != 1 else ''} left before the bot can post prices.\n\n")
    lines = [
        f"{'✅' if steps['destination'] else '⬜'} <b>1. Where prices go</b> — " + (
            _setup_where() if steps["destination"] else
            "add the bot to your group (or channel), then set it with the buttons below."),
        f"{'✅' if steps['merchants'] else '⬜'} <b>2. At least one merchant</b> — " + (
            f"<b>{count}</b> added" if count else
            "paste a merchant's public link in this chat (OKX, Binance, Bybit, Bitget)."),
        f"{'✅' if steps['database'] else '⬜'} <b>Database</b> — " + (
            "connected ✅" if steps["database"] else
            ("strongly recommended on this host: every restart forgets the group, merchants "
             "and prices — use ⚡ Quick connect." if on_vercel() else
             "recommended: without one, a restart forgets the group, merchants and prices.")),
    ]
    tail = ("\n\n✅ 📊 Post prices and 🟢 Auto work now." if setup_ready() else
            "\n\n⚠️ <b>📊 Post prices and 🟢 Auto stay off until steps 1 and 2 are done.</b>")
    return head + "\n".join(lines) + tail


def setup_kb() -> KB:
    """Buttons that complete the checklist — nothing here needs a typed command."""
    rows = [[set_group_button(), set_channel_button()],
            [B("➕ Add merchant", callback_data="setup_merchant"), database_button()],
            [B("🔄 Re-check", callback_data="setup_refresh")]]
    if setup_ready():
        rows.insert(0, [B("📊 Post prices now", callback_data="post")])
    rows.append([B("🎛 Open panel", callback_data="panel")])
    return KB(rows)


def setup_merchant_text() -> str:
    """How a merchant is added: there is nothing to type but its public link."""
    return (
        "➕ <b>Add a merchant</b>\n\n"
        "Paste the merchant's <b>public profile link</b> in this chat — for example:\n"
        "<code>https://www.okx.com/p2p/ads-merchant?publicUserId=…</code>\n\n"
        "OKX, Binance, Bybit and Bitget links all work. The bot replies with the merchant's "
        "current sell/buy prices and starts watching them; a second link can be pasted "
        "straight after the first.\n\n"
        "📋 <b>Merchants</b> lists them (and removes one); ➕ <b>Add merchant</b> can be used "
        "again whenever you like."
    )


#: How a missing required step is named in a one-line refusal.
SETUP_LABELS = {"destination": "a destination for the prices (group or channel)",
                "merchants": "at least one merchant"}


def setup_needed_note() -> str:
    """One line for a gate: what exactly is still missing."""
    return " and ".join(SETUP_LABELS[name] for name in setup_missing())


async def send_setup_checklist(u: Update) -> None:
    """Send the first-start checklist — the only screen a fresh bot starts with.

    Until the two required steps are done this stands in for the panel, so a
    failure here would leave the admin with nothing at all: the panel is the
    fallback, not a second message.
    """
    try:
        await u.message.reply_html(setup_text(), reply_markup=setup_kb(),
                                   disable_web_page_preview=True)
    except Exception as e:                               # pragma: no cover - defensive
        log.warning("Could not send the setup checklist: %s", e)
        try:
            await u.message.reply_html(panel_text(), reply_markup=panel())
        except Exception:                                # pragma: no cover - defensive
            log.warning("Could not send the panel either")


def database_type_kb(*, later: bool = False):
    """Every database type the bot can store its state in — one button each.

    ``later`` adds the first-start escape hatch (the bot must be able to run
    without a database, and asking is not the same as insisting).
    """
    rows = [
        [B("⚡ Quick connect (one-tap providers)", callback_data="db_quick")],
        [B("🐬 MySQL / MariaDB", callback_data="db_type:mysql"),
         B("🐘 PostgreSQL", callback_data="db_type:postgres")],
        [B("🍃 MongoDB", callback_data="db_type:mongo"),
         B("🔴 Redis", callback_data="db_type:redis")],
        [B("🗃 SQLite (local file)", callback_data="db_type:sqlite")],
        [B("⚡ Redis REST (Upstash / Vercel KV)", callback_data="db_custom")],
    ]
    if later:
        rows.append([B("⏳ Later", callback_data="db_skip")])
    else:
        rows.append([B("⬅️ Back", callback_data="database")])
    return KB(rows)

def database_offer_text() -> str:
    """The first-start question: add database support now, or later."""
    return (
        "👋 <b>Welcome!</b> One quick setup step:\n\n"
        "💾 <b>Add database support</b> — where should this bot keep your group, merchants, "
        "settings and prices?\n\n"
        "Without a database everything lives in memory or a local file: a restart — or a second "
        "bot instance — forgets it all. All database types are supported:\n"
        "🐬 MySQL / MariaDB · 🐘 PostgreSQL · 🍃 MongoDB · 🔴 Redis · 🗃 SQLite · "
        "⚡ Redis REST (Upstash / Vercel KV)\n\n"
        "Tap <b>⚡ Quick connect</b> for a hosted provider (Neon, Supabase, Railway, Atlas, "
        "Upstash, Redis Cloud) — its port, database, user and TLS are already filled in — or "
        "pick a type and send its connection URI. The connection is tested before anything is "
        "switched, and your current data is carried over. You can also do this later with "
        "/database."
    )

def database_uri_prompt(kind: str) -> str:
    """What the admin sends next, with one example URI for the chosen type."""
    from database_adapters import EXAMPLES, KIND_LABELS, driver_hint
    title = {
        "sqlite": "🗃 <b>SQLite</b> — a local database file",
        "mysql": "🐬 <b>MySQL / MariaDB</b>",
        "postgres": "🐘 <b>PostgreSQL</b>",
        "mongo": "🍃 <b>MongoDB</b>",
        "redis": "🔴 <b>Redis</b>",
    }.get(kind, f"🗄 <b>{KIND_LABELS.get(kind, kind)}</b>")
    if kind == "sqlite":
        ask = ("Send the <b>file path</b> for the database, for example:\n"
               f"<code>{EXAMPLES['sqlite']}</code>")
    else:
        ask = ("Send the <b>connection URI</b>, for example:\n"
               f"<code>{EXAMPLES[kind]}</code>")
    hint = driver_hint(kind)
    warning = f"\n\n⚠️ {hint}" if hint else ""
    tip = ("\n\n⚡ The buttons above are one-tap presets for this type — their port, database, "
           "user and TLS are already set, so only the endpoint host and the password are asked. "
           "🧩 Prefer to write nothing? Tap <b>Enter details step by step</b> — I ask the server, "
           "port, database, user and password one at a time." if kind != "sqlite" else "")
    secrecy = ("The password is never shown back" if kind != "sqlite"
               else "Nothing but this bot ever sees the path")
    return (
        f"{title}\n\n{ask}{tip}\n\n"
        f"I test the connection first, then carry your group, merchants and settings over. {secrecy}"
        " — the details stay in this private chat (sealed in the pinned settings copy on "
        "deployments without a disk). Send /cancel to stop.\n\n"
        "💡 A type does not have to be picked first: a URI pasted here is recognized on its own, "
        "and the two lines a provider hands out for a Redis REST database "
        "(<code>UPSTASH_REDIS_REST_URL</code> + <code>UPSTASH_REDIS_REST_TOKEN</code>, or the "
        "Vercel KV pair) can be pasted together in one message."
        f"{warning}"
    )

def database_uri_kb(kind: str) -> KB:
    """Buttons under the "send the URI" prompt: presets, step by step, one-tap SQLite."""
    from database_adapters import providers_for
    rows, row = [], []
    for preset in providers_for(kind):           # the presets valid for this type
        row.append(B(f"{preset['emoji']} {preset['label']}",
                     callback_data=f"db_preset:{preset['id']}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if kind != "sqlite":
        rows.append([B("🧩 Enter details step by step", callback_data=f"db_fields:{kind}")])
    elif not storage.serverless_host():
        rows.append([B("✅ Use default file", callback_data="db_sqlite_default")])
    rows.append([B("❌ Cancel", callback_data="db_cancel")])
    return KB(rows)


def _reply_to(message):
    """A ``reply(text, **kwargs)`` that answers in the message's chat."""
    async def reply(text, **kwargs):
        return await message.reply_html(text, **kwargs)
    return reply


def _provider_slug(edits: dict) -> str:
    """The provider preset this draft uses (``""`` when none was tapped)."""
    return str(edits.get("db_preset") or "")


def _asked_fields(edits: dict, kind: str) -> tuple[str, ...]:
    """The questions still needed: a preset answers the rest from its defaults."""
    from database_adapters import field_steps, provider_fields
    fields = field_steps(kind)
    preset = provider_fields(_provider_slug(edits))
    if preset:
        return tuple(field for field in fields if field in preset)
    return fields


def _first_step(edits: dict, kind: str) -> int:
    """Index of the first question a preset still asks (``len(FIELD_STEPS)`` if none)."""
    from database_adapters import FIELD_STEPS
    asked = _asked_fields(edits, kind)
    for step, field in enumerate(FIELD_STEPS):
        if field in asked:
            return step
    return len(FIELD_STEPS)


def _next_step(edits: dict, kind: str, step: int) -> int:
    """The next question at or after ``step``, skipping preset-filled ones."""
    from database_adapters import FIELD_STEPS
    asked = _asked_fields(edits, kind)
    while step < len(FIELD_STEPS) and FIELD_STEPS[step] not in asked:
        step += 1
    return step


def _field_current(edits: dict, kind: str, field: str) -> str:
    """The value a step-by-step question suggests: the earlier answer, else the default.

    The password is never suggested: it is not kept in the draft at all.
    """
    from database_adapters import field_default, provider
    if field == "password":
        return ""
    preset = provider(_provider_slug(edits))
    if preset and field not in preset.get("defaults", {}):
        # A preset only suggests what it actually knows: a hosted endpoint is
        # never "localhost", and a provider-assigned port is never the standard one.
        return ""
    drafts = edits.get("db_fields") or {}
    return str(drafts.get(field, field_default(kind, field, _provider_slug(edits))))


def database_field_prompt(u: Update, kind: str, step: int) -> tuple[str, KB]:
    """The question for one step of the step-by-step connection."""
    from database_adapters import (FIELD_LABELS, FIELD_STEPS, KIND_LABELS, provider,
                                   provider_fixed)
    edits = edits_of(u)
    preset = provider(_provider_slug(edits))
    field = FIELD_STEPS[step]
    current = _field_current(edits, kind, field)
    asked = _asked_fields(edits, kind)
    position = asked.index(field) + 1 if field in asked else step + 1
    hints = {
        "host": (f"Copy {preset['host_hint']}." if preset else
                 "The address of the database server: <code>localhost</code> when it runs on this "
                 "machine, otherwise its host name or IP address."),
        "port": "The port the server listens on.",
        "database": "The database that holds the bot's data. It must already exist on the server.",
        "user": "The user the bot logs in as. Leave it empty if the server needs no login.",
        "password": "Sent only here: it is never shown back and never kept in the bot's draft.",
    }
    # A hosted preset knows every field but the endpoint host (and sometimes the
    # assigned port) — ask for those plainly instead of offering a shortcut that
    # could only fail.
    required = field in ("host", "port") and not current
    if required:
        answer = "Send it."
    elif field == "password":
        answer = "Send the password, or tap <b>⏭ Skip</b> if the server has none."
    elif current:
        answer = f"Send it, or tap <b>⏭ Use suggested</b> to keep <code>{html_escape(current)}</code>."
    else:
        answer = "Send it, or tap <b>⏭ Skip</b> if it is not needed."
    if preset:
        heading = (f"{preset['emoji']} <b>{preset['label']}</b> — question {position} "
                   f"of {len(asked)}")
        where = f"\n📋 {preset['where']}"
        fixed = provider_fixed(preset["id"])
        known = ("\n⚡ Already set: " + " · ".join(fixed)) if fixed else ""
    else:
        heading = f"🧩 <b>{KIND_LABELS.get(kind, kind)}</b> — question {position} of {len(asked)}"
        where = known = ""
    text = (f"{heading}{where}\n\n"
            f"<b>{FIELD_LABELS[field]}</b>\n{hints[field]}{known}\n\n{answer}\n\n"
            "Send /cancel to stop.")
    rows = []
    if preset:
        rows.append([B("⚡ Pick another provider", callback_data="db_quick")])
    if not required:
        rows.append([B("⏭ Use suggested" if current else "⏭ Skip",
                       callback_data="db_field_default")])
    rows.append([B("❌ Cancel", callback_data="db_cancel")])
    return text, KB(rows)


async def database_field_answer(u: Update, value, reply) -> None:
    """One answer of a step-by-step connection; the last answer connects.

    ``value`` is ``None`` for "use the suggested value" (the button, or ``-``).
    Only the non-secret answers are written to the draft; the password exists
    just for this call and is handed straight to the connection test.
    """
    from database_adapters import (FIELD_STEPS, KIND_LABELS, field_default, provider,
                                   uri_from_fields, validate_field)
    edits = edits_of(u)
    kind = edits.get("db_kind", "")
    step = edits.get("db_field_step", 0)
    if kind not in KIND_LABELS or not isinstance(step, int) or not 0 <= step < len(FIELD_STEPS):
        _clear_database_edit(u)
        return await reply("❌ That database draft has expired. Open /database and start again.",
                           reply_markup=database_kb())
    preset = provider(_provider_slug(edits))
    field = FIELD_STEPS[step]
    if value is None:
        value = _field_current(edits, kind, field)
    clean, error = validate_field(kind, field, value)
    if error:
        text, markup = database_field_prompt(u, kind, step)
        return await reply(f"❌ {html_escape(error)}\n\n{text}", reply_markup=markup,
                           disable_web_page_preview=True)

    drafts = edits.setdefault("db_fields", {})
    if field != "password":
        drafts[field] = clean
        edits["db_field_step"] = _next_step(edits, kind, step + 1)
        save()
    following = _next_step(edits, kind, step + 1)
    if following < len(FIELD_STEPS):
        text, markup = database_field_prompt(u, kind, following)
        return await reply(text, reply_markup=markup, disable_web_page_preview=True)

    # Preset-filled answers never reach the draft: they are merged in here, just
    # before the URI is assembled, so a provider change cannot leave stale ones.
    values = {name: drafts.get(name, field_default(kind, name, _provider_slug(edits)))
              for name in FIELD_STEPS if name != "password"}
    # The last answer is the password only when the draft actually asked for
    # one; a preset that has no password step ends on another field.
    values["password"] = clean if field == "password" else ""
    uri, error = uri_from_fields(kind, values,
                                 scheme=(preset or {}).get("scheme"),
                                 params=(preset or {}).get("params"))
    if error:
        edits["db_field_step"] = _first_step(edits, kind)
        save()
        text, markup = database_field_prompt(u, kind, edits["db_field_step"])
        return await reply(f"❌ {html_escape(error)}\n\n{text}", reply_markup=markup,
                           disable_web_page_preview=True)
    okay, detail = set_custom_database_uri(kind, uri, update=u)
    if not okay:
        # Keep the non-secret answers as the suggestions and start again at the top.
        edits["db_field_step"] = _first_step(edits, kind)
        save()
        text, markup = database_field_prompt(u, kind, edits["db_field_step"])
        return await reply(f"❌ {html_escape(detail)}\n\nNothing was changed. The answers so far are "
                           f"kept as suggestions — send them again.\n\n{text}",
                           reply_markup=markup, disable_web_page_preview=True)
    _clear_database_edit(u)              # connected: the draft is no longer needed
    await reply_database_selected(u, reply=reply)


async def offer_database_setup(u: Update) -> None:
    """First start with no database: ask the admin to add one (all types offered).

    Only reached once the required first-start steps (destination and merchant)
    are done — without them the bot cannot post, while a database only decides
    how much it remembers.  Asked exactly once per deployment —
    ``db_setup_offered`` lives in the shared state, so a second ``/start`` does
    not nag.  The 🗄 button on the panel and ``/database`` remain available
    afterwards, and the bot keeps working either way.
    """
    if db_is_persistent() or state.get("db_setup_offered"):
        return
    state["db_setup_offered"] = True
    save()
    try:
        await u.message.reply_html(database_offer_text(),
                                   reply_markup=database_type_kb(later=True),
                                   disable_web_page_preview=True)
    except Exception as e:                               # pragma: no cover - defensive
        log.warning("Could not send the database setup offer: %s", e)

def buttons_menu_kb():
    s = get_settings()
    rows = [
        [B(f"🔘 All buttons: {'ON ✅' if s.get('show_buttons') else 'OFF ❌'}", callback_data="toggle_buttons"),
         B(f"🔄 Order: {order_label()}", callback_data="toggle_btn_order")],
        [B(f"🎯 Target: {'EXACT AD 🎯' if link_mode() == 'ad' else 'PROFILE 👤'}", callback_data="toggle_link_mode")],
        [B("🟢 Edit BUY label", callback_data="edit_buy_label"),
         B("🔴 Edit SELL label", callback_data="edit_sell_label")],
        [B("🔗 BUY link", callback_data="edit_buy_url"),
         B("🔗 SELL link", callback_data="edit_sell_url")],
    ]
    rows.append([
        B(f"{'🗑 Remove' if builtin_button_enabled(side) else '➕ Restore'} {side.upper()}",
          callback_data=f"{'remove' if builtin_button_enabled(side) else 'restore'}_{side}_button")
        for side in ("buy", "sell")
    ])
    rows += [
        [B("➕ Add button", callback_data="extra_add"),
         B(f"🧩 Extra buttons ({len(extra_buttons())})", callback_data="extra_buttons")],
        [B("🔗 Ad link templates", callback_data="adlink_menu")],
        [B("🖼 Button icons", callback_data="button_icons"),
         B("🖼 Post banner", callback_data="banner_menu")],
        [B("♻️ Reset buttons to default", callback_data="reset_buttons")],
        [B("👁 Preview", callback_data="preview"), B("⬅️ Back", callback_data="settings")]
    ]
    return KB(rows)


def extra_buttons_text():
    return (
        f"🧩 <b>Extra buttons ({len(extra_buttons())}/{MAX_EXTRA_BUTTONS})</b>\n\n"
        "Add your own profile, support, channel or website links.\n"
        "They appear after the remaining Buy/Sell buttons for <b>each merchant</b>, two per row.\n\n"
        "Tap a button below to edit its label/link or delete it.\n"
        "Use <code>{URL}</code> as the link to open each merchant's profile.\n"
        f"The full post is capped at {MAX_REPORT_BUTTONS} buttons; reduce merchants or extras if needed.\n"
        "The All buttons switch hides these too."
    )


def extra_buttons_kb():
    rows = [[B(f"✏️ {button['label'][:40]}", callback_data=f"extra_button:{button['id']}")]
            for button in extra_buttons()]
    rows += [[B("➕ Add button", callback_data="extra_add")],
             [B("👁 Preview", callback_data="preview"), B("⬅️ Back", callback_data="buttons_menu")]]
    return KB(rows)


def extra_button_text(button: dict):
    visibility = "" if get_settings().get("show_buttons", True) else (
        "\n\n⚠️ All buttons are OFF. Turn them on in 🔘 Manage buttons to show this button.")
    return (
        f"🧩 <b>Custom button</b>\n\n"
        f"Label: <code>{html_escape(button['label'])}</code>\n"
        f"Link: <code>{html_escape(button['url'])}</code>\n\n"
        "Shown for each merchant after the remaining Buy/Sell buttons.\n"
        "Changes appear in the next price post; use 👁 Preview to check them."
        + visibility
    )


def extra_button_kb(ident: str):
    return KB([
        [B("✏️ Edit label", callback_data=f"extra_label:{ident}"),
         B("🔗 Edit link", callback_data=f"extra_url:{ident}")],
        [B("🗑 Delete button", callback_data=f"extra_remove:{ident}")],
        [B("👁 Preview", callback_data="preview"), B("⬅️ Back", callback_data="extra_buttons")],
    ])


def extra_button_prompt(field: str) -> str:
    if field == "label":
        return ("🧩 <b>Send the button label</b>\n\n"
                "Use 1–60 characters of plain text, for example: 👤 My profile or 💬 Support.\n"
                "Extra-button labels are literal text, not price templates.\n\n"
                "Send /cancel to stop without saving.")
    return ("🔗 <b>Send the button link</b>\n\n"
            "Send an https://, http:// or tg:// URL (up to 2048 characters).\n"
            "Or send <code>{URL}</code> to open each merchant's public P2P profile.\n\n"
            "Example: <code>https://t.me/your_support</code>\n"
            "Send /cancel to stop without saving.")


def adlink_menu_text():
    """Explain the selected target and the optional ad-link templates."""
    s = get_settings()
    templates = ad_templates()
    mode = link_mode()
    lines = [
        "🔗 <b>Ad links — where the buttons take people</b>",
        "",
        f"🎯 Exact ad links: <b>{'ON ✅' if mode == 'ad' else 'OFF ❌'}</b>",
        ("   Buy/Sell buttons and the prices in the post open the <b>exact ad</b> "
         "the price was taken from." if mode == "ad" else
         "   Both buttons and linked prices open the merchant's public P2P profile."),
        f"🔗 Link prices in text: <b>{'ON ✅' if s.get('price_links', True) else 'OFF ❌'}</b>",
        "",
        "<b>Templates per exchange</b> (placeholders: <code>{AD_ID}</code> "
        "<code>{ASSET}</code> <code>{FIAT}</code> <code>{SIDE}</code> "
        "<code>{TAKER_SIDE}</code> <code>{URL}</code> <code>{NICK}</code>):",
    ]
    for ex in EXCHANGE_NAMES:
        tpl = templates.get(ex, "")
        tag = "🎯 exact ad" if template_is_exact(tpl) else "↪️ market page + ad hint"
        lines.append(f"{ICON.get(ex, '💱')} <b>{ex.title()}</b> — {tag}\n<code>{html_escape(tpl)}</code>")
    lines += [
        "",
        "Tap an exchange to change its template, or ♻️ to go back to the defaults.",
        "A template can also be set from the environment: "
        "<code>AD_LINK_TEMPLATES={\"okx\": \"https://…{AD_ID}\"}</code>.",
        "",
        "ℹ️ Binance publishes a real single-ad link, so those buttons open exactly "
        "one ad. OKX / Bybit / Bitget load the right market, side and pair and pass "
        "the ad id as a hint (Bybit's own share links expire after 30 minutes, so a "
        "permanent ad link is not possible there).",
    ]
    return "\n".join(lines)

def adlink_menu_kb():
    templates = ad_templates()
    rows = []
    for ex in EXCHANGE_NAMES:
        tag = "🎯" if template_is_exact(templates.get(ex, "")) else "↪️"
        rows.append([B(f"{tag} {ICON.get(ex, '💱')} {ex.title()}", callback_data=f"edit_adlink:{ex}")])
    rows.append([B(f"🎯 Exact ad links: {'ON ✅' if link_mode() == 'ad' else 'OFF ❌'}", callback_data="toggle_link_mode")])
    rows.append([B("♻️ Reset templates", callback_data="reset_adlinks")])
    rows.append([B("👁 Preview", callback_data="preview"), B("⬅️ Back", callback_data="settings")])
    return KB(rows)

def reset_adlinks():
    state["settings"]["ad_link_templates"] = {}
    state["settings"]["btn_link_mode"] = DEFAULT_SETTINGS["btn_link_mode"]
    save()

# ── 🎨 message templates ────────────────────────────────────────────────────
# Ready-made header/body/footer sets for the group post, applied with one tap.
# A header/footer may only use the placeholders ``apply_template`` knows
# ({ASSET} {FIAT} {PAIR}); the body is repeated once per merchant and may use
# every body placeholder.  Each preset is plain text, so the admin can edit the
# result afterwards exactly like hand-written custom text.
MESSAGE_TEMPLATES = {
    "classic": {
        "title": "Classic",
        "about": "the default three-line look — exchange, merchant, sell and buy",
        "header": "📊 <b>P2P {ASSET}/{FIAT}</b>",
        "body": ("{ICON} <b>{EXCHANGE}</b> · {LINK}\n"
                 "🔴 Sell: <b>{SELL}</b> 💧 {SELL_AMOUNT} {ASSET}\n"
                 "🟢 Buy: <b>{BUY}</b> 💧 {BUY_AMOUNT} {ASSET}"),
        "footer": "⚡️ Updated automatically · Always check the ad before trading",
    },
    "compact": {
        "title": "Compact",
        "about": "one line per merchant — a long list stays short",
        "header": "📊 <b>{PAIR} P2P rates</b>",
        "body": "{ICON} {LINK} · 🔴 {SELL} · 🟢 {BUY} {FIAT}",
        "footer": "👆 Tap a button to open the merchant",
    },
    "detailed": {
        "title": "Detailed",
        "about": "clickable prices, liquidity and the exchange name",
        "header": "💹 <b>P2P {ASSET}/{FIAT} — live merchant rates</b>",
        "body": ("{ICON} <b>{EXCHANGE}</b> · {LINK}\n"
                 "🔴 Sell <b>{SELL_LINK}</b> {FIAT} · 💧 {SELL_AMOUNT} {ASSET}\n"
                 "🟢 Buy <b>{BUY_LINK}</b> {FIAT} · 💧 {BUY_AMOUNT} {ASSET}"),
        "footer": "🕒 Updated automatically · 💬 Questions? Contact the admin",
    },
    "minimal": {
        "title": "Minimal",
        "about": "just the merchant and both prices — no header clutter",
        "header": "📊 <b>{PAIR}</b>",
        "body": "{ICON} {NICK} — 🔴 {SELL} / 🟢 {BUY}",
        "footer": "",
    },
    "khmer": {
        "title": "Khmer · ខ្មែរ",
        "about": "bilingual Khmer/English labels for a Cambodian audience",
        "header": "📊 <b>តម្លៃ P2P {ASSET}/{FIAT}</b> · Live rates",
        "body": ("{ICON} <b>{EXCHANGE}</b> · {LINK}\n"
                 "🔴 លក់ / Sell: <b>{SELL}</b> {FIAT}\n"
                 "🟢 ទិញ / Buy: <b>{BUY}</b> {FIAT}"),
        "footer": "⚡️ តម្លៃធ្វើបច្ចុប្បន្នភាពដោយស្វ័យប្រវត្តិ · Updated automatically",
    },
    "promo": {
        "title": "Promo",
        "about": "a bold headline for a busy group",
        "header": "🔥 <b>BEST {ASSET}/{FIAT} RATES</b> 🔥",
        "body": ("{ICON} <b>{EXCHANGE}</b> · {LINK}\n"
                 "🔴 SELL <b>{SELL}</b> {FIAT}  |  🟢 BUY <b>{BUY}</b> {FIAT}"),
        "footer": "✅ Verified merchants · Tap below to trade",
    },
}

# Sample values for the preview — every placeholder a preset may use, so the
# admin sees the real look before anything is applied.
TEMPLATE_SAMPLE_PROFILE = "https://www.okx.com/p2p/ads-merchant?publicUserId=0dec824eed"
TEMPLATE_SAMPLE = {
    "ASSET": ASSET, "asset": ASSET.lower(), "Asset": ASSET.title(),
    "FIAT": FIAT, "fiat": FIAT.lower(), "Fiat": FIAT.title(),
    "PAIR": f"{ASSET}/{FIAT}", "pair": f"{ASSET}/{FIAT}",
    "ICON": ICON.get("okx", "💱"),
    "EXCHANGE": "OKX", "exchange": "okx", "Exchange": "OKX",
    "NICK": "Fast_sonic", "nick": "Fast_sonic", "Nick": "Fast_sonic",
    "URL": TEMPLATE_SAMPLE_PROFILE, "url": TEMPLATE_SAMPLE_PROFILE,
    "LINK": f'<a href="{TEMPLATE_SAMPLE_PROFILE}">Fast_sonic</a>',
    "Link": f'<a href="{TEMPLATE_SAMPLE_PROFILE}">Fast_sonic</a>',
    "SELL": "0.999", "Sell": "0.999", "BUY": "1.001", "Buy": "1.001",
    "SELL_AMOUNT": "10,645.56", "BUY_AMOUNT": "500.00",
    "SELL_LIQ": "10,645.56", "BUY_LIQ": "500.00",
    "SELL_URL": TEMPLATE_SAMPLE_PROFILE, "BUY_URL": TEMPLATE_SAMPLE_PROFILE,
    "SELL_AD_URL": TEMPLATE_SAMPLE_PROFILE, "BUY_AD_URL": TEMPLATE_SAMPLE_PROFILE,
    "SELL_AD_ID": "260912150134452", "BUY_AD_ID": "260912150134999",
    "SELL_LINK": f'<a href="{TEMPLATE_SAMPLE_PROFILE}">0.999</a>',
    "BUY_LINK": f'<a href="{TEMPLATE_SAMPLE_PROFILE}">1.001</a>',
    "ERROR": "", "error": "",
}


def message_template(template_id) -> dict | None:
    """The preset with that id, or ``None`` — ids come from callback_data."""
    return MESSAGE_TEMPLATES.get(template_id if isinstance(template_id, str) else "")


def render_template_sample(text: str) -> str:
    """Fill a template with sample values for the preview (single pass)."""
    if not text:
        return ""
    keys = sorted(TEMPLATE_SAMPLE, key=len, reverse=True)
    pattern = re.compile(r"\{(" + "|".join(re.escape(k) for k in keys) + r")\}")
    return pattern.sub(lambda m: TEMPLATE_SAMPLE[m.group(1)], text)


def active_message_template() -> dict | None:
    """The preset whose header/body/footer are exactly what is set now."""
    s = get_settings()
    current = (s.get("custom_header") or "", s.get("custom_body") or "",
               s.get("custom_footer") or "")
    for tmpl in MESSAGE_TEMPLATES.values():
        if current == (tmpl["header"], tmpl["body"], tmpl["footer"]):
            return tmpl
    return None


def custom_message_is_empty() -> bool:
    s = get_settings()
    return not any((s.get(key) or "").strip()
                   for key in ("custom_header", "custom_body", "custom_footer"))


def apply_message_template(tmpl: dict) -> None:
    """Replace header, body and footer with one preset and persist it."""
    state["settings"]["custom_header"] = tmpl["header"]
    state["settings"]["custom_body"] = tmpl["body"]
    state["settings"]["custom_footer"] = tmpl["footer"]
    save()


def reset_custom_message() -> None:
    """Go back to the built-in look (no custom header/body/footer)."""
    for key in ("custom_header", "custom_body", "custom_footer"):
        state["settings"][key] = ""
    save()


def templates_text():
    in_use = active_message_template()
    current = (f"🎨 <b>{html_escape(in_use['title'])}</b> ✅" if in_use
               else ("↩️ <b>Built-in default</b>" if custom_message_is_empty()
                     else "✏️ <b>Your own text</b>"))
    lines = [
        "🎨 <b>Message templates</b>",
        "",
        "Ready-made looks for the group post. Applying one replaces the "
        "<b>Header</b>, <b>Body</b> and <b>Footer</b> at once; you can still edit "
        "each of them afterwards with 📝 Edit Header / Body / Footer.",
        "",
        f"Now in use: {current}",
        "",
        "Tap a template to preview it with sample values, then ✅ Use this template.",
        "Nothing is posted to the group — the next 📊 Post prices now (or automatic "
        "update) uses it.",
    ]
    return "\n".join(lines)


def templates_kb():
    active = active_message_template()
    rows = []
    for template_id, tmpl in MESSAGE_TEMPLATES.items():
        mark = " ✅" if active is tmpl else ""
        rows.append([B(f"🎨 {tmpl['title']}{mark}", callback_data=f"tmpl_view:{template_id}")])
    rows.append([B("↩️ Built-in default", callback_data="tmpl_reset")])
    rows.append([B("⬅️ Back", callback_data="custom_menu")])
    return KB(rows)


def template_text(tmpl: dict):
    preview = "\n\n".join(part for part in (
        render_template_sample(tmpl["header"]),
        render_template_sample(tmpl["body"]),
        render_template_sample(tmpl["footer"]),
    ) if part)
    return (
        f"🎨 <b>{html_escape(tmpl['title'])}</b> — {html_escape(tmpl['about'])}\n\n"
        f"<b>Preview</b> <i>(sample values)</i>\n{preview}\n\n"
        f"<b>Header</b>\n<code>{html_escape(tmpl['header'])}</code>\n\n"
        f"<b>Body</b> <i>(once per merchant)</i>\n<code>{html_escape(tmpl['body'])}</code>\n\n"
        f"<b>Footer</b>\n<code>{html_escape(tmpl['footer']) if tmpl['footer'] else '(none)'}</code>\n\n"
        f"✅ Use this template replaces your current header, body and footer. "
        f"Send /cancel at any time while editing by hand."
    )


def template_kb(template_id: str):
    return KB([
        [B("✅ Use this template", callback_data=f"tmpl_apply:{template_id}")],
        [B("👁 Preview", callback_data="preview"), B("⬅️ Back", callback_data="tmpl_menu")],
    ])


def custom_menu_kb():
    return KB([
        [B("🎨 Message templates", callback_data="tmpl_menu")],
        [B("📝 Edit Header", callback_data="edit_header"), B("📝 Edit Body", callback_data="edit_body")],
        [B("📝 Edit Footer", callback_data="edit_footer"), B("🗑 Clear All Custom", callback_data="clear_custom")],
        [B("👁 Preview", callback_data="preview"), B("⬅️ Back", callback_data="panel")]
    ])

def on_vercel() -> bool:
    """Whether this process runs as a Vercel function (same flags as serverless.py)."""
    return bool(os.getenv("VERCEL") or os.getenv("VERCEL_ENV") or os.getenv("VERCEL_URL")
                or os.getenv("VERCEL_PROJECT_PRODUCTION_URL"))


# ── 🛡 Anti-scam verification ───────────────────────────────────────────────
# New members are muted the moment they join and have to type a random word.
# Two details make this work with Telegram's permission model:
#   • can_send_messages=False mutes *everything*, so a pending member keeps text
#     enabled and is blocked from links, media and stickers instead — the bot
#     deletes every wrong word straight away.
#   • a failed/expired challenge is decided by the admin (mute / kick / ban),
#     never automatically, so a real user who mistyped is not thrown out.
def antiscam_text():
    pending = [r for r in pending_captchas().values() if not r.get("locked")]
    locked = [r for r in pending_captchas().values() if r.get("locked")]
    custom = bool(clean_captcha_message(get_settings().get("captcha_message")))
    message = captcha_message()
    shown = message if len(message) <= 300 else message[:299] + "…"
    return (
        f"🛡 <b>Anti-scam verification</b>\n\n"
        f"When somebody joins the group, the bot mutes them and asks for a random word. "
        f"Only after they type it can they post links, photos or stickers.\n\n"
        f"Verification: <b>{'ON ✅' if captcha_enabled() else 'OFF ❌'}</b>\n"
        f"Wrong words allowed: <b>{captcha_attempts()}</b> · time limit: "
        f"<b>{captcha_timeout()} min</b>\n"
        f"On failure: <b>{CAPTCHA_ACTION_TITLES[captcha_action()]}</b>\n"
        f"Waiting now: <b>{len(pending)}</b> · waiting for you: <b>{len(locked)}</b>\n\n"
        f"<b>Challenge message</b> ({'custom' if custom else 'default'}):\n"
        f"<code>{html_escape(shown)}</code>\n\n"
        f"Placeholders: <code>{{WORD}}</code> <code>{{MENTION}}</code> <code>{{NAME}}</code> "
        f"<code>{{GROUP}}</code> <code>{{MINUTES}}</code> <code>{{LEFT}}</code> "
        f"<code>{{ASSET}}</code> <code>{{FIAT}}</code>\n"
        f"<code>{{WORD}}</code> is required — without it nobody could ever pass.\n\n"
        f"ℹ️ The bot needs to be a group admin with <b>Restrict members</b> and "
        f"<b>Delete messages</b>; without them it simply skips the check."
    )

def antiscam_kb():
    return KB([
        [B(f"🛡 Verification: {'ON ✅' if captcha_enabled() else 'OFF ❌'}",
           callback_data="captcha_toggle")],
        [B("📝 Edit challenge message", callback_data="captcha_edit"),
         B("♻️ Reset message", callback_data="captcha_reset")],
        [B(f"🔢 Attempts: {captcha_attempts()}", callback_data="captcha_attempts"),
         B(f"⏰ Timeout: {captcha_timeout()} min", callback_data="captcha_timeout")],
        [B(f"🚫 On failure: {CAPTCHA_ACTION_SHORT[captcha_action()]}",
           callback_data="captcha_action")],
        [B("👁 Preview challenge", callback_data="captcha_preview")],
        [B("⬅️ Back", callback_data="panel")],
    ])


# ── 🚪 Join check ───────────────────────────────────────────────────────────
# The question a stranger answers in the private chat before the bot tells them
# anything — and the welcome that then carries the links to the price chats.
def join_check_text() -> str:
    pending = len(join_challenges())
    verified = join_verified_count()
    kind = join_check_kind()
    question, answer = join_custom_question()
    kind_line = JOIN_KIND_TITLES[kind]
    if kind == "custom" and not question:
        kind_line += " <i>(not written yet — the maths sum is used)</i>"
    sample, _expected = join_question(kind)
    sample_shown = _plain_text(sample)
    if len(sample_shown) > 300:
        sample_shown = sample_shown[:299] + "…"
    # a sample name, so the owner sees the finished welcome and not "{NAME}"
    welcome_shown = _plain_text(join_welcome_text(SimpleNamespace(full_name="Sam")))
    if len(welcome_shown) > 300:
        welcome_shown = welcome_shown[:299] + "…"
    links = []
    for target in ("channel", "group"):
        if not chat_of(target):
            continue
        found = join_target_link(target)
        links.append(f"• {join_link_label(target, chat_title_of(target) or str(chat_of(target)))}"
                     + ("" if found else " — invite link made when needed"))
    links_text = "\n".join(links) or ("• <i>no channel or group is set yet — the welcome has no "
                                      "buttons until one is</i>")
    cooldown = JOIN_LOCK_TITLES.get(join_lock_minutes(), f"{join_lock_minutes()} min")
    return (
        f"🚪 <b>Join check</b>\n\n"
        f"A stranger who opens the bot in a private chat is asked one short question. "
        f"Answer it and the bot sends the links to the price chats; leave it and the "
        f"question comes again on the next /start.\n\n"
        f"Join check: <b>{'ON ✅' if join_check_enabled() else 'OFF ❌'}</b>\n"
        f"Question: <b>{kind_line}</b>\n"
        f"Wrong answers allowed: <b>{join_check_attempts()}</b> · answer within "
        f"<b>{join_check_timeout()} min</b>\n"
        f"After failing: <b>{cooldown}</b> cooldown\n"
        f"Waiting for an answer: <b>{pending}</b> · verified: <b>{verified}</b>\n\n"
        f"<b>Question they see</b>\n<code>{html_escape(sample_shown)}</code>\n\n"
        f"<b>Welcome they get</b>\n<code>{html_escape(welcome_shown)}</code>\n\n"
        f"<b>Buttons on the welcome</b>\n{links_text}\n\n"
        f"Placeholders: <code>{{NAME}}</code> <code>{{QUESTION}}</code> "
        f"<code>{{MINUTES}}</code> <code>{{LEFT}}</code> in the question, "
        f"<code>{{NAME}}</code> <code>{{WHERE}}</code> <code>{{CHANNEL}}</code> "
        f"<code>{{GROUP}}</code> <code>{{PAIR}}</code> in the welcome.\n\n"
        f"ℹ️ Only strangers are asked: the bot's admins never are. /verify brings the "
        f"question (or the links) back."
    )


def join_check_kb():
    cooldown = JOIN_LOCK_TITLES.get(join_lock_minutes(), f"{join_lock_minutes()} min")
    return KB([
        [B(f"🚪 Join check: {'ON ✅' if join_check_enabled() else 'OFF ❌'}",
           callback_data="joinc_toggle")],
        [B(f"❓ Question: {JOIN_KIND_SHORT[join_check_kind()]}", callback_data="joinc_kind")],
        [B(f"🔢 Attempts: {join_check_attempts()}", callback_data="joinc_attempts"),
         B(f"⏰ Answer in: {join_check_timeout()} min", callback_data="joinc_timeout")],
        [B(f"⏳ Cooldown: {cooldown}", callback_data="joinc_lock")],
        [B("✍️ Set my own question", callback_data="joinc_ask")],
        [B("👁 Preview", callback_data="joinc_preview")],
        [B("📝 Edit welcome", callback_data="joinc_welcome"),
         B("♻️ Reset welcome", callback_data="joinc_welcome_reset")],
        [B(f"👥 Verified: {join_verified_count()}", callback_data="joinc_verified"),
         B("🗑 Forget verified", callback_data="joinc_forget")],
        [B("♻️ Refresh invite links", callback_data="joinc_invites")],
        [B("⬅️ Back", callback_data="settings")],
    ])


# ── 🖼 Button icons & post banner (admin screens) ───────────────────────────
# The labels of these two screens themselves.  They are listed here instead of
# reading their keyboards: those screens are built from this list, so building
# them here would recurse.
ICON_SCREEN_LABELS = ("🖼 Button icons", "🖼 Post banner", "👁 Send a test",
                      "📤 Send a photo", "🔗 Use an image URL", "🗑 Remove banner",
                      "📐 Post in full HD: ON ✅",
                      "🖼 Set / replace icon", "🎨 Colour: green 🟢", "🗑 Remove icon",
                      "🛡 Anti-scam", "📢 Set channel", "📢 Change channel",
                      "📝 Edit challenge message", "♻️ Reset message",
                      "👁 Preview challenge", "✅ Approve", "🚫 Kick")


def button_labels() -> list[str]:
    """Every button label the bot can show, in the order the menus show them.

    The icons screen is built from this, so it lists exactly the emoji this bot
    actually uses — panel, menus and group post — and never a hard-coded list.
    """
    labels = [buy_label_tpl(), sell_label_tpl()]
    labels += [button["label"] for button in extra_buttons()]
    for builder in (panel, settings_kb, buttons_menu_kb, extra_buttons_kb, adlink_menu_kb,
                    custom_menu_kb, database_kb, list_kb, antiscam_kb, cleanup_kb):
        try:
            keyboard = builder()
        except Exception as e:                        # pragma: no cover - defensive
            log.debug("Could not inspect %s: %s", getattr(builder, "__name__", builder), e)
            continue
        labels += [button.text for row in keyboard.inline_keyboard for button in row]
    return labels + list(ICON_SCREEN_LABELS)


def emoji_in_use() -> list[str]:
    """The distinct leading emoji of every button the bot shows."""
    keys: list[str] = []
    for label in button_labels():
        key = icon_key(label)
        if key and key not in keys:
            keys.append(key)
    return keys[:60]


def labels_for_emoji(key: str) -> list[str]:
    """The buttons that would show the icon saved under ``key``."""
    seen, found = set(), []
    for label in button_labels():
        if icon_key(label) == key and label not in seen:
            seen.add(label)
            found.append(label)
    return found


def button_icons_text():
    configured = button_icons()
    keys = emoji_in_use()
    with_icon = [key for key in keys if configured.get(key, {}).get("icon")]
    lines = [
        "🖼 <b>Button icons</b>",
        "",
        "Telegram can show a custom emoji — a premium, often animated emoji image — before a "
        "button's label, and colour the button. The icon is chosen by the emoji the label "
        "starts with, so one entry covers every button that uses it.",
        "",
        f"Emoji in use: <b>{len(keys)}</b> · with an icon: <b>{len(with_icon)}</b>",
        "",
        "Tap an emoji below to set, replace or remove its icon (forward the emoji, send it as "
        "a sticker, or paste the numeric id).",
        "",
        "⚠️ Telegram only shows button icons for bots that bought a username on Fragment, or "
        "when the bot owner has Premium — other clients keep the plain emoji.",
    ]
    return "\n".join(lines)


def button_icons_kb():
    configured = button_icons()
    rows, row = [], []
    for key in emoji_in_use():
        if len(f"icon_menu:{key}".encode()) > 64:      # Telegram's callback_data limit
            continue
        mark = " ✅" if configured.get(key, {}).get("icon") else ""
        row.append(B(f"{key}{mark}", callback_data=f"icon_menu:{key}"))
        if len(row) == 5:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([B("🖼 Post banner", callback_data="banner_menu"),
                 B("👁 Preview", callback_data="preview")])
    rows.append([B("⬅️ Back", callback_data="settings")])
    return KB(rows)


def icon_editor_text(key: str):
    entry = button_icons().get(key, {})
    labels = labels_for_emoji(key)
    lines = [f"🖼 <b>Icon for {key} buttons</b>", ""]
    if labels:
        shown = ", ".join(f"<code>{html_escape(label)}</code>" for label in labels[:6])
        more = "" if len(labels) <= 6 else f" (+{len(labels) - 6} more)"
        lines += [f"Used by <b>{len(labels)}</b> button(s): {shown}{more}", ""]
    if entry.get("icon"):
        lines += [f"Current icon: <code>{html_escape(entry['icon'])}</code> · "
                  f"colour: <b>{STYLE_TITLES.get(entry.get('style'), 'default')}</b>", ""]
    elif entry.get("style"):
        lines += [f"Colour: <b>{STYLE_TITLES.get(entry['style'])}</b> — no icon yet.", ""]
    else:
        lines += ["Nothing set — these buttons show the plain emoji.", ""]
    lines += [
        "<b>Two ways to set the icon</b>",
        "• Forward (or send) a message that contains the custom emoji — the bot reads its id, or",
        "• paste the numeric id (custom emoji ids are numbers only).",
        "",
        "ℹ️ A normal emoji (😀) has no id; only Telegram <i>custom</i> emoji do.",
    ]
    return "\n".join(lines)


def icon_editor_kb(key: str):
    entry = button_icons().get(key, {})
    rows = [[B("🖼 Set / replace icon", callback_data=f"icon_set:{key}")]]
    rows.append([B(f"🎨 Colour: {STYLE_TITLES.get(entry.get('style'), 'default')}",
                   callback_data=f"icon_style:{key}")])
    if entry:
        rows.append([B("🗑 Remove icon", callback_data=f"icon_clear:{key}")])
    rows.append([B("👁 Preview", callback_data="preview"), B("⬅️ Back", callback_data="button_icons")])
    return KB(rows)


def icon_prompt(key: str):
    return (f"🖼 <b>Send the icon for {key} buttons</b>\n\n"
            "• Forward a message that contains the custom emoji, or send it as a sticker; the "
            "bot stores the emoji's id.\n"
            "• Or paste the id itself (numbers only, e.g. <code>5368324170671202286</code>).\n\n"
            "Send /cancel to stop without changing anything.")


def banner_hd_note(size: dict = None, kind: str = "") -> str:
    """The one line that explains what 📐 Full HD does to *this* banner."""
    size = banner_size() if size is None else clean_banner_size(size)
    if clean_banner_kind(kind or banner_kind()) == "photo":
        return "a photo is always the largest copy of your upload — 📐 is about a GIF"
    if banner_hd():
        return (f"the post passes the GIF's own {banner_size_label(size)} to Telegram, so it "
                "plays at full size instead of a preview" if size else
                "the GIF is posted as the file it is and Telegram reads its size — nothing to "
                "downscale")
    return ("the GIF's own size is held back, so Telegram may render a smaller preview of it"
            if size else "no size is passed, so Telegram may pick a smaller preview itself")


def banner_raw_note() -> str:
    """The 📎 line of the banner screen — only a GIF that came in as a file needs it."""
    if not banner_raw():
        return ""
    return ("📎 <b>Posted from your file</b> — Telegram does not always play a GIF that was sent "
            "as a file. If it refuses one, the post sends the file itself with the prices in its "
            "caption: a banner is never traded for a plain text message.\n\n")


def banner_text():
    banner, kind, size = post_banner(), banner_kind(), banner_size()
    what = banner_kind_label(kind)
    measured = f" at {banner_size_label(size)}" if size else ""
    if banner.startswith(("http://", "https://")):
        shown = banner if len(banner) <= 80 else banner[:79] + "…"
        current = f"a {what} URL (<code>{html_escape(shown)}</code>)"
    elif banner:
        current = f"a Telegram {what}{measured} (<code>…{html_escape(banner[-10:])}</code>)"
    else:
        current = "<b>none</b> — the post is sent as text"
    return (
        "🖼 <b>Post banner</b>\n\n"
        f"Current: {current}\n\n"
        f"With a banner set, the price post is sent as a {what} with the report as its caption "
        "and the buttons underneath — your logo above the prices.\n\n"
        "Send a photo or a GIF in this chat, or set an https:// image/GIF URL.\n\n"
        f"📐 <b>Full HD: {banner_hd_label()}</b> — {banner_hd_note(size, kind)}\n\n"
        + banner_raw_note() +
        f"⚠️ Telegram caps a caption at {CAPTION_LIMIT} characters, so a longer report is posted "
        "as a plain text message instead (the banner is skipped)."
    )


def banner_kb():
    rows = [[B("📤 Send a photo or GIF", callback_data="banner_send")],
            [B("🔗 Use an image URL", callback_data="banner_url"),
             B("🎞 Use a GIF URL", callback_data="banner_gif_url")],
            [B(f"📐 Post in full HD: {banner_hd_label()}", callback_data="banner_hd")]]
    if post_banner():
        rows.append([B("👁 Send a test", callback_data="banner_test"),
                     B("🗑 Remove banner", callback_data="banner_clear")])
    rows.append([B("🖼 Button icons", callback_data="button_icons")])
    rows.append([B("👁 Preview", callback_data="preview"), B("⬅️ Back", callback_data="settings")])
    return KB(rows)


def _clear_database_edit(u: Update) -> None:
    """Discard a database setup draft without leaving credentials in bot state."""
    edits = edits_of(u)
    edits.pop("db_custom_url", None)
    edits.pop("db_kind", None)
    edits.pop("db_preset", None)
    edits.pop("db_fields", None)
    edits.pop("db_field_step", None)
    edits.pop("awaiting_custom", None)
    save()


def remember_private_chat(u: Update) -> None:
    """Tell the settings store which private chat the admin is using.

    On a host that keeps its settings in a pinned message (Vercel without a
    database yet), the pin belongs in the chat the admin actually works in —
    that is the one that will still exist after this instance is recycled.
    Harmless everywhere else: the local file store ignores the hint.
    """
    chat = getattr(u, "effective_chat", None)
    if chat is not None and getattr(chat, "type", "") == "private":
        try:
            import runtime_config
            runtime_config.prefer_chat(getattr(chat, "id", None))
        except Exception as e:                               # pragma: no cover - defensive
            log.debug("Could not remember the preferred chat: %s", e)


def settings_in_chat() -> bool:
    """Whether the saved settings live in a pinned message of an admin chat."""
    try:
        import runtime_config
        return runtime_config.describe(BASE_DIR).get("backend") == "telegram"
    except Exception as e:                                   # pragma: no cover - defensive
        log.debug("Could not inspect the settings store: %s", e)
        return False


def pinned_copy_note() -> str:
    """One line about the pinned settings copy, honest about what it is worth.

    The chat copy exists so that a database connected *here* survives a restart
    of a deployment that has no disk. It is not a database: it holds the few
    settings values, and it is readable only by this bot token.
    """
    return ("📌 The connection details are kept in a pinned message of this chat, so this "
            "deployment can reconnect by itself after a restart. Deleting that message, or "
            "changing the bot token, drops the copy — set KV_REST_API_URL + KV_REST_API_TOKEN "
            "in the deployment environment to make it permanent.")


def verify_pinned_settings() -> tuple[bool, str]:
    """Read the pinned settings copy back; ``(ok, detail)`` — never raises.

    A copy that cannot be read again is worse than none: the admin would believe
    the database survives, and find out only after a cold start. So the write is
    verified and the answer is shown in the bot's reply.
    """
    try:
        import runtime_config
        store = runtime_config.telegram_config_store(BASE_DIR)
        if store is None:
            return False, "no admin chat is available for the pinned copy"
        return probe_store(store, timeout=8.0)
    except Exception as e:                                   # pragma: no cover - defensive
        return False, f"{type(e).__name__}: {e}"


def _db_secret_values(*extra: str) -> list[str]:
    """Credentials that must never reach a reply, a log line or the panel."""
    values: list[str] = []
    for value in extra:
        value = str(value or "").strip()
        if value:
            values.append(value)
    try:
        raw = storage.custom_database_uri() or ""
        if raw:
            password = urlsplit(raw).password              # may raise on a bad port
            if password:
                values.append(unquote(password))
    except Exception:                                       # pragma: no cover - defensive
        pass
    for var in ("P2P_CUSTOM_KV_REST_API_TOKEN", "KV_REST_API_TOKEN",
                "UPSTASH_REDIS_REST_TOKEN", "REDIS_REST_TOKEN"):
        value = (os.getenv(var) or "").strip()
        if value:
            values.append(value)
    # Short fragments would mangle the message instead of redacting anything.
    return [value for value in dict.fromkeys(values) if len(value) >= 6]


def _brief_detail(detail, *secrets, limit: int = 240) -> str:
    """One printable line of *why* a probe failed, with credentials removed.

    "Did not answer" without a reason sends an owner to check the wrong thing;
    every driver error the probes produce is secret-free already (the password
    never reaches an exception message), and the known credentials are stripped
    on top of that before the line is shown.
    """
    text = " ".join(str(detail or "").split())
    for secret in _db_secret_values(*secrets):
        text = text.replace(secret, "•••")
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    return text or "no detail"


def set_custom_database(url: str, token: str, update: Update | None = None) -> tuple[bool, str]:
    """Test, persist and select a custom Redis REST database.

    The configuration is saved in the bootstrap settings store before switching
    the state store, so other instances can discover it on their next request.
    """
    import runtime_config

    values, errors = runtime_config.validate({
        runtime_config.CUSTOM_REDIS_URL: url,
        runtime_config.CUSTOM_REDIS_TOKEN: token,
    })
    if errors:
        return False, errors[0]
    clean_url = values[runtime_config.CUSTOM_REDIS_URL]
    clean_token = values[runtime_config.CUSTOM_REDIS_TOKEN]
    state_key = (os.getenv("P2P_STATE_KEY") or storage.DEFAULT_KEY).strip() or storage.DEFAULT_KEY
    target = storage.RedisStore(clean_url, clean_token, key=state_key)
    reachable, detail = probe_store(target, timeout=6.0)
    if not reachable:
        return False, ("The Redis REST service did not answer — "
                       f"{_brief_detail(detail, clean_token)}. "
                       "Check the URL and token, then try again.")

    # A custom database selection is exclusive: the REST pair replaces any
    # custom URI database chosen earlier (and vice versa in
    # ``set_custom_database_uri``).  Clear the previous selection first so the
    # saved settings can never hold both.
    runtime_config.remove(names=(runtime_config.CUSTOM_DB_URL,), base_dir=BASE_DIR)
    saved = runtime_config.save(values, BASE_DIR)
    if any(saved.get(name) != value for name, value in values.items()):
        return False, "I could not save the database settings persistently; the current store was left unchanged."

    # Keep a copy with the selected DB too. The bootstrap store above remains
    # the source of truth on cold starts; this replica is useful when moving the
    # deployment's environment pair later.
    config_replica = storage.RedisStore(clean_url, clean_token,
                                        key=runtime_config.config_key())
    config_replica.save(saved)

    # The URL is a conversation draft in the old state store. Clear it there
    # before carrying state to the selected database; only the runtime config
    # should retain the actual credentials.
    if update is not None:
        edits = edits_of(update)
        edits.pop("db_custom_url", None)
        edits.pop("db_kind", None)
        edits.pop("db_preset", None)
        edits.pop("db_fields", None)
        edits.pop("db_field_step", None)
        edits.pop("awaiting_custom", None)
        save()

    os.environ.pop(storage.CUSTOM_DB_ENV, None)
    os.environ[runtime_config.CUSTOM_REDIS_URL] = clean_url
    os.environ[runtime_config.CUSTOM_REDIS_TOKEN] = clean_token
    runtime_config.mark(values)
    runtime_config.invalidate()
    rebuild_store()                 # copies the live group/merchant state first
    refresh_state()
    _db_probe["at"] = 0.0
    return True, "Custom database connected and selected."


def set_custom_database_uri(kind: str, uri: str, update: Update | None = None) -> tuple[bool, str]:
    """Test, persist and select a custom database of any supported type.

    ``uri`` is one connection URI (``mysql://…``, ``postgres://…``, ``mongodb://…``,
    ``redis://…``, ``sqlite://…`` or a plain SQLite file path).  Like the Redis
    REST flow above: the connection is tested first, the settings are saved in
    the bootstrap store before the state store switches, and the current group,
    merchants and settings are carried over.  The URI (and the password inside
    it) is never echoed back and never lands in the bot's state.
    """
    import runtime_config
    from database_adapters import (KIND_LABELS, build_store as build_database,
                                  driver_hint, parse_database_uri)

    spec, error = parse_database_uri(kind or "", uri)
    if error:
        return False, error
    missing = driver_hint(spec["kind"])
    if missing:
        # The hint is written for an HTML reply; strip the tags for this plain-text path.
        return False, missing.replace("<code>", "").replace("</code>", "")

    state_key = (os.getenv("P2P_STATE_KEY") or storage.DEFAULT_KEY).strip() or storage.DEFAULT_KEY
    target = build_database(spec, key=state_key)
    reachable, detail = probe_store(target, timeout=6.0)
    if not reachable:
        return (False, f"The {KIND_LABELS[spec['kind']]} database did not answer — "
                       f"{_brief_detail(detail, spec.get('password'))}. Check the "
                       "connection details, then try again.")

    # Exclusive selection: this database replaces any previous custom one.
    runtime_config.remove(names=(runtime_config.CUSTOM_REDIS_URL, runtime_config.CUSTOM_REDIS_TOKEN),
                          base_dir=BASE_DIR)
    saved = runtime_config.save({runtime_config.CUSTOM_DB_URL: spec["uri"]}, BASE_DIR)
    if saved.get(runtime_config.CUSTOM_DB_URL) != spec["uri"]:
        return False, "I could not save the database settings persistently; the current store was left unchanged."

    # Keep a copy with the selected DB too (see ``set_custom_database``).
    try:
        build_database(spec, key=runtime_config.config_key()).save(saved)
    except Exception as exc:                           # pragma: no cover - defensive
        log.warning("Could not write the config replica to the custom database: %s", exc)

    if update is not None:
        edits = edits_of(update)
        edits.pop("db_custom_url", None)
        edits.pop("db_kind", None)
        edits.pop("db_preset", None)
        edits.pop("db_fields", None)
        edits.pop("db_field_step", None)
        edits.pop("awaiting_custom", None)
        save()

    os.environ.pop(runtime_config.CUSTOM_REDIS_URL, None)
    os.environ.pop(runtime_config.CUSTOM_REDIS_TOKEN, None)
    os.environ[runtime_config.CUSTOM_DB_URL] = spec["uri"]
    runtime_config.mark((runtime_config.CUSTOM_DB_URL,))
    runtime_config.invalidate()
    rebuild_store()                 # copies the live group/merchant state first
    refresh_state()
    _db_probe["at"] = 0.0
    return True, "Custom database connected and selected."


def use_deployment_database() -> tuple[bool, str]:
    """Remove the Telegram-selected DB after verifying the fallback store."""
    import runtime_config

    custom = storage.custom_database_spec()          # any type chosen in Telegram
    custom_rest = storage.custom_redis_config()
    if custom is None and custom_rest is None:
        return False, "No custom database is selected."

    # Build and probe the backend the bot will fall back to, with Telegram's
    # override temporarily hidden. This avoids switching into an empty/broken
    # store and keeps Vercel on persistent storage.
    names = storage.CUSTOM_REDIS_ENV_PAIR + (storage.CUSTOM_DB_ENV,)
    previous = {name: os.environ.pop(name, None) for name in names}
    try:
        fallback = storage.build_store(BASE_DIR)
        healthy, detail = probe_store(fallback, timeout=6.0)
    finally:
        for name, value in previous.items():
            if value is not None:
                os.environ[name] = value
    if on_vercel() and not database_connected(fallback):
        return False, ("There is no deployment-managed database to go back to, and Vercel "
                       "cannot keep this state in a local file. Keep the custom database "
                       "connected, or connect a KV / Redis store for the deployment (Vercel → "
                       "Storage) and redeploy.")
    if not healthy:
        return False, ("The deployment's default store did not answer — "
                       f"{_brief_detail(detail)}; the custom database is still active.")

    removed = runtime_config.remove(names=names, base_dir=BASE_DIR)
    if not removed:
        return False, "I could not remove the saved custom credentials; the current store was left unchanged."
    remaining = runtime_config.load(BASE_DIR)
    # Remove the backup copy as well; the database state itself is preserved.
    try:
        if custom is not None:
            from database_adapters import build_store as build_database
            build_database(custom, key=runtime_config.config_key()).save(remaining)
        else:
            storage.RedisStore(custom_rest[0], custom_rest[1],
                               key=runtime_config.config_key()).save(remaining)
    except Exception as exc:                           # pragma: no cover - defensive
        log.warning("Could not clear the custom database config replica: %s", exc)

    for name in names:
        os.environ.pop(name, None)
    runtime_config.invalidate()
    rebuild_store()                 # copies the live state into the verified fallback
    refresh_state()
    _db_probe["at"] = 0.0
    return True, "Returned to the deployment's default database."


def database_text():
    """Where state lives and how an admin switches to a custom database."""
    persistent = db_is_persistent()
    custom = storage.custom_redis_config() is not None
    custom_kind = storage.custom_database_kind()
    from database_adapters import KIND_LABELS
    if persistent:
        state_block = (
            "✅ The group, merchants, settings and prices are stored in this shared database, "
            "so they survive restarts and extra instances.\n\n"
            + (f"A <b>custom {KIND_LABELS.get(custom_kind, custom_kind)} database</b> selected "
               "in Telegram is active. Its password (if any) is never shown. Use the buttons "
               "below to replace it or return to the deployment's database."
               if custom_kind else
               "A <b>custom Redis-compatible REST database</b> selected in Telegram is active. "
               "Its token is never shown. Use the buttons below to replace it or return to the "
               "deployment's database."
               if custom else
               "The deployment's default database is active. Use the button below to switch to "
               "a custom database.")
        )
    elif on_vercel():
        # The bot is *allowed* to run without a database — that is the point of
        # the button below — but nothing it cannot remember may look healthy.
        state_block = (
            "⚠️ <b>No database connected</b> — the bot runs, but this deployment cannot "
            "remember: Vercel instances do not share local files, so a restart or another "
            "instance forgets the group, the merchants and the prices.\n\n"
            "Use <b>Add / change database</b> below to connect any database type right here — "
            "MySQL / MariaDB, PostgreSQL, MongoDB, Redis, SQLite, or a Redis-compatible REST "
            "endpoint (Upstash / Vercel KV). The connection is tested, the current group and "
            "merchants are carried over, and the bot keeps the details in a pinned message of "
            "this chat so it reconnects by itself after a restart. Connecting a KV / Redis store "
            "in the deployment's Storage or environment settings works too, and is preferred for "
            "heavy use."
        )
    else:
        state_block = (
            "⚠️ The bot is using a local file, so another instance or a reinstalled host will "
            "not share its state.\n\n"
            "Use <b>Add / change database</b> below to switch to any database type — MySQL / "
            "MariaDB, PostgreSQL, MongoDB, Redis, SQLite, or a Redis-compatible REST endpoint. "
            "The connection is tested before the bot switches."
        )
    # "configured" is not "answering": load() reports a database that went away
    # exactly like an empty one, so it is probed here instead.
    answers, detail = db_health(force=True) if persistent else (True, "")
    if persistent and not answers:
        label = "NOT answering ⚠️"
        outage = (f"\n\n🚨 <b>Configured, but not answering</b> — {html_escape(_brief_detail(detail))}\n"
                  "The bot may forget state until the store responds. Use the buttons below to "
                  "switch to another database. On Vercel, a broken bootstrap store must first "
                  "be restored in the deployment environment so Telegram updates can reach the bot.")
    else:
        label = "connected ✅" if persistent else "NOT connected ⚠️"
        outage = ""
    # Where the *settings* live is a separate question from where the state
    # lives: on a host without a disk the bot keeps the first in a pinned
    # message of this chat, which is what lets the second be connected here.
    settings_note = ""
    if settings_in_chat():
        reachable, where = verify_pinned_settings()
        settings_note = (
            "\n\n📌 Saved settings (bot token, admin ids, asset) are kept in a pinned message "
            "of this chat, so this deployment finds them again after a restart — database "
            "credentials entered here are kept there too."
            if reachable else
            f"\n\n⚠️ The pinned settings copy cannot be read back ({html_escape(where)}): this "
            "deployment may forget its settings when it is recycled. Setting KV_REST_API_URL + "
            "KV_REST_API_TOKEN (or BOT_TOKEN + ADMIN_IDS) in the deployment environment makes "
            "them permanent.")
    return (
        f"🗄 <b>Database — state storage</b>\n\n"
        f"Current store: <code>{html_escape(STORE.describe())}</code>\n"
        f"Shared database: <b>{label}</b>\n\n"
        f"{state_block}{settings_note}{outage}\n\n"
        "💡 Connect any database by pasting it into this chat: a connection URI "
        "(<code>mysql://…</code>, <code>postgres://…</code>, <code>mongodb://…</code>, "
        "<code>redis://…</code>, <code>sqlite://…</code>), a .db file path, or the whole "
        "two-line pair a provider hands out — <code>UPSTASH_REDIS_REST_URL=\"…\"</code> and "
        "<code>UPSTASH_REDIS_REST_TOKEN=\"…\"</code> — tested before anything is switched."
    )

def group_label():
    if not state["group"]: return None
    t = state.get("group_title")
    return f"{t} ({state['group']})" if t else str(state["group"])

def channel_label():
    if not state["channel"]: return None
    t = state.get("channel_title")
    return f"{t} ({state['channel']})" if t else str(state["channel"])

def panel_text():
    g = group_label() or "not set — tap 👥 Set group below"
    s = get_settings()
    liq = "ON" if s.get("show_liquidity") else "OFF"
    btns = "ON" if s.get("show_buttons") else "OFF"
    autodel = "ON" if s.get("auto_delete") else "OFF"
    joinleft = "ON" if s.get("delete_join_left", True) else "OFF"
    cleanup = f"ON — {cleanup_summary()}" if cleanup_enabled() else "OFF"
    header = s.get("custom_header") or "(default)"
    body = s.get("custom_body") or "(default)"
    footer = s.get("custom_footer") or "(none)"
    header_short = (header[:60] + "…") if len(header) > 60 else header
    body_short = (body[:60] + "…") if len(body) > 60 else body
    footer_short = (footer[:60] + "…") if len(footer) > 60 else footer
    last_msg = f"Last msg: {state.get('last_msg_id')}" if state.get('last_msg_id') else "No group msg yet"
    pending = len([r for r in pending_captchas().values() if not r.get("locked")])
    locked = len([r for r in pending_captchas().values() if r.get("locked")])
    # 🕒 On Vercel a cron — not the bot's own JobQueue — posts the prices, and on
    # the free plan it runs once a day. Saying when it last ran is what keeps a
    # quiet group from looking like a dead bot.
    cron_line = ""
    if on_vercel():
        tick = state.get("tick") if isinstance(state.get("tick"), dict) else {}
        at = int(tick.get("at") or 0)
        if at:
            age = max(0, int(time.time()) - at)
            cron_line = (f"🕒 Cron: last run {short_age(age)} ago · "
                         f"{int(tick.get('count') or 0)} runs"
                         + (" — the free plan runs it once a day (VERCEL.md §5: "
                            "a 5-minute cadence is possible)" if age > 5400 else ""))
        else:
            cron_line = ("🕒 Cron: not run yet — it is what posts the prices; the free plan "
                         "runs it once a day (VERCEL.md §5 shows a 5-minute option)")
        cron_line += "\n"
    return (
        f"🤖 <b>P2P Price Bot</b>\n"
        f"Group: <code>{g}</code>\n"
        f"Channel: <code>{channel_label() or 'not set — tap 📢 Set channel'}</code>\n"
        f"Merchants: {len(state['merchants'])} · Pair: {ASSET}/{FIAT} · every {INTERVAL}s\n"
        f"{cron_line}"
        f"🗄 Database: <b>{'connected ✅' if db_is_persistent() else 'NOT connected ⚠️'}</b>"
        f"{'' if db_is_persistent() else ' — the bot runs, but cannot remember until one is connected: tap 🗄 Manage database (or /database)'}\n"
        f"💧 Liquidity: <b>{liq}</b> · 🔘 Buttons: <b>{btns}</b> · 🗑 AutoDel: <b>{autodel}</b>\n"
        f"🔄 Btn order: <b>{order_label()}</b> · 🎯 Links: <b>{'EXACT AD' if link_mode() == 'ad' else 'PROFILE'}</b>\n"
        f"🧹 Group cleanup: <b>{html_escape(cleanup)}</b> · 🚪 Join/Left: <b>{joinleft}</b>\n"
        f"📤 Auto-forward: <b>{forward_label()}</b> · ↪️ Channel → group: "
        f"<b>{'ON' if channel_to_group_enabled() else 'OFF'}</b> "
        f"(from <b>{html_escape(forward_source_summary())}</b>) · 🛡 Verification: "
        f"<b>{'ON' if captcha_enabled() else 'OFF'}</b>"
        f"{f' ({pending} waiting' + (f', {locked} for you' if locked else '') + ')' if pending or locked else ''}"
        f" · 🚪 Join check: <b>{'ON' if join_check_enabled() else 'OFF'}</b>"
        f"{f' ({join_verified_count()} verified)' if join_verified_count() else ''}\n"
        f"📝 Header: <code>{header_short}</code>\n"
        f"📝 Body: <code>{body_short}</code>\n"
        f"📝 Footer: <code>{footer_short}</code>\n"
        f"{last_msg}\n\n"
        f"➕ <b>Paste a merchant's public URL here to add it.</b>\n"
        + ("📤 Anything else you send here is reposted to <b>{0}</b> "
           "(📤 Auto-forward in ⚙️ Settings).\n".format(forward_label())
           if forward_target() != "off" else "")
        + "Use ⚙️ Settings to toggle options and 📝 Custom Msg to customize the full post (header, body, footer)."
    )

def settings_text():
    s = get_settings()
    liq = "ON ✅" if s.get("show_liquidity") else "OFF ❌"
    btns = "ON ✅" if s.get("show_buttons") else "OFF ❌"
    autodel = "ON ✅" if s.get("auto_delete") else "OFF ❌"
    joinleft = "ON ✅" if s.get("delete_join_left", True) else "OFF ❌"
    del_hours = s.get("delete_after_hours", 24)
    header = s.get("custom_header") or "<i>(default: 📊 P2P {ASSET}/{FIAT})</i>"
    body = s.get("custom_body") or "<i>(default: exchange · merchant with sell/buy lines)</i>"
    footer = s.get("custom_footer") or "<i>(none)</i>"
    return (
        f"⚙️ <b>Settings</b>\n\n"
        f"💧 Show liquidity amount: <b>{liq}</b>\n"
        f"   When ON, shows available amount next to price.\n\n"
        f"📈 Price movement: <b>{'▲▼ badge ✅' if show_change() else 'badge ❌'}</b>"
        f" · repost on <b>{min_move_label()}</b>\n"
        f"   Each price can show its move since the last post, and a move smaller\n"
        f"   than the minimum can stay out of the group. Tap 📈 Price movement.\n\n"
        f"🔘 Show buttons in group: <b>{btns}</b>\n"
        f"   When ON, group messages include the buttons you have configured.\n"
        f"   Order: <b>{order_label()}</b> — tap 🔘 Manage buttons to add or remove\n"
        f"   buttons, or edit their labels and links.\n\n"
        f"🎯 Buy/Sell buttons & prices open: <b>{'the EXACT ad 🎯' if link_mode() == 'ad' else 'the merchant profile 👤'}</b>\n"
        f"   Toggle it here or with the 🔘 Manage buttons menu; the deep-link\n"
        f"   templates live in 🔗 Ad link templates.\n\n"
        f"🔗 Clickable prices in the post: <b>{'ON ✅' if s.get('price_links', True) else 'OFF ❌'}</b>\n\n"
        f"🖼 Button icons: <b>{len(button_icons())}</b> emoji configured\n"
        f"   Custom emoji images shown before button labels — one entry per emoji,\n"
        f"   so it applies to every button that starts with it.\n\n"
        f"🖼 Post banner: <b>{'set ✅' if post_banner() else 'none ❌'}</b> · "
        f"📐 Full HD: <b>{banner_hd_label()}</b>\n"
        f"   A photo or GIF posted with the prices, which travel in its caption; 📐 keeps a GIF\n"
        f"   at the size it was uploaded at. Tap 🖼 Post banner to change either.\n\n"
        f"🗑 Auto-delete previous message: <b>{autodel}</b>\n"
        f"   When ON, deletes previous price message on refresh/update.\n\n"
        f"⏰ Auto-delete after: <b>{del_hours}h</b>\n"
        f"   Message will be deleted after {del_hours} hours (0 = never).\n\n"
        f"🧹 Group cleanup: <b>{'ON ✅' if cleanup_enabled() else 'OFF ❌'}</b> — "
        f"<b>{html_escape(cleanup_summary())}</b>\n"
        f"   Removes the useless messages in the group, so the price post stays the\n"
        f"   last thing anybody reads. Tap 🧹 Group cleanup to pick the rules.\n\n"
        f"🚪 Delete Join/Left messages: <b>{joinleft}</b>\n"
        f"   When ON, the bot deletes Telegram's \"user joined the group\" and\n"
        f"   \"user left the group\" service messages in your group.\n"
        f"   The other rules — 🧾 service notices, 🔗 links, 🖼 media, ↩️ forwards,\n"
        f"   ⌨️ commands and 🔇 strict \"members post nothing\" — are switched on in\n"
        f"   🧹 Group cleanup, which is also the master switch for this one.\n"
        f"   Never removed: the bot's own posts, your messages, the other bot admins'\n"
        f"   and the group administrators', or a new member answering the 🛡 check.\n"
        f"   After a removal: <b>{CLEANUP_NOTIFY_TITLES[cleanup_notify_mode()]}</b>\n"
        f"   ⚠️ Bot must be a group admin with 'Delete messages' permission.\n\n"
        f"📢 Channel: <b>{html_escape(channel_label() or 'not set')}</b>\n"
        f"   The price post also goes to a channel when one is set — the group and\n"
        f"   the channel each keep their own last message and auto-delete.\n"
        f"   📢 Set channel lists the channels the bot has joined (public and private) to pick\n"
        f"   from, takes a link (<code>t.me/name</code>, <code>@name</code>, <code>t.me/+hash</code>,\n"
        f"   a private <code>t.me/c/…</code> link or a <code>-100…</code> id), and still offers the\n"
        f"   📲 deep link that adds the bot with the rights it needs.\n\n"
        f"📤 Auto-forward: <b>{forward_label()}</b>\n"
        f"   Anything you send here (text, photo, video, sticker, file…) is reposted\n"
        f"   to that chat, with a 🗑 Undo button. Tap it to cycle:\n"
        f"   GROUP → CHANNEL → GROUP + CHANNEL → OFF.\n\n"
        f"↪️ Channel → group: <b>{'ON ✅' if channel_to_group_enabled() else 'OFF ❌'}</b>\n"
        f"   Forwarding from: <b>{html_escape(forward_source_summary())}</b>\n"
        f"   New posts in the selected channel(s)/group(s) are forwarded into the group,\n"
        f"   each topped with the source chat's name (📢 <b>Channel</b>).\n"
        f"   With nothing selected, the configured channel is relayed.\n"
        f"   The bot must be an admin in the source chat and able to send messages in the\n"
        f"   group. Tap ↪️ Forward from to pick the chats — or send a chat's link\n"
        f"   (t.me/name, @name) here, or forward a post from a private channel.\n\n"
        f"🛡 Anti-scam verification: <b>{'ON ✅' if captcha_enabled() else 'OFF ❌'}</b>\n"
        f"   New members must type a random word before they can post links or media\n"
        f"   ({captcha_attempts()} attempts, {captcha_timeout()} min, then "
        f"{CAPTCHA_ACTION_TITLES[captcha_action()]}).\n"
        f"   Tap 🛡 Anti-scam to change it and to write your own challenge message.\n\n"
        f"🚪 Join check: <b>{'ON ✅' if join_check_enabled() else 'OFF ❌'}</b> — "
        f"<b>{JOIN_KIND_SHORT[join_check_kind()]}</b>\n"
        f"   A stranger who opens the bot in a private chat is asked one short question;\n"
        f"   answer it and the bot sends the links to your channel and group. The question\n"
        f"   returns on every /start until it is answered ({join_check_attempts()} tries,\n"
        f"   {join_check_timeout()} min, then a cooldown). Tap 🚪 Join check to change it.\n\n"
        f"🗄 Database (state store): <b>{'connected ✅' if db_is_persistent() else 'NOT connected ⚠️'}</b>\n"
        f"   <code>{html_escape(STORE.describe())}</code>\n"
        f"   Tap 🗄 Database to check the store or configure a custom Redis REST endpoint.\n\n"
        f"📝 Custom Header:\n{header}\n\n"
        f"📝 Custom Body (per merchant):\n{body}\n\n"
        f"📝 Custom Footer:\n{footer}\n\n"
        f"Header/Footer placeholders: <code>{{ASSET}}</code>, <code>{{FIAT}}</code>, <code>{{PAIR}}</code>\n"
        f"Body placeholders: <code>{{ICON}}</code> <code>{{EXCHANGE}}</code> <code>{{NICK}}</code> <code>{{SELL}}</code> <code>{{BUY}}</code> "
        f"<code>{{SELL_AMOUNT}}</code> <code>{{BUY_AMOUNT}}</code> <code>{{LINK}}</code> <code>{{URL}}</code> <code>{{ERROR}}</code> and header ones.\n"
        f"Ad-link placeholders: <code>{{SELL_URL}}</code> <code>{{BUY_URL}}</code> <code>{{SELL_AD_ID}}</code> <code>{{BUY_AD_ID}}</code> "
        f"<code>{{SELL_LINK}}</code> <code>{{BUY_LINK}}</code>.\n"
        f"HTML allowed: &lt;b&gt;, &lt;i&gt;, &lt;code&gt;, &lt;a&gt; etc."
    )

def html_escape(t: str) -> str:
    return (t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def buttons_menu_text():
    s = get_settings()
    on = "ON ✅" if s.get("show_buttons") else "OFF ❌"
    buy_tpl = s.get("btn_buy_label") or DEFAULT_BUY_LABEL
    sell_tpl = s.get("btn_sell_label") or DEFAULT_SELL_LABEL
    default_url = "(merchant profile URL)" if link_mode() == "profile" else "(ad link template)"
    buy_url = s.get("btn_buy_url") or default_url
    sell_url = s.get("btn_sell_url") or default_url
    order_txt = "🟢 <b>BUY left</b> · 🔴 <b>SELL right</b>" if buttons_order() == "buy_sell" else "🔴 <b>SELL left</b> · 🟢 <b>BUY right</b>"
    labels = {"buy": buy_tpl, "sell": sell_tpl}
    sides = ("buy", "sell") if buttons_order() == "buy_sell" else ("sell", "buy")
    preview_labels = [labels[side] for side in sides if builtin_button_enabled(side)]
    preview_labels += [button["label"] for button in extra_buttons()]
    preview_row = "\n".join(" ".join(f"[ {html_escape(label)} ]" for label in preview_labels[i:i + 2])
                            for i in range(0, len(preview_labels), 2))
    if not preview_row:
        preview_row = "<i>No buttons. Restore BUY/SELL or add a custom button.</i>"
    return (
        f"🔘 <b>Buy / Sell buttons &amp; extras</b>\n\n"
        f"These are the inline buttons under the price post in your group.\n\n"
        f"🔘 All buttons: <b>{on}</b>\n"
        f"🟢 BUY: <b>{'included' if builtin_button_enabled('buy') else 'removed'}</b> · "
        f"🔴 SELL: <b>{'included' if builtin_button_enabled('sell') else 'removed'}</b>\n"
        f"🧩 Extra buttons: <b>{len(extra_buttons())}/{MAX_EXTRA_BUTTONS}</b>\n"
        f"🖼 Button icons: <b>{len(button_icons())}</b> emoji · "
        f"🖼 Post banner: <b>{'set ✅' if post_banner() else 'none'}</b>\n"
        f"Use Remove/Restore for BUY or SELL, ➕ Add button for your own link, or\n"
        f"🖼 Button icons to put a custom emoji image in front of any label.\n"
        f"🔄 Buy/Sell order: {order_txt}\n\n"
        f"🟢 <b>BUY label:</b>\n<code>{html_escape(buy_tpl)}</code>\n"
        f"🔴 <b>SELL label:</b>\n<code>{html_escape(sell_tpl)}</code>\n\n"
        f"🔗 BUY link: <code>{html_escape(buy_url)}</code>\n"
        f"🔗 SELL link: <code>{html_escape(sell_url)}</code>\n\n"
        f"🎯 Target: <b>{'the exact ad of the shown price' if link_mode() == 'ad' else 'the merchant profile page'}</b>\n"
        + ("   Each button opens the ad the price was read from "
           "(🟡 Binance = one specific ad, others = market page + ad hint).\n"
           if link_mode() == "ad" else
           "   Both buttons open the merchant's public P2P profile.\n"
           "   Users choose an ad there; no order is placed automatically.\n")
        + "   Custom BUY/SELL links override the selected target.\n\n"
        f"<b>Configured buttons (per merchant, two per row):</b>\n{preview_row}\n\n"
        f"<b>BUY/SELL label placeholders:</b>\n"
        f"<code>{{PRICE}}</code> <code>{{NICK}}</code> <code>{{FULLNICK}}</code> <code>{{EXCHANGE}}</code> "
        f"<code>{{ICON}}</code> <code>{{AMOUNT}}</code> <code>{{ASSET}}</code> <code>{{FIAT}}</code> "
        f"<code>{{PAIR}}</code> <code>{{SIDE}}</code>\n"
        f"Max 60 chars — the nickname is dropped automatically if the label gets too long.\n"
        f"Tap 👁 Preview to see the real buttons."
    )

def custom_menu_text():
    s = get_settings()
    header = s.get("custom_header") or "<i>(default)</i>"
    body = s.get("custom_body") or "<i>(default)</i>"
    footer = s.get("custom_footer") or "<i>(none)</i>"
    return (
        f"📝 <b>Custom Message</b>\n\n"
        f"Customize the full group post. The <b>Header</b> appears once on top, the <b>Body</b> "
        f"is repeated for every merchant, and the <b>Footer</b> appears once at the bottom.\n\n"
        f"🎨 <b>Message templates</b> has ready-made looks — apply one with a single tap and "
        f"edit it afterwards if you want.\n\n"
        f"<b>Current Header:</b>\n{header}\n\n"
        f"<b>Current Body (per merchant):</b>\n{body}\n\n"
        f"<b>Current Footer:</b>\n{footer}\n\n"
        f"Tap Edit to change. You can use:\n"
        f"• <code>{{ASSET}}</code> / <code>{{FIAT}}</code> / <code>{{PAIR}}</code>\n"
        f"• Body only: <code>{{ICON}}</code> <code>{{EXCHANGE}}</code> <code>{{NICK}}</code> <code>{{SELL}}</code> <code>{{BUY}}</code> "
        f"<code>{{SELL_AMOUNT}}</code> <code>{{BUY_AMOUNT}}</code> <code>{{LINK}}</code> <code>{{URL}}</code> <code>{{ERROR}}</code>\n"
        f"• HTML formatting, new lines supported\n"
        f"• Send /cancel to abort editing\n\n"
        f"Example header:\n<code>📊 P2P {{ASSET}}/{{FIAT}} - Best Rates 🔥</code>\n"
        f"Example body:\n<code>{{ICON}} {{NICK}} — Sell: {{SELL}} | Buy: {{BUY}} {{FIAT}}</code>\n"
        f"Example footer:\n<code>⚡️ Updated every {INTERVAL}s | Contact @youradmin</code>"
    )

def _set_group(chat):
    # 🗂 the chat the bot was just pointed at joins the pick-list (saved below)
    remember_known_chat(chat, member=True, save_now=False)
    state["group"] = chat.id
    state["group_title"] = chat.title or ""
    state["last"] = {}  # force a fresh post to the new group
    save()

def _set_channel(chat):
    remember_known_chat(chat, member=True, save_now=False)
    state["channel"] = chat.id
    state["channel_title"] = chat.title or ""
    state["channel_last"] = {}  # only the channel has to be posted to again
    save()

def _set_destination(kind: str, chat) -> bool:
    """Register a group or a channel; False when it was already the current one."""
    if chat_of(kind) == chat.id:
        return False
    (_set_group if kind == "group" else _set_channel)(chat)
    return True

def trusted(u) -> bool:
    """Only bot admins may drive the bot — but a channel post has no sender.

    Telegram (and PTB) report no ``from_user`` for channel posts, so a command
    typed inside a channel cannot be attributed to anybody.  Only channel admins
    can post there in the first place, which is the same level of trust.
    """
    user = u.effective_user
    return True if user is None else user.id in ADMINS

async def notify_admins(bot, text, reply_markup=None):
    for a in ADMINS:
        try:
            await bot.send_message(a, text, parse_mode="HTML",
                                   reply_markup=panel() if reply_markup is None else reply_markup)
        except Exception: pass

async def start(u: Update, c: ContextTypes.DEFAULT_TYPE):
    chat = u.effective_chat
    if chat.type in ("group", "supergroup", "channel"):
        wanted = {"group": "setgroup", "supergroup": "setgroup", "channel": "setchannel"}[chat.type]
        action = c.args[0] if c.args else None
        if action not in SETUP_ACTIONS:
            return
        if not trusted(u): return
        # …?startgroup=forwardfrom / …?startchannel=forwardfrom — the deep links
        # behind the ↪️ Forward-from menu: add the bot here *and* relay from here.
        if action == "forwardfrom":
            await register_forward_source(u, c, chat)
            return
        if action != wanted:
            return
        kind = "channel" if chat.type == "channel" else "group"
        _set_destination(kind, chat)
        # a channel post has no message to reply to — sending is enough there
        if u.effective_message:
            await u.effective_message.reply_text(
                f"✅ <b>{chat.title}</b> will receive price updates.", parse_mode="HTML")
        await notify_admins(c.bot, f"✅ {'Channel' if kind == 'channel' else 'Group'} set to "
                                   f"<b>{html_escape(chat.title or '')}</b>")
        return
    if is_admin(u):
        remember_private_chat(u)          # where a pinned settings copy would live
        # 🚀 First start: the bot cannot post prices without a destination and a
        # merchant, so until those are done the checklist *is* the start screen —
        # sent on its own, with the panel one tap away behind 🎛 Open panel.
        # Showing the full panel here would bury the two steps that matter (and
        # its Post/Auto buttons cannot run yet anyway).  Only once they are done
        # is the (optional) database asked about, ahead of the panel.
        if not setup_ready():
            return await send_setup_checklist(u)
        await offer_database_setup(u)
        await u.message.reply_html(panel_text(), reply_markup=panel())
    # 🚪 A stranger is not turned away with a bare "not authorised": the join
    # check asks its question (and, once answered, sends the links to the price
    # chats) on every /start until it is answered.
    elif await join_gate(c.bot, chat, u.effective_user):
        return
    elif u.message is not None:
        await u.message.reply_text("⛔ You are not authorized. Ask the bot admin to add your ID.")

async def setgroup(u: Update, c):
    if not is_admin(u): return
    if u.effective_chat.type == "private":
        return await u.message.reply_html("Use the 👥 <b>Set group</b> button, or send /setgroup inside your group.",
                                          reply_markup=panel())
    if u.effective_chat.type == "channel":
        return await u.message.reply_html("This is a channel — use /setchannel (or the 📢 Set channel button).",
                                          reply_markup=panel())
    _set_group(u.effective_chat)
    await u.message.reply_text("✅ This group will receive price updates.")

async def setchannel(u: Update, c):
    """/setchannel — post the prices into this channel as well."""
    chat = u.effective_chat
    if chat.type == "private":
        if not is_admin(u): return
        args = [str(a) for a in (getattr(c, "args", None) or [])]
        if args:                    # /setchannel t.me/name — a channel named by its link
            return await set_channel_by_reference(u, c, " ".join(args))
        return await u.message.reply_html(
            "📢 <b>Set channel</b>\n\nPick one of the channels the bot has joined below, send "
            "its <b>link</b> (<code>/setchannel t.me/name</code> works too — a private channel's "
            "<code>t.me/c/…</code> link or <code>-100…</code> id as well), or let Telegram add "
            "the bot with 📲.",
            reply_markup=channel_menu_kb())
    if chat.type != "channel":
        return await u.message.reply_text("This chat is not a channel — use /setgroup here.")
    if not trusted(u):
        return
    _set_channel(chat)
    try:
        await u.effective_message.reply_text("✅ This channel will receive price updates.")
    except Exception:
        pass
    await notify_admins(c.bot, f"✅ Channel set to <b>{html_escape(chat.title or '')}</b>")

async def answer_in_source(u, c, text: str) -> None:
    """Reply inside a ↪️ source chat — and never relay that reply to the group."""
    chat, msg = u.effective_chat, message_of(u)
    try:
        sent = (await msg.reply_html(text) if getattr(msg, "reply_html", None)
                else await c.bot.send_message(chat.id, text, parse_mode="HTML"))
    except Exception as e:                     # no posting rights, chat gone, …
        log.debug("Could not answer in chat %s: %s", chat.id, e)
        return
    remember_own_message(chat.id, getattr(sent, "message_id", None))

async def register_forward_source(u, c, chat) -> bool:
    """↪️ Select this channel/group as a chat the bot forwards *from*."""
    if chat.type not in FORWARD_SOURCE_TYPES:
        await answer_in_source(u, c, "⚠️ Only a channel or a group can be a forward source.")
        return False
    if not state.get("group"):
        await answer_in_source(u, c, "⚠️ Set the destination group first — 👥 <b>Set group</b> "
                                     "in the bot, or /setgroup inside that group.")
        return False
    if chat.id == state["group"]:
        await answer_in_source(u, c, "⚠️ This is the group messages are forwarded <b>into</b> — "
                                     "choose another channel or group.")
        return False
    if source_selected(chat.id):
        await answer_in_source(u, c, f"ℹ️ Already forwarding from <b>{html_escape(chat.title or '')}</b>.")
        return False
    # 🗂 the chat joins the pick-list with its username before the source is stored
    remember_known_chat(chat, member=True, save_now=False)
    if not add_forward_source(chat.id, chat.title, chat.type):
        await answer_in_source(u, c, f"⚠️ The limit of {MAX_FORWARD_SOURCES} forward sources is "
                                     "reached — remove one in ⚙️ Settings → ↪️ Forward from.")
        return False
    turned_on = ""
    if not channel_to_group_enabled():        # selecting a source means "use it"
        state["settings"]["channel_to_group"] = True
        save()
        turned_on = "\n↪️ Forwarding was OFF — it is ON now."
    where = html_escape(group_label() or str(state["group"]))
    await answer_in_source(u, c, f"✅ New messages in <b>{html_escape(chat.title or str(chat.id))}</b> "
                                 f"are forwarded to <b>{where}</b>.{turned_on}")
    await notify_admins(c.bot, f"✅ ↪️ Forwarding from <b>{html_escape(chat.title or str(chat.id))}</b> "
                               f"({chat.type}) into <b>{where}</b>.",
                       reply_markup=forward_sources_kb())
    return True

async def forwardfrom(u: Update, c):
    """/forwardfrom — forward this channel's/group's messages into the group."""
    chat = u.effective_chat
    if chat.type == "private":
        if not is_admin(u): return
        return await u.message.reply_html(
            "↪️ <b>Forward from</b>\n\nSend /forwardfrom inside the channel or group whose "
            "messages should reach your group (/stopforward removes it again), or use the "
            "buttons below.\n\n"
            "You can also send the chat's <b>link</b> here (<code>t.me/name</code>, "
            "<code>@name</code>, <code>t.me/+invite</code>) — or <b>forward</b> a post from a "
            "channel that has no public link — and confirm the ➕ the bot answers with.",
            reply_markup=forward_sources_kb())
    if not trusted(u): return
    await register_forward_source(u, c, chat)

async def stopforward(u: Update, c):
    """/stopforward — this chat is no longer forwarded into the group."""
    chat = u.effective_chat
    if chat.type == "private":
        if not is_admin(u): return
        return await u.message.reply_html(
            "↪️ Send /stopforward inside the channel or group that should no longer be "
            "forwarded, or tap it in the list below.", reply_markup=forward_sources_kb())
    if not trusted(u): return
    if not remove_forward_source(chat.id):
        return await answer_in_source(u, c, "ℹ️ This chat was not selected as a forward source.")
    await answer_in_source(u, c, f"🗑 Stopped forwarding <b>{html_escape(chat.title or str(chat.id))}</b> "
                                 "into the group.")
    await notify_admins(c.bot, f"🗑 ↪️ No longer forwarding from "
                               f"<b>{html_escape(chat.title or str(chat.id))}</b>.",
                       reply_markup=forward_sources_kb())

async def on_my_chat_member(u: Update, c):
    m = u.my_chat_member
    chat = m.chat
    if chat.type not in ("group", "supergroup", "channel"): return
    kind = "channel" if chat.type == "channel" else "group"
    was, now = m.old_chat_member.status, m.new_chat_member.status
    joined = was in ("left", "kicked") and now in ("member", "administrator")
    # 🗂 every chat the bot is added to joins the pick-list — public or private,
    # whoever added it — and leaves it again when the bot is removed.
    if now in ("member", "restricted", "administrator", "creator"):
        remember_known_chat(chat, member=True, admin=now in ("administrator", "creator"))
    elif now in ("left", "kicked"):
        forget_known_chat(chat.id)
    if joined and m.from_user and m.from_user.id in ADMINS and _set_destination(kind, chat):
        try:
            sent = await c.bot.send_message(chat.id, f"✅ <b>{chat.title}</b> will receive price updates.", parse_mode="HTML")
            # the chat may be a ↪️ source as well — never relay the bot's own hello
            remember_own_message(chat.id, getattr(sent, "message_id", None))
        except Exception: pass
        await notify_admins(c.bot, f"✅ {'Channel' if kind == 'channel' else 'Group'} set to "
                                   f"<b>{html_escape(chat.title or '')}</b>")
    elif now in ("left", "kicked"):
        was_source = source_selected(chat.id)
        if was_source:
            remove_forward_source(chat.id)     # the bot cannot read that chat any more
        if chat_of(kind) == chat.id:
            unset_destination(kind, chat.id)
            await notify_admins(c.bot, f"⚠️ Bot was removed from <b>{html_escape(chat.title or '')}</b> "
                                       f"— {kind} unset.")
        elif was_source:
            await notify_admins(c.bot, f"⚠️ Bot was removed from <b>{html_escape(chat.title or '')}</b> "
                                       f"— no longer forwarded into the group.",
                                reply_markup=forward_sources_kb())


# ── 🛡 anti-scam verification ───────────────────────────────────────────────
def forget_captchas(chat_id=None, user_id=None) -> int:
    """Drop pending/failed records — of one chat, one member, or all of them."""
    records = pending_captchas()
    if chat_id is None and user_id is None:
        removed = len(records)
        state["captcha"] = {}
        return removed
    prefix = f"{int(chat_id)}:" if chat_id is not None else ""
    keys = [key for key in records
            if key.startswith(prefix) and (user_id is None or key == captcha_key(chat_id, user_id))]
    for key in keys:
        records.pop(key, None)
    return len(keys)

async def _safe(coroutine, *args, **kwargs):
    """One Telegram call that must never take the bot down with it."""
    try:
        return await coroutine(*args, **kwargs)
    except Exception as e:
        log.debug("Anti-scam call failed: %s", e)
        return None

async def captcha_challenge(bot, chat, user) -> bool:
    """Mute a new member and ask them for a word.  True = a challenge is pending."""
    if getattr(user, "is_bot", False) or user.id in ADMINS:
        return False
    word = new_captcha_word()
    try:
        # text-only: everything a scammer posts (links, media, stickers) is off
        await bot.restrict_chat_member(chat.id, user.id, PENDING_PERMISSIONS)
    except Exception as e:
        log.warning("Cannot restrict %s in %s (%s) — make the bot an admin with "
                    "'Restrict members'; skipping the anti-scam check for them", user.id, chat.id, e)
        return False
    name = getattr(user, "full_name", None) or getattr(user, "first_name", None) or str(user.id)
    # a re-join while a challenge is still open replaces it (and its message)
    previous = pending_captcha(chat.id, user.id)
    if previous:
        await _safe(bot.delete_message, chat.id, previous.get("msg_id"))
    text = render_captcha(captcha_message(), word=word, name=name, user_id=user.id,
                          group=chat.title or "", minutes=captcha_timeout(),
                          left=captcha_attempts())
    record = {"word": word, "tries": 0, "name": name, "chat_title": chat.title or "",
              "expires": int(time.time()) + captcha_timeout() * 60, "msg_id": None}
    try:
        sent = await bot.send_message(chat.id, text, parse_mode="HTML",
                                      disable_web_page_preview=True)
        record["msg_id"] = sent.message_id
    except Exception as e:
        log.warning("Could not send the anti-scam challenge in %s: %s", chat.id, e)
        await _safe(bot.restrict_chat_member, chat.id, user.id, MEMBER_PERMISSIONS)
        return False
    state.setdefault("captcha", {})[captcha_key(chat.id, user.id)] = record
    save()
    log.info("Anti-scam challenge sent to %s (%s) in %s", name, user.id, chat.id)
    return True

async def captcha_pass(bot, chat, user, record, message=None):
    """Correct word: unmute, clean up the challenge, welcome the member."""
    key = captcha_key(chat.id, user.id)
    state.get("captcha", {}).pop(key, None)
    await _safe(bot.restrict_chat_member, chat.id, user.id, MEMBER_PERMISSIONS)
    await _safe(bot.delete_message, chat.id, record.get("msg_id"))
    if message is not None:
        await _safe(message.delete)
    note = await _safe(bot.send_message, chat.id,
                       f"✅ <b>{html_escape(record.get('name') or 'Welcome')}</b> verified — "
                       f"welcome to {html_escape(record.get('chat_title') or 'the group')}!",
                       parse_mode="HTML")
    save()
    log.info("%s (%s) passed the anti-scam check in %s", record.get("name"), user.id, chat.id)
    return note

async def captcha_lock(bot, chat_id, user_id, reason: str):
    """Out of attempts or out of time — apply what the admin configured."""
    record = pending_captcha(chat_id, user_id)
    if not record or record.get("locked"):
        return False
    record["locked"] = True
    record["locked_at"] = int(time.time())
    record["reason"] = reason
    action = captcha_action()
    if action == "kick":
        await _safe(bot.ban_chat_member, chat_id, user_id)
        await _safe(bot.unban_chat_member, chat_id, user_id)
    elif action == "ban":
        await _safe(bot.ban_chat_member, chat_id, user_id)
    else:
        await _safe(bot.restrict_chat_member, chat_id, user_id, MUTED_PERMISSIONS)
    # replace the challenge with a short notice, so the group sees what happens
    await _safe(bot.delete_message, chat_id, record.get("msg_id"))
    record["msg_id"] = None
    await notify_admins(bot, captcha_lock_text(record, chat_id, user_id),
                        reply_markup=captcha_decision_kb(chat_id, user_id))
    save()
    log.info("Anti-scam check failed for %s (%s) in %s: %s → %s",
             record.get("name"), user_id, chat_id, reason, action)
    return True

def captcha_lock_text(record: dict, chat_id, user_id) -> str:
    name = html_escape(record.get("name") or "A new member")
    where = html_escape(record.get("chat_title") or f"chat {chat_id}")
    why = ("ran out of attempts" if record.get("reason") == "attempts"
           else f"did not answer within {captcha_timeout()} minutes")
    action = CAPTCHA_ACTION_TITLES[captcha_action()]
    decision = ("They are <b>muted</b> in the group until you decide."
                if captcha_action() == "restrict" else f"Action taken: <b>{action}</b>.")
    return (f"🛡 <b>Anti-scam: {name}</b> {why} in <b>{where}</b>.\n\n"
            f"{decision}\n"
            f"{'Approve' if captcha_action() == 'restrict' else 'Unban'} them only if you "
            f"are sure they are a real user.")

def captcha_decision_kb(chat_id, user_id):
    approve = "✅ Approve" if captcha_action() == "restrict" else "✅ Unban"
    return KB([[B(approve, callback_data=f"cap_approve:{chat_id}:{user_id}"),
                B("🚫 Kick", callback_data=f"cap_kick:{chat_id}:{user_id}")]])

async def captcha_approve(bot, chat_id, user_id) -> str:
    """Admin says yes: full member rights again."""
    record = pending_captcha(chat_id, user_id) or {}
    if captcha_action() == "ban":
        await _safe(bot.unban_chat_member, chat_id, user_id)
    await _safe(bot.restrict_chat_member, chat_id, user_id, MEMBER_PERMISSIONS)
    await _safe(bot.delete_message, chat_id, record.get("msg_id"))
    forget_captchas(chat_id, user_id)
    save()
    return html_escape(record.get("name") or "The member")

async def captcha_kick(bot, chat_id, user_id) -> str:
    """Admin says no: remove them from the group (they may rejoin)."""
    record = pending_captcha(chat_id, user_id) or {}
    await _safe(bot.delete_message, chat_id, record.get("msg_id"))
    await _safe(bot.ban_chat_member, chat_id, user_id)
    await _safe(bot.unban_chat_member, chat_id, user_id)
    forget_captchas(chat_id, user_id)
    save()
    return html_escape(record.get("name") or "The member")

async def captcha_fail_attempt(bot, chat, user, record, message) -> bool:
    """A wrong word: delete it, count it, lock the member when they run out."""
    record["tries"] = int(record.get("tries") or 0) + 1
    if message is not None:
        await _safe(message.delete)          # a scammer's message never stays up
    left = captcha_attempts() - record["tries"]
    if left <= 0:
        await captcha_lock(bot, chat.id, user.id, "attempts")
        return True
    save()
    # refresh the challenge so the member knows how many tries are left
    try:
        await bot.edit_message_text(
            render_captcha(captcha_message(), word=record["word"],
                           name=record.get("name") or "", user_id=user.id,
                           group=record.get("chat_title") or "",
                           minutes=captcha_timeout(), left=left),
            chat_id=chat.id, message_id=record.get("msg_id"), parse_mode="HTML",
            disable_web_page_preview=True)
    except Exception as e:
        log.debug("Could not refresh the challenge in %s: %s", chat.id, e)
    return False

async def sweep_captcha(bot) -> int:
    """Expire timed-out challenges and forget ancient ones (no JobQueue needed)."""
    now, changed, locked = int(time.time()), False, 0
    for key, record in list(pending_captchas().items()):
        if not isinstance(record, dict):                       # pragma: no cover - load() cleans
            state["captcha"].pop(key, None); changed = True; continue
        age = now - int(record.get("locked_at") or record.get("expires") or now)
        if record.get("locked"):
            if age > CAPTCHA_LOCK_TTL:
                state["captcha"].pop(key, None); changed = True
            continue
        if now < int(record.get("expires") or 0):
            continue
        try:
            chat_id, user_id = (int(part) for part in key.split(":", 1))
        except ValueError:                                     # pragma: no cover - defensive
            state["captcha"].pop(key, None); changed = True; continue
        if await captcha_lock(bot, chat_id, user_id, "timeout"):
            locked += 1
        changed = True
    if changed:
        save()
    return locked


# ── 🚪 join check: the question a stranger answers before the bot opens ──────
def join_user_name(user) -> str:
    return (getattr(user, "full_name", None) or getattr(user, "first_name", None)
            or str(getattr(user, "id", "")) or "")


async def ask_join_question(bot, chat, user) -> dict | None:
    """Ask (or re-ask) the join question; ``None`` when a cooldown is running.

    A new question replaces the previous one, so the private chat never fills
    up with abandoned questions — exactly one is on screen at a time.
    """
    user_id = getattr(user, "id", None)
    if not user_id or chat is None:
        return None
    previous = join_challenge(user_id)
    if join_cooldown_left(previous):
        await _safe(bot.send_message, chat.id, join_locked_text(previous), parse_mode="HTML")
        return None
    name = join_user_name(user)
    question, answer = join_question()
    record = {"kind": join_check_kind(), "question": question, "answer": answer,
              "name": name, "tries": 0, "at": int(time.time()),
              "expires": int(time.time()) + join_check_timeout() * 60,
              "msg_id": None, "locked_until": 0}
    if previous:
        await _safe(bot.delete_message, chat.id, previous.get("msg_id"))
    records = dict(join_challenges())
    records[str(int(user_id))] = record
    state["join_check"] = records
    try:
        sent = await bot.send_message(chat.id, render_join_question(record, join_check_attempts()),
                                      parse_mode="HTML", disable_web_page_preview=True,
                                      reply_markup=join_question_kb())
        record["msg_id"] = getattr(sent, "message_id", None)
    except Exception as e:
        log.warning("Could not send the join question to %s: %s", user_id, e)
        forget_join_challenge(user_id)
        save()
        return None
    save()
    log.info("🚪 Join question sent to %s (%s)", name, user_id)
    return record


async def send_join_welcome(bot, chat, user) -> None:
    """The verified member's message — with the link to every price chat."""
    rows = await join_link_buttons(bot)
    if chat is None:
        return
    try:
        await bot.send_message(chat.id, join_welcome_text(user), parse_mode="HTML",
                               disable_web_page_preview=True,
                               reply_markup=KB(rows) if rows else None)
    except Exception as e:                 # a broken owner-written HTML must not silence us
        log.warning("Could not send the join welcome to %s: %s", getattr(user, "id", "?"), e)
        try:
            await bot.send_message(chat.id, "✅ Verified — welcome!",
                                   reply_markup=KB(rows) if rows else None)
        except Exception as e2:
            log.debug("Could not send the fallback welcome: %s", e2)


async def join_gate(bot, chat, user) -> bool:
    """🚪 What a stranger gets: a question until they answer it, then the links.

    ``False`` means "not handled" — the check is off, or the user is an admin.
    """
    if not join_check_enabled() or chat is None or user is None:
        return False
    if getattr(user, "is_bot", False) or getattr(user, "id", None) in ADMINS:
        return False
    if join_is_verified(getattr(user, "id", None)):
        await send_join_welcome(bot, chat, user)
        return True
    await ask_join_question(bot, chat, user)
    return True


async def join_pass(bot, chat, user, record, message=None) -> None:
    """The right answer: remember them and hand over the price-chat links."""
    forget_join_challenge(user.id)
    verify_join_user(user.id, record.get("name") or join_user_name(user))
    await _safe(bot.delete_message, chat.id, record.get("msg_id"))
    if message is not None:
        await _safe(message.delete)          # the answer itself has served its purpose
    save()
    log.info("🚪 %s (%s) answered the join question", record.get("name"), user.id)
    await send_join_welcome(bot, chat, user)


async def join_fail(bot, chat, user, record, message=None) -> None:
    """A wrong answer: count it, and start a cooldown when the attempts are gone."""
    record["tries"] = int(record.get("tries") or 0) + 1
    if message is not None:
        await _safe(message.delete)          # the chat stays the check's, not a chat room
    left = join_check_attempts() - record["tries"]
    if left <= 0:
        record["locked_until"] = int(time.time()) + join_lock_minutes() * 60
        await _safe(bot.delete_message, chat.id, record.get("msg_id"))
        record["msg_id"] = None
        save()
        await _safe(bot.send_message, chat.id, join_locked_text(record), parse_mode="HTML")
        log.info("🚪 %s (%s) ran out of join attempts", record.get("name"), user.id)
        return
    save()
    try:                                     # one message: the question, refreshed
        await bot.edit_message_text(render_join_question(record, left), chat_id=chat.id,
                                    message_id=record.get("msg_id"), parse_mode="HTML",
                                    disable_web_page_preview=True,
                                    reply_markup=join_question_kb())
    except Exception as e:
        log.debug("Could not refresh the join question for %s: %s", user.id, e)
    await _safe(bot.send_message, chat.id, f"❌ Not quite — {left} attempt(s) left.")


async def join_answer(u, c) -> bool:
    """A private message from a stranger: the join check owns it. True = handled."""
    chat, user = getattr(u, "effective_chat", None), getattr(u, "effective_user", None)
    if chat is None or user is None or getattr(chat, "type", "") != "private":
        return False
    if getattr(user, "is_bot", False) or user.id in ADMINS:
        return False
    if not join_check_enabled() or getattr(c, "bot", None) is None:
        return False
    if join_is_verified(user.id):
        return True                       # already verified: answer nothing, but consume it
    msg = message_of(u)
    text = (getattr(msg, "text", None) or "").strip()
    record = join_challenge(user.id)
    if record is None:
        await ask_join_question(c.bot, chat, user)      # the state was cleaned, ask again
        return True
    if not text:                          # a photo or sticker is not an answer
        return True
    if join_cooldown_left(record):
        # still waiting out the wrong answers: the question is not on screen, so
        # answering it is not the way back in
        await _safe(c.bot.send_message, chat.id, join_locked_text(record), parse_mode="HTML")
        return True
    if int(record.get("expires") or 0) and int(time.time()) > int(record["expires"]):
        await _safe(c.bot.send_message, chat.id,
                    "⏰ That question expired — here is a new one.", parse_mode="HTML")
        await ask_join_question(c.bot, chat, user)
        return True
    if join_answer_matches(text, record.get("answer")):
        await join_pass(c.bot, chat, user, record, msg)
    else:
        await join_fail(c.bot, chat, user, record, msg)
    return True


async def join_gate_button(u, c) -> None:
    """The join check's own buttons — the only ones a stranger may press."""
    q = u.callback_query
    data = str(getattr(q, "data", "") or "")
    chat, user = getattr(u, "effective_chat", None), getattr(u, "effective_user", None)
    if chat is None or getattr(chat, "type", "") != "private" or user is None \
            or not join_check_enabled() or getattr(c, "bot", None) is None:
        return await q.answer()
    if data == "gate_new":
        if join_is_verified(user.id):
            return await q.answer("✅ You are already verified.", show_alert=True)
        await q.answer("🔄 New question")
        return await ask_join_question(c.bot, chat, user)
    if data == "gate_help":
        return await q.answer("Answer the question above and I will send the links to the "
                              "price channel and group. Ask the owner if you are stuck.",
                              show_alert=True)
    await q.answer()


async def verify_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """/verify — (re)send the join question, or the links once it is answered."""
    chat, user = getattr(u, "effective_chat", None), getattr(u, "effective_user", None)
    if chat is None or getattr(chat, "type", "") != "private" or user is None:
        message = getattr(u, "effective_message", None)
        if message is not None:
            await message.reply_text("Send /verify to me in a private chat.")
        return
    if is_admin(u):                       # the owner gets the settings screen instead
        return await u.effective_message.reply_html(join_check_text(), reply_markup=join_check_kb())
    if not join_check_enabled():
        return await u.effective_message.reply_text(
            "✅ There is nothing to verify — the owner has switched the join check off.")
    await join_gate(c.bot, chat, user)


async def joincheck_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """/joincheck — the 🚪 screen (private chat only)."""
    if not is_admin(u) or getattr(u.effective_chat, "type", "") != "private":
        return
    await u.effective_message.reply_html(join_check_text(), reply_markup=join_check_kb())


async def join_check_preview(u, c) -> None:
    """👁 Show the admin exactly what a stranger receives."""
    user = u.effective_user
    chat = u.effective_chat
    question, answer = join_question()
    record = {"question": question, "name": join_user_name(user) or "there"}
    await _safe(c.bot.send_message, chat.id,
                render_join_question(record, join_check_attempts()), parse_mode="HTML",
                disable_web_page_preview=True, reply_markup=join_question_kb())
    await _safe(c.bot.send_message, chat.id,
                f"👁 <i>Preview — the answer here is <code>{html_escape(answer)}</code>; "
                f"the member types it and gets the welcome below.</i>", parse_mode="HTML")
    rows = await join_link_buttons(c.bot)
    await _safe(c.bot.send_message, chat.id, join_welcome_text(user), parse_mode="HTML",
                disable_web_page_preview=True, reply_markup=KB(rows) if rows else None)


# ── 📤 auto-forward: repost what the admin sends here ───────────────────────
def message_of(u):
    """The message of an update — ``channel_post`` included (via effective_message)."""
    return getattr(u, "effective_message", None) or getattr(u, "message", None)

async def repost_to_targets(bot, from_chat_id, message_id, reply_to=None) -> bool:
    """Copy one message into every 📤 destination, with the 🗑 Undo button.

    Returns True when at least one copy went out.  ``reply_to`` is the message
    the answer (and the 🗑 Undo button) is written under; without one the post
    happens silently, which is what a button that posts on demand wants.
    """
    targets = forward_targets()
    if not targets:
        return False
    sent, failed = [], []
    for kind, chat_id in targets:
        try:
            copied = await bot.copy_message(chat_id=chat_id, from_chat_id=from_chat_id,
                                            message_id=message_id)
            sent.append({"kind": kind, "chat_id": chat_id, "message_id": copied.message_id})
        except Exception as e:
            log.info("copy_message to %s failed (%s) — trying a real forward", kind, e)
            try:
                forwarded = await bot.forward_message(chat_id=chat_id, from_chat_id=from_chat_id,
                                                      message_id=message_id)
                sent.append({"kind": kind, "chat_id": chat_id, "message_id": forwarded.message_id})
            except Exception as e2:
                log.warning("Could not forward the message to %s %s: %s", kind, chat_id, e2)
                failed.append(f"{kind} ({e2})")
    if not sent:
        if reply_to is not None:
            await reply_to.reply_text("⚠️ Nothing was sent — check that the bot can still post in "
                                      f"the {' and the '.join(k for k, _ in targets)}.\n"
                                      + "\n".join(failed))
        return False
    token = secrets.token_hex(4)
    remember_forward(token, sent)
    names = " + ".join(dict.fromkeys(destination_label(item["kind"]) for item in sent))
    extra = "" if not failed else "\n\n⚠️ Not sent to: " + html_escape(", ".join(failed))
    if reply_to is not None:
        await reply_to.reply_html(f"📤 Sent to <b>{html_escape(names)}</b>.{extra}",
                                  reply_markup=KB([[B("🗑 Undo", callback_data=f"fwd_undo:{token}")]]))
    log.info("Forwarded message %s to %s", message_id, names)
    return True

async def forward_to_targets(u, c) -> bool:
    """Copy an admin's private message into the group / channel.

    Returns True when it was reposted.  Anything the menus did not consume ends
    up here, so a message sent to the bot reaches the group in one tap.
    """
    msg, chat = message_of(u), u.effective_chat
    if not is_admin(u) or not msg or chat.type != "private":
        return False
    # ➕ A post forwarded from a channel/group *names* that chat — including a
    # private channel, which no link can.  Nothing else can name it, so ask
    # about it here; the ask carries a 📤 button that posts the message anyway,
    # and a chat that is already relayed (or cannot be one) keeps its ordinary
    # 📤 meaning and falls through to the copy below.
    origin = forwarded_source_chat(msg)
    if origin is not None and await offer_forward_source(u, c, origin, forwarded=True):
        return True
    bot = getattr(c, "bot", None)
    if bot is None:
        return False
    posted = await repost_to_targets(bot, chat.id, msg.message_id, reply_to=msg)
    # a message the destinations refused was still meant for them: it is not
    # handed to the merchant-URL hint below, and the admin was told why
    return posted or bool(forward_targets())

def is_own_post(msg, chat, bot=None) -> bool:
    """True for a message the bot itself posted — never echo it back.

    The scheduled price report already went to the group, so relaying the copy
    the bot posted into a destination chat would duplicate it.
    """
    message_id = getattr(msg, "message_id", None)
    if message_id is None:
        return False
    for chat_key, id_key in (("group", "last_msg_id"), ("channel", "channel_last_msg_id")):
        if chat.id == state.get(chat_key) and state.get(id_key) == message_id:
            return True
    if is_own_message(chat.id, message_id):
        return True
    sender, bot_id = getattr(msg, "from_user", None), getattr(bot, "id", None)
    return bool(sender is not None and bot_id is not None and sender.id == bot_id)

async def relay_to_group(u: Update, c: ContextTypes.DEFAULT_TYPE, destination=None) -> bool:
    """↪️ Forward one message from a selected channel/group into the group.

    Every relayed message is sent *with the channel name*: ``📢 <b>News</b>``
    is written above the text (or media caption), so the group always sees
    where the post came from.  Content Telegram refuses to copy with a new
    caption (stickers, polls, protected posts…) goes out as a real forward
    instead — Telegram's own "Forwarded from" header then shows the name.

    Returns True when the message reached the group.  The source chats are the
    ones the admin picked (⚙️ Settings → ↪️ Forward from); with none picked the
    configured channel is relayed, as before this option existed.
    """
    msg, chat = message_of(u), u.effective_chat
    if (not msg or not chat or chat.type not in FORWARD_SOURCE_TYPES
            or (destination is None and not is_forward_source(chat.id))):
        return False
    if is_own_post(msg, chat, getattr(c, "bot", None)):
        return False
    group = destination if destination is not None else state["group"]
    header = relay_header(chat)
    text = getattr(msg, "text", None)
    try:
        if text is not None:
            body = getattr(msg, "text_html", None) or html_escape(text)
            sent = await c.bot.send_message(chat_id=group, text=f"{header}\n\n{body}",
                                            parse_mode="HTML")
        else:
            caption = getattr(msg, "caption", None) or ""
            body = getattr(msg, "caption_html", None) or html_escape(caption)
            sent = await c.bot.copy_message(chat_id=group, from_chat_id=chat.id,
                                     message_id=msg.message_id,
                                     caption=f"{header}\n\n{body}" if body else header,
                                     parse_mode="HTML")
        remember_own_message(group, sent.message_id)
        log.info("Relayed %s message %s from %s to group %s with its name",
                 chat.type, msg.message_id, chat.id, group)
        return True
    except Exception as copy_error:
        # A real forward is the fallback for content Telegram will not copy
        # with a caption (stickers, polls, protected posts…) — its "Forwarded
        # from" header shows the source name too, so the name is there either
        # way.  Protected channel content is rejected by both API methods.
        try:
            sent = await c.bot.forward_message(chat_id=group, from_chat_id=chat.id,
                                        message_id=msg.message_id)
            remember_own_message(group, sent.message_id)
            log.info("Forwarded %s message %s from %s to group %s",
                     chat.type, msg.message_id, chat.id, group)
            return True
        except Exception as forward_error:
            log.warning("Could not relay %s message %s from %s to group %s: "
                        "copy failed (%s); forward failed (%s)",
                        chat.type, msg.message_id, chat.id, group,
                        copy_error, forward_error)
            return False

async def on_channel_post(u: Update, c: ContextTypes.DEFAULT_TYPE) -> bool:
    """↪️ Relay each new post of a selected channel into the group."""
    return await relay_to_group(u, c)

async def on_source_message(u: Update, c: ContextTypes.DEFAULT_TYPE) -> bool:
    """↪️ Relay each new message of a selected group into the group."""
    return await relay_to_group(u, c)

async def on_group_to_channel(u: Update, c: ContextTypes.DEFAULT_TYPE) -> bool:
    msg, chat = message_of(u), u.effective_chat
    if (not group_to_channel_enabled() or not msg or not chat
            or chat.id != state.get("group") or not isinstance(state.get("channel"), int)
            or state["channel"] == chat.id):
        return False
    user = u.effective_user
    if user and pending_captcha(chat.id, user.id):
        # Never publish verification answers or messages from a locked newcomer.
        await on_group_text(u, c)
        return False
    return await relay_to_group(u, c, destination=state["channel"])

class GroupToChannelFilter(filters.MessageFilter):
    def filter(self, message):
        return (group_to_channel_enabled() and state.get("channel") is not None
                and message.chat_id == state.get("group"))


class ForwardSourceFilter(filters.MessageFilter):
    """Matches a message sent in one of the ↪️ selected relay chats.

    The check has to live in the *filter*: PTB calls only the first handler that
    matches an update, so a handler that grabbed every group message would take
    the registered group's messages away from the 🛡 anti-scam handler.
    """

    def filter(self, message):
        return is_forward_source(getattr(message, "chat_id", None))


async def on_private_media(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """Anything else an admin sends privately → 📤 repost it to group/channel."""
    if not is_admin(u):
        # 🚪 a stranger cannot post into the group through the bot
        return await join_answer(u, c)
    await forward_to_targets(u, c)

async def undo_forward(u, c, token: str) -> bool:
    """🗑 Undo — delete what a 📤 repost created in the group / channel."""
    history = state.get("forwards") or {}
    entry = history.get(token) if isinstance(history, dict) else None
    if not isinstance(entry, dict):
        return False
    for item in entry.get("messages") or []:
        try:
            await c.bot.delete_message(chat_id=item.get("chat_id"), message_id=item.get("message_id"))
        except Exception as e:
            log.debug("Could not delete forwarded message %s: %s", item.get("message_id"), e)
    history.pop(token, None)
    state["forwards"] = history
    save()
    return True

# ── delete "X joined / left the group" service messages + run the check ─────
async def on_join_left(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """Auto-delete Telegram's join/leave service messages and verify newcomers."""
    msg, chat = message_of(u), u.effective_chat
    if not msg or not chat or chat.type not in ("group", "supergroup"):
        return
    # only in the registered group (if one is set)
    if state.get("group") and chat.id != state["group"]:
        return
    # 🚪 the first rule of the 🧹 group cleanup — it stays here, next to the
    # anti-scam check that a join also starts, and never runs twice.
    if cleanup_rule("delete_join_left"):
        try:
            await msg.delete()
            kind = "joined" if msg.new_chat_members else "left"
            member = msg.new_chat_members[0] if msg.new_chat_members else msg.left_chat_member
            remember_cleanup_skip(chat.id, msg.message_id)
            stats = cleanup_stats()
            stats["removed"] = _clean_int(stats.get("removed")) + 1
            stats["reason"] = CLEANUP_REASONS["delete_join_left"]
            stats["name"] = getattr(member, "full_name", "") or str(getattr(member, "id", ""))
            stats["at"] = int(time.time())
            save()
            log.info("🧹 Deleted '%s the group' service message for %s in %s",
                     kind, getattr(member, "full_name", "?"), chat.id)
        except Exception as e:
            log.warning("Could not delete join/left msg in %s: %s "
                        "(make the bot a group admin with 'Delete messages' permission)", chat.id, e)
    left = getattr(msg, "left_chat_member", None)
    if left is not None:
        # they gave up: drop the pending record and its challenge message
        record = pending_captcha(chat.id, left.id)
        if record:
            forget_captchas(chat.id, left.id)
            await _safe(c.bot.delete_message, chat.id, record.get("msg_id"))
            save()
        return
    await sweep_captcha(c.bot)
    if not captcha_enabled():
        return
    for member in getattr(msg, "new_chat_members", None) or []:
        await captcha_challenge(c.bot, chat, member)

async def on_group_text(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """A message in the group: is it somebody answering their anti-scam check?"""
    msg, chat, user = message_of(u), u.effective_chat, u.effective_user
    if not msg or not chat or chat.type not in ("group", "supergroup") or not user:
        return
    await sweep_captcha(c.bot)
    record = pending_captcha(chat.id, user.id)
    if not record or record.get("locked"):
        return
    # the 🛡 check owns this message (it deletes it either way) — 🧹 keeps off it
    remember_cleanup_skip(chat.id, msg.message_id)
    if captcha_word_matches((msg.text or msg.caption or ""), record["word"]):
        await captcha_pass(c.bot, chat, user, record, msg)
    else:
        await captcha_fail_attempt(c.bot, chat, user, record, msg)

# ── 🧹 group cleanup: remove join notices and every useless message ─────────
# The group is a price board, not a chat room, so the bot keeps it clean: the
# rules the admin switched on decide what disappears.  It runs in PTB handler
# group 1, *next to* the handlers of group 0 (🛡 anti-scam answers, ↪️ relay,
# 🖼 banner input) instead of in front of them — PTB calls only one handler per
# group per update, so a group-0 handler that took the message would otherwise
# hide it from the cleanup.
def cleanup_enabled() -> bool:
    """The master switch — OFF means the bot removes nothing at all."""
    return bool(get_settings().get(CLEANUP_MASTER_KEY, DEFAULT_SETTINGS[CLEANUP_MASTER_KEY]))


def cleanup_rule(key: str) -> bool:
    """A rule is active when it is switched on *and* the master switch is on."""
    return cleanup_enabled() and bool(get_settings().get(key, DEFAULT_SETTINGS.get(key)))


def cleanup_active_rules() -> list[tuple[str, str]]:
    """``[(key, label), …]`` of the rules that are switched on right now."""
    return [(key, CLEANUP_RULE_LABELS[key]) for key in CLEANUP_RULE_KEYS if cleanup_rule(key)]


def cleanup_notify_mode() -> str:
    mode = get_settings().get("cleanup_notify")
    return mode if mode in CLEANUP_NOTIFY else DEFAULT_SETTINGS["cleanup_notify"]


def cycle_cleanup_notify() -> str:
    """Silent → warn in the group → tell the admins → silent …"""
    mode = CLEANUP_NOTIFY[(CLEANUP_NOTIFY.index(cleanup_notify_mode()) + 1) % len(CLEANUP_NOTIFY)]
    state["settings"]["cleanup_notify"] = mode
    save()
    return mode


def cleanup_summary() -> str:
    """Short answer to "what does it remove?" for a button or the panel."""
    if not cleanup_enabled():
        return "OFF"
    active = cleanup_active_rules()
    if not active:
        return "no rule selected"
    if any(key == "cleanup_strict" for key, _label in active):
        return "STRICT — members post nothing"
    names = [label.split(" ", 1)[-1] for _key, label in active]
    return ", ".join(names[:3]) + (f" +{len(names) - 3} more" if len(names) > 3 else "")


def cleanup_covers(chat) -> bool:
    """Only the registered group is cleaned.

    The bot can sit in other groups — a ↪️ relay source, a friend's chat — and
    removing people's messages there is never what the admin meant.  With no
    group registered there is no price board to keep clean, so 🧹 waits.  (The
    🚪 join/left rule stays as it always was: it also works before a group is
    picked, because a join notice is noise anywhere.)
    """
    if not chat or getattr(chat, "type", None) not in ("group", "supergroup"):
        return False
    return bool(state.get("group")) and chat.id == state["group"]


# ── what a message is ───────────────────────────────────────────────────────
def message_entities(msg) -> list:
    return list(getattr(msg, "entities", None) or []) + \
        list(getattr(msg, "caption_entities", None) or [])


def entity_type(entity):
    """Entity types arrive as objects from PTB and as dicts from raw payloads."""
    return entity.get("type") if isinstance(entity, dict) else getattr(entity, "type", None)


def message_body(msg) -> str:
    """Text and caption together — a rule never depends on which one it is in."""
    return " ".join(part for part in (getattr(msg, "text", None), getattr(msg, "caption", None))
                    if isinstance(part, str) and part)


def is_join_left_message(msg) -> bool:
    return bool(getattr(msg, "new_chat_members", None) or getattr(msg, "left_chat_member", None))


def is_service_message(msg) -> bool:
    """Telegram's own notices: changed title/photo, pins, invites, video chats…"""
    return any(getattr(msg, attr, None) for attr in SERVICE_MESSAGE_ATTRS)


def is_media_message(msg) -> bool:
    return any(getattr(msg, attr, None) for attr in MEDIA_MESSAGE_ATTRS)


def is_forwarded_message(msg) -> bool:
    """Forwarded from anywhere — PTB 21 renamed the fields, so check both."""
    return bool(getattr(msg, "forward_origin", None) or getattr(msg, "forward_date", None)
                or getattr(msg, "forward_from", None) or getattr(msg, "forward_from_chat", None)
                or getattr(msg, "is_automatic_forward", False))


def is_link_message(msg) -> bool:
    """A URL, a t.me link or an @username — by entity and by text, either wins."""
    if any(entity_type(e) in LINK_ENTITY_TYPES for e in message_entities(msg)):
        return True
    return bool(LINK_PATTERN.search(message_body(msg)))


def is_command_message(msg) -> bool:
    if any(entity_type(e) == "bot_command" for e in message_entities(msg)):
        return True
    return (getattr(msg, "text", None) or "").strip().startswith("/")


# rule key → the test that says "this message breaks it"
CLEANUP_TESTS = {
    "cleanup_strict": lambda msg: True,
    "cleanup_service": is_service_message,
    "cleanup_links": is_link_message,
    "cleanup_media": is_media_message,
    "cleanup_forwards": is_forwarded_message,
    "cleanup_commands": is_command_message,
}


def cleanup_violations(msg) -> list[tuple[str, str]]:
    """Every active rule this message breaks, as ``[(key, reason), …]``.

    🔇 strict is tested first: its reason explains the removal best when more
    than one rule matches.
    """
    return [(key, CLEANUP_REASONS[key]) for key in CLEANUP_ORDER
            if cleanup_rule(key) and CLEANUP_TESTS[key](msg)]


# ── who is never touched ────────────────────────────────────────────────────
_ADMIN_CACHE: dict = {}       # chat_id → (read_at, {admin user ids})
_CLEANUP_SKIP: dict = {}      # "chat:message" → ts: another handler deleted it


def remember_cleanup_skip(chat_id, message_id) -> None:
    """Note a message somebody else already dealt with — 🧹 must not retry it."""
    try:
        key = f"{int(chat_id)}:{int(message_id)}"
    except (TypeError, ValueError):
        return
    _CLEANUP_SKIP[key] = int(time.time())
    for old in sorted(_CLEANUP_SKIP, key=_CLEANUP_SKIP.get)[:-CLEANUP_SKIP_LIMIT]:
        _CLEANUP_SKIP.pop(old, None)


def cleanup_skipped(chat_id, message_id) -> bool:
    try:
        return f"{int(chat_id)}:{int(message_id)}" in _CLEANUP_SKIP
    except (TypeError, ValueError):
        return False


def member_name(user) -> str:
    name = (getattr(user, "full_name", None) or getattr(user, "first_name", None)
            or getattr(user, "username", None) or str(getattr(user, "id", "?")))
    return str(name)[:60]


async def chat_admin_ids(bot, chat_id) -> set[int]:
    """The group's own administrators — the bot never removes their messages.

    The list is read at most every ``CLEANUP_ADMIN_TTL`` seconds per chat: one
    API call per message would be slow and could hit Telegram's limits.
    """
    now = int(time.time())
    cached = _ADMIN_CACHE.get(chat_id)
    if cached and now - cached[0] < CLEANUP_ADMIN_TTL:
        return cached[1]
    ids: set[int] = set()
    try:
        for member in await bot.get_chat_administrators(chat_id):
            user = getattr(member, "user", None)
            if user is not None:
                ids.add(user.id)
        _ADMIN_CACHE[chat_id] = (now, ids)
    except Exception as e:
        # Without the list only the bot's own admins are trusted.  Remember that
        # for a minute instead of asking again for every single message.
        log.debug("Could not read the administrators of %s: %s", chat_id, e)
        _ADMIN_CACHE[chat_id] = (now - CLEANUP_ADMIN_TTL + 60, ids)
    return ids


async def cleanup_exempt(bot, msg, chat, user):
    """Why this message stays — ``None`` when 🧹 may remove it."""
    if user is None:
        # Nobody sent it: a channel post, or a notice Telegram wrote itself.
        # Only the 🧾 rule has anything to say about those — there is no member
        # to protect and nothing to blame.
        return None if is_service_message(msg) else "it has no sender"
    if getattr(msg, "author_signature", None) or user.id == getattr(chat, "id", None):
        return "it was posted as the group"           # an anonymous admin
    if cleanup_skipped(chat.id, getattr(msg, "message_id", None)):
        return "another handler already dealt with it"
    if is_own_post(msg, chat, bot):
        return "the bot posted it"
    if user.id in ADMINS:
        return "a bot admin sent it"
    if pending_captcha(chat.id, user.id):
        return "the member is answering the 🛡 anti-scam check"
    if user.id in await chat_admin_ids(bot, chat.id):
        return "a group administrator sent it"
    return None


# ── removing one message ────────────────────────────────────────────────────
async def cleanup_remove(bot, chat, msg, user, violations) -> bool:
    """Delete one useless message and, if the admin wants that, say why."""
    key, reason = violations[0]
    try:
        await bot.delete_message(chat_id=chat.id, message_id=msg.message_id)
    except Exception as e:
        log.warning("🧹 Could not delete message %s in %s (%s) — make the bot a group "
                    "admin with 'Delete messages'", getattr(msg, "message_id", "?"), chat.id, e)
        return False
    remember_cleanup_skip(chat.id, msg.message_id)   # nothing may try it twice
    who = member_name(user) if user is not None else "Telegram"
    stats = cleanup_stats()
    stats["removed"] = _clean_int(stats.get("removed")) + 1
    stats["reason"], stats["name"], stats["at"] = reason, who, int(time.time())
    save()
    log.info("🧹 Removed a message in %s from %s (%s)", chat.id, who, reason)
    await cleanup_report(bot, chat, user, reason)
    return True


async def cleanup_report(bot, chat, user, reason) -> None:
    """Tell somebody about the removal: nobody, the group, or the admins."""
    mode = cleanup_notify_mode()
    if mode == "off":
        return
    name = html_escape(member_name(user)) if user is not None else "Telegram"
    where = html_escape(getattr(chat, "title", "") or str(chat.id))
    if mode == "admin":
        await notify_admins(bot, f"🧹 <b>Message removed in {where}</b>\n"
                                 f"From: {name}\nWhy: {html_escape(reason)}")
        return
    if user is None:
        return          # a service notice has nobody to warn in the group
    try:
        sent = await bot.send_message(
            chat.id, f"🧹 {name}, your message was removed — {html_escape(reason)}.",
            parse_mode="HTML")
    except Exception as e:
        log.debug("🧹 Could not warn in %s: %s", chat.id, e)
        return
    notices = cleanup_notices()
    notices[f"{chat.id}:{sent.message_id}"] = int(time.time()) + CLEANUP_NOTICE_SECONDS
    state["cleanup_notices"] = normalize_cleanup_notices(notices)
    save()
    # The warning deletes itself; a serverless container that freezes before
    # then leaves it to sweep_cleanup_notices() on the next tick.
    try:
        asyncio.get_running_loop().create_task(
            forget_cleanup_notice(bot, chat.id, sent.message_id, CLEANUP_NOTICE_SECONDS))
    except RuntimeError:                               # pragma: no cover - no loop
        pass


async def forget_cleanup_notice(bot, chat_id, message_id, delay: int = 0) -> bool:
    """Delete one 🧹 warning in the group once it is old enough."""
    if delay:
        await asyncio.sleep(delay)
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception as e:
        log.debug("🧹 Could not delete the warning %s in %s: %s", message_id, chat_id, e)
    if cleanup_notices().pop(f"{chat_id}:{message_id}", None) is not None:
        save()
    return True


async def sweep_cleanup_notices(bot) -> int:
    """Delete the 🧹 warnings whose time is up — how many went away."""
    now, notices, gone = int(time.time()), cleanup_notices(), 0
    for key, expires in list(notices.items()):
        if _clean_int(expires, now + 1) > now:
            continue
        try:
            chat_id, message_id = (int(part) for part in key.split(":", 1))
        except ValueError:                             # pragma: no cover - load() cleans
            notices.pop(key, None); gone += 1; continue
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except Exception as e:
            log.debug("🧹 Could not delete the warning %s: %s", key, e)
        notices.pop(key, None)
        gone += 1
    if gone:
        save()
    return gone


async def on_group_cleanup(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """🧹 Remove the useless messages in the group (PTB handler group 1)."""
    msg, chat, user = message_of(u), u.effective_chat, u.effective_user
    if not msg or not cleanup_enabled() or not cleanup_covers(chat):
        return
    if is_join_left_message(msg):
        return                       # on_join_left owns the join/left notices
    violations = cleanup_violations(msg)
    if not violations:
        return
    exempt = await cleanup_exempt(c.bot, msg, chat, user)
    if exempt:
        log.debug("🧹 Kept message %s in %s: %s", getattr(msg, "message_id", "?"), chat.id, exempt)
        return
    await cleanup_remove(c.bot, chat, msg, user, violations)


async def cleanup_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """/cleanup (alias /clean) — the 🧹 screen, in the private chat only."""
    if not is_admin(u) or u.effective_chat.type != "private":
        return
    await u.effective_message.reply_html(cleanup_text(), reply_markup=cleanup_kb())


# ── 🧹 the admin screen ─────────────────────────────────────────────────────
def cleanup_text() -> str:
    stats = cleanup_stats()
    rules = "\n".join(f"{'✅' if cleanup_rule(key) else '➖'} <b>{label}</b>\n   {about}"
                      for key, label, about in CLEANUP_RULES)
    removed = _clean_int(stats.get("removed"))
    last = ""
    if stats.get("at") and stats.get("reason"):
        last = (f" — last: {html_escape(stats.get('name') or 'a member')} "
                f"({html_escape(stats['reason'])})")
    where = html_escape(state.get("group_title") or "the group")
    missing = ("" if state.get("group") else
               "\n\n⚠️ <b>No group is set yet</b> — tap 👥 Set group in the panel first: "
               "🧹 only ever cleans the group that receives the prices.")
    return (
        f"🧹 <b>Group cleanup</b>\n\n"
        f"Removes the join notices and the useless messages in <b>{where}</b>, so the "
        f"price post stays the last thing anybody reads.\n\n"
        f"Cleanup: <b>{'ON ✅' if cleanup_enabled() else 'OFF ❌'}</b>\n"
        f"Removing: <b>{html_escape(cleanup_summary())}</b>\n"
        f"After a removal: <b>{CLEANUP_NOTIFY_TITLES[cleanup_notify_mode()]}</b>\n"
        f"Removed so far: <b>{removed}</b>{last}\n\n"
        f"<b>Rules</b>\n{rules}\n\n"
        f"<b>Never removed</b>\n"
        f"• the bot's own posts — prices, the 🛡 challenge, ↪️ relayed messages\n"
        f"• you, the other bot admins and the group's own administrators\n"
        f"• a new member who is answering the 🛡 anti-scam check\n\n"
        f"ℹ️ The bot must be a group admin with <b>Delete messages</b>; without that "
        f"right nothing can be removed.{missing}"
    )


def cleanup_rule_button(key: str):
    on = "ON ✅" if cleanup_rule(key) else "OFF ❌"
    return B(f"{CLEANUP_RULE_LABELS[key]}: {on}", callback_data=f"cleanup_rule:{key}")


def cleanup_kb():
    keys = list(CLEANUP_RULE_KEYS)
    rows = [[B(f"🧹 Cleanup: {'ON ✅' if cleanup_enabled() else 'OFF ❌'}",
               callback_data="cleanup_toggle")]]
    rows += [[cleanup_rule_button(a), cleanup_rule_button(b)]
             for a, b in zip(keys[::2], keys[1::2])]
    if len(keys) % 2:
        rows.append([cleanup_rule_button(keys[-1])])
    if cleanup_notices():
        rows.append([B("🧹 Clear the warnings now", callback_data="cleanup_notices")])
    rows += [
        [B(f"📣 After a removal: {CLEANUP_NOTIFY_SHORT[cleanup_notify_mode()]}",
           callback_data="cleanup_notify")],
        [B("⬅️ Back to settings", callback_data="settings")],
    ]
    return KB(rows)


# ── custom message helpers ──
# Every placeholder ``apply_body_template`` fills.  A 🎨 template body may only
# use these names, so a preset can never show a raw ``{…}`` in the group post.
BODY_PLACEHOLDERS = frozenset({
    "ASSET", "asset", "Asset", "FIAT", "fiat", "Fiat", "PAIR", "pair",
    "ICON", "EXCHANGE", "exchange", "Exchange", "NICK", "nick", "Nick",
    "URL", "url", "LINK", "Link", "SELL", "Sell", "BUY", "Buy",
    "SELL_AMOUNT", "BUY_AMOUNT", "SELL_LIQ", "BUY_LIQ",
    "SELL_URL", "BUY_URL", "SELL_AD_URL", "BUY_AD_URL",
    "SELL_AD_ID", "BUY_AD_ID", "SELL_LINK", "BUY_LINK", "ERROR", "error",
})
# What a header/footer may use — ``apply_template`` fills exactly these.
HEADER_PLACEHOLDERS = frozenset({"ASSET", "asset", "Asset", "FIAT", "fiat",
                                 "Fiat", "PAIR", "pair"})


def apply_template(text: str) -> str:
    if not text:
        return ""
    return (text
            .replace("{ASSET}", ASSET).replace("{FIAT}", FIAT)
            .replace("{asset}", ASSET.lower()).replace("{fiat}", FIAT.lower())
            .replace("{Asset}", ASSET.title()).replace("{Fiat}", FIAT.title())
            .replace("{PAIR}", f"{ASSET}/{FIAT}").replace("{pair}", f"{ASSET}/{FIAT}"))

def apply_body_template(tpl: str, m: Merchant, r: dict) -> str:
    """Render a custom per-merchant body block with placeholders.
    Single-pass substitution: inserted values are never re-scanned."""
    if not tpl:
        return ""
    nick = m.nickname or m.merchant_id
    link = f'<a href="{m.profile_url}">{nick}</a>' if m.profile_url else nick
    sell_amt = fmt_amount(r.get("sell_amount")) or "—"
    buy_amt = fmt_amount(r.get("buy_amount")) or "—"
    sell, buy = fmt(r.get("sell")), fmt(r.get("buy"))
    err = r.get("error") or ""
    sell_links, buy_links = side_links("sell", m, r), side_links("buy", m, r)
    sell_link = f'<a href="{sell_links["best"]}">{sell}</a>' if sell_links["best"] else sell
    buy_link = f'<a href="{buy_links["best"]}">{buy}</a>' if buy_links["best"] else buy
    # 📈 the move since the last post — a template asks for it, so the
    # show_change switch does not hide it here
    sell_pct = move_pct(r.get("sell"), last_price(m.key, "sell"))
    buy_pct = move_pct(r.get("buy"), last_price(m.key, "buy"))
    mapping = {
        "ASSET": ASSET, "asset": ASSET.lower(), "Asset": ASSET.title(),
        "FIAT": FIAT, "fiat": FIAT.lower(), "Fiat": FIAT.title(),
        "PAIR": f"{ASSET}/{FIAT}", "pair": f"{ASSET}/{FIAT}",
        "ICON": ICON.get(m.exchange, "💱"),
        "EXCHANGE": m.exchange.title(), "exchange": m.exchange, "Exchange": m.exchange.title(),
        "NICK": nick, "nick": nick, "Nick": (nick[:1].upper() + nick[1:]) if nick else nick,
        "URL": m.profile_url or "", "url": m.profile_url or "",
        "LINK": link, "Link": link,
        "SELL": sell, "Sell": sell, "BUY": buy, "Buy": buy,
        "SELL_AMOUNT": sell_amt, "BUY_AMOUNT": buy_amt,
        "SELL_LIQ": sell_amt, "BUY_LIQ": buy_amt,
        # selected profile/ad targets and optional ad links (see adlinks.py)
        "SELL_URL": sell_links["best"], "BUY_URL": buy_links["best"],
        "SELL_AD_URL": sell_links["ad"], "BUY_AD_URL": buy_links["ad"],
        "SELL_AD_ID": sell_links["ad_id"], "BUY_AD_ID": buy_links["ad_id"],
        "SELL_LINK": sell_link, "BUY_LINK": buy_link,
        # 📈 price movement: with the arrow, and the bare percentage
        "SELL_CHANGE": format_move(sell_pct), "BUY_CHANGE": format_move(buy_pct),
        "SELL_MOVE": format_move(sell_pct, arrow=False),
        "BUY_MOVE": format_move(buy_pct, arrow=False),
        "ERROR": err, "error": err,
    }
    keys = sorted(mapping, key=len, reverse=True)
    pattern = re.compile(r"\{(" + "|".join(re.escape(k) for k in keys) + r")\}")
    return pattern.sub(lambda mm: mapping[mm.group(1)], tpl)

# ── button icons & banner input (the two ways an admin sets an icon) ──
def store_button_icon(key: str, emoji_id: str) -> dict:
    """Save one 🖼 icon entry (state only — the caller persists it)."""
    icons = button_icons()
    entry = dict(icons.get(key) or {"icon": "", "style": ""})
    entry["icon"] = clean_icon_id(emoji_id)
    entry.setdefault("style", "")
    if entry["icon"] or entry["style"]:
        icons[key] = entry
    else:
        icons.pop(key, None)
    state["settings"]["button_icons"] = icons
    return icons


def icon_saved_reply(key: str, emoji_id: str):
    return (f"✅ <b>Icon saved for {key} buttons</b>\n"
            f"<code>{html_escape(emoji_id)}</code>\n\n" + icon_editor_text(key))


def animation_file(message) -> tuple[str, bool]:
    """The GIF the admin sent, as ``(file_id, sent_as_a_plain_file)``.

    Telegram hands a GIF over as ``message.animation`` when it is sent as a GIF
    and as ``message.document`` (mime ``image/gif``) when it is sent as a file;
    both make a perfectly good animated banner.  The file keeps every byte — a
    GIF uploaded "without compression" is as HD as it gets — but its id is a
    *document* id, which ``sendAnimation`` does not always accept, and the flag
    is what lets the post prepare for that.
    """
    animation = getattr(message, "animation", None)
    file_id = getattr(animation, "file_id", "")
    if file_id:
        return file_id, False
    document = getattr(message, "document", None)
    if document and (getattr(document, "mime_type", "") or "").lower() == "image/gif":
        return getattr(document, "file_id", "") or "", True
    return "", False


def largest_photo(sizes):
    """The biggest copy Telegram made of an uploaded picture.

    ``message.photo`` is a list of the same picture downscaled, the largest one
    conventionally last.  The order is not guaranteed, so the areas are compared
    and a tie keeps the later entry — storing anything but the largest copy is
    how a banner ends up blurry, since the earlier ones are previews.
    """
    best, best_area = None, -1
    for size in sizes or []:
        area = (getattr(size, "width", 0) or 0) * (getattr(size, "height", 0) or 0)
        if area >= best_area:
            best, best_area = size, area
    return best


def media_size(*media) -> dict:
    """What an uploaded GIF (or one copy of a photo) measures, as Telegram saw it.

    A GIF that arrived as a plain *file* is a document and carries no
    dimensions, so a banner built from one is stored without a size — the post
    then lets Telegram read the file itself rather than guessing.
    """
    for item in media:
        if item is None:
            continue
        size = clean_banner_size({"width": getattr(item, "width", None),
                                  "height": getattr(item, "height", None),
                                  "duration": getattr(item, "duration", None)})
        if size:
            return size
    return {}


async def save_banner_media(u: Update, c: ContextTypes.DEFAULT_TYPE, file_id: str, kind: str,
                            size=None, raw: bool = False):
    """Store what the admin just sent as the post banner and confirm it."""
    if not file_id: return
    set_banner(file_id, kind, size, raw)
    edit_pop(u, "awaiting_custom")                             # saves
    await u.message.reply_html("✅ Banner saved — the next price post uses it.\n\n" + banner_text(),
                               reply_markup=banner_kb())


async def on_photo(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """An admin sends a photo → the post banner, or 📤 a repost to the group."""
    if not is_admin(u) or u.effective_chat.type != "private": return
    if edit_get(u, "awaiting_custom") not in BANNER_AWAITING:
        await forward_to_targets(u, c)
        return
    photo = largest_photo(getattr(u.message, "photo", None))
    if photo is None: return
    # the largest size Telegram sent, with the size it stands for
    return await save_banner_media(u, c, getattr(photo, "file_id", "") or "", "photo",
                                   media_size(photo))


async def on_animation(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """An admin sends a GIF → the animated post banner, or 📤 a repost."""
    if not is_admin(u):
        return await join_answer(u, c)      # 🚪 a stranger gets the join question
    if u.effective_chat.type != "private": return
    if edit_get(u, "awaiting_custom") not in BANNER_AWAITING:
        await forward_to_targets(u, c)
        return
    file_id, as_file = animation_file(u.message)
    if not file_id:                                            # nothing we could reuse
        await forward_to_targets(u, c)
        return
    # the GIF's own width/height/duration travel with it, so the post shows it full size
    return await save_banner_media(u, c, file_id, "animation",
                                   media_size(getattr(u.message, "animation", None)), as_file)


async def on_sticker(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """A premium emoji sticker is exactly what a button icon is — accept one."""
    if not is_admin(u):
        return await join_answer(u, c)      # 🚪 a stranger gets the join question
    if u.effective_chat.type != "private": return
    awaiting = edit_get(u, "awaiting_custom")
    if not isinstance(awaiting, str) or not awaiting.startswith("icon:"):
        await forward_to_targets(u, c)   # not an icon → 📤 repost it instead
        return
    key = icon_key(awaiting.split(":", 1)[1])
    emoji_id = custom_emoji_id(u.message)
    if not key or not emoji_id:
        return await u.message.reply_text(
            "❌ That sticker is not a custom emoji. Send a premium emoji sticker, forward a "
            "message with the emoji, or paste its numeric id.")
    store_button_icon(key, emoji_id)
    edit_pop(u, "awaiting_custom")
    await u.message.reply_html(icon_saved_reply(key, emoji_id), reply_markup=icon_editor_kb(key))


# ── add merchant by pasting URL / handle custom msg input ──
#: The ``awaiting_custom`` values that belong to the database conversation.
DATABASE_AWAITING = ("database_uri", "database_url", "database_token")


def database_example(kind: str) -> str:
    """The one example URI ``database_adapters`` shows for ``kind``."""
    try:
        from database_adapters import EXAMPLES
    except Exception as e:                                   # pragma: no cover - defensive
        log.debug("Database examples unavailable: %s", e)
        return "postgres://user:password@db-host:5432/p2p" if kind == "postgres" else "sqlite:///path.db"
    return EXAMPLES.get(kind, "")


def database_paste(text: str) -> dict | None:
    """The database a pasted message holds, or ``None`` when it holds none.

    ``database_adapters`` knows the shapes (a connection URI, a SQLite file
    name, the ``UPSTASH_REDIS_REST_URL`` + ``…_TOKEN`` lines a provider
    dashboard offers, a bare REST endpoint).  Imported lazily like the other
    adapter call sites, so a deployment missing the module simply never
    recognizes a paste instead of failing every message.
    """
    try:
        from database_adapters import parse_database_paste
    except Exception as e:                               # pragma: no cover - defensive
        log.debug("Database paste detection unavailable: %s", e)
        return None
    paste = parse_database_paste(text)
    return paste if paste.get("action", "none") != "none" else None


async def reply_database_selected(u: Update, reply=None) -> None:
    """The reply that reports a store switch — including the pinned-copy status.

    The copy in the chat is what makes the connection survive a restart on a
    host without a disk, so it is said right here — in the message that reports
    the new database, not buried in a manual.
    """
    pin = ""
    if settings_in_chat():
        reachable, where = verify_pinned_settings()
        pin = ("\n\n" + pinned_copy_note() if reachable else
               "\n\n⚠️ I could not read the pinned settings copy back (" + html_escape(where) + ") — "
               "this deployment may not reconnect by itself after a restart. Keep the "
               "connection details to hand, or set KV_REST_API_URL + KV_REST_API_TOKEN in "
               "the deployment environment.")
    send = reply or u.message.reply_html
    await send(
        "✅ Custom database connected and selected. Your group, merchants and settings were "
        "carried over." + pin + "\n\n" + database_text(),
        reply_markup=database_kb(), disable_web_page_preview=True)


async def handle_database_paste(u: Update, txt: str, awaiting=None) -> bool:
    """Connect the database a message holds — ``True`` when it was one.

    Called for every private admin message that is not mid-way through another
    editor, so a database can be connected by pasting it: the connection URI,
    a SQLite file name, or the provider's two environment lines at once.  That
    is also what makes the button flow work on a host that recycles instances
    between two updates (Vercel): the URI no longer needs a remembered draft,
    because the URI itself names its type.
    """
    paste = database_paste(txt)
    if paste is None:
        return False
    action = paste["action"]

    if action == "rest_pair":
        okay, detail = set_custom_database(paste["url"], paste["token"], update=u)
        if not okay:
            await u.message.reply_text(f"❌ {html_escape(detail)} Send /cancel to stop.")
            return True
        await reply_database_selected(u)
        return True

    if action == "rest_url":
        import runtime_config
        clean_url, error = runtime_config.clean_redis_rest_url(paste["url"])
        if error:
            await u.message.reply_text(f"❌ {error} Send /cancel to stop.")
            return True
        edits = edits_of(u)
        edits["db_custom_url"] = clean_url
        edit_set(u, "awaiting_custom", "database_token")
        provider = paste.get("provider") or "Redis REST"
        await u.message.reply_html(
            f"🔑 <b>{html_escape(provider)}</b> — now send the <b>REST token</b> for that "
            "database. I will test the connection without repeating the token in my reply. "
            "You can also paste both lines at once:\n"
            "<code>UPSTASH_REDIS_REST_URL=\"https://…\"</code>\n"
            "<code>UPSTASH_REDIS_REST_TOKEN=\"…\"</code>\n\n"
            "Keep them in this private chat; send /cancel to stop.",
            reply_markup=KB([[B("❌ Cancel", callback_data="db_cancel")]]))
        return True

    if action == "rest_token":
        url = edit_get(u, "db_custom_url", "")
        if not url:
            await u.message.reply_html(
                "🔑 That is a REST token — I also need its <b>URL</b>. Paste the two lines "
                "together, for example:\n"
                "<code>UPSTASH_REDIS_REST_URL=\"https://…upstash.io\"</code>\n"
                "<code>UPSTASH_REDIS_REST_TOKEN=\"…\"</code>\n\n"
                "…or open /database to pick a database type.",
                disable_web_page_preview=True)
            return True
        okay, detail = set_custom_database(url, paste["token"], update=u)
        if not okay:
            await u.message.reply_text(f"❌ {html_escape(detail)} Send the token again, or /cancel.")
            return True
        await reply_database_selected(u)
        return True

    # A connection URI (or a SQLite file name).  A type already chosen in the
    # menu is enforced, so a mismatched URI still gets its explanation; without
    # a draft the URI's own scheme decides.
    kind = edit_get(u, "db_kind", "") if awaiting in DATABASE_AWAITING else ""
    okay, detail = set_custom_database_uri(kind or "", paste["uri"], update=u)
    if not okay:
        await u.message.reply_text(
            f"❌ {html_escape(detail)} Send another connection URI, or /cancel to stop.")
        return True
    await reply_database_selected(u)
    return True


async def on_text(u: Update, c: ContextTypes.DEFAULT_TYPE):
    chat = getattr(u, "effective_chat", None)
    if not is_admin(u):
        # 🚪 Every private message a stranger sends belongs to the join check:
        # it is either the answer, or one more reason to show the question.
        if chat is not None and getattr(chat, "type", "") == "private":
            return await join_answer(u, c)
        return
    if chat is None or chat.type != "private": return
    txt = u.message.text.strip()

    awaiting = edit_get(u, "awaiting_custom")

    # Anything that *is* a database connection is acted on immediately — even
    # with no pending question — so connecting one never depends on a draft
    # that another instance may have kept (see ``handle_database_paste``).
    # Mid-way through an unrelated editor the message stays with that editor.
    if not awaiting or awaiting in DATABASE_AWAITING:
        if await handle_database_paste(u, txt, awaiting):
            return

    if awaiting == "database_field":
        # A full connection URI sent mid-way is connected as it is.
        if "://" in txt and await handle_database_paste(u, txt, "database_uri"):
            return
        return await database_field_answer(u, None if txt == "-" else txt, reply=u.message.reply_html)

    if awaiting == "database_uri":
        # Reachable only for text the paste detector did not recognize: the
        # chosen type still gets to explain what it expected.
        kind = edit_get(u, "db_kind", "")
        okay, detail = set_custom_database_uri(kind, txt, update=u)
        if not okay:
            return await u.message.reply_text(
                f"❌ {html_escape(detail)} Send another connection URI, or /cancel to stop.")
        return await reply_database_selected(u)

    if awaiting == "database_url":
        import runtime_config
        clean_url, error = runtime_config.clean_redis_rest_url(txt)
        if error:
            return await u.message.reply_text(f"❌ {error} Send /cancel to stop.")
        edits = edits_of(u)
        edits["db_custom_url"] = clean_url
        edit_set(u, "awaiting_custom", "database_token")
        return await u.message.reply_text(
            "🔑 Now send the <b>REST token</b> for that database. I will test the connection "
            "without repeating the token in my reply. Keep it in this private chat; send /cancel "
            "to stop.",
            parse_mode="HTML", reply_markup=KB([[B("❌ Cancel", callback_data="db_cancel")]]))

    if awaiting == "database_token":
        import runtime_config
        clean_token, error = runtime_config.clean_redis_rest_token(txt)
        if error:
            return await u.message.reply_text(f"❌ {error} Send the token again, or /cancel.")
        url = edit_get(u, "db_custom_url", "")
        if not url:
            _clear_database_edit(u)
            return await u.message.reply_text(
                "❌ The database URL draft expired. Open /database and start again "
                "(or paste the URL and the token together — the bot accepts both lines at once).",
                reply_markup=database_kb())
        okay, detail = set_custom_database(url, clean_token, update=u)
        if not okay:
            return await u.message.reply_text(
                f"❌ {html_escape(detail)} Send the token again, or /cancel.")
        return await reply_database_selected(u)

    if awaiting in ("banner_url", "banner_gif_url"):
        if txt.lower() == "/cancel":
            edit_pop(u, "awaiting_custom")
            return await u.message.reply_text("❌ Cancelled.", reply_markup=banner_kb())
        if not valid_photo_url(txt):
            return await u.message.reply_text(
                "❌ Send an https:// (or http://) URL of an image (JPG/PNG) or a GIF, or /cancel.")
        # 🎞 GIF URL is an animation by choice; a bare image URL that happens to
        # end in .gif/.mp4 is one too, so a GIF link can never be posted flat.
        kind = "animation" if (awaiting == "banner_gif_url"
                               or banner_kind_from_url(txt) == "animation") else "photo"
        set_banner(txt, kind)
        save()
        edit_pop(u, "awaiting_custom")
        return await u.message.reply_html("✅ Banner saved — the next price post uses it.\n\n"
                                          + banner_text(), reply_markup=banner_kb())

    if isinstance(awaiting, str) and awaiting.startswith("icon:"):
        key = icon_key(awaiting.split(":", 1)[1])
        if txt.lower() == "/cancel":
            edit_pop(u, "awaiting_custom")
            return await u.message.reply_text("❌ Cancelled.", reply_markup=button_icons_kb())
        if not key:
            edit_pop(u, "awaiting_custom")
            return await u.message.reply_text("That emoji is no longer editable — open "
                                              "🖼 Button icons again.", reply_markup=button_icons_kb())
        emoji_id = custom_emoji_id(u.message) or clean_icon_id(txt)
        if not emoji_id:
            return await u.message.reply_text(
                "❌ No custom emoji found. Forward a message with the premium emoji (or send it "
                "as a sticker), or paste the numeric id — a normal emoji like 😀 has no id.")
        store_button_icon(key, emoji_id)
        edit_pop(u, "awaiting_custom")
        return await u.message.reply_html(icon_saved_reply(key, emoji_id),
                                          reply_markup=icon_editor_kb(key))
    if isinstance(awaiting, str) and (awaiting in ("extra_add_label", "extra_add_url")
                                      or awaiting.startswith(("extra_label:", "extra_url:"))):
        if txt.lower() == "/cancel":
            edit_pop(u, "awaiting_custom")
            return await u.message.reply_text("❌ Cancelled.", reply_markup=buttons_menu_kb())
        creating = awaiting.startswith("extra_add_")
        field = "label" if awaiting == "extra_add_label" or awaiting.startswith("extra_label:") else "url"
        button = None if creating else extra_button(awaiting.split(":", 1)[1])
        if not creating and button is None:
            edit_pop(u, "awaiting_custom")
            return await u.message.reply_text("This button was removed. No changes saved.",
                                              reply_markup=extra_buttons_kb())
        if field == "label":
            value = clean_extra_button_label(txt)
            if not value:
                return await u.message.reply_text("❌ Send a non-empty label of 1–60 characters, or /cancel.")
            if creating:
                # Store the draft and next step together: the next message may
                # reach a different Vercel instance. Nothing is published yet.
                edits_of(u).update({"awaiting_custom": "extra_add_url", "extra_button_label": value})
                save()
                return await u.message.reply_html(
                    f"Label: <b>{html_escape(value)}</b>\n\n" + extra_button_prompt("url"),
                    reply_markup=KB([[B("❌ Cancel", callback_data="cancel_edit")]]))
        else:
            value = txt
            if not valid_extra_button_url(value):
                return await u.message.reply_text(
                    "❌ Use a valid https://, http:// or tg:// link, or {URL} for the merchant profile. "
                    "Maximum 2048 characters; no spaces or embedded login credentials. Try again or /cancel.")
        items = extra_buttons()
        if creating:
            if len(items) >= MAX_EXTRA_BUTTONS:
                edit_pop(u, "awaiting_custom")
                return await u.message.reply_text(f"You can add up to {MAX_EXTRA_BUTTONS} extra buttons. Remove one first.",
                                                  reply_markup=extra_buttons_kb())
            label = clean_extra_button_label(edit_get(u, "extra_button_label"))
            if not label:
                edit_pop(u, "awaiting_custom")
                return await u.message.reply_text("The button draft is missing. Tap Add button to start again.",
                                                  reply_markup=buttons_menu_kb())
            button = {"id": secrets.token_hex(6), "label": label, "url": value}
            items.append(button)
        else:
            for item in items:
                if item["id"] == button["id"]:
                    item[field] = value
                    button = item
                    break
        state["settings"]["extra_buttons"] = items
        edit_pop(u, "awaiting_custom")  # saves the complete button and clears its draft atomically
        return await u.message.reply_html("✅ Button saved.\n\n" + extra_button_text(button),
                                           reply_markup=extra_button_kb(button["id"]))

    if awaiting == "captcha_message":
        if txt.lower() == "/cancel":
            edit_pop(u, "awaiting_custom")
            return await u.message.reply_text("❌ Cancelled.", reply_markup=antiscam_kb())
        value = "" if txt.lower() in ("default", "reset", "-", "none") else txt
        if value and "{WORD}" not in value:
            # without the word nobody could ever pass the check
            return await u.message.reply_html(
                "❌ The challenge must contain <code>{WORD}</code> — that is the random word "
                "the member has to type. Try again, or /cancel.")
        if len(value) > MAX_CAPTCHA_LENGTH:
            return await u.message.reply_text(
                f"❌ Too long (max {MAX_CAPTCHA_LENGTH} characters). Try again, or /cancel.")
        state["settings"]["captcha_message"] = clean_captcha_message(value)
        save()
        edit_pop(u, "awaiting_custom")
        await u.message.reply_html("✅ Challenge message saved.\\n\\n" + antiscam_text(),
                                   reply_markup=antiscam_kb())
        return

    # 🚪 Join check → ✍️ Set my own question: "question | answer" in one message.
    if awaiting == "join_question":
        if txt.lower() in ("/cancel", "cancel"):
            edit_pop(u, "awaiting_custom")
            return await u.message.reply_text("❌ Cancelled.", reply_markup=join_check_kb())
        if txt.lower() in ("default", "reset", "builtin", "-", "none"):
            state["settings"]["join_check_kind"] = "math"
            state["settings"]["join_question"] = ""
            state["settings"]["join_answer"] = ""
            save()
            edit_pop(u, "awaiting_custom")
            return await u.message.reply_html("♻️ Back to the built-in maths sum.\n\n"
                                              + join_check_text(), reply_markup=join_check_kb())
        if "|" not in txt:
            return await u.message.reply_html(
                "❌ Send the question and its answer together, separated by <b>|</b>:\n"
                "<code>Which exchange is this bot for? | okx</code>\n\n"
                "The answer ignores capitals, spaces and punctuation. /cancel to stop.")
        question, answer = (part.strip() for part in txt.split("|", 1))
        if not question or not answer:
            return await u.message.reply_html(
                "❌ Both halves are needed — the question <i>and</i> the answer after <b>|</b>. "
                "Try again, or /cancel.")
        if len(question) > JOIN_MAX_QUESTION or len(answer) > JOIN_MAX_ANSWER:
            return await u.message.reply_text(
                f"❌ Too long (question {JOIN_MAX_QUESTION}, answer {JOIN_MAX_ANSWER} "
                "characters). Try again, or /cancel.")
        state["settings"]["join_question"] = clean_join_question(question)
        state["settings"]["join_answer"] = clean_join_answer(answer)
        state["settings"]["join_check_kind"] = "custom"
        save()
        edit_pop(u, "awaiting_custom")
        await u.message.reply_html("✅ Your own question is saved.\n\n" + join_check_text(),
                                   reply_markup=join_check_kb())
        return

    # 🚪 Join check → 📝 Edit welcome: the message a verified member receives.
    if awaiting == "join_welcome":
        if txt.lower() in ("/cancel", "cancel"):
            edit_pop(u, "awaiting_custom")
            return await u.message.reply_text("❌ Cancelled.", reply_markup=join_check_kb())
        value = "" if txt.lower() in ("default", "reset", "-", "none") else txt
        if len(value) > JOIN_MAX_WELCOME:
            return await u.message.reply_text(
                f"❌ Too long (max {JOIN_MAX_WELCOME} characters). Try again, or /cancel.")
        state["settings"]["join_welcome"] = clean_join_welcome(value)
        save()
        edit_pop(u, "awaiting_custom")
        await u.message.reply_html("✅ Welcome message saved.\n\n" + join_check_text(),
                                   reply_markup=join_check_kb())
        return

    if awaiting in ("header", "body", "footer"):
        if txt.lower() == "/cancel":
            edit_pop(u, "awaiting_custom")
            await u.message.reply_text("❌ Cancelled.", reply_markup=panel())
            return
        state["settings"][f"custom_{awaiting}"] = txt
        save()
        edit_pop(u, "awaiting_custom")
        await u.message.reply_html(f"✅ Custom {awaiting} saved:\n<code>{txt[:500]}</code>", reply_markup=panel())
        await u.message.reply_html(panel_text(), reply_markup=panel())
        return

    if awaiting and awaiting.startswith("adlink:"):
        ex = awaiting.split(":", 1)[1]
        if txt.lower() == "/cancel":
            edit_pop(u, "awaiting_custom")
            await u.message.reply_text("❌ Cancelled.", reply_markup=panel())
            return
        if ex not in EXCHANGE_NAMES:
            edit_pop(u, "awaiting_custom")
            return await u.message.reply_text("❌ Unknown exchange.", reply_markup=panel())
        value = "" if txt.lower() in ("default", "reset", "-", "none") else txt
        if value and not value.startswith(("http://", "https://")):
            await u.message.reply_text("❌ The template must start with https:// — try again, or /cancel.")
            return
        if value and "{AD_ID}" not in value and edit_get(u, "adlink_warned") != ex:
            # no ad id → the link will land on the market page, not one exact ad
            edit_set(u, "adlink_warned", ex)
            await u.message.reply_html(
                "⚠️ That template has no <code>{AD_ID}</code> placeholder, so buttons would "
                "open the market page instead of one exact ad.\n\n"
                "Send the same text again to save it anyway, or /cancel.")
            return
        overrides = dict(state["settings"].get("ad_link_templates") or {})
        if value:
            overrides[ex] = value
        else:
            overrides.pop(ex, None)
        state["settings"]["ad_link_templates"] = overrides
        save()
        edit_pop(u, "awaiting_custom")
        edit_pop(u, "adlink_warned")
        shown = value or AD_LINK_TEMPLATES.get(ex, "")
        sample = render_template(shown, {
            "AD_ID": "1234567890", "ASSET": ASSET, "ASSET_LOWER": ASSET.lower(),
            "FIAT": FIAT, "FIAT_LOWER": FIAT.lower(), "SIDE": "sell", "SIDE_UPPER": "SELL",
            "TAKER_SIDE": "buy", "ACTION_TYPE": "1",
            "URL": "https://merchant-profile", "NICK": "Merchant",
        })
        await u.message.reply_html(
            f"✅ {ICON.get(ex, '💱')} {ex.title()} ad link template saved:\n"
            f"<code>{html_escape(shown)}</code>\n\n"
            f"Example link for a SELL ad:\n<code>{html_escape(sample)}</code>")
        await u.message.reply_html(adlink_menu_text(), reply_markup=adlink_menu_kb())
        return

    if awaiting in ("buy_label", "sell_label", "buy_url", "sell_url"):
        if txt.lower() == "/cancel":
            edit_pop(u, "awaiting_custom")
            await u.message.reply_text("❌ Cancelled.", reply_markup=panel())
            return
        side, kind = awaiting.split("_")          # buy/sell , label/url
        value = "" if txt.lower() in ("default", "reset", "-", "none") else txt
        if kind == "url" and value and not re.match(r"^(https?://|tg://|\{URL\})", value):
            await u.message.reply_text("❌ Link must start with https:// (or use {URL}). Try again, or /cancel.")
            return
        if kind == "label" and len(value) > 200:
            await u.message.reply_text("❌ Label template too long (max 200 chars). Try again, or /cancel.")
            return
        state["settings"][f"btn_{side}_{kind}"] = value
        save()
        edit_pop(u, "awaiting_custom")
        icon = "🟢" if side == "buy" else "🔴"
        shown = value or ("(default)" if kind == "url" else
                          (DEFAULT_BUY_LABEL if side == "buy" else DEFAULT_SELL_LABEL) + "  (default)")
        await u.message.reply_html(f"✅ {icon} {side.upper()} button {kind} saved:\n<code>{html_escape(shown[:300])}</code>")
        await u.message.reply_html(buttons_menu_text(), reply_markup=buttons_menu_kb())
        return

    # 📢 Set channel → 🔗 Add by link: the answer to that question is a link (or
    # the id of a private channel), and it is never a merchant URL.
    if awaiting == "channel_link":
        if txt.lower() in ("/cancel", "cancel"):
            edit_pop(u, "awaiting_custom")
            return await u.message.reply_html("❌ Cancelled — the price channel was not changed.",
                                              reply_markup=channel_menu_kb())
        return await set_channel_by_reference(u, c, txt)

    # 🔗 A chat the admin named by link: the bot looks it up and asks ➕.  This
    # runs before the merchant-URL check because a t.me link is never one.
    target = parse_source_link(txt)
    if target:
        chat, error = await resolve_source_chat(getattr(c, "bot", None), target)
        if error:
            return await u.message.reply_html(f"❌ {error}")
        return await offer_forward_source(u, c, chat)

    m = parse_url(txt, ASSET, FIAT)
    if not m:
        # not a merchant URL — 📤 repost it to the group / channel when that is on
        if await forward_to_targets(u, c):
            return
        return await u.message.reply_text(
            "❌ Not a supported merchant URL (Binance / Bybit / OKX / Bitget).   /start\n"
            "📤 Turn on auto-forward in ⚙️ Settings to repost messages like this one instead.\n"
            "🗄 For a database: send /database, or paste the connection URI "
            "(mysql://…, postgres://…, redis://…) or the UPSTASH_REDIS_REST_URL + "
            "UPSTASH_REDIS_REST_TOKEN lines straight into this chat.")
    msg = await u.message.reply_text("⏳ Checking merchant…")
    async with httpx.AsyncClient(headers=HEADERS, timeout=15) as cl:
        r = await fetch(cl, m)
    state["merchants"][m.key] = asdict(m); save()
    extra = ""
    s = get_settings()
    if s.get("show_liquidity"):
        if r.get("sell_amount") is not None:
            extra += f"\nSell liq: {fmt_amount(r['sell_amount'])} {m.asset}"
        if r.get("buy_amount") is not None:
            extra += f"\nBuy liq: {fmt_amount(r['buy_amount'])} {m.asset}"
    if r.get("error"):
        extra += f"\n⚠️ {r['error']}"
    await msg.edit_text(f"✅ Added {ICON[m.exchange]} {m.exchange.title()} · {m.nickname or m.merchant_id}\n"
                        f"Sell: {fmt(r['sell'])} · Buy: {fmt(r['buy'])}{extra}")
    await u.message.reply_html(panel_text(), reply_markup=panel())

# ── prices ──
async def get_prices():
    ms = merchants()
    async with httpx.AsyncClient(headers=HEADERS, timeout=15) as cl:
        res = await asyncio.gather(*(fetch(cl, m) for m in ms))
    out = {}
    for m, r in zip(ms, res):
        state["merchants"][m.key] = asdict(m)
        out[m.key] = r
    save(); return out

def report(prices):
    s = get_settings()
    custom_header = s.get("custom_header", "").strip()
    if custom_header:
        header_raw = apply_template(custom_header)
        lines = [header_raw, ""]
    else:
        lines = [f"📊 <b>P2P {ASSET}/{FIAT}</b>\n"]

    custom_body = s.get("custom_body", "").strip()
    for m in merchants():
        r = prices.get(m.key)
        if not r:
            continue
        if custom_body:
            block = apply_body_template(custom_body, m, r).strip()
            if block:
                lines.append(block)
            continue
        nick_display = m.nickname or m.merchant_id
        lines.append(f"{ICON[m.exchange]} <b>{m.exchange.title()}</b> · "
                     f"<a href=\"{m.profile_url}\">{nick_display}</a>")
        if r.get("error"):
            lines.append(f"   ⚠️ {r['error']}\n")
            continue
        sell_price = fmt(r.get("sell"))
        buy_price = fmt(r.get("buy"))
        sell_amt = fmt_amount(r.get("sell_amount")) if s.get("show_liquidity") else None
        buy_amt = fmt_amount(r.get("buy_amount")) if s.get("show_liquidity") else None

        # Prices follow the selected target, just like default Buy/Sell buttons.
        if s.get("price_links", True):
            sell_url = side_links("sell", m, r)["best"]
            buy_url = side_links("buy", m, r)["best"]
            if sell_url:
                sell_price = f'<a href="{sell_url}">{sell_price}</a>'
            if buy_url:
                buy_price = f'<a href="{buy_url}">{buy_price}</a>'

        sell_line = f"   🔴 Best SELL (you buy): <b>{sell_price}</b>"
        sell_line += change_badge(m.key, "sell", r.get("sell"))
        if sell_amt:
            sell_line += f"  💧 {sell_amt} {m.asset}"
        buy_line = f"   🟢 Best BUY  (you sell): <b>{buy_price}</b>"
        buy_line += change_badge(m.key, "buy", r.get("buy"))
        if buy_amt:
            buy_line += f"  💧 {buy_amt} {m.asset}"

        # keep the text lines in the same order as the Buy/Sell buttons
        if buttons_order() == "buy_sell":
            lines.append(buy_line)
            lines.append(sell_line + "\n")
        else:
            lines.append(sell_line)
            lines.append(buy_line + "\n")

    custom_footer = s.get("custom_footer", "").strip()
    if custom_footer:
        lines.append(apply_template(custom_footer))

    return "\n".join(lines).strip()

# ── Buy / Sell button helpers ──
def buy_label_tpl():
    return (get_settings().get("btn_buy_label") or "").strip() or DEFAULT_BUY_LABEL

def sell_label_tpl():
    return (get_settings().get("btn_sell_label") or "").strip() or DEFAULT_SELL_LABEL

def buttons_order():
    return "sell_buy" if get_settings().get("buttons_order") == "sell_buy" else "buy_sell"

def order_label():
    return "🟢 Buy ⬅️ | Sell ➡️ 🔴" if buttons_order() == "buy_sell" else "🔴 Sell ⬅️ | Buy ➡️ 🟢"

def render_btn_label(tpl: str, m: Merchant, price, amount, side: str) -> str:
    """Render a Buy/Sell button caption. Single-pass placeholder substitution."""
    nick = (m.nickname or m.merchant_id or "")
    mapping = {
        "PRICE": fmt(price), "price": fmt(price),
        "AMOUNT": fmt_amount(amount) or "—", "LIQ": fmt_amount(amount) or "—",
        "NICK": nick[:14], "nick": nick[:14], "FULLNICK": nick,
        "EXCHANGE": m.exchange.title(), "exchange": m.exchange,
        "ICON": ICON.get(m.exchange, "💱"),
        "ASSET": ASSET, "asset": ASSET.lower(),
        "FIAT": FIAT, "fiat": FIAT.lower(),
        "PAIR": f"{ASSET}/{FIAT}", "pair": f"{ASSET}/{FIAT}",
        "SIDE": side.upper(), "side": side.lower(),
    }
    keys = sorted(mapping, key=len, reverse=True)
    pattern = re.compile(r"\{(" + "|".join(re.escape(k) for k in keys) + r")\}")
    label = pattern.sub(lambda mm: mapping[mm.group(1)], tpl)
    label = " ".join(label.split())
    if len(label) > 60:
        # too long → drop the merchant nickname first, then hard-truncate
        short = pattern.sub(lambda mm: "" if mm.group(1).lower() in ("nick", "fullnick") else mapping[mm.group(1)], tpl)
        label = " ".join(short.split()) or label
        if len(label) > 60:
            label = label[:59].rstrip() + "…"
    return label or side.upper()

def btn_url(side: str, m: Merchant, r: dict | None = None) -> str:
    """Link behind a Buy/Sell button.

    A custom URL wins; otherwise use the selected target (merchant profile by
    default). Try the other target if unavailable, then the market page.
    """
    custom = (get_settings().get(f"btn_{side}_url") or "").strip()
    if custom:
        # {URL} {AD_URL} {AD_ID} {PRICE} {NICK} {EXCHANGE} {ASSET} {FIAT} {SIDE} …
        return render_template(custom, link_values(side, m, r))
    return side_links(side, m, r)["best"]

def report_keyboard(prices):
    s = get_settings()
    if not s.get("show_buttons", True):
        return None
    rows, count = [], 0
    custom_buttons = extra_buttons()
    for m in merchants():
        r = prices.get(m.key)
        if not r:
            continue
        sell, buy = r.get("sell"), r.get("buy")
        buy_btn = sell_btn = None
        # NOTE: a merchant's BUY ad is where the user sells, and vice-versa —
        # the labels keep the exchange wording, only their order is configurable.
        # Both buttons open the merchant profile by default (btn_link_mode).
        if buy is not None and builtin_button_enabled("buy"):
            buy_url = btn_url("buy", m, r)
            if buy_url:
                buy_btn = B(render_btn_label(buy_label_tpl(), m, buy, r.get("buy_amount"), "buy"),
                            url=buy_url)
        if sell is not None and builtin_button_enabled("sell"):
            sell_url = btn_url("sell", m, r)
            if sell_url:
                sell_btn = B(render_btn_label(sell_label_tpl(), m, sell, r.get("sell_amount"), "sell"),
                             url=sell_url)
        pair = [buy_btn, sell_btn] if buttons_order() == "buy_sell" else [sell_btn, buy_btn]
        merchant_buttons = [button for button in pair if button]
        for button in custom_buttons:
            url = m.profile_url if button["url"] in PROFILE_BUTTON_URLS else button["url"]
            # A missing/broken profile must not invalidate the entire keyboard.
            if valid_extra_button_url(url) and url not in PROFILE_BUTTON_URLS:
                merchant_buttons.append(B(button["label"], url=url))
        remaining = MAX_REPORT_BUTTONS - count
        visible = merchant_buttons[:remaining]
        rows.extend(visible[i:i + 2] for i in range(0, len(visible), 2))
        count += len(visible)
        if len(merchant_buttons) > remaining:
            log.warning("Price-post keyboard capped at %s buttons; reduce merchants or extra buttons",
                        MAX_REPORT_BUTTONS)
            break
    return KB(rows) if rows else None

# ── deletion helpers ──
async def delete_last_message(bot, kind: str = "group"):
    """Delete the previous price message in a destination (group or channel)."""
    chat_id = chat_of(kind)
    mid = state.get(LAST_ID[kind])
    if not chat_id or not mid:
        return False
    try:
        await bot.delete_message(chat_id=chat_id, message_id=mid)
        log.info("Deleted previous %s message %s in %s", kind, mid, chat_id)
        state[LAST_ID[kind]] = None
        state[LAST_TIME[kind]] = None
        save()
        return True
    except Exception as e:
        # message may already be deleted or bot not admin
        log.debug("Could not delete msg %s: %s", mid, e)
        # if message not found, clear state to avoid repeated attempts
        if "not found" in str(e).lower() or "message to delete not found" in str(e).lower() or "BadRequest" in str(type(e)):
            state[LAST_ID[kind]] = None
            state[LAST_TIME[kind]] = None
            save()
        return False

async def delete_last_group_message(bot):
    """Delete the previous price message in the group (the classic behaviour)."""
    return await delete_last_message(bot, "group")

async def post(bot, force=False):
    if not state["merchants"]: return False
    targets = post_targets()
    if not targets: return False
    prices = await get_prices()
    s = get_settings()
    # the ad id is part of the snapshot: when the cheapest/most expensive ad of a
    # merchant changes, the post (and its exact-ad buttons) must be refreshed too
    if s.get("show_liquidity"):
        snap = {k: [v.get("sell"), v.get("buy"), v.get("sell_amount"), v.get("buy_amount"),
                    v.get("sell_ad_id"), v.get("buy_ad_id")] for k, v in prices.items()}
    else:
        snap = {k: [v.get("sell"), v.get("buy"), v.get("sell_ad_id"), v.get("buy_ad_id")]
                for k, v in prices.items()}
    snap["_header"] = s.get("custom_header","")
    snap["_body"] = s.get("custom_body","")
    snap["_footer"] = s.get("custom_footer","")
    snap["_liq"] = s.get("show_liquidity")
    snap["_change"] = show_change()      # the ▲/▼ badge is part of the text
    snap["_btn"] = s.get("show_buttons")
    snap["_btn_order"] = buttons_order()
    snap["_btn_buy"] = s.get("btn_buy_label", "")
    snap["_btn_sell"] = s.get("btn_sell_label", "")
    snap["_btn_buy_url"] = s.get("btn_buy_url", "")
    snap["_btn_sell_url"] = s.get("btn_sell_url", "")
    snap["_btn_buy_enabled"] = builtin_button_enabled("buy")
    snap["_btn_sell_enabled"] = builtin_button_enabled("sell")
    snap["_extra_buttons"] = extra_buttons()  # detached copy: edits must change the snapshot
    snap["_link_mode"] = link_mode()
    snap["_ad_templates"] = ad_templates()
    snap["_price_links"] = bool(s.get("price_links", True))
    # changing the banner — or switching a photo banner for a GIF, or turning the
    # HD delivery off — must repost
    snap["_photo"] = (post_banner(), banner_kind(), banner_hd(), banner_size())
    snap["_button_icons"] = button_icons()
    # The group and the channel each keep their own copy of the snapshot, so a
    # channel added later gets its own post without reposting to the group.
    # A move smaller than the owner's minimum is not worth a message: it stays
    # pending and rides along with the next post that is.
    due = []
    for kind, _ in targets:
        shown = state.get(SNAPSHOT[kind])
        if not (force or snap != shown):
            continue
        if force or min_move() <= 0 or big_enough_move(snap, shown):
            due.append(kind)
        else:
            log.info("%s: price move is under the %.2f%% minimum — not reposting",
                     kind, min_move())
    if not due: return False

    text = report(prices)
    kb = report_keyboard(prices)
    ok = False
    for kind, chat_id in targets:
        if kind not in due:
            continue
        state[SNAPSHOT[kind]] = deepcopy(snap)
        save()
        # Delete previous message if auto_delete enabled (refresh button or update time)
        if s.get("auto_delete", True):
            await delete_last_message(bot, kind)
        try:
            # send_report adds the banner photo when one is configured and the
            # report fits in a caption (see CAPTION_LIMIT); rebuild() lets it
            # retry with plain buttons if Telegram refuses the icons
            sent = await send_report(bot, chat_id, text, kb,
                                     rebuild=lambda: report_keyboard(prices))
            # store new message id and time
            state[LAST_ID[kind]] = sent.message_id
            state[LAST_TIME[kind]] = int(time.time())
            save()
            log.info("Posted new price message %s to %s %s", sent.message_id, kind, chat_id)
            ok = True
        except Exception as e:
            log.warning("Failed to post to %s %s: %s", kind, chat_id, e)
    if ok:
        # what the audience now sees — the next badge and gate compare to this
        remember_posted_prices(prices)
        save()
    return ok

async def auto_post_task(bot) -> bool:
    """Post prices when auto mode is on (and the snapshot changed)."""
    if not state.get("auto"):
        return False
    return bool(await post(bot))

async def cleanup_task(bot) -> bool:
    """Delete group/channel messages once they are older than delete_after_hours."""
    s = get_settings()
    hours = s.get("delete_after_hours", 24)
    if hours <= 0:
        return False  # disabled
    now, done = int(time.time()), False
    for kind in DESTINATIONS:
        chat_id, last_time = chat_of(kind), state.get(LAST_TIME[kind])
        if not chat_id or not last_time or not state.get(LAST_ID[kind]):
            continue
        if now - last_time < hours * 3600:
            continue
        log.info("%s message %s is older than %sh, auto-deleting",
                 kind.capitalize(), state[LAST_ID[kind]], hours)
        try:
            await bot.delete_message(chat_id=chat_id, message_id=state[LAST_ID[kind]])
            state[LAST_ID[kind]] = None
            state[LAST_TIME[kind]] = None
            save()
            done = True
        except Exception as e:
            log.debug("Cleanup delete failed: %s", e)
            # clear if not found
            if "not found" in str(e).lower():
                state[LAST_ID[kind]] = None
                state[LAST_TIME[kind]] = None
                save()
    return done

# ── scheduled work ──
async def job(c: ContextTypes.DEFAULT_TYPE):
    """PTB JobQueue callback — posts prices when they change."""
    try:
        await auto_post_task(c.bot)
    except Exception as e:
        log.warning("auto post failed: %s", e)

async def cleanup_job(c: ContextTypes.DEFAULT_TYPE):
    """PTB JobQueue callback — deletes stale posts, expires anti-scam checks."""
    try:
        await cleanup_task(c.bot)
    except Exception as e:
        log.warning("cleanup failed: %s", e)
    try:
        await sweep_captcha(c.bot)
    except Exception as e:
        log.warning("anti-scam sweep failed: %s", e)
    try:
        await sweep_cleanup_notices(c.bot)
    except Exception as e:
        log.warning("group cleanup sweep failed: %s", e)

# ── buttons ──
def list_kb():
    rows = [[B(f"❌ {ICON[m.exchange]} {m.exchange.title()} · {m.nickname or m.merchant_id}",
               callback_data=f"del:{m.key}")] for m in merchants()]
    return KB(rows + [[B("⬅️ Back", callback_data="panel")]])

async def on_button(u: Update, c: ContextTypes.DEFAULT_TYPE):
    q = u.callback_query
    if not is_admin(u):
        # 🚪 a stranger may press the join check's own two buttons and nothing else
        return await join_gate_button(u, c)
    d = q.data

    if d == "post":
        # The two required first-start steps are exactly what a post needs.
        if not setup_ready():
            await q.answer("⚠️ Finish setup first — the bot needs "
                           f"{setup_needed_note()}.", show_alert=True)
            return await q.message.reply_html(setup_text(), reply_markup=setup_kb(),
                                              disable_web_page_preview=True)
        ok = await post(c.bot, force=True)
        await q.answer("✅ Posted!" if ok else "⚠️ Nothing to post yet — check the group/channel "
                                              "and the merchants", show_alert=not ok)

    elif d == "auto":
        if not state["auto"] and not setup_ready():
            await q.answer("⚠️ Auto needs " + setup_needed_note() + " first.", show_alert=True)
            return await q.message.reply_html(setup_text(), reply_markup=setup_kb(),
                                              disable_web_page_preview=True)
        state["auto"] = not state["auto"]; save(); await q.answer(f"Auto {'ON' if state['auto'] else 'OFF'}")

    elif d in ("setup", "setup_refresh"):
        chat = getattr(u, "effective_chat", None)
        if chat is not None and getattr(chat, "type", "") != "private":
            return await q.answer("Open a private chat with the bot to finish setup.",
                                  show_alert=True)
        remember_private_chat(u)
        if d == "setup_refresh":
            await q.answer("✅ All required steps are done" if setup_ready()
                           else f"{len(setup_missing())} step(s) still to do")
        else:
            await q.answer()
        return await q.edit_message_text(setup_text(), parse_mode="HTML",
                                         reply_markup=setup_kb(),
                                         disable_web_page_preview=True)

    elif d == "setup_merchant":
        chat = getattr(u, "effective_chat", None)
        if chat is not None and getattr(chat, "type", "") != "private":
            return await q.answer("Open a private chat with the bot to add a merchant.",
                                  show_alert=True)
        await q.answer()
        return await q.edit_message_text(
            setup_merchant_text(), parse_mode="HTML",
            reply_markup=KB([[B("📋 Merchants", callback_data="list")],
                             [B("⬅️ Back to setup", callback_data="setup")],
                             [B("🎛 Open panel", callback_data="panel")]]),
            disable_web_page_preview=True)

    elif d == "setgroup_help":
        return await q.answer("Add the bot to your group, then send /setgroup there.", show_alert=True)

    elif d == "setchannel_help":
        return await q.answer("Add the bot to your channel as an admin (it needs the right to "
                              "post and delete messages), then send /setchannel there.",
                              show_alert=True)

    elif d == "channel_menu":
        # 📢 Set channel: the channels the bot has joined, and the ways to add one
        if edit_get(u, "awaiting_custom"):
            edit_pop(u, "awaiting_custom")
        await q.answer()
        return await q.edit_message_text(channel_menu_text(), parse_mode="HTML",
                                         reply_markup=channel_menu_kb())

    elif d == "channel_link_ask":
        edit_set(u, "awaiting_custom", "channel_link")
        await q.answer("🔗 Send the channel's link")
        return await q.edit_message_text(
            "🔗 <b>Add the price channel by link</b>\n\n"
            "Send the channel's link here:\n"
            "• a <b>public</b> one — <code>t.me/name</code>, <code>@name</code>, "
            "<code>t.me/name/12</code> or <code>t.me/s/name</code>\n"
            "• an <b>invite</b> — <code>t.me/+hash</code>\n"
            "• a <b>private</b> one — its <code>t.me/c/1234/5</code> link (<i>Copy link</i> on any "
            "post) or its <code>-100…</code> id\n\n"
            "The bot has to be a <b>member</b> of that channel already; if it is not, the answer "
            "says how to add it. Send /cancel to stop.",
            parse_mode="HTML",
            reply_markup=KB([[B("❌ Cancel", callback_data="channel_menu")]]))

    elif d == "channel_unset":
        # the chat stays in 🗂 — unsetting it is not the same as leaving it
        title = html_escape(state.get("channel_title") or str(state.get("channel")))
        unset_destination("channel")
        await q.answer("🗑 Channel unset")
        return await q.edit_message_text(
            f"🗑 <b>{title}</b> is no longer the price channel — the reports go to the group "
            "only now.", parse_mode="HTML", reply_markup=channel_menu_kb())

    elif d.startswith("pick_channel:"):
        try:
            chat_id = int(d.split(":", 1)[1])
        except (TypeError, ValueError):
            return await q.answer("Bad request", show_alert=True)
        chat = chat_ref(chat_id)
        if chat is None:
            return await q.answer("That chat is gone — the bot is not in it any more.",
                                  show_alert=True)
        get_chat = getattr(c.bot, "get_chat", None)
        if get_chat:                       # a fresh title beats the remembered one
            try:
                fresh = await get_chat(chat_id)
                if getattr(fresh, "id", None) == chat_id:
                    chat = fresh           # anything else is not the chat that was tapped
            except Exception as e:         # left, private, Telegram unhappy — the record is enough
                log.debug("Could not refresh chat %s: %s", chat_id, e)
        done, answer = await apply_price_channel(c.bot, chat)
        await q.answer("📢 Prices go there now" if done else "Not set — see the message",
                       show_alert=not done)
        try:
            return await q.edit_message_text(answer, parse_mode="HTML",
                                             reply_markup=channel_menu_kb())
        except Exception:                  # the answer under the button said it already
            return

    elif d == "fwd_src_pick":
        # 🗂 the chats the bot has joined, offered as ↪️ sources
        if edit_get(u, "awaiting_custom"):
            edit_pop(u, "awaiting_custom")
        await q.answer()
        return await q.edit_message_text(source_picker_text(), parse_mode="HTML",
                                         reply_markup=source_picker_kb())

    elif d.startswith("fwd_src_pick_add:"):
        try:
            chat_id = int(d.split(":", 1)[1])
        except (TypeError, ValueError):
            return await q.answer("Bad request", show_alert=True)
        record = known_chat(chat_id)
        if record is None:
            return await q.answer("That chat is gone — the bot is not in it any more.",
                                  show_alert=True)
        if source_selected(chat_id):
            await q.answer("Already selected")
            return await q.edit_message_text(forward_sources_text(), parse_mode="HTML",
                                             reply_markup=forward_sources_kb())
        if not state.get("group"):
            return await q.answer("Set the destination group first — 👥 Set group.",
                                  show_alert=True)
        chat = ChatRef(chat_id, record.get("title"), record.get("type"), record.get("username"))
        access = await chat_access(c.bot, chat_id)
        remember_known_chat(chat, member=access["member"], admin=access["admin"], save_now=False)
        if not add_forward_source(chat_id, record.get("title"), record.get("type")):
            return await q.answer(f"The limit of {MAX_FORWARD_SOURCES} sources is reached.",
                                  show_alert=True)
        turned_on = not channel_to_group_enabled()
        if turned_on:                      # selecting a source means "use it"
            state["settings"]["channel_to_group"] = True
            save()
        await q.answer("➕ Forwarding from there")
        note = "" if access["member"] else "\n\n" + await source_access_note(c.bot, chat, access)
        try:
            return await q.edit_message_text(
                source_added_text(record.get("title") or chat_id, record.get("type"), turned_on)
                + note, parse_mode="HTML", reply_markup=forward_sources_kb())
        except Exception:                  # the answer under the button said it already
            return

    elif d == "antiscam":
        if edit_get(u, "awaiting_custom"):
            edit_pop(u, "awaiting_custom")
        await q.answer()
        return await q.edit_message_text(antiscam_text(), parse_mode="HTML", reply_markup=antiscam_kb())

    elif d == "captcha_toggle":
        state["settings"]["captcha_enabled"] = not captcha_enabled()
        save()
        await q.answer(f"Verification {'ON' if captcha_enabled() else 'OFF'}")
        return await q.edit_message_text(antiscam_text(), parse_mode="HTML", reply_markup=antiscam_kb())

    elif d == "captcha_edit":
        edit_set(u, "awaiting_custom", "captcha_message")
        await q.answer()
        return await q.edit_message_text(
            "🛡 <b>Send the challenge message</b>\n\n"
            "Shown to every new member while they are muted. It <b>must</b> contain "
            "<code>{WORD}</code> — that is where the random word goes.\n\n"
            "Placeholders: <code>{WORD}</code> <code>{MENTION}</code> <code>{NAME}</code> "
            "<code>{GROUP}</code> <code>{MINUTES}</code> <code>{LEFT}</code> "
            "<code>{ASSET}</code> <code>{FIAT}</code> <code>{PAIR}</code>\n"
            "HTML allowed: &lt;b&gt; &lt;i&gt; &lt;code&gt; &lt;a&gt;\n\n"
            "Example:\n"
            "<code>🛡 {MENTION} type <b>{WORD}</b> to join {GROUP} — {MINUTES} min</code>\n\n"
            "Send /cancel to abort; send <code>default</code> to go back to the built-in text.",
            parse_mode="HTML", reply_markup=KB([[B("❌ Cancel", callback_data="antiscam")]]))

    elif d == "captcha_reset":
        state["settings"]["captcha_message"] = ""
        save()
        await q.answer("♻️ Challenge message reset")
        return await q.edit_message_text(antiscam_text(), parse_mode="HTML", reply_markup=antiscam_kb())

    elif d == "captcha_attempts":
        choices = CAPTCHA_ATTEMPT_CHOICES
        state["settings"]["captcha_attempts"] = choices[
            (choices.index(captcha_attempts()) + 1) % len(choices)]
        save()
        await q.answer(f"Attempts: {captcha_attempts()}")
        return await q.edit_message_text(antiscam_text(), parse_mode="HTML", reply_markup=antiscam_kb())

    elif d == "captcha_timeout":
        choices = CAPTCHA_TIMEOUT_CHOICES
        state["settings"]["captcha_timeout"] = choices[
            (choices.index(captcha_timeout()) + 1) % len(choices)]
        save()
        await q.answer(f"Timeout: {captcha_timeout()} min")
        return await q.edit_message_text(antiscam_text(), parse_mode="HTML", reply_markup=antiscam_kb())

    elif d == "captcha_action":
        state["settings"]["captcha_action"] = CAPTCHA_ACTIONS[
            (CAPTCHA_ACTIONS.index(captcha_action()) + 1) % len(CAPTCHA_ACTIONS)]
        save()
        await q.answer(f"On failure: {CAPTCHA_ACTION_SHORT[captcha_action()]}")
        return await q.edit_message_text(antiscam_text(), parse_mode="HTML", reply_markup=antiscam_kb())

    elif d == "captcha_preview":
        await q.answer("Sending a preview…")
        return await captcha_preview(u, c)

    # ── 🚪 join check: the question a stranger answers ──────────────────────
    elif d == "joinc":
        if edit_get(u, "awaiting_custom"):
            edit_pop(u, "awaiting_custom")
        await q.answer()
        return await q.edit_message_text(join_check_text(), parse_mode="HTML",
                                         reply_markup=join_check_kb())

    elif d == "joinc_toggle":
        state["settings"]["join_check_enabled"] = not join_check_enabled()
        save()
        await q.answer(f"Join check {'ON' if join_check_enabled() else 'OFF'}")
        return await q.edit_message_text(join_check_text(), parse_mode="HTML",
                                         reply_markup=join_check_kb())

    elif d == "joinc_kind":
        kinds = JOIN_CHECK_KINDS
        state["settings"]["join_check_kind"] = kinds[
            (kinds.index(join_check_kind()) + 1) % len(kinds)]
        save()
        note = ""
        if join_check_kind() == "custom" and not join_custom_question()[0]:
            note = " — tap ✍️ Set my own question"
        await q.answer(f"Question: {JOIN_KIND_SHORT[join_check_kind()]}{note}")
        return await q.edit_message_text(join_check_text(), parse_mode="HTML",
                                         reply_markup=join_check_kb())

    elif d == "joinc_attempts":
        choices = JOIN_ATTEMPT_CHOICES
        state["settings"]["join_check_attempts"] = choices[
            (choices.index(join_check_attempts()) + 1) % len(choices)]
        save()
        await q.answer(f"Attempts: {join_check_attempts()}")
        return await q.edit_message_text(join_check_text(), parse_mode="HTML",
                                         reply_markup=join_check_kb())

    elif d == "joinc_timeout":
        choices = JOIN_TIMEOUT_CHOICES
        state["settings"]["join_check_timeout"] = choices[
            (choices.index(join_check_timeout()) + 1) % len(choices)]
        save()
        await q.answer(f"Answer within {join_check_timeout()} min")
        return await q.edit_message_text(join_check_text(), parse_mode="HTML",
                                         reply_markup=join_check_kb())

    elif d == "joinc_lock":
        choices = JOIN_LOCK_CHOICES
        state["settings"]["join_lock_minutes"] = choices[
            (choices.index(join_lock_minutes()) + 1) % len(choices)]
        save()
        await q.answer(f"Cooldown: {JOIN_LOCK_TITLES.get(join_lock_minutes())}")
        return await q.edit_message_text(join_check_text(), parse_mode="HTML",
                                         reply_markup=join_check_kb())

    elif d == "joinc_ask":
        edit_set(u, "awaiting_custom", "join_question")
        await q.answer("Send: question | answer")
        return await q.edit_message_text(
            "🚪 <b>Your own join question</b>\n\n"
            "Send the question and its answer in one message, separated by <b>|</b> — for "
            "example:\n"
            "<code>Which exchange is this bot for? | okx</code>\n\n"
            "The answer is matched without regard to capitals, spaces or punctuation, so "
            "<i>OKX</i>, <i>okx</i> and <i>okx!</i> all pass.\n\n"
            "Send <code>default</code> to go back to the built-in maths sum, or /cancel to "
            "stop.",
            parse_mode="HTML", reply_markup=KB([[B("❌ Cancel", callback_data="joinc")]]))

    elif d == "joinc_preview":
        await q.answer("Sending a preview…")
        return await join_check_preview(u, c)

    elif d == "joinc_welcome":
        edit_set(u, "awaiting_custom", "join_welcome")
        await q.answer("Send the welcome message")
        return await q.edit_message_text(
            "📝 <b>The welcome a verified member gets</b>\n\n"
            "This is the last thing a stranger reads — the place to say where the prices "
            "are and who to ask.\n\n"
            "Placeholders: <code>{NAME}</code> <code>{WHERE}</code> "
            "<code>{CHANNEL}</code> <code>{GROUP}</code> <code>{ASSET}</code> "
            "<code>{FIAT}</code> <code>{PAIR}</code>\n"
            "<code>{WHERE}</code> becomes \"The prices are posted in …\" and is empty when "
            "no chat is set.\n"
            "HTML allowed: &lt;b&gt; &lt;i&gt; &lt;code&gt; &lt;a&gt;\n\n"
            "Send <code>default</code> to go back to the built-in text, or /cancel to stop.",
            parse_mode="HTML", reply_markup=KB([[B("❌ Cancel", callback_data="joinc")]]))

    elif d == "joinc_welcome_reset":
        state["settings"]["join_welcome"] = ""
        save()
        await q.answer("♻️ Welcome message reset")
        return await q.edit_message_text(join_check_text(), parse_mode="HTML",
                                         reply_markup=join_check_kb())

    elif d == "joinc_verified":
        records = join_verified()
        newest = sorted(records.items(), key=lambda item: (item[1] or {}).get("at") or 0,
                        reverse=True)[:8]
        if not newest:
            return await q.answer("Nobody has answered yet.", show_alert=True)
        names = "\n".join(f"• {html_escape((record or {}).get('name') or 'member')}"
                          for _key, record in newest)
        return await q.answer(f"{len(records)} verified:\n{names}"[:900], show_alert=True)

    elif d == "joinc_forget":
        forgotten = forget_join_verified()
        state["join_check"] = {}
        save()
        await q.answer("🗑 Forgotten — they will be asked again"
                       if forgotten else "Nobody to forget")
        return await q.edit_message_text(join_check_text(), parse_mode="HTML",
                                         reply_markup=join_check_kb())

    elif d == "joinc_invites":
        state["join_invites"] = {}
        save()
        await q.answer("♻️ Cached invite links cleared")
        return await q.edit_message_text(join_check_text(), parse_mode="HTML",
                                         reply_markup=join_check_kb())

    elif d == "toggle_forward_target":
        chosen = cycle_forward_target()
        await q.answer(f"📤 Auto-forward: {FORWARD_LABELS[chosen]}")
        try:
            return await q.edit_message_text(settings_text(), parse_mode="HTML", reply_markup=settings_kb())
        except Exception:
            pass

    elif d == "toggle_group_to_channel":
        enabled = toggle_group_to_channel()
        await q.answer(f"↪️ Group → channel: {'ON' if enabled else 'OFF'}")
        return await q.edit_message_text(settings_text(), parse_mode="HTML", reply_markup=settings_kb())

    elif d == "toggle_channel_to_group":
        enabled = toggle_channel_to_group()
        await q.answer(f"↪️ Channel → group: {'ON' if enabled else 'OFF'}")
        try:
            return await q.edit_message_text(settings_text(), parse_mode="HTML", reply_markup=settings_kb())
        except Exception:
            pass

    elif d == "forward_sources":
        if edit_get(u, "awaiting_custom"):
            edit_pop(u, "awaiting_custom")
        await q.answer()
        return await q.edit_message_text(forward_sources_text(), parse_mode="HTML",
                                         reply_markup=forward_sources_kb())

    elif d == "fwd_src_help":
        return await q.answer("Add the bot to that channel or group (as an admin), then send "
                              "/forwardfrom inside it.", show_alert=True)

    elif d == "fwd_src_link_help":
        return await q.answer("Send me the chat's link (t.me/name, @name or t.me/+invite), or "
                              "forward a post from a channel with no public link — a private "
                              "channel. I answer with ➕ to confirm.", show_alert=True)

    elif d in ("fwd_src_offer_add", "fwd_src_offer_no", "fwd_src_offer_post",
               "fwd_src_offer_channel"):
        # ➕ / 📢 / 📤 / ✖️ on "forward from this chat?" — how an admin answers the
        # offer that a link (or, without the 📢, a forwarded post) produced.
        user_id = u.effective_user.id if u.effective_user else None
        record = source_offer(user_id)
        forget_source_offer(user_id)
        if d == "fwd_src_offer_post":
            if not record or record.get("message_id") is None or record.get("from_chat_id") is None:
                return await q.answer("⌛️ This offer expired — send the message again.",
                                      show_alert=True)
            await q.answer("📤 Posting it")
            posted = await repost_to_targets(c.bot, record["from_chat_id"], record["message_id"],
                                             reply_to=q.message)
            try:
                await q.edit_message_text(
                    "📤 Posted without adding that chat as a source." if posted else
                    "⚠️ Nothing was posted — check that 📤 Auto-forward has a destination the "
                    "bot can still post in.", parse_mode="HTML")
            except Exception:              # the answer said it already
                pass
            return
        if d == "fwd_src_offer_no":
            await q.answer("✖️ Nothing done")
            try:
                return await q.edit_message_text("✖️ Nothing was added and the message was not "
                                                 "posted. Send the link (or a post from the chat) "
                                                 "again if you change your mind.", parse_mode="HTML")
            except Exception:
                return
        if not record:
            return await q.answer("⌛️ This offer expired — send the link or forward a post again.",
                                  show_alert=True)
        if d == "fwd_src_offer_channel":
            # 📢 the same link can name the channel the *prices* go to
            chat = ChatRef(record["chat_id"], record.get("title"),
                           record.get("type") or "channel", record.get("username"))
            done, answer = await apply_price_channel(c.bot, chat)
            await q.answer("📢 Prices go there now" if done else "Not set — see the message",
                           show_alert=not done)
            try:
                return await q.edit_message_text(answer, parse_mode="HTML",
                                                 reply_markup=channel_menu_kb())
            except Exception:              # unchanged text — the answer said it already
                return
        turned_on = not channel_to_group_enabled()
        if turned_on:                      # selecting a source means "use it"
            state["settings"]["channel_to_group"] = True
        added = add_forward_source(record["chat_id"], record.get("title"), record.get("type"))
        if turned_on:
            save()                         # add_forward_source already saved the source
        await q.answer("➕ Forwarding from there" if added else "Already selected")
        try:
            return await q.edit_message_text(
                source_added_text(record.get("title") or record["chat_id"], record.get("type"),
                                  turned_on), parse_mode="HTML",
                reply_markup=source_added_kb())
        except Exception:                  # unchanged text — the answer already said it
            pass

    elif d == "fwd_src_toggle" or d == "fwd_src_use_channel" or d.startswith("fwd_src_del:"):
        # ↪️ Forward-from menu: switch the relay, add the price channel, drop one
        if d == "fwd_src_toggle":
            await q.answer(f"↪️ Forward to group: {'ON' if toggle_channel_to_group() else 'OFF'}")
        elif d == "fwd_src_use_channel":
            added = add_forward_source(state.get("channel"), state.get("channel_title"), "channel")
            await q.answer("📢 Forwarding from the price channel" if added else "Already selected")
        else:
            try:
                source_id = int(d.split(":", 1)[1])
            except (TypeError, ValueError):
                return await q.answer("Bad request", show_alert=True)
            dropped = remove_forward_source(source_id)
            await q.answer("🗑 No longer forwarded from there" if dropped else "Already gone")
        try:
            return await q.edit_message_text(forward_sources_text(), parse_mode="HTML",
                                             reply_markup=forward_sources_kb())
        except Exception:                        # unchanged text — the answer said it already
            pass

    elif d.startswith("fwd_undo:"):
        done = await undo_forward(u, c, d.split(":", 1)[1])
        await q.answer("🗑 Deleted" if done else "Already gone")
        if done:
            try:
                return await q.edit_message_text("🗑 Deleted — the message is gone from the "
                                                 "group/channel.", parse_mode="HTML")
            except Exception:
                pass
        return

    elif d.startswith("cap_approve:") or d.startswith("cap_kick:"):
        approve = d.startswith("cap_approve:")
        _, chat_id, user_id = d.split(":")
        try:
            chat_id, user_id = int(chat_id), int(user_id)
        except ValueError:
            return await q.answer("Bad request", show_alert=True)
        who = (await captcha_approve(c.bot, chat_id, user_id) if approve
               else await captcha_kick(c.bot, chat_id, user_id))
        await q.answer("✅ Approved" if approve else "🚫 Removed", show_alert=True)
        try:
            verb = "approved" if approve else "kicked"
            return await q.edit_message_text(f"{'✅' if approve else '🚫'} <b>{who}</b> {verb}.",
                                             parse_mode="HTML")
        except Exception:
            pass

    elif d == "list":
        await q.answer()
        return await q.edit_message_text("📋 <b>Merchants</b> — tap to remove" if state["merchants"]
                                         else "📋 No merchants yet. Paste a URL to add one.",
                                         parse_mode="HTML", reply_markup=list_kb())

    elif d.startswith("del:"):
        state["merchants"].pop(d[4:], None)
        for key in SNAPSHOT.values():            # group and channel both repost
            state[key].pop(d[4:], None)
        save()
        await q.answer("🗑 Removed")
        return await q.edit_message_text("📋 <b>Merchants</b> — tap to remove" if state["merchants"]
                                         else "📋 No merchants yet.",
                                         parse_mode="HTML", reply_markup=list_kb())

    elif d == "settings":
        await q.answer()
        return await q.edit_message_text(settings_text(), parse_mode="HTML", reply_markup=settings_kb())

    elif d == "move_menu":
        await q.answer()
        return await q.edit_message_text(move_menu_text(), parse_mode="HTML",
                                         reply_markup=move_menu_kb())

    elif d == "toggle_change":
        state["settings"]["show_change"] = not show_change()
        save()
        await q.answer(f"▲▼ badge {'ON' if show_change() else 'OFF'}")
        return await q.edit_message_text(move_menu_text(), parse_mode="HTML",
                                         reply_markup=move_menu_kb())

    elif d == "cycle_min_move":
        current = min_move()
        index = MOVE_CHOICES.index(current) if current in MOVE_CHOICES else 0
        nxt = MOVE_CHOICES[(index + 1) % len(MOVE_CHOICES)]
        state["settings"]["min_move"] = nxt
        save()
        await q.answer(f"Repost on {MOVE_TITLES[nxt]}")
        return await q.edit_message_text(move_menu_text(), parse_mode="HTML",
                                         reply_markup=move_menu_kb())

    elif d == "custom_menu":
        await q.answer()
        return await q.edit_message_text(custom_menu_text(), parse_mode="HTML", reply_markup=custom_menu_kb())

    elif d == "tmpl_menu":
        if edit_get(u, "awaiting_custom"):
            edit_pop(u, "awaiting_custom")
        await q.answer()
        return await q.edit_message_text(templates_text(), parse_mode="HTML",
                                         reply_markup=templates_kb())

    elif d.startswith("tmpl_view:"):
        tmpl = message_template(d.split(":", 1)[1])
        if tmpl is None:
            return await q.answer("Unknown template", show_alert=True)
        await q.answer()
        return await q.edit_message_text(template_text(tmpl), parse_mode="HTML",
                                         reply_markup=template_kb(d.split(":", 1)[1]))

    elif d.startswith("tmpl_apply:"):
        template_id = d.split(":", 1)[1]
        tmpl = message_template(template_id)
        if tmpl is None:
            return await q.answer("Unknown template", show_alert=True)
        edit_pop(u, "awaiting_custom")
        apply_message_template(tmpl)
        await q.answer(f"✅ {tmpl['title']} applied")
        return await q.edit_message_text(custom_menu_text(), parse_mode="HTML",
                                         reply_markup=custom_menu_kb())

    elif d == "tmpl_reset":
        edit_pop(u, "awaiting_custom")
        reset_custom_message()
        await q.answer("↩️ Built-in default restored")
        return await q.edit_message_text(templates_text(), parse_mode="HTML",
                                         reply_markup=templates_kb())

    elif d == "button_icons":
        if edit_get(u, "awaiting_custom"):
            edit_pop(u, "awaiting_custom")
        await q.answer()
        return await q.edit_message_text(button_icons_text(), parse_mode="HTML",
                                         reply_markup=button_icons_kb())

    elif d.startswith("icon_menu:"):
        key = icon_key(d.split(":", 1)[1])
        if not key:
            return await q.answer("Unknown emoji", show_alert=True)
        await q.answer()
        return await q.edit_message_text(icon_editor_text(key), parse_mode="HTML",
                                         reply_markup=icon_editor_kb(key))

    elif d.startswith("icon_set:"):
        key = icon_key(d.split(":", 1)[1])
        if not key:
            return await q.answer("Unknown emoji", show_alert=True)
        edit_set(u, "awaiting_custom", f"icon:{key}")
        await q.answer("Forward the emoji or paste its id")
        return await q.edit_message_text(icon_prompt(key), parse_mode="HTML",
                                         reply_markup=KB([[B("❌ Cancel", callback_data=f"icon_menu:{key}")]]))

    elif d.startswith("icon_style:"):
        key = icon_key(d.split(":", 1)[1])
        if not key:
            return await q.answer("Unknown emoji", show_alert=True)
        icons = button_icons()
        current = (icons.get(key) or {}).get("style", "")
        following = list(BUTTON_STYLES) + [""]
        chosen = following[(following.index(current) + 1) % len(following)]
        entry = dict(icons.get(key) or {"icon": ""})
        entry["style"] = chosen
        entry.setdefault("icon", "")
        if entry.get("icon") or entry.get("style"):
            icons[key] = entry
        else:
            icons.pop(key, None)
        state["settings"]["button_icons"] = icons
        save()
        await q.answer(f"Colour: {STYLE_TITLES.get(chosen, 'default')}")
        return await q.edit_message_text(icon_editor_text(key), parse_mode="HTML",
                                         reply_markup=icon_editor_kb(key))

    elif d.startswith("icon_clear:"):
        key = icon_key(d.split(":", 1)[1])
        icons = button_icons()
        icons.pop(key, None)
        state["settings"]["button_icons"] = icons
        save()
        await q.answer("🗑 Icon removed")
        return await q.edit_message_text(icon_editor_text(key), parse_mode="HTML",
                                         reply_markup=icon_editor_kb(key))

    elif d == "banner_menu":
        if edit_get(u, "awaiting_custom"):
            edit_pop(u, "awaiting_custom")
        await q.answer()
        return await q.edit_message_text(banner_text(), parse_mode="HTML", reply_markup=banner_kb())

    elif d == "banner_send":
        edit_set(u, "awaiting_custom", "banner_media")
        await q.answer("Send the photo or GIF")
        return await q.edit_message_text(
            "🖼 <b>Send the photo or GIF for the post banner</b>\n\n"
            "Send a picture and it sits above the prices as a photo; send a GIF and the post "
            "plays it as an animation. Either way the bot stores Telegram's file id, so the "
            "post reuses it without re-uploading.\n\n"
            "📐 <b>Full HD</b> keeps the file you sent: a GIF travels with its own width, height "
            "and duration, and a photo is stored as the largest copy Telegram made of it. The "
            "post your group gets is the one you uploaded, not a preview.\n\n"
            "Send /cancel to stop.",
            parse_mode="HTML", reply_markup=KB([[B("❌ Cancel", callback_data="banner_menu")]]))

    elif d == "banner_url":
        edit_set(u, "awaiting_custom", "banner_url")
        await q.answer("Send the image URL")
        return await q.edit_message_text(
            "🔗 <b>Send the image URL</b>\n\n"
            "An <code>https://</code> link to a picture (JPG/PNG) Telegram can download — for "
            "example a file you host yourself or a CDN link. A link that ends in "
            "<code>.gif</code> is posted as an animation.\n\nSend /cancel to stop.",
            parse_mode="HTML", reply_markup=KB([[B("❌ Cancel", callback_data="banner_menu")]]))

    elif d == "banner_gif_url":
        edit_set(u, "awaiting_custom", "banner_gif_url")
        await q.answer("Send the GIF URL")
        return await q.edit_message_text(
            "🎞 <b>Send the GIF URL</b>\n\n"
            "An <code>https://</code> link to a GIF (or a silent MP4) — it is posted with "
            "<code>sendAnimation</code>, so Telegram plays it in the post, with the prices as "
            "its caption.\n\n"
            "A GIF the group can reach at its full size is a GIF you host yourself: Telegram "
            "downloads the link, so the banner is exactly what the URL serves.\n\n"
            "Send /cancel to stop.",
            parse_mode="HTML", reply_markup=KB([[B("❌ Cancel", callback_data="banner_menu")]]))

    elif d == "banner_hd":
        enabled = toggle_banner_hd()
        await q.answer("📐 Full HD ON — the banner keeps its own size" if enabled
                       else "📐 Full HD OFF")
        return await q.edit_message_text(banner_text(), parse_mode="HTML", reply_markup=banner_kb())

    elif d == "banner_clear":
        set_banner("", "photo")
        save()
        await q.answer("🗑 Banner removed")
        return await q.edit_message_text(banner_text(), parse_mode="HTML", reply_markup=banner_kb())

    elif d == "banner_test":
        await q.answer("Sending a test…")
        return await banner_test(u, c)

    elif d == "database":
        chat = getattr(u, "effective_chat", None)
        if chat is not None and getattr(chat, "type", "") != "private":
            return await q.answer("Manage database settings in a private chat with the bot.",
                                  show_alert=True)
        remember_private_chat(u)
        await q.answer()
        return await q.edit_message_text(database_text(), parse_mode="HTML",
                                         reply_markup=database_kb(),
                                         disable_web_page_preview=True)

    elif d == "db_types":
        chat = getattr(u, "effective_chat", None)
        if chat is not None and getattr(chat, "type", "") != "private":
            return await q.answer("Open a private chat with the bot to set up a database.",
                                  show_alert=True)
        remember_private_chat(u)
        _clear_database_edit(u)
        await q.answer()
        return await q.edit_message_text(
            "🗄 <b>Add / change database</b> — every database type is supported. Pick one; "
            "then either send its connection URI or tap <b>🧩 Enter details step by step</b> "
            "and I ask the server, port, database, user and password one at a time. "
            "I test the connection before switching.\n\n"
            "💡 Picking a type is only a shortcut: a pasted URI is recognized on its own "
            "(<code>mysql://…</code>, <code>postgres://…</code>, <code>mongodb://…</code>, "
            "<code>redis://…</code>, <code>sqlite://…</code> or a .db file path), and the "
            "<code>UPSTASH_REDIS_REST_URL</code> + <code>UPSTASH_REDIS_REST_TOKEN</code> lines "
            "(or Vercel KV's pair) can be pasted together in one message.\n\n"
            "A custom database replaces the current store — your group, merchants and settings "
            "are carried over.",
            parse_mode="HTML", reply_markup=database_type_kb(),
            disable_web_page_preview=True)

    elif d == "db_quick":
        chat = getattr(u, "effective_chat", None)
        if chat is not None and getattr(chat, "type", "") != "private":
            return await q.answer("Open a private chat with the bot to set up a database.",
                                  show_alert=True)
        remember_private_chat(u)
        _clear_database_edit(u)
        await q.answer()
        return await q.edit_message_text(database_provider_text(), parse_mode="HTML",
                                         reply_markup=database_provider_kb(),
                                         disable_web_page_preview=True)

    elif d.startswith("db_preset:"):
        chat = getattr(u, "effective_chat", None)
        if chat is not None and getattr(chat, "type", "") != "private":
            return await q.answer("Open a private chat with the bot to set up a database.",
                                  show_alert=True)
        from database_adapters import field_steps, provider
        preset = provider(d.split(":", 1)[1])
        if preset is None or not field_steps(preset["kind"]):
            return await q.answer("That provider is not available — pick another one.",
                                  show_alert=True)
        remember_private_chat(u)          # a pinned settings copy belongs in this chat
        edits = edits_of(u)
        edits.pop("db_custom_url", None)
        edits["db_kind"] = preset["kind"]
        edits["db_preset"] = preset["id"]
        edits["db_fields"] = {}
        step = _first_step(edits, preset["kind"])
        edits["db_field_step"] = step
        edit_set(u, "awaiting_custom", "database_field")
        await q.answer()
        text, markup = database_field_prompt(u, preset["kind"], step)
        return await q.edit_message_text(
            f"⚡ <b>{preset['label']}</b> — one-tap setup. I already know the port, database, "
            "user and TLS setting; only what is unique to your instance is asked.\n\n" + text,
            parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)

    elif d.startswith("db_type:"):
        chat = getattr(u, "effective_chat", None)
        if chat is not None and getattr(chat, "type", "") != "private":
            return await q.answer("Open a private chat with the bot to set up a database.",
                                  show_alert=True)
        from database_adapters import normalize_kind
        kind = normalize_kind(d.split(":", 1)[1])
        if not kind:
            return await q.answer("Unknown database type.", show_alert=True)
        remember_private_chat(u)          # a pinned settings copy belongs in this chat
        edits = edits_of(u)
        edits.pop("db_custom_url", None)
        edits.pop("db_preset", None)
        edits["db_kind"] = kind
        edit_set(u, "awaiting_custom", "database_uri")
        await q.answer()
        return await q.edit_message_text(
            database_uri_prompt(kind), parse_mode="HTML",
            reply_markup=database_uri_kb(kind),
            disable_web_page_preview=True)

    elif d.startswith("db_fields:"):
        chat = getattr(u, "effective_chat", None)
        if chat is not None and getattr(chat, "type", "") != "private":
            return await q.answer("Open a private chat with the bot to set up a database.",
                                  show_alert=True)
        from database_adapters import field_steps, normalize_kind
        kind = normalize_kind(d.split(":", 1)[1])
        if not kind or not field_steps(kind):
            return await q.answer("Step by step is not available for that database type.",
                                  show_alert=True)
        remember_private_chat(u)
        edits = edits_of(u)
        edits.pop("db_custom_url", None)
        edits.pop("db_preset", None)
        edits["db_kind"] = kind
        edits["db_fields"] = {}
        edits["db_field_step"] = 0
        edit_set(u, "awaiting_custom", "database_field")
        await q.answer()
        text, markup = database_field_prompt(u, kind, 0)
        return await q.edit_message_text(
            "🧩 No connection URI to write: I ask one question at a time, and the bot tests the "
            "connection when the last answer is in.\n\n" + text,
            parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)

    elif d == "db_field_default":
        if edit_get(u, "awaiting_custom") != "database_field":
            return await q.answer("That question has already been answered.", show_alert=True)
        await q.answer()
        return await database_field_answer(u, None, reply=_reply_to(q.message))

    elif d == "db_sqlite_default":
        chat = getattr(u, "effective_chat", None)
        if chat is not None and getattr(chat, "type", "") != "private":
            return await q.answer("Open a private chat with the bot to set up a database.",
                                  show_alert=True)
        if storage.serverless_host():
            return await q.answer("A serverless host cannot keep a local file — connect a remote "
                                  "database instead.", show_alert=True)
        from database_adapters import default_sqlite_path
        remember_private_chat(u)
        await q.answer()
        okay, detail = set_custom_database_uri("sqlite", default_sqlite_path(), update=u)
        if not okay:
            return await q.message.reply_html(f"❌ {html_escape(detail)}",
                                              reply_markup=database_type_kb())
        return await reply_database_selected(u, reply=_reply_to(q.message))

    elif d == "db_skip":
        state["db_setup_offered"] = True
        save()
        await q.answer("OK — add one later with /database")
        return await q.edit_message_text(
            "👌 No problem — the bot keeps running as it is.\n\n"
            "Add a database anytime with /database (or ⚙️ Settings → 🗄 Database). All types "
            "are supported: MySQL / MariaDB, PostgreSQL, MongoDB, Redis, SQLite, and Redis "
            "REST (Upstash / Vercel KV).",
            parse_mode="HTML",
            reply_markup=KB([[B("🗄 Add database", callback_data="db_types"),
                              B("🎛 Panel", callback_data="panel")]]),
            disable_web_page_preview=True)

    elif d == "db_custom":
        chat = getattr(u, "effective_chat", None)
        if chat is not None and getattr(chat, "type", "") != "private":
            return await q.answer("Open the bot in a private chat before sending database credentials.",
                                  show_alert=True)
        remember_private_chat(u)          # a pinned settings copy belongs in this chat
        edits = edits_of(u)
        edits.pop("db_custom_url", None)
        edits.pop("db_kind", None)
        edits.pop("db_preset", None)
        edit_set(u, "awaiting_custom", "database_url")
        await q.answer("Send the custom Redis REST URL")
        return await q.edit_message_text(
            "➕ <b>Set a custom database</b>\n\n"
            "Send the Redis-compatible <b>REST URL</b> for your database. It must be an "
            "<code>https://</code> endpoint (or <code>http://</code> for a private/self-hosted "
            "service). The bot tests it before switching and carries your current state over.\n\n"
            "⚡ <b>Fastest:</b> paste the two lines your provider shows — for example:\n"
            "<code>UPSTASH_REDIS_REST_URL=\"https://…upstash.io\"</code>\n"
            "<code>UPSTASH_REDIS_REST_TOKEN=\"…\"</code>\n"
            "Both lines in one message is enough; the URL alone also works and I ask for the "
            "token next. (Vercel KV's <code>KV_REST_API_URL</code> + "
            "<code>KV_REST_API_TOKEN</code> pair is recognized just the same.)\n\n"
            "Keep the URL and token in this private chat — never send them to a group. "
            "Send /cancel to stop.",
            parse_mode="HTML", reply_markup=KB([[B("❌ Cancel", callback_data="db_cancel")]]))

    elif d == "db_cancel":
        _clear_database_edit(u)
        await q.answer("Database setup cancelled")
        return await q.edit_message_text(database_text(), parse_mode="HTML",
                                         reply_markup=database_kb(),
                                         disable_web_page_preview=True)

    elif d == "db_reset":
        chat = getattr(u, "effective_chat", None)
        if chat is not None and getattr(chat, "type", "") != "private":
            return await q.answer("Manage database settings in a private chat with the bot.",
                                  show_alert=True)
        remember_private_chat(u)
        okay, detail = use_deployment_database()
        await q.answer("Deployment database selected" if okay else "Could not switch database",
                       show_alert=not okay)
        return await q.edit_message_text(
            (database_text() if okay else f"⚠️ {html_escape(detail)}\n\n{database_text()}"),
            parse_mode="HTML", reply_markup=database_kb(),
            disable_web_page_preview=True)

    elif d == "db_check":
        # Re-read settings saved in the bootstrap store, then test the selected
        # database rather than merely checking whether credentials are present.
        try:
            import runtime_config
            runtime_config.apply(BASE_DIR)
        except Exception as e:
            log.warning("Stored settings unavailable: %s", e)
        rebuild_store()
        refresh_state()
        healthy, detail = db_health(force=True) if db_is_persistent() else (False, "")
        if db_is_persistent() and not healthy:
            answer = f"State store: not connected ⚠️ — {_brief_detail(detail)}"
        else:
            answer = f"State store: {'connected ✅' if healthy else 'not connected ⚠️'}"
        await q.answer(answer)
        return await q.edit_message_text(database_text(), parse_mode="HTML",
                                         reply_markup=database_kb(),
                                         disable_web_page_preview=True)

    elif d == "buttons_menu":
        if edit_get(u, "awaiting_custom"):
            edit_pop(u, "awaiting_custom")
        await q.answer()
        return await q.edit_message_text(buttons_menu_text(), parse_mode="HTML", reply_markup=buttons_menu_kb())

    elif d in ("remove_buy_button", "remove_sell_button", "restore_buy_button", "restore_sell_button"):
        action, side, _ = d.split("_")
        state["settings"][f"btn_{side}_enabled"] = action == "restore"
        save()
        await q.answer(f"{side.upper()} button {'restored' if action == 'restore' else 'removed'}")
        return await q.edit_message_text(buttons_menu_text(), parse_mode="HTML", reply_markup=buttons_menu_kb())

    elif d == "extra_buttons":
        if edit_get(u, "awaiting_custom"):
            edit_pop(u, "awaiting_custom")
        await q.answer()
        return await q.edit_message_text(extra_buttons_text(), parse_mode="HTML", reply_markup=extra_buttons_kb())

    elif d == "extra_add":
        if len(extra_buttons()) >= MAX_EXTRA_BUTTONS:
            return await q.answer(f"Limit: {MAX_EXTRA_BUTTONS} extra buttons. Delete one first.", show_alert=True)
        edit_set(u, "awaiting_custom", "extra_add_label")
        await q.answer()
        return await q.edit_message_text(extra_button_prompt("label"), parse_mode="HTML",
                                          reply_markup=KB([[B("❌ Cancel", callback_data="cancel_edit")]]))

    elif d.startswith(("extra_button:", "extra_label:", "extra_url:", "extra_remove:", "extra_delete:")):
        action, ident = d.split(":", 1)
        button = extra_button(ident)
        if button is None:
            return await q.answer("This button no longer exists. Open Manage buttons again.", show_alert=True)
        if action == "extra_button":
            if edit_get(u, "awaiting_custom"):
                edit_pop(u, "awaiting_custom")
            await q.answer()
            return await q.edit_message_text(extra_button_text(button), parse_mode="HTML",
                                              reply_markup=extra_button_kb(ident))
        if action in ("extra_label", "extra_url"):
            field = "label" if action == "extra_label" else "url"
            edit_set(u, "awaiting_custom", d)
            await q.answer()
            return await q.edit_message_text(
                extra_button_prompt(field) + f"\n\nCurrent: <code>{html_escape(button[field])}</code>",
                parse_mode="HTML", reply_markup=KB([[B("❌ Cancel", callback_data="cancel_edit")]]))
        if action == "extra_remove":
            await q.answer()
            return await q.edit_message_text(
                f"🗑 Delete <b>{html_escape(button['label'])}</b> from future price posts?",
                parse_mode="HTML", reply_markup=KB([
                    [B("🗑 Delete", callback_data=f"extra_delete:{ident}"),
                     B("Keep button", callback_data=f"extra_button:{ident}")]]))
        state["settings"]["extra_buttons"] = [item for item in extra_buttons() if item["id"] != ident]
        edit_pop(u, "awaiting_custom")
        await q.answer("Button deleted")
        return await q.edit_message_text(extra_buttons_text(), parse_mode="HTML", reply_markup=extra_buttons_kb())

    elif d == "adlink_menu":
        await q.answer()
        return await q.edit_message_text(adlink_menu_text(), parse_mode="HTML", reply_markup=adlink_menu_kb())

    elif d == "toggle_link_mode":
        state["settings"]["btn_link_mode"] = "profile" if link_mode() == "ad" else "ad"
        save()
        await q.answer("Buttons open the EXACT ad 🎯" if link_mode() == "ad"
                       else "Buttons open the merchant profile 👤")
        if "Ad links" in (q.message.text or ""):
            return await q.edit_message_text(adlink_menu_text(), parse_mode="HTML", reply_markup=adlink_menu_kb())
        if "Buy / Sell buttons" in (q.message.text or ""):
            return await q.edit_message_text(buttons_menu_text(), parse_mode="HTML", reply_markup=buttons_menu_kb())
        try:
            return await q.edit_message_text(settings_text(), parse_mode="HTML", reply_markup=settings_kb())
        except Exception:
            pass

    elif d == "toggle_price_links":
        state["settings"]["price_links"] = not state["settings"].get("price_links", True)
        save()
        await q.answer(f"Clickable prices {'ON' if state['settings']['price_links'] else 'OFF'}")
        try:
            if "Ad links" in (q.message.text or ""):
                return await q.edit_message_text(adlink_menu_text(), parse_mode="HTML", reply_markup=adlink_menu_kb())
            return await q.edit_message_text(settings_text(), parse_mode="HTML", reply_markup=settings_kb())
        except Exception:
            pass

    elif d == "reset_adlinks":
        reset_adlinks()
        await q.answer("♻️ Ad link templates reset")
        return await q.edit_message_text(adlink_menu_text(), parse_mode="HTML", reply_markup=adlink_menu_kb())

    elif d.startswith("edit_adlink:"):
        ex = d.split(":", 1)[1]
        if ex not in EXCHANGE_NAMES:
            return await q.answer()
        edit_set(u, "awaiting_custom", f"adlink:{ex}")
        tpl = ad_templates().get(ex, "")
        await q.answer()
        return await q.edit_message_text(
            f"{ICON.get(ex, '💱')} <b>{ex.title()} ad link template</b>\n\n"
            "Placeholders:\n"
            "• <code>{AD_ID}</code> — the ad id from the exchange API\n"
            "• <code>{TAKER_SIDE}</code> / <code>{SIDE}</code> — buy / sell\n"
            "• <code>{ASSET}</code> <code>{ASSET_LOWER}</code> <code>{FIAT}</code> <code>{FIAT_LOWER}</code>\n"
            "• <code>{URL}</code> <code>{NICK}</code> <code>{EXCHANGE}</code> <code>{ACTION_TYPE}</code>\n\n"
            f"Current:\n<code>{html_escape(tpl)}</code>\n\n"
            "Send the new template (must start with <code>https://</code>), "
            "send <code>default</code> to restore the built-in one, or /cancel to abort.",
            parse_mode="HTML",
            reply_markup=KB([[B("❌ Cancel", callback_data="cancel_edit")]])
        )

    elif d == "toggle_btn_order":
        state["settings"]["buttons_order"] = "sell_buy" if buttons_order() == "buy_sell" else "buy_sell"
        save()
        await q.answer("Buy left / Sell right" if buttons_order() == "buy_sell" else "Sell left / Buy right")
        try:
            return await q.edit_message_text(buttons_menu_text(), parse_mode="HTML", reply_markup=buttons_menu_kb())
        except Exception:
            pass

    elif d in ("edit_buy_label", "edit_sell_label"):
        side = "buy" if d == "edit_buy_label" else "sell"
        edit_set(u, "awaiting_custom", f"{side}_label")
        icon = "🟢" if side == "buy" else "🔴"
        default_tpl = DEFAULT_BUY_LABEL if side == "buy" else DEFAULT_SELL_LABEL
        cur = state["settings"].get(f"btn_{side}_label") or f"{default_tpl}   (default)"
        await q.answer()
        return await q.edit_message_text(
            f"{icon} <b>Send the new {side.upper()} button label</b>\n\n"
            "Placeholders:\n"
            "• <code>{PRICE}</code> — the price\n"
            "• <code>{NICK}</code> — merchant nickname (max 14 chars) · <code>{FULLNICK}</code> — full\n"
            "• <code>{EXCHANGE}</code> <code>{ICON}</code> — exchange name / emoji\n"
            "• <code>{AMOUNT}</code> — available liquidity\n"
            f"• <code>{{ASSET}}</code> = {ASSET} · <code>{{FIAT}}</code> = {FIAT} · <code>{{PAIR}}</code> = {ASSET}/{FIAT}\n"
            "• <code>{SIDE}</code> = BUY / SELL\n\n"
            f"Current:\n<code>{html_escape(cur)}</code>\n\n"
            f"Example:\n<code>{icon} {side.upper()} {{PRICE}} {{FIAT}} · {{NICK}}</code>\n\n"
            "Send <code>default</code> to restore the default label, or /cancel to abort.",
            parse_mode="HTML",
            reply_markup=KB([[B("❌ Cancel", callback_data="cancel_edit")]])
        )

    elif d in ("edit_buy_url", "edit_sell_url"):
        side = "buy" if d == "edit_buy_url" else "sell"
        edit_set(u, "awaiting_custom", f"{side}_url")
        icon = "🟢" if side == "buy" else "🔴"
        default_url = "(merchant profile URL)" if link_mode() == "profile" else "(ad link template)"
        cur = state["settings"].get(f"btn_{side}_url") or default_url
        await q.answer()
        return await q.edit_message_text(
            f"{icon} <b>Send the new {side.upper()} button link</b>\n\n"
            "Without a custom link, the button follows the selected Target (default: merchant profile).\n"
            "You can send your own link (e.g. your support chat or a referral page).\n\n"
            "Placeholders: <code>{URL}</code> <code>{NICK}</code> <code>{EXCHANGE}</code> "
            "<code>{ASSET}</code> <code>{FIAT}</code>\n\n"
            f"Current:\n<code>{html_escape(cur)}</code>\n\n"
            "Send <code>default</code> to clear the override and use the selected Target, or /cancel to abort.",
            parse_mode="HTML",
            reply_markup=KB([[B("❌ Cancel", callback_data="cancel_edit")]])
        )

    elif d in ("reset_buttons", "reset_buttons_confirm"):
        if d == "reset_buttons" and extra_buttons():
            await q.answer()
            return await q.edit_message_text(
                "♻️ Reset all buttons? This deletes the extra buttons and restores BUY/SELL with profile links.",
                reply_markup=KB([[B("Reset all buttons", callback_data="reset_buttons_confirm"),
                                   B("Cancel", callback_data="buttons_menu")]]))
        for k in ("btn_buy_label", "btn_sell_label", "btn_buy_url", "btn_sell_url",
                  "btn_buy_enabled", "btn_sell_enabled", "extra_buttons", "show_buttons",
                  "buttons_order", "btn_link_mode"):
            state["settings"][k] = deepcopy(DEFAULT_SETTINGS[k])
        edit_pop(u, "awaiting_custom")
        await q.answer("♻️ Buttons reset to default")
        return await q.edit_message_text(buttons_menu_text(), parse_mode="HTML", reply_markup=buttons_menu_kb())

    elif d == "toggle_liquidity":
        state["settings"]["show_liquidity"] = not state["settings"].get("show_liquidity", False)
        save()
        await q.answer(f"Liquidity {'ON' if state['settings']['show_liquidity'] else 'OFF'}")
        try:
            if "Settings" in q.message.text_html or "Settings" in (q.message.text or ""):
                return await q.edit_message_text(settings_text(), parse_mode="HTML", reply_markup=settings_kb())
        except:
            pass

    elif d == "toggle_buttons":
        state["settings"]["show_buttons"] = not state["settings"].get("show_buttons", True)
        save()
        await q.answer(f"Buttons {'ON' if state['settings']['show_buttons'] else 'OFF'}")
        cur_txt = q.message.text or ""
        try:
            if "Buy / Sell buttons" in cur_txt:
                return await q.edit_message_text(buttons_menu_text(), parse_mode="HTML", reply_markup=buttons_menu_kb())
            if "Settings" in cur_txt or "⚙️" in cur_txt:
                return await q.edit_message_text(settings_text(), parse_mode="HTML", reply_markup=settings_kb())
        except Exception:
            pass

    elif d == "toggle_autodelete":
        state["settings"]["auto_delete"] = not state["settings"].get("auto_delete", True)
        save()
        await q.answer(f"Auto-delete {'ON' if state['settings']['auto_delete'] else 'OFF'}")
        try:
            return await q.edit_message_text(settings_text(), parse_mode="HTML", reply_markup=settings_kb())
        except:
            pass

    elif d == "toggle_delete_hours":
        # cycle through 0, 6, 12, 24, 48
        options = [0, 6, 12, 24, 48]
        cur = state["settings"].get("delete_after_hours", 24)
        try:
            idx = options.index(cur)
            nxt = options[(idx + 1) % len(options)]
        except:
            nxt = 24
        state["settings"]["delete_after_hours"] = nxt
        save()
        await q.answer(f"Delete after {nxt}h" if nxt else "Never auto-delete")
        try:
            return await q.edit_message_text(settings_text(), parse_mode="HTML", reply_markup=settings_kb())
        except:
            pass

    elif d == "edit_header":
        edit_set(u, "awaiting_custom", "header")
        await q.answer()
        return await q.edit_message_text(
            "📝 <b>Send new custom HEADER now</b>\n\n"
            "You can use:\n"
            f"• <code>{{ASSET}}</code> = {ASSET}\n"
            f"• <code>{{FIAT}}</code> = {FIAT}\n"
            "• HTML tags like &lt;b&gt;bold&lt;/b&gt;\n\n"
            "Current:\n"
            f"<code>{state['settings'].get('custom_header') or '(default)'}</code>\n\n"
            "Send the new header text, or /cancel to abort.",
            parse_mode="HTML",
            reply_markup=KB([[B("❌ Cancel", callback_data="cancel_edit")]])
        )

    elif d == "edit_body":
        edit_set(u, "awaiting_custom", "body")
        await q.answer()
        return await q.edit_message_text(
            "📝 <b>Send new custom BODY now</b>\n\n"
            "The body is repeated once per merchant in the group post.\n\n"
            "Placeholders:\n"
            "• <code>{ICON}</code> <code>{EXCHANGE}</code> <code>{NICK}</code>\n"
            "• <code>{SELL}</code> <code>{BUY}</code> — best prices\n"
            "• <code>{SELL_AMOUNT}</code> <code>{BUY_AMOUNT}</code> — liquidity\n"
            "• <code>{LINK}</code> — clickable merchant name\n"
            "• <code>{URL}</code> — merchant profile link\n"
            "• <code>{ERROR}</code> — fetch error (if any)\n"
            f"• <code>{{ASSET}}</code> = {ASSET} · <code>{{FIAT}}</code> = {FIAT} · <code>{{PAIR}}</code> = {ASSET}/{FIAT}\n"
            "• HTML tags and new lines are supported\n\n"
            "Example (default look):\n"
            "<code>{ICON} &lt;b&gt;{EXCHANGE}&lt;/b&gt; · {LINK}\n"
            "🔴 Sell: &lt;b&gt;{SELL}&lt;/b&gt; 💧 {SELL_AMOUNT} {ASSET}\n"
            "🟢 Buy: &lt;b&gt;{BUY}&lt;/b&gt; 💧 {BUY_AMOUNT} {ASSET}</code>\n\n"
            "Current:\n"
            f"<code>{state['settings'].get('custom_body') or '(default)'}</code>\n\n"
            "Send the new body text, or /cancel to abort.",
            parse_mode="HTML",
            reply_markup=KB([[B("❌ Cancel", callback_data="cancel_edit")]])
        )

    elif d == "edit_footer":
        edit_set(u, "awaiting_custom", "footer")
        await q.answer()
        return await q.edit_message_text(
            "📝 <b>Send new custom FOOTER now</b>\n\n"
            "You can use:\n"
            f"• <code>{{ASSET}}</code> = {ASSET}\n"
            f"• <code>{{FIAT}}</code> = {FIAT}\n"
            "• HTML tags\n\n"
            "Current:\n"
            f"<code>{state['settings'].get('custom_footer') or '(none)'}</code>\n\n"
            "Send the new footer text, or /cancel to abort.",
            parse_mode="HTML",
            reply_markup=KB([[B("❌ Cancel", callback_data="cancel_edit")]])
        )

    elif d == "toggle_joinleft":
        state["settings"]["delete_join_left"] = not state["settings"].get("delete_join_left", True)
        save()
        await q.answer(f"Delete join/left msgs {'ON' if state['settings']['delete_join_left'] else 'OFF'}")
        try:
            return await q.edit_message_text(settings_text(), parse_mode="HTML", reply_markup=settings_kb())
        except:
            pass

    # ── 🧹 group cleanup ──
    elif d == "cleanup_menu":
        if edit_get(u, "awaiting_custom"):
            edit_pop(u, "awaiting_custom")
        await q.answer()
        return await q.edit_message_text(cleanup_text(), parse_mode="HTML", reply_markup=cleanup_kb())

    elif d == "cleanup_toggle":
        state["settings"][CLEANUP_MASTER_KEY] = not cleanup_enabled()
        save()
        await q.answer(f"🧹 Group cleanup {'ON' if cleanup_enabled() else 'OFF'}")
        return await q.edit_message_text(cleanup_text(), parse_mode="HTML", reply_markup=cleanup_kb())

    elif d.startswith("cleanup_rule:"):
        key = d.split(":", 1)[1]
        if key not in CLEANUP_RULE_KEYS:
            return await q.answer("Unknown rule", show_alert=True)
        state["settings"][key] = not state["settings"].get(key, DEFAULT_SETTINGS[key])
        save()
        await q.answer(f"{CLEANUP_RULE_LABELS[key]}: "
                       f"{'ON' if state['settings'][key] else 'OFF'}")
        return await q.edit_message_text(cleanup_text(), parse_mode="HTML", reply_markup=cleanup_kb())

    elif d == "cleanup_notify":
        mode = cycle_cleanup_notify()
        await q.answer(f"After a removal: {CLEANUP_NOTIFY_SHORT[mode]}")
        return await q.edit_message_text(cleanup_text(), parse_mode="HTML", reply_markup=cleanup_kb())

    elif d == "cleanup_notices":
        # the group warnings that are still on screen go away at once
        gone = await sweep_cleanup_notices(c.bot)
        await q.answer(f"🧹 {gone} warning(s) removed" if gone else "No warning on screen")
        return await q.edit_message_text(cleanup_text(), parse_mode="HTML", reply_markup=cleanup_kb())

    elif d == "clear_custom":
        state["settings"]["custom_header"] = ""
        state["settings"]["custom_body"] = ""
        state["settings"]["custom_footer"] = ""
        save()
        await q.answer("🗑 Custom message cleared")
        return await q.edit_message_text(custom_menu_text(), parse_mode="HTML", reply_markup=custom_menu_kb())

    elif d == "cancel_edit":
        edit_pop(u, "awaiting_custom")
        await q.answer("Cancelled")
        return await q.edit_message_text(panel_text(), parse_mode="HTML", reply_markup=panel())

    elif d == "preview":
        await q.answer("Generating preview…")
        if state["merchants"]:
            prices = await get_prices()
        else:
            prices = {}
        text = report(prices) if prices else (
            f"{apply_template(state['settings'].get('custom_header')) or f'📊 P2P {ASSET}/{FIAT}'}\n\n"
            f"<i>No merchants yet. Add one to see prices.</i>\n\n"
            f"{apply_template(state['settings'].get('custom_footer')) or ''}"
        )
        kb = report_keyboard(prices) if prices else None
        body = f"👁 <b>Preview - how it will look in group:</b>\n\n{text}"
        try:
            # the banner and its caption limit apply here too, so the preview
            # shows what the group will actually get
            await send_report(c.bot, q.message.chat_id, body, kb,
                              rebuild=lambda: report_keyboard(prices))
        except Exception as e:
            await c.bot.send_message(q.message.chat_id, f"Preview error: {e}\n\n{text[:3000]}", parse_mode="HTML")
        return

    elif d == "panel":
        await q.answer()

    else:
        await q.answer()
        return

    try: await q.edit_message_text(panel_text(), parse_mode="HTML", reply_markup=panel())
    except Exception: pass

async def cancel_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    if not is_admin(u): return
    awaiting = edit_get(u, "awaiting_custom")
    if awaiting:
        if awaiting in ("database_url", "database_token", "database_uri", "database_field"):
            _clear_database_edit(u)
            await u.message.reply_html("❌ Database setup cancelled.\n\n" + database_text(),
                                       reply_markup=database_kb())
        else:
            edit_pop(u, "awaiting_custom")
            await u.message.reply_text("❌ Editing cancelled.", reply_markup=panel())
    else:
        await u.message.reply_text("Nothing to cancel.", reply_markup=panel())

async def database_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """/database — check, connect or switch the bot's state database.

    A connection right in the command works too:
    ``/database postgres://user:password@host:5432/p2p`` (or a SQLite file
    name, or a REST endpoint — the plain-text command cannot carry a two-line
    pair, but pasting those lines as a message works at any time).
    """
    if not is_admin(u): return
    chat = getattr(u, "effective_chat", None)
    if chat is not None and getattr(chat, "type", "") != "private":
        return await u.message.reply_text("Open a private chat with the bot to manage database settings.")
    remember_private_chat(u)              # a pinned settings copy belongs in this chat
    text = " ".join(str(part) for part in (getattr(c, "args", None) or [])).strip()
    if text:
        if await handle_database_paste(u, text, edit_get(u, "awaiting_custom")):
            return
        return await u.message.reply_html(
            f"❌ That is not a database connection I recognize. Send a connection URI "
            f"(<code>{html_escape(database_example('postgres'))}</code>), a SQLite file name, "
            "or the two REST lines as a message.\n\n" + database_text(),
            reply_markup=database_kb(), disable_web_page_preview=True)
    await u.message.reply_html(database_text(), reply_markup=database_kb(),
                               disable_web_page_preview=True)

def preview_payload():
    """The exact text + keyboard the group post would use (no network calls)."""
    if state["merchants"]:
        return None, None                       # prices are fetched by the callers
    text = (f"{apply_template(state['settings'].get('custom_header')) or f'📊 P2P {ASSET}/{FIAT}'}"
            "\n\n<i>No merchants yet — add one by pasting a merchant URL here.</i>")
    return text, None


async def preview_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    if not is_admin(u) or u.effective_chat.type != "private": return
    if state["merchants"]:
        prices = await get_prices()
        text = report(prices)
        kb = report_keyboard(prices)
    else:
        text, kb = preview_payload()
    # Same delivery path as the group post, so the banner (and the caption
    # fallback) is previewed honestly.
    await send_report(c.bot, u.effective_chat.id, text, kb)


async def captcha_preview(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """Send the admin the anti-scam challenge with a sample word."""
    chat_id = u.effective_user.id
    word = new_captcha_word()
    text = render_captcha(captcha_message(), word=word, name="New Member", user_id=chat_id,
                          group=state.get("group_title") or "your group",
                          minutes=captcha_timeout(), left=captcha_attempts())
    await c.bot.send_message(chat_id, text, parse_mode="HTML", disable_web_page_preview=True)
    await c.bot.send_message(
        chat_id,
        "👆 That is what a new member sees in the group while they are muted "
        "(the word is different every time).\n"
        f"After <b>{captcha_attempts()}</b> wrong words or <b>{captcha_timeout()} minutes</b> "
        f"the bot <b>{CAPTCHA_ACTION_TITLES[captcha_action()]}</b> and asks you what to do.",
        parse_mode="HTML", reply_markup=antiscam_kb())


async def banner_test(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """Send the admin the post exactly as the group receives it, banner and size included."""
    if state["merchants"]:
        prices = await get_prices()
        text = report(prices)
        kb = report_keyboard(prices)
    else:
        text, kb = preview_payload()
    sent = await send_report(c.bot, u.effective_user.id, text, kb)
    if (getattr(sent, "photo", None) or getattr(sent, "animation", None)
            or getattr(sent, "document", None)):
        note = "✅ That is the post with your banner."
        if getattr(sent, "document", None):
            note += ("\n📎 Telegram would not play that GIF, so the file itself went out — with "
                     "the prices in its caption and none of its quality given away.")
            hd = {}
        else:
            hd = banner_send_kwargs()
        if hd:                                  # what Telegram was told to render it at
            note += f"\n📐 Full HD — the GIF goes out at its own {hd['width']}×{hd['height']}."
        elif banner_hd():
            note += "\n📐 Full HD — the file is posted as it is, at whatever size it holds."
        else:
            note += "\n📐 Full HD is OFF, so Telegram may show a smaller preview of the GIF."
    else:
        note = ("ℹ️ No banner was used: either none is set, or the report is longer than "
                f"{CAPTION_LIMIT} characters so Telegram would reject the caption.")
    await c.bot.send_message(u.effective_user.id, note, reply_markup=banner_kb())

async def error_handler(update, context):
    """Report a crashed handler — with its traceback, and not only to the log.

    Polling installs show the traceback on the terminal. A Vercel deployment has
    no terminal: the webhook still answers Telegram ``200``, so the update is
    never retried and the owner sees a bot that simply ignores them. Logging the
    exception (not just its message) puts it in the deployment's Logs, and one
    short reply in the admin's private chat turns "the bot is dead" into
    something they can act on. Groups stay clean, strangers get no error spam.
    """
    error = getattr(context, "error", None)
    log.error("Update %s caused error %s", update, error, exc_info=error)
    chat = getattr(update, "effective_chat", None) if update is not None else None
    if chat is None or getattr(chat, "type", "") != "private":
        return
    try:
        if not is_admin(update):
            return
    except Exception:                                  # unusual update without a user
        return
    try:
        await context.bot.send_message(
            chat.id,
            "⚠️ Something went wrong while handling that — the details are in the "
            "deployment logs (Vercel → your project → Logs, or the terminal). "
            "Send /start to carry on.")
    except Exception:                                  # the error reply must never raise
        log.debug("could not report the error to %s", chat.id)

# ── run ──
PRIVATE_COMMANDS = [
    BotCommand("start", "Open the bot control panel"),
    BotCommand("verify", "Join check — the question, or the price-chat links"),
]
ADMIN_PRIVATE_COMMANDS = [
    BotCommand("start", "Open the bot control panel"),
    BotCommand("joincheck", "The 🚪 question a new user answers"),
    BotCommand("setgroup", "Set the group for price updates"),
    BotCommand("setchannel", "Set the price channel — pick one or send its link"),
    BotCommand("forwardfrom", "Set up forwarding from this chat"),
    BotCommand("stopforward", "Stop forwarding from this chat"),
    BotCommand("preview", "Preview the price report"),
    BotCommand("cleanup", "Group cleanup — remove useless messages"),
    BotCommand("database", "Check the database connection"),
    BotCommand("cancel", "Cancel the current action"),
]


async def configure_bot_commands(bot, *, include_setup: bool = False):
    """Publish Telegram's private-chat command menu for users and admins.

    The default private menu exposes /start and /verify (the join check). Each
    configured admin gets a more useful, private menu with the commands the bot
    actually handles.
    Failures are non-fatal: an unavailable Bot API must not stop the bot.
    """
    try:
        await bot.set_my_commands(PRIVATE_COMMANDS, scope=BotCommandScopeAllPrivateChats())
    except Exception as exc:
        log.warning("Could not publish the private command menu: %s", exc)

    commands = list(ADMIN_PRIVATE_COMMANDS)
    if include_setup:
        commands.append(BotCommand("setup", "Get a one-time reconfiguration link"))
    for admin_id in ADMINS:
        try:
            await bot.set_my_commands(commands, scope=BotCommandScopeChat(chat_id=admin_id))
        except Exception as exc:
            log.warning("Could not publish private commands for admin %s: %s", admin_id, exc)


async def post_init(application):
    global BOT_USERNAME
    me = await application.bot.get_me()
    BOT_USERNAME = me.username
    log.info("Logged in as @%s", BOT_USERNAME)
    await configure_bot_commands(application.bot)

def register_handlers(app):
    # A command handler only listens to *messages* by default, and a channel
    # post is not one — the /start and /setchannel that arrive when the bot is
    # added to a channel would never be seen without this filter.
    with_channel_posts = filters.UpdateType.MESSAGES | filters.UpdateType.CHANNEL_POSTS
    app.add_handler(CommandHandler("start", start, filters=with_channel_posts))
    # 🚪 the join check: /verify for a stranger, /joincheck for the owner
    app.add_handler(CommandHandler(["verify", "join"], verify_cmd))
    app.add_handler(CommandHandler("joincheck", joincheck_cmd))
    app.add_handler(CommandHandler("setgroup", setgroup))
    app.add_handler(CommandHandler("setchannel", setchannel, filters=with_channel_posts))
    # ↪️ pick the chats whose messages are relayed into the group
    app.add_handler(CommandHandler(["forwardfrom", "setforward"], forwardfrom,
                                   filters=with_channel_posts))
    app.add_handler(CommandHandler(["stopforward", "unforward"], stopforward,
                                   filters=with_channel_posts))
    # Relay ordinary posts from the selected channels; setup commands above
    # stay in the channel and are never copied into the group.
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POSTS & ~filters.COMMAND,
                                   on_channel_post))
    # The same for a selected *group*: the filter matches only those chats, so
    # the registered group keeps its 🛡 anti-scam handler (PTB calls only the
    # first matching handler of a group).
    app.add_handler(MessageHandler(filters.UpdateType.MESSAGES & ForwardSourceFilter()
                                   & ~filters.COMMAND & ~filters.StatusUpdate.ALL,
                                   on_source_message))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & GroupToChannelFilter()
                                   & ~filters.COMMAND & ~filters.StatusUpdate.ALL,
                                   on_group_to_channel))
    app.add_handler(CommandHandler("cancel", cancel_cmd))
    app.add_handler(CommandHandler("preview", preview_cmd))
    app.add_handler(CommandHandler(["database", "db"], database_cmd))
    # 🧹 group cleanup: the screen in the private chat
    app.add_handler(CommandHandler(["cleanup", "clean"], cleanup_cmd))
    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS
                                   | filters.StatusUpdate.LEFT_CHAT_MEMBER, on_join_left))
    # the group: answers to the 🛡 anti-scam challenge
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.TEXT
                                   & ~filters.COMMAND, on_group_text))
    # 🧹 group cleanup lives in handler group 1: PTB runs at most one handler per
    # group, so registering it next to the ones above lets it see *every* group
    # message — including the ones the 🛡 check, the ↪️ relays or the 🖼 editors
    # already took in group 0 — without stealing any of them.
    app.add_handler(MessageHandler(filters.ChatType.GROUPS, on_group_cleanup), group=1)
    # banner media (a photo or a GIF) and premium-emoji stickers
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    # a GIF arrives as an animation when it is sent as a GIF and as a document
    # when it is sent as a file — both are accepted
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE
                                   & (filters.ANIMATION | filters.Document.GIF), on_animation))
    app.add_handler(MessageHandler(filters.Sticker.ALL, on_sticker))
    # private chat: merchant URLs, menu answers and 📤 auto-forward
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT
                                   & ~filters.COMMAND, on_text))
    # 📤 auto-forward for everything else an admin sends (video, file, voice…)
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND
                                   & (filters.VIDEO | filters.Document.ALL | filters.AUDIO
                                      | filters.VOICE | filters.VIDEO_NOTE | filters.ANIMATION
                                      | filters.CONTACT | filters.LOCATION | filters.POLL
                                      | filters.Dice.ALL | filters.VENUE | filters.GAME),
                                   on_private_media))
    app.add_error_handler(error_handler)
    return app

def build_application(polling: bool = True) -> Application:
    """Build the PTB application.

    ``polling=True``  long polling with the in-process JobQueue — the systemd,
                      Docker and local installs.
    ``polling=False`` serverless (Vercel): no updater and no JobQueue, because
                      Telegram pushes the updates to /api/webhook and a Vercel
                      Cron drives the periodic work (see serverless.py).
    """
    builder = Application.builder().token(TOKEN).post_init(post_init)
    if not polling:
        builder = builder.updater(None).job_queue(None)
    return register_handlers(builder.build())

def main():
    for sig in (signal.SIGINT, signal.SIGTERM):
        try: signal.signal(sig, lambda *_: sys.exit(0))
        except: pass

    app = build_application()
    app.job_queue.run_repeating(job, interval=INTERVAL, first=5)
    # cleanup job: check every 10 minutes if message older than 24h
    app.job_queue.run_repeating(cleanup_job, interval=600, first=60)
    print(f"🚀 Bot running · {ASSET}/{FIAT} · every {INTERVAL}s · Ctrl+C to stop")
    print(f"   Admins: {', '.join(map(str, ADMINS))} · Group: {state['group'] or 'not set'} · Merchants: {len(state['merchants'])}")
    print(f"   Channel: {state['channel'] or 'not set'} · 📤 Auto-forward: {forward_label()}")
    print(f"   ↪️ Forward to group: {'ON' if channel_to_group_enabled() else 'OFF'}"
          f" · from: {forward_source_summary()}")
    print(f"   🧹 Group cleanup: {'ON' if cleanup_enabled() else 'OFF'} · {cleanup_summary()}")
    print(f"   🛡 Anti-scam: {'ON' if captcha_enabled() else 'OFF'}"
          f" ({captcha_attempts()} attempts, {captcha_timeout()} min → {captcha_action()})")
    print(f"   State: {STORE.describe()}")
    print(f"   Buttons: {'exact ad 🎯' if link_mode() == 'ad' else 'merchant profile 👤'}"
          f" · clickable prices: {'ON' if get_settings().get('price_links', True) else 'OFF'}")
    if not state["group"] and not state["channel"]:
        print("   → Open the bot in Telegram, /start, tap 👥 Set group (and 📢 Set channel)")
    app.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
