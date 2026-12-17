"""Native Windows Desktop GUI for the Bitcoin Instagram Story Bot (Swiss-minimalist dark theme)."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import shutil
import threading
import tkinter as tk
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from tkinter import colorchooser, filedialog, messagebox, simpledialog, ttk
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from dotenv import set_key
from PIL import Image, ImageTk

from main import (
    BASE_DIR,
    DEFAULT_CONFIG_PATH,
    DEFAULT_ENV_PATH,
    BotOrchestrator,
    flush_telegram_logs,
    load_config,
    normalize_config_paths,
)

logger = logging.getLogger("btc_ig_bot.gui")

ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg"}
ALLOWED_FONT_EXTENSIONS = {".ttf", ".otf"}

# Swiss-minimalist dark surface & hairline border tokens (no neon/purple gradients)
BG_CANVAS = "#0A0A0C"
BG_SURFACE = "#111215"
BG_ELEVATED = "#181A1F"
BG_HOVER = "#20232A"
BORDER_HAIRLINE = "#272A32"
TEXT_PRIMARY = "#F4F4F5"
TEXT_SECONDARY = "#A1A1AA"
TEXT_MUTED = "#71717A"
ACCENT = "#F59E0B"
ACCENT_HOVER = "#D97706"
ACCENT_TEXT = "#0A0A0C"
GREEN = "#10B981"
RED = "#EF4444"
BLUE = "#3B82F6"

FONT_UI = ("Segoe UI", 10)
FONT_UI_BOLD = ("Segoe UI", 10, "bold")
FONT_TITLE = ("Segoe UI", 13, "bold")
FONT_SECTION = ("Segoe UI", 10, "bold")
FONT_SMALL = ("Segoe UI", 9)
FONT_MONO = ("Consolas", 9)
FONT_MONO_BOLD = ("Consolas", 10, "bold")


class LogRingBufferHandler(logging.Handler):
    """Thread-safe in-memory log ring buffer seeded from bot.log for live GUI streaming."""

    def __init__(self, maxlen: int = 600) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._entries: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._seq = 0
        self.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )

    def seed_from_file(self, log_file: Path, tail_lines: int = 120) -> None:
        if not log_file.is_file():
            return
        try:
            lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return
        for raw_line in lines[-tail_lines:]:
            parts = raw_line.split(" | ", 3)
            if len(parts) == 4:
                ts, level, name, msg = parts
                entry = {
                    "timestamp": ts.strip(),
                    "level": level.strip(),
                    "logger": name.strip(),
                    "message": msg,
                }
            else:
                entry = {
                    "timestamp": "",
                    "level": "INFO",
                    "logger": "bot.log",
                    "message": raw_line,
                }
            with self._lock:
                self._seq += 1
                entry["seq"] = self._seq
                self._entries.append(entry)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            ts = datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S")
            msg = record.getMessage()
            if record.exc_info:
                formatter = self.formatter or logging.Formatter()
                msg = f"{msg}\n{formatter.formatException(record.exc_info)}"
            entry = {
                "timestamp": ts,
                "level": record.levelname,
                "logger": record.name,
                "message": msg,
            }
            with self._lock:
                self._seq += 1
                entry["seq"] = self._seq
                self._entries.append(entry)
        except Exception:  # noqa: BLE001
            self.handleError(record)

    def get_entries(self, after_seq: int = 0) -> tuple[list[dict[str, Any]], int]:
        with self._lock:
            items = [e for e in self._entries if e["seq"] > after_seq]
            return items, self._seq


def _mask_proxy_url(raw_url: str) -> str:
    if not raw_url:
        return ""
    return re.sub(r"://([^:@/]+):([^@/]+)@", r"://\1:****@", raw_url)


class DesktopBotController:
    """Headless-testable controller coordinating orchestrator, scheduler, config, and .env."""

    def __init__(
        self,
        config_path: Path = DEFAULT_CONFIG_PATH,
        env_path: Path = DEFAULT_ENV_PATH,
        start_scheduler: bool = True,
    ) -> None:
        self.config_path = Path(config_path)
        self.env_path = Path(env_path)
        self.orchestrator = BotOrchestrator(config_path=self.config_path)
        if self.env_path.is_file():
            self.orchestrator.reload_credentials(env_path=self.env_path)
        self.log_handler = LogRingBufferHandler(maxlen=600)

        log_file = self.orchestrator.config.get("logging", {}).get("file_path")
        if log_file:
            self.log_handler.seed_from_file(Path(log_file))

        self.scheduler: BackgroundScheduler | None = None
        if start_scheduler:
            self.scheduler = self.orchestrator.create_background_scheduler()

        self._scheduler_lock = threading.Lock()
        self._run_now_lock = threading.Lock()
        self.run_now_active = False

    def attach_log_handler(self) -> None:
        root_logger = logging.getLogger()
        cfg_level_name = str(
            self.orchestrator.config.get("logging", {}).get("level", "INFO")
        ).upper()
        cfg_level = getattr(logging, cfg_level_name, logging.INFO)
        if root_logger.level == logging.NOTSET or root_logger.level > cfg_level:
            root_logger.setLevel(cfg_level)
        if self.log_handler not in root_logger.handlers:
            root_logger.addHandler(self.log_handler)

    def shutdown(self) -> None:
        with self._scheduler_lock:
            if self.scheduler is not None and self.scheduler.running:
                self.scheduler.shutdown(wait=False)
                self.scheduler = None
                logger.info("Background scheduler stopped cleanly.")
        flush_telegram_logs(timeout=2.0)

    def send_logs_to_telegram(self, lines_count: int = 80) -> bool:
        """Send recent operational logs / bot.log snapshot to Telegram."""
        entries, _ = self.log_handler.get_entries(after_seq=0)
        formatted_lines = [
            f"{e['timestamp']} | {e['level']:<8} | {e['logger']} | {e['message']}"
            for e in entries[-lines_count:]
        ]
        return self.orchestrator.notifier.send_log_report(
            title="Live Control Panel Log Export",
            reason="Manual export by admin from Desktop GUI",
            log_lines=formatted_lines or None,
            lines_count=lines_count,
        )

    def send_test_error_to_telegram(self) -> bool:
        """Send a simulated structured error alert with traceback and recent log tail."""
        entries, _ = self.log_handler.get_entries(after_seq=0)
        recent = [
            f"{e['timestamp']} | {e['level']:<8} | {e['logger']} | {e['message']}"
            for e in entries[-12:]
        ]
        sample_tb = (
            "Traceback (most recent call last):\n"
            '  File "main.py", line 273, in execute_slot_story\n'
            "    media_id = self.ig_client.publish_story(...)\n"
            "RuntimeError: Simulated error alert test from Windows Desktop Control Panel"
        )
        return self.orchestrator.notifier.notify_error(
            title="Test Error Alert (Diagnostic)",
            details="Simulated RuntimeError triggered manually to verify Telegram error log pipeline.",
            level="ERROR",
            traceback_text=sample_tb,
            logger_name="btc_ig_bot.gui",
            context={"Source": "Desktop GUI Test", "Stage": "diagnostic_check"},
            recent_logs=recent,
            attach_log_file=False,
        )

    def start_scheduler(self) -> bool:
        with self._scheduler_lock:
            if self.scheduler is not None and self.scheduler.running:
                return False
            self.scheduler = self.orchestrator.create_background_scheduler()
            return True

    def stop_scheduler(self) -> bool:
        with self._scheduler_lock:
            if self.scheduler is None or not self.scheduler.running:
                return False
            self.scheduler.shutdown(wait=False)
            self.scheduler = None
            logger.warning("Scheduler paused via Desktop GUI.")
            return True

    def replan_today(self) -> int:
        with self._scheduler_lock:
            return self.orchestrator.replan_today_jobs(self.scheduler)

    def get_session_status(self) -> dict[str, Any]:
        cfg = self.orchestrator.config
        session_path = Path(cfg["instagram"]["session_path"])
        if not session_path.is_file():
            return {"initialized": False, "path": str(session_path)}
        try:
            data = json.loads(session_path.read_text(encoding="utf-8"))
            auth = data.get("authorization_data") or {}
            cookies = data.get("cookies") or {}
            has_auth = bool(auth) or bool(cookies.get("sessionid"))
            return {
                "initialized": has_auth,
                "path": str(session_path),
                "user_id": str(auth.get("ds_user_id") or cookies.get("ds_user_id") or ""),
                "device": (data.get("device_settings") or {}).get("model", "SM-S928B"),
            }
        except Exception as exc:  # noqa: BLE001
            return {"initialized": False, "path": str(session_path), "error": str(exc)}

    def get_status(self) -> dict[str, Any]:
        cfg = self.orchestrator.config
        now_tehran = datetime.now(self.orchestrator.tz)
        jobs: list[dict[str, Any]] = []
        with self._scheduler_lock:
            sched_running = bool(self.scheduler is not None and self.scheduler.running)
            if self.scheduler is not None and self.scheduler.running:
                for job in self.scheduler.get_jobs():
                    jobs.append(
                        {
                            "id": job.id,
                            "next_run_time": (
                                job.next_run_time.isoformat() if job.next_run_time else None
                            ),
                        }
                    )
        jobs.sort(key=lambda j: j["next_run_time"] or "")
        return {
            "tehran_now": now_tehran.isoformat(),
            "price_mode": cfg["price_mode"],
            "scheduler_running": sched_running,
            "scheduled_jobs": jobs,
            "proxy_enabled": bool(cfg.get("proxy", {}).get("enabled", False)),
            "proxy_configured": bool(os.getenv("PROXY_URL", "").strip()),
            "telegram_enabled": self.orchestrator.notifier.enabled,
            "ig_username": os.getenv("IG_USERNAME", "").strip(),
            "session": self.get_session_status(),
            "run_now_active": self.run_now_active,
        }

    def list_available_fonts(self) -> list[str]:
        fonts_dir = BASE_DIR / "assets" / "fonts"
        if not fonts_dir.is_dir():
            return []
        return [
            p.relative_to(BASE_DIR).as_posix()
            for p in sorted(fonts_dir.rglob("*"))
            if p.is_file() and p.suffix.lower() in ALLOWED_FONT_EXTENSIONS
        ]

    def get_template_info(self) -> dict[str, Any]:
        template_path = Path(self.orchestrator.config["image"]["template_path"])
        if not template_path.is_file():
            return {"exists": False, "path": str(template_path), "width": 1080, "height": 1920}
        try:
            with Image.open(template_path) as img:
                w, h = img.size
            return {"exists": True, "path": str(template_path), "width": w, "height": h}
        except Exception as exc:  # noqa: BLE001
            return {
                "exists": False,
                "path": str(template_path),
                "width": 1080,
                "height": 1920,
                "error": str(exc),
            }

    def read_raw_config(self) -> dict[str, Any]:
        return load_config(self.config_path)

    def save_config(self, new_config: dict[str, Any], replan_today: bool = True) -> dict[str, Any]:
        tmp_path = self.config_path.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(new_config, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        try:
            validated = load_config(tmp_path)
            os.replace(tmp_path, self.config_path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

        self.orchestrator.config = normalize_config_paths(validated)
        logger.info("Saved config.json (price_mode=%s).", validated["price_mode"])
        if replan_today:
            self.replan_today()
        return validated

    def get_env_masked(self) -> dict[str, Any]:
        return {
            "ig_username": os.getenv("IG_USERNAME", ""),
            "ig_password_set": bool(os.getenv("IG_PASSWORD", "")),
            "ig_totp_set": bool(os.getenv("IG_2FA_SECRET", "")),
            "proxy_url_masked": _mask_proxy_url(os.getenv("PROXY_URL", "")),
            "proxy_url_set": bool(os.getenv("PROXY_URL", "")),
            "telegram_bot_token_set": bool(os.getenv("TELEGRAM_BOT_TOKEN", "")),
            "telegram_admin_chat_id": os.getenv("TELEGRAM_ADMIN_CHAT_ID", ""),
        }

    def save_env(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.env_path.exists():
            self.env_path.write_text("", encoding="utf-8")
        env_file = str(self.env_path)
        if "ig_username" in payload:
            set_key(env_file, "IG_USERNAME", str(payload["ig_username"]).strip())
        if payload.get("ig_password"):
            set_key(env_file, "IG_PASSWORD", str(payload["ig_password"]))
        if payload.get("clear_ig_2fa_secret"):
            set_key(env_file, "IG_2FA_SECRET", "")
            os.environ["IG_2FA_SECRET"] = ""
        elif payload.get("ig_2fa_secret"):
            set_key(env_file, "IG_2FA_SECRET", str(payload["ig_2fa_secret"]).strip())
        if payload.get("clear_proxy_url"):
            set_key(env_file, "PROXY_URL", "")
            os.environ["PROXY_URL"] = ""
        elif payload.get("proxy_url"):
            set_key(env_file, "PROXY_URL", str(payload["proxy_url"]).strip())
        if payload.get("clear_telegram_token"):
            set_key(env_file, "TELEGRAM_BOT_TOKEN", "")
            os.environ["TELEGRAM_BOT_TOKEN"] = ""
        elif payload.get("telegram_bot_token"):
            set_key(env_file, "TELEGRAM_BOT_TOKEN", str(payload["telegram_bot_token"]).strip())
        if "telegram_admin_chat_id" in payload:
            set_key(env_file, "TELEGRAM_ADMIN_CHAT_ID", str(payload["telegram_admin_chat_id"]).strip())

        self.orchestrator.reload_credentials(env_path=self.env_path)
        logger.info("Updated .env credentials and reloaded clients.")
        return self.get_env_masked()

    def import_template(self, src_file: Path) -> dict[str, Any]:
        ext = src_file.suffix.lower()
        if ext not in ALLOWED_IMAGE_EXTENSIONS:
            raise ValueError("Only .png, .jpg, or .jpeg template images are supported.")
        with Image.open(src_file) as img:
            img.verify()
        dest = Path(self.orchestrator.config["image"]["template_path"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dest)
        logger.info("Imported new Story template from %s -> %s", src_file.name, dest)
        return self.get_template_info()

    def import_font(self, src_file: Path) -> str:
        ext = src_file.suffix.lower()
        if ext not in ALLOWED_FONT_EXTENSIONS:
            raise ValueError("Only .ttf or .otf font files are supported.")
        fonts_dir = BASE_DIR / "assets" / "fonts"
        fonts_dir.mkdir(parents=True, exist_ok=True)
        dest = fonts_dir / src_file.name
        shutil.copy2(src_file, dest)
        rel = dest.relative_to(BASE_DIR).as_posix()
        logger.info("Imported font file -> %s", rel)
        return rel

    def fetch_live_sample_prices(
        self, price_cfg: dict[str, Any] | None = None, price_mode: str = "both"
    ) -> tuple[str | None, str | None]:
        """Fetch formatted live USD/IRT prices for the interactive Story layout preview."""
        cfg_price = price_cfg or self.orchestrator.config["price"]
        result = self.orchestrator.price_fetcher.fetch_prices(cfg_price, price_mode=price_mode)
        return result.formatted_usd, result.formatted_irt

    def trigger_test_render(self) -> dict[str, Any]:
        cfg = normalize_config_paths(load_config(self.config_path))
        self.orchestrator.config = cfg
        now_tehran = datetime.now(self.orchestrator.tz)
        price_mode = cfg["price_mode"]
        price_result = self.orchestrator.price_fetcher.fetch_prices(
            cfg["price"], price_mode=price_mode
        )
        output_path = self.orchestrator.image_generator.render_story_image(
            image_cfg=cfg["image"],
            price_mode=price_mode,
            usd_price=price_result.formatted_usd,
            irt_price=price_result.formatted_irt,
            rendered_at=now_tehran,
        )
        return {
            "price_mode": price_mode,
            "usd_price": price_result.formatted_usd,
            "usd_source": price_result.usd_source,
            "irt_price": price_result.formatted_irt,
            "irt_source": price_result.irt_source,
            "output_path": output_path,
        }

    def trigger_run_now(self, on_done: Callable[[bool], None] | None = None) -> int:
        with self._run_now_lock:
            if self.run_now_active:
                raise RuntimeError("A Story upload is already running.")
            self.run_now_active = True

        now_tehran = datetime.now(self.orchestrator.tz)
        slot = self.orchestrator.db.create_manual_run_slot(
            slot_date=now_tehran.strftime("%Y-%m-%d"),
            base_hour=f"manual-{now_tehran.strftime('%H:%M:%S')}",
            scheduled_at=now_tehran.isoformat(),
        )

        def _worker() -> None:
            ok = False
            try:
                ok = self.orchestrator.execute_slot_story(slot["id"])
            finally:
                with self._run_now_lock:
                    self.run_now_active = False
                if on_done is not None:
                    on_done(ok)

        threading.Thread(target=_worker, name="gui-run-now", daemon=True).start()
        return int(slot["id"])


class BotDesktopWindow:
    """Swiss-minimalist native Windows control panel built with Tkinter + Pillow."""

    def __init__(self, controller: DesktopBotController) -> None:
        self.controller = controller
        self._enable_dpi_awareness()

        self.root = tk.Tk()
        self.root.title("BTC Instagram Story Bot — Control Panel")
        self.root.geometry("1380x880")
        self.root.minsize(1120, 740)
        self.root.configure(bg=BG_CANVAS)

        self._raw_config = self.controller.read_raw_config()
        self._template_info = self.controller.get_template_info()
        self._log_seq = 0
        self._all_logs: list[dict[str, Any]] = []

        self._selected_layer = "usd_price"
        self._tpl_photo: ImageTk.PhotoImage | None = None
        self._preview_photo: ImageTk.PhotoImage | None = None
        self._base_tpl_rgba: Image.Image | None = None
        self._canvas_boxes: dict[str, tuple[float, float, float, float]] = {}
        self._sample_usd = "$98,450"
        self._sample_irt = "120,500,000 تومان"
        self._render_after_id: str | None = None
        self._drag_dx = 0.0
        self._drag_dy = 0.0
        self._populating_fields = False
        self._canvas_scale = 1.0
        self._canvas_size = (360, 480)
        self._dragging_canvas = False

        self._configure_ttk_styles()
        self._build_layout()
        self._populate_config_fields(self._raw_config)
        self._populate_env_fields()
        self._load_template_canvas()
        self._refresh_slots()
        self._refresh_status()
        self._poll_logs()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(1000, self._tick_status)
        self.root.after(300, self._tick_logs)
        self.root.after(4000, self._tick_slots)

    @staticmethod
    def _enable_dpi_awareness() -> None:
        with suppress(AttributeError, OSError):
            ctypes.windll.shcore.SetProcessDpiAwareness(1)

    def _configure_ttk_styles(self) -> None:
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(
            "Swiss.Treeview",
            background=BG_SURFACE,
            foreground=TEXT_PRIMARY,
            fieldbackground=BG_SURFACE,
            borderwidth=0,
            rowheight=28,
            font=FONT_SMALL,
        )
        style.configure(
            "Swiss.Treeview.Heading",
            background=BG_ELEVATED,
            foreground=TEXT_SECONDARY,
            borderwidth=1,
            relief="flat",
            font=FONT_UI_BOLD,
        )
        style.map(
            "Swiss.Treeview",
            background=[("selected", BG_HOVER)],
            foreground=[("selected", ACCENT)],
        )
        style.configure(
            "Swiss.TCombobox",
            fieldbackground=BG_ELEVATED,
            background=BG_ELEVATED,
            foreground=TEXT_PRIMARY,
            bordercolor=BORDER_HAIRLINE,
            arrowcolor=TEXT_SECONDARY,
        )

    def _make_card(self, parent: tk.Misc, title: str | None = None) -> tk.Frame:
        outer = tk.Frame(
            parent,
            bg=BG_SURFACE,
            highlightbackground=BORDER_HAIRLINE,
            highlightthickness=1,
            bd=0,
        )
        if title:
            hdr = tk.Frame(outer, bg=BG_SURFACE)
            hdr.pack(fill="x", padx=14, pady=(11, 6))
            tk.Label(hdr, text=title, bg=BG_SURFACE, fg=TEXT_PRIMARY, font=FONT_SECTION).pack(
                side="left"
            )
            tk.Frame(outer, bg=BORDER_HAIRLINE, height=1).pack(fill="x")
        return outer

    def _make_button(
        self,
        parent: tk.Misc,
        text: str,
        command: Callable[[], None],
        variant: str = "secondary",
        padx: int = 12,
        pady: int = 6,
    ) -> tk.Button:
        if variant == "primary":
            bg, fg, hover = ACCENT, ACCENT_TEXT, ACCENT_HOVER
        elif variant == "danger":
            bg, fg, hover = "#3F1518", "#FCA5A5", "#5C1E22"
        elif variant == "success":
            bg, fg, hover = "#0D3326", "#6EE7B7", "#124735"
        else:
            bg, fg, hover = BG_ELEVATED, TEXT_PRIMARY, BG_HOVER

        btn = tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=hover,
            activeforeground=fg,
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER_HAIRLINE,
            font=FONT_UI_BOLD if variant == "primary" else FONT_UI,
            padx=padx,
            pady=pady,
            cursor="hand2",
        )
        btn.bind("<Enter>", lambda _e: btn.cget("state") == "normal" and btn.configure(bg=hover))
        btn.bind("<Leave>", lambda _e: btn.configure(bg=bg))
        return btn

    def _make_entry(self, parent: tk.Misc, width: int = 18, show: str = "") -> tk.Entry:
        return tk.Entry(
            parent,
            width=width,
            show=show,
            bg=BG_ELEVATED,
            fg=TEXT_PRIMARY,
            insertbackground=ACCENT,
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER_HAIRLINE,
            highlightcolor=ACCENT,
            font=FONT_MONO,
        )

    def _build_layout(self) -> None:
        # Top Header
        header = tk.Frame(
            self.root,
            bg=BG_SURFACE,
            highlightbackground=BORDER_HAIRLINE,
            highlightthickness=1,
        )
        header.pack(fill="x", padx=14, pady=(12, 8))

        left_hdr = tk.Frame(header, bg=BG_SURFACE)
        left_hdr.pack(side="left", padx=14, pady=10)
        tk.Label(
            left_hdr,
            text="BTC INSTAGRAM STORY BOT",
            bg=BG_SURFACE,
            fg=ACCENT,
            font=FONT_TITLE,
        ).pack(anchor="w")
        self.lbl_clock = tk.Label(
            left_hdr,
            text="Asia/Tehran: --:--:--",
            bg=BG_SURFACE,
            fg=TEXT_SECONDARY,
            font=FONT_MONO,
        )
        self.lbl_clock.pack(anchor="w")

        self.badges_frame = tk.Frame(header, bg=BG_SURFACE)
        self.badges_frame.pack(side="right", padx=14, pady=10)
        self.lbl_sched_badge = self._make_badge(self.badges_frame, "SCHEDULER: ...")
        self.lbl_sess_badge = self._make_badge(self.badges_frame, "SESSION: ...")
        self.lbl_proxy_badge = self._make_badge(self.badges_frame, "PROXY: ...")
        self.lbl_tg_badge = self._make_badge(self.badges_frame, "TELEGRAM: ...")
        self.lbl_mode_badge = self._make_badge(self.badges_frame, "MODE: ...")

        # Action Toolbar + Navigation Tabs
        bar = tk.Frame(self.root, bg=BG_CANVAS)
        bar.pack(fill="x", padx=14, pady=(0, 10))

        nav_frame = tk.Frame(bar, bg=BG_CANVAS)
        nav_frame.pack(side="left")
        self._tab_buttons: dict[str, tk.Button] = {}
        for tab_id, label in (
            ("monitor", "Monitor & Stories"),
            ("layout", "Visual Layout"),
            ("settings", "Schedule, Prices & .env"),
        ):
            b = self._make_button(
                nav_frame,
                label,
                command=lambda tid=tab_id: self._switch_tab(tid),
                variant="secondary",
            )
            b.pack(side="left", padx=(0, 6))
            self._tab_buttons[tab_id] = b

        act_frame = tk.Frame(bar, bg=BG_CANVAS)
        act_frame.pack(side="right")
        self.btn_start_sched = self._make_button(
            act_frame, "Start Scheduler", self._on_start_scheduler, variant="success"
        )
        self.btn_start_sched.pack(side="left", padx=4)
        self.btn_stop_sched = self._make_button(
            act_frame, "Pause Scheduler", self._on_stop_scheduler, variant="secondary"
        )
        self.btn_stop_sched.pack(side="left", padx=4)
        self._make_button(
            act_frame, "Test Render", self._on_test_render, variant="secondary"
        ).pack(side="left", padx=4)
        self.btn_run_now = self._make_button(
            act_frame, "Publish Story Now", self._on_run_now, variant="primary"
        )
        self.btn_run_now.pack(side="left", padx=4)
        self._make_button(
            act_frame, "IG Login", self._on_interactive_login, variant="secondary"
        ).pack(side="left", padx=4)
        self._make_button(
            act_frame, "SessionID", self._on_sessionid_login, variant="secondary"
        ).pack(side="left", padx=4)
        self._make_button(
            act_frame, "Test Telegram", self._on_test_telegram, variant="secondary"
        ).pack(side="left", padx=(4, 0))

        # Stacked Tab Container
        self.tab_container = tk.Frame(self.root, bg=BG_CANVAS)
        self.tab_container.pack(fill="both", expand=True, padx=14, pady=(0, 8))
        self._tabs: dict[str, tk.Frame] = {
            "monitor": tk.Frame(self.tab_container, bg=BG_CANVAS),
            "layout": tk.Frame(self.tab_container, bg=BG_CANVAS),
            "settings": tk.Frame(self.tab_container, bg=BG_CANVAS),
        }

        self._build_monitor_tab(self._tabs["monitor"])
        self._build_layout_tab(self._tabs["layout"])
        self._build_settings_tab(self._tabs["settings"])

        # Footer Status Line
        self.lbl_status_bar = tk.Label(
            self.root,
            text="Ready.",
            anchor="w",
            bg=BG_SURFACE,
            fg=TEXT_SECONDARY,
            font=FONT_SMALL,
            padx=14,
            pady=5,
        )
        self.lbl_status_bar.pack(fill="x", side="bottom")

        self._switch_tab("monitor")

    def _make_badge(self, parent: tk.Misc, text: str) -> tk.Label:
        lbl = tk.Label(
            parent,
            text=text,
            bg=BG_ELEVATED,
            fg=TEXT_SECONDARY,
            font=FONT_MONO,
            padx=9,
            pady=4,
            highlightbackground=BORDER_HAIRLINE,
            highlightthickness=1,
        )
        lbl.pack(side="left", padx=(6, 0))
        return lbl

    def _switch_tab(self, tab_id: str) -> None:
        for tid, frame in self._tabs.items():
            frame.pack_forget()
            btn = self._tab_buttons[tid]
            if tid == tab_id:
                btn.configure(bg=ACCENT, fg=ACCENT_TEXT)
            else:
                btn.configure(bg=BG_ELEVATED, fg=TEXT_PRIMARY)
        self._tabs[tab_id].pack(fill="both", expand=True)

    # ------------------------------------------------------------------
    # Tab 1: Monitor, Recent Stories & Live Events
    # ------------------------------------------------------------------
    def _build_monitor_tab(self, parent: tk.Frame) -> None:
        top_pane = tk.Frame(parent, bg=BG_CANVAS)
        top_pane.pack(fill="both", expand=True)
        top_pane.columnconfigure(0, weight=3)
        top_pane.columnconfigure(1, weight=2)
        top_pane.rowconfigure(0, weight=1)

        left_col = tk.Frame(top_pane, bg=BG_CANVAS)
        left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        # Upcoming Jobs Card
        jobs_card = self._make_card(left_col, "Upcoming Scheduled Jobs (Asia/Tehran)")
        jobs_card.pack(fill="x", pady=(0, 8))
        jobs_inner = tk.Frame(jobs_card, bg=BG_SURFACE)
        jobs_inner.pack(fill="x", padx=14, pady=10)
        self.lbl_jobs = tk.Label(
            jobs_inner,
            text="Loading...",
            justify="left",
            anchor="w",
            bg=BG_SURFACE,
            fg=TEXT_SECONDARY,
            font=FONT_MONO,
        )
        self.lbl_jobs.pack(side="left", fill="x", expand=True)
        self._make_button(
            jobs_inner, "Re-plan Today", self._on_replan_today, variant="secondary"
        ).pack(side="right")

        # Recent Stories Table Card
        slots_card = self._make_card(left_col, "Recent Stories & Slot History (SQLite)")
        slots_card.pack(fill="both", expand=True, pady=(0, 8))
        cols = ("date", "base", "scheduled", "status", "price", "media_id", "error")
        tree_wrap = tk.Frame(slots_card, bg=BG_SURFACE)
        tree_wrap.pack(fill="both", expand=True, padx=12, pady=(8, 4))

        self.slots_tree = ttk.Treeview(
            tree_wrap,
            columns=cols,
            show="headings",
            style="Swiss.Treeview",
            height=9,
        )
        headings = {
            "date": ("Date", 88),
            "base": ("Slot", 72),
            "scheduled": ("Scheduled", 136),
            "status": ("Status", 88),
            "price": ("BTC Price", 170),
            "media_id": ("Media ID", 130),
            "error": ("Details / Error", 200),
        }
        for col_id, (heading, width) in headings.items():
            self.slots_tree.heading(col_id, text=heading)
            self.slots_tree.column(col_id, width=width, anchor="w")

        vsb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.slots_tree.yview)
        self.slots_tree.configure(yscrollcommand=vsb.set)
        self.slots_tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.slots_tree.bind("<Double-1>", self._on_slot_double_click)

        slots_foot = tk.Frame(slots_card, bg=BG_SURFACE)
        slots_foot.pack(fill="x", padx=12, pady=(0, 8))
        tk.Label(
            slots_foot,
            text="Double-click a row to inspect full details/error.",
            bg=BG_SURFACE,
            fg=TEXT_MUTED,
            font=FONT_SMALL,
        ).pack(side="left")
        self._make_button(slots_foot, "Refresh", self._refresh_slots, variant="secondary").pack(
            side="right"
        )

        # Right column: Live Story Preview
        preview_card = self._make_card(top_pane, "Story Render Preview")
        preview_card.grid(row=0, column=1, sticky="nsew", pady=(0, 8))
        self.lbl_preview_meta = tk.Label(
            preview_card,
            text="Click 'Test Render' to fetch live BTC prices and preview the JPEG.",
            bg=BG_SURFACE,
            fg=TEXT_SECONDARY,
            font=FONT_MONO,
            wraplength=420,
            justify="left",
        )
        self.lbl_preview_meta.pack(fill="x", padx=14, pady=(8, 4))
        self.lbl_preview_img = tk.Label(
            preview_card,
            text="No preview rendered yet.",
            bg="#050608",
            fg=TEXT_MUTED,
            font=FONT_UI,
            highlightbackground=BORDER_HAIRLINE,
            highlightthickness=1,
        )
        self.lbl_preview_img.pack(fill="both", expand=True, padx=14, pady=(4, 12))

        # Bottom: Live Event Console
        log_card = self._make_card(parent, "Live Event Log (Real-Time Activity)")
        log_card.pack(fill="both", expand=False)
        log_ctrl = tk.Frame(log_card, bg=BG_SURFACE)
        log_ctrl.pack(fill="x", padx=12, pady=(6, 4))
        tk.Label(log_ctrl, text="Min Level:", bg=BG_SURFACE, fg=TEXT_SECONDARY, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        self.var_log_filter = tk.StringVar(value="ALL")
        cmb = ttk.Combobox(
            log_ctrl,
            textvariable=self.var_log_filter,
            values=["ALL", "INFO", "WARNING", "ERROR"],
            state="readonly",
            width=10,
            style="Swiss.TCombobox",
        )
        cmb.pack(side="left")
        cmb.bind("<<ComboboxSelected>>", lambda _e: self._render_log_box())

        self.var_autoscroll = tk.BooleanVar(value=True)
        tk.Checkbutton(
            log_ctrl,
            text="Auto-scroll",
            variable=self.var_autoscroll,
            bg=BG_SURFACE,
            fg=TEXT_SECONDARY,
            selectcolor=BG_ELEVATED,
            activebackground=BG_SURFACE,
            activeforeground=TEXT_PRIMARY,
            font=FONT_SMALL,
        ).pack(side="left", padx=12)

        self._make_button(
            log_ctrl, "Clear View", self._clear_log_view, variant="secondary", padx=9, pady=3
        ).pack(side="right")
        self._make_button(
            log_ctrl,
            "Send Logs to Telegram",
            self._on_send_logs_telegram,
            variant="secondary",
            padx=9,
            pady=3,
        ).pack(side="right", padx=(0, 6))

        log_wrap = tk.Frame(log_card, bg=BG_SURFACE)
        log_wrap.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        self.log_text = tk.Text(
            log_wrap,
            height=9,
            bg="#050608",
            fg=TEXT_PRIMARY,
            font=FONT_MONO,
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER_HAIRLINE,
            state="disabled",
            wrap="word",
        )
        log_vsb = ttk.Scrollbar(log_wrap, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_vsb.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        log_vsb.pack(side="right", fill="y")

        self.log_text.tag_configure("INFO", foreground="#E4E4E7")
        self.log_text.tag_configure("WARNING", foreground=ACCENT)
        self.log_text.tag_configure("ERROR", foreground="#F87171")
        self.log_text.tag_configure("CRITICAL", foreground="#EF4444")
        self.log_text.tag_configure("DEBUG", foreground=TEXT_MUTED)

    # ------------------------------------------------------------------
    # Tab 2: Visual Layout & Font Settings
    # ------------------------------------------------------------------
    def _build_layout_tab(self, parent: tk.Frame) -> None:
        container = tk.Frame(parent, bg=BG_CANVAS)
        container.pack(fill="both", expand=True)
        container.columnconfigure(0, weight=0)
        container.columnconfigure(1, weight=1)
        container.rowconfigure(0, weight=1)

        # Left: Interactive Canvas
        canvas_card = self._make_card(container, "Interactive Template Coordinate Placer")
        canvas_card.grid(row=0, column=0, sticky="ns", padx=(0, 10))

        layer_bar = tk.Frame(canvas_card, bg=BG_SURFACE)
        layer_bar.pack(fill="x", padx=12, pady=(8, 6))
        self._layer_btns: dict[str, tk.Button] = {}
        for lkey, label in (
            ("usd_price", "USD Price"),
            ("irt_price", "IRT Price"),
            ("datetime_text", "Date/Time"),
        ):
            b = self._make_button(
                layer_bar,
                label,
                command=lambda k=lkey: self._select_layer(k),
                variant="secondary",
                padx=10,
                pady=4,
            )
            b.pack(side="left", padx=(0, 6))
            self._layer_btns[lkey] = b

        self.lbl_tpl_dims = tk.Label(
            layer_bar, text="1080x1920", bg=BG_SURFACE, fg=TEXT_MUTED, font=FONT_MONO
        )
        self.lbl_tpl_dims.pack(side="right")

        self.layout_canvas = tk.Canvas(
            canvas_card,
            width=360,
            height=480,
            bg="#050608",
            highlightthickness=1,
            highlightbackground=BORDER_HAIRLINE,
            cursor="crosshair",
        )
        self.layout_canvas.pack(padx=12, pady=4)
        self.layout_canvas.bind("<Button-1>", self._on_canvas_press)
        self.layout_canvas.bind("<B1-Motion>", self._on_canvas_drag)
        self.layout_canvas.bind("<ButtonRelease-1>", self._on_canvas_release)

        tk.Label(
            canvas_card,
            text="Click a rendered overlay to select it, or drag to position (left_x, center_y) live.",
            bg=BG_SURFACE,
            fg=TEXT_MUTED,
            font=FONT_SMALL,
        ).pack(padx=12, pady=(4, 6))

        file_btns = tk.Frame(canvas_card, bg=BG_SURFACE)
        file_btns.pack(fill="x", padx=12, pady=(0, 12))
        self._make_button(
            file_btns, "Import Template...", self._on_import_template, variant="secondary"
        ).pack(side="left", padx=(0, 6))
        self._make_button(
            file_btns, "Import Font...", self._on_import_font, variant="secondary"
        ).pack(side="left", padx=(0, 6))
        self._make_button(
            file_btns, "Live Prices", self._on_fetch_live_prices, variant="secondary"
        ).pack(side="left")

        # Right: Scrollable / Structured Layout Controls
        right_col = tk.Frame(container, bg=BG_CANVAS)
        right_col.grid(row=0, column=1, sticky="nsew")

        gen_card = self._make_card(right_col, "Global Render & Dual-Font Settings")
        gen_card.pack(fill="x", pady=(0, 8))
        gen_grid = tk.Frame(gen_card, bg=BG_SURFACE)
        gen_grid.pack(fill="x", padx=14, pady=10)

        self.var_price_mode = tk.StringVar()
        self.var_aspect_ratio = tk.StringVar()
        self.var_jpeg_quality = tk.StringVar()
        self.var_tpl_path = tk.StringVar()
        self.var_en_font_global = tk.StringVar()
        self.var_fa_font_global = tk.StringVar()

        self._add_labeled_combo(gen_grid, 0, 0, "price_mode", self.var_price_mode, ["both", "usd", "irt"])
        self._add_labeled_combo(
            gen_grid, 0, 1, "target_aspect_ratio", self.var_aspect_ratio, ["original", "9:16", "4:5", "1:1"]
        )
        self._add_labeled_entry(gen_grid, 0, 2, "jpeg_quality (50-100)", self.var_jpeg_quality, width=10)
        self._add_labeled_entry(gen_grid, 1, 0, "template_path", self.var_tpl_path, width=26)

        fonts = self.controller.list_available_fonts()
        self._font_combos: list[ttk.Combobox] = []
        c_en = self._add_labeled_combo(gen_grid, 1, 1, "Default EN Font", self.var_en_font_global, fonts, width=26)
        c_fa = self._add_labeled_combo(gen_grid, 1, 2, "Default FA Font", self.var_fa_font_global, fonts, width=26)
        self._font_combos.extend([c_en, c_fa])

        for var in (
            self.var_price_mode,
            self.var_aspect_ratio,
            self.var_en_font_global,
            self.var_fa_font_global,
        ):
            var.trace_add("write", lambda *_a: self._schedule_canvas_render(40))

        # 3 Layer Cards side by side
        layers_row = tk.Frame(right_col, bg=BG_CANVAS)
        layers_row.pack(fill="both", expand=True)
        for col_idx in range(3):
            layers_row.columnconfigure(col_idx, weight=1)

        self.layer_vars: dict[str, dict[str, tk.Variable]] = {}
        self._build_layer_card(layers_row, 0, "usd_price", "USD Price (usd_price)")
        self._build_layer_card(layers_row, 1, "irt_price", "IRT/IRR Price (irt_price)")
        self._build_layer_card(layers_row, 2, "datetime_text", "Date & Time (datetime_text)")

        save_bar = tk.Frame(right_col, bg=BG_CANVAS)
        save_bar.pack(fill="x", pady=(8, 0))
        self._make_button(
            save_bar,
            "Save & Test Render",
            lambda: self._save_config_from_ui(and_preview=True),
            variant="primary",
            padx=16,
            pady=8,
        ).pack(side="right")
        self._make_button(
            save_bar,
            "Save Layout Only",
            lambda: self._save_config_from_ui(and_preview=False),
            variant="secondary",
            padx=14,
            pady=8,
        ).pack(side="right", padx=(0, 8))

        self._select_layer("usd_price")

    def _build_layer_card(
        self, parent: tk.Frame, col: int, key: str, title: str
    ) -> None:
        card = self._make_card(parent, title)
        card.grid(row=0, column=col, sticky="nsew", padx=(0 if col == 0 else 6, 0))
        body = tk.Frame(card, bg=BG_SURFACE)
        body.pack(fill="both", expand=True, padx=12, pady=8)

        v: dict[str, tk.Variable] = {
            "left_x": tk.StringVar(),
            "center_y": tk.StringVar(),
            "font_size": tk.StringVar(),
            "color": tk.StringVar(),
            "en_font": tk.StringVar(),
            "fa_font": tk.StringVar(),
            "prefix": tk.StringVar(),
            "suffix": tk.StringVar(),
            "persian_digits": tk.BooleanVar(),
            "is_rtl": tk.BooleanVar(),
        }
        if key == "datetime_text":
            v["enabled"] = tk.BooleanVar(value=True)
            v["format"] = tk.StringVar()
            v["time_format"] = tk.StringVar()
            v["jalali_date_format"] = tk.StringVar()
        self.layer_vars[key] = v

        row = 0
        if key == "datetime_text":
            tk.Checkbutton(
                body,
                text="Show on Story",
                variable=v["enabled"],
                bg=BG_SURFACE,
                fg=TEXT_PRIMARY,
                selectcolor=BG_ELEVATED,
                activebackground=BG_SURFACE,
                font=FONT_SMALL,
            ).grid(row=row, column=0, columnspan=2, sticky="w", pady=(0, 6))
            row += 1

        for lbl, vkey in (("left_x", "left_x"), ("center_y", "center_y"), ("font_size", "font_size")):
            tk.Label(body, text=lbl, bg=BG_SURFACE, fg=TEXT_SECONDARY, font=FONT_SMALL).grid(
                row=row, column=0, sticky="w", pady=3
            )
            ent = self._make_entry(body, width=14)
            ent.configure(textvariable=v[vkey])
            ent.grid(row=row, column=1, sticky="ew", pady=3)
            if vkey in ("left_x", "center_y"):
                v[vkey].trace_add("write", lambda *_a: self._on_coord_var_changed())
            else:
                v[vkey].trace_add("write", lambda *_a: self._schedule_canvas_render(50))
            row += 1

        # Color + native Windows Color Picker
        tk.Label(body, text="color", bg=BG_SURFACE, fg=TEXT_SECONDARY, font=FONT_SMALL).grid(
            row=row, column=0, sticky="w", pady=3
        )
        c_wrap = tk.Frame(body, bg=BG_SURFACE)
        c_wrap.grid(row=row, column=1, sticky="ew", pady=3)
        ent_c = self._make_entry(c_wrap, width=10)
        ent_c.configure(textvariable=v["color"])
        ent_c.pack(side="left", fill="x", expand=True)
        self._make_button(
            c_wrap,
            "Pick",
            command=lambda var=v["color"]: self._pick_color(var),
            variant="secondary",
            padx=8,
            pady=2,
        ).pack(side="right", padx=(4, 0))
        v["color"].trace_add("write", lambda *_a: self._schedule_canvas_render(50))
        row += 1

        fonts = [""] + self.controller.list_available_fonts()
        for lbl, vkey in (("EN font", "en_font"), ("FA font", "fa_font")):
            tk.Label(body, text=lbl, bg=BG_SURFACE, fg=TEXT_SECONDARY, font=FONT_SMALL).grid(
                row=row, column=0, sticky="w", pady=3
            )
            cmb = ttk.Combobox(
                body, textvariable=v[vkey], values=fonts, width=20, style="Swiss.TCombobox"
            )
            cmb.grid(row=row, column=1, sticky="ew", pady=3)
            self._font_combos.append(cmb)
            v[vkey].trace_add("write", lambda *_a: self._schedule_canvas_render(40))
            row += 1

        if key == "datetime_text":
            v["enabled"].trace_add("write", lambda *_a: self._schedule_canvas_render(30))
            for lbl, vkey in (
                ("format", "format"),
                ("time_format", "time_format"),
                ("jalali_fmt", "jalali_date_format"),
            ):
                tk.Label(body, text=lbl, bg=BG_SURFACE, fg=TEXT_SECONDARY, font=FONT_SMALL).grid(
                    row=row, column=0, sticky="w", pady=3
                )
                ent = self._make_entry(body, width=16)
                ent.configure(textvariable=v[vkey])
                ent.grid(row=row, column=1, sticky="ew", pady=3)
                v[vkey].trace_add("write", lambda *_a: self._schedule_canvas_render(60))
                row += 1
        else:
            for lbl, vkey in (("prefix", "prefix"), ("suffix", "suffix")):
                tk.Label(body, text=lbl, bg=BG_SURFACE, fg=TEXT_SECONDARY, font=FONT_SMALL).grid(
                    row=row, column=0, sticky="w", pady=3
                )
                ent = self._make_entry(body, width=16)
                ent.configure(textvariable=v[vkey])
                ent.grid(row=row, column=1, sticky="ew", pady=3)
                v[vkey].trace_add("write", lambda *_a: self._schedule_canvas_render(60))
                row += 1

        v["persian_digits"].trace_add("write", lambda *_a: self._schedule_canvas_render(30))
        v["is_rtl"].trace_add("write", lambda *_a: self._schedule_canvas_render(30))

        chk_row = tk.Frame(body, bg=BG_SURFACE)
        chk_row.grid(row=row, column=0, columnspan=2, sticky="w", pady=(6, 0))
        tk.Checkbutton(
            chk_row,
            text="Persian digits",
            variable=v["persian_digits"],
            bg=BG_SURFACE,
            fg=TEXT_SECONDARY,
            selectcolor=BG_ELEVATED,
            activebackground=BG_SURFACE,
            font=FONT_SMALL,
        ).pack(side="left", padx=(0, 8))
        tk.Checkbutton(
            chk_row,
            text="RTL",
            variable=v["is_rtl"],
            bg=BG_SURFACE,
            fg=TEXT_SECONDARY,
            selectcolor=BG_ELEVATED,
            activebackground=BG_SURFACE,
            font=FONT_SMALL,
        ).pack(side="left")
        body.columnconfigure(1, weight=1)

    # ------------------------------------------------------------------
    # Tab 3: Schedule, Price Sources & .env Credentials
    # ------------------------------------------------------------------
    def _build_settings_tab(self, parent: tk.Frame) -> None:
        top = tk.Frame(parent, bg=BG_CANVAS)
        top.pack(fill="both", expand=True)
        top.columnconfigure(0, weight=1)
        top.columnconfigure(1, weight=1)

        # Scheduler & IG Behavior
        sch_card = self._make_card(top, "Scheduler, Proxy & Warm-Up")
        sch_card.grid(row=0, column=0, sticky="nsew", padx=(0, 8), pady=(0, 8))
        sg = tk.Frame(sch_card, bg=BG_SURFACE)
        sg.pack(fill="x", padx=14, pady=10)

        self.var_base_hours = tk.StringVar()
        self.var_timezone = tk.StringVar()
        self.var_jitter_min = tk.StringVar()
        self.var_jitter_max = tk.StringVar()
        self.var_plan_hour = tk.StringVar()
        self.var_plan_min = tk.StringVar()
        self.var_catchup = tk.StringVar()
        self.var_log_level = tk.StringVar()
        self.var_warmup_count = tk.StringVar()
        self.var_warmup_min = tk.StringVar()
        self.var_warmup_max = tk.StringVar()
        self.var_proxy_enabled = tk.BooleanVar()
        self.var_replan_on_save = tk.BooleanVar(value=True)
        self.var_tg_alerts_enabled = tk.BooleanVar(value=True)
        self.var_tg_min_level = tk.StringVar(value="ERROR")
        self.var_tg_cooldown = tk.StringVar(value="60")

        self._add_labeled_entry(sg, 0, 0, "base_hours (comma sep)", self.var_base_hours, width=22)
        self._add_labeled_entry(sg, 0, 1, "timezone", self.var_timezone, width=20)
        self._add_labeled_entry(sg, 1, 0, "jitter_min (minutes)", self.var_jitter_min, width=12)
        self._add_labeled_entry(sg, 1, 1, "jitter_max (minutes)", self.var_jitter_max, width=12)
        self._add_labeled_entry(sg, 2, 0, "daily_plan_hour", self.var_plan_hour, width=12)
        self._add_labeled_entry(sg, 2, 1, "daily_plan_minute", self.var_plan_min, width=12)
        self._add_labeled_entry(sg, 3, 0, "catch_up_window_minutes", self.var_catchup, width=12)
        self._add_labeled_combo(sg, 3, 1, "logging.level", self.var_log_level, ["DEBUG", "INFO", "WARNING", "ERROR"])
        self._add_labeled_entry(sg, 4, 0, "warmup_actions_count (1-2)", self.var_warmup_count, width=12)
        self._add_labeled_entry(sg, 4, 1, "warmup_min_delay_seconds", self.var_warmup_min, width=12)
        self._add_labeled_entry(sg, 5, 0, "warmup_max_delay_seconds", self.var_warmup_max, width=12)
        self._add_labeled_combo(sg, 6, 0, "telegram.min_log_level", self.var_tg_min_level, ["WARNING", "ERROR", "CRITICAL"])
        self._add_labeled_entry(sg, 6, 1, "telegram.cooldown_seconds", self.var_tg_cooldown, width=12)

        chk = tk.Frame(sg, bg=BG_SURFACE)
        chk.grid(row=5, column=1, sticky="w", pady=(14, 0))
        tk.Checkbutton(
            chk,
            text="Enable Proxy (proxy.enabled)",
            variable=self.var_proxy_enabled,
            bg=BG_SURFACE,
            fg=TEXT_PRIMARY,
            selectcolor=BG_ELEVATED,
            activebackground=BG_SURFACE,
            font=FONT_SMALL,
        ).pack(anchor="w")
        tk.Checkbutton(
            chk,
            text="Auto-forward error logs to Telegram",
            variable=self.var_tg_alerts_enabled,
            bg=BG_SURFACE,
            fg=TEXT_PRIMARY,
            selectcolor=BG_ELEVATED,
            activebackground=BG_SURFACE,
            font=FONT_SMALL,
        ).pack(anchor="w")
        tk.Checkbutton(
            chk,
            text="Re-plan today's PENDING slots on save",
            variable=self.var_replan_on_save,
            bg=BG_SURFACE,
            fg=TEXT_SECONDARY,
            selectcolor=BG_ELEVATED,
            activebackground=BG_SURFACE,
            font=FONT_SMALL,
        ).pack(anchor="w")

        # Price Formatting & Bounds
        pr_card = self._make_card(top, "Price Sources & Formatting (USD / IRT)")
        pr_card.grid(row=0, column=1, sticky="nsew", pady=(0, 8))
        pg = tk.Frame(pr_card, bg=BG_SURFACE)
        pg.pack(fill="x", padx=14, pady=10)

        self.var_cur_sym = tk.StringVar()
        self.var_dec_usd = tk.StringVar()
        self.var_irt_unit = tk.StringVar()
        self.var_dec_irt = tk.StringVar()
        self.var_irt_prefix = tk.StringVar()
        self.var_irt_suffix = tk.StringVar()
        self.var_min_usd = tk.StringVar()
        self.var_max_usd = tk.StringVar()
        self.var_min_irt = tk.StringVar()
        self.var_max_irt = tk.StringVar()
        self.var_timeout = tk.StringVar()
        self.var_retries = tk.StringVar()
        self.var_backoff = tk.StringVar()
        self.var_irt_persian = tk.BooleanVar()

        self._add_labeled_entry(pg, 0, 0, "USD currency_symbol", self.var_cur_sym, width=12)
        self._add_labeled_entry(pg, 0, 1, "USD decimal_places", self.var_dec_usd, width=12)
        self._add_labeled_combo(pg, 1, 0, "irt_unit", self.var_irt_unit, ["irt", "irr"])
        self._add_labeled_entry(pg, 1, 1, "IRT decimal_places", self.var_dec_irt, width=12)
        self._add_labeled_entry(pg, 2, 0, "irt_prefix", self.var_irt_prefix, width=16)
        self._add_labeled_entry(pg, 2, 1, "irt_suffix", self.var_irt_suffix, width=16)
        self._add_labeled_entry(pg, 3, 0, "min_valid_usd", self.var_min_usd, width=16)
        self._add_labeled_entry(pg, 3, 1, "max_valid_usd", self.var_max_usd, width=16)
        self._add_labeled_entry(pg, 4, 0, "min_valid_irt", self.var_min_irt, width=16)
        self._add_labeled_entry(pg, 4, 1, "max_valid_irt", self.var_max_irt, width=16)
        self._add_labeled_entry(pg, 5, 0, "request_timeout_seconds", self.var_timeout, width=12)
        self._add_labeled_entry(pg, 5, 1, "max_retries / backoff", self.var_retries, width=12)

        tk.Checkbutton(
            pg,
            text="Default Persian digits on IRT/IRR price",
            variable=self.var_irt_persian,
            bg=BG_SURFACE,
            fg=TEXT_PRIMARY,
            selectcolor=BG_ELEVATED,
            activebackground=BG_SURFACE,
            font=FONT_SMALL,
        ).grid(row=6, column=0, columnspan=2, sticky="w", pady=(8, 0))

        self._make_button(
            pr_card,
            "Save Config (config.json)",
            lambda: self._save_config_from_ui(and_preview=False),
            variant="primary",
        ).pack(anchor="e", padx=14, pady=(0, 12))

        # .env Credentials Card
        env_card = self._make_card(parent, "Credentials & Secrets (.env)")
        env_card.pack(fill="x")
        eg = tk.Frame(env_card, bg=BG_SURFACE)
        eg.pack(fill="x", padx=14, pady=10)

        self.var_env_user = tk.StringVar()
        self.var_env_pass = tk.StringVar()
        self.var_env_2fa_secret = tk.StringVar()
        self.var_env_proxy = tk.StringVar()
        self.var_env_tg_token = tk.StringVar()
        self.var_env_tg_chat = tk.StringVar()
        self.var_env_clear_proxy = tk.BooleanVar()

        self._add_labeled_entry(eg, 0, 0, "IG_USERNAME", self.var_env_user, width=28)
        self._add_labeled_entry(eg, 0, 1, "IG_PASSWORD (blank = keep existing)", self.var_env_pass, width=28, show="*")
        self._add_labeled_entry(eg, 0, 2, "PROXY_URL (http:// or socks5://)", self.var_env_proxy, width=32)
        self._add_labeled_entry(eg, 1, 0, "TELEGRAM_ADMIN_CHAT_ID", self.var_env_tg_chat, width=28)
        self._add_labeled_entry(eg, 1, 1, "TELEGRAM_BOT_TOKEN (blank = keep)", self.var_env_tg_token, width=28, show="*")
        self._add_labeled_entry(eg, 1, 2, "IG_2FA_SECRET (optional TOTP key)", self.var_env_2fa_secret, width=28, show="*")

        env_actions = tk.Frame(eg, bg=BG_SURFACE)
        env_actions.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(10, 0))
        tk.Checkbutton(
            env_actions,
            text="Clear PROXY_URL",
            variable=self.var_env_clear_proxy,
            bg=BG_SURFACE,
            fg=TEXT_SECONDARY,
            selectcolor=BG_ELEVATED,
            activebackground=BG_SURFACE,
            font=FONT_SMALL,
        ).pack(side="left")
        self._make_button(
            env_actions, "Save .env & Reload", self._on_save_env, variant="success"
        ).pack(side="right")
        self._make_button(
            env_actions,
            "Test Error Alert",
            self._on_test_error_telegram,
            variant="secondary",
        ).pack(side="right", padx=(0, 6))

    def _add_labeled_entry(
        self,
        parent: tk.Frame,
        row: int,
        col: int,
        label: str,
        var: tk.StringVar,
        width: int = 20,
        show: str = "",
    ) -> tk.Entry:
        cell = tk.Frame(parent, bg=BG_SURFACE)
        cell.grid(row=row, column=col, sticky="ew", padx=6, pady=4)
        parent.columnconfigure(col, weight=1)
        tk.Label(cell, text=label, bg=BG_SURFACE, fg=TEXT_SECONDARY, font=FONT_SMALL).pack(
            anchor="w", pady=(0, 2)
        )
        ent = self._make_entry(cell, width=width, show=show)
        ent.configure(textvariable=var)
        ent.pack(fill="x")
        return ent

    def _add_labeled_combo(
        self,
        parent: tk.Frame,
        row: int,
        col: int,
        label: str,
        var: tk.StringVar,
        values: list[str],
        width: int = 18,
    ) -> ttk.Combobox:
        cell = tk.Frame(parent, bg=BG_SURFACE)
        cell.grid(row=row, column=col, sticky="ew", padx=6, pady=4)
        parent.columnconfigure(col, weight=1)
        tk.Label(cell, text=label, bg=BG_SURFACE, fg=TEXT_SECONDARY, font=FONT_SMALL).pack(
            anchor="w", pady=(0, 2)
        )
        cmb = ttk.Combobox(
            cell, textvariable=var, values=values, width=width, style="Swiss.TCombobox"
        )
        cmb.pack(fill="x")
        return cmb

    # ------------------------------------------------------------------
    # Data Binding & Canvas Interactions
    # ------------------------------------------------------------------
    def _populate_config_fields(self, cfg: dict[str, Any]) -> None:
        self._populating_fields = True
        try:
            self._populate_config_fields_inner(cfg)
        finally:
            self._populating_fields = False
        self._render_live_canvas()

    def _populate_config_fields_inner(self, cfg: dict[str, Any]) -> None:
        self._raw_config = json.loads(json.dumps(cfg))
        self.var_price_mode.set(cfg.get("price_mode", "both"))
        self.var_timezone.set(cfg.get("timezone", "Asia/Tehran"))

        sch = cfg.get("scheduler", {})
        self.var_base_hours.set(", ".join(sch.get("base_hours", [])))
        self.var_jitter_min.set(str(sch.get("jitter_minutes_min", -30)))
        self.var_jitter_max.set(str(sch.get("jitter_minutes_max", 30)))
        self.var_plan_hour.set(str(sch.get("daily_plan_hour", 0)))
        self.var_plan_min.set(str(sch.get("daily_plan_minute", 5)))
        self.var_catchup.set(str(sch.get("catch_up_window_minutes", 45)))
        self.var_proxy_enabled.set(bool(cfg.get("proxy", {}).get("enabled", False)))
        self.var_log_level.set(str(cfg.get("logging", {}).get("level", "INFO")))

        tg = cfg.get("telegram", {})
        self.var_tg_alerts_enabled.set(bool(tg.get("error_alerts_enabled", True)))
        self.var_tg_min_level.set(str(tg.get("min_log_level", "ERROR")).upper())
        self.var_tg_cooldown.set(str(tg.get("cooldown_seconds", 60)))

        ig = cfg.get("instagram", {})
        self.var_warmup_count.set(str(ig.get("warmup_actions_count", 2)))
        self.var_warmup_min.set(str(ig.get("warmup_min_delay_seconds", 4.0)))
        self.var_warmup_max.set(str(ig.get("warmup_max_delay_seconds", 12.0)))

        pr = cfg.get("price", {})
        self.var_cur_sym.set(str(pr.get("currency_symbol", "$")))
        self.var_dec_usd.set(str(pr.get("decimal_places", 0)))
        self.var_irt_unit.set(str(pr.get("irt_unit", "irt")))
        self.var_dec_irt.set(str(pr.get("irt_decimal_places", 0)))
        self.var_irt_prefix.set(str(pr.get("irt_prefix", "")))
        self.var_irt_suffix.set(str(pr.get("irt_suffix", " تومان")))
        self.var_irt_persian.set(bool(pr.get("irt_persian_digits", True)))
        self.var_min_usd.set(str(pr.get("min_valid_usd", 1000.0)))
        self.var_max_usd.set(str(pr.get("max_valid_usd", 10000000.0)))
        self.var_min_irt.set(str(pr.get("min_valid_irt", 100000000.0)))
        self.var_max_irt.set(str(pr.get("max_valid_irt", 10000000000000.0)))
        self.var_timeout.set(str(pr.get("request_timeout_seconds", 10)))
        self.var_retries.set(str(pr.get("max_retries", 3)))
        self.var_backoff.set(str(pr.get("backoff_base_seconds", 2.0)))

        img = cfg.get("image", {})
        self.var_aspect_ratio.set(str(img.get("target_aspect_ratio", "original")))
        self.var_jpeg_quality.set(str(img.get("jpeg_quality", 95)))
        self.var_tpl_path.set(str(img.get("template_path", "assets/template.png")))
        self.var_en_font_global.set(str(img.get("en_font_path", "")))
        self.var_fa_font_global.set(str(img.get("fa_font_path", "")))

        for lkey in ("usd_price", "irt_price", "datetime_text"):
            blk = img.get(lkey, {})
            v = self.layer_vars[lkey]
            v["left_x"].set(str(blk.get("left_x", 500)))
            v["center_y"].set(str(blk.get("center_y", 1570)))
            v["font_size"].set(str(blk.get("font_size", 64)))
            v["color"].set(str(blk.get("color", "#FFFFFF")))
            v["en_font"].set(str(blk.get("en_font_path", "")))
            v["fa_font"].set(str(blk.get("fa_font_path", "")))
            v["prefix"].set(str(blk.get("prefix", "")))
            v["suffix"].set(str(blk.get("suffix", "")))
            v["persian_digits"].set(bool(blk.get("persian_digits", False)))
            v["is_rtl"].set(bool(blk.get("is_rtl", lkey != "usd_price")))
            if lkey == "datetime_text":
                v["enabled"].set(bool(blk.get("enabled", True)))
                v["format"].set(str(blk.get("format", "{jalali_date} - {time}")))
                v["time_format"].set(str(blk.get("time_format", "%H:%M")))
                v["jalali_date_format"].set(str(blk.get("jalali_date_format", "%Y/%m/%d")))

    def _collect_config_from_fields(self) -> dict[str, Any]:
        cfg = json.loads(json.dumps(self._raw_config))
        cfg["price_mode"] = self.var_price_mode.get().strip()
        cfg["timezone"] = self.var_timezone.get().strip()

        sch = cfg["scheduler"]
        sch["base_hours"] = [h.strip() for h in self.var_base_hours.get().split(",") if h.strip()]
        sch["jitter_minutes_min"] = int(self.var_jitter_min.get())
        sch["jitter_minutes_max"] = int(self.var_jitter_max.get())
        sch["daily_plan_hour"] = int(self.var_plan_hour.get())
        sch["daily_plan_minute"] = int(self.var_plan_min.get())
        sch["catch_up_window_minutes"] = int(self.var_catchup.get())

        cfg["proxy"]["enabled"] = bool(self.var_proxy_enabled.get())
        cfg.setdefault("logging", {})["level"] = self.var_log_level.get().strip()
        tg = cfg.setdefault("telegram", {})
        tg["error_alerts_enabled"] = bool(self.var_tg_alerts_enabled.get())
        tg["min_log_level"] = self.var_tg_min_level.get().strip().upper() or "ERROR"
        tg["cooldown_seconds"] = max(0, int(float(self.var_tg_cooldown.get())))

        ig = cfg["instagram"]
        ig["warmup_actions_count"] = int(self.var_warmup_count.get())
        ig["warmup_min_delay_seconds"] = float(self.var_warmup_min.get())
        ig["warmup_max_delay_seconds"] = float(self.var_warmup_max.get())

        pr = cfg["price"]
        pr["currency_symbol"] = self.var_cur_sym.get()
        pr["decimal_places"] = int(self.var_dec_usd.get())
        pr["irt_unit"] = self.var_irt_unit.get().strip()
        pr["irt_decimal_places"] = int(self.var_dec_irt.get())
        pr["irt_prefix"] = self.var_irt_prefix.get()
        pr["irt_suffix"] = self.var_irt_suffix.get()
        pr["irt_persian_digits"] = bool(self.var_irt_persian.get())
        pr["min_valid_usd"] = float(self.var_min_usd.get())
        pr["max_valid_usd"] = float(self.var_max_usd.get())
        pr["min_valid_irt"] = float(self.var_min_irt.get())
        pr["max_valid_irt"] = float(self.var_max_irt.get())
        pr["request_timeout_seconds"] = int(self.var_timeout.get())
        pr["max_retries"] = int(self.var_retries.get())

        img = cfg["image"]
        img["target_aspect_ratio"] = self.var_aspect_ratio.get().strip()
        img["jpeg_quality"] = int(self.var_jpeg_quality.get())
        img["template_path"] = self.var_tpl_path.get().strip()
        img["en_font_path"] = self.var_en_font_global.get().strip()
        img["fa_font_path"] = self.var_fa_font_global.get().strip()

        for lkey in ("usd_price", "irt_price", "datetime_text"):
            blk = img.setdefault(lkey, {})
            v = self.layer_vars[lkey]
            blk["left_x"] = int(float(v["left_x"].get()))
            blk["center_y"] = int(float(v["center_y"].get()))
            blk["font_size"] = int(float(v["font_size"].get()))
            blk["color"] = str(v["color"].get()).strip()
            blk["persian_digits"] = bool(v["persian_digits"].get())
            blk["is_rtl"] = bool(v["is_rtl"].get())
            en_f = str(v["en_font"].get()).strip()
            fa_f = str(v["fa_font"].get()).strip()
            if en_f:
                blk["en_font_path"] = en_f
            else:
                blk.pop("en_font_path", None)
            if fa_f:
                blk["fa_font_path"] = fa_f
            else:
                blk.pop("fa_font_path", None)

            if lkey == "datetime_text":
                blk["enabled"] = bool(v["enabled"].get())
                blk["format"] = str(v["format"].get())
                blk["time_format"] = str(v["time_format"].get())
                blk["jalali_date_format"] = str(v["jalali_date_format"].get())
            else:
                blk["prefix"] = str(v["prefix"].get())
                blk["suffix"] = str(v["suffix"].get())

        return cfg

    def _populate_env_fields(self) -> None:
        env = self.controller.get_env_masked()
        self.var_env_user.set(env.get("ig_username", ""))
        self.var_env_tg_chat.set(env.get("telegram_admin_chat_id", ""))
        self.var_env_proxy.set("")
        self.var_env_pass.set("")
        self.var_env_2fa_secret.set("")
        self.var_env_tg_token.set("")
        self.var_env_clear_proxy.set(False)

    def _pick_color(self, target_var: tk.Variable) -> None:
        initial = str(target_var.get() or "#FFFFFF")
        chosen = colorchooser.askcolor(color=initial, parent=self.root, title="Select Text Color")
        if chosen and chosen[1]:
            target_var.set(chosen[1].upper())
            self._render_live_canvas()

    def _select_layer(self, layer_key: str) -> None:
        self._selected_layer = layer_key
        for k, btn in self._layer_btns.items():
            if k == layer_key:
                btn.configure(bg=ACCENT, fg=ACCENT_TEXT)
            else:
                btn.configure(bg=BG_ELEVATED, fg=TEXT_PRIMARY)
        self._render_live_canvas()

    def _load_template_canvas(self) -> None:
        self._template_info = self.controller.get_template_info()
        w = self._template_info["width"]
        h = self._template_info["height"]
        self.lbl_tpl_dims.configure(text=f"{w}x{h}")

        max_w, max_h = 360, 500
        scale = min(max_w / w, max_h / h)
        disp_w, disp_h = max(120, round(w * scale)), max(120, round(h * scale))
        self._canvas_scale = scale
        self._canvas_size = (disp_w, disp_h)
        self.layout_canvas.configure(width=disp_w, height=disp_h)

        tpl_path = Path(self._template_info["path"])
        if tpl_path.is_file():
            with Image.open(tpl_path) as img:
                self._base_tpl_rgba = img.convert("RGBA")
        else:
            self._base_tpl_rgba = None
            self._tpl_photo = None

        self._render_live_canvas()

    def _schedule_canvas_render(self, delay_ms: int = 50) -> None:
        if self._populating_fields or not hasattr(self, "layout_canvas"):
            return
        if self._render_after_id is not None:
            with suppress(tk.TclError):
                self.root.after_cancel(self._render_after_id)
            self._render_after_id = None
        self._render_after_id = self.root.after(delay_ms, self._flush_scheduled_render)

    def _flush_scheduled_render(self) -> None:
        self._render_after_id = None
        self._render_live_canvas()

    def _on_coord_var_changed(self) -> None:
        if self._populating_fields or not hasattr(self, "layout_canvas"):
            return
        self._render_live_canvas()

    def _collect_image_preview_config(self) -> tuple[str, dict[str, Any]]:
        price_mode = self.var_price_mode.get().strip().lower()
        if price_mode not in ("usd", "irt", "both"):
            price_mode = "both"

        img = json.loads(json.dumps(self._raw_config.get("image", {})))
        aspect = self.var_aspect_ratio.get().strip() or "original"
        if aspect in ("original", "9:16", "4:5", "1:1"):
            img["target_aspect_ratio"] = aspect
        tpl_path = self.var_tpl_path.get().strip()
        if tpl_path:
            img["template_path"] = tpl_path
        en_global = self.var_en_font_global.get().strip()
        fa_global = self.var_fa_font_global.get().strip()
        if en_global:
            img["en_font_path"] = en_global
        if fa_global:
            img["fa_font_path"] = fa_global

        for lkey in ("usd_price", "irt_price", "datetime_text"):
            blk = img.setdefault(lkey, {})
            v = self.layer_vars[lkey]
            blk["left_x"] = int(float(v["left_x"].get()))
            blk["center_y"] = int(float(v["center_y"].get()))
            font_sz = int(float(v["font_size"].get()))
            if font_sz < 8 or font_sz > 400:
                raise ValueError(f"font_size out of range: {font_sz}")
            blk["font_size"] = font_sz

            color = str(v["color"].get()).strip()
            if not re.match(r"^#[0-9a-fA-F]{6}$", color):
                color = "#FFFFFF"
            blk["color"] = color
            blk["persian_digits"] = bool(v["persian_digits"].get())
            blk["is_rtl"] = bool(v["is_rtl"].get())

            en_f = str(v["en_font"].get()).strip()
            fa_f = str(v["fa_font"].get()).strip()
            if en_f:
                blk["en_font_path"] = en_f
            else:
                blk.pop("en_font_path", None)
            if fa_f:
                blk["fa_font_path"] = fa_f
            else:
                blk.pop("fa_font_path", None)

            if lkey == "datetime_text":
                blk["enabled"] = bool(v["enabled"].get())
                blk["format"] = str(v["format"].get())
                blk["time_format"] = str(v["time_format"].get())
                blk["jalali_date_format"] = str(v["jalali_date_format"].get())
            else:
                blk["prefix"] = str(v["prefix"].get())
                blk["suffix"] = str(v["suffix"].get())

        full_cfg = json.loads(json.dumps(self._raw_config))
        full_cfg["price_mode"] = price_mode
        full_cfg["image"] = img
        norm = normalize_config_paths(full_cfg)
        return price_mode, norm["image"]

    def _render_live_canvas(self) -> None:
        if not hasattr(self, "layout_canvas"):
            return
        disp_w, disp_h = self._canvas_size
        preview_ok = False
        try:
            price_mode, image_cfg = self._collect_image_preview_config()
            rendered_img, boxes = (
                self.controller.orchestrator.image_generator.render_story_preview(
                    image_cfg=image_cfg,
                    price_mode=price_mode,
                    usd_price=self._sample_usd,
                    irt_price=self._sample_irt,
                    rendered_at=datetime.now(self.controller.orchestrator.tz),
                    base_canvas=self._base_tpl_rgba,
                )
            )
            self._canvas_boxes = boxes
            # Keep canvas aspect ratio synced if template/aspect ratio changed
            rw, rh = rendered_img.size
            if rw > 0 and rh > 0:
                scale = min(360 / rw, 500 / rh)
                new_dw, new_dh = max(120, round(rw * scale)), max(120, round(rh * scale))
                if (new_dw, new_dh) != self._canvas_size or abs(scale - self._canvas_scale) > 1e-6:
                    self._canvas_scale = scale
                    self._canvas_size = (new_dw, new_dh)
                    disp_w, disp_h = new_dw, new_dh
                    self.layout_canvas.configure(width=disp_w, height=disp_h)

            resample = (
                Image.Resampling.BILINEAR
                if self._dragging_canvas
                else Image.Resampling.LANCZOS
            )
            scaled_preview = rendered_img.resize((disp_w, disp_h), resample)
            self._tpl_photo = ImageTk.PhotoImage(scaled_preview)
            preview_ok = True
        except Exception:  # noqa: BLE001
            if self._base_tpl_rgba is not None and self._tpl_photo is None:
                fallback = self._base_tpl_rgba.convert("RGB").resize(
                    (disp_w, disp_h), Image.Resampling.BILINEAR
                )
                self._tpl_photo = ImageTk.PhotoImage(fallback)

        self.layout_canvas.delete("all")
        if self._tpl_photo is not None:
            self.layout_canvas.create_image(0, 0, anchor="nw", image=self._tpl_photo)

        # Draw bounding boxes & alignment guides on top of the live rendered image
        for lkey in ("usd_price", "irt_price", "datetime_text"):
            box = self._canvas_boxes.get(lkey)
            is_sel = lkey == self._selected_layer
            if box is not None:
                bx0, by0, bx1, by1 = (c * self._canvas_scale for c in box)
                self.layout_canvas.create_rectangle(
                    bx0 - 3,
                    by0 - 3,
                    bx1 + 3,
                    by1 + 3,
                    outline=ACCENT if is_sel else "#52525B",
                    width=2 if is_sel else 1,
                    dash=() if is_sel else (2, 3),
                )

            v = self.layer_vars.get(lkey)
            if not v:
                continue
            try:
                raw_x = float(v["left_x"].get())
                raw_y = float(v["center_y"].get())
            except ValueError:
                continue
            lx = raw_x * self._canvas_scale
            cy = raw_y * self._canvas_scale

            if is_sel:
                self.layout_canvas.create_line(lx, 0, lx, disp_h, fill=ACCENT, dash=(3, 3))
                self.layout_canvas.create_line(0, cy, disp_w, cy, fill=ACCENT, dash=(3, 3))

            self.layout_canvas.create_oval(
                lx - 4,
                cy - 4,
                lx + 4,
                cy + 4,
                fill=ACCENT if is_sel else BLUE,
                outline="#FFFFFF",
                width=1,
            )

            if not preview_ok:
                color = str(v["color"].get() or "#FFFFFF")
                if not re.match(r"^#[0-9a-fA-F]{6}$", color):
                    color = "#FFFFFF"
                self.layout_canvas.create_text(
                    lx + 8,
                    cy,
                    text=lkey,
                    anchor="w",
                    fill=color,
                    font=("Segoe UI", 9, "bold" if is_sel else "normal"),
                )

        # Compact coordinate badge in top-left of canvas for the active layer
        sel_v = self.layer_vars.get(self._selected_layer)
        if sel_v:
            badge_txt = f"{self._selected_layer}: ({sel_v['left_x'].get()}, {sel_v['center_y'].get()})"
            self.layout_canvas.create_rectangle(6, 6, 8 + len(badge_txt) * 6.5, 24, fill="#0A0A0C", outline=BORDER_HAIRLINE)
            self.layout_canvas.create_text(10, 15, text=badge_txt, anchor="w", fill=ACCENT, font=FONT_MONO)

    def _redraw_canvas_markers(self) -> None:
        self._render_live_canvas()

    def _on_canvas_press(self, event: tk.Event[tk.Canvas]) -> None:
        self._dragging_canvas = True
        disp_w, disp_h = self._canvas_size
        cx = max(0, min(disp_w, event.x))
        cy = max(0, min(disp_h, event.y))
        real_x = cx / self._canvas_scale
        real_y = cy / self._canvas_scale

        # Hit-test rendered overlay bounding boxes so user can grab any layer directly
        hit_layer: str | None = None
        pad = max(16.0, 10.0 / max(0.05, self._canvas_scale))
        for lkey in ("usd_price", "irt_price", "datetime_text"):
            box = self._canvas_boxes.get(lkey)
            if box is None:
                continue
            bx0, by0, bx1, by1 = box
            if (bx0 - pad) <= real_x <= (bx1 + pad) and (by0 - pad) <= real_y <= (by1 + pad):
                hit_layer = lkey
                break

        if hit_layer is not None:
            if hit_layer != self._selected_layer:
                self._selected_layer = hit_layer
                for k, btn in self._layer_btns.items():
                    btn.configure(
                        bg=ACCENT if k == hit_layer else BG_ELEVATED,
                        fg=ACCENT_TEXT if k == hit_layer else TEXT_PRIMARY,
                    )
            v = self.layer_vars[hit_layer]
            try:
                cur_x = float(v["left_x"].get())
                cur_y = float(v["center_y"].get())
                self._drag_dx = real_x - cur_x
                self._drag_dy = real_y - cur_y
            except ValueError:
                self._drag_dx = 0.0
                self._drag_dy = 0.0
            self._render_live_canvas()
            return

        # Clicked empty space -> snap currently selected layer right here and drag 1:1
        self._drag_dx = 0.0
        self._drag_dy = 0.0
        v = self.layer_vars[self._selected_layer]
        v["left_x"].set(str(round(real_x)))
        v["center_y"].set(str(round(real_y)))

    def _on_canvas_drag(self, event: tk.Event[tk.Canvas]) -> None:
        self._dragging_canvas = True
        disp_w, disp_h = self._canvas_size
        cx = max(0, min(disp_w, event.x))
        cy = max(0, min(disp_h, event.y))
        real_x = round((cx / self._canvas_scale) - self._drag_dx)
        real_y = round((cy / self._canvas_scale) - self._drag_dy)
        real_x = max(0, min(self._template_info.get("width", 1920), real_x))
        real_y = max(0, min(self._template_info.get("height", 2560), real_y))
        v = self.layer_vars[self._selected_layer]
        v["left_x"].set(str(real_x))
        v["center_y"].set(str(real_y))

    def _on_canvas_release(self, _event: tk.Event[tk.Canvas]) -> None:
        if self._dragging_canvas:
            self._dragging_canvas = False
            self._render_live_canvas()

    def _on_fetch_live_prices(self) -> None:
        self._set_status("Fetching live BTC USD/IRT prices for placement preview...")
        price_cfg = json.loads(json.dumps(self.controller.orchestrator.config["price"]))

        def _worker() -> None:
            try:
                usd_str, irt_str = self.controller.fetch_live_sample_prices(
                    price_cfg=price_cfg, price_mode="both"
                )
                self.root.after(0, lambda: self._apply_live_sample_prices(usd_str, irt_str))
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)
                self.root.after(
                    0,
                    lambda: self._set_status(f"Live price fetch failed: {err_msg}", is_error=True),
                )

        threading.Thread(target=_worker, name="gui-live-sample-prices", daemon=True).start()

    def _apply_live_sample_prices(self, usd_str: str | None, irt_str: str | None) -> None:
        if usd_str:
            self._sample_usd = usd_str
        if irt_str:
            self._sample_irt = irt_str
        self._render_live_canvas()
        parts = [p for p in (usd_str, irt_str) if p]
        self._set_status(f"Live preview prices updated: {' | '.join(parts)}")

    # ------------------------------------------------------------------
    # Actions & Background Tasks
    # ------------------------------------------------------------------
    def _set_status(self, message: str, is_error: bool = False) -> None:
        self.lbl_status_bar.configure(
            text=message,
            fg="#FCA5A5" if is_error else TEXT_SECONDARY,
        )

    def _save_config_from_ui(self, and_preview: bool) -> None:
        try:
            new_cfg = self._collect_config_from_fields()
            replan = bool(self.var_replan_on_save.get())
            saved = self.controller.save_config(new_cfg, replan_today=replan)
            self._populate_config_fields(saved)
            self._load_template_canvas()
            self._refresh_status()
            self._refresh_slots()
            self._set_status("Saved config.json successfully.")
            if and_preview:
                self._on_test_render()
                self._switch_tab("monitor")
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"Config error: {exc}", is_error=True)
            messagebox.showerror("Configuration Error", str(exc), parent=self.root)

    def _on_save_env(self) -> None:
        try:
            self.controller.save_env(
                {
                    "ig_username": self.var_env_user.get(),
                    "ig_password": self.var_env_pass.get(),
                    "ig_2fa_secret": self.var_env_2fa_secret.get(),
                    "proxy_url": self.var_env_proxy.get(),
                    "clear_proxy_url": bool(self.var_env_clear_proxy.get()),
                    "telegram_bot_token": self.var_env_tg_token.get(),
                    "telegram_admin_chat_id": self.var_env_tg_chat.get(),
                }
            )
            self._populate_env_fields()
            self._refresh_status()
            self._set_status("Saved .env and reloaded credentials.")
            messagebox.showinfo("Saved", ".env updated and reloaded.", parent=self.root)
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"Failed to save .env: {exc}", is_error=True)
            messagebox.showerror("Error", str(exc), parent=self.root)

    def _on_import_template(self) -> None:
        selected = filedialog.askopenfilename(
            parent=self.root,
            title="Select Story Template Image",
            filetypes=[("Images", "*.png *.jpg *.jpeg")],
        )
        if not selected:
            return
        try:
            self.controller.import_template(Path(selected))
            self._load_template_canvas()
            self._set_status("Template image imported.")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Import Error", str(exc), parent=self.root)

    def _on_import_font(self) -> None:
        selected = filedialog.askopenfilename(
            parent=self.root,
            title="Select Font File",
            filetypes=[("Fonts", "*.ttf *.otf")],
        )
        if not selected:
            return
        try:
            rel = self.controller.import_font(Path(selected))
            fonts = self.controller.list_available_fonts()
            self._font_combos[0].configure(values=fonts)
            self._font_combos[1].configure(values=fonts)
            for cmb in self._font_combos[2:]:
                cmb.configure(values=[""] + fonts)
            self._set_status(f"Imported font: {rel}")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Font Import Error", str(exc), parent=self.root)

    def _on_start_scheduler(self) -> None:
        self.controller.start_scheduler()
        self._refresh_status()
        self._set_status("Scheduler started.")

    def _on_stop_scheduler(self) -> None:
        self.controller.stop_scheduler()
        self._refresh_status()
        self._set_status("Scheduler paused.")

    def _on_replan_today(self) -> None:
        try:
            count = self.controller.replan_today()
            self._refresh_status()
            self._refresh_slots()
            self._set_status(f"Re-planned today's schedule ({count} pending slot(s)).")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Re-plan Error", str(exc), parent=self.root)

    def _on_test_render(self) -> None:
        self._set_status("Fetching live BTC prices and rendering Story preview...")

        def _worker() -> None:
            try:
                res = self.controller.trigger_test_render()
                self.root.after(0, lambda: self._show_render_preview(res))
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)
                self.root.after(
                    0,
                    lambda: (
                        self._set_status(f"Test Render failed: {err_msg}", is_error=True),
                        messagebox.showerror("Test Render Error", err_msg, parent=self.root),
                    ),
                )

        threading.Thread(target=_worker, name="gui-test-render", daemon=True).start()

    def _show_render_preview(self, res: dict[str, Any]) -> None:
        if res.get("usd_price"):
            self._sample_usd = str(res["usd_price"])
        if res.get("irt_price"):
            self._sample_irt = str(res["irt_price"])
        if hasattr(self, "layout_canvas"):
            self._render_live_canvas()

        parts = []
        if res.get("usd_price"):
            parts.append(f"{res['usd_price']} ({res.get('usd_source')})")
        if res.get("irt_price"):
            parts.append(f"{res['irt_price']} ({res.get('irt_source')})")
        self.lbl_preview_meta.configure(text=" | ".join(parts) or "Rendered")

        out_path = Path(res["output_path"])
        if out_path.is_file():
            with Image.open(out_path) as img:
                img.thumbnail((360, 440), Image.Resampling.LANCZOS)
                self._preview_photo = ImageTk.PhotoImage(img.convert("RGB"))
            self.lbl_preview_img.configure(image=self._preview_photo, text="")
        self._set_status(f"Test Render ready: {out_path.name}")

    def _on_run_now(self) -> None:
        if not messagebox.askyesno(
            "Publish Story Now",
            "Fetch live BTC prices, render Story, warm up session, and publish immediately?",
            parent=self.root,
        ):
            return
        try:
            slot_id = self.controller.trigger_run_now(
                on_done=lambda ok: self.root.after(0, lambda: self._after_run_now(ok))
            )
            self._refresh_status()
            self._refresh_slots()
            self._set_status(f"Story upload started (slot id={slot_id})...")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Run Now Error", str(exc), parent=self.root)

    def _after_run_now(self, ok: bool) -> None:
        self._refresh_status()
        self._refresh_slots()
        if ok:
            self._set_status("Story published successfully.")
        else:
            self._set_status("Story publish failed. Check Live Event Log.", is_error=True)

    def _on_interactive_login(self) -> None:
        self._set_status("Starting interactive Instagram login...")

        def _gui_code_provider(kind: str, prompt_msg: str) -> str:
            result_holder: list[str] = []
            done = threading.Event()

            def _ask_on_main() -> None:
                code = simpledialog.askstring(
                    f"Instagram {kind} Verification",
                    prompt_msg,
                    parent=self.root,
                )
                result_holder.append("__CANCEL__" if code is None else code.strip())
                done.set()

            self.root.after(0, _ask_on_main)
            done.wait(timeout=300)
            return result_holder[0] if result_holder else ""

        def _worker() -> None:
            try:
                cfg = normalize_config_paths(load_config(self.controller.config_path))
                self.controller.orchestrator.reload_credentials()
                path = self.controller.orchestrator.ig_client.interactive_login(
                    cfg, code_provider=_gui_code_provider
                )
                self.root.after(
                    0,
                    lambda: (
                        self._refresh_status(),
                        self._set_status(f"Login successful: {path}"),
                        messagebox.showinfo("Login Success", f"Session saved to {path}", parent=self.root),
                    ),
                )
            except Exception as exc:
                logger.exception("Desktop GUI Instagram login failed")
                err = str(exc)
                self.root.after(
                    0,
                    lambda: (
                        self._refresh_status(),
                        self._set_status(f"Login failed: {err}", is_error=True),
                        messagebox.showerror("Login Failed", err, parent=self.root),
                    ),
                )

        threading.Thread(target=_worker, name="gui-ig-login", daemon=True).start()

    def _on_sessionid_login(self) -> None:
        sid = simpledialog.askstring(
            "Login with SessionID",
            "Paste your Instagram 'sessionid' cookie value:",
            parent=self.root,
        )
        if not sid or not sid.strip():
            return
        try:
            cfg = normalize_config_paths(load_config(self.controller.config_path))
            self.controller.orchestrator.reload_credentials()
            path = self.controller.orchestrator.ig_client.login_with_sessionid(sid.strip(), cfg)
            self._refresh_status()
            self._set_status(f"Session initialized via SessionID: {path}")
            messagebox.showinfo("Success", f"Session saved to {path}", parent=self.root)
        except Exception as exc:
            logger.exception("SessionID login failed")
            messagebox.showerror("SessionID Error", str(exc), parent=self.root)

    def _on_test_telegram(self) -> None:
        self._set_status("Sending Telegram diagnostic ping...")

        def _worker() -> None:
            ok = self.controller.orchestrator.notifier.send_message(
                "<b>[TEST] BTC IG Story Bot</b>\n"
                "Connection OK from Windows Desktop Control Panel."
            )
            self.root.after(0, lambda: self._finish_telegram_action(ok, "Test message sent successfully."))

        threading.Thread(target=_worker, name="gui-tg-test", daemon=True).start()

    def _on_test_error_telegram(self) -> None:
        self._set_status("Sending sample structured error report to Telegram...")

        def _worker() -> None:
            ok = self.controller.send_test_error_to_telegram()
            self.root.after(0, lambda: self._finish_telegram_action(ok, "Test error alert sent to Telegram."))

        threading.Thread(target=_worker, name="gui-tg-err-test", daemon=True).start()

    def _on_send_logs_telegram(self) -> None:
        self._set_status("Uploading recent bot logs to Telegram...")

        def _worker() -> None:
            ok = self.controller.send_logs_to_telegram(lines_count=80)
            self.root.after(0, lambda: self._finish_telegram_action(ok, "Recent logs uploaded to Telegram."))

        threading.Thread(target=_worker, name="gui-tg-logs", daemon=True).start()

    def _finish_telegram_action(self, ok: bool, success_msg: str) -> None:
        if ok:
            self._set_status(success_msg)
            messagebox.showinfo("Telegram", success_msg, parent=self.root)
        else:
            self._set_status("Telegram send failed.", is_error=True)
            messagebox.showerror(
                "Telegram Error",
                "Failed to send to Telegram. Check TELEGRAM_BOT_TOKEN and TELEGRAM_ADMIN_CHAT_ID.",
                parent=self.root,
            )

    def _on_slot_double_click(self, _event: tk.Event[ttk.Treeview]) -> None:
        sel = self.slots_tree.selection()
        if not sel:
            return
        vals = self.slots_tree.item(sel[0], "values")
        messagebox.showinfo(
            "Slot Details",
            f"Date: {vals[0]}\nSlot: {vals[1]}\nScheduled: {vals[2]}\n"
            f"Status: {vals[3]}\nPrice: {vals[4]}\nMedia ID: {vals[5]}\nDetails: {vals[6]}",
            parent=self.root,
        )

    # ------------------------------------------------------------------
    # Periodic UI Refresh Loops
    # ------------------------------------------------------------------
    def _refresh_status(self) -> None:
        st = self.controller.get_status()
        tehran_str = st["tehran_now"].replace("T", " ")[:19]
        self.lbl_clock.configure(text=f"Asia/Tehran: {tehran_str}")
        self.lbl_mode_badge.configure(text=f"MODE: {st['price_mode'].upper()}")

        if st["scheduler_running"]:
            self.lbl_sched_badge.configure(text="SCHEDULER: ACTIVE", fg=GREEN)
            self.btn_start_sched.configure(state="disabled")
            self.btn_stop_sched.configure(state="normal")
        else:
            self.lbl_sched_badge.configure(text="SCHEDULER: PAUSED", fg=RED)
            self.btn_start_sched.configure(state="normal")
            self.btn_stop_sched.configure(state="disabled")

        sess = st["session"]
        if sess.get("initialized"):
            who = st["ig_username"] or sess.get("user_id") or "OK"
            self.lbl_sess_badge.configure(text=f"IG: @{who}", fg=GREEN)
        else:
            self.lbl_sess_badge.configure(text="IG: NOT LOGGED IN", fg=RED)

        if st["proxy_enabled"]:
            self.lbl_proxy_badge.configure(
                text="PROXY: ON" if st["proxy_configured"] else "PROXY: MISSING URL",
                fg=GREEN if st["proxy_configured"] else ACCENT,
            )
        else:
            self.lbl_proxy_badge.configure(text="PROXY: DIRECT", fg=TEXT_SECONDARY)

        self.lbl_tg_badge.configure(
            text="TELEGRAM: ON" if st["telegram_enabled"] else "TELEGRAM: OFF",
            fg=GREEN if st["telegram_enabled"] else TEXT_MUTED,
        )

        self.btn_run_now.configure(state="disabled" if st["run_now_active"] else "normal")

        jobs = st["scheduled_jobs"]
        if not jobs:
            self.lbl_jobs.configure(text="No upcoming jobs queued.")
        else:
            lines = [
                f"• {j['id']}  ->  {(j['next_run_time'] or '-').replace('T', ' ')[:19]}"
                for j in jobs
            ]
            self.lbl_jobs.configure(text="\n".join(lines))

    def _refresh_slots(self) -> None:
        rows = self.controller.orchestrator.db.get_recent_slots(limit=60)
        self.slots_tree.delete(*self.slots_tree.get_children())
        for r in rows:
            self.slots_tree.insert(
                "",
                "end",
                values=(
                    r.get("slot_date") or "",
                    r.get("base_hour") or "",
                    (r.get("scheduled_at") or "").replace("T", " ")[:19],
                    r.get("status") or "",
                    r.get("btc_price") or "-",
                    r.get("media_id") or "-",
                    r.get("error_log") or "-",
                ),
            )

    def _poll_logs(self) -> None:
        entries, latest = self.controller.log_handler.get_entries(after_seq=self._log_seq)
        if entries:
            self._all_logs.extend(entries)
            if len(self._all_logs) > 600:
                self._all_logs = self._all_logs[-600:]
            self._log_seq = latest
            self._render_log_box()

    def _render_log_box(self) -> None:
        flt = self.var_log_filter.get()
        rank = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}
        min_rank = 0 if flt == "ALL" else rank.get(flt, 0)

        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        for e in self._all_logs:
            lvl = e["level"]
            if rank.get(lvl, 20) < min_rank:
                continue
            line = f"{e['timestamp']} | {lvl:<8} | {e['logger']} | {e['message']}\n"
            tag = lvl if lvl in ("INFO", "WARNING", "ERROR", "CRITICAL", "DEBUG") else "INFO"
            self.log_text.insert("end", line, tag)
        self.log_text.configure(state="disabled")
        if self.var_autoscroll.get():
            self.log_text.see("end")

    def _clear_log_view(self) -> None:
        self._all_logs.clear()
        self._render_log_box()

    def _tick_status(self) -> None:
        self._refresh_status()
        self.root.after(1500, self._tick_status)

    def _tick_logs(self) -> None:
        self._poll_logs()
        self.root.after(300, self._tick_logs)

    def _tick_slots(self) -> None:
        self._refresh_slots()
        self.root.after(4000, self._tick_slots)

    def _on_close(self) -> None:
        self.controller.shutdown()
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def run_gui(config_path: Path = DEFAULT_CONFIG_PATH) -> int:
    """Launch the native Windows Desktop Control Panel alongside the background scheduler."""
    controller = DesktopBotController(config_path=config_path, start_scheduler=True)
    controller.attach_log_handler()
    window = BotDesktopWindow(controller)
    try:
        window.run()
    finally:
        controller.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(run_gui())
