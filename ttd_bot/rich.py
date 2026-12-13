"""Bot API 10.1+ methods for rich messages (headings, lists, collapsible blocks).

aiogram 3.27 knows Bot API 9.6, so these two calls are declared here by hand. The shape is the
one the ZEN bots already send in production: ``rich_message = {"html": ...}``.
"""

from __future__ import annotations

from typing import Any, Union

from aiogram.methods.base import TelegramMethod
from aiogram.types import InlineKeyboardMarkup, Message, ReplyParameters


class SendRichMessage(TelegramMethod[Message]):
    __returning__ = Message
    __api_method__ = "sendRichMessage"

    chat_id: int | str
    rich_message: dict[str, Any]
    message_thread_id: int | None = None
    reply_markup: InlineKeyboardMarkup | None = None
    reply_parameters: ReplyParameters | None = None
    disable_notification: bool | None = None


class EditRichMessage(TelegramMethod[Union[Message, bool]]):
    __returning__ = Union[Message, bool]
    __api_method__ = "editMessageText"

    chat_id: int | str
    message_id: int
    rich_message: dict[str, Any]
    reply_markup: InlineKeyboardMarkup | None = None
