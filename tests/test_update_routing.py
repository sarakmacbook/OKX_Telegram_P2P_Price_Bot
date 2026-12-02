"""Every new update type reaches the handler it belongs to.

The three features are wired through PTB handler groups, so a wrong filter would
silently disable them: a private-chat filter that swallows group messages would
break the 🛡 answers, a media filter that eats the photos the banner editor needs
would break 🖼.  These tests push real ``Update`` objects through a real
``Application`` and only stub the Telegram calls.
"""

import asyncio
import warnings
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from storage import FileStore

GROUP, CHANNEL, ADMIN, NEWCOMER = -100123, -100987, 424242, 555

BOT_METHODS = ("send_message", "send_photo", "send_animation", "copy_message",
               "forward_message", "delete_message", "restrict_chat_member", "ban_chat_member",
               "unban_chat_member", "edit_message_text", "answer_callback_query",
               "get_chat_administrators", "get_chat", "get_chat_member",
               "create_chat_invite_link")


class Runner:
    """One real PTB application per scenario, with the Telegram calls stubbed."""

    def __init__(self, bot):
        self.bot = bot
        self.calls = {}

    def send(self, *payloads):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return asyncio.run(self._send(*payloads))

    async def _send(self, *payloads):
        app = self.bot.build_application(polling=False)
        await app.initialize()                        # verifies the token via getMe
        try:
            for payload in payloads:
                await app.process_update(self.bot.Update.de_json(payload, app.bot))
        finally:
            await app.shutdown()
        return self.calls


@pytest.fixture()
def router(bot, monkeypatch, tmp_path):
    from telegram import User
    from telegram.ext import ExtBot

    async def fake_get_me(self, **kwargs):                 # no network in the tests
        user = User(id=123456, first_name="Test Bot", is_bot=True, username="p2p_test_bot")
        # Bot.initialize() only calls get_me() for its side effect — the cached
        # user has to be set here, otherwise `bot.username` (used to match
        # "/command@bot") raises "ExtBot is not properly initialized".
        object.__setattr__(self, "_bot_user", user)
        return user

    # ExtBot (what Application builds) declares every API method itself, so the
    # stubs have to go on ExtBot, not on the Bot base class.
    monkeypatch.setattr(ExtBot, "get_me", fake_get_me)
    monkeypatch.setattr(bot, "STORE", FileStore(tmp_path / "state.json"))
    bot.state["group"] = GROUP
    bot.state["group_title"] = "Rates"
    bot.save()

    bot._ADMIN_CACHE.clear()      # 🧹 remembers the group's admins between updates
    bot._CLEANUP_SKIP.clear()

    runner = Runner(bot)
    # a Bot instance is frozen once built, so the calls are stubbed on the class
    for name in BOT_METHODS:
        mock = AsyncMock(return_value=SimpleNamespace(message_id=42), name=name)
        monkeypatch.setattr(ExtBot, name, mock)
        runner.calls[name] = mock
    runner.calls["get_chat_administrators"].return_value = []
    return runner


def _private(text=None, **extra):
    return {"update_id": 1, "message": dict(
        {"message_id": 10, "date": 0, "text": text,
         "chat": {"id": ADMIN, "type": "private"},
         "from": {"id": ADMIN, "is_bot": False, "first_name": "Admin"}}, **extra)}


def _group(text, user_id=NEWCOMER, message_id=11):
    return {"update_id": 2, "message": {
        "message_id": message_id, "date": 0, "text": text,
        "chat": {"id": GROUP, "type": "supergroup", "title": "Rates"},
        "from": {"id": user_id, "is_bot": False, "first_name": "Sam"}}}


def _join(user_id=NEWCOMER):
    return {"update_id": 3, "message": {
        "message_id": 12, "date": 0,
        "chat": {"id": GROUP, "type": "supergroup", "title": "Rates"},
        "from": {"id": user_id, "is_bot": False, "first_name": "Sam"},
        "new_chat_members": [{"id": user_id, "is_bot": False, "first_name": "Sam"}]}}


