from __future__ import annotations

import asyncio
import logging
import os
from collections import OrderedDict
from collections.abc import Awaitable
from functools import partial
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramNotFound
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    MenuButtonCommands,
    Message,
    ReactionTypeEmoji,
    ReplyParameters,
    User,
)
from aiogram.utils.chat_action import ChatActionSender

from ttd_bot import ui
from ttd_bot.config import Settings
from ttd_bot.downloader import DownloadedMedia, TikTokDownloadError, download_tiktok_media, extract_tiktok_url
from ttd_bot.rich import EditRichMessage, SendRichMessage
from ttd_bot.ui import LOADING_EMOJI, SUBSCRIPTION_CALLBACK, SUBSCRIPTION_CONFIRMED_TEXT


router = Router()
SETTINGS: Settings | None = None
_DEFAULT_TEMP_ROOT = Path(__file__).resolve().parents[1] / "tmp"
TEMP_ROOT = Path(os.getenv("TTD_TEMP_ROOT", str(_DEFAULT_TEMP_ROOT))).expanduser()
DOWNLOAD_SEMAPHORE = asyncio.Semaphore(2)
ACTIVE_USERS: set[int] = set()
ACTIVE_USERS_LOCK = asyncio.Lock()
DOWNLOAD_SLOT_WAIT_SECONDS = 0.2

SUBSCRIBED_STATUSES = {"member", "administrator", "creator"}
SUBSCRIPTION_CHECK_FAILED_TEXT = (
    "Не удалось проверить подписку. Убедись, что бот добавлен администратором канала."
)
BUSY_TEXT = "Предыдущая ссылка ещё обрабатывается. Подожди немного."

# The screen (welcome or help) a command sent last in each chat: the next command removes it,
# so the chat holds one live screen. Bounded: the oldest chats are forgotten first.
_LIVE_SCREENS: OrderedDict[int, int] = OrderedDict()
_LIVE_SCREENS_LIMIT = 10_000
# False once Telegram answers that it does not know the rich message methods at all.
_RICH_ENABLED = True


class SubscriptionCheckError(RuntimeError):
    """Raised when Telegram did not allow checking channel membership."""


# ── sending ──────────────────────────────────────────────────────────────────────────────────
def _not_modified(exc: TelegramBadRequest) -> bool:
    return "message is not modified" in exc.message.lower()


async def _send_emoji_text(action, text: str, **kwargs) -> Message:
    """Send or edit HTML text. The look never costs the message: when Telegram refuses it, the
    same text goes again with ordinary emoji and buttons without custom emoji icons."""
    text = ui.with_tiktok_emoji(text)
    try:
        return await action(text, parse_mode=ParseMode.HTML, **kwargs)
    except TelegramBadRequest as exc:
        if _not_modified(exc):
            raise
        fallback = ui.plain_emoji(text)
        markup = kwargs.get("reply_markup")
        plain_markup = ui.without_icons(markup) if isinstance(markup, InlineKeyboardMarkup) else markup
        if fallback == text and plain_markup is markup:
            raise
        if plain_markup is not markup:
            kwargs = {**kwargs, "reply_markup": plain_markup}
        return await action(fallback, parse_mode=ParseMode.HTML, **kwargs)


