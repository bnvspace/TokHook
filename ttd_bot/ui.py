"""What the bot shows: texts, screens and buttons. Pure functions, no network.

The look follows the ZEN bots (@zen_points_bot, the FB groups bot):
- coloured buttons (Bot API 9.4 ``style``) and a custom emoji on a button (``icon_custom_emoji_id``);
- a pressed choice turns into a disabled mark (Bot API 10.3 ``disabled``) instead of a live button;
- the help screen is a rich message (Bot API 10.1+: headings, lists, a collapsible block), and the
  same words in ordinary HTML when Telegram refuses it;
- the welcome screen stays an ordinary HTML message: it carries the subscription check and must
  open in every Telegram app, old ones included.
"""

from __future__ import annotations

import re
from html import escape

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

# Custom emoji: id and the ordinary emoji shown when Telegram refuses custom ones.
CUSTOM_EMOJI = {
    "rocket": ("5188481279963715781", "🚀"),
    "whale": ("5400362079783770689", "🐳"),
    "loading": ("5213452215527677338", "⏳"),
    "wave": ("5368488749523029379", "👋"),
    "arrow": ("5933496039523752723", "➡️"),
    "tiktok": ("5855155960598762938", "📹"),
}
_FALLBACK_BY_ID = dict(CUSTOM_EMOJI.values())


def _emoji(name: str) -> str:
    emoji_id, fallback = CUSTOM_EMOJI[name]
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'


ROCKET_EMOJI = _emoji("rocket")
WHALE_EMOJI = _emoji("whale")
LOADING_EMOJI = _emoji("loading")
WAVE_EMOJI = _emoji("wave")
ARROW_EMOJI = _emoji("arrow")
TIKTOK_EMOJI = _emoji("tiktok")

SUBSCRIPTION_CONFIRMED_TEXT = f"Всё проверено, вы молодец! Можете пользоваться ботом {ROCKET_EMOJI}"
SUBSCRIPTION_CHECKING_TEXT = "⏳ Проверяю подписку…"
LINK_WAITS_TEXT = (
    "Предыдущая ссылка ещё скачивается. Когда она придёт, нажми «🔁 Попробовать ещё раз», "
    "и я скачаю эту."
)

# ── callback data ────────────────────────────────────────────────────────────────────────────
# "sub:<where>:<state>": where - "w" the welcome screen, "p" the prompt under a link;
# state - what the button showed: "n" not checked yet, "0" not found, "1" confirmed.
SUBSCRIPTION_CALLBACK = "check_subscription"  # the button of messages sent before this version
SUBSCRIPTION_PREFIX = "sub:"
NAV_HELP = "nav:help"
NAV_HOME = "nav:home"
RETRY = "retry"

_SUB_RE = re.compile(r"sub:([wp]):([n01])")
_STATE_CODE = {None: "n", False: "0", True: "1"}
_CODE_STATE = {code: state for state, code in _STATE_CODE.items()}


def subscription_callback(origin: str, state: bool | None) -> str:
    return f"{SUBSCRIPTION_PREFIX}{origin}:{_STATE_CODE[state]}"


def parse_subscription_callback(data: str | None) -> tuple[str, bool | None] | None:
    match = _SUB_RE.fullmatch(data or "")
    if not match:
        return None
    return match.group(1), _CODE_STATE[match.group(2)]


# ── emoji helpers ────────────────────────────────────────────────────────────────────────────
_TG_EMOJI_RE = re.compile(r'<tg-emoji emoji-id="\d+">(.*?)</tg-emoji>', re.S)
_TIKTOK_WORD_RE = re.compile(r"<[^>]+>|\bTikTok\b(?:-пост\b)?")


def with_tiktok_emoji(text: str) -> str:
    """A TikTok logo after the word TikTok; tags (and links inside them) stay as they are."""
    return _TIKTOK_WORD_RE.sub(
        lambda match: {
            "TikTok": f"TikTok {TIKTOK_EMOJI}",
            "TikTok-пост": f"пост TikTok {TIKTOK_EMOJI}",
        }.get(match[0], match[0]),
        text,
    )


