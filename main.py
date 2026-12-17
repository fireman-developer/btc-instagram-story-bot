"""Application entry point, CLI modes, crash recovery, and APScheduler orchestration."""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import signal
import sys
import traceback
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.base import BaseScheduler
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from dotenv import load_dotenv

from database import Database
from image_generator import ImageGenerator
from instagram_client import InstagramBotClient, InstagramCircuitBreakerError
from notifier import TelegramLogHandler, TelegramNotifier
from price_fetcher import VALID_PRICE_MODES, PriceFetcher

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_ENV_PATH = BASE_DIR / ".env"

logger = logging.getLogger("btc_ig_bot")


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """Load and validate config.json dynamically for hot-reloading."""
    if not config_path.is_file():
        raise FileNotFoundError(f"Configuration file not found: {config_path}")
    with config_path.open("r", encoding="utf-8") as fh:
        config: dict[str, Any] = json.load(fh)

    required_sections = ("scheduler", "price", "image", "instagram", "database")
    for section in required_sections:
        if section not in config or not isinstance(config[section], dict):
            raise ValueError(f"Missing or invalid '{section}' section in {config_path}")

    price_mode = str(config.get("price_mode", "usd")).strip().lower()
    if price_mode not in VALID_PRICE_MODES:
        raise ValueError(
            f"Invalid 'price_mode' ({price_mode!r}) in {config_path}; "
            f"expected one of {sorted(VALID_PRICE_MODES)}"
        )
    config["price_mode"] = price_mode

    image_cfg = config["image"]
    required_blocks = []
    if price_mode in ("usd", "both"):
        required_blocks.append("usd_price")
    if price_mode in ("irt", "both"):
        required_blocks.append("irt_price")
    if isinstance(image_cfg.get("datetime_text"), dict) and image_cfg["datetime_text"].get("enabled", True):
        required_blocks.append("datetime_text")

    for block_name in required_blocks:
        if block_name not in image_cfg:
            raise ValueError(f"Missing 'image.{block_name}' section in {config_path}")
        block = image_cfg[block_name]
        if not isinstance(block, dict):
            raise TypeError(f"Invalid 'image.{block_name}' section in {config_path}; expected object")
        for coord_key in ("left_x", "center_y"):
            if coord_key not in block:
                raise ValueError(
                    f"Missing 'image.{block_name}.{coord_key}' in {config_path}"
                )
            val = block[coord_key]
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise TypeError(
                    f"Invalid numeric 'image.{block_name}.{coord_key}' in {config_path}"
                )
    return config


def resolve_project_path(raw_path: str | Path) -> Path:
    """Resolve relative paths against the project root directory."""
    path = Path(raw_path)
    return path if path.is_absolute() else (BASE_DIR / path)


def normalize_config_paths(config: dict[str, Any]) -> dict[str, Any]:
    """Ensure relative paths in config resolve cleanly regardless of current working directory."""
    normalized = json.loads(json.dumps(config))
    normalized["image"]["template_path"] = str(
        resolve_project_path(normalized["image"]["template_path"])
    )
    normalized["image"]["output_dir"] = str(
        resolve_project_path(normalized["image"]["output_dir"])
    )
    for font_key in ("en_font_path", "fa_font_path"):
        if normalized["image"].get(font_key):
            normalized["image"][font_key] = str(
                resolve_project_path(normalized["image"][font_key])
            )
    for text_key in ("usd_price", "irt_price", "price_text", "datetime_text"):
        block = normalized["image"].get(text_key)
        if isinstance(block, dict):
            for font_key in ("en_font_path", "fa_font_path", "font_path"):
                if block.get(font_key):
                    block[font_key] = str(resolve_project_path(block[font_key]))
    normalized["instagram"]["session_path"] = str(
        resolve_project_path(normalized["instagram"]["session_path"])
    )
    normalized["database"]["path"] = str(
        resolve_project_path(normalized["database"]["path"])
    )
    if normalized.get("logging", {}).get("file_path"):
        normalized["logging"]["file_path"] = str(
            resolve_project_path(normalized["logging"]["file_path"])
        )
    return normalized


