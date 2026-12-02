"""🚪 Join check: a stranger answers a question before the bot opens.

The owner's bot is not a public service, so a stranger who finds it is asked one
short question — a random sum by default, or the owner's own — and only after
answering it does the bot hand over the links to the price channel and group.
The question comes again on every /start until it is answered, so walking away
never unlocks anything.
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from storage import FileStore

ADMIN = 424242
NEWCOMER = 555


@pytest.fixture()
def manager(bot, monkeypatch, tmp_path):
    monkeypatch.setattr(bot, "STORE", FileStore(tmp_path / "state.json"))
    bot.save()
    return bot


def _bot():
    return SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=71)),
        delete_message=AsyncMock(),
        edit_message_text=AsyncMock(),
        create_chat_invite_link=AsyncMock(
            return_value=SimpleNamespace(invite_link="https://t.me/+join42")),
        copy_message=AsyncMock(),
    )


def _user(user_id=NEWCOMER, name="Sam", is_bot=False):
    return SimpleNamespace(id=user_id, full_name=name, first_name=name, is_bot=is_bot)


def _start(user_id=NEWCOMER):
    message = SimpleNamespace(text="/start", reply_text=AsyncMock(), reply_html=AsyncMock(),
                              message_id=2, chat_id=user_id)
    return SimpleNamespace(message=message, effective_message=message,
                           effective_chat=SimpleNamespace(type="private", id=user_id),
                           effective_user=_user(user_id))


def _say(text, user_id=NEWCOMER):
    message = SimpleNamespace(text=text, delete=AsyncMock(), message_id=5, chat_id=user_id)
    return SimpleNamespace(message=message, effective_message=message,
                           effective_chat=SimpleNamespace(type="private", id=user_id),
                           effective_user=_user(user_id))


def _callback(data, user_id=NEWCOMER):
    query = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock(),
                            message=SimpleNamespace(text="", chat_id=user_id))
    return SimpleNamespace(callback_query=query, effective_user=_user(user_id),
                           effective_chat=SimpleNamespace(type="private", id=user_id))


def run(coroutine):
    return asyncio.run(coroutine)


def sent_texts(fake):
    """Everything the bot sent, in order."""
    return [call.args[1] for call in fake.send_message.await_args_list if len(call.args) > 1]


def ask(manager, fake, update=None):
    """A stranger opens the bot — the question must arrive."""
    run(manager.start(update or _start(), SimpleNamespace(bot=fake)))
    return manager.join_challenge(NEWCOMER)


# ── the question ────────────────────────────────────────────────────────────
def test_a_stranger_is_asked_a_question(manager):
    fake = _bot()

    record = ask(manager, fake)

    assert record and record["answer"]
    assert "One quick question" in sent_texts(fake)[0]
    # the sum itself, and the answer the record expects, agree
    assert record["answer"].lstrip("-").isdigit()
    assert record["tries"] == 0 and record["msg_id"] == 71


def test_the_question_asks_again_on_every_start(manager):
    fake = _bot()
    ask(manager, fake)

    second = ask(manager, fake)

    assert len([text for text in sent_texts(fake) if "One quick question" in text]) == 2
    # …and only one question is ever waiting: the old one is removed first
    assert list(manager.join_challenges()) == [str(NEWCOMER)]
    fake.delete_message.assert_awaited_with(NEWCOMER, 71)


def test_an_admin_is_never_asked(manager):
    fake = _bot()
    update = _start(ADMIN)
    update.effective_user.is_bot = False

    run(manager.start(update, SimpleNamespace(bot=fake)))

    assert manager.join_challenges() == {}
    assert "One quick question" not in " ".join(sent_texts(fake))


def test_a_switched_off_check_turns_nobody_away(manager):
    manager.state["settings"]["join_check_enabled"] = False
    fake = _bot()
    update = _start()

    run(manager.start(update, SimpleNamespace(bot=fake)))

    assert manager.join_challenges() == {}
    assert "not authorized" in update.message.reply_text.await_args.args[0]


def test_a_word_question_is_the_word_that_verifies(manager):
    manager.state["settings"]["join_check_kind"] = "word"
    fake = _bot()

    record = ask(manager, fake)

    assert record["answer"] in sent_texts(fake)[0]
    run(manager.on_text(_say(record["answer"].upper()), SimpleNamespace(bot=fake)))
    assert manager.join_is_verified(NEWCOMER)


def test_the_owners_own_question_is_used(manager):
    manager.state["settings"]["join_check_kind"] = "custom"
    manager.state["settings"]["join_question"] = "Which exchange is this bot for?"
    manager.state["settings"]["join_answer"] = "okx"
    fake = _bot()

    record = ask(manager, fake)

    assert "Which exchange is this bot for?" in sent_texts(fake)[0]
    run(manager.on_text(_say("OKX!"), SimpleNamespace(bot=fake)))
    assert manager.join_is_verified(NEWCOMER)
    assert record["answer"] == "okx"


def test_a_custom_question_that_was_never_written_falls_back_to_the_sum(manager):
    manager.state["settings"]["join_check_kind"] = "custom"
    manager.state["settings"]["join_question"] = ""
    manager.state["settings"]["join_answer"] = ""

    question, answer = manager.join_question()

    assert "=" in question and answer.isdigit()


# ── answering ───────────────────────────────────────────────────────────────
def test_the_right_answer_verifies_and_sends_the_price_chat_links(manager):
    manager.state["channel"] = -100987
    manager.state["channel_title"] = "Rates"
    manager.remember_chat(-100987, "Rates", "channel", "rates", member=True, save_now=False)
    fake = _bot()
    record = ask(manager, fake)
    update = _say(record["answer"])

    run(manager.on_text(update, SimpleNamespace(bot=fake)))

    assert manager.join_is_verified(NEWCOMER)
    assert manager.join_challenge(NEWCOMER) is None
    update.message.delete.assert_awaited_once()          # the answer is cleaned up
    fake.delete_image = None
    welcome = sent_texts(fake)[-1]
    assert "Verified" in welcome and "Rates" in welcome
    buttons = fake.send_message.await_args.kwargs["reply_markup"].inline_keyboard
    assert buttons[0][0].url == "https://t.me/rates"


def test_the_welcome_carries_the_owners_own_words(manager):
    manager.state["settings"]["join_welcome"] = "🙌 {NAME}, the prices live here: {WHERE}"
    manager.state["group"] = -100123
    manager.state["group_title"] = "Rates group"
    fake = _bot()
    record = ask(manager, fake)

    run(manager.on_text(_say(record["answer"]), SimpleNamespace(bot=fake)))

    welcome = sent_texts(fake)[-1]
    assert welcome.startswith("🙌 Sam, the prices live here:")
    assert "Rates group" in welcome


def test_a_verified_member_is_never_asked_again(manager):
    fake = _bot()
    record = ask(manager, fake)
    run(manager.on_text(_say(record["answer"]), SimpleNamespace(bot=fake)))
    sent_before = len(sent_texts(fake))

    ask(manager, fake)

    assert manager.join_challenge(NEWCOMER) is None
    texts = sent_texts(fake)[sent_before:]
    assert texts and "One quick question" not in texts[0]


def test_a_wrong_answer_costs_an_attempt_and_is_deleted(manager):
    fake = _bot()
    ask(manager, fake)
    update = _say("let me in please")

    run(manager.on_text(update, SimpleNamespace(bot=fake)))

    record = manager.join_challenge(NEWCOMER)
    assert record["tries"] == 1 and not manager.join_is_verified(NEWCOMER)
    update.message.delete.assert_awaited_once()            # spam never stays up
    assert "2 attempt(s) left" in fake.edit_message_text.await_args.args[0]
    assert "Not quite" in sent_texts(fake)[-1]


def test_running_out_of_attempts_starts_a_cooldown(manager):
    fake = _bot()
    ask(manager, fake)

    for _ in range(manager.join_check_attempts()):
        run(manager.on_text(_say("wrong"), SimpleNamespace(bot=fake)))

    record = manager.join_challenge(NEWCOMER)
    assert manager.join_cooldown_left(record) > 0
    assert "Too many wrong answers" in sent_texts(fake)[-1]
    # a /start during the cooldown asks nothing new
    asked_before = len([text for text in sent_texts(fake) if "One quick question" in text])
    ask(manager, fake)
    assert len([text for text in sent_texts(fake) if "One quick question" in text]) == asked_before
    assert "Too many wrong answers" in sent_texts(fake)[-1]


def test_an_expired_question_is_replaced_instead_of_answered(manager):
    fake = _bot()
    record = ask(manager, fake)
    manager.join_challenge(NEWCOMER)["expires"] = int(time.time()) - 1

    run(manager.on_text(_say(record["answer"]), SimpleNamespace(bot=fake)))

    assert not manager.join_is_verified(NEWCOMER)
    assert "expired" in sent_texts(fake)[1]        # the notice, then a fresh question
    assert "One quick question" in sent_texts(fake)[2]
    assert manager.join_challenge(NEWCOMER)["msg_id"] == 71


def test_a_stranger_is_asked_even_without_a_question_on_file(manager):
    fake = _bot()

    run(manager.on_text(_say("hello"), SimpleNamespace(bot=fake)))

    assert manager.join_challenge(NEWCOMER) is not None


def test_an_answer_that_is_a_photo_is_not_an_answer(manager):
    fake = _bot()
    ask(manager, fake)
    update = _say("")
    update.message.text = None

    run(manager.on_text(update, SimpleNamespace(bot=fake)))

    assert manager.join_challenge(NEWCOMER)["tries"] == 0


# ── the buttons under the question ──────────────────────────────────────────
def test_a_stranger_may_ask_for_a_new_question(manager):
    fake = _bot()
    ask(manager, fake)

    run(manager.on_button(_callback("gate_new"), SimpleNamespace(bot=fake)))

    assert manager.join_challenge(NEWCOMER)["msg_id"] == 71


def test_the_help_button_explains_itself(manager):
    fake = _bot()
    update = _callback("gate_help")

    run(manager.on_button(update, SimpleNamespace(bot=fake)))

    assert "price channel" in update.callback_query.answer.await_args.args[0]
    assert update.callback_query.answer.await_args.kwargs["show_alert"] is True


def test_a_stranger_cannot_press_the_owners_buttons(manager):
    fake = _bot()
    update = _callback("post")

    run(manager.on_button(update, SimpleNamespace(bot=fake)))

    fake.send_message.assert_not_awaited()               # no price post, no answer of any kind


def test_a_stranger_cannot_repost_media_into_the_group(manager):
    fake = _bot()
    update = SimpleNamespace(
        effective_user=_user(), effective_chat=SimpleNamespace(type="private", id=NEWCOMER),
        effective_message=SimpleNamespace(text=None, video=object(), message_id=3, chat_id=NEWCOMER))

    run(manager.on_private_media(update, SimpleNamespace(bot=fake)))

    fake.copy_message.assert_not_awaited()


# ── the links on the welcome ────────────────────────────────────────────────
def test_a_private_chat_gets_an_invite_link_made_once(manager):
    manager.state["group"] = -100123
    manager.state["group_title"] = "Rates"
    fake = _bot()

    keys = run(manager.join_link_buttons(fake))
    again = run(manager.join_link_buttons(fake))

    assert keys[0][0].url == "https://t.me/+join42"
    assert again[0][0].url == "https://t.me/+join42"
    assert fake.create_chat_invite_link.await_count == 1          # cached, not re-made
    assert manager.state["join_invites"] == {"-100123": "https://t.me/+join42"}


def test_a_chat_without_links_adds_no_buttons(manager):
    fake = _bot()
    fake.create_chat_invite_link = AsyncMock(side_effect=RuntimeError("not enough rights"))

    assert run(manager.join_link_buttons(fake)) == []


# ── the owner's screen ──────────────────────────────────────────────────────
def _admin_text(manager, text):
    message = SimpleNamespace(text=text, reply_text=AsyncMock(), reply_html=AsyncMock(),
                              message_id=3, chat_id=ADMIN)
    update = SimpleNamespace(message=message, effective_message=message,
                             effective_user=_user(ADMIN, "Admin"),
                             effective_chat=SimpleNamespace(type="private", id=ADMIN))
    run(manager.on_text(update, SimpleNamespace(bot=_bot())))
    return update


def _admin_callback(manager, data):
    query = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock(),
                            message=SimpleNamespace(text="", chat_id=ADMIN))
    update = SimpleNamespace(callback_query=query, effective_user=_user(ADMIN, "Admin"),
                             effective_chat=SimpleNamespace(type="private", id=ADMIN))
    run(manager.on_button(update, SimpleNamespace(bot=_bot())))
    return update


def test_the_owner_can_switch_the_check_off_and_on(manager):
    assert manager.join_check_enabled()

    _admin_callback(manager, "joinc_toggle")
    assert not manager.join_check_enabled()

    _admin_callback(manager, "joinc_toggle")
    assert manager.join_check_enabled()


def test_the_owner_can_write_their_own_question(manager):
    tapped = _admin_callback(manager, "joinc_ask")
    assert manager.edit_get(tapped, "awaiting_custom") == "join_question"

    _admin_text(manager, "Which exchange is this bot for? | okx")

    assert manager.join_check_kind() == "custom"
    assert manager.join_custom_question() == ("Which exchange is this bot for?", "okx")
    assert manager.edit_get(tapped, "awaiting_custom") is None


def test_a_question_without_its_answer_is_refused(manager):
    tapped = _admin_callback(manager, "joinc_ask")

    update = _admin_text(manager, "which exchange?")

    assert "|" in update.message.reply_html.await_args.args[0]
    assert manager.join_check_kind() != "custom"
    assert manager.edit_get(tapped, "awaiting_custom") == "join_question"


def test_the_owner_can_go_back_to_the_built_in_question(manager):
    manager.state["settings"]["join_check_kind"] = "custom"
    manager.state["settings"]["join_question"] = "Q?"
    manager.state["settings"]["join_answer"] = "a"
    _admin_callback(manager, "joinc_ask")          # the editor has to be open

    _admin_text(manager, "default")

    assert manager.join_check_kind() == "math"
    assert manager.join_custom_question() == ("", "")


def test_the_owner_can_forget_verified_members(manager):
    manager.verify_join_user(NEWCOMER, "Sam")

    _admin_callback(manager, "joinc_forget")

    assert manager.join_verified_count() == 0
    assert not manager.join_is_verified(NEWCOMER)


def test_the_screen_shows_what_a_stranger_receives(manager):
    manager.state["group"] = -100123
    manager.state["group_title"] = "Rates"

    text = manager.join_check_text()

    assert "Join check" in text and "Question they see" in text
    assert "Welcome they get" in text and "Rates" in text


def test_the_preview_sends_the_question_and_the_welcome(manager):
    fake = _bot()

    run(manager.join_check_preview(SimpleNamespace(effective_user=_user(ADMIN, "Admin"),
                                                  effective_chat=SimpleNamespace(type="private",
                                                                                id=ADMIN)),
                                   SimpleNamespace(bot=fake)))

    texts = sent_texts(fake)
    assert "One quick question" in texts[0]
    assert "Preview" in texts[1]
    assert "Verified" in texts[2]


# ── matching and storage ────────────────────────────────────────────────────
def test_answers_ignore_case_spaces_and_punctuation(manager):
    assert manager.join_answer_matches("OKX!", "okx")
    assert manager.join_answer_matches("  ok x ", "OKX")
    assert manager.join_answer_matches("11", "11")
    assert manager.join_answer_matches(" 11. ", "11")
    assert not manager.join_answer_matches("12", "11")
    assert not manager.join_answer_matches("", "okx")


def test_a_question_without_its_answer_is_dropped_on_load(manager):
    manager.STORE.save({
        "settings": dict(manager.DEFAULT_SETTINGS),
        "join_check": {"555": {"question": "Q?", "answer": ""},
                       "556": {"question": "Q?", "answer": "a"},
                       "bad": {"question": "Q?", "answer": "a"}},
        "join_verified": {"557": {"name": "Kim", "at": 1}, "nope": {"at": 2}},
        "join_invites": {"-100123": "https://t.me/+join42",
                         "-100999": "javascript:alert(1)"},
    })
    manager.refresh_state()

    assert list(manager.join_challenges()) == ["556"]
    assert list(manager.join_verified()) == ["557"]
    assert manager.state["join_invites"] == {"-100123": "https://t.me/+join42"}


def test_the_settings_survive_a_load(manager):
    manager.state["settings"].update({"join_check_enabled": "yes",
                                      "join_check_kind": "nonsense",
                                      "join_check_attempts": 99,
                                      "join_lock_minutes": 7})
    manager.save()
    manager.refresh_state()

    assert manager.join_check_enabled() is True
    assert manager.join_check_kind() == "math"
    assert manager.join_check_attempts() == 3
    assert manager.join_lock_minutes() == 15


def test_a_cooldown_refuses_even_the_right_answer(manager):
    fake = _bot()
    record = ask(manager, fake)
    for _ in range(manager.join_check_attempts()):
        run(manager.on_text(_say("wrong"), SimpleNamespace(bot=fake)))
    manager.join_challenge(NEWCOMER)["expires"] = int(time.time()) + 600   # not expired

    run(manager.on_text(_say(record["answer"]), SimpleNamespace(bot=fake)))

    assert not manager.join_is_verified(NEWCOMER)
    assert "Too many wrong answers" in sent_texts(fake)[-1]


def test_an_old_unanswered_question_is_forgotten_on_load(manager):
    old = int(time.time()) - manager.JOIN_CHALLENGE_TTL - 60
    manager.STORE.save({
        "settings": dict(manager.DEFAULT_SETTINGS),
        "join_check": {"555": {"question": "Q?", "answer": "a", "at": old},
                       "556": {"question": "Q?", "answer": "a", "at": int(time.time())}},
    })

    manager.refresh_state()

    assert list(manager.join_challenges()) == ["556"]
