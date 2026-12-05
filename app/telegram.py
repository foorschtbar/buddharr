"""Thin Telegram Bot API client (``requests`` only, no extra dependency).

The bot token is part of every request URL, so error text is scrubbed:
``requests`` exceptions quote the URL, and that must never reach the logs
or the logbook.
"""
import logging
import os

import requests

logger = logging.getLogger("app.telegram")

API = "https://api.telegram.org"


class TelegramError(Exception):
    """A failed Bot API call. ``str(exc)`` never contains the token."""

    def __init__(self, message, code=None, retry_after=None):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


def _token() -> str:
    return os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()


def chat_id() -> str:
    return os.environ.get("TELEGRAM_CHAT_ID", "").strip()


def configured() -> bool:
    return bool(_token() and chat_id())


def _redact(text: str) -> str:
    token = _token()
    return text.replace(token, "<token>") if token else text


def _call(method: str, payload: dict, timeout: float = 15):
    try:
        resp = requests.post(
            f"{API}/bot{_token()}/{method}", json=payload, timeout=timeout
        )
    except requests.RequestException as exc:
        # ``from None``: the chained exception would carry the URL again.
        raise TelegramError(_redact(f"{type(exc).__name__}: {exc}")) from None
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if not data.get("ok"):
        params = data.get("parameters") or {}
        raise TelegramError(
            _redact(data.get("description") or f"HTTP {resp.status_code}"),
            code=data.get("error_code") or resp.status_code,
            retry_after=params.get("retry_after"),
        )
    return data.get("result")


def _markup(keyboard):
    """``keyboard`` is a list of rows of ``(label, callback_data)``."""
    return {
        "inline_keyboard": [
            [{"text": label, "callback_data": data} for label, data in row]
            for row in keyboard
        ]
    }


def send_message(chat, text: str, keyboard=None) -> dict:
    payload = {"chat_id": chat, "text": text}
    if keyboard:
        payload["reply_markup"] = _markup(keyboard)
    return _call("sendMessage", payload)


def edit_message(chat, message_id: int, text: str, keyboard=None) -> None:
    """Edit a message. ``keyboard=None`` keeps the buttons, ``[]`` removes them."""
    payload = {"chat_id": chat, "message_id": message_id, "text": text}
    if keyboard is not None:
        payload["reply_markup"] = _markup(keyboard)
    try:
        _call("editMessageText", payload)
    except TelegramError as exc:
        if "message is not modified" in str(exc):
            return
        raise


def answer_callback(callback_id: str, text: str | None = None) -> None:
    payload = {"callback_query_id": callback_id}
    if text:
        payload["text"] = text
    _call("answerCallbackQuery", payload)


def get_updates(offset: int, timeout: int = 50) -> list[dict]:
    return _call(
        "getUpdates",
        {"offset": offset, "timeout": timeout, "allowed_updates": ["callback_query", "message"]},
        timeout=timeout + 15,
    ) or []