def setup_logging(config: dict[str, Any]) -> None:
    """Configure console + rotating file logging."""
    log_cfg = config.get("logging", {})
    level_name = str(log_cfg.get("level", "INFO")).upper()
    level = getattr(logging, level_name, logging.INFO)

    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    root_logger.handlers.clear()

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    root_logger.addHandler(stream_handler)

    log_file = log_cfg.get("file_path")
    if log_file:
        log_path = Path(log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)

    # Reduce noisy third-party HTTP logs while keeping actionable warnings
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.INFO)


def get_attached_telegram_handler() -> TelegramLogHandler | None:
    """Return the active root TelegramLogHandler if one is registered."""
    for handler in logging.getLogger().handlers:
        if isinstance(handler, TelegramLogHandler):
            return handler
    return None


def sync_telegram_log_handler(
    config: dict[str, Any],
    notifier: TelegramNotifier,
    attach_if_missing: bool = False,
) -> TelegramLogHandler | None:
    """Update or attach the global Telegram ERROR/CRITICAL log forwarding handler."""
    tg_cfg = config.get("telegram", {})
    enabled = bool(tg_cfg.get("error_alerts_enabled", True))
    min_level = str(tg_cfg.get("min_log_level", "ERROR")).upper()
    cooldown = float(tg_cfg.get("cooldown_seconds", 60.0))
    context_lines = int(tg_cfg.get("include_recent_logs", 12))
    attach_file = bool(tg_cfg.get("attach_full_traceback_file", True))

    handler = get_attached_telegram_handler()
    if handler is None:
        if not attach_if_missing:
            return None
        level_int = getattr(logging, min_level, logging.ERROR)
        handler = TelegramLogHandler(
            notifier=notifier,
            trigger_level=level_int,
            cooldown_seconds=cooldown,
            context_lines=context_lines,
            attach_full_traceback_file=attach_file,
            enabled=enabled,
        )
        logging.getLogger().addHandler(handler)
    else:
        handler.update_notifier(notifier)
        handler.update_settings(
            enabled=enabled,
            min_log_level=min_level,
            cooldown_seconds=cooldown,
            context_lines=context_lines,
            attach_full_traceback_file=attach_file,
        )
    notifier._recent_log_provider = handler.get_recent_logs
    return handler


def flush_telegram_logs(timeout: float = 5.0) -> None:
    """Flush any queued Telegram error log alerts before process shutdown."""
    handler = get_attached_telegram_handler()
    if handler is not None:
        handler.flush(timeout=timeout)


def build_notifier_from_env(config: dict[str, Any] | None = None) -> TelegramNotifier:
    """Instantiate TelegramNotifier from environment variables and config context."""
    log_file = config.get("logging", {}).get("file_path") if config else None
    tz_name = str(config.get("timezone", "Asia/Tehran")) if config else "Asia/Tehran"
    handler = get_attached_telegram_handler()
    return TelegramNotifier(
        bot_token=os.getenv("TELEGRAM_BOT_TOKEN"),
        admin_chat_id=os.getenv("TELEGRAM_ADMIN_CHAT_ID"),
        account_label=os.getenv("IG_USERNAME"),
        log_file_path=log_file,
        timezone_name=tz_name,
        recent_log_provider=handler.get_recent_logs if handler else None,
    )


def build_instagram_client_from_env(notifier: TelegramNotifier) -> InstagramBotClient:
    """Instantiate InstagramBotClient from environment variables."""
    return InstagramBotClient(
        username=os.getenv("IG_USERNAME"),
        password=os.getenv("IG_PASSWORD"),
        proxy_url=os.getenv("PROXY_URL"),
        notifier=notifier,
        totp_secret=os.getenv("IG_2FA_SECRET"),
    )


def parse_base_hour(base_hour: str) -> tuple[int, int]:
    """Parse an HH:MM string into (hour, minute)."""
    parts = base_hour.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid base_hour format '{base_hour}'; expected HH:MM.")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Out-of-range base_hour '{base_hour}'.")
    return hour, minute


def compute_jittered_timestamp(
    slot_date: datetime,
    base_hour: str,
    jitter_min: int,
    jitter_max: int,
    tz: ZoneInfo,
) -> datetime:
    """Calculate a jittered Tehran datetime anchored strictly to base_hour (zero drift)."""
    hour, minute = parse_base_hour(base_hour)
    anchor = datetime(
        year=slot_date.year,
        month=slot_date.month,
        day=slot_date.day,
        hour=hour,
        minute=minute,
        second=0,
        tzinfo=tz,
    )
    offset_minutes = random.randint(jitter_min, jitter_max)
    offset_seconds = random.randint(0, 59)
    scheduled = anchor + timedelta(minutes=offset_minutes, seconds=offset_seconds)

    # Keep jittered execution within the target slot_date in Tehran time
    day_start = anchor.replace(hour=0, minute=0, second=0)
    day_end = day_start + timedelta(days=1) - timedelta(seconds=1)
    if scheduled < day_start:
        scheduled = day_start
    elif scheduled > day_end:
        scheduled = day_end
    return scheduled