def _callback(data, message_id=13):
    """An admin tapping a button — routed through the real ``CallbackQuery``."""
    return {"update_id": 7, "callback_query": {
        "id": "cq1", "from": {"id": ADMIN, "is_bot": False, "first_name": "Admin"},
        "chat_instance": "1",
        "message": {"message_id": message_id, "date": 0,
                    "chat": {"id": ADMIN, "type": "private"},
                    "from": {"id": ADMIN, "is_bot": False, "first_name": "Admin"},
                    "text": "🖼 Post banner"},
        "data": data}}


def _channel_post(text, command=False):
    post = {"message_id": 14, "date": 0, "text": text,
            "chat": {"id": CHANNEL, "type": "channel", "title": "Rates channel"}}
    if command:
        post["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    return {"update_id": 4, "channel_post": post}


# ── 🛡 the answer to a challenge arrives in the group ───────────────────────
def test_a_new_member_is_challenged_and_unmuted(router):
    calls = router.send(_join())
    record = router.bot.pending_captcha(GROUP, NEWCOMER)
    assert record and record["word"]
    calls["restrict_chat_member"].assert_awaited_once()

    calls = router.send(_group(record["word"]))

    assert router.bot.pending_captcha(GROUP, NEWCOMER) is None
    # the last restriction restores the normal member rights
    assert calls["restrict_chat_member"].await_args.args[2] == router.bot.MEMBER_PERMISSIONS


def test_a_wrong_answer_is_deleted(router):
    router.send(_join())
    calls = router.send(_group("let me in"))

    assert router.bot.pending_captcha(GROUP, NEWCOMER)["tries"] == 1
    calls["delete_message"].assert_awaited()


def test_an_ordinary_group_message_is_left_alone(router):
    calls = router.send(_group("hello everyone"))

    assert calls["restrict_chat_member"].await_count == 0
    assert calls["delete_message"].await_count == 0


# ── 📤 a private message is reposted ───────────────────────────────────────
def test_a_private_message_is_reposted_to_the_group(router):
    calls = router.send(_private("hello group"))

    calls["copy_message"].assert_awaited_once()
    assert calls["copy_message"].await_args.kwargs["chat_id"] == GROUP
    assert router.bot.state["forwards"]


def test_a_video_is_reposted_too(router):
    calls = router.send(_private(video={"file_id": "v1", "file_unique_id": "u1",
                                        "width": 1, "height": 1, "duration": 1}))

    calls["copy_message"].assert_awaited_once()
    assert calls["copy_message"].await_args.kwargs["chat_id"] == GROUP


def test_a_command_is_not_reposted(router):
    calls = router.send(_private("/start", entities=[
        {"type": "bot_command", "offset": 0, "length": 6}]))

    assert calls["copy_message"].await_count == 0


def test_a_photo_that_the_banner_editor_wanted_is_not_reposted(router):
    router.bot.edit_set(SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN)),
                        "awaiting_custom", "banner_media")
    calls = router.send(_private(photo=[{"file_id": "AgACAgIAAxkBAAICbig",
                                         "file_unique_id": "u2", "width": 1, "height": 1}]))

    assert calls["copy_message"].await_count == 0
    assert router.bot.post_banner() == "AgACAgIAAxkBAAICbig"
    assert router.bot.banner_kind() == "photo"


def test_a_gif_the_banner_editor_wanted_is_saved_as_an_animation(router):
    router.bot.edit_set(SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN)),
                        "awaiting_custom", "banner_media")
    calls = router.send(_private(animation={"file_id": "CgACAgIAAxkBAAIBnGif",
                                            "file_unique_id": "u3",
                                            "width": 1, "height": 1, "duration": 1}))

    assert calls["copy_message"].await_count == 0
    assert router.bot.post_banner() == "CgACAgIAAxkBAAIBnGif"
    assert router.bot.banner_kind() == "animation"


