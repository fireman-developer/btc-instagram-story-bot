"""Production-grade Instagram Story client with staged upload pipeline and instagrapi compatibility shims."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import random
import re
import struct
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from instagrapi import Client
from instagrapi.exceptions import (
    ChallengeError,
    ChallengeRequired,
    ClientError,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
    TwoFactorRequired,
)

from notifier import TelegramNotifier

logger = logging.getLogger(__name__)

MAX_STORY_FILE_BYTES = 30 * 1024 * 1024  # 30 MB safety limit
ALLOWED_PROXY_SCHEMES = ("http://", "https://", "socks5://", "socks5h://")
ALLOWED_STORY_EXTENSIONS = {".jpg", ".jpeg", ".png"}

CIRCUIT_BREAKER_EXCEPTIONS = (
    ChallengeRequired,
    LoginRequired,
    FeedbackRequired,
    PleaseWaitFewMinutes,
)


@dataclass(frozen=True)
class DeviceProfile:
    """Modern Android hardware fingerprint (Samsung Galaxy S24 Ultra, Android 14 / API 34)."""

    app_version: str = "449.0.0.52.84"
    android_version: int = 34
    android_release: str = "14"
    dpi: str = "450dpi"
    resolution: str = "1080x2340"
    manufacturer: str = "Samsung"
    device: str = "e3q"
    model: str = "SM-S928B"
    cpu: str = "qcom"
    version_code: str = "1079242191"
    bloks_versioning_id: str = "799db3e387d7a21a19c72918b8698b6cd28a1516ade363792c100ed45a0f9f0b"

    def to_device_dict(self) -> dict[str, Any]:
        return {
            "app_version": self.app_version,
            "android_version": self.android_version,
            "android_release": self.android_release,
            "dpi": self.dpi,
            "resolution": self.resolution,
            "manufacturer": self.manufacturer,
            "device": self.device,
            "model": self.model,
            "cpu": self.cpu,
            "version_code": self.version_code,
            "bloks_versioning_id": self.bloks_versioning_id,
        }

    def build_user_agent(self, app_version: str | None = None, version_code: str | None = None) -> str:
        ver = app_version or self.app_version
        code = version_code or self.version_code
        return (
            f"Instagram {ver} Android "
            f"({self.android_version}/{self.android_release}; {self.dpi}; {self.resolution}; "
            f"{self.manufacturer}; {self.model}; {self.device}; {self.cpu}; en_US; {code})"
        )


DEFAULT_DEVICE_PROFILE = DeviceProfile()
GALAXY_S24_ULTRA_DEVICE: dict[str, Any] = DEFAULT_DEVICE_PROFILE.to_device_dict()
GALAXY_S24_ULTRA_USER_AGENT: str = DEFAULT_DEVICE_PROFILE.build_user_agent()


@dataclass(frozen=True)
class StoryPublishResult:
    """Structured outcome of a completed Story upload."""

    media_id: str
    pk: str
    session_path: Path


class InstagramBotError(RuntimeError):
    """Base error for Instagram client operations."""


class SessionNotInitializedError(InstagramBotError):
    """Raised when data/session.json is missing or lacks valid credentials."""


class InstagramCircuitBreakerError(InstagramBotError):
    """Raised when Instagram returns a safety/challenge signal requiring manual intervention."""


class InstagramUploadError(InstagramBotError):
    """Raised when a Story upload fails due to validation or unexpected API response."""


def _parse_version_tuple(version_str: str) -> tuple[int, ...]:
    parts: list[int] = []
    for token in str(version_str).split("."):
        try:
            parts.append(int(token))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def _extract_keys_from_headers(headers: Any) -> tuple[int, str] | None:
    """Extract (publickeyid, publickey) from Instagram HTTP response headers."""
    if not headers:
        return None
    key_id = headers.get("ig-set-password-encryption-key-id")
    pub_key = headers.get("ig-set-password-encryption-pub-key")
    if key_id is not None and pub_key:
        try:
            return int(str(key_id).strip()), str(pub_key).strip()
        except ValueError:
            return None
    return None


def _safe_password_publickeys(
    client: Client,
    orig_fn: Callable[[], tuple[int, str]],
) -> tuple[int, str]:
    """Multi-stage resolver for Instagram password encryption keys.

    Prevents instagrapi's int(None) crash when GET /api/v1/qe/sync/ omits encryption headers.
    """
    # Stage A: Reuse keys if pre_login_flow already received them on last_response
    last_resp = getattr(client, "last_response", None)
    if last_resp is not None:
        extracted = _extract_keys_from_headers(getattr(last_resp, "headers", None))
        if extracted is not None:
            return extracted

    errors: list[str] = []

    # Stage B: Try instagrapi's native password_publickeys()
    try:
        key_id, pub_key = orig_fn()
        if key_id is not None and pub_key:
            return int(key_id), str(pub_key)
        errors.append("default returned empty key")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"default: {exc}")

    # Stage C: POST /api/v1/qe/sync/ through private & public sessions (preserves proxy)
    client_uuid = str(getattr(client, "uuid", "") or "")
    for label, sess in (
        ("private.post", getattr(client, "private", None)),
        ("public.post", getattr(client, "public", None)),
    ):
        if sess is None:
            continue
        try:
            resp = sess.post(
                "https://i.instagram.com/api/v1/qe/sync/",
                data={"id": client_uuid, "experiments": ""},
                timeout=15,
            )
            extracted = _extract_keys_from_headers(getattr(resp, "headers", None))
            if extracted is not None:
                logger.info("Resolved Instagram encryption keys via %s.", label)
                return extracted
            errors.append(f"{label} HTTP {getattr(resp, 'status_code', '?')} missing headers")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{label}: {exc}")

    # Stage D: Fallback to Instagram web shared_data endpoint (through the same proxy)
    public_sess = getattr(client, "public", None)
    if public_sess is not None:
        try:
            resp = public_sess.get(
                "https://www.instagram.com/data/shared_data/",
                headers={
                    "Accept": "application/json",
                    "Referer": "https://www.instagram.com/",
                    "User-Agent": (
                        "Mozilla/5.0 (Linux; Android 14; SM-S928B) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
                    ),
                },
                timeout=15,
            )
            if getattr(resp, "ok", False):
                enc = (resp.json() or {}).get("encryption") or {}
                key_id = enc.get("key_id")
                pub_key = enc.get("public_key")
                if key_id is not None and pub_key:
                    logger.info("Resolved Instagram encryption keys via web shared_data.")
                    return int(key_id), str(pub_key)
            errors.append(f"shared_data HTTP {getattr(resp, 'status_code', '?')} missing encryption")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"shared_data: {exc}")

    raise InstagramBotError(
        "Failed to retrieve Instagram password encryption keys "
        "(server IP may be restricted; configure a residential PROXY_URL or use SessionID login). "
        "Attempts: " + " | ".join(errors)
    )


def _safe_expose(orig_fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Absorb 404 errors from Instagram's deprecated /api/v1/qe/expose/ telemetry endpoint."""
    try:
        return orig_fn(*args, **kwargs)
    except Exception as exc:
        msg = str(exc)
        if "qe/expose" in msg or "404" in msg or type(exc).__name__ == "ClientNotFoundError":
            logger.debug("Ignored deprecated qe/expose/ 404 telemetry error: %s", exc)
            return {}
        raise


