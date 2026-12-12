"""Notifications Telegram (facultatives)."""
from __future__ import annotations

import logging

import httpx

from .config import env

log = logging.getLogger(__name__)


def telegram(message: str) -> bool:
    token, chat = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID")
    if not (token and chat):
        return False
    try:
        r = httpx.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat, "text": message, "parse_mode": "HTML", "disable_web_page_preview": "true"},
            timeout=15,
        )
        return r.status_code == 200
    except httpx.HTTPError as e:
        log.warning("Telegram : %s", e)
        return False