def plain_emoji(text: str) -> str:
    """The same text with ordinary emoji instead of custom ones."""
    return _TG_EMOJI_RE.sub(lambda match: match.group(1), text)


def without_icons(markup: InlineKeyboardMarkup | None) -> InlineKeyboardMarkup | None:
    """Buttons without custom emoji icons: the ordinary emoji goes in front of the text instead.

    Returns the same object when there was nothing to change.
    """
    if markup is None:
        return None
    changed = False
    rows = []
    for row in markup.inline_keyboard:
        new_row = []
        for button in row:
            if button.icon_custom_emoji_id:
                fallback = _FALLBACK_BY_ID.get(button.icon_custom_emoji_id, "")
                button = button.model_copy(
                    update={
                        "icon_custom_emoji_id": None,
                        "text": f"{fallback} {button.text}".strip(),
                    }
                )
                changed = True
            new_row.append(button)
        rows.append(new_row)
    return InlineKeyboardMarkup(inline_keyboard=rows) if changed else markup


# ── welcome screen ───────────────────────────────────────────────────────────────────────────
def start_text(channel_url: str, status: str | None = None) -> str:
    welcome = (
        f"<b>Привет!</b> {WAVE_EMOJI}\n"
        "Я помогу скачать медиа из TikTok.\n"
        "Просто отправь мне ссылку на публикацию!\n"
        "Я умею:\n"
        "• скачивать видео из TikTok\n"
        "• извлекать изображения из фотопостов;\n"
        "• обрабатывать короткие ссылки.\n"
        f"Пришли ссылку, и я начну загрузку {ROCKET_EMOJI}\n\n"
    )
    return welcome + (status or (
        f"Но сначала подпишись на {ARROW_EMOJI} <a href=\"{escape(channel_url)}\">канал</a> "
        f"- без этого работать ничего не будет {WHALE_EMOJI}"
    ))


def subscription_prompt(channel_url: str) -> str:
    return (
        f"Сначала подпишись на {ARROW_EMOJI} <a href=\"{escape(channel_url)}\">канал</a> "
        "и нажми кнопку проверки подписки. Ссылку я скачаю сразу после этого."
    )


def subscription_keyboard(
    state: bool | None,
    *,
    origin: str,
    channel_url: str,
) -> InlineKeyboardMarkup:
    """Subscription buttons. Confirmed - a green mark that does nothing; otherwise a blue button
    to the channel and a check button (green before the first check, red after a failed one).
    The welcome screen also gets the way to the help screen."""
    rows: list[list[InlineKeyboardButton]] = []
    if state is True:
        rows.append([
            InlineKeyboardButton(text="✅ Подписка подтверждена", style="success", disabled={}),
        ])
    else:
        rows.append([
            InlineKeyboardButton(
                text="Подписаться на канал",
                url=channel_url,
                style="primary",
                icon_custom_emoji_id=CUSTOM_EMOJI["arrow"][0],
            ),
        ])
        if state is False:
            check = InlineKeyboardButton(
                text="❌ Подписка не найдена",
                callback_data=subscription_callback(origin, False),
                style="danger",
            )
        else:
            check = InlineKeyboardButton(
                text="🔍 Проверить подписку",
                callback_data=subscription_callback(origin, None),
                style="success",
            )
        rows.append([check])
    if origin == "w":
        rows.append([help_button()])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def subscription_button_state(markup: InlineKeyboardMarkup | None) -> bool | None:
    """State of the check button in a message sent before this version (its text says it)."""
    if not markup or not markup.inline_keyboard or not markup.inline_keyboard[0]:
        return None
    button_text = markup.inline_keyboard[0][0].text or ""
    if button_text.startswith("✅"):
        return True
    if button_text.startswith("❌"):
        return False
    return None


