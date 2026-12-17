"""Lightweight Telegram Bot API client for admin alerts and confirmations."""

from __future__ import annotations

import html
import logging

import requests

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"
MAX_MESSAGE_LENGTH = 4000


class TelegramNotifier:
    """Sends operational alerts and post confirmations to an admin Telegram chat."""

    def __init__(
        self,
        bot_token: str | None,
        admin_chat_id: str | None,
        timeout_seconds: int = 10,
    ) -> None:
        self.bot_token = (bot_token or "").strip()
        self.admin_chat_id = (admin_chat_id or "").strip()
        self.timeout_seconds = timeout_seconds
        self.enabled = bool(self.bot_token and self.admin_chat_id)
        if not self.enabled:
            logger.warning(
                "TelegramNotifier is disabled (TELEGRAM_BOT_TOKEN or TELEGRAM_ADMIN_CHAT_ID missing)."
            )

    def send_message(self, text: str, disable_notification: bool = False) -> bool:
        """Send an HTML-formatted message to the configured admin chat."""
        if not self.enabled:
            logger.debug("Skipping Telegram notification (notifier disabled).")
            return False

        payload_text = text[:MAX_MESSAGE_LENGTH]
        url = f"{TELEGRAM_API_BASE}/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": self.admin_chat_id,
            "text": payload_text,
            "parse_mode": "HTML",
            "disable_notification": disable_notification,
        }
        try:
            response = requests.post(url, json=payload, timeout=self.timeout_seconds)
            if not response.ok:
                logger.error(
                    "Telegram API returned HTTP %s: %s",
                    response.status_code,
                    response.text[:300],
                )
                return False
            data = response.json()
            if not data.get("ok"):
                logger.error("Telegram API reported failure: %s", data)
                return False
            return True
        except requests.RequestException as exc:
            logger.error("Failed to send Telegram message: %s", exc)
            return False

    def notify_story_success(
        self,
        price: str,
        media_id: str,
        slot_info: str,
        scheduled_at: str,
    ) -> bool:
        """Notify admin that an Instagram Story was published successfully."""
        msg = (
            "<b>BTC Instagram Story Published</b>\n"
            f"<b>Price:</b> <code>{html.escape(price)}</code>\n"
            f"<b>Slot:</b> <code>{html.escape(slot_info)}</code>\n"
            f"<b>Scheduled:</b> <code>{html.escape(scheduled_at)}</code>\n"
            f"<b>Media ID:</b> <code>{html.escape(str(media_id))}</code>"
        )
        return self.send_message(msg, disable_notification=True)

    def notify_circuit_breaker(
        self,
        exception_name: str,
        details: str,
        slot_info: str,
    ) -> bool:
        """Send a high-priority alert when Instagram triggers a safety circuit breaker."""
        msg = (
            "<b>URGENT: Instagram Circuit Breaker Triggered</b>\n"
            f"<b>Exception:</b> <code>{html.escape(exception_name)}</code>\n"
            f"<b>Slot:</b> <code>{html.escape(slot_info)}</code>\n"
            f"<b>Details:</b> <pre>{html.escape(details[:1500])}</pre>\n"
            "Story publishing has been halted for this slot. Manual intervention required."
        )
        return self.send_message(msg, disable_notification=False)

    def notify_slot_skipped(
        self,
        slot_info: str,
        scheduled_at: str,
        reason: str,
    ) -> bool:
        """Notify admin when a missed slot exceeded the catch-up window and was skipped."""
        msg = (
            "<b>Missed Instagram Story Skipped</b>\n"
            f"<b>Slot:</b> <code>{html.escape(slot_info)}</code>\n"
            f"<b>Scheduled:</b> <code>{html.escape(scheduled_at)}</code>\n"
            f"<b>Reason:</b> {html.escape(reason)}"
        )
        return self.send_message(msg, disable_notification=False)

    def notify_error(self, title: str, details: str) -> bool:
        """Send a generic high-priority error alert."""
        msg = (
            f"<b>{html.escape(title)}</b>\n"
            f"<pre>{html.escape(details[:2500])}</pre>"
        )
        return self.send_message(msg, disable_notification=False)
