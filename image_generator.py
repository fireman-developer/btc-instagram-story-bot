"""Dynamic Story image rendering engine with left-aligned dual-font script rendering and Persian/Jalali support."""

from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import arabic_reshaper
import jdatetime
from bidi.algorithm import get_display
from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger(__name__)

# Covers Persian/Arabic letters, Extended Arabic-Indic digits (۰-۹), and reshaped Presentation Forms A/B
PERSIAN_SCRIPT_PATTERN = re.compile(
    r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]"
)
PERSIAN_DIGITS_TRANS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")

VALID_PRICE_MODES = {"usd", "irt", "both"}
MIN_STORY_ASPECT_RATIO = 9.0 / 16.0  # 9:16 vertical Story (1080x1920)
MAX_STORY_ASPECT_RATIO = 1.91        # 1.91:1 max width ratio

ASPECT_RATIO_MAP: dict[str, float] = {
    "9:16": 9.0 / 16.0,
    "1:1": 1.0,
    "4:5": 0.8,
    "1.91:1": 1.91,
}


def to_persian_digits(text: str) -> str:
    """Convert ASCII digits 0-9 into Persian digits ۰-۹."""
    return text.translate(PERSIAN_DIGITS_TRANS)


def shape_rtl_text(text: str, force_rtl: bool = False) -> str:
    """Reshape and reorder Arabic/Persian text for proper visual LTR rendering in Pillow."""
    if not text:
        return text
    if force_rtl or PERSIAN_SCRIPT_PATTERN.search(text):
        reshaped = arabic_reshaper.reshape(text)
        return str(get_display(reshaped))
    return text


def split_script_runs(shaped_text: str) -> list[tuple[str, str]]:
    """Split a shaped visual string into contiguous ('en' or 'fa') script runs.

    - 'fa': Persian/Arabic letters, Arabic presentation forms, and Persian digits (۰-۹).
    - 'en': ASCII letters, ASCII digits (0-9), '$', ',', '.', ':', '/', '-', and other Latin symbols.
    Whitespace stays attached to the active run to avoid redundant font switching.
    """
    if not shaped_text:
        return []

    runs: list[tuple[str, str]] = []
    current_chars: list[str] = []
    current_script: str | None = None
    leading_ws: list[str] = []

    for ch in shaped_text:
        if ch.isspace():
            if current_script is None:
                leading_ws.append(ch)
            else:
                current_chars.append(ch)
            continue

        script = "fa" if PERSIAN_SCRIPT_PATTERN.match(ch) else "en"
        if current_script is None:
            current_script = script
            if leading_ws:
                current_chars.extend(leading_ws)
                leading_ws.clear()
            current_chars.append(ch)
        elif script == current_script:
            current_chars.append(ch)
        else:
            runs.append(("".join(current_chars), current_script))
            current_script = script
            current_chars = [ch]

    if current_chars and current_script is not None:
        runs.append(("".join(current_chars), current_script))
    elif leading_ws:
        runs.append(("".join(leading_ws), "en"))

    return runs


def parse_color(color_value: Any) -> tuple[int, int, int, int]:
    """Parse a HEX string (#RRGGBB / #RRGGBBAA / #RGB) or RGB/RGBA sequence into RGBA."""
    if isinstance(color_value, (list, tuple)):
        if len(color_value) == 3:
            r, g, b = (int(c) for c in color_value)
            return (r, g, b, 255)
        if len(color_value) == 4:
            r, g, b, a = (int(c) for c in color_value)
            return (r, g, b, a)
        raise ValueError(f"Color sequence must have 3 or 4 items, got: {color_value!r}")

    if isinstance(color_value, str):
        hex_str = color_value.strip().lstrip("#")
        if len(hex_str) == 3:
            hex_str = "".join(ch * 2 for ch in hex_str)
        if len(hex_str) == 6:
            r = int(hex_str[0:2], 16)
            g = int(hex_str[2:4], 16)
            b = int(hex_str[4:6], 16)
            return (r, g, b, 255)
        if len(hex_str) == 8:
            r = int(hex_str[0:2], 16)
            g = int(hex_str[2:4], 16)
            b = int(hex_str[4:6], 16)
            a = int(hex_str[6:8], 16)
            return (r, g, b, a)

    raise ValueError(f"Unsupported color format: {color_value!r}")


