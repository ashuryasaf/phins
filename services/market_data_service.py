from __future__ import annotations

import csv
import io
import math
import os
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional

import requests


@dataclass
class CachedValue:
    value: Any
    expires_at: float


def no_live_price(quote: Optional[Dict[str, Any]], symbol: Any = "") -> Dict[str, Any]:
    """What a refused trade answers when ``trade_quote`` found no dated live quote."""
    quote = quote if isinstance(quote, dict) else {}
    wanted = str(quote.get("symbol") or symbol or "").strip().upper()
    named = f" for {wanted}" if wanted else ""
    return {
        "success": False,
        "error": f"No live price is available{named}. The trade was not made.",
        "code": "no_live_price",
        "symbol": wanted,
        "reason": quote.get("reason") or "no_quote",
        # The date of the last price there is, when the refusal is for its age.
        **({"last_price_date": quote["date"]} if quote.get("date") else {}),
    }


def quote_stamp(quote: Dict[str, Any]) -> Dict[str, Any]:
    """What a trade keeps of the quote it was priced from: the source, the market date and time, and the read."""
    return {
        "price_source": quote.get("source"),
        "price_date": quote.get("date"),
        "price_time": quote.get("time"),
        "price_read_at": quote.get("as_of"),
    }


class MarketDataService:
    """
    Real-time multi-asset market data service with integrity safeguards.

    Provider order:
    1) Optional enterprise Bloomberg/Reuters adapters (via env URLs)
    2) Securities: Alpaca (ALPACA_API_KEY/ALPACA_SECRET_KEY) → Alpha Vantage
       (ALPHA_VANTAGE_API_KEY) → Stooq (keyless)
    3) Reliable public fallbacks:
       - Crypto: CoinGecko
       - Stocks/Bonds/Indexes/ETFs: Stooq
       - FX rates: Frankfurter (ECB-backed)
    """

    COINGECKO_IDS: Dict[str, str] = {
        "BTC": "bitcoin",
        "ETH": "ethereum",
        "USDT": "tether",
        "USDC": "usd-coin",
        "SOL": "solana",
        "BNB": "binancecoin",
        "XRP": "ripple",
        "ADA": "cardano",
        "DOGE": "dogecoin",
        "AVAX": "avalanche-2",
        "DOT": "polkadot",
        "LINK": "chainlink",
        "MATIC": "matic-network",
    }

    CURRENCY_CODES = {
        "USD",
        "EUR",
        "GBP",
        "JPY",
        "CHF",
        "ILS",
        "AUD",
        "CAD",
        "NZD",
        "SEK",
        "NOK",
    }

    SYMBOL_CLASS_OVERRIDES: Dict[str, str] = {
        # Equities / ETFs
        "SPY": "equity",
        "QQQ": "equity",
        "VTI": "equity",
        "VXUS": "equity",
        "VWO": "equity",
        "AAPL": "equity",
        "MSFT": "equity",
        "NVDA": "equity",
        "GOOGL": "equity",
        "AMZN": "equity",
        "META": "equity",
        "TSLA": "equity",
        # Bonds / bond ETFs
        "BND": "bond",
        "TLT": "bond",
        "SHY": "bond",
        "LQD": "bond",
        "HYG": "bond",
        "EMB": "bond",
        "TIPS": "bond",
        "MUB": "bond",
        # Commodities / commodity ETFs
        "GLD": "commodity",
        "SLV": "commodity",
        "USO": "commodity",
        "UNG": "commodity",
        "CPER": "commodity",
        "PALL": "commodity",
        "CORN": "commodity",
        "WEAT": "commodity",
        # Indexes
        "^SPX": "index",
        "^NDX": "index",
        "^DJI": "index",
        "^FTSE": "index",
        "^DAX": "index",
        "^TA125": "index",
        # FX pairs
        "EURUSD": "currency_pair",
        "GBPUSD": "currency_pair",
        "USDJPY": "currency_pair",
        "USDCHF": "currency_pair",
        "AUDUSD": "currency_pair",
        "USDCAD": "currency_pair",
    }

    STOOQ_SYMBOL_MAP: Dict[str, str] = {
        "^SPX": "^spx",
        "^NDX": "^ndq",
        "^DJI": "^dji",
        "^FTSE": "^ukx",
        "^DAX": "^dax",
        "^TA125": "^ta125",
    }

    # Maximum acceptable single-update move before using last good value.
    OUTLIER_THRESHOLD_BY_CLASS: Dict[str, float] = {
        "crypto": 0.80,
        "equity": 0.35,
        "bond": 0.20,
        "commodity": 0.35,
        "index": 0.25,
        "currency": 0.10,
        "currency_pair": 0.10,
    }

    # A quote that carries its market date is a current price only this many
    # days after that date. The limits cover a weekend with a market holiday on
    # either side (and the ECB's Easter break); an older date means the
    # provider answered with a price from an earlier session.
    MAX_QUOTE_AGE_DAYS_BY_CLASS: Dict[str, int] = {
        "equity": 5,
        "bond": 5,
        "commodity": 5,
        "index": 5,
        "currency": 6,
        "currency_pair": 6,
    }

    # Stooq is asked one symbol at a time. When it refuses or does not answer,
    # it is left alone for this long, so a page is not held for one timeout per
    # symbol on every load.
    STOOQ_PAUSE_SECONDS = 600

    # A crypto quote carries the time its provider last updated the price. A
    # customer trade is priced from it only this long after that time.
    MAX_TRADE_QUOTE_AGE_SECONDS = 900

    def __init__(self, cache_ttl_seconds: int = 30, timeout_seconds: int = 8):
        self._ttl = cache_ttl_seconds
        self._timeout = timeout_seconds
        self._cache: Dict[str, CachedValue] = {}
        self._last_good_quotes: Dict[str, float] = {}
        self._stooq_paused_until = 0.0
        self._stooq_fault = ""

    # ---------------------------------------------------------------------
    # Compatibility methods used elsewhere in the codebase
    # ---------------------------------------------------------------------
    def get_crypto_prices_usd(self, symbols: List[str]) -> Dict[str, Any]:
        symbols_norm = self._normalize_symbols(symbols)
        result = self.get_multi_asset_quotes(symbols_norm, provider_preference="auto")
        prices = {}
        for symbol in symbols_norm:
            quote = result["quotes"].get(symbol)
            if not quote:
                continue
            if quote.get("asset_class") != "crypto":
                continue
            if quote.get("status") not in ("ok", "stale_last_good"):
                continue
            prices[symbol] = quote["price"]

        unknown = [s for s in symbols_norm if s not in self.COINGECKO_IDS]
        return {
            "source": result.get("provider", "public"),
            "prices": prices,
            "unknown": unknown,
            "timestamp": result.get("timestamp"),
            "integrity": result.get("integrity", {}),
        }

    def get_index_quotes(self, symbols: List[str]) -> Dict[str, Any]:
        symbols_requested = [str(s or "").strip() for s in symbols if str(s or "").strip()]
        symbols_norm = self._normalize_symbols(symbols_requested)
        result = self.get_multi_asset_quotes(symbols_norm, provider_preference="auto")

        quotes: Dict[str, Any] = {}
        for requested in symbols_requested:
            symbol = requested.upper()
            normalized_key = requested.lower()
            quote = result["quotes"].get(symbol)
            if not quote or quote.get("status") == "unavailable":
                quotes[normalized_key] = {"status": "unavailable"}
                continue
            quotes[normalized_key] = {
                "status": quote.get("status", "ok"),
                "date": quote.get("date"),
                "time": quote.get("time"),
                "open": quote.get("open"),
                "high": quote.get("high"),
                "low": quote.get("low"),
                "close": quote.get("price"),
                "volume": quote.get("volume"),
                "source": quote.get("source", "stooq"),
            }

        return {
            "source": result.get("provider", "public"),
            "quotes": quotes,
            "timestamp": result.get("timestamp"),
            "integrity": result.get("integrity", {}),
        }

    # ---------------------------------------------------------------------
    # New multi-asset quote API used by dashboards
    # ---------------------------------------------------------------------
    def get_multi_asset_quotes(
        self, symbols: List[str], provider_preference: str = "auto"
    ) -> Dict[str, Any]:
        symbols_norm = self._normalize_symbols(symbols)
        cache_key = f"multi:{provider_preference.lower()}:{','.join(symbols_norm)}"
        cached = self._get_cached(cache_key)
        if cached is not None:
            return cached

        if not symbols_norm:
            empty = {
                "provider": "public",
                "timestamp": self._now_iso(),
                "quotes": {},
                "prices": {},
                "unknown": [],
                "integrity": {
                    "validated_count": 0,
                    "outliers_blocked": [],
                    "source_breakdown": {},
                },
            }
            self._set_cached(cache_key, empty)
            return empty

        provider = provider_preference.strip().lower()
        provider_used = "public"
        quotes: Dict[str, Dict[str, Any]] = {}
        unknown: List[str] = []
        outliers: List[Dict[str, Any]] = []

        remaining = list(symbols_norm)

        if provider in {"bloomberg", "reuters"}:
            enterprise_quotes = self._fetch_enterprise_quotes(remaining, provider)
            if enterprise_quotes:
                provider_used = provider
                quotes.update(enterprise_quotes)
                remaining = [s for s in remaining if s not in enterprise_quotes]
            else:
                provider_used = f"{provider}_fallback"

        crypto_symbols = [s for s in remaining if self._classify_symbol(s) == "crypto"]
        fx_symbols = [
            s
            for s in remaining
            if self._classify_symbol(s) in {"currency", "currency_pair"}
        ]
        security_symbols = [s for s in remaining if s not in set(crypto_symbols + fx_symbols)]

        quotes.update(self._fetch_public_crypto_quotes(crypto_symbols))
        quotes.update(self._fetch_public_fx_quotes(fx_symbols))

        # Securities provider order: Alpaca (broker data API, no daily quota)
        # → Alpha Vantage (when configured) → Stooq (keyless public fallback).
        alpaca_quotes = self._fetch_alpaca_quotes(security_symbols)
        quotes.update(alpaca_quotes)
        remaining_securities = [s for s in security_symbols if s not in alpaca_quotes]
        av_quotes = self._fetch_alpha_vantage_quotes(remaining_securities)
        quotes.update(av_quotes)
        av_fetched = set(av_quotes.keys())
        stooq_remaining = [s for s in remaining_securities if s not in av_fetched]
        if stooq_remaining:
            quotes.update(self._fetch_public_stooq_quotes(stooq_remaining))

        # Integrity guardrails: block invalid / outlier updates.
        for symbol in symbols_norm:
            raw = quotes.get(symbol)
            if not raw:
                unknown.append(symbol)
                continue
            quotes[symbol] = self._enforce_integrity(symbol, raw, outliers)

        prices = {
            symbol: quote["price"]
            for symbol, quote in quotes.items()
            if quote.get("status") in ("ok", "stale_last_good")
            and self._safe_float(quote.get("price")) is not None
        }

        result = {
            "provider": provider_used,
            "timestamp": self._now_iso(),
            "quotes": quotes,
            "prices": prices,
            "unknown": unknown,
            "integrity": {
                "validated_count": len(prices),
                "outliers_blocked": outliers,
                "stale": sorted(
                    symbol for symbol, quote in quotes.items() if quote.get("status") == "stale"
                ),
                "source_breakdown": self._source_breakdown(quotes),
                "providers_paused": self._providers_paused(),
            },
        }
        self._set_cached(cache_key, result)
        return result

    # ---------------------------------------------------------------------
    # The quote a customer trade is priced from
    # ---------------------------------------------------------------------
    def trade_quote(self, symbol: Any) -> Dict[str, Any]:
        """The dated live quote a buy or sell of ``symbol`` is priced from, or why there is none.

        ``ok`` is true only for a price a provider returned on this read (within
        the quote cache) that passed the integrity checks and that the market
        made now: a security or a currency price dated today (UTC), a crypto
        price last updated within ``MAX_TRADE_QUOTE_AGE_SECONDS``. A held
        last-good price, the close of an earlier session, and a price with no
        date are not that.
        """
        wanted = str(symbol or "").strip().upper()
        return self.trade_quotes([wanted]).get(wanted) or self._no_trade_quote(wanted, "no_symbol")

    def trade_quotes(self, symbols: List[Any]) -> Dict[str, Dict[str, Any]]:
        """``trade_quote`` for several symbols on one read of the providers."""
        wanted = self._normalize_symbols([str(symbol or "") for symbol in symbols])
        if not wanted:
            return {}
        result = self.get_multi_asset_quotes(wanted, provider_preference="auto")
        quotes = result.get("quotes") or {}
        return {symbol: self._judge_trade_quote(symbol, quotes.get(symbol)) for symbol in wanted}

    def _no_trade_quote(self, symbol: str, reason: str, quote: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        refusal: Dict[str, Any] = {"ok": False, "symbol": symbol, "reason": reason}
        for key in ("status", "date", "source"):
            if quote and quote.get(key):
                refusal[key] = quote[key]
        return refusal

    def _judge_trade_quote(self, symbol: str, quote: Any) -> Dict[str, Any]:
        if not isinstance(quote, dict):
            return self._no_trade_quote(symbol, "no_quote")
        status = quote.get("status")
        if status != "ok":
            reason = {"stale": "earlier_session", "stale_last_good": "held_price"}.get(status, "no_quote")
            return self._no_trade_quote(symbol, reason, quote)
        price = self._safe_float(quote.get("price"))
        if price is None or price <= 0:
            return self._no_trade_quote(symbol, "no_quote", quote)
        market_date = str(quote.get("date") or "")[:10]
        age_days = self._age_days(market_date)
        if age_days is None:
            return self._no_trade_quote(symbol, "undated", quote)
        if quote.get("asset_class") != "crypto":
            # A security or a currency is quoted by market date. The quote is
            # live only on that date: the close of an earlier session, however
            # recent, is the last price and not a live one. A market east of
            # UTC can already be on tomorrow's date.
            if age_days > 0:
                return self._no_trade_quote(symbol, "earlier_session", quote)
            if age_days < -1:
                return self._no_trade_quote(symbol, "undated", quote)
        else:
            try:
                quoted_at = datetime.fromisoformat(str(quote.get("quoted_at") or ""))
            except ValueError:
                return self._no_trade_quote(symbol, "undated", quote)
            if quoted_at.tzinfo is None:
                quoted_at = quoted_at.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - quoted_at).total_seconds() > self.MAX_TRADE_QUOTE_AGE_SECONDS:
                return self._no_trade_quote(symbol, "too_old", quote)
        return {
            "ok": True,
            "symbol": symbol,
            "price": price,
            "date": market_date,
            "time": quote.get("time"),
            "quoted_at": quote.get("quoted_at"),
            "as_of": quote.get("as_of"),
            "source": quote.get("source"),
            "asset_class": quote.get("asset_class"),
        }

    # ---------------------------------------------------------------------
    # Enterprise provider hooks (optional)
    # ---------------------------------------------------------------------
    def _fetch_enterprise_quotes(
        self, symbols: List[str], provider: str
    ) -> Dict[str, Dict[str, Any]]:
        endpoint, api_key = self._enterprise_config(provider)
        if not endpoint or not symbols:
            return {}

        headers = {"Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        try:
            resp = requests.get(
                endpoint,
                params={"symbols": ",".join(symbols)},
                headers=headers,
                timeout=self._timeout,
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception:
            return {}

        parsed: Dict[str, Dict[str, Any]] = {}
        entries = self._extract_quote_entries(payload)
        for entry in entries:
            symbol = str(
                entry.get("symbol")
                or entry.get("ticker")
                or entry.get("security")
                or entry.get("ric")
                or ""
            ).upper()
            if not symbol:
                continue
            price = self._safe_float(
                entry.get("price")
                if entry.get("price") is not None
                else entry.get("last")
            )
            if price is None or price <= 0:
                continue

            bid = self._safe_float(entry.get("bid"))
            ask = self._safe_float(entry.get("ask"))
            change_pct = self._safe_float(
                entry.get("change_pct")
                if entry.get("change_pct") is not None
                else entry.get("pctChange")
            )
            parsed[symbol] = {
                "symbol": symbol,
                "asset_class": self._classify_symbol(symbol),
                "price": price,
                "bid": bid,
                "ask": ask,
                "change_pct": change_pct,
                "source": provider,
                "as_of": entry.get("timestamp")
                or entry.get("as_of")
                or self._now_iso(),
            }
        return parsed

    def _enterprise_config(self, provider: str) -> tuple[Optional[str], Optional[str]]:
        if provider == "bloomberg":
            return (
                os.environ.get("PHINS_BLOOMBERG_QUOTES_API_URL")
                or os.environ.get("BLOOMBERG_QUOTES_API_URL"),
                os.environ.get("PHINS_BLOOMBERG_API_KEY")
                or os.environ.get("BLOOMBERG_API_KEY"),
            )
        if provider == "reuters":
            return (
                os.environ.get("PHINS_REUTERS_QUOTES_API_URL")
                or os.environ.get("REUTERS_QUOTES_API_URL"),
                os.environ.get("PHINS_REUTERS_API_KEY")
                or os.environ.get("REUTERS_API_KEY"),
            )
        return None, None

    def _extract_quote_entries(self, payload: Any) -> List[Dict[str, Any]]:
        if isinstance(payload, list):
            return [p for p in payload if isinstance(p, dict)]
        if not isinstance(payload, dict):
            return []
        if isinstance(payload.get("quotes"), dict):
            return [
                {"symbol": symbol, **(quote if isinstance(quote, dict) else {"price": quote})}
                for symbol, quote in payload["quotes"].items()
            ]
        if isinstance(payload.get("quotes"), list):
            return [p for p in payload["quotes"] if isinstance(p, dict)]
        if isinstance(payload.get("data"), list):
            return [p for p in payload["data"] if isinstance(p, dict)]
        return []

    # ---------------------------------------------------------------------
    # Alpaca provider (primary for securities when broker keys are set)
    # ---------------------------------------------------------------------
    def _fetch_alpaca_quotes(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """Fetch security quotes from Alpaca daily bars (IEX feed).

        Tried before Alpha Vantage because the Alpaca data API carries no
        meaningful daily quota. Index symbols (``^...``) are skipped — Alpaca
        serves stocks/ETFs only, so those fall through to Stooq.
        """
        tradable = [s for s in symbols if not s.startswith("^")]
        if not tradable:
            return {}
        try:
            from services.trading_platform_service import get_trading_platform
            tp = get_trading_platform()
        except Exception:
            return {}
        if not getattr(tp, "is_connected", False):
            return {}

        quotes: Dict[str, Dict[str, Any]] = {}
        for symbol in tradable:
            try:
                bars = tp.get_bars(symbol, "1Day", 2)
            except Exception:
                continue
            if not bars:
                continue
            last = bars[-1]
            close = self._safe_float(last.get("close"))
            if close is None or close <= 0:
                continue
            market_date = str(last.get("date") or "")[:10] or None
            if self._too_old(self._classify_symbol(symbol), market_date):
                # Not this symbol's latest session: leave it to the next provider.
                continue
            prev_close = (
                self._safe_float(bars[-2].get("close")) if len(bars) >= 2 else None
            )
            change_pct = None
            if prev_close is not None and prev_close > 0:
                change_pct = ((close - prev_close) / prev_close) * 100.0
            quotes[symbol] = {
                "symbol": symbol,
                "asset_class": self._classify_symbol(symbol),
                "price": close,
                "open": self._safe_float(last.get("open")),
                "high": self._safe_float(last.get("high")),
                "low": self._safe_float(last.get("low")),
                "volume": self._safe_float(last.get("volume")),
                "change_pct": change_pct,
                "source": "alpaca",
                "date": market_date,
                "as_of": self._now_iso(),
            }
        return quotes

    # ---------------------------------------------------------------------
    # Alpha Vantage provider (used for equities Alpaca could not serve)
    # ---------------------------------------------------------------------
    def _fetch_alpha_vantage_quotes(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """Fetch equity quotes from Alpha Vantage as primary source."""
        try:
            from services.alpha_vantage_service import get_alpha_vantage_service
            av = get_alpha_vantage_service()
        except Exception:
            return {}

        quotes: Dict[str, Dict[str, Any]] = {}
        for symbol in symbols:
            try:
                q = av.get_quote(symbol)
                if q and q.get("price") and q["price"] > 0:
                    if self._too_old(self._classify_symbol(symbol), q.get("latest_trading_day")):
                        continue
                    quotes[symbol] = {
                        "symbol": symbol,
                        "asset_class": self._classify_symbol(symbol),
                        "price": q["price"],
                        "open": q.get("open"),
                        "high": q.get("high"),
                        "low": q.get("low"),
                        "volume": q.get("volume"),
                        "change_pct": self._safe_float(q.get("change_percent")),
                        "source": "alpha_vantage",
                        "date": q.get("latest_trading_day"),
                        "as_of": self._now_iso(),
                    }
            except Exception:
                pass
        return quotes

    # ---------------------------------------------------------------------
    # Public providers
    # ---------------------------------------------------------------------
    def _fetch_public_crypto_quotes(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        if not symbols:
            return {}

        id_to_symbol: Dict[str, str] = {}
        for symbol in symbols:
            coin_id = self.COINGECKO_IDS.get(symbol)
            if coin_id:
                id_to_symbol[coin_id] = symbol

        if not id_to_symbol:
            return {}

        try:
            resp = requests.get(
                "https://api.coingecko.com/api/v3/simple/price",
                params={
                    "ids": ",".join(id_to_symbol.keys()),
                    "vs_currencies": "usd",
                    "include_24hr_change": "true",
                    "include_last_updated_at": "true",
                },
                timeout=self._timeout,
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception:
            return {}

        quotes: Dict[str, Dict[str, Any]] = {}
        for coin_id, symbol in id_to_symbol.items():
            coin_data = payload.get(coin_id) or {}
            price = self._safe_float(coin_data.get("usd"))
            if price is None or price <= 0:
                continue
            change_pct = self._safe_float(coin_data.get("usd_24h_change"))
            quotes[symbol] = {
                "symbol": symbol,
                "asset_class": "crypto",
                "price": price,
                "change_pct": change_pct,
                "source": "coingecko",
                "as_of": self._now_iso(),
            }
            updated = self._safe_float(coin_data.get("last_updated_at"))
            if updated is not None and updated > 0:
                try:
                    quoted_at = datetime.fromtimestamp(updated, timezone.utc)
                except (OverflowError, OSError, ValueError):
                    continue
                quotes[symbol].update(
                    date=quoted_at.date().isoformat(),
                    time=quoted_at.strftime("%H:%M:%S"),
                    quoted_at=quoted_at.isoformat(),
                )
        return quotes

    def _fetch_public_fx_quotes(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        quotes: Dict[str, Dict[str, Any]] = {}
        for symbol in symbols:
            base_ccy: Optional[str] = None
            quote_ccy: Optional[str] = None

            if len(symbol) == 3 and symbol in self.CURRENCY_CODES and symbol != "USD":
                base_ccy = symbol
                quote_ccy = "USD"
            elif (
                len(symbol) == 6
                and symbol[:3] in self.CURRENCY_CODES
                and symbol[3:] in self.CURRENCY_CODES
            ):
                base_ccy = symbol[:3]
                quote_ccy = symbol[3:]

            if not base_ccy or not quote_ccy:
                continue

            try:
                resp = requests.get(
                    "https://api.frankfurter.app/latest",
                    params={"from": base_ccy, "to": quote_ccy},
                    timeout=self._timeout,
                )
                resp.raise_for_status()
                payload = resp.json()
            except Exception:
                continue

            rates = payload.get("rates") or {}
            price = self._safe_float(rates.get(quote_ccy))
            if price is None or price <= 0:
                continue

            quotes[symbol] = {
                "symbol": symbol,
                "asset_class": self._classify_symbol(symbol),
                "price": price,
                "source": "frankfurter_ecb",
                "date": payload.get("date"),
                "as_of": self._now_iso(),
            }
        return quotes

    def _fetch_public_stooq_quotes(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        quotes: Dict[str, Dict[str, Any]] = {}
        if time.monotonic() < self._stooq_paused_until:
            return quotes
        for symbol in symbols:
            stooq_symbol = self._to_stooq_symbol(symbol)
            try:
                resp = requests.get(
                    "https://stooq.com/q/l/",
                    params={"s": stooq_symbol, "f": "sd2t2ohlcv", "h": "", "e": "csv"},
                    timeout=self._timeout,
                )
                resp.raise_for_status()
                row = next(csv.DictReader(io.StringIO(resp.text.strip())), None)
            except Exception as exc:
                # The source itself failed. The symbols left would each wait for the same answer.
                status = getattr(getattr(exc, "response", None), "status_code", None)
                self._stooq_fault = f"HTTP {status}" if status else type(exc).__name__
                self._stooq_paused_until = time.monotonic() + self.STOOQ_PAUSE_SECONDS
                break

            if not row:
                continue

            close = self._safe_float(row.get("Close"))
            if close is None or close <= 0:
                continue

            open_px = self._safe_float(row.get("Open"))
            high = self._safe_float(row.get("High"))
            low = self._safe_float(row.get("Low"))
            volume = self._safe_float(row.get("Volume"))
            change_pct = None
            if open_px is not None and open_px > 0:
                change_pct = ((close - open_px) / open_px) * 100.0

            quotes[symbol] = {
                "symbol": symbol,
                "asset_class": self._classify_symbol(symbol),
                "price": close,
                "open": open_px,
                "high": high,
                "low": low,
                "volume": volume,
                "date": row.get("Date"),
                "time": row.get("Time"),
                "change_pct": change_pct,
                "source": "stooq",
                "as_of": self._now_iso(),
            }
        return quotes

    # ---------------------------------------------------------------------
    # Integrity helpers
    # ---------------------------------------------------------------------
    def _enforce_integrity(
        self, symbol: str, quote: Dict[str, Any], outliers: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        safe_quote = dict(quote)
        safe_quote["symbol"] = symbol
        safe_quote["asset_class"] = safe_quote.get("asset_class") or self._classify_symbol(symbol)

        price = self._safe_float(safe_quote.get("price"))
        previous_price = self._last_good_quotes.get(symbol)

        age_days = self._age_days(safe_quote.get("date"))
        if age_days is not None:
            safe_quote["age_days"] = age_days
        if self._too_old(safe_quote["asset_class"], safe_quote.get("date")):
            # The price is real but belongs to an earlier session. It is shown
            # with its date and status, is not a current price, and does not
            # become the last good price.
            safe_quote["status"] = "stale"
            safe_quote["integrity_note"] = "quote_date_too_old"
            return safe_quote

        if price is None or price <= 0:
            if previous_price is not None and previous_price > 0:
                safe_quote["status"] = "stale_last_good"
                safe_quote["price"] = previous_price
                safe_quote["integrity_note"] = "invalid_live_price"
                return safe_quote
            safe_quote["status"] = "unavailable"
            return safe_quote

        if previous_price is not None and previous_price > 0:
            change_ratio = abs(price - previous_price) / previous_price
            threshold = self.OUTLIER_THRESHOLD_BY_CLASS.get(
                safe_quote["asset_class"], 0.35
            )
            if change_ratio > threshold:
                outliers.append(
                    {
                        "symbol": symbol,
                        "rejected_price": price,
                        "last_good_price": previous_price,
                        "change_pct": round(change_ratio * 100, 2),
                        "threshold_pct": round(threshold * 100, 2),
                    }
                )
                safe_quote["status"] = "stale_last_good"
                safe_quote["price"] = previous_price
                safe_quote["integrity_note"] = "outlier_rejected"
                return safe_quote

        self._last_good_quotes[symbol] = price
        safe_quote["status"] = "ok"
        safe_quote["price"] = price
        return safe_quote

    def _age_days(self, market_date: Any) -> Optional[int]:
        """Whole days from a quote's market date (YYYY-MM-DD) to today, UTC; ``None`` when it has no such date."""
        try:
            day = date.fromisoformat(str(market_date or "")[:10])
        except ValueError:
            return None
        return (datetime.now(timezone.utc).date() - day).days

    def _too_old(self, asset_class: str, market_date: Any) -> bool:
        limit = self.MAX_QUOTE_AGE_DAYS_BY_CLASS.get(asset_class)
        age = self._age_days(market_date)
        return limit is not None and age is not None and age > limit

    def close_too_old(self, symbol: str, market_date: Any) -> bool:
        """True when ``market_date`` is past the quote-age limit for ``symbol``.

        A slash pair is crypto and is not limited. A missing date is not judged,
        the same as ``_enforce_integrity``.
        """
        raw = str(symbol or "").upper().strip()
        if not raw or "/" in raw:
            return False
        return self._too_old(self._classify_symbol(raw), market_date)

    def _providers_paused(self) -> Dict[str, Dict[str, Any]]:
        """Providers that failed and are not being asked for now, with the fault and the seconds left."""
        left = self._stooq_paused_until - time.monotonic()
        if left <= 0:
            return {}
        return {"stooq": {"fault": self._stooq_fault, "retry_in_seconds": int(left) + 1}}

    def _source_breakdown(self, quotes: Dict[str, Dict[str, Any]]) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for quote in quotes.values():
            src = str(quote.get("source") or "unknown")
            counts[src] = counts.get(src, 0) + 1
        return counts

    # ---------------------------------------------------------------------
    # Utility helpers
    # ---------------------------------------------------------------------
    def _get_cached(self, key: str) -> Any:
        hit = self._cache.get(key)
        if hit and time.time() < hit.expires_at:
            return hit.value
        return None

    def _set_cached(self, key: str, value: Any) -> None:
        self._cache[key] = CachedValue(value=value, expires_at=time.time() + self._ttl)

    def _normalize_symbols(self, symbols: List[str]) -> List[str]:
        normalized: List[str] = []
        seen = set()
        for raw in symbols:
            symbol = str(raw or "").strip().upper()
            if not symbol or symbol in seen:
                continue
            seen.add(symbol)
            normalized.append(symbol)
        return normalized

    def _classify_symbol(self, symbol: str) -> str:
        if symbol in self.COINGECKO_IDS:
            return "crypto"
        if symbol in self.SYMBOL_CLASS_OVERRIDES:
            return self.SYMBOL_CLASS_OVERRIDES[symbol]
        if symbol in self.CURRENCY_CODES:
            return "currency"
        if (
            len(symbol) == 6
            and symbol[:3] in self.CURRENCY_CODES
            and symbol[3:] in self.CURRENCY_CODES
        ):
            return "currency_pair"
        if symbol.startswith("^"):
            return "index"
        return "equity"

    def _to_stooq_symbol(self, symbol: str) -> str:
        if symbol in self.STOOQ_SYMBOL_MAP:
            return self.STOOQ_SYMBOL_MAP[symbol]
        if symbol.startswith("^"):
            return symbol.lower()

        symbol_class = self._classify_symbol(symbol)
        if (
            symbol_class in {"equity", "bond", "commodity"}
            and symbol.isalpha()
            and len(symbol) <= 5
        ):
            return f"{symbol.lower()}.us"
        return symbol.lower()

    def _safe_float(self, value: Any) -> Optional[float]:
        try:
            converted = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(converted):
            return None
        return converted

    def _now_iso(self) -> str:
        return datetime.now(timezone.utc).isoformat()