def _interactive_terminal_code_prompt(kind: str, prompt_message: str) -> str:
    """Default stdin prompt used by CLI --login-only."""
    print(f"\n[Instagram {kind}] {prompt_message}")
    if kind == "APPROVE":
        return input("Press Enter after approving on your phone, or enter 2FA code ('cancel' to abort): ").strip()
    while True:
        code = input("Enter verification code ('cancel' to abort): ").strip()
        if code.lower() == "cancel":
            return "__CANCEL__"
        if code:
            return code
        print("Verification code cannot be empty. Please try again.")


def generate_totp_code(
    secret_b32: str,
    interval: int = 30,
    digits: int = 6,
    timestamp: float | None = None,
) -> str:
    """Generate an RFC 6238 TOTP code from a Base32 authenticator secret key."""
    normalized = re.sub(r"[\s\-]+", "", str(secret_b32 or "")).upper()
    if not normalized:
        raise InstagramBotError("IG_2FA_SECRET cannot be empty.")
    pad_len = (-len(normalized)) % 8
    padded = normalized + ("=" * pad_len)
    try:
        key = base64.b32decode(padded, casefold=True)
    except Exception as exc:
        raise InstagramBotError(
            "IG_2FA_SECRET is not a valid Base32 authenticator secret."
        ) from exc

    now_ts = time.time() if timestamp is None else float(timestamp)
    counter = int(now_ts) // interval
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (
        10**digits
    )
    return f"{code_int:0{digits}d}"


def parse_verification_input(raw_value: str) -> tuple[str | None, str]:
    """Parse optional method prefixes such as 'sms:123456' or 'backup:12345678'."""
    cleaned = str(raw_value or "").strip()
    if ":" in cleaned:
        prefix, rest = cleaned.split(":", 1)
        method_key = prefix.strip().lower()
        alias_map = {
            "totp": "totp",
            "auth": "totp",
            "app": "totp",
            "authenticator": "totp",
            "sms": "sms",
            "whatsapp": "whatsapp",
            "wa": "whatsapp",
            "email": "email",
            "backup": "backup_codes",
            "backup_codes": "backup_codes",
        }
        if method_key in alias_map and rest.strip():
            return alias_map[method_key], rest.strip()
    return None, cleaned


_BLOKS_APP_RE = re.compile(r"(?<![_a-zA-Z0-9])com\.bloks\.[_a-zA-Z0-9.]+")
_TSV_CONTEXT_RE = re.compile(r'"two_step_verification_context"\s*(?:,|:\s*)"([^"]+)"')
_CTX_DATA_RE = re.compile(r'"context_data"\s*(?:,|:\s*)"([^"]+)"')


_BLOKS_UI_NOISE_WORDS = frozenset(
    {
        "column",
        "row",
        "center",
        "stretch",
        "absolute",
        "relative",
        "button",
        "click",
        "visible",
        "hidden",
        "start",
        "end",
        "header",
        "close",
        "flex",
        "auto",
        "none",
        "bold",
        "normal",
        "regular",
        "medium",
        "semibold",
        "light",
        "primary",
        "secondary",
        "outline",
        "optimistic vf app lite",
        "optimistic vf app",
    }
)


def _is_human_bloks_text(s: str) -> bool:
    stripped = s.strip()
    if len(stripped) < 4 or len(stripped) > 220:
        return False
    lower = stripped.lower()
    if lower in _BLOKS_UI_NOISE_WORDS:
        return False
    if lower.startswith(("(", "{", "[", "http://", "https://", "com.bloks.", "bk.", "ig.", "caa_")):
        return False
    if any(ch in stripped for ch in ("(", ")", "{", "}", "\\", '"')):
        return False
    if " " not in stripped:
        # Reject Bloks node hashes/IDs like 'hgluh1pno' or '1hdh6di004' and snake_case keys
        if "_" in stripped or "." in stripped or "/" in stripped:
            return False
        if any(ch.isdigit() for ch in stripped):
            return False
        if len(stripped) < 5:
            return False
    return any(ch.isalpha() for ch in stripped)


def extract_bloks_server_params(client: Any, payload: Any, app_id: str) -> dict[str, Any]:
    """Extract literal static server_params bound to app_id inside a Bloks AST response."""
    collect_fn = getattr(client, "_bloks_collect_strings", None)
    paren_fn = getattr(client, "_bloks_parenthesized_expression", None)
    items_fn = getattr(client, "_bloks_expression_items", None)
    if not (callable(collect_fn) and callable(paren_fn) and callable(items_fn)):
        return {}

    strings: list[str] = []
    try:
        collect_fn(payload, strings)
    except Exception:  # noqa: BLE001
        return {}

    anchor = re.compile(re.escape(json.dumps(app_id)))
    extracted: dict[str, Any] = {}
    for text in strings:
        for found in anchor.finditer(text):
            map_start = text.find("(f4i", found.end())
            if map_start < 0:
                continue
            next_app = _BLOKS_APP_RE.search(text, found.end())
            if next_app and next_app.start() < map_start:
                continue
            expression = paren_fn(text, map_start)
            while expression:
                items = items_fn(expression)
                if len(items) != 3 or items[0] != "f4i":
                    break
                keys = items_fn(items[1])
                values = items_fn(items[2])
                if keys[:1] != ["dkc"] or values[:1] != ["dkc"] or len(keys) != len(values):
                    break
                next_expr = ""
                for key_tok, val_tok in zip(keys[1:], values[1:]):
                    if not key_tok.startswith('"'):
                        continue
                    try:
                        key_name = json.loads(key_tok)
                    except ValueError:
                        continue
                    if key_name == "server_params":
                        next_expr = val_tok
                        continue
                    if val_tok.startswith('"') or val_tok in ("true", "false") or re.fullmatch(r"-?\d+", val_tok):
                        try:
                            extracted[key_name] = json.loads(val_tok)
                        except ValueError:
                            pass
                expression = next_expr
            if extracted:
                return extracted
    return extracted