class BotOrchestrator:
    """Coordinates scheduling, hot-reloading, crash recovery, and Story publishing."""

    def __init__(self, config_path: Path = DEFAULT_CONFIG_PATH) -> None:
        self.config_path = config_path
        self.config = normalize_config_paths(load_config(self.config_path))
        self.tz_name = str(self.config.get("timezone", "Asia/Tehran"))
        self.tz = ZoneInfo(self.tz_name)

        self.db = Database(self.config["database"]["path"], timezone_name=self.tz_name)
        self.notifier = build_notifier_from_env(self.config)
        self.telegram_handler = sync_telegram_log_handler(
            self.config, self.notifier, attach_if_missing=True
        )
        self.price_fetcher = PriceFetcher(timezone_name=self.tz_name)
        self.image_generator = ImageGenerator(timezone_name=self.tz_name)
        self.ig_client = build_instagram_client_from_env(self.notifier)

    def _reload_runtime_config(self) -> dict[str, Any]:
        """Hot-reload config.json before planning or publishing."""
        self.config = normalize_config_paths(load_config(self.config_path))
        self.notifier.log_file_path = (
            Path(self.config["logging"]["file_path"])
            if self.config.get("logging", {}).get("file_path")
            else None
        )
        sync_telegram_log_handler(self.config, self.notifier, attach_if_missing=True)
        return self.config

    def execute_slot_story(self, slot_id: int) -> bool:
        """Execute the full fetch -> render -> Story upload -> cleanup -> notify pipeline for a slot."""
        slot = self.db.get_slot_by_id(slot_id)
        if slot is None:
            logger.error("Slot id=%s no longer exists in SQLite.", slot_id)
            return False

        slot_info = f"{slot['slot_date']} @ {slot['base_hour']} (id={slot_id})"
        if not self.db.claim_slot_for_run(slot_id):
            logger.info("Skipping slot %s because its status is '%s'.", slot_info, slot["status"])
            return False

        formatted_price: str | None = None
        rendered_image_path: Path | None = None
        stage = "config_reload"
        try:
            cfg = self._reload_runtime_config()
            price_mode = cfg["price_mode"]
            stage = "fetch_prices"
            price_result = self.price_fetcher.fetch_prices(cfg["price"], price_mode=price_mode)
            formatted_price = price_result.primary_display

            stage = "render_story_image"
            now_tehran = datetime.now(self.tz)
            rendered_image_path = self.image_generator.render_story_image(
                image_cfg=cfg["image"],
                price_mode=price_mode,
                usd_price=price_result.formatted_usd,
                irt_price=price_result.formatted_irt,
                rendered_at=now_tehran,
            )

            stage = "publish_story"
            media_id = self.ig_client.publish_story(
                image_path=rendered_image_path,
                config=cfg,
                slot_info=slot_info,
            )

            stage = "cleanup_temp"
            # Delete temporary rendered JPEG immediately after photo_upload_to_story() succeeds
            try:
                rendered_image_path.unlink(missing_ok=True)
                logger.debug("Deleted temporary image %s", rendered_image_path)
            except OSError as cleanup_exc:
                logger.warning("Failed to delete temp image %s: %s", rendered_image_path, cleanup_exc)

            stage = "db_mark_completed"
            self.db.mark_completed(
                slot_id=slot_id,
                btc_price=formatted_price,
                media_id=media_id,
            )
            self.notifier.notify_story_success(
                price=formatted_price,
                media_id=media_id,
                slot_info=slot_info,
                scheduled_at=slot["scheduled_at"],
            )
            logger.info("Slot %s completed successfully (media_id=%s).", slot_info, media_id)
            return True

        except InstagramCircuitBreakerError as exc:
            self.db.mark_failed(slot_id, f"[{stage}] {exc}", btc_price=formatted_price)
            return False

        except Exception as exc:  # noqa: BLE001 - top-level slot boundary records any failure in SQLite
            err_trace = traceback.format_exc()
            logger.error(
                "Slot %s failed at stage [%s]: %s\n%s",
                slot_info,
                stage,
                exc,
                err_trace,
                extra={"telegram_handled": True},
            )
            self.db.mark_failed(
                slot_id,
                f"[{stage}] {type(exc).__name__}: {exc}",
                btc_price=formatted_price,
            )
            self.notifier.notify_error(
                title=f"Story Failed ({slot_info})",
                details=f"{type(exc).__name__}: {exc}",
                level="ERROR",
                traceback_text=err_trace,
                logger_name=logger.name,
                context={
                    "Slot": slot_info,
                    "Stage": stage,
                    "Price": formatted_price or "N/A",
                },
            )
            return False

    def plan_slots_for_date(self, target_date: datetime) -> list[dict[str, Any]]:
        """Generate and persist today's jittered slots in SQLite without duplicating existing ones."""
        cfg = self._reload_runtime_config()
        sched_cfg = cfg["scheduler"]
        base_hours: list[str] = list(sched_cfg.get("base_hours", []))
        jitter_min = int(sched_cfg.get("jitter_minutes_min", -30))
        jitter_max = int(sched_cfg.get("jitter_minutes_max", 30))

        slot_date_str = target_date.strftime("%Y-%m-%d")
        planned_slots: list[dict[str, Any]] = []

        for base_hour in base_hours:
            if self.db.is_slot_completed(slot_date_str, base_hour):
                logger.info("Slot %s %s is already COMPLETED; skipping generation.", slot_date_str, base_hour)
                continue

            existing = self.db.get_slot(slot_date_str, base_hour)
            if existing is not None:
                planned_slots.append(existing)
                continue

            scheduled_dt = compute_jittered_timestamp(
                slot_date=target_date,
                base_hour=base_hour,
                jitter_min=jitter_min,
                jitter_max=jitter_max,
                tz=self.tz,
            )
            slot, created = self.db.create_slot_if_absent(
                slot_date=slot_date_str,
                base_hour=base_hour,
                scheduled_at=scheduled_dt.isoformat(),
            )
            if created:
                logger.info(
                    "Planned new slot %s %s -> %s",
                    slot_date_str,
                    base_hour,
                    slot["scheduled_at"],
                )
            planned_slots.append(slot)

        return planned_slots

    def recover_stale_running_slots(self) -> None:
        """Fail any slots left in RUNNING status by an abrupt crash to prevent double posting."""
        stale = self.db.get_stale_running_slots()
        for slot in stale:
            msg = (
                "Process stopped while slot was RUNNING; marked FAILED on startup "
                "to prevent duplicate posting."
            )
            self.db.mark_failed(slot["id"], msg)
            logger.warning("Recovered stale RUNNING slot id=%s (%s %s).", slot["id"], slot["slot_date"], slot["base_hour"])
            self.notifier.notify_error(
                title=f"Stale RUNNING Slot Recovered ({slot['slot_date']} @ {slot['base_hour']})",
                details=msg,
                level="WARNING",
                logger_name=logger.name,
                context={
                    "Slot ID": slot["id"],
                    "Slot": f"{slot['slot_date']} @ {slot['base_hour']}",
                },
                attach_log_file=False,
            )

    def reload_credentials(self, env_path: Path = DEFAULT_ENV_PATH) -> None:
        """Reload .env credentials into notifier and Instagram client without restarting."""
        load_dotenv(dotenv_path=env_path, override=True)
        self.notifier = build_notifier_from_env(self.config)
        self.telegram_handler = sync_telegram_log_handler(
            self.config, self.notifier, attach_if_missing=True
        )
        self.ig_client = build_instagram_client_from_env(self.notifier)

    def _register_daily_planner(self, scheduler: BaseScheduler) -> None:
        sched_cfg = self.config["scheduler"]
        plan_hour = int(sched_cfg.get("daily_plan_hour", 0))
        plan_minute = int(sched_cfg.get("daily_plan_minute", 5))
        scheduler.add_job(
            func=self.schedule_or_catch_up_today,
            trigger=CronTrigger(hour=plan_hour, minute=plan_minute, timezone=self.tz),
            args=[scheduler],
            id="daily_slot_planner",
            replace_existing=True,
            misfire_grace_time=3600,
        )
        logger.info(
            "Registered daily slot planner at %02d:%02d %s.",
            plan_hour,
            plan_minute,
            self.tz_name,
        )

    def schedule_or_catch_up_today(self, scheduler: BaseScheduler) -> None:
        """Plan today's slots, catch up missed slots within window, and register future jobs."""
        cfg = self._reload_runtime_config()
        catch_up_minutes = int(cfg["scheduler"].get("catch_up_window_minutes", 45))
        catch_up_seconds = max(0, catch_up_minutes * 60)

        now_tehran = datetime.now(self.tz)
        today_str = now_tehran.strftime("%Y-%m-%d")

        self.plan_slots_for_date(now_tehran)
        pending_slots = self.db.get_pending_slots_for_date(today_str)

        for slot in pending_slots:
            scheduled_dt = datetime.fromisoformat(slot["scheduled_at"])
            slot_info = f"{slot['slot_date']} @ {slot['base_hour']} (id={slot['id']})"

            if scheduled_dt > now_tehran:
                job_id = f"slot_{slot['slot_date']}_{slot['base_hour'].replace(':', '')}"
                scheduler.add_job(
                    func=self.execute_slot_story,
                    trigger=DateTrigger(run_date=scheduled_dt, timezone=self.tz),
                    args=[slot["id"]],
                    id=job_id,
                    replace_existing=True,
                    misfire_grace_time=catch_up_seconds or 60,
                )
                logger.info("Scheduled job %s for %s", job_id, scheduled_dt.isoformat())
                continue

            # Scheduled time already passed today -> evaluate catch-up window
            elapsed_seconds = (now_tehran - scheduled_dt).total_seconds()
            if elapsed_seconds <= catch_up_seconds:
                logger.info(
                    "Missed slot %s is within %dm catch-up window (%.1fm late); executing now.",
                    slot_info,
                    catch_up_minutes,
                    elapsed_seconds / 60.0,
                )
                self.execute_slot_story(slot["id"])
            else:
                reason = (
                    f"Missed by {elapsed_seconds / 60.0:.1f} minutes, exceeding "
                    f"catch-up window of {catch_up_minutes} minutes."
                )
                logger.warning("Skipping missed slot %s: %s", slot_info, reason)
                self.db.mark_skipped(slot["id"], reason)
                self.notifier.notify_slot_skipped(
                    slot_info=slot_info,
                    scheduled_at=slot["scheduled_at"],
                    reason=reason,
                )

    def run_daemon(self) -> None:
        """Run startup recovery and start the 24/7 APScheduler event loop."""
        logger.info("Starting BTC Instagram Bot daemon (timezone=%s)...", self.tz_name)
        self.recover_stale_running_slots()

        scheduler = BlockingScheduler(timezone=self.tz)

        def _handle_shutdown(signum: int, _frame: Any) -> None:
            logger.info("Received signal %s; shutting down scheduler gracefully...", signum)
            if scheduler.running:
                scheduler.shutdown(wait=False)

        signal.signal(signal.SIGTERM, _handle_shutdown)
        signal.signal(signal.SIGINT, _handle_shutdown)

        # Schedule/catch up today's posts at startup
        self.schedule_or_catch_up_today(scheduler)
        self._register_daily_planner(scheduler)

        try:
            scheduler.start()
        except (KeyboardInterrupt, SystemExit):
            logger.info("Scheduler stopped.")

    def create_background_scheduler(self) -> BackgroundScheduler:
        """Initialize and start a BackgroundScheduler for the Web UI control panel."""
        self.recover_stale_running_slots()
        scheduler = BackgroundScheduler(timezone=self.tz)
        self.schedule_or_catch_up_today(scheduler)
        self._register_daily_planner(scheduler)
        scheduler.start()
        logger.info("Background scheduler started (timezone=%s).", self.tz_name)
        return scheduler

    def replan_today_jobs(self, scheduler: BaseScheduler | None) -> int:
        """Clear today's PENDING slots and re-schedule using updated config.json."""
        self._reload_runtime_config()
        now_tehran = datetime.now(self.tz)
        today_str = now_tehran.strftime("%Y-%m-%d")
        removed = self.db.delete_pending_slots_for_date(today_str)
        logger.info("Cleared %d PENDING slot(s) for %s to re-plan schedule.", removed, today_str)

        if scheduler is not None and scheduler.running:
            for job in list(scheduler.get_jobs()):
                if job.id.startswith(f"slot_{today_str}_"):
                    scheduler.remove_job(job.id)
            self.schedule_or_catch_up_today(scheduler)
            self._register_daily_planner(scheduler)
            return len(self.db.get_pending_slots_for_date(today_str))

        planned = self.plan_slots_for_date(now_tehran)
        return len([s for s in planned if s["status"] == "PENDING"])