async def _edit_text(message: Message, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    """Edit in place; a refresh with nothing new is not an error."""
    try:
        await _send_emoji_text(message.edit_text, text, reply_markup=markup)
    except TelegramBadRequest as exc:
        if not _not_modified(exc):
            raise


async def _quietly(call: Awaitable, what: str, timeout: float = 5) -> None:
    """A call whose failure changes nothing for the person (a reaction, a cleanup)."""
    try:
        async with asyncio.timeout(timeout):
            await call
    except (TelegramAPIError, TimeoutError):
        logging.debug("Could not %s", what, exc_info=True)


async def _react(
    bot: Bot,
    chat_id: int,
    message_id: int | None,
    emoji: str | None,
    *,
    big: bool = False,
) -> None:
    """A reaction on the person's link; None takes the bot's reaction away."""
    if message_id is None:
        return
    reaction = [ReactionTypeEmoji(emoji=emoji)] if emoji else []
    await _quietly(
        bot.set_message_reaction(
            chat_id=chat_id,
            message_id=message_id,
            reaction=reaction,
            is_big=big or None,
        ),
        "set a reaction",
        timeout=3,
    )


def _thread(message: Message) -> int | None:
    """The forum topic a message is in, the way aiogram's message.answer picks it."""
    return message.message_thread_id if message.is_topic_message else None


def _reply_to(message_id: int | None) -> ReplyParameters | None:
    if message_id is None:
        return None
    return ReplyParameters(message_id=message_id, allow_sending_without_reply=True)


def _rich_variants(html: str) -> list[str]:
    plain = ui.plain_emoji(html)
    return [html] if plain == html else [html, plain]


def _rich_failed(exc: TelegramAPIError) -> None:
    global _RICH_ENABLED
    if isinstance(exc, TelegramNotFound):
        _RICH_ENABLED = False
        logging.warning("Telegram does not know rich messages; plain HTML from now on")
    else:
        logging.info("Rich message refused: %s", getattr(exc, "message", exc))


# ── screens ──────────────────────────────────────────────────────────────────────────────────
def _channel() -> str:
    return _get_settings().required_channel_username


def _channel_url() -> str:
    username = _channel().lstrip("@")
    return f"https://t.me/{username}"


def _start_text(status: str | None = None) -> str:
    return ui.start_text(_channel_url(), status)


def _subscription_prompt() -> str:
    return ui.subscription_prompt(_channel_url())


def _subscription_keyboard(
    is_subscribed: bool | None = None,
    *,
    origin: str = "w",
) -> InlineKeyboardMarkup:
    return ui.subscription_keyboard(is_subscribed, origin=origin, channel_url=_channel_url())


def _subscription_button_state(message: Message) -> bool | None:
    return ui.subscription_button_state(message.reply_markup)


def _home(state: bool | None) -> tuple[str, InlineKeyboardMarkup]:
    text = _start_text(SUBSCRIPTION_CONFIRMED_TEXT if state else None)
    return text, _subscription_keyboard(True if state else None)


async def _known_subscription(bot: Bot, user: User | None) -> bool | None:
    """True for a subscriber; None when not subscribed or Telegram did not say (the welcome then
    simply offers the check button)."""
    if user is None:
        return None
    try:
        return True if await _is_subscribed(bot, user.id) else None
    except SubscriptionCheckError:
        logging.warning("Could not check subscription for user %s", user.id)
        return None


async def _send_help(bot: Bot, chat_id: int, thread_id: int | None = None) -> Message:
    """The help screen as a new message: rich, and ordinary HTML if Telegram refuses it."""
    keyboard = ui.help_keyboard()
    if _RICH_ENABLED:
        for html in _rich_variants(ui.help_rich_html(_channel())):
            try:
                return await bot(
                    SendRichMessage(
                        chat_id=chat_id,
                        message_thread_id=thread_id,
                        rich_message={"html": html},
                        reply_markup=keyboard,
                    )
                )
            except TelegramAPIError as exc:
                _rich_failed(exc)
                if not isinstance(exc, TelegramBadRequest):
                    break
    return await _send_emoji_text(
        partial(bot.send_message, chat_id, message_thread_id=thread_id),
        ui.help_plain_html(_channel()),
        reply_markup=keyboard,
    )


async def _edit_help(message: Message) -> None:
    """The help screen in place of this message: rich, plain, or (no longer editable) a new one."""
    bot = message.bot
    keyboard = ui.help_keyboard()
    if _RICH_ENABLED:
        for html in _rich_variants(ui.help_rich_html(_channel())):
            try:
                await bot(
                    EditRichMessage(
                        chat_id=message.chat.id,
                        message_id=message.message_id,
                        rich_message={"html": html},
                        reply_markup=keyboard,
                    )
                )
                return
            except TelegramBadRequest as exc:
                if _not_modified(exc):
                    return
                _rich_failed(exc)
            except TelegramAPIError as exc:
                _rich_failed(exc)
                break
    try:
        await _edit_text(message, ui.help_plain_html(_channel()), keyboard)
        return
    except TelegramAPIError:
        logging.debug("Could not edit the help screen in place", exc_info=True)
    await _swap_screen(message, await _send_help(bot, message.chat.id, _thread(message)))


async def _edit_home(message: Message, user: User | None) -> None:
    text, keyboard = _home(await _known_subscription(message.bot, user))
    try:
        await _edit_text(message, text, keyboard)
        return
    except TelegramAPIError:
        logging.debug("Could not edit the welcome screen in place", exc_info=True)
    sent = await _send_emoji_text(
        partial(message.bot.send_message, message.chat.id, message_thread_id=_thread(message)),
        text,
        reply_markup=keyboard,
    )
    await _swap_screen(message, sent)


async def _swap_screen(old: Message, new: Message) -> None:
    """A screen that could not change in place was sent anew: the old one goes away."""
    chat_id = old.chat.id
    if _LIVE_SCREENS.get(chat_id) == old.message_id:
        _LIVE_SCREENS[chat_id] = new.message_id
    await _quietly(old.delete(), "delete the replaced screen")


async def _remember_screen(command: Message, screen: Message) -> None:
    """A screen asked for by a command: the previous screen and, in a private chat, the command
    itself are removed, so the chat holds one live screen and no trail of /start."""
    chat_id = command.chat.id
    old = _LIVE_SCREENS.pop(chat_id, None)
    _LIVE_SCREENS[chat_id] = screen.message_id
    while len(_LIVE_SCREENS) > _LIVE_SCREENS_LIMIT:
        _LIVE_SCREENS.popitem(last=False)
    if old and old != screen.message_id:
        await _quietly(command.bot.delete_message(chat_id=chat_id, message_id=old), "delete the old screen")
    if command.chat.type == "private":
        await _quietly(command.delete(), "delete the command")


# ── handlers ─────────────────────────────────────────────────────────────────────────────────
@router.message(Command("strat"))
@router.message(CommandStart())
async def start_handler(message: Message) -> None:
    text, keyboard = _home(await _known_subscription(message.bot, message.from_user))
    sent = await _send_emoji_text(message.answer, text, reply_markup=keyboard)
    await _remember_screen(message, sent)


@router.message(Command("help"))
async def help_handler(message: Message) -> None:
    sent = await _send_help(message.bot, message.chat.id, _thread(message))
    await _remember_screen(message, sent)


@router.callback_query(F.data == ui.NAV_HELP)
async def help_callback_handler(callback: CallbackQuery) -> None:
    await callback.answer()
    if isinstance(callback.message, Message):
        await _edit_help(callback.message)
    elif callback.message is not None:
        await _send_help(callback.bot, callback.message.chat.id)


@router.callback_query(F.data == ui.NAV_HOME)
async def home_callback_handler(callback: CallbackQuery) -> None:
    await callback.answer()
    if isinstance(callback.message, Message):
        await _edit_home(callback.message, callback.from_user)
    elif callback.message is not None:
        text, keyboard = _home(await _known_subscription(callback.bot, callback.from_user))
        await _send_emoji_text(
            partial(callback.bot.send_message, callback.message.chat.id), text, reply_markup=keyboard
        )


@router.callback_query(
    F.data.startswith(ui.SUBSCRIPTION_PREFIX) | (F.data == SUBSCRIPTION_CALLBACK)
)
async def subscription_callback_handler(callback: CallbackQuery) -> None:
    message = callback.message if isinstance(callback.message, Message) else None
    parsed = ui.parse_subscription_callback(callback.data)
    if parsed is not None:
        origin, previous_state = parsed
    else:
        # A button of a message sent before this version: what it is and what it showed is in its text.
        is_old_welcome = message is not None and (message.text or "").startswith("Привет! ")
        origin = "w" if is_old_welcome else "p"
        previous_state = _subscription_button_state(message) if message else None
    is_welcome = origin == "w"
    checking = is_welcome and previous_state is None

    def render(status: str | None = None) -> str:
        return _start_text(status) if is_welcome else status or _subscription_prompt()

    async def edit_status(text: str, state: bool | None) -> None:
        if message is None:
            return
        try:
            async with asyncio.timeout(3):
                await _send_emoji_text(
                    message.edit_text,
                    text,
                    reply_markup=_subscription_keyboard(state, origin=origin),
                )
        except (TelegramAPIError, TimeoutError):
            logging.debug("Could not update subscription message", exc_info=True)

    if checking:
        await edit_status(render(ui.SUBSCRIPTION_CHECKING_TEXT), None)
    try:
        is_subscribed = await _is_subscribed(callback.bot, callback.from_user.id)
    except SubscriptionCheckError:
        logging.exception("Could not check subscription for user %s", callback.from_user.id)
        if checking:
            await edit_status(render(), None)
        await callback.answer(SUBSCRIPTION_CHECK_FAILED_TEXT, show_alert=True)
        return

    # The prompt stands under the link the person sent before subscribing: that link is downloaded
    # right after the check. The person's slot is taken first, so a busy person is told so and the
    # link keeps a button, instead of a promise that is never kept.
    user_id = callback.from_user.id
    link = message.reply_to_message if is_subscribed and message is not None and origin == "p" else None
    url = extract_tiktok_url(link.text or link.caption or "") if link is not None else None
    if url is not None and not await _claim_user(user_id):
        try:
            await _edit_text(
                message,
                f"{SUBSCRIPTION_CONFIRMED_TEXT}\n\n{ui.LINK_WAITS_TEXT}",
                ui.retry_keyboard(),
            )
        except TelegramAPIError:
            logging.debug("Could not update subscription message", exc_info=True)
        await callback.answer(BUSY_TEXT, show_alert=True)
        return

    try:
        if message and (checking or previous_state is not is_subscribed):
            await edit_status(render(SUBSCRIPTION_CONFIRMED_TEXT if is_subscribed else None), is_subscribed)

        if not is_subscribed:
            await callback.answer(
                "Подпишись на канал и нажми кнопку ещё раз.",
                show_alert=True,
            )
            return
        if url is None:
            await callback.answer("Подписка подтверждена ✅")
            return
        await callback.answer("Подписка подтверждена ✅ Скачиваю ссылку")
        await _download_link(
            callback.bot, message.chat.id, user_id, url, link.message_id, thread_id=_thread(message)
        )
    finally:
        if url is not None:
            _release_user(user_id)


@router.callback_query(F.data == ui.RETRY)
async def retry_callback_handler(callback: CallbackQuery) -> None:
    """The retry button under an error: the error stands under the link, so the link is known."""
    message = callback.message if isinstance(callback.message, Message) else None
    link = message.reply_to_message if message is not None else None
    url = extract_tiktok_url(link.text or link.caption or "") if link is not None else None
    if message is None or link is None or url is None:
        await callback.answer("Не вижу ссылку. Пришли её ещё раз сообщением.", show_alert=True)
        return
    user_id = callback.from_user.id
    if not await _claim_user(user_id):
        await callback.answer(BUSY_TEXT)
        return
    try:
        await callback.answer("Пробую ещё раз")
        await _download_link(
            callback.bot,
            message.chat.id,
            user_id,
            url,
            link.message_id,
            progress=message,
            thread_id=_thread(message),
        )
    finally:
        _release_user(user_id)


@router.message(F.text)
async def link_handler(message: Message) -> None:
    url = extract_tiktok_url(message.text or "")
    if not url:
        await _send_emoji_text(
            message.answer,
            "Пришли ссылку на пост TikTok сообщением.",
            reply_markup=ui.help_button_keyboard(),
        )
        return

    if message.from_user is None:
        return
    user_id = message.from_user.id
    if not await _claim_user(user_id):
        await message.answer(BUSY_TEXT)
        return
    try:
        await _download_link(
            message.bot, message.chat.id, user_id, url, message.message_id, thread_id=_thread(message)
        )
    finally:
        _release_user(user_id)


# ── download ─────────────────────────────────────────────────────────────────────────────────
async def _claim_user(user_id: int) -> bool:
    async with ACTIVE_USERS_LOCK:
        if user_id in ACTIVE_USERS:
            return False
        ACTIVE_USERS.add(user_id)
        return True


def _release_user(user_id: int) -> None:
    ACTIVE_USERS.discard(user_id)


async def _download_link(
    bot: Bot,
    chat_id: int,
    user_id: int,
    url: str,
    link_message_id: int | None,
    progress: Message | None = None,
    thread_id: int | None = None,
) -> None:
    """One link, start to finish. Everything the bot says about it stands under the link (a reply)
    and changes in place; an error keeps a retry button. A reaction on the link shows how it goes:
    👀 working, 🔥 done, 😢 failed. The caller holds the person's slot (_claim_user)."""

    async def show(text: str, markup: InlineKeyboardMarkup | None = None) -> Message:
        nonlocal progress
        if progress is None:
            progress = await _send_emoji_text(
                partial(bot.send_message, chat_id, message_thread_id=thread_id),
                text,
                reply_parameters=_reply_to(link_message_id),
                reply_markup=markup,
            )
        else:
            await _edit_text(progress, text, markup)
        return progress

    async def fail(text: str) -> None:
        try:
            await show(text, ui.retry_keyboard())
        except TelegramAPIError:
            logging.warning("Could not show the download error", exc_info=True)
        await _react(bot, chat_id, link_message_id, ui.REACTION_FAILED)

    try:
        try:
            is_subscribed = await _is_subscribed(bot, user_id)
        except SubscriptionCheckError:
            logging.exception("Could not check subscription for user %s", user_id)
            await show(SUBSCRIPTION_CHECK_FAILED_TEXT, _subscription_keyboard(None, origin="p"))
            return

        if not is_subscribed:
            await show(_subscription_prompt(), _subscription_keyboard(False, origin="p"))
            return

        progress_message = await show(f"▰▱▱  Проверяю ссылку и готовлю загрузку… {LOADING_EMOJI}")
        await _react(bot, chat_id, link_message_id, ui.REACTION_WORKING)
        try:
            await asyncio.wait_for(
                DOWNLOAD_SEMAPHORE.acquire(),
                timeout=DOWNLOAD_SLOT_WAIT_SECONDS,
            )
        except asyncio.TimeoutError:
            await show(
                "Сейчас бот занят другими загрузками. Попробуй ещё раз через несколько секунд.",
                ui.retry_keyboard(),
            )
            await _react(bot, chat_id, link_message_id, None)
            return

        try:
            TEMP_ROOT.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix="ttd_", dir=TEMP_ROOT) as temp_dir:
                download_dir = Path(temp_dir)
                async with ChatActionSender.upload_document(
                    chat_id=chat_id, bot=bot, message_thread_id=thread_id
                ):
                    media = await _download_with_progress(
                        progress_message,
                        download_tiktok_media,
                        url,
                        download_dir,
                        _get_settings().tiktok_cookies_path,
                        _get_settings().camoufox_profile_path,
                    )

                await _edit_progress(progress_message, "▰▰▰  Медиа скачано. Отправляю в Telegram…")
                await _send_media(bot, chat_id, media, thread_id)
        finally:
            DOWNLOAD_SEMAPHORE.release()
    except TikTokDownloadError as exc:
        await fail(escape(str(exc)))
        return
    except Exception:
        logging.exception("Unhandled error while processing TikTok URL: %s", url)
        await fail("Что-то пошло не так при обработке ссылки.")
        return

    if progress is not None:
        await _quietly(progress.delete(), "delete download progress")
    await _react(bot, chat_id, link_message_id, ui.REACTION_DONE, big=True)


