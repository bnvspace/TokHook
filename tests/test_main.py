import asyncio
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from aiogram.types import BotDescription, BotShortDescription, Chat, Message, User

from ttd_bot import main, ui
from ttd_bot.config import Settings
from ttd_bot.rich import EditRichMessage, SendRichMessage

# Taken before any test runs: what importing the bot alone has loaded.
LOADED_WITH_THE_BOT = frozenset(sys.modules)


LINK = "https://vt.tiktok.com/ZSVqrd8mD/"


@pytest.fixture(autouse=True)
def _settings(monkeypatch, tmp_path):
    monkeypatch.setattr(
        main,
        "SETTINGS",
        Settings(
            telegram_bot_token="test",
            tiktok_cookies_path=None,
            camoufox_profile_path=tmp_path,
            required_channel_username="@GlitchTMA",
        ),
    )
    monkeypatch.setattr(main, "TEMP_ROOT", tmp_path)
    monkeypatch.setattr(main, "_RICH_ENABLED", True)
    main.ACTIVE_USERS.clear()
    main._LIVE_SCREENS.clear()


def _bad_request(text: str = "Bad Request: can't parse") -> TelegramBadRequest:
    return TelegramBadRequest(method=SendMessage(chat_id=42, text="test"), message=text)


class FakeBot:
    """The Bot API calls the handlers make, as mocks."""

    def __init__(self, status: str = "member") -> None:
        self.get_chat_member = AsyncMock(return_value=SimpleNamespace(status=status))
        self.progress = SimpleNamespace(message_id=77, edit_text=AsyncMock(), delete=AsyncMock())
        self.send_message = AsyncMock(return_value=self.progress)
        self.set_message_reaction = AsyncMock()
        self.delete_message = AsyncMock()
        self.calls = AsyncMock(return_value=SimpleNamespace(message_id=88))

    async def __call__(self, method):
        return await self.calls(method)

    def reactions(self) -> list[str]:
        out = []
        for call in self.set_message_reaction.await_args_list:
            reaction = call.kwargs["reaction"]
            out.append(reaction[0].emoji if reaction else "")
        return out


def _message(text: str, message_id: int = 1, **kwargs) -> Message:
    return Message(
        message_id=message_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=1, type="private"),
        from_user=User(id=42, is_bot=False, first_name="Test"),
        text=text,
        **kwargs,
    )


def _callback(data: str, bot: FakeBot, message: Message | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        data=data,
        bot=bot,
        from_user=SimpleNamespace(id=42),
        message=message,
        answer=AsyncMock(),
    )


class _NoopChatAction:
    @classmethod
    def upload_document(cls, **kwargs):
        return cls()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


@pytest.fixture
def downloads(monkeypatch):
    """A download that finds one video; the media sending is recorded, not done."""
    monkeypatch.setattr(main, "ChatActionSender", _NoopChatAction)
    monkeypatch.setattr(
        main,
        "download_tiktok_media",
        lambda *args, **kwargs: main.DownloadedMedia(videos=[], images=[]),
    )
    send_media = AsyncMock()
    monkeypatch.setattr(main, "_send_media", send_media)
    return send_media


# ── emoji and buttons ────────────────────────────────────────────────────────────────────────
def test_custom_emoji_rejection_keeps_download_progress_message() -> None:
    action = AsyncMock(side_effect=[_bad_request("Custom emoji are not allowed"), None])

    asyncio.run(main._send_emoji_text(action, f"Скачиваю… {main.LOADING_EMOJI}"))

    assert action.await_count == 2
    action.assert_awaited_with("Скачиваю… ⏳", parse_mode=main.ParseMode.HTML)


def test_custom_emoji_rejection_also_takes_icons_off_buttons() -> None:
    keyboard = main._subscription_keyboard(None)
    action = AsyncMock(side_effect=[_bad_request(), None])

    asyncio.run(main._send_emoji_text(action, "Подпишись", reply_markup=keyboard))

    retry_markup = action.await_args.kwargs["reply_markup"]
    channel_button = retry_markup.inline_keyboard[0][0]
    assert channel_button.icon_custom_emoji_id is None
    assert channel_button.text == "➡️ Подписаться на канал"
    assert channel_button.style == "primary"


def test_not_modified_is_not_retried() -> None:
    action = AsyncMock(side_effect=_bad_request("Bad Request: message is not modified"))

    with pytest.raises(TelegramBadRequest):
        asyncio.run(main._send_emoji_text(action, f"Скачиваю… {main.LOADING_EMOJI}"))
    assert action.await_count == 1


