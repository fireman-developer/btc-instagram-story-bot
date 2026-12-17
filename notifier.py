"""Telegram Bot API notifier and automatic ERROR/CRITICAL log forwarder."""

from __future__ import annotations

import html
import io
import logging
import queue
import re
import socket
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"
MAX_MESSAGE_LENGTH = 3900
MAX_CAPTION_LENGTH = 950

_URL_CREDENTIALS_RE = re.compile(r"(://[^:\s/@]+:)([^@\s/]+)(@)")
_TG_BOT_TOKEN_RE = re.compile(r"\b(\d{6,12}:[A-Za-z0-9_-]{20,})\b")
_SESSION_ID_RE = re.compile(
    r"(sessionid[\"' ]*[:=][\"' ]*)([0-9A-Za-z%:_.-]{8,})", re.IGNORECASE
)


def _resolve_timezone(timezone_name: str) -> Any:
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        if timezone_name == "Asia/Tehran":
            return timezone(timedelta(hours=3, minutes=30))
        return UTC


def redact_sensitive_text(text: str) -> str:
    """Mask passwords, Telegram tokens, and session IDs before sending logs externally."""
    if not text:
        return ""
    masked = _URL_CREDENTIALS_RE.sub(r"\1****\3", text)
    masked = _TG_BOT_TOKEN_RE.sub(r"<REDACTED_BOT_TOKEN>", masked)
    masked = _SESSION_ID_RE.sub(r"\1<REDACTED_SESSION>", masked)
    return masked


def truncate_text(text: str, max_chars: int, from_end: bool = False) -> str:
    """Trim text cleanly within max_chars with an explicit truncation marker."""
    if len(text) <= max_chars:
        return text
    if max_chars <= 32:
        return text[-max_chars:] if from_end else text[:max_chars]
    marker = "... [truncated] ..."
    budget = max_chars - len(marker) - 1
    if from_end:
        return f"{marker}\n{text[-budget:]}"
    return f"{text[:budget]}\n{marker}"


def read_log_tail(log_file: Path | None, lines: int = 20, max_chars: int = 1800) -> list[str]:
    """Read the last N non-empty lines from bot.log safely."""
    if log_file is None or not log_file.is_file():
        return []
    try:
        raw_lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    tail = [redact_sensitive_text(line) for line in raw_lines[-lines:] if line.strip()]
    joined = "\n".join(tail)
    if len(joined) > max_chars:
        trimmed = truncate_text(joined, max_chars, from_end=True)
        return trimmed.splitlines()
    return tail


def _strip_html_tags(text: str) -> str:
    plain = re.sub(r"</?(?:b|i|u|s|code|pre|a)(?:\s+[^>]*)?>", "", text)
    return html.unescape(plain)