def run_login_only(config: dict[str, Any]) -> int:
    """Interactive login mode to generate persistent data/session.json."""
    notifier = build_notifier_from_env(config)
    sync_telegram_log_handler(config, notifier, attach_if_missing=True)
    ig_client = build_instagram_client_from_env(notifier)
    session_path = ig_client.interactive_login(config)
    print(f"\nLogin successful. Persistent session saved to: {session_path}")
    return 0


def run_test_render(config: dict[str, Any]) -> int:
    """Fetch real BTC price(s), render Story template to data/temp/, and print image path."""
    tz_name = str(config.get("timezone", "Asia/Tehran"))
    tz = ZoneInfo(tz_name)
    now_tehran = datetime.now(tz)
    price_mode = config["price_mode"]

    fetcher = PriceFetcher(timezone_name=tz_name)
    price_result = fetcher.fetch_prices(config["price"], price_mode=price_mode)

    generator = ImageGenerator(timezone_name=tz_name)
    output_path = generator.render_story_image(
        image_cfg=config["image"],
        price_mode=price_mode,
        usd_price=price_result.formatted_usd,
        irt_price=price_result.formatted_irt,
        rendered_at=now_tehran,
    )

    print(f"Price mode: {price_mode}")
    if price_result.formatted_usd:
        print(f"USD fetched ({price_result.usd_source}): {price_result.formatted_usd}")
    if price_result.formatted_irt:
        print(f"IRT/IRR fetched ({price_result.irt_source}): {price_result.formatted_irt}")
    print(f"Rendered Story image path: {output_path}")
    return 0