def extract_bloks_screen_info(client: Any, payload: Any) -> dict[str, Any]:
    """Extract Bloks two-step context, screen names, per-app context_data, methods, and readable prompts."""
    strings: list[str] = []
    if callable(getattr(client, "_bloks_collect_strings", None)):
        try:
            client._bloks_collect_strings(payload, strings)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Unable to collect Bloks payload strings: %s", exc)

    tsv_context = ""
    if callable(getattr(client, "bloks_extract_two_step_verification_context", None)):
        try:
            tsv_context = str(client.bloks_extract_two_step_verification_context(payload) or "").strip()
        except Exception:  # noqa: BLE001
            tsv_context = ""

    apps: list[str] = []
    seen_apps: set[str] = set()
    readable_lines: list[str] = []
    seen_lines: set[str] = set()
    methods: list[str] = []
    fallback_context_data = ""

    for text in strings:
        if not tsv_context and "two_step_verification_context" in text:
            m = _TSV_CONTEXT_RE.search(text)
            if m:
                tsv_context = m.group(1).strip()
        if not fallback_context_data and "context_data" in text:
            cm = _CTX_DATA_RE.search(text)
            if cm:
                fallback_context_data = cm.group(1).strip()
        for app_id in _BLOKS_APP_RE.findall(text):
            if app_id not in seen_apps:
                seen_apps.add(app_id)
                apps.append(app_id)
        if _is_human_bloks_text(text) and text.strip() not in seen_lines:
            seen_lines.add(text.strip())
            readable_lines.append(text.strip())

    app_contexts: dict[str, str] = {}
    extract_ctx_fn = getattr(client, "bloks_extract_context_data", None)
    if callable(extract_ctx_fn):
        for app_id in apps:
            try:
                ctx_val = str(extract_ctx_fn(payload, app_id) or "").strip()
            except Exception:  # noqa: BLE001
                ctx_val = ""
            if ctx_val:
                app_contexts[app_id] = ctx_val

    joined_lower = " ".join(readable_lines + apps).lower()
    for method in ("totp", "sms", "whatsapp", "email", "backup_codes"):
        if method in joined_lower or (method == "totp" and "authenticator" in joined_lower):
            methods.append(method)
    if any(k in joined_lower for k in ("notification", "trusted", "other device", "approve")):
        methods.append("trusted_device")

    return {
        "two_step_verification_context": tsv_context,
        "apps": apps[:15],
        "app_contexts": app_contexts,
        "fallback_context_data": fallback_context_data,
        "readable_lines": readable_lines[:8],
        "methods": methods,
    }