class TelegramNotifier:
    """Sends rich structured alerts, tracebacks, and log bundles to an admin Telegram chat."""

    def __init__(
        self,
        bot_token: str | None,
        admin_chat_id: str | None,
        timeout_seconds: int = 10,
        account_label: str | None = None,
        log_file_path: str | Path | None = None,
        timezone_name: str = "Asia/Tehran",
        recent_log_provider: Callable[[int], list[str]] | None = None,
    ) -> None:
        self.bot_token = (bot_token or "").strip()
        self.admin_chat_id = (admin_chat_id or "").strip()
        self.timeout_seconds = timeout_seconds
        self.account_label = (account_label or "").strip() or None
        self.log_file_path = Path(log_file_path) if log_file_path else None
        self.timezone_name = timezone_name
        self.tz = _resolve_timezone(timezone_name)
        self.host_name = socket.gethostname()
        self._recent_log_provider = recent_log_provider
        self.enabled = bool(self.bot_token and self.admin_chat_id)
        if not self.enabled:
            logger.warning(
                "TelegramNotifier is disabled (TELEGRAM_BOT_TOKEN or TELEGRAM_ADMIN_CHAT_ID missing).",
                extra={"skip_telegram": True},
            )

    def _now_str(self) -> str:
        return datetime.now(self.tz).strftime("%Y-%m-%d %H:%M:%S %z")

    def _identity_line(self) -> str:
        account = f"@{self.account_label.lstrip('@')}" if self.account_label else "N/A"
        return f"{self.host_name} | {account}"

    def _collect_recent_logs(self, lines: int = 12) -> list[str]:
        if self._recent_log_provider is not None:
            buf = self._recent_log_provider(lines)
            if buf:
                return [redact_sensitive_text(item) for item in buf[-lines:]]
        return read_log_tail(self.log_file_path, lines=lines)

    def _post_with_retry(self, method: str, **request_kwargs: Any) -> requests.Response | None:
        url = f"{TELEGRAM_API_BASE}/bot{self.bot_token}/{method}"
        for attempt in range(2):
            try:
                response = requests.post(url, timeout=self.timeout_seconds, **request_kwargs)
            except requests.RequestException as exc:
                logger.error(
                    "Failed to call Telegram %s: %s",
                    method,
                    redact_sensitive_text(str(exc)),
                    extra={"skip_telegram": True},
                )
                return None

            if response.status_code == 429 and attempt == 0:
                try:
                    retry_after = float(
                        response.json().get("parameters", {}).get("retry_after", 2)
                    )
                except Exception:  # noqa: BLE001
                    retry_after = 2.0
                if 0 < retry_after <= 5.0:
                    time.sleep(retry_after)
                    continue
            return response
        return None

    def send_message(
        self,
        text: str,
        disable_notification: bool = False,
        parse_mode: str | None = "HTML",
    ) -> bool:
        """Send an HTML (or plain fallback) message to the configured admin Telegram chat."""
        if not self.enabled:
            logger.debug(
                "Skipping Telegram notification (notifier disabled).",
                extra={"skip_telegram": True},
            )
            return False

        payload_text = redact_sensitive_text(text)
        active_mode = parse_mode
        if len(payload_text) > MAX_MESSAGE_LENGTH:
            if active_mode == "HTML":
                # Strip tags before truncating so we never leave an unclosed <pre> or <code> tag
                payload_text = _strip_html_tags(payload_text)
                active_mode = None
            payload_text = truncate_text(payload_text, MAX_MESSAGE_LENGTH)

        payload: dict[str, Any] = {
            "chat_id": self.admin_chat_id,
            "text": payload_text,
            "disable_notification": disable_notification,
        }
        if active_mode:
            payload["parse_mode"] = active_mode

        response = self._post_with_retry("sendMessage", json=payload)
        if response is None:
            return False

        if (
            not response.ok
            and response.status_code == 400
            and active_mode is not None
            and "parse entities" in response.text.lower()
        ):
            # Fallback to plain text if dynamic log content confused Telegram's HTML parser
            fallback_payload = {
                "chat_id": self.admin_chat_id,
                "text": truncate_text(_strip_html_tags(payload_text), MAX_MESSAGE_LENGTH),
                "disable_notification": disable_notification,
            }
            response = self._post_with_retry("sendMessage", json=fallback_payload)
            if response is None:
                return False

        if not response.ok:
            logger.error(
                "Telegram API returned HTTP %s: %s",
                response.status_code,
                response.text[:300],
                extra={"skip_telegram": True},
            )
            return False

        try:
            data = response.json()
        except ValueError as exc:
            logger.error(
                "Invalid JSON response from Telegram sendMessage: %s",
                exc,
                extra={"skip_telegram": True},
            )
            return False

        if not data.get("ok"):
            logger.error(
                "Telegram API reported failure: %s",
                data,
                extra={"skip_telegram": True},
            )
            return False
        return True

    def send_document(
        self,
        content: str | bytes | Path,
        filename: str = "diagnostic.log",
        caption: str | None = None,
        disable_notification: bool = False,
    ) -> bool:
        """Upload a UTF-8 log or traceback file cleanly via Telegram sendDocument."""
        if not self.enabled:
            logger.debug(
                "Skipping Telegram document upload (notifier disabled).",
                extra={"skip_telegram": True},
            )
            return False

        if isinstance(content, Path):
            raw_bytes = content.read_bytes()
        elif isinstance(content, str):
            raw_bytes = redact_sensitive_text(content).encode("utf-8", errors="replace")
        else:
            raw_bytes = content

        form_data: dict[str, Any] = {
            "chat_id": self.admin_chat_id,
            "disable_notification": str(disable_notification).lower(),
        }
        if caption:
            form_data["caption"] = truncate_text(redact_sensitive_text(caption), MAX_CAPTION_LENGTH)

        files = {"document": (filename, io.BytesIO(raw_bytes), "text/plain; charset=utf-8")}
        response = self._post_with_retry("sendDocument", data=form_data, files=files)
        if response is None:
            return False
        if not response.ok:
            logger.error(
                "Telegram sendDocument HTTP %s: %s",
                response.status_code,
                response.text[:300],
                extra={"skip_telegram": True},
            )
            return False
        try:
            data = response.json()
        except ValueError:
            return False
        return bool(data.get("ok"))

    def notify_story_success(
        self,
        price: str,
        media_id: str,
        slot_info: str,
        scheduled_at: str,
    ) -> bool:
        """Notify admin that an Instagram Story was published successfully."""
        msg = (
            "<b>[OK] BTC Instagram Story Published</b>\n"
            f"<b>Account:</b> <code>{html.escape(self._identity_line())}</code>\n"
            f"<b>Time (Tehran):</b> <code>{html.escape(self._now_str())}</code>\n"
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
        traceback_text: str | None = None,
        recent_logs: list[str] | str | None = None,
        response_details: str | None = None,
    ) -> bool:
        """Send a high-priority critical alert when Instagram triggers a safety circuit breaker."""
        ctx: dict[str, Any] = {
            "Exception": exception_name,
            "Slot": slot_info,
            "Action": "Run --login-only or re-auth via Desktop GUI",
        }
        full_details = details
        if response_details:
            full_details = f"{details}\nAPI Response: {response_details}"

        return self.notify_error(
            title="Instagram Circuit Breaker Triggered",
            details=full_details,
            level="CRITICAL",
            traceback_text=traceback_text,
            logger_name="instagram_client",
            context=ctx,
            recent_logs=recent_logs,
            attach_log_file=True,
        )

    def notify_slot_skipped(
        self,
        slot_info: str,
        scheduled_at: str,
        reason: str,
    ) -> bool:
        """Notify admin when a missed slot exceeded the catch-up window and was skipped."""
        msg = (
            "<b>[SKIPPED] Missed Instagram Story Slot</b>\n"
            f"<b>Account:</b> <code>{html.escape(self._identity_line())}</code>\n"
            f"<b>Time (Tehran):</b> <code>{html.escape(self._now_str())}</code>\n"
            f"<b>Slot:</b> <code>{html.escape(slot_info)}</code>\n"
            f"<b>Scheduled:</b> <code>{html.escape(scheduled_at)}</code>\n"
            f"<b>Reason:</b> {html.escape(reason)}"
        )
        return self.send_message(msg, disable_notification=False)

    def notify_error(
        self,
        title: str,
        details: str,
        level: str = "ERROR",
        traceback_text: str | None = None,
        logger_name: str | None = None,
        context: dict[str, Any] | None = None,
        recent_logs: list[str] | str | None = None,
        attach_log_file: bool = True,
        suppressed_count: int = 0,
    ) -> bool:
        """Send a structured high-priority error report with traceback and recent log tail."""
        clean_level = level.upper()
        redacted_details = redact_sensitive_text(details).strip() or "(no details)"
        clean_tb = (
            redact_sensitive_text(traceback_text).strip()
            if traceback_text and "NoneType: None" not in traceback_text
            else ""
        )

        if recent_logs is None:
            log_lines = self._collect_recent_logs(lines=10)
        elif isinstance(recent_logs, str):
            log_lines = [redact_sensitive_text(line) for line in recent_logs.splitlines() if line.strip()]
        else:
            log_lines = [redact_sensitive_text(line) for line in recent_logs if str(line).strip()]
        recent_block = "\n".join(log_lines[-10:])

        lines: list[str] = [
            f"<b>[{html.escape(clean_level)}] {html.escape(title)}</b>",
            f"<b>Time (Tehran):</b> <code>{html.escape(self._now_str())}</code>",
            f"<b>Host / Account:</b> <code>{html.escape(self._identity_line())}</code>",
        ]
        if logger_name:
            lines.append(f"<b>Logger:</b> <code>{html.escape(logger_name)}</code>")
        if context:
            for key, val in context.items():
                if val is not None and str(val).strip():
                    lines.append(f"<b>{html.escape(str(key))}:</b> <code>{html.escape(str(val))}</code>")
        if suppressed_count > 0:
            lines.append(
                f"<b>Repeated Suppressed:</b> <code>{suppressed_count} similar alert(s) throttled</code>"
            )

        summary_snippet = truncate_text(redacted_details, 900)
        lines.append(f"\n<b>Error:</b>\n<pre>{html.escape(summary_snippet)}</pre>")

        if clean_tb:
            tb_snippet = truncate_text(clean_tb, 1100, from_end=True)
            lines.append(f"\n<b>Traceback (tail):</b>\n<pre>{html.escape(tb_snippet)}</pre>")

        if recent_block:
            logs_snippet = truncate_text(recent_block, 950, from_end=True)
            lines.append(f"\n<b>Recent Logs:</b>\n<pre>{html.escape(logs_snippet)}</pre>")

        message = "\n".join(lines)
        # Enforce strict safe HTML budget by trimming optional blocks if html.escape expanded size
        if len(message) > MAX_MESSAGE_LENGTH and recent_block:
            lines.pop()
            message = "\n".join(lines)
        if len(message) > MAX_MESSAGE_LENGTH and clean_tb:
            # Shrink traceback inside message safely
            idx = next((i for i, row in enumerate(lines) if "Traceback (tail)" in row), None)
            if idx is not None:
                lines[idx] = f"\n<b>Traceback (tail):</b>\n<pre>{html.escape(truncate_text(clean_tb, 450, from_end=True))}</pre>"
                message = "\n".join(lines)

        sent = self.send_message(message, disable_notification=False)

        # Attach full untruncated diagnostic bundle when full traceback or full logs didn't fit inline
        needs_attachment = attach_log_file and (
            len(clean_tb) > 900 or len(redacted_details) > 850 or clean_level == "CRITICAL"
        )
        if sent and needs_attachment:
            ts_tag = datetime.now(self.tz).strftime("%Y%m%d_%H%M%S")
            full_tail = read_log_tail(self.log_file_path, lines=60, max_chars=25000)
            if not full_tail:
                full_tail = log_lines
            report_parts = [
                f"=== BTC IG STORY BOT DIAGNOSTIC REPORT ({clean_level}) ===",
                f"Title: {title}",
                f"Time (Tehran): {self._now_str()}",
                f"Host / Account: {self._identity_line()}",
                f"Logger: {logger_name or 'N/A'}",
            ]
            if context:
                for key, val in context.items():
                    report_parts.append(f"{key}: {val}")
            report_parts.extend(
                [
                    "",
                    "--- FULL ERROR DETAILS ---",
                    redacted_details,
                    "",
                    "--- FULL TRACEBACK ---",
                    clean_tb or "(none)",
                    "",
                    "--- RECENT LOGS (BOT.LOG) ---",
                    "\n".join(full_tail) if full_tail else "(none)",
                ]
            )
            self.send_document(
                content="\n".join(report_parts),
                filename=f"error_report_{ts_tag}.log",
                caption=f"[{clean_level}] {title} — Full traceback & log tail",
                disable_notification=True,
            )

        return sent

    def send_log_report(
        self,
        title: str = "Bot Diagnostic Log Export",
        reason: str | None = None,
        log_lines: list[str] | None = None,
        lines_count: int = 80,
    ) -> bool:
        """Send recent operational logs to Telegram as an attached .log document."""
        if not self.enabled:
            return False

        tail = (
            [redact_sensitive_text(line) for line in log_lines[-lines_count:]]
            if log_lines
            else read_log_tail(self.log_file_path, lines=lines_count, max_chars=60000)
        )
        ts_tag = datetime.now(self.tz).strftime("%Y%m%d_%H%M%S")
        header = [
            f"=== {title} ===",
            f"Time (Tehran): {self._now_str()}",
            f"Host / Account: {self._identity_line()}",
        ]
        if reason:
            header.append(f"Reason: {reason}")
        header.append("")

        body = "\n".join(header + (tail or ["(no log lines available)"]))
        return self.send_document(
            content=body,
            filename=f"bot_logs_{ts_tag}.log",
            caption=f"{title} ({len(tail)} lines) — {self._identity_line()}",
            disable_notification=False,
        )