def test_tiktok_emoji_is_added_to_text_without_changing_links() -> None:
    action = AsyncMock()
    asyncio.run(main._send_emoji_text(action, '<a href="https://t.me/TikTok">канал</a> и TikTok-пост.'))
    action.assert_awaited_once_with(
        f'<a href="https://t.me/TikTok">канал</a> и пост TikTok {ui.TIKTOK_EMOJI}.',
        parse_mode=main.ParseMode.HTML,
    )


def test_subscription_callback_data_round_trip() -> None:
    for origin in ("w", "p"):
        for state in (None, False, True):
            assert ui.parse_subscription_callback(ui.subscription_callback(origin, state)) == (origin, state)
    assert ui.parse_subscription_callback("check_subscription") is None
    assert ui.parse_subscription_callback("sub:x:1") is None


def test_confirmed_subscription_is_a_disabled_mark() -> None:
    keyboard = main._subscription_keyboard(True)
    mark = keyboard.inline_keyboard[0][0]
    assert mark.text == "✅ Подписка подтверждена"
    assert mark.callback_data is None and mark.url is None
    assert mark.model_dump(exclude_none=True)["disabled"] == {}
    # The welcome keeps the way to the help screen.
    assert keyboard.inline_keyboard[-1][0].callback_data == ui.NAV_HELP


# ── subscription button ──────────────────────────────────────────────────────────────────────
def test_subscription_callback_checks_and_responds_on_every_press() -> None:
    bot = FakeBot("member")
    callback = _callback(ui.subscription_callback("w", None), bot)

    asyncio.run(main.subscription_callback_handler(callback))
    asyncio.run(main.subscription_callback_handler(callback))

    assert bot.get_chat_member.await_count == 2
    assert callback.answer.await_count == 2
    bot.send_message.assert_not_awaited()


def _run_welcome_presses(message: Message, data: str, presses: int = 2) -> tuple[AsyncMock, AsyncMock]:
    bot = FakeBot("member")

    async def apply_edit(text, *, reply_markup, parse_mode) -> None:
        object.__setattr__(message, "text", text)
        object.__setattr__(message, "reply_markup", reply_markup)

    with (
        patch.object(Message, "answer", new_callable=AsyncMock) as answer_mock,
        patch.object(Message, "edit_text", new_callable=AsyncMock) as edit_mock,
    ):
        edit_mock.side_effect = apply_edit
        for _ in range(presses):
            # The next press carries what the button shows now.
            buttons = [b for row in (message.reply_markup.inline_keyboard if message.reply_markup else []) for b in row]
            current = next((b.callback_data for b in buttons if b.callback_data and b.callback_data.startswith("sub:")), data)
            callback = _callback(current, bot, message)
            asyncio.run(main.subscription_callback_handler(callback))
    answer_mock.assert_not_awaited()
    return edit_mock, callback.answer


def test_subscription_callback_updates_only_the_welcome_status() -> None:
    message = _message(main._start_text(), reply_markup=main._subscription_keyboard())

    edit_mock, _ = _run_welcome_presses(message, ui.subscription_callback("w", None), presses=1)

    assert edit_mock.await_count == 2
    pending_text = edit_mock.await_args_list[0].args[0]
    assert pending_text.replace(f" {ui.TIKTOK_EMOJI}", "") == main._start_text(ui.SUBSCRIPTION_CHECKING_TEXT)
    assert message.text.replace(f" {ui.TIKTOK_EMOJI}", "") == main._start_text(main.SUBSCRIPTION_CONFIRMED_TEXT)
    mark = message.reply_markup.inline_keyboard[0][0]
    assert mark.text == "✅ Подписка подтверждена"
    assert mark.model_dump(exclude_none=True).get("disabled") == {}