async def _edit_progress(message: Message, text: str) -> None:
    try:
        async with asyncio.timeout(5):
            await _send_emoji_text(message.edit_text, f"{text} {LOADING_EMOJI}")
    except (TelegramAPIError, TimeoutError):
        logging.debug("Could not edit download progress", exc_info=True)


async def _download_with_progress(message: Message, download, *args) -> DownloadedMedia:
    loop = asyncio.get_running_loop()
    started = loop.time()
    stage = "Открываю ссылку TikTok"

    def report_stage(value: str) -> None:
        nonlocal stage
        stage = value

    task = asyncio.create_task(asyncio.to_thread(download, *args, on_stage=report_stage))
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=4)
            if done:
                return task.result()
            elapsed = int(loop.time() - started)
            await _edit_progress(message, f"▰▰▱  {stage}… {elapsed} сек.")
    finally:
        if not task.done():
            task.cancel()


async def _send_media(
    bot: Bot,
    chat_id: int,
    media: DownloadedMedia,
    thread_id: int | None = None,
) -> None:
    where = {"chat_id": chat_id, "message_thread_id": thread_id}
    for video_path in media.videos:
        async with ChatActionSender.upload_video(bot=bot, **where):
            await bot.send_video(
                video=FSInputFile(video_path),
                supports_streaming=True,
                **where,
            )

    if len(media.images) == 1:
        image_path = media.images[0]
        async with ChatActionSender.upload_photo(bot=bot, **where):
            await bot.send_photo(photo=FSInputFile(image_path), **where)
        return

    for chunk in _chunked(media.images, 10):
        if len(chunk) == 1:
            async with ChatActionSender.upload_photo(bot=bot, **where):
                await bot.send_photo(photo=FSInputFile(chunk[0]), **where)
            continue

        album = [InputMediaPhoto(media=FSInputFile(path)) for path in chunk]
        async with ChatActionSender.upload_photo(bot=bot, **where):
            await bot.send_media_group(media=album, **where)