def test_a_gif_sent_as_a_file_is_saved_as_an_animation_too(router):
    router.bot.edit_set(SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN)),
                        "awaiting_custom", "banner_media")
    calls = router.send(_private(document={"file_id": "BQACAgIAAxkBAAIBnGif",
                                           "file_unique_id": "u4",
                                           "mime_type": "image/gif", "file_name": "rates.gif"}))

    assert calls["copy_message"].await_count == 0
    assert router.bot.post_banner() == "BQACAgIAAxkBAAIBnGif"
    assert router.bot.banner_kind() == "animation"


def test_an_uploaded_gif_is_posted_at_the_size_it_was_uploaded_at(router):
    """📐 full HD: the GIF's own fields, read off a real Telegram update, reach the API.

    The attribute names are the risky part — a typo here would silently cost the
    group its full-size banner, so the size is asserted on the call itself.
    """
    router.bot.edit_set(SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN)),
                        "awaiting_custom", "banner_media")

    calls = router.send(_private(animation={"file_id": "CgACAgIAAxkBAAIBnGif",
                                            "file_unique_id": "u3",
                                            "width": 1080, "height": 640, "duration": 4}),
                        _callback("banner_test"))

    assert router.bot.banner_size() == {"width": 1080, "height": 640, "duration": 4}
    sent = calls["send_animation"].await_args
    assert sent.kwargs["animation"] == "CgACAgIAAxkBAAIBnGif"
    assert (sent.kwargs["width"], sent.kwargs["height"], sent.kwargs["duration"]) == (1080, 640, 4)
    assert sent.kwargs["caption"].startswith("📊 P2P")


def test_a_gif_sent_as_a_file_is_posted_without_a_size_it_does_not_have(router):
    router.bot.edit_set(SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN)),
                        "awaiting_custom", "banner_media")

    calls = router.send(_private(document={"file_id": "BQACAgIAAxkBAAIBnGif",
                                           "file_unique_id": "u4",
                                           "mime_type": "image/gif", "file_name": "rates.gif"}),
                        _callback("banner_test"))

    assert router.bot.banner_size() == {}
    sent = calls["send_animation"].await_args
    assert "width" not in sent.kwargs and "height" not in sent.kwargs


def test_a_gif_sent_as_a_file_is_known_as_one_so_the_banner_is_not_lost(router):
    """📎 the rescue is keyed on which real Telegram field the id came from."""
    asked = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN))

    router.bot.edit_set(asked, "awaiting_custom", "banner_media")
    router.send(_private(document={"file_id": "BQACAgIAAxkBAAIBnGif", "file_unique_id": "u4",
                                  "mime_type": "image/gif", "file_name": "rates.gif"}))
    assert router.bot.banner_raw() is True                # a document id, maybe unplayable

    router.bot.edit_set(asked, "awaiting_custom", "banner_media")
    router.send(_private(animation={"file_id": "CgACAgIAAxkBAAIBnGif", "file_unique_id": "u5",
                                    "width": 480, "height": 480, "duration": 2}))
    assert router.bot.banner_raw() is False               # a real animation id plays


def test_a_photo_banner_is_never_marked_as_a_file(router):
    router.bot.edit_set(SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN)),
                        "awaiting_custom", "banner_media")

    router.send(_private(photo=[{"file_id": "AgACAgIAAxkBAAICbig", "file_unique_id": "u2",
                                 "width": 1600, "height": 900}]))

    assert router.bot.banner_raw() is False


def test_turning_full_hd_off_stops_passing_the_size(router):
    router.bot.edit_set(SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN)),
                        "awaiting_custom", "banner_media")
    router.send(_private(animation={"file_id": "CgACAgIAAxkBAAIBnGif", "file_unique_id": "u3",
                                    "width": 1080, "height": 640, "duration": 4}))

    calls = router.send(_callback("banner_hd"), _callback("banner_test"))

    assert calls["send_animation"].await_args.kwargs.get("width") is None


def test_the_largest_copy_of_an_uploaded_photo_becomes_the_banner(router):
    router.bot.edit_set(SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN)),
                        "awaiting_custom", "banner_media")

    calls = router.send(_private(photo=[{"file_id": "smallpreview01", "file_unique_id": "u1",
                                         "width": 100, "height": 100},
                                        {"file_id": "AgACAgIAAxkBAAICbig", "file_unique_id": "u2",
                                         "width": 1600, "height": 900}]))

    assert router.bot.post_banner() == "AgACAgIAAxkBAAICbig"
    assert router.bot.banner_size() == {"width": 1600, "height": 900, "duration": 0}
    calls["send_animation"].assert_not_awaited()