def run_now(config_path: Path) -> int:
    """Execute one immediate end-to-end Instagram Story upload and exit."""
    orchestrator = BotOrchestrator(config_path=config_path)
    now_tehran = datetime.now(orchestrator.tz)
    slot = orchestrator.db.create_manual_run_slot(
        slot_date=now_tehran.strftime("%Y-%m-%d"),
        base_hour=f"manual-{now_tehran.strftime('%H:%M:%S')}",
        scheduled_at=now_tehran.isoformat(),
    )
    success = orchestrator.execute_slot_story(slot["id"])
    return 0 if success else 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Production Bitcoin Price Instagram Story Automation Bot"
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--login-only",
        action="store_true",
        help="Perform interactive Instagram login (with 2FA/challenge support) and save session.json.",
    )
    mode_group.add_argument(
        "--test-render",
        action="store_true",
        help="Fetch live BTC price and render a test Story JPEG in data/temp/.",
    )
    mode_group.add_argument(
        "--run-now",
        action="store_true",
        help="Immediately fetch price, render Story image, warm up session, and publish one Story.",
    )
    mode_group.add_argument(
        "--gui",
        action="store_true",
        help="Launch the native Windows desktop GUI control panel alongside the background scheduler.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="Path to config.json (default: ./config.json).",
    )
    return parser.parse_args()


def main() -> int:
    load_dotenv(dotenv_path=DEFAULT_ENV_PATH)
    args = parse_args()
    config = normalize_config_paths(load_config(args.config))
    setup_logging(config)

    notifier = build_notifier_from_env(config)
    sync_telegram_log_handler(config, notifier, attach_if_missing=True)

    try:
        if args.login_only:
            return run_login_only(config)
        if args.test_render:
            return run_test_render(config)
        if args.run_now:
            return run_now(args.config)
        if args.gui:
            from gui_app import run_gui

            return run_gui(config_path=args.config)

        orchestrator = BotOrchestrator(config_path=args.config)
        orchestrator.run_daemon()
        return 0
    except Exception as exc:
        logger.critical("Fatal unhandled exception in main(): %s", exc, exc_info=True)
        raise
    finally:
        flush_telegram_logs(timeout=5.0)


if __name__ == "__main__":
    sys.exit(main())