def build_time_placeholders(
    now_tehran: datetime,
    dt_cfg: dict[str, Any],
) -> dict[str, str]:
    """Compute Tehran time, Jalali date, and Gregorian date placeholder strings."""
    time_fmt = str(dt_cfg.get("time_format", "%H:%M"))
    jalali_fmt = str(dt_cfg.get("jalali_date_format", "%Y/%m/%d"))
    gregorian_fmt = str(dt_cfg.get("gregorian_date_format", "%Y-%m-%d"))
    use_persian_digits = bool(dt_cfg.get("persian_digits", False))

    jalali_dt = jdatetime.datetime.fromgregorian(datetime=now_tehran)
    time_str = now_tehran.strftime(time_fmt)
    jalali_str = jalali_dt.strftime(jalali_fmt)
    gregorian_str = now_tehran.strftime(gregorian_fmt)

    if use_persian_digits:
        time_str = to_persian_digits(time_str)
        jalali_str = to_persian_digits(jalali_str)
        gregorian_str = to_persian_digits(gregorian_str)

    return {
        "time": time_str,
        "jalali_date": jalali_str,
        "gregorian_date": gregorian_str,
    }


class ImageGenerator:
    """Renders real-time BTC USD/IRT prices and Tehran/Jalali date onto a Story template."""

    def __init__(self, timezone_name: str = "Asia/Tehran") -> None:
        self.tz = ZoneInfo(timezone_name)
        self._font_cache: dict[tuple[str, int], ImageFont.FreeTypeFont] = {}

    def _load_font(self, font_path: str | Path, font_size: int) -> ImageFont.FreeTypeFont:
        resolved = Path(font_path)
        cache_key = (str(resolved), int(font_size))
        cached = self._font_cache.get(cache_key)
        if cached is not None:
            return cached
        if not resolved.is_file():
            raise FileNotFoundError(
                f"Font file not found at '{resolved}'. Place the configured .ttf/.otf font there."
            )
        font = ImageFont.truetype(str(resolved), size=int(font_size))
        self._font_cache[cache_key] = font
        return font

    def _resolve_font_paths(
        self,
        image_cfg: dict[str, Any],
        block_cfg: dict[str, Any],
    ) -> tuple[str | None, str | None]:
        en_path = (
            block_cfg.get("en_font_path")
            or image_cfg.get("en_font_path")
            or block_cfg.get("font_path")
        )
        fa_path = (
            block_cfg.get("fa_font_path")
            or image_cfg.get("fa_font_path")
            or block_cfg.get("font_path")
        )
        return (
            str(en_path) if en_path else None,
            str(fa_path) if fa_path else None,
        )

    def _draw_left_aligned_text(
        self,
        draw: ImageDraw.ImageDraw,
        text: str,
        left_x: float,
        center_y: float,
        en_font_path: str | None,
        fa_font_path: str | None,
        font_size: int,
        color: tuple[int, int, int, int],
        is_rtl: bool = False,
    ) -> tuple[float, float, float, float] | None:
        """Shape text, split by script, align baselines, anchor at left_x, and return ink bbox."""
        shaped_text = shape_rtl_text(text, force_rtl=is_rtl)
        runs = split_script_runs(shaped_text)
        if not runs:
            return None

        loaded_fonts: dict[str, ImageFont.FreeTypeFont] = {}
        for _, script in runs:
            if script in loaded_fonts:
                continue
            target_path = en_font_path if script == "en" else fa_font_path
            if not target_path:
                missing_key = "en_font_path" if script == "en" else "fa_font_path"
                raise ValueError(f"Missing '{missing_key}' in config.json for '{script}' text run.")
            loaded_fonts[script] = self._load_font(target_path, font_size)

        # Measure each run placed along a common baseline at y = 0 (top offset = -ascent)
        cursor_x = 0.0
        measured: list[tuple[str, ImageFont.FreeTypeFont, int, float]] = []
        min_left: float | None = None
        min_top: float | None = None
        max_right: float | None = None
        max_bottom: float | None = None

        for run_text, script in runs:
            font = loaded_fonts[script]
            ascent, _ = font.getmetrics()
            b_left, b_top, b_right, b_bottom = draw.textbbox(
                (cursor_x, -ascent),
                run_text,
                font=font,
            )
            min_left = b_left if min_left is None else min(min_left, b_left)
            min_top = b_top if min_top is None else min(min_top, b_top)
            max_right = b_right if max_right is None else max(max_right, b_right)
            max_bottom = b_bottom if max_bottom is None else max(max_bottom, b_bottom)

            measured.append((run_text, font, ascent, cursor_x))
            cursor_x += float(draw.textlength(run_text, font=font))

        assert (
            min_left is not None
            and min_top is not None
            and max_right is not None
            and max_bottom is not None
        )
        shift_x = left_x - min_left
        baseline_y = center_y - ((min_top + max_bottom) / 2.0)

        for run_text, font, ascent, run_cursor_x in measured:
            draw.text(
                (shift_x + run_cursor_x, baseline_y - ascent),
                run_text,
                font=font,
                fill=color,
            )

        return (
            left_x,
            min_top + baseline_y,
            max_right + shift_x,
            max_bottom + baseline_y,
        )

    def _render_text_block(
        self,
        draw: ImageDraw.ImageDraw,
        raw_text: str,
        image_cfg: dict[str, Any],
        block_cfg: dict[str, Any],
        default_rtl: bool = False,
        default_persian_digits: bool = False,
    ) -> tuple[float, float, float, float] | None:
        display_text = (
            f"{block_cfg.get('prefix', '')}"
            f"{raw_text}"
            f"{block_cfg.get('suffix', '')}"
        )
        if bool(block_cfg.get("persian_digits", default_persian_digits)):
            display_text = to_persian_digits(display_text)

        en_font_path, fa_font_path = self._resolve_font_paths(image_cfg, block_cfg)
        color = parse_color(block_cfg.get("color", "#FFFFFF"))
        return self._draw_left_aligned_text(
            draw=draw,
            text=display_text,
            left_x=float(block_cfg["left_x"]),
            center_y=float(block_cfg["center_y"]),
            en_font_path=en_font_path,
            fa_font_path=fa_font_path,
            font_size=int(block_cfg["font_size"]),
            color=color,
            is_rtl=bool(block_cfg.get("is_rtl", default_rtl)),
        )

    def _enforce_story_aspect_ratio(
        self,
        image: Image.Image,
        target_ratio_cfg: str,
    ) -> Image.Image:
        width, height = image.size
        current_ratio = width / height

        desired_ratio: float | None = None
        normalized = str(target_ratio_cfg or "original").strip().lower()
        if normalized != "original":
            if normalized in ASPECT_RATIO_MAP:
                desired_ratio = ASPECT_RATIO_MAP[normalized]
            else:
                raise ValueError(f"Unsupported target_aspect_ratio: {target_ratio_cfg!r}")
        elif current_ratio < MIN_STORY_ASPECT_RATIO - 1e-3:
            logger.warning(
                "Template aspect ratio %.3f is narrower than 9:16 Story minimum %.4f; center-cropping to 9:16.",
                current_ratio,
                MIN_STORY_ASPECT_RATIO,
            )
            desired_ratio = MIN_STORY_ASPECT_RATIO
        elif current_ratio > MAX_STORY_ASPECT_RATIO + 1e-3:
            logger.warning(
                "Template aspect ratio %.3f is wider than Instagram maximum %.2f; center-cropping to 1.91:1.",
                current_ratio,
                MAX_STORY_ASPECT_RATIO,
            )
            desired_ratio = MAX_STORY_ASPECT_RATIO

        if desired_ratio is None or abs(current_ratio - desired_ratio) < 1e-3:
            return image

        if current_ratio > desired_ratio:
            new_width = round(height * desired_ratio)
            left = (width - new_width) // 2
            return image.crop((left, 0, left + new_width, height))

        new_height = round(width / desired_ratio)
        top = (height - new_height) // 2
        return image.crop((0, top, width, top + new_height))

    def render_story_preview(
        self,
        image_cfg: dict[str, Any],
        price_mode: str = "usd",
        usd_price: str | None = None,
        irt_price: str | None = None,
        rendered_at: datetime | None = None,
        base_canvas: Image.Image | None = None,
    ) -> tuple[Image.Image, dict[str, tuple[float, float, float, float]]]:
        """Render Story image in memory and return (RGB Image, layer ink bounding boxes)."""
        mode = str(price_mode).strip().lower()
        if mode not in VALID_PRICE_MODES:
            raise ValueError(
                f"Unsupported price_mode '{price_mode}'; expected one of {sorted(VALID_PRICE_MODES)}."
            )

        now_tehran = rendered_at or datetime.now(self.tz)
        if base_canvas is not None:
            canvas = base_canvas.copy()
        else:
            template_path = Path(image_cfg.get("template_path", "assets/template.png"))
            if not template_path.is_file():
                raise FileNotFoundError(
                    f"Template image not found at '{template_path}'. "
                    "Provide your pre-designed Story template at assets/template.png (or update config.json)."
                )
            with Image.open(template_path) as src_img:
                canvas = src_img.convert("RGBA")

        draw = ImageDraw.Draw(canvas)
        boxes: dict[str, tuple[float, float, float, float]] = {}

        if mode in ("usd", "both") and usd_price:
            usd_cfg = image_cfg.get("usd_price") or image_cfg.get("price_text")
            if not isinstance(usd_cfg, dict):
                raise ValueError("Missing 'image.usd_price' configuration section.")
            bbox = self._render_text_block(
                draw=draw,
                raw_text=usd_price,
                image_cfg=image_cfg,
                block_cfg=usd_cfg,
                default_rtl=False,
                default_persian_digits=False,
            )
            if bbox is not None:
                boxes["usd_price"] = bbox

        if mode in ("irt", "both") and irt_price:
            irt_cfg = image_cfg.get("irt_price")
            if not isinstance(irt_cfg, dict):
                raise ValueError("Missing 'image.irt_price' configuration section.")
            bbox = self._render_text_block(
                draw=draw,
                raw_text=irt_price,
                image_cfg=image_cfg,
                block_cfg=irt_cfg,
                default_rtl=True,
                default_persian_digits=True,
            )
            if bbox is not None:
                boxes["irt_price"] = bbox

        dt_cfg = image_cfg.get("datetime_text", {})
        if bool(dt_cfg.get("enabled", True)):
            placeholders = build_time_placeholders(now_tehran, dt_cfg)
            dt_format = str(dt_cfg.get("format", "{jalali_date} - {time}"))
            dt_display = dt_format.format(**placeholders)
            bbox = self._render_text_block(
                draw=draw,
                raw_text=dt_display,
                image_cfg=image_cfg,
                block_cfg=dt_cfg,
                default_rtl=True,
                default_persian_digits=bool(dt_cfg.get("persian_digits", False)),
            )
            if bbox is not None:
                boxes["datetime_text"] = bbox

        canvas = self._enforce_story_aspect_ratio(
            canvas,
            str(image_cfg.get("target_aspect_ratio", "original")),
        )
        background = Image.new("RGB", canvas.size, (0, 0, 0))
        background.paste(canvas, mask=canvas.split()[3])
        return background, boxes

    def render_story_image(
        self,
        image_cfg: dict[str, Any],
        price_mode: str = "usd",
        usd_price: str | None = None,
        irt_price: str | None = None,
        rendered_at: datetime | None = None,
    ) -> Path:
        """Render active price(s) and Tehran/Jalali date to a Story JPEG in data/temp/."""
        now_tehran = rendered_at or datetime.now(self.tz)
        output_dir = Path(image_cfg.get("output_dir", "data/temp"))
        output_dir.mkdir(parents=True, exist_ok=True)

        background, _ = self.render_story_preview(
            image_cfg=image_cfg,
            price_mode=price_mode,
            usd_price=usd_price,
            irt_price=irt_price,
            rendered_at=now_tehran,
        )

        filename = f"btc_story_{now_tehran.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.jpg"
        output_path = output_dir / filename
        jpeg_quality = int(image_cfg.get("jpeg_quality", 95))

        background.save(
            output_path,
            format="JPEG",
            quality=jpeg_quality,
            subsampling=0,
            optimize=True,
        )
        logger.info("Rendered Story image saved to %s (%dx%d)", output_path, *background.size)
        return output_path