class TelegramLogHandler(logging.Handler):
    """Non-blocking logging handler forwarding ERROR/CRITICAL logs with context & dedup cooldown."""

    _IGNORED_PREFIXES = ("notifier", "urllib3", "requests", "PIL")

    def __init__(
        self,
        notifier: TelegramNotifier,
        trigger_level: int = logging.ERROR,
        cooldown_seconds: float = 60.0,
        context_lines: int = 12,
        ring_size: int = 60,
        attach_full_traceback_file: bool = True,
        enabled: bool = True,
    ) -> None:
        super().__init__(level=logging.INFO)
        self.notifier = notifier
        self.trigger_level = trigger_level
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.context_lines = max(0, int(context_lines))
        self.attach_full_traceback_file = attach_full_traceback_file
        self.alerts_enabled = enabled

        self._lock = threading.Lock()
        self._ring_buffer: deque[str] = deque(maxlen=max(20, ring_size))
        self._last_sent: dict[tuple[str, int, str], float] = {}
        self._suppressed: dict[tuple[str, int, str], int] = {}
        self._local = threading.local()
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=100)
        self._closed = False

        self.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        self._worker = threading.Thread(
            target=self._dispatch_loop,
            name="telegram-log-dispatcher",
            daemon=True,
        )
        self._worker.start()

    def update_notifier(self, notifier: TelegramNotifier) -> None:
        with self._lock:
            self.notifier = notifier
            notifier._recent_log_provider = self.get_recent_logs

    def update_settings(
        self,
        enabled: bool | None = None,
        min_log_level: str | int | None = None,
        cooldown_seconds: float | None = None,
        context_lines: int | None = None,
        attach_full_traceback_file: bool | None = None,
    ) -> None:
        with self._lock:
            if enabled is not None:
                self.alerts_enabled = bool(enabled)
            if min_log_level is not None:
                if isinstance(min_log_level, int):
                    self.trigger_level = min_log_level
                else:
                    self.trigger_level = getattr(
                        logging, str(min_log_level).upper(), logging.ERROR
                    )
            if cooldown_seconds is not None:
                self.cooldown_seconds = max(0.0, float(cooldown_seconds))
            if context_lines is not None:
                self.context_lines = max(0, int(context_lines))
            if attach_full_traceback_file is not None:
                self.attach_full_traceback_file = bool(attach_full_traceback_file)

    def get_recent_logs(self, limit: int = 12) -> list[str]:
        with self._lock:
            if limit <= 0:
                return []
            return list(self._ring_buffer)[-limit:]

    def emit(self, record: logging.LogRecord) -> None:
        if self._closed or getattr(self._local, "in_emit", False):
            return
        if getattr(record, "skip_telegram", False):
            return
        if any(record.name == p or record.name.startswith(f"{p}.") for p in self._IGNORED_PREFIXES):
            return

        self._local.in_emit = True
        try:
            ts = datetime.fromtimestamp(record.created).strftime("%H:%M:%S")
            raw_msg = record.getMessage()
            redacted_msg = redact_sensitive_text(raw_msg)
            summary_line = redacted_msg.splitlines()[0] if redacted_msg else ""
            breadcrumb = f"{ts} | {record.levelname:<8} | {record.name} | {summary_line}"

            with self._lock:
                recent_snapshot = list(self._ring_buffer)[-self.context_lines :] if self.context_lines else []
                self._ring_buffer.append(breadcrumb)

                alerts_active = self.alerts_enabled and self.notifier.enabled
                should_send = (
                    alerts_active
                    and record.levelno >= self.trigger_level
                    and not getattr(record, "telegram_handled", False)
                )
                if not should_send:
                    return

                sig = (record.name, record.levelno, summary_line[:120])
                now_mono = time.monotonic()
                last = self._last_sent.get(sig)
                if last is not None and (now_mono - last) < self.cooldown_seconds:
                    self._suppressed[sig] = self._suppressed.get(sig, 0) + 1
                    return
                suppressed_count = self._suppressed.pop(sig, 0)
                self._last_sent[sig] = now_mono

            tb_text = ""
            if record.exc_info and record.exc_info[0] is not None:
                tb_text = "".join(traceback.format_exception(*record.exc_info))
            elif record.stack_info:
                tb_text = str(record.stack_info)

            job = {
                "title": f"Runtime {record.levelname} ({record.name})",
                "details": redacted_msg,
                "level": record.levelname,
                "traceback_text": tb_text or None,
                "logger_name": record.name,
                "context": {
                    "Function": f"{record.funcName}:{record.lineno}" if record.funcName else None,
                },
                "recent_logs": recent_snapshot,
                "attach_log_file": self.attach_full_traceback_file,
                "suppressed_count": suppressed_count,
            }
            try:
                self._queue.put_nowait(job)
            except queue.Full:
                # Drop oldest or skip cleanly so logging never blocks the caller
                pass
        except Exception:  # noqa: BLE001
            self.handleError(record)
        finally:
            self._local.in_emit = False

    def _dispatch_loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                with self._lock:
                    notifier = self.notifier
                if notifier.enabled:
                    notifier.notify_error(**item)
            except Exception as exc:  # noqa: BLE001 - never crash background dispatcher thread
                logger.debug(
                    "TelegramLogHandler dispatch failed: %s",
                    exc,
                    extra={"skip_telegram": True},
                )
            finally:
                self._queue.task_done()

    def flush(self, timeout: float = 5.0) -> None:
        """Wait briefly for any queued Telegram error alerts to finish sending."""
        if self._closed or not self._worker.is_alive():
            return
        deadline = time.monotonic() + max(0.0, timeout)
        while self._queue.unfinished_tasks > 0 and time.monotonic() < deadline:
            time.sleep(0.05)

    def close(self) -> None:
        if self._closed:
            return
        self.flush(timeout=2.0)
        self._closed = True
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._worker.is_alive():
            self._worker.join(timeout=1.5)
        super().close()