def _chunked(paths: list[Path], size: int) -> list[list[Path]]:
    return [paths[index:index + size] for index in range(0, len(paths), size)]


async def _is_subscribed(bot: Bot, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(
            chat_id=_get_settings().required_channel_username,
            user_id=user_id,
        )
    except TelegramAPIError as exc:
        raise SubscriptionCheckError from exc

    if member.status in SUBSCRIBED_STATUSES:
        return True
    return member.status == "restricted" and bool(getattr(member, "is_member", False))


def _get_settings() -> Settings:
    if SETTINGS is None:
        raise RuntimeError("Настройки бота не инициализированы.")
    return SETTINGS


# ── bot profile ──────────────────────────────────────────────────────────────────────────────
async def setup_bot_profile(bot: Bot) -> None:
    """The command menu next to the input field (the "Menu" button) and, when none is set yet,
    the bot's description and short description. Only the default (all languages) description is
    touched: one set in @BotFather, default or Russian, is kept and still wins for its readers.
    Nothing here may stop the bot: every failure is only logged."""
    commands = [BotCommand(command=name, description=text) for name, text in ui.COMMANDS]
    calls = [
        ("commands", lambda: bot.set_my_commands(commands)),
        ("commands (ru)", lambda: bot.set_my_commands(commands, language_code="ru")),
        ("menu button", lambda: bot.set_chat_menu_button(menu_button=MenuButtonCommands())),
    ]
    for what, call in calls:
        try:
            await call()
        except TelegramAPIError as exc:
            logging.warning("Could not set the bot %s: %s", what, exc)

    try:
        if not (await bot.get_my_description()).description:
            await bot.set_my_description(ui.description(_channel()))
    except TelegramAPIError as exc:
        logging.warning("Could not set the bot description: %s", exc)
    try:
        if not (await bot.get_my_short_description()).short_description:
            await bot.set_my_short_description(ui.SHORT_DESCRIPTION)
    except TelegramAPIError as exc:
        logging.warning("Could not set the bot short description: %s", exc)


async def main() -> None:
    global SETTINGS

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )

    SETTINGS = Settings.from_env()
    bot = Bot(SETTINGS.telegram_bot_token)
    dispatcher = Dispatcher()
    dispatcher.include_router(router)

    try:
        try:
            async with asyncio.timeout(30):
                await setup_bot_profile(bot)
        except TimeoutError:
            logging.warning("Bot profile setup timed out; the bot runs without it")
        await bot.delete_webhook(drop_pending_updates=True)
        await dispatcher.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