def test_old_welcome_button_still_works() -> None:
    """A welcome sent before this version: plain text check button with the old callback data."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    old_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔍 Проверить подписку", callback_data=main.SUBSCRIPTION_CALLBACK),
    ]])
    message = _message("Привет! 👋\nЯ помогу скачать медиа из TikTok.", reply_markup=old_keyboard)

    edit_mock, answer = _run_welcome_presses(message, main.SUBSCRIPTION_CALLBACK, presses=1)

    assert edit_mock.await_count == 2
    assert main.SUBSCRIPTION_CONFIRMED_TEXT in message.text
    # The old message gets the new buttons.
    assert message.reply_markup.inline_keyboard[0][0].text == "✅ Подписка подтверждена"
    answer.assert_awaited_once_with("Подписка подтверждена ✅")


def test_pressing_a_confirmed_button_again_does_not_flicker() -> None:
    """Apps that do not know disabled buttons may still send the press: nothing changes then."""
    message = _message(
        main._start_text(main.SUBSCRIPTION_CONFIRMED_TEXT), reply_markup=main._subscription_keyboard(True)
    )

    edit_mock, answer = _run_welcome_presses(message, ui.subscription_callback("w", True), presses=1)

    edit_mock.assert_not_awaited()
    answer.assert_awaited_once_with("Подписка подтверждена ✅")


def test_subscription_callback_answers_negative_on_every_press() -> None:
    bot = FakeBot("left")
    callback = _callback(ui.subscription_callback("w", None), bot)

    asyncio.run(main.subscription_callback_handler(callback))
    asyncio.run(main.subscription_callback_handler(callback))

    assert bot.get_chat_member.await_count == 2
    assert callback.answer.await_count == 2
    assert callback.answer.await_args_list[0].kwargs["show_alert"] is True
    assert bot.send_message.await_count == 0


def test_confirmed_prompt_downloads_the_link_it_stands_under(downloads) -> None:
    link = _message(LINK, message_id=5)
    prompt = _message("Сначала подпишись", message_id=6, reply_to_message=link)
    bot = FakeBot("member")
    callback = _callback(ui.subscription_callback("p", False), bot, prompt)

    with patch.object(Message, "edit_text", new_callable=AsyncMock) as edit_mock:
        asyncio.run(main.subscription_callback_handler(callback))

    confirmed = edit_mock.await_args_list[0]
    assert confirmed.args[0] == main.SUBSCRIPTION_CONFIRMED_TEXT
    callback.answer.assert_awaited_once_with("Подписка подтверждена ✅ Скачиваю ссылку")
    progress_call = bot.send_message.await_args
    assert progress_call.kwargs["reply_parameters"].message_id == 5
    downloads.assert_awaited_once()
    assert bot.reactions() == [ui.REACTION_WORKING, ui.REACTION_DONE]
    assert 42 not in main.ACTIVE_USERS


# ── links ────────────────────────────────────────────────────────────────────────────────────
def test_link_handler_does_not_repeat_subscription_confirmation(downloads) -> None:
    bot = FakeBot("member")
    message = _message(LINK, message_id=9)

    with patch.object(Message, "bot", new=bot):
        asyncio.run(main.link_handler(message))

    bot.send_message.assert_awaited_once()
    call = bot.send_message.await_args
    assert call.args == (1, f"▰▱▱  Проверяю ссылку и готовлю загрузку… {main.LOADING_EMOJI}")
    assert call.kwargs["reply_parameters"].message_id == 9
    assert call.kwargs["reply_markup"] is None
    downloads.assert_awaited_once()
    bot.progress.delete.assert_awaited_once()
    assert bot.reactions() == [ui.REACTION_WORKING, ui.REACTION_DONE]
    assert bot.set_message_reaction.await_args.kwargs["is_big"] is True


def test_link_from_unsubscribed_user_gets_prompt_under_the_link(downloads) -> None:
    bot = FakeBot("left")
    message = _message(LINK, message_id=9)

    with patch.object(Message, "bot", new=bot):
        asyncio.run(main.link_handler(message))

    call = bot.send_message.await_args
    assert "Сначала подпишись" in call.args[1]
    assert call.kwargs["reply_parameters"].message_id == 9
    check = call.kwargs["reply_markup"].inline_keyboard[1][0]
    assert check.callback_data == ui.subscription_callback("p", False)
    downloads.assert_not_awaited()
    bot.set_message_reaction.assert_not_awaited()


def test_download_error_offers_retry_and_sad_reaction(monkeypatch, downloads) -> None:
    def broken(*args, **kwargs):
        raise main.TikTokDownloadError("Не удалось найти видео или изображения по этой ссылке.")

    monkeypatch.setattr(main, "download_tiktok_media", broken)
    bot = FakeBot("member")
    message = _message(LINK, message_id=9)

    with patch.object(Message, "bot", new=bot):
        asyncio.run(main.link_handler(message))

    error = bot.progress.edit_text.await_args
    assert error.args[0] == "Не удалось найти видео или изображения по этой ссылке."
    assert error.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == ui.RETRY
    bot.progress.delete.assert_not_awaited()
    assert bot.reactions() == [ui.REACTION_WORKING, ui.REACTION_FAILED]
    assert 42 not in main.ACTIVE_USERS


def test_retry_runs_the_link_again_in_the_same_message(downloads) -> None:
    link = _message(LINK, message_id=5)
    error = _message("Не удалось скачать", message_id=6, reply_to_message=link)
    bot = FakeBot("member")
    callback = _callback(ui.RETRY, bot, error)

    with (
        patch.object(Message, "edit_text", new_callable=AsyncMock) as edit_mock,
        patch.object(Message, "delete", new_callable=AsyncMock) as delete_mock,
    ):
        asyncio.run(main.retry_callback_handler(callback))

    callback.answer.assert_awaited_once_with("Пробую ещё раз")
    first_edit = edit_mock.await_args_list[0]
    assert first_edit.args[0].startswith("▰▱▱")
    assert first_edit.kwargs["reply_markup"] is None  # the retry button goes away
    bot.send_message.assert_not_awaited()
    downloads.assert_awaited_once()
    delete_mock.assert_awaited_once()
    assert bot.reactions() == [ui.REACTION_WORKING, ui.REACTION_DONE]


def test_retry_without_the_link_asks_for_it_again(downloads) -> None:
    bot = FakeBot("member")
    callback = _callback(ui.RETRY, bot, _message("Не удалось скачать", message_id=6))

    asyncio.run(main.retry_callback_handler(callback))

    assert callback.answer.await_args.kwargs["show_alert"] is True
    downloads.assert_not_awaited()


def test_busy_user_gets_a_toast_on_retry(downloads) -> None:
    link = _message(LINK, message_id=5)
    bot = FakeBot("member")
    callback = _callback(ui.RETRY, bot, _message("Ошибка", message_id=6, reply_to_message=link))
    main.ACTIVE_USERS.add(42)

    asyncio.run(main.retry_callback_handler(callback))

    callback.answer.assert_awaited_once_with(main.BUSY_TEXT)
    downloads.assert_not_awaited()
    assert 42 in main.ACTIVE_USERS  # the running download keeps its slot


# ── screens ──────────────────────────────────────────────────────────────────────────────────
def test_start_for_a_subscriber_shows_confirmed_welcome_and_keeps_one_screen() -> None:
    bot = FakeBot("member")
    main._LIVE_SCREENS[1] = 50
    command = _message("/start", message_id=60)
    sent = SimpleNamespace(message_id=61)

    with (
        patch.object(Message, "bot", new=bot),
        patch.object(Message, "answer", new_callable=AsyncMock, return_value=sent) as answer_mock,
        patch.object(Message, "delete", new_callable=AsyncMock) as delete_mock,
    ):
        asyncio.run(main.start_handler(command))

    text = answer_mock.await_args.args[0]
    assert main.SUBSCRIPTION_CONFIRMED_TEXT in text
    assert answer_mock.await_args.kwargs["reply_markup"].inline_keyboard[0][0].text == "✅ Подписка подтверждена"
    bot.delete_message.assert_awaited_once_with(chat_id=1, message_id=50)
    delete_mock.assert_awaited_once()  # the /start itself
    assert main._LIVE_SCREENS[1] == 61


def test_start_for_a_newcomer_offers_the_check() -> None:
    bot = FakeBot("left")
    with (
        patch.object(Message, "bot", new=bot),
        patch.object(Message, "answer", new_callable=AsyncMock, return_value=SimpleNamespace(message_id=2)) as answer_mock,
        patch.object(Message, "delete", new_callable=AsyncMock),
    ):
        asyncio.run(main.start_handler(_message("/start")))

    keyboard = answer_mock.await_args.kwargs["reply_markup"]
    assert keyboard.inline_keyboard[0][0].url == "https://t.me/GlitchTMA"
    assert keyboard.inline_keyboard[1][0].callback_data == ui.subscription_callback("w", None)


def test_help_is_a_rich_message() -> None:
    bot = FakeBot()
    with (
        patch.object(Message, "bot", new=bot),
        patch.object(Message, "delete", new_callable=AsyncMock),
    ):
        asyncio.run(main.help_handler(_message("/help")))

    method = bot.calls.await_args.args[0]
    assert isinstance(method, SendRichMessage)
    assert method.rich_message["html"].startswith("<h2>")
    assert method.reply_markup.inline_keyboard[0][0].callback_data == ui.NAV_HOME
    bot.send_message.assert_not_awaited()


def test_help_falls_back_to_plain_html_when_rich_is_refused() -> None:
    bot = FakeBot()
    bot.calls.side_effect = _bad_request("Bad Request: can't parse rich message")
    sent = SimpleNamespace(message_id=3)
    bot.send_message.return_value = sent

    result = asyncio.run(main._send_help(bot, 1))

    assert result is sent
    assert bot.calls.await_count == 2  # with custom emoji, then with ordinary ones
    text = bot.send_message.await_args.args[1]
    assert text.startswith("<b>❓ Как скачать</b>")


def test_help_button_edits_the_message_in_place() -> None:
    bot = FakeBot()
    message = _message("Пришли ссылку", message_id=7)
    callback = _callback(ui.NAV_HELP, bot, message)

    with patch.object(Message, "bot", new=bot):
        asyncio.run(main.help_callback_handler(callback))

    method = bot.calls.await_args.args[0]
    assert isinstance(method, EditRichMessage)
    assert method.message_id == 7
    bot.send_message.assert_not_awaited()


def test_back_button_shows_the_welcome_in_place() -> None:
    bot = FakeBot("member")
    message = _message("help", message_id=7)
    callback = _callback(ui.NAV_HOME, bot, message)

    with (
        patch.object(Message, "bot", new=bot),
        patch.object(Message, "edit_text", new_callable=AsyncMock) as edit_mock,
    ):
        asyncio.run(main.home_callback_handler(callback))

    assert main.SUBSCRIPTION_CONFIRMED_TEXT in edit_mock.await_args.args[0]
    bot.send_message.assert_not_awaited()


def test_back_button_sends_welcome_anew_when_the_help_cannot_become_text() -> None:
    bot = FakeBot("member")
    bot.send_message.return_value = SimpleNamespace(message_id=8)
    message = _message("help", message_id=7)
    main._LIVE_SCREENS[1] = 7
    callback = _callback(ui.NAV_HOME, bot, message)

    with (
        patch.object(Message, "bot", new=bot),
        patch.object(Message, "edit_text", new_callable=AsyncMock, side_effect=_bad_request("Bad Request: message can't be edited")),
        patch.object(Message, "delete", new_callable=AsyncMock) as delete_mock,
    ):
        asyncio.run(main.home_callback_handler(callback))

    bot.send_message.assert_awaited_once()
    delete_mock.assert_awaited_once()
    assert main._LIVE_SCREENS[1] == 8


def test_confirming_while_another_link_downloads_leaves_a_retry_button(downloads) -> None:
    link = _message(LINK, message_id=5)
    prompt = _message("Сначала подпишись", message_id=6, reply_to_message=link)
    bot = FakeBot("member")
    callback = _callback(ui.subscription_callback("p", False), bot, prompt)
    main.ACTIVE_USERS.add(42)

    with patch.object(Message, "edit_text", new_callable=AsyncMock) as edit_mock:
        asyncio.run(main.subscription_callback_handler(callback))

    assert edit_mock.await_count == 1
    text = edit_mock.await_args.args[0]
    assert main.SUBSCRIPTION_CONFIRMED_TEXT in text and ui.LINK_WAITS_TEXT in text
    assert edit_mock.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == ui.RETRY
    callback.answer.assert_awaited_once_with(main.BUSY_TEXT, show_alert=True)
    downloads.assert_not_awaited()
    assert 42 in main.ACTIVE_USERS  # the running download keeps its slot


def test_full_download_queue_offers_retry_and_takes_the_reaction_back(monkeypatch, downloads) -> None:
    monkeypatch.setattr(main, "DOWNLOAD_SEMAPHORE", asyncio.Semaphore(0))
    monkeypatch.setattr(main, "DOWNLOAD_SLOT_WAIT_SECONDS", 0.01)
    bot = FakeBot("member")

    with patch.object(Message, "bot", new=bot):
        asyncio.run(main.link_handler(_message(LINK, message_id=9)))

    busy = bot.progress.edit_text.await_args
    assert busy.args[0].startswith("Сейчас бот занят")
    assert busy.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == ui.RETRY
    assert bot.reactions() == [ui.REACTION_WORKING, ""]
    downloads.assert_not_awaited()
    assert 42 not in main.ACTIVE_USERS


def test_link_in_a_forum_topic_is_answered_in_that_topic(downloads) -> None:
    bot = FakeBot("member")
    message = Message(
        message_id=9,
        date=datetime.now(timezone.utc),
        chat=Chat(id=-100, type="supergroup", is_forum=True),
        from_user=User(id=42, is_bot=False, first_name="Test"),
        text=LINK,
        message_thread_id=5,
        is_topic_message=True,
    )

    with patch.object(Message, "bot", new=bot):
        asyncio.run(main.link_handler(message))

    assert bot.send_message.await_args.kwargs["message_thread_id"] == 5
    assert downloads.await_args.args[3] == 5


def test_unknown_rich_method_switches_to_plain_html_for_good() -> None:
    from aiogram.exceptions import TelegramNotFound

    bot = FakeBot()
    bot.calls.side_effect = TelegramNotFound(method=SendMessage(chat_id=1, text="t"), message="Not Found")
    bot.send_message.return_value = SimpleNamespace(message_id=3)

    asyncio.run(main._send_help(bot, 1))
    asyncio.run(main._send_help(bot, 1))

    assert bot.calls.await_count == 1  # the second help does not even try
    assert main._RICH_ENABLED is False
    assert bot.send_message.await_count == 2


def test_help_button_falls_back_to_a_plain_edit() -> None:
    bot = FakeBot()
    bot.calls.side_effect = _bad_request("Bad Request: rich message can't be used here")
    message = _message("Пришли ссылку", message_id=7)

    with (
        patch.object(Message, "bot", new=bot),
        patch.object(Message, "edit_text", new_callable=AsyncMock) as edit_mock,
    ):
        asyncio.run(main._edit_help(message))

    assert bot.calls.await_count == 2
    assert edit_mock.await_args.args[0].startswith("<b>❓ Как скачать</b>")
    assert edit_mock.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == ui.NAV_HOME
    bot.send_message.assert_not_awaited()


def test_help_button_sends_anew_when_the_message_cannot_change() -> None:
    bot = FakeBot()
    refused = _bad_request("Bad Request: message can't be edited")
    bot.calls.side_effect = [refused, refused, SimpleNamespace(message_id=8)]
    message = _message("Пришли ссылку", message_id=7)
    main._LIVE_SCREENS[1] = 7

    with (
        patch.object(Message, "bot", new=bot),
        patch.object(Message, "edit_text", new_callable=AsyncMock, side_effect=refused),
        patch.object(Message, "delete", new_callable=AsyncMock) as delete_mock,
    ):
        asyncio.run(main._edit_help(message))

    assert isinstance(bot.calls.await_args.args[0], SendRichMessage)
    delete_mock.assert_awaited_once()
    assert main._LIVE_SCREENS[1] == 8


# ── bot profile ──────────────────────────────────────────────────────────────────────────────
def test_profile_setup_keeps_a_description_set_in_botfather() -> None:
    bot = SimpleNamespace(
        set_my_commands=AsyncMock(),
        set_chat_menu_button=AsyncMock(),
        get_my_description=AsyncMock(return_value=BotDescription(description="Своё описание")),
        get_my_short_description=AsyncMock(return_value=BotShortDescription(short_description="")),
        set_my_description=AsyncMock(),
        set_my_short_description=AsyncMock(),
    )

    asyncio.run(main.setup_bot_profile(bot))

    assert bot.set_my_commands.await_count == 2
    assert [c.command for c in bot.set_my_commands.await_args.args[0]] == ["start", "help"]
    bot.set_chat_menu_button.assert_awaited_once()
    # Only the default description is read and written: a Russian one from BotFather is not
    # overridden by a Russian one of the bot.
    bot.get_my_description.assert_awaited_once_with()
    bot.set_my_description.assert_not_awaited()
    bot.set_my_short_description.assert_awaited_once_with(ui.SHORT_DESCRIPTION)


def test_profile_setup_failure_does_not_stop_the_bot() -> None:
    error = _bad_request()
    bot = SimpleNamespace(
        set_my_commands=AsyncMock(side_effect=error),
        set_chat_menu_button=AsyncMock(side_effect=error),
        get_my_description=AsyncMock(side_effect=error),
        get_my_short_description=AsyncMock(),
        set_my_description=AsyncMock(),
        set_my_short_description=AsyncMock(),
    )

    asyncio.run(main.setup_bot_profile(bot))

    bot.set_my_description.assert_not_awaited()


def test_bot_process_does_not_load_the_heavy_packages() -> None:
    """yt-dlp and Camoufox run as separate processes: imported into the bot they would only slow
    its start down and stay in its memory."""
    assert not {"yt_dlp", "camoufox", "playwright", "curl_cffi"} & LOADED_WITH_THE_BOT
