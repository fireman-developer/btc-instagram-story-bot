"""Production-grade Instagram Story client with staged upload pipeline and instagrapi compatibility shims."""

from __future__ import annotations

import logging
import os
import random
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from instagrapi import Client
from instagrapi.exceptions import (
    ChallengeRequired,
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
    while True:
        code = input("Enter verification code: ").strip()
        if code:
            return code
        print("Verification code cannot be empty. Please try again.")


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
                f"Session file '{self.path}' not found. Run '--login-only' or log in via the Web UI."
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
    ) -> None:
        self.username = (username or "").strip()
        self.password = password or ""
        self.proxy_url = (proxy_url or "").strip()
        self.notifier = notifier
        self.device_profile = device_profile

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

    def interactive_login(
        self,
        config: dict[str, Any],
        code_provider: Callable[[str, str], str] | None = None,
    ) -> Path:
        """Perform initial interactive login (CLI or Web UI) and atomically persist session.json."""
        if not self.username or not self.password:
            raise InstagramBotError(
                "IG_USERNAME and IG_PASSWORD must be set in .env before running login."
            )

        store = self._session_store(config)
        client = self._create_base_client(config)
        self._apply_device_fingerprint(client)

        prompt_fn = code_provider or _interactive_terminal_code_prompt

        def _challenge_handler(username: str, choice: Any) -> str:
            choice_label = getattr(choice, "name", str(choice))
            return prompt_fn(
                "CHALLENGE",
                f"Instagram requested a verification code for @{username} via {choice_label}.",
            )

        client.challenge_code_handler = _challenge_handler

        logger.info(
            "Starting interactive login for @%s (model=%s)...",
            self.username,
            self.device_profile.model,
        )
        try:
            logged_in = client.login(self.username, self.password)
        except TwoFactorRequired:
            code = prompt_fn(
                "2FA",
                f"Two-factor authentication is enabled for @{self.username}. Enter your 6-digit 2FA code:",
            ).strip()
            if not code:
                raise InstagramBotError("2FA verification code cannot be empty.")
            logged_in = client.login(self.username, self.password, verification_code=code)
        except Exception as exc:
            caa_outcome = getattr(exc, "caa_initial_outcome", None)
            if isinstance(caa_outcome, dict):
                two_step_reason = str(
                    (caa_outcome.get("two_step") or {}).get("reason")
                    or caa_outcome.get("reason")
                    or ""
                )
                raise InstagramBotError(
                    "Instagram CAA login stopped at an interactive two-step verification / "
                    f"checkpoint screen ({two_step_reason or type(exc).__name__}), and legacy login "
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
        if "%3A" in cleaned or "%3a" in cleaned or "%" in cleaned:
            cleaned = unquote(cleaned)
        if not cleaned:
            raise InstagramBotError("sessionid cannot be empty.")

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