# ── help screen ──────────────────────────────────────────────────────────────────────────────
def help_button() -> InlineKeyboardButton:
    return InlineKeyboardButton(text="❓ Как скачать", callback_data=NAV_HELP)


def help_button_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[help_button()]])


def help_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="‹ Назад", callback_data=NAV_HOME)],
    ])


def help_rich_html(channel: str) -> str:
    """The help screen as a rich message (Bot API 10.1+)."""
    return (
        f"<h2>❓ Как скачать из TikTok {TIKTOK_EMOJI}</h2>"
        "<ol>"
        "<li>Открой пост в TikTok и нажми «Поделиться».</li>"
        "<li>Выбери «Копировать ссылку».</li>"
        "<li>Пришли ссылку сюда. Видео придёт роликом, фотопост - альбомом.</li>"
        "</ol>"
        "<h3>Какие ссылки подходят</h3>"
        "<ul>"
        "<li>видео: <code>tiktok.com/@автор/video/…</code></li>"
        "<li>фотопост: <code>tiktok.com/@автор/photo/…</code></li>"
        "<li>короткие: <code>vt.tiktok.com/…</code> и <code>vm.tiktok.com/…</code></li>"
        "</ul>"
        "<details><summary>Если не скачивается</summary>"
        "<p>Проверь, что пост открыт для всех: закрытые аккаунты и удалённые посты бот не видит.</p>"
        "<p>TikTok иногда отвечает медленно. Нажми «🔁 Попробовать ещё раз» под ошибкой "
        "или пришли ссылку заново.</p>"
        "<p>Одна ссылка за раз: следующую пришли, когда придёт видео.</p>"
        "</details>"
        f"<footer>Нужна только подписка на {escape(channel)}</footer>"
    )


def help_plain_html(channel: str) -> str:
    """The same help in ordinary Telegram HTML, for when the rich message is refused."""
    return (
        "<b>❓ Как скачать</b>\n"
        "1. Открой пост в TikTok и нажми «Поделиться».\n"
        "2. Выбери «Копировать ссылку».\n"
        "3. Пришли ссылку сюда. Видео придёт роликом, фотопост - альбомом.\n\n"
        "<b>Какие ссылки подходят</b>\n"
        "• видео: <code>tiktok.com/@автор/video/…</code>\n"
        "• фотопост: <code>tiktok.com/@автор/photo/…</code>\n"
        "• короткие: <code>vt.tiktok.com/…</code> и <code>vm.tiktok.com/…</code>\n\n"
        "<blockquote expandable><b>Если не скачивается</b>\n"
        "Проверь, что пост открыт для всех: закрытые аккаунты и удалённые посты бот не видит.\n"
        "TikTok иногда отвечает медленно. Нажми «🔁 Попробовать ещё раз» под ошибкой "
        "или пришли ссылку заново.\n"
        "Одна ссылка за раз: следующую пришли, когда придёт видео.</blockquote>\n\n"
        f"<i>Нужна только подписка на {escape(channel)}</i>"
    )


# ── download ─────────────────────────────────────────────────────────────────────────────────
def retry_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔁 Попробовать ещё раз", callback_data=RETRY, style="primary")],
    ])


# Reactions on the person's own link: the bot is looking, it worked, it did not.
REACTION_WORKING = "👀"
REACTION_DONE = "🔥"
REACTION_FAILED = "😢"

# ── bot profile ──────────────────────────────────────────────────────────────────────────────
COMMANDS = (
    ("start", "Главная и проверка подписки"),
    ("help", "Как скачать видео и фото из TikTok"),
)
SHORT_DESCRIPTION = "Скачиваю видео и фото из TikTok по ссылке."


def description(channel: str) -> str:
    return (
        "Пришли ссылку на пост TikTok, и я верну видео или фото из него.\n\n"
        "• обычные и короткие ссылки (vt.tiktok.com, vm.tiktok.com)\n"
        "• фотопосты целиком, альбомом\n"
        f"• нужна только подписка на канал {channel}"
    )