def test_a_gif_nobody_asked_for_is_reposted(router):
    calls = router.send(_private(animation={"file_id": "CgACAgIAAxkBAAIBnGif",
                                            "file_unique_id": "u3",
                                            "width": 1, "height": 1, "duration": 1}))

    calls["copy_message"].assert_awaited_once()
    assert router.bot.post_banner() == ""


# ── 📢 the channel ─────────────────────────────────────────────────────────
def test_setchannel_works_from_inside_the_channel(router):
    router.send(_channel_post("/setchannel", command=True))

    assert router.bot.state["channel"] == CHANNEL
    assert router.bot.state["channel_title"] == "Rates channel"


def test_an_unrelated_channel_message_changes_nothing(router):
    router.send(_channel_post("hello channel"))

    assert router.bot.state["channel"] is None


def test_a_post_in_the_configured_channel_is_relayed_with_the_channel_name(router):
    router.bot.state["channel"] = CHANNEL

    calls = router.send(_channel_post("channel announcement"))

    calls["send_message"].assert_awaited_once()
    assert calls["send_message"].await_args.kwargs["chat_id"] == GROUP
    assert calls["send_message"].await_args.kwargs["text"] == \
        "📢 <b>Rates channel</b>\n\nchannel announcement"
    calls["forward_message"].assert_not_awaited()


def test_channel_setup_commands_are_not_forwarded_to_the_group(router):
    router.bot.state["channel"] = CHANNEL

    calls = router.send(_channel_post("/setchannel", command=True))

    assert router.bot.state["channel"] == CHANNEL
    calls["forward_message"].assert_not_awaited()
    calls["copy_message"].assert_not_awaited()


def test_the_startchannel_deep_link_registers_the_channel(router):
    """``t.me/bot?startchannel=setchannel`` arrives as a /start channel post."""
    router.send({"update_id": 5, "channel_post": {
        "message_id": 15, "date": 0, "text": "/start setchannel",
        "chat": {"id": CHANNEL, "type": "channel", "title": "Rates channel"},
        "from": {"id": ADMIN, "is_bot": False, "first_name": "Admin"},
        "entities": [{"type": "bot_command", "offset": 0, "length": 6}]}})

    assert router.bot.state["channel"] == CHANNEL