class SessionStore:
    """Atomic, permission-hardened reader/writer for instagrapi session.json files."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def exists(self) -> bool:
        return self.path.is_file()

    @staticmethod
    def _restrict_permissions(path: Path) -> None:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    @staticmethod
    def has_valid_auth(client: Client) -> bool:
        """Return True if the client holds either mobile authorization_data or a sessionid cookie."""
        if getattr(client, "authorization_data", None):
            return True
        cookie_dict = getattr(client, "cookie_dict", None)
        if isinstance(cookie_dict, dict) and cookie_dict.get("sessionid"):
            return True
        return bool(getattr(client, "sessionid", None))

    def load_into(self, client: Client) -> None:
        if not self.exists():
            raise SessionNotInitializedError(
                f"Session file '{self.path}' not found. Run '--login-only' or log in via the Desktop GUI."
            )
        client.load_settings(self.path)

    def save_from(self, client: Client) -> Path:
        """Atomically persist settings so crashes mid-write never corrupt session.json."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".json.tmp")
        try:
            client.dump_settings(tmp_path)
            if tmp_path.is_file():
                os.replace(tmp_path, self.path)
            else:
                # Fallback for unit-test mocks where dump_settings does not write to disk
                client.dump_settings(self.path)
            self._restrict_permissions(self.path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
        return self.path


class InstagramBotClient:
    """Staged Instagram Story publishing pipeline with anti-ban hardening and circuit breakers."""

    def __init__(
        self,
        username: str | None,
        password: str | None,
        proxy_url: str | None,
        notifier: TelegramNotifier,
        device_profile: DeviceProfile = DEFAULT_DEVICE_PROFILE,
        totp_secret: str | None = None,
    ) -> None:
        self.username = (username or "").strip()
        self.password = password or ""
        self.proxy_url = (proxy_url or "").strip()
        self.notifier = notifier
        self.device_profile = device_profile
        self.totp_secret = (totp_secret or "").strip()

    def _session_store(self, config: dict[str, Any]) -> SessionStore:
        ig_cfg = config.get("instagram", {})
        return SessionStore(Path(ig_cfg.get("session_path", "data/session.json")))

    def _attach_proxy_if_enabled(self, client: Client, config: dict[str, Any]) -> None:
        proxy_enabled = bool(config.get("proxy", {}).get("enabled", False))
        if not proxy_enabled:
            logger.info("Proxy disabled in config.json; connecting directly.")
            return
        if not self.proxy_url:
            raise InstagramBotError(
                "proxy.enabled is true in config.json, but PROXY_URL is empty in .env."
            )
        if not self.proxy_url.startswith(ALLOWED_PROXY_SCHEMES):
            raise InstagramBotError(
                "PROXY_URL must start with http://, https://, socks5://, or socks5h://."
            )
        client.set_proxy(self.proxy_url)
        logger.info("Dedicated proxy attached to Instagram client.")

    def _apply_device_fingerprint(self, client: Client) -> None:
        """Apply SM-S928B hardware profile while keeping newest instagrapi app_version/bloks sync."""
        profile = self.device_profile.to_device_dict()

        candidates: list[tuple[str, str, str]] = []
        existing = getattr(client, "device_settings", None)
        if isinstance(existing, dict) and existing.get("app_version") and existing.get("version_code"):
            candidates.append(
                (
                    str(existing["app_version"]),
                    str(existing["version_code"]),
                    str(existing.get("bloks_versioning_id") or ""),
                )
            )
        try:
            import instagrapi.config as ig_cfg

            def_ver = str(getattr(ig_cfg, "DEFAULT_APP_VERSION", "") or "")
            app_settings = getattr(ig_cfg, "APP_SETTINGS", {}) or {}
            def_entry = app_settings.get(def_ver, {}) if isinstance(app_settings, dict) else {}
            if def_ver and def_entry.get("version_code"):
                candidates.append(
                    (
                        def_ver,
                        str(def_entry["version_code"]),
                        str(def_entry.get("bloks_versioning_id") or ""),
                    )
                )
        except ImportError as exc:
            logger.debug("instagrapi.config unavailable while resolving app version: %s", exc)

        for cand_ver, cand_code, cand_bloks in candidates:
            if _parse_version_tuple(cand_ver) > _parse_version_tuple(profile["app_version"]):
                profile["app_version"] = cand_ver
                profile["version_code"] = cand_code
                if cand_bloks:
                    profile["bloks_versioning_id"] = cand_bloks

        user_agent = self.device_profile.build_user_agent(
            app_version=profile["app_version"],
            version_code=profile["version_code"],
        )
        client.set_device(profile)
        client.set_user_agent(user_agent)

    @staticmethod
    def _apply_compat_shims(client: Client) -> None:
        """Install resilient shims for known instagrapi/Instagram API quirks."""
        orig_pk_fn = getattr(client, "password_publickeys", None)
        if callable(orig_pk_fn):
            client.password_publickeys = lambda: _safe_password_publickeys(client, orig_pk_fn)

        orig_expose_fn = getattr(client, "expose", None)
        if callable(orig_expose_fn):
            client.expose = lambda *args, **kwargs: _safe_expose(orig_expose_fn, *args, **kwargs)

    @staticmethod
    def _client_ids_summary(client: Client) -> str:
        user_id = getattr(client, "user_id", None)
        phone_id = getattr(client, "phone_id", None)
        uuid_val = getattr(client, "uuid", None)
        return f"user_id={user_id}, phone_id={phone_id}, uuid={uuid_val}"

    def _create_base_client(self, config: dict[str, Any]) -> Client:
        """Build a hardened Client with proxy, request delay, and compatibility shims."""
        client = Client()
        client.delay_range = [2, 5]
        self._attach_proxy_if_enabled(client, config)
        self._apply_compat_shims(client)
        return client

    @staticmethod
    def _validate_story_file(image_path: Path) -> Path:
        resolved = Path(image_path)
        if not resolved.is_file():
            raise InstagramUploadError(f"Story image file does not exist: {resolved}")
        if resolved.suffix.lower() not in ALLOWED_STORY_EXTENSIONS:
            raise InstagramUploadError(
                f"Unsupported Story image extension '{resolved.suffix}'; expected JPEG/PNG."
            )
        size = resolved.stat().st_size
        if size <= 0:
            raise InstagramUploadError(f"Story image file is empty: {resolved}")
        if size > MAX_STORY_FILE_BYTES:
            raise InstagramUploadError(
                f"Story image exceeds {MAX_STORY_FILE_BYTES // (1024 * 1024)} MB limit ({size} bytes)."
            )
        return resolved

    def _build_authenticated_client(self, config: dict[str, Any]) -> tuple[Client, SessionStore]:
        """Stage 2: Load persistent session without ever triggering automatic password re-login."""
        store = self._session_store(config)
        client = self._create_base_client(config)
        store.load_into(client)
        self._apply_device_fingerprint(client)
        if self.username:
            client.username = self.username

        if not store.has_valid_auth(client):
            raise LoginRequired(
                f"Session file '{store.path}' lacks authorization_data and sessionid."
            )
        logger.debug("Loaded persistent session (%s).", self._client_ids_summary(client))
        return client, store

    def _run_warmup_stage(self, client: Client, ig_cfg: dict[str, Any]) -> None:
        """Stage 3: Execute 1-2 lightweight read calls with human-like delays before upload."""
        min_delay = max(0.0, float(ig_cfg.get("warmup_min_delay_seconds", 4.0)))
        max_delay = max(min_delay, float(ig_cfg.get("warmup_max_delay_seconds", 12.0)))
        actions_count = max(1, min(2, int(ig_cfg.get("warmup_actions_count", 2))))

        logger.info("Pipeline [Warm-Up]: running %d read action(s)...", actions_count)
        # Primary read action: timeline feed (propagates circuit breakers immediately)
        client.get_timeline_feed()
        pause = random.uniform(min_delay, max_delay)
        logger.debug("Warm-up sleep %.2fs after timeline feed.", pause)
        time.sleep(pause)

        if actions_count >= 2:
            try:
                client.direct_threads(amount=5)
            except CIRCUIT_BREAKER_EXCEPTIONS:
                raise
            except Exception as exc:  # noqa: BLE001 - secondary inbox quirk must not block Story
                logger.warning("Secondary warm-up direct_threads skipped due to non-fatal error: %s", exc)
            pause = random.uniform(min_delay, max_delay)
            logger.debug("Warm-up sleep %.2fs after secondary read.", pause)
            time.sleep(pause)

    def _upload_story_stage(self, client: Client, image_path: Path, store: SessionStore) -> StoryPublishResult:
        """Stage 4: Upload the Story JPEG and verify a non-empty media identifier."""
        logger.info("Pipeline [Upload]: uploading Story '%s'...", image_path.name)
        story = client.photo_upload_to_story(image_path)
        media_id = str(getattr(story, "id", None) or getattr(story, "pk", "") or "")
        pk = str(getattr(story, "pk", None) or media_id)
        if not media_id:
            raise InstagramUploadError(
                "photo_upload_to_story completed without returning a media id/pk."
            )
        return StoryPublishResult(media_id=media_id, pk=pk, session_path=store.path)

    def _trigger_circuit_breaker(self, exc: Exception, slot_info: str) -> None:
        exc_name = type(exc).__name__
        tb_text = traceback.format_exc()
        response_details = None
        resp = getattr(exc, "response", None)
        if resp is not None:
            status_code = getattr(resp, "status_code", "?")
            body_preview = str(getattr(resp, "text", "") or "")[:400]
            response_details = f"HTTP {status_code}: {body_preview}"
        logger.critical(
            "SAFETY CIRCUIT BREAKER [%s] triggered on slot %s: %s",
            exc_name,
            slot_info,
            exc,
            extra={"telegram_handled": True},
        )
        self.notifier.notify_circuit_breaker(
            exception_name=exc_name,
            details=str(exc),
            slot_info=slot_info,
            traceback_text=tb_text,
            response_details=response_details,
        )
        raise InstagramCircuitBreakerError(f"{exc_name}: {exc}") from exc

    def _complete_bloks_two_step_inplace(
        self,
        client: Client,
        context: str,
        raw_code: str,
        payload_hint: dict[str, Any] | None = None,
    ) -> bool:
        """Execute Bloks two-step verification using an existing two_step_verification_context."""
        explicit_method, code = parse_verification_input(raw_code)
        if not code:
            raise InstagramBotError("2FA verification code cannot be empty.")

        hint = payload_hint or {}
        if explicit_method:
            challenge = explicit_method
        elif callable(getattr(client, "_infer_bloks_two_factor_challenge", None)):
            challenge = client._infer_bloks_two_factor_challenge(hint, code)
        else:
            challenge = "backup_codes" if len(re.sub(r"\s+", "", code)) >= 8 else "totp"

        logger.info("Submitting Bloks 2FA verification (method=%s)...", challenge)
        client.bloks_two_step_verification_entrypoint(context)
        client.bloks_two_step_verification_method_picker(context)
        client.bloks_two_step_verification_select_method(context, selected_method=challenge)
        if challenge == "backup_codes":
            client.bloks_two_step_verification_enter_backup_code(context)
            clean_digits = re.sub(r"\D+", "", code)
            code = clean_digits or code
        elif challenge == "totp":
            try:
                client.bloks_two_step_verification_enter_totp_code(context)
            except Exception as exc:  # noqa: BLE001 - optional UI screen before verify_code
                logger.debug("Optional enter_totp_code screen skipped: %s", exc)

        verify_result = client.bloks_two_step_verification_verify_code(
            context, code, challenge=challenge
        )
        return bool(client.bloks_apply_login_response(verify_result))

    @staticmethod
    def _invoke_ap_bloks_step(
        client: Client,
        app_id: str,
        context_data: str,
        domain: str | None = None,
        extra_server_params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Invoke a Bloks two-step verification app or async action with extracted server_params."""
        base_server: dict[str, Any] = dict(extra_server_params or {})
        if context_data and "context_data" not in base_server:
            base_server["context_data"] = context_data

        if "async" in app_id:
            base_server.setdefault("INTERNAL__latency_qpl_marker_id", 36707139)
            base_server.setdefault("INTERNAL__latency_qpl_instance_id", int(time.time() * 1000))
            base_server.setdefault("device_id", client.uuid)
            params = {
                "client_input_params": {
                    "auth_secure_device_id": "",
                    "aac": getattr(client, "caa_aac", ""),
                    "accounts_list": [],
                    "has_whatsapp_installed": 0,
                    "family_device_id": client.phone_id,
                    "device_id": client.android_device_id,
                    "machine_id": client.mid,
                },
                "server_params": base_server,
            }
            return client.bloks_async_action(app_id, params, domain=domain, login=True)

        screen_slug = app_id.rsplit(".", 1)[-1]
        base_server.setdefault("show_close_button", 0)
        base_server.setdefault("device_id", client.uuid)
        base_server.setdefault("INTERNAL_INFRA_screen_id", screen_slug)
        base_server.setdefault("is_dismissable", 1)
        params = {
            "client_input_params": {"aac": getattr(client, "caa_aac", "")},
            "server_params": base_server,
        }
        return client.bloks_app(app_id, params, domain=domain, login=True)

    def _install_interactive_2fa_hooks(
        self,
        client: Client,
        resolve_code: Callable[[str, str, bool], str],
    ) -> None:
        """Enhance real instagrapi.Client Bloks CAA 2FA resolution with full interactive 2SV support."""
        if not hasattr(type(client), "bloks_caa_resolve_two_step_verification"):
            return

        client._captured_2sv_info = {}  # type: ignore[attr-defined]
        orig_extract_ctx = client._extract_two_step_verification_context

        def _wrapped_extract_ctx(data: dict[str, Any]) -> str:
            ctx = orig_extract_ctx(data)
            if ctx:
                return ctx
            captured = getattr(client, "_captured_2sv_info", {}) or {}
            return str(captured.get("two_step_verification_context") or "")

        client._extract_two_step_verification_context = _wrapped_extract_ctx  # type: ignore[method-assign]

        def _submit_ap_code_entry(
            code_context: str,
            pending_code: str,
            domain: str | None,
        ) -> dict[str, Any]:
            ap_submit = "com.bloks.www.ap.two_step_verification.code_entry_async"
            code_result = client.bloks_ap_two_step_verification_code_entry(
                code_context, domain=domain
            )
            submit_context = client.bloks_extract_context_data(code_result, ap_submit)
            if not submit_context:
                return {"logged_in": False, "reason": "missing code_entry_async context_data", "result": code_result}

            screen_info = extract_bloks_screen_info(client, code_result)
            base_hint = (
                "\n".join(screen_info["readable_lines"])
                if screen_info["readable_lines"]
                else f"Enter the verification / 2FA code for @{self.username}:"
            )
            last_res: dict[str, Any] = code_result
            for attempt in range(2):
                if attempt == 0 and pending_code:
                    raw_code = pending_code
                else:
                    msg = base_hint if attempt == 0 else "Code was rejected. Enter a fresh verification / 2FA code:"
                    raw_code = resolve_code("2FA", msg, attempt == 0)
                _, clean_code = parse_verification_input(raw_code)
                try:
                    submit_result = client.bloks_ap_two_step_verification_submit_code(
                        submit_context, clean_code, domain=domain
                    )
                except ChallengeError:
                    raise
                except ClientError as exc:
                    if attempt == 0:
                        logger.warning("2SV code submission attempt 1 failed: %s", exc)
                        continue
                    raise ChallengeError(
                        f"CAA profile-code submission failed: {exc}",
                        response=getattr(exc, "response", None),
                    ) from exc
                last_res = submit_result
                if client.bloks_apply_login_response(submit_result):
                    return {"logged_in": True, "reason": "", "result": submit_result}
                logger.warning("2SV code attempt %d did not return a session.", attempt + 1)
            return {"logged_in": False, "reason": "2SV code rejected", "result": last_res}

        def _interactive_caa_resolve(
            send_result: dict[str, Any],
            verification_code: str = "",
            domain: str | None = None,
        ) -> dict[str, Any]:
            ap_entry = "com.bloks.www.ap.two_step_verification.entrypoint_async"
            ap_code = "com.bloks.www.ap.two_step_verification.code_entry"
            ap_approve = "com.bloks.www.ap.two_step_verification.approve_from_another_device"
            ap_approve_help = "com.bloks.www.ap.two_step_verification.approve_from_another_device_help"

            entry_context = client.bloks_extract_context_data(send_result, ap_entry)
            if not entry_context:
                return {"logged_in": False, "reason": "missing entrypoint context_data"}

            current_payload = client.bloks_ap_two_step_verification_entrypoint(
                entry_context, domain=domain
            )
            pending_code = verification_code.strip()

            for step in range(6):
                if client.bloks_apply_login_response(current_payload):
                    return {"logged_in": True, "reason": "", "result": current_payload}

                # 1) Direct code entry screen
                code_context = client.bloks_extract_context_data(current_payload, ap_code)
                if code_context:
                    return _submit_ap_code_entry(code_context, pending_code, domain)

                info = extract_bloks_screen_info(client, current_payload)
                client._captured_2sv_info = info  # type: ignore[attr-defined]
                if info["readable_lines"] or info["apps"]:
                    logger.info(
                        "Bloks 2SV step %d for @%s: apps=%s | text=%s",
                        step + 1,
                        self.username,
                        info["apps"],
                        " | ".join(info["readable_lines"]),
                    )

                # 2) Direct two_step_verification_context (TOTP / SMS / WhatsApp / Backup)
                tsv_ctx = info.get("two_step_verification_context") or ""
                if tsv_ctx:
                    methods_hint = ", ".join(info["methods"]) or "totp, sms, backup"
                    base_msg = (
                        "\n".join(info["readable_lines"])
                        if info["readable_lines"]
                        else f"Two-factor authentication required for @{self.username}."
                    )
                    base_msg += (
                        f"\n\nEnter 6-digit code (available: {methods_hint}; "
                        "optional prefix e.g. sms:123456 or backup:12345678):"
                    )
                    for attempt in range(2):
                        raw_code = (
                            pending_code
                            if (attempt == 0 and pending_code)
                            else resolve_code(
                                "2FA",
                                base_msg if attempt == 0 else "Previous 2FA code rejected. Enter a fresh code:",
                                attempt == 0,
                            )
                        )
                        try:
                            if self._complete_bloks_two_step_inplace(
                                client, tsv_ctx, raw_code, payload_hint=current_payload
                            ):
                                return {"logged_in": True, "reason": "", "result": current_payload}
                        except Exception as exc:
                            logger.warning("Bloks 2FA attempt %d failed: %s", attempt + 1, exc)
                            if attempt == 1:
                                raise InstagramBotError(f"Bloks 2FA verification failed: {exc}") from exc
                    raise InstagramBotError("Bloks two-factor verification did not return a session.")

                # 3) Approve from another device (trusted phone notification + 'Try another way')
                if ap_approve in info["apps"]:
                    app_contexts = info.get("app_contexts") or {}
                    approve_ctx = (
                        app_contexts.get(ap_approve)
                        or info.get("fallback_context_data")
                        or entry_context
                    )
                    approve_screen: dict[str, Any] = current_payload
                    try:
                        approve_screen = self._invoke_ap_bloks_step(
                            client, ap_approve, approve_ctx, domain=domain
                        )
                        if client.bloks_apply_login_response(approve_screen):
                            return {"logged_in": True, "reason": "", "result": approve_screen}
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Opening approve_from_another_device screen raised: %s", exc)

                    screen_info = extract_bloks_screen_info(client, approve_screen)
                    client._captured_2sv_info = screen_info  # type: ignore[attr-defined]
                    if screen_info["readable_lines"] or screen_info["apps"]:
                        logger.info(
                            "Approve-device screen for @%s: apps=%s | text=%s",
                            self.username,
                            screen_info["apps"],
                            " | ".join(screen_info["readable_lines"]),
                        )

                    # Discover polling actions (prioritize has_been_allowed.async before approve_async)
                    sub_contexts = screen_info.get("app_contexts") or {}
                    raw_polls = [
                        (
                            aid,
                            sub_contexts.get(aid) or screen_info.get("fallback_context_data") or approve_ctx,
                            extract_bloks_server_params(client, approve_screen, aid),
                        )
                        for aid in screen_info["apps"]
                        if aid not in (ap_entry, ap_approve, ap_approve_help)
                        and any(k in aid.lower() for k in ("async", "poll", "check", "approve", "allowed"))
                        and not any(k in aid.lower() for k in ("help", "try_another", "method", "code_entry"))
                    ]
                    poll_actions = sorted(
                        raw_polls,
                        key=lambda item: (0 if "has_been_allowed" in item[0].lower() else 1),
                    )
                    alt_actions = [
                        (
                            aid,
                            sub_contexts.get(aid) or screen_info.get("fallback_context_data") or approve_ctx,
                            extract_bloks_server_params(client, approve_screen, aid),
                        )
                        for aid in screen_info["apps"]
                        if any(
                            k in aid.lower()
                            for k in ("try_another", "method", "picker", "code_entry", "totp", "sms", "backup", "other_way")
                        )
                    ]

                    # If IG_2FA_SECRET is set and an alternative code screen is exposed, jump straight to it
                    if self.totp_secret and (screen_info.get("two_step_verification_context") or alt_actions):
                        if screen_info.get("two_step_verification_context"):
                            current_payload = approve_screen
                            continue
                        alt_app, alt_ctx, alt_params = alt_actions[0]
                        logger.info("Switching from device approval to '%s' (IG_2FA_SECRET configured)...", alt_app)
                        current_payload = self._invoke_ap_bloks_step(
                            client, alt_app, alt_ctx, domain=domain, extra_server_params=alt_params
                        )
                        continue

                    has_alt_option = bool(screen_info.get("two_step_verification_context") or alt_actions)
                    prompt_lines = [
                        line for line in screen_info["readable_lines"] if "why can" not in line.lower()
                    ]
                    header = "\n".join(prompt_lines) if prompt_lines else (
                        f"Instagram requires login approval from your phone/trusted device for @{self.username}."
                    )
                    if has_alt_option:
                        prompt_text = (
                            f"{header}\n\n"
                            "• Option 1: Open Instagram on your phone, tap 'Yes / This was me', "
                            "then leave blank (or type OK) and click OK.\n"
                            "• Option 2: Type 'code' or paste your 6-digit 2FA code (e.g. 123456) "
                            "to switch to code verification."
                        )
                    else:
                        prompt_text = (
                            f"{header}\n\n"
                            "(Instagram only offered phone-notification approval on this screen — no 6-digit code box.)\n\n"
                            "1. Open the Instagram app on your phone (logged into @"
                            f"{self.username}).\n"
                            "2. Tap 'Yes / This was me' on the login approval notification.\n"
                            "3. Leave this box EMPTY (or type OK) and click OK to finish login."
                        )

                    for wait_round in range(4):
                        choice = resolve_code(
                            "APPROVE",
                            prompt_text
                            if wait_round == 0
                            else (
                                "Approval not confirmed yet. Tap 'Yes / This was me' in the Instagram app "
                                "on your phone, then click OK again (or Cancel to abort):"
                            ),
                            False,
                        )
                        choice_low = choice.strip().lower()
                        if choice_low in ("", "ok", "yes", "approved", "done") or not has_alt_option:
                            if choice_low not in ("", "ok", "yes", "approved", "done") and not has_alt_option:
                                logger.info(
                                    "Instagram did not offer code entry on approve_from_another_device; "
                                    "checking phone approval status instead."
                                )
                            # Poll has_been_allowed.async + approve_from_another_device_async + entrypoint
                            advanced_payload: dict[str, Any] | None = None
                            for _poll_i in range(4):
                                for poll_app, poll_ctx, poll_params in poll_actions:
                                    try:
                                        poll_res = self._invoke_ap_bloks_step(
                                            client,
                                            poll_app,
                                            poll_ctx,
                                            domain=domain,
                                            extra_server_params=poll_params,
                                        )
                                        if client.bloks_apply_login_response(poll_res):
                                            return {"logged_in": True, "reason": "", "result": poll_res}
                                        p_info = extract_bloks_screen_info(client, poll_res)
                                        if p_info["apps"] or p_info["readable_lines"]:
                                            logger.info(
                                                "Approval poll [%s]: apps=%s | text=%s",
                                                poll_app.rsplit(".", 1)[-1],
                                                p_info["apps"],
                                                " | ".join(p_info["readable_lines"]),
                                            )
                                        if (
                                            client.bloks_extract_context_data(poll_res, ap_code)
                                            or p_info.get("two_step_verification_context")
                                        ):
                                            advanced_payload = poll_res
                                            break
                                    except Exception as exc:  # noqa: BLE001
                                        logger.debug("Approval poll %s raised: %s", poll_app, exc)
                                if advanced_payload is not None:
                                    break
                                try:
                                    recheck = client.bloks_ap_two_step_verification_entrypoint(
                                        entry_context, domain=domain
                                    )
                                    if client.bloks_apply_login_response(recheck):
                                        return {"logged_in": True, "reason": "", "result": recheck}
                                    r_info = extract_bloks_screen_info(client, recheck)
                                    if (
                                        client.bloks_extract_context_data(recheck, ap_code)
                                        or r_info.get("two_step_verification_context")
                                    ):
                                        advanced_payload = recheck
                                        break
                                except Exception as exc:  # noqa: BLE001
                                    logger.debug("Entrypoint approval recheck raised: %s", exc)
                                time.sleep(2.0)
                            if advanced_payload is not None:
                                current_payload = advanced_payload
                                break
                            continue

                        # User chose 'code' / 'try' or typed a 6-digit 2FA code directly when alt option exists
                        if choice_low not in ("code", "try", "other", "another"):
                            pending_code = choice.strip()
                        if screen_info.get("two_step_verification_context"):
                            current_payload = approve_screen
                            break
                        if alt_actions:
                            alt_app, alt_ctx, alt_params = alt_actions[0]
                            logger.info("Navigating to alternative 2SV Bloks screen: %s", alt_app)
                            current_payload = self._invoke_ap_bloks_step(
                                client, alt_app, alt_ctx, domain=domain, extra_server_params=alt_params
                            )
                            break
                    else:
                        raise InstagramBotError(
                            "Login approval from another device was not confirmed by Instagram. "
                            "Approve the notification on your phone and retry, or use 'Login with SessionID'."
                        )
                    continue

                # 4) Generic alternative 2SV screen (method_selection / try_another_way)
                next_candidates = [
                    (aid, (info.get("app_contexts") or {}).get(aid) or info.get("fallback_context_data") or "")
                    for aid in info["apps"]
                    if aid not in (ap_entry, ap_approve, ap_approve_help)
                    and any(k in aid.lower() for k in ("code_entry", "method", "totp", "sms", "verify"))
                ]
                if next_candidates and next_candidates[0][1]:
                    nxt_app, nxt_ctx = next_candidates[0]
                    logger.info("Following Bloks 2SV step: %s", nxt_app)
                    current_payload = self._invoke_ap_bloks_step(client, nxt_app, nxt_ctx, domain=domain)
                    continue

                break

            info = getattr(client, "_captured_2sv_info", {}) or {}
            hint_detail = (
                " | ".join(info.get("readable_lines") or [])
                or ", ".join(info.get("apps") or [])
                or "unresolved two-step verification screen"
            )
            raise InstagramBotError(
                f"Instagram Bloks two-step verification did not complete ({hint_detail}). "
                "Approve the notification on your phone, configure a residential PROXY_URL, "
                "or use 'Login with SessionID' in the Desktop GUI."
            )

        client.bloks_caa_resolve_two_step_verification = _interactive_caa_resolve  # type: ignore[method-assign]

    def interactive_login(
        self,
        config: dict[str, Any],
        code_provider: Callable[[str, str], str] | None = None,
    ) -> Path:
        """Perform initial interactive login (CLI or GUI) with 2FA/TOTP/Bloks support and save session.json."""
        if not self.username or not self.password:
            raise InstagramBotError(
                "IG_USERNAME and IG_PASSWORD must be set in .env before running login."
            )

        store = self._session_store(config)
        client = self._create_base_client(config)
        self._apply_device_fingerprint(client)

        prompt_fn = code_provider or _interactive_terminal_code_prompt
        totp_used_once = False

        def _resolve_code(kind: str, prompt_message: str, allow_totp: bool = True) -> str:
            nonlocal totp_used_once
            if allow_totp and self.totp_secret and not totp_used_once and kind in ("2FA", "BLOKS_2FA"):
                totp_used_once = True
                generated = generate_totp_code(self.totp_secret)
                logger.info("Auto-generated 6-digit TOTP 2FA code from IG_2FA_SECRET.")
                return f"totp:{generated}"
            entered = prompt_fn(kind, prompt_message).strip()
            if entered == "__CANCEL__":
                raise InstagramBotError("Instagram login cancelled by user.")
            if not entered and kind != "APPROVE":
                raise InstagramBotError("Verification / 2FA code cannot be empty.")
            return entered

        def _challenge_handler(username: str, choice: Any) -> str:
            choice_label = getattr(choice, "name", str(choice))
            raw = _resolve_code(
                "CHALLENGE",
                f"Instagram requested a verification code for @{username} via {choice_label}.",
                False,
            )
            _, clean = parse_verification_input(raw)
            return clean

        client.challenge_code_handler = _challenge_handler
        self._install_interactive_2fa_hooks(client, _resolve_code)

        logger.info(
            "Starting interactive login for @%s (model=%s)...",
            self.username,
            self.device_profile.model,
        )
        logged_in = False
        try:
            logged_in = client.login(self.username, self.password)
        except TwoFactorRequired as exc:
            captured = getattr(client, "_captured_2sv_info", {}) or {}
            ctx = ""
            if callable(getattr(client, "_extract_two_step_verification_context", None)) and hasattr(
                type(client), "bloks_caa_resolve_two_step_verification"
            ):
                ctx = str(
                    client._extract_two_step_verification_context(getattr(exc, "last_json", {}) or {})
                    or captured.get("two_step_verification_context")
                    or ""
                )
            for attempt in range(2):
                prompt_msg = (
                    f"Two-factor authentication is enabled for @{self.username}.\n"
                    "Enter your 6-digit 2FA code (or prefix method: totp:123456, sms:123456, backup:12345678):"
                )
                if attempt > 0:
                    prompt_msg = "Previous 2FA code was rejected. Enter a fresh 2FA code:"
                raw_code = _resolve_code("2FA", prompt_msg, allow_totp=(attempt == 0))
                _, clean_code = parse_verification_input(raw_code)
                try:
                    if ctx:
                        logged_in = self._complete_bloks_two_step_inplace(client, ctx, raw_code)
                        if logged_in and callable(getattr(client, "login_flow", None)):
                            try:
                                client.login_flow()
                            except CIRCUIT_BREAKER_EXCEPTIONS:
                                raise
                            except Exception as flow_exc:  # noqa: BLE001
                                logger.warning("Post-2FA login_flow warning (session still valid): %s", flow_exc)
                    else:
                        logged_in = client.login(
                            self.username, self.password, verification_code=clean_code
                        )
                    if logged_in:
                        break
                except TwoFactorRequired:
                    if attempt == 1:
                        raise
        except InstagramBotError:
            raise
        except Exception as exc:
            caa_outcome = getattr(exc, "caa_initial_outcome", None)
            if isinstance(caa_outcome, dict):
                captured = getattr(client, "_captured_2sv_info", {}) or {}
                screen_text = " | ".join(captured.get("readable_lines") or [])
                apps_text = ", ".join(captured.get("apps") or [])
                two_step_reason = str(
                    (caa_outcome.get("two_step") or {}).get("reason")
                    or caa_outcome.get("reason")
                    or ""
                )
                detail_parts = [p for p in (two_step_reason, screen_text, apps_text) if p]
                raise InstagramBotError(
                    "Instagram CAA login stopped at an interactive two-step verification / "
                    f"checkpoint screen ({'; '.join(detail_parts) or type(exc).__name__}), and legacy login "
                    "is rejected by Instagram. Approve the login notification / use a residential "
                    "PROXY_URL, or use 'Login with SessionID' in the Desktop GUI using your browser "
                    "sessionid cookie."
                ) from exc
            raise

        if not logged_in:
            raise InstagramBotError("Instagram login returned False without raising an exception.")

        saved_path = store.save_from(client)
        logger.info("Persistent session saved to %s (%s).", saved_path, self._client_ids_summary(client))
        return saved_path

    def login_with_sessionid(self, session_id: str, config: dict[str, Any]) -> Path:
        """Initialize persistent session.json using an existing Instagram sessionid cookie."""
        cleaned = session_id.strip().strip('"').strip("'")
        if "%3A" in cleaned or "%3a" in cleaned:
            cleaned = unquote(cleaned)
        if not cleaned:
            raise InstagramBotError("sessionid cannot be empty.")
        if len(cleaned) <= 30 or not re.match(r"^\d+:", cleaned):
            raise InstagramBotError(
                "Invalid sessionid format. Copy the full 'sessionid' cookie value from instagram.com "
                "(it starts with your numeric Instagram user ID followed by ':' or '%3A')."
            )

        store = self._session_store(config)
        client = self._create_base_client(config)
        self._apply_device_fingerprint(client)

        if not client.login_by_sessionid(cleaned):
            raise InstagramBotError("login_by_sessionid returned False.")
        if self.username:
            client.username = self.username

        saved_path = store.save_from(client)
        logger.info(
            "Session initialized via sessionid and saved to %s (%s).",
            saved_path,
            self._client_ids_summary(client),
        )
        return saved_path

    def publish_story(
        self,
        image_path: Path,
        config: dict[str, Any],
        slot_info: str,
    ) -> str:
        """Run the full 5-stage Story publishing pipeline and return the published media_id."""
        ig_cfg = config.get("instagram", {})
        # Stage 1: Local pre-flight validation (before touching network/session)
        validated_image = self._validate_story_file(Path(image_path))

        try:
            # Stage 2: Load persistent session + proxy + device fingerprint + compat shims
            client, store = self._build_authenticated_client(config)

            # Stage 3: Human-like behavioral warm-up
            self._run_warmup_stage(client, ig_cfg)

            # Stage 4: Upload Story
            result = self._upload_story_stage(client, validated_image, store)

            # Stage 5: Atomically persist refreshed cookies/tokens
            store.save_from(client)
            logger.info(
                "Pipeline [Complete]: Story published successfully (media_id=%s, slot=%s).",
                result.media_id,
                slot_info,
            )
            return result.media_id

        except CIRCUIT_BREAKER_EXCEPTIONS as exc:
            self._trigger_circuit_breaker(exc, slot_info)
            raise  # unreachable, satisfies type checker
