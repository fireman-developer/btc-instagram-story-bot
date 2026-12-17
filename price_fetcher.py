"""Resilient real-time Bitcoin price fetcher supporting USD (CoinGecko/Kraken/Binance) and IRT/IRR (Wallex/Nobitex)."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)

COINGECKO_PRICE_URL = "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd"
KRAKEN_TICKER_URL = "https://api.kraken.com/0/public/Ticker?pair=XBTUSD"
BINANCE_TICKER_URL = "https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT"
WALLEX_MARKETS_URL = "https://api.wallex.ir/v1/markets"
NOBITEX_STATS_URL = "https://api.nobitex.ir/market/stats?srcCurrency=btc&dstCurrency=rls"

VALID_PRICE_MODES = {"usd", "irt", "both"}
VALID_IRT_UNITS = {"irt", "irr"}
PERSIAN_DIGITS_TRANS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


class PriceFetchError(RuntimeError):
    """Raised when primary and fallback price APIs fail or return invalid values."""


@dataclass(frozen=True)
class PriceResult:
    """Validated single-currency BTC price payload."""

    price: float
    formatted_price: str
    source: str
    currency: str
    fetched_at: datetime


@dataclass(frozen=True)
class CombinedPriceResult:
    """Combined BTC price payload supporting USD, IRT/IRR, or both."""

    price_mode: str
    usd_price: float | None
    formatted_usd: str | None
    usd_source: str | None
    irt_price: float | None
    formatted_irt: str | None
    irt_source: str | None
    fetched_at: datetime

    @property
    def primary_display(self) -> str:
        """Return a unified display string for the {price} placeholder and DB audit log."""
        if self.price_mode == "usd":
            return self.formatted_usd or ""
        if self.price_mode == "irt":
            return self.formatted_irt or ""
        parts = [p for p in (self.formatted_usd, self.formatted_irt) if p]
        return " | ".join(parts)


def format_numeric_price(
    amount: float | Decimal,
    prefix: str = "",
    suffix: str = "",
    decimal_places: int = 0,
    persian_digits: bool = False,
) -> str:
    """Format a numeric price with strict 3-digit comma grouping from the right."""
    decimals = max(0, int(decimal_places))
    quant = Decimal(1) if decimals == 0 else Decimal(f"1e-{decimals}")
    rounded = Decimal(str(amount)).quantize(quant, rounding=ROUND_HALF_UP)

    if decimals == 0:
        number_str = f"{int(rounded):,}"
    else:
        int_part, dec_part = f"{rounded:.{decimals}f}".split(".")
        number_str = f"{int(int_part):,}.{dec_part}"

    if persian_digits:
        number_str = number_str.translate(PERSIAN_DIGITS_TRANS)
    return f"{prefix}{number_str}{suffix}"


def format_btc_price(price_usd: float, price_cfg: dict[str, Any]) -> str:
    """Format a USD price according to price_cfg."""
    return format_numeric_price(
        amount=price_usd,
        prefix=str(price_cfg.get("currency_symbol", "$")),
        suffix="",
        decimal_places=int(price_cfg.get("decimal_places", 0)),
        persian_digits=False,
    )


def format_irt_price(price_irt: float, price_cfg: dict[str, Any]) -> str:
    """Format an Iranian Toman/Rial price according to price_cfg."""
    unit = str(price_cfg.get("irt_unit", "irt")).strip().lower()
    default_suffix = " تومان" if unit == "irt" else " ریال"
    return format_numeric_price(
        amount=price_irt,
        prefix=str(price_cfg.get("irt_prefix", "")),
        suffix=str(price_cfg.get("irt_suffix", default_suffix)),
        decimal_places=int(price_cfg.get("irt_decimal_places", 0)),
        persian_digits=bool(price_cfg.get("irt_persian_digits", True)),
    )


class PriceFetcher:
    """Fetches BTC spot prices in USD (CoinGecko/Kraken/Binance) and IRT/IRR (Wallex/Nobitex)."""

    def __init__(self, timezone_name: str = "Asia/Tehran") -> None:
        self.tz = ZoneInfo(timezone_name)
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/json",
                "User-Agent": "btc-post-ig-bot/1.0",
            }
        )

    @staticmethod
    def _validate_price(raw_value: Any, min_val: float, max_val: float) -> float:
        try:
            price = float(raw_value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Non-numeric price value: {raw_value!r}") from exc

        if not math.isfinite(price):
            raise ValueError(f"Non-finite price value: {price!r}")
        if price < min_val or price > max_val:
            raise ValueError(
                f"Price {price} outside valid bounds [{min_val}, {max_val}]"
            )
        return price

    def _fetch_coingecko_usd(self, timeout_seconds: int, min_usd: float, max_usd: float) -> float:
        resp = self.session.get(COINGECKO_PRICE_URL, timeout=timeout_seconds)
        resp.raise_for_status()
        payload = resp.json()
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("bitcoin"), dict)
            or "usd" not in payload["bitcoin"]
        ):
            raise ValueError(f"Unexpected CoinGecko response shape: {payload!r}")
        return self._validate_price(payload["bitcoin"]["usd"], min_usd, max_usd)

    def _fetch_kraken_usd(self, timeout_seconds: int, min_usd: float, max_usd: float) -> float:
        resp = self.session.get(KRAKEN_TICKER_URL, timeout=timeout_seconds)
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict):
            raise TypeError(f"Unexpected Kraken response shape: {payload!r}")
        if payload.get("error"):
            raise ValueError(f"Kraken API error: {payload['error']!r}")

        result = payload.get("result")
        if not isinstance(result, dict):
            raise TypeError(f"Missing result in Kraken response: {payload!r}")
        pair_data = result.get("XXBTZUSD") or result.get("XBTUSD")
        if not isinstance(pair_data, dict):
            raise TypeError(f"Missing XXBTZUSD in Kraken response: {payload!r}")
        last_trade = pair_data.get("c")
        if not isinstance(last_trade, list) or not last_trade:
            raise ValueError(f"Missing last trade 'c' in Kraken response: {payload!r}")
        return self._validate_price(last_trade[0], min_usd, max_usd)

    def _fetch_binance_usd(self, timeout_seconds: int, min_usd: float, max_usd: float) -> float:
        resp = self.session.get(BINANCE_TICKER_URL, timeout=timeout_seconds)
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict) or "price" not in payload:
            raise ValueError(f"Unexpected Binance response shape: {payload!r}")
        return self._validate_price(payload["price"], min_usd, max_usd)

    def _fetch_nobitex_irt(
        self,
        timeout_seconds: int,
        min_val: float,
        max_val: float,
        unit: str,
    ) -> float:
        resp = self.session.get(NOBITEX_STATS_URL, timeout=timeout_seconds)
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict) or payload.get("status") != "ok":
            raise ValueError(f"Unexpected Nobitex response status: {payload!r}")

        btc_stats = payload.get("stats", {}).get("btc-rls")
        if not isinstance(btc_stats, dict) or "latest" not in btc_stats:
            raise ValueError(f"Missing btc-rls stats in Nobitex payload: {payload!r}")

        # Nobitex btc-rls reports in Iranian Rials (1 Toman = 10 Rials)
        raw_rls = float(btc_stats["latest"])
        converted = raw_rls / 10.0 if unit == "irt" else raw_rls
        return self._validate_price(converted, min_val, max_val)

    @staticmethod
    def _extract_wallex_btctmn_price(payload: dict[str, Any]) -> Any:
        result = payload.get("result")
        if not isinstance(result, dict):
            raise TypeError(f"Unexpected Wallex result shape: {payload!r}")

        symbols = result.get("symbols")
        if isinstance(symbols, dict) and isinstance(symbols.get("BTCTMN"), dict):
            entry = symbols["BTCTMN"]
            for container_key in ("stats", "marketCap"):
                container = entry.get(container_key)
                if isinstance(container, dict) and "lastPrice" in container:
                    return container["lastPrice"]
            for direct_key in ("lastPrice", "price"):
                if direct_key in entry:
                    return entry[direct_key]

        markets = result.get("markets")
        if isinstance(markets, list):
            for market in markets:
                if isinstance(market, dict) and market.get("symbol") == "BTCTMN":
                    for key in ("price", "lastPrice"):
                        if key in market:
                            return market[key]

        raise ValueError(f"BTCTMN price not found in Wallex payload: {payload!r}")

    def _fetch_wallex_irt(
        self,
        timeout_seconds: int,
        min_val: float,
        max_val: float,
        unit: str,
    ) -> float:
        resp = self.session.get(WALLEX_MARKETS_URL, timeout=timeout_seconds)
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict):
            raise TypeError(f"Unexpected Wallex response shape: {payload!r}")

        # Wallex BTCTMN reports in Iranian Tomans (1 Toman = 10 Rials)
        raw_tmn = float(self._extract_wallex_btctmn_price(payload))
        converted = raw_tmn * 10.0 if unit == "irr" else raw_tmn
        return self._validate_price(converted, min_val, max_val)

    def _retry_source(
        self,
        source_name: str,
        fetcher_fn: Callable[[], float],
        max_retries: int,
        backoff_base: float,
    ) -> float:
        last_error: Exception | None = None
        for attempt in range(max_retries):
            try:
                price = fetcher_fn()
                logger.info("Fetched BTC price %s from %s", f"{price:,.2f}", source_name)
                return price
            except (requests.RequestException, ValueError, TypeError) as exc:
                last_error = exc
                logger.warning(
                    "%s fetch attempt %d/%d failed: %s",
                    source_name,
                    attempt + 1,
                    max_retries,
                    exc,
                )
                if attempt + 1 < max_retries:
                    time.sleep(backoff_base * (2**attempt))
        assert last_error is not None
        raise last_error

    def _fetch_from_sources(
        self,
        label: str,
        sources: list[tuple[str, Callable[[], float]]],
        max_retries: int,
        backoff_base: float,
    ) -> tuple[float, str]:
        errors: list[str] = []
        for source_name, fn in sources:
            try:
                price = self._retry_source(
                    source_name=source_name,
                    fetcher_fn=fn,
                    max_retries=max_retries,
                    backoff_base=backoff_base,
                )
                return price, source_name
            except (requests.RequestException, ValueError, TypeError) as exc:
                errors.append(f"{source_name}: {exc}")
                logger.warning("Switching from %s after retries exhausted.", source_name)

        raise PriceFetchError(
            f"Failed to fetch {label} BTC price from all sources (" + " | ".join(errors) + ")"
        )

    def fetch_price(self, price_cfg: dict[str, Any]) -> PriceResult:
        """Fetch and format the current BTC/USD price via CoinGecko with Kraken and Binance fallbacks."""
        timeout_seconds = int(price_cfg.get("request_timeout_seconds", 10))
        max_retries = max(1, int(price_cfg.get("max_retries", 3)))
        backoff_base = float(price_cfg.get("backoff_base_seconds", 2.0))
        min_usd = float(price_cfg.get("min_valid_usd", 1000.0))
        max_usd = float(price_cfg.get("max_valid_usd", 10_000_000.0))

        price, source = self._fetch_from_sources(
            label="USD",
            sources=[
                ("CoinGecko", lambda: self._fetch_coingecko_usd(timeout_seconds, min_usd, max_usd)),
                ("Kraken", lambda: self._fetch_kraken_usd(timeout_seconds, min_usd, max_usd)),
                ("Binance", lambda: self._fetch_binance_usd(timeout_seconds, min_usd, max_usd)),
            ],
            max_retries=max_retries,
            backoff_base=backoff_base,
        )
        return PriceResult(
            price=price,
            formatted_price=format_btc_price(price, price_cfg),
            source=source,
            currency="USD",
            fetched_at=datetime.now(self.tz),
        )

    def fetch_irt_price(self, price_cfg: dict[str, Any]) -> PriceResult:
        """Fetch and format the current BTC/IRT or BTC/IRR price via Wallex with Nobitex fallback."""
        unit = str(price_cfg.get("irt_unit", "irt")).strip().lower()
        if unit not in VALID_IRT_UNITS:
            raise ValueError(f"Unsupported irt_unit '{unit}'; expected one of {sorted(VALID_IRT_UNITS)}.")

        timeout_seconds = int(price_cfg.get("request_timeout_seconds", 10))
        max_retries = max(1, int(price_cfg.get("max_retries", 3)))
        backoff_base = float(price_cfg.get("backoff_base_seconds", 2.0))
        min_irt = float(price_cfg.get("min_valid_irt", 100_000_000.0))
        max_irt = float(price_cfg.get("max_valid_irt", 10_000_000_000_000.0))

        price, source = self._fetch_from_sources(
            label=unit.upper(),
            sources=[
                (
                    "Wallex",
                    lambda: self._fetch_wallex_irt(timeout_seconds, min_irt, max_irt, unit),
                ),
                (
                    "Nobitex",
                    lambda: self._fetch_nobitex_irt(timeout_seconds, min_irt, max_irt, unit),
                ),
            ],
            max_retries=max_retries,
            backoff_base=backoff_base,
        )
        return PriceResult(
            price=price,
            formatted_price=format_irt_price(price, price_cfg),
            source=source,
            currency=unit.upper(),
            fetched_at=datetime.now(self.tz),
        )

    def fetch_prices(self, price_cfg: dict[str, Any], price_mode: str = "usd") -> CombinedPriceResult:
        """Fetch USD, IRT/IRR, or both BTC prices according to price_mode."""
        mode = str(price_mode).strip().lower()
        if mode not in VALID_PRICE_MODES:
            raise ValueError(
                f"Unsupported price_mode '{price_mode}'; expected one of {sorted(VALID_PRICE_MODES)}."
            )

        usd_res = self.fetch_price(price_cfg) if mode in ("usd", "both") else None
        irt_res = self.fetch_irt_price(price_cfg) if mode in ("irt", "both") else None

        return CombinedPriceResult(
            price_mode=mode,
            usd_price=usd_res.price if usd_res else None,
            formatted_usd=usd_res.formatted_price if usd_res else None,
            usd_source=usd_res.source if usd_res else None,
            irt_price=irt_res.price if irt_res else None,
            formatted_irt=irt_res.formatted_price if irt_res else None,
            irt_source=irt_res.source if irt_res else None,
            fetched_at=datetime.now(self.tz),
        )