def _private_command(text):
    """A command an admin sends in the private chat, arguments included."""
    return {"update_id": 8, "message": {
        "message_id": 16, "date": 0, "text": text,
        "chat": {"id": ADMIN, "type": "private"},
        "from": {"id": ADMIN, "is_bot": False, "first_name": "Admin"},
        "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]}}


def _admin_channel(router, chat_id, title="News", username=""):
    """Telegram's answers for a channel the bot is an admin of."""
    router.calls["get_chat"].return_value = SimpleNamespace(id=chat_id, type="channel",
                                                            title=title, username=username)
    router.calls["get_chat_member"].return_value = SimpleNamespace(status="administrator",
                                                                   can_post_messages=True)


def test_setchannel_with_a_link_registers_the_channel(router):
    """/setchannel t.me/name — a public channel named by its link, from the private chat."""
    _admin_channel(router, NEWS, "News", "newsroom")

    calls = router.send(_private_command("/setchannel t.me/newsroom"))

    assert router.bot.state["channel"] == NEWS
    assert router.bot.state["channel_title"] == "News"
    calls["get_chat"].assert_awaited_once_with("@newsroom")
    assert "is the channel the price post goes to" in calls["send_message"].await_args.kwargs["text"]


def test_a_private_channel_link_registers_its_chat_id(router):
    """``t.me/c/<id>/<message>`` is the only link a private channel has."""
    _admin_channel(router, -1001234567890, "VIP signals")

    router.send(_private_command("/setchannel https://t.me/c/1234567890/15"))

    router.calls["get_chat"].assert_awaited_once_with(-1001234567890)
    assert router.bot.state["channel"] == -1001234567890


def test_the_channel_picker_registers_a_joined_channel(router):
    """📢 Set channel lists the chats the bot was added to — one tap registers one."""
    _admin_channel(router, NEWS, "News", "newsroom")
    router.bot.remember_chat(NEWS, "News", "channel", "newsroom")

    router.send(_callback("channel_menu"))
    router.send(_callback(f"pick_channel:{NEWS}"))

    assert router.bot.state["channel"] == NEWS
    assert router.bot.state["channel_title"] == "News"


def test_a_channel_link_can_be_tapped_into_the_price_channel(router):
    """The ➕ offer a link produces answers 📢 too — without touching the relay."""
    _admin_channel(router, NEWS, "News", "newsroom")
    router.send(_private("https://t.me/newsroom"))

    router.send(_callback("fwd_src_offer_channel"))

    assert router.bot.state["channel"] == NEWS
    assert router.bot.forward_sources() == {}


# ── ↪️ forwarding from a chat the admin picked ──────────────────────────────
NEWS, SIGNALS = -100555, -100777


def _chat_message(chat_id, chat_type, text=None, message_id=11, user_id=NEWCOMER,
                  command=False, **media):
    """An ordinary message in any group/channel — the ↪️ relay input."""
    payload = {"message_id": message_id, "date": 0, "text": text,
               "chat": {"id": chat_id, "type": chat_type, "title": "Source"},
               "from": {"id": user_id, "is_bot": False, "first_name": "Sam"}, **media}
    if command:
        payload["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    key = "channel_post" if chat_type == "channel" else "message"
    if chat_type == "channel":
        payload.pop("from")               # a channel post has no sender
    return {"update_id": 6, key: payload}


def test_a_message_in_a_selected_group_is_relayed_into_the_group(router):
    router.bot.add_forward_source(SIGNALS, "Signals", "supergroup")

    calls = router.send(_chat_message(SIGNALS, "supergroup", "buy now"))

    calls["send_message"].assert_awaited_once()
    assert calls["send_message"].await_args.kwargs["chat_id"] == GROUP
    assert calls["send_message"].await_args.kwargs["text"] == "👥 <b>Source</b>\n\nbuy now"


def test_a_photo_in_a_selected_group_is_relayed_and_not_read_as_a_banner(router):
    router.bot.add_forward_source(SIGNALS, "Signals", "supergroup")

    calls = router.send(_chat_message(SIGNALS, "supergroup", message_id=12, photo=[
        {"file_id": "AgACAgIAAxkBAAICbig", "file_unique_id": "u3", "width": 1, "height": 1}]))

    calls["copy_message"].assert_awaited_once()
    assert calls["copy_message"].await_args.kwargs["caption"] == "👥 <b>Source</b>"
    assert router.bot.post_banner() == ""


def test_only_the_selected_chats_are_relayed(router):
    router.bot.add_forward_source(SIGNALS, "Signals", "supergroup")

    calls = router.send(_chat_message(NEWS, "supergroup", "unselected chat"))

    calls["forward_message"].assert_not_awaited()
    calls["copy_message"].assert_not_awaited()
    calls["send_message"].assert_not_awaited()


def test_commands_in_a_selected_group_stay_there(router):
    router.bot.add_forward_source(SIGNALS, "Signals", "supergroup")

    calls = router.send(_chat_message(SIGNALS, "supergroup", "/forwardfrom", command=True))

    assert router.bot.source_selected(SIGNALS) is True      # it registered the chat…
    calls["forward_message"].assert_not_awaited()           # …and was not relayed
    calls["copy_message"].assert_not_awaited()


def test_the_registered_group_keeps_its_anti_scam_handler(router):
    """Selecting the destination group must not steal its messages."""
    router.bot.add_forward_source(GROUP, "Rates", "supergroup")
    router.send(_join())
    record = router.bot.pending_captcha(GROUP, NEWCOMER)

    calls = router.send(_group(record["word"]))

    assert router.bot.pending_captcha(GROUP, NEWCOMER) is None   # the 🛡 handler answered
    calls["forward_message"].assert_not_awaited()
    calls["copy_message"].assert_not_awaited()


def test_the_bot_does_not_relay_its_own_confirmation(router):
    """The ✅ answer inside a source chat is not echoed into the group."""
    calls = router.send(_chat_message(NEWS, "channel", "/forwardfrom", command=True))

    assert router.bot.source_selected(NEWS) is True
    # the stubbed Telegram call answered "message_id=42" — that is the ✅ the bot
    # posted into the channel it now relays from
    assert router.bot.is_own_message(NEWS, 42) is True
    calls = router.send(_chat_message(NEWS, "channel", "✅ New messages …", message_id=42))

    calls["forward_message"].assert_not_awaited()
    calls["copy_message"].assert_not_awaited()

    calls = router.send(_chat_message(NEWS, "channel", "a real post", message_id=43))
    assert calls["send_message"].await_args.kwargs["chat_id"] == GROUP
    assert calls["send_message"].await_args.kwargs["text"] == "📢 <b>Source</b>\n\na real post"
    calls["forward_message"].assert_not_awaited()


def test_a_message_in_a_selected_channel_is_relayed(router):
    router.bot.add_forward_source(NEWS, "News", "channel")

    calls = router.send(_chat_message(NEWS, "channel", "channel announcement", message_id=13))

    calls["send_message"].assert_awaited_once()
    assert calls["send_message"].await_args.kwargs["chat_id"] == GROUP
    assert calls["send_message"].await_args.kwargs["text"] == \
        "📢 <b>Source</b>\n\nchannel announcement"

# ── ↪️ bidirectional group / channel relay ──────────────────────────────────
def test_group_to_channel_opt_in_and_no_echo(router):
    router.bot.state["channel"] = CHANNEL
    calls = router.send(_group("group news"))
    calls["send_message"].assert_not_awaited()

    router.bot.state["settings"]["group_to_channel"] = True
    calls = router.send(_group("group news"))
    assert calls["send_message"].await_args.kwargs["chat_id"] == CHANNEL
    assert calls["send_message"].await_args.kwargs["text"] == "👥 <b>Rates</b>\n\ngroup news"
    assert router.bot.is_own_message(CHANNEL, 42)
    calls["send_message"].reset_mock()
    calls = router.send(_chat_message(CHANNEL, "channel", "echo", message_id=42))
    calls["send_message"].assert_not_awaited()


def test_group_to_channel_skips_commands_and_captcha(router):
    router.bot.state["channel"] = CHANNEL
    router.bot.state["settings"]["group_to_channel"] = True
    calls = router.send(_chat_message(GROUP, "supergroup", "/preview", command=True))
    assert not any(call.kwargs.get("chat_id") == CHANNEL
                   for call in calls["send_message"].await_args_list)
    router.send(_join())
    word = router.bot.pending_captcha(GROUP, NEWCOMER)["word"]
    calls = router.send(_group(word))
    assert router.bot.pending_captcha(GROUP, NEWCOMER) is None
    assert not any(call.kwargs.get("chat_id") == CHANNEL
                   for call in calls["send_message"].await_args_list)


def test_group_to_channel_media(router):
    router.bot.state["channel"] = CHANNEL
    router.bot.state["settings"]["group_to_channel"] = True
    calls = router.send(_chat_message(GROUP, "supergroup", message_id=50, photo=[
        {"file_id": "AgACAgIAAxkBAAICbig", "file_unique_id": "u3", "width": 1, "height": 1}]))
    assert calls["copy_message"].await_args.kwargs["chat_id"] == CHANNEL

# ── 🧹 group cleanup runs *next to* the handlers above ─────────────────────
BOT_ID = 123456          # the user id the stubbed getMe gives the bot


def _cleanup(router, **rules):
    """Switch the 🧹 rules on; the administrator list stays empty by default."""
    router.bot.state["settings"].update(rules)
    router.bot.save()


def test_the_cleanup_handler_sees_what_the_anti_scam_handler_took(router):
    """PTB runs one handler per group, so 🧹 lives in a group of its own.

    The wrong answer belongs to the 🛡 check, which deletes it — 🧹 must see the
    same message (it is in handler group 1) and keep its hands off it.
    """
    _cleanup(router, cleanup_strict=True)
    calls = router.send(_join())
    record = router.bot.pending_captcha(GROUP, NEWCOMER)
    assert record and record["word"]                       # the 🛡 challenge is open
    assert calls["delete_message"].await_count == 1        # the "joined the group" notice

    calls = router.send(_group("let me in"))

    # one more, for the wrong answer — 🧹 saw the same message and kept off it
    assert calls["delete_message"].await_count == 2
    assert calls["delete_message"].await_args.kwargs["message_id"] == 11
    assert router.bot.pending_captcha(GROUP, NEWCOMER)["tries"] == 1
    assert router.bot.cleanup_stats()["removed"] == 1      # the join notice only


def test_a_photo_in_the_group_is_removed_even_though_the_banner_handler_saw_it(router):
    """🖼 on_photo takes every photo in group 0 — 🧹 still gets its turn."""
    _cleanup(router, cleanup_media=True)

    calls = router.send(_chat_message(GROUP, "supergroup", message_id=21, photo=[
        {"file_id": "AgACAgIAAxkBAAICbig", "file_unique_id": "u9", "width": 1, "height": 1}]))

    calls["delete_message"].assert_awaited_once_with(chat_id=GROUP, message_id=21)
    assert router.bot.post_banner() == ""                  # and it was not read as a banner


def test_a_link_is_removed_once_its_rule_is_on(router):
    _cleanup(router, cleanup_links=True)

    calls = router.send(_group("free money https://scam.example", message_id=22))

    calls["delete_message"].assert_awaited_once_with(chat_id=GROUP, message_id=22)
    assert router.bot.cleanup_stats()["removed"] == 1


def test_an_ordinary_message_stays_when_no_rule_matches(router):
    _cleanup(router, cleanup_links=True)

    calls = router.send(_group("hello everyone", message_id=23))

    calls["delete_message"].assert_not_awaited()


def test_strict_mode_spares_the_bot_the_admins_and_the_group_administrators(router):
    _cleanup(router, cleanup_strict=True)
    router.calls["get_chat_administrators"].return_value = [
        SimpleNamespace(user=SimpleNamespace(id=777, is_bot=False))]

    calls = router.send(_group("the price post", user_id=BOT_ID, message_id=24))
    calls["delete_message"].assert_not_awaited()           # the bot itself

    calls = router.send(_group("announcement", user_id=ADMIN, message_id=25))
    calls["delete_message"].assert_not_awaited()           # a bot admin

    calls = router.send(_group("rules of the group", user_id=777, message_id=26))
    calls["delete_message"].assert_not_awaited()           # a group administrator

    calls = router.send(_group("buy now!", user_id=NEWCOMER, message_id=27))
    calls["delete_message"].assert_awaited_once_with(chat_id=GROUP, message_id=27)


def test_the_group_warning_goes_to_the_group_and_the_admins_get_their_copy(router):
    _cleanup(router, cleanup_links=True, cleanup_notify="group")

    calls = router.send(_group("free money https://scam.example", message_id=28))

    calls["delete_message"].assert_awaited_once_with(chat_id=GROUP, message_id=28)
    warning = calls["send_message"].await_args
    assert warning.args[0] == GROUP and "removed" in warning.args[1]
    assert router.bot.cleanup_notices()                    # it deletes itself later


def test_the_cleanup_command_opens_its_screen_in_the_private_chat(router):
    calls = router.send(_private("/cleanup", entities=[
        {"type": "bot_command", "offset": 0, "length": 8}]))

    text = calls["send_message"].await_args.kwargs["text"]
    assert "🧹" in text and "Group cleanup" in text
    assert calls["copy_message"].await_count == 0           # it was not reposted


# ── ➕ naming a chat to relay from, without a deep link ────────────────────
def _forwarded(post_chat, text="a post from somewhere"):
    """A post the admin forwarded from a channel/group into the private chat."""
    return _private(text, forward_origin={
        "type": "channel", "date": 0,
        "chat": {"id": post_chat, "type": "channel", "title": "News"},
        "message_id": 21})


def test_a_channel_link_in_the_private_chat_offers_to_relay_from_it(router):
    router.calls["get_chat"].return_value = SimpleNamespace(id=NEWS, type="channel", title="News")

    calls = router.send(_private("https://t.me/newsroom"))

    calls["get_chat"].assert_awaited_once_with("@newsroom")
    assert router.bot.source_offer(ADMIN)["chat_id"] == NEWS
    assert router.bot.forward_sources() == {}               # a tap is still needed
    text = calls["send_message"].await_args.kwargs["text"]
    assert "Forward from this channel?" in text and "News" in text
    calls["copy_message"].assert_not_awaited()              # not reposted either


def test_tapping_add_turns_the_relay_on(router):
    router.calls["get_chat"].return_value = SimpleNamespace(id=NEWS, type="channel", title="News")
    router.send(_private("https://t.me/newsroom"))

    router.send(_callback("fwd_src_offer_add"))

    assert router.bot.source_selected(NEWS) is True
    assert router.bot.channel_to_group_enabled() is True
    calls = router.send(_chat_message(NEWS, "channel", "relay me", message_id=22))
    assert calls["send_message"].await_args.kwargs["chat_id"] == GROUP
    # the live title from the update wins over the stored one ("Source" here)
    assert calls["send_message"].await_args.kwargs["text"] == "📢 <b>Source</b>\n\nrelay me"


def test_a_forwarded_post_offers_its_channel_instead_of_being_reposted(router):
    calls = router.send(_forwarded(NEWS))

    assert router.bot.source_offer(ADMIN)["chat_id"] == NEWS
    calls["copy_message"].assert_not_awaited()
    calls["forward_message"].assert_not_awaited()


def test_the_offered_post_can_be_posted_instead_through_a_real_button(router):
    """📤 Post it instead does what the message would have done on its own."""
    calls = router.send(_forwarded(NEWS))
    assert router.bot.source_offer(ADMIN)["message_id"] == 10
    calls["copy_message"].assert_not_awaited()

    calls = router.send(_callback("fwd_src_offer_post"))

    calls["copy_message"].assert_awaited_once_with(chat_id=GROUP, from_chat_id=ADMIN, message_id=10)
    assert router.bot.forward_sources() == {}
    assert router.bot.source_offer(ADMIN) is None


# ── 🚪 the join check: a stranger's private chat ───────────────────────────
def _stranger(text, command=False, message_id=30):
    """A private message from somebody who is not a bot admin."""
    payload = {"message_id": message_id, "date": 0, "text": text,
               "chat": {"id": NEWCOMER, "type": "private"},
               "from": {"id": NEWCOMER, "is_bot": False, "first_name": "Sam"}}
    if command:
        payload["entities"] = [{"type": "bot_command", "offset": 0,
                                "length": len(text.split()[0])}]
    return {"update_id": 9, "message": payload}


def test_a_stranger_is_asked_the_join_question(router):
    calls = router.send(_stranger("/start", command=True))

    record = router.bot.join_challenge(NEWCOMER)
    assert record and record["answer"]
    text = calls["send_message"].await_args.args[1]
    assert "One quick question" in text
    assert router.bot.join_challenge(ADMIN) is None        # the owner is never asked


def test_the_answer_to_the_join_question_arrives_in_the_private_chat(router):
    router.send(_stranger("/start", command=True))
    answer = router.bot.join_challenge(NEWCOMER)["answer"]

    calls = router.send(_stranger(answer))

    assert router.bot.join_is_verified(NEWCOMER)
    assert router.bot.join_challenge(NEWCOMER) is None
    assert "Verified" in calls["send_message"].await_args.args[1]


def test_verify_brings_the_question_back(router):
    calls = router.send(_stranger("/verify", command=True))

    assert router.bot.join_challenge(NEWCOMER) is not None
    assert "One quick question" in calls["send_message"].await_args.args[1]
