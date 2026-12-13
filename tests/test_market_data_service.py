from datetime import datetime, timedelta, timezone

import pytest

from services.market_data_service import MarketDataService


def _day(days_ago: int = 0) -> str:
    """A market date ``days_ago`` days before today (UTC), as providers write it."""
    return (datetime.now(timezone.utc).date() - timedelta(days=days_ago)).isoformat()


TODAY = _day()


class StubResponse:
    def __init__(self, json_payload=None, text_payload="", status_code=200):
        self._json_payload = json_payload
        self.text = text_payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._json_payload


def test_multi_asset_quotes_from_public_sources(monkeypatch):
    service = MarketDataService(cache_ttl_seconds=0)

    def fake_get(url, params=None, timeout=None, headers=None):
        if "coingecko.com" in url:
            return StubResponse(
                json_payload={"bitcoin": {"usd": 50000.0, "usd_24h_change": 2.15}}
            )
        if "stooq.com" in url:
            return StubResponse(
                text_payload=(
                    "Symbol,Date,Time,Open,High,Low,Close,Volume\n"
                    f"SPY.US,{TODAY},20:00:00,498.00,502.00,497.50,500.00,1200000\n"
                )
            )
        if "frankfurter.app" in url:
            return StubResponse(
                json_payload={
                    "amount": 1.0,
                    "base": "EUR",
                    "date": TODAY,
                    "rates": {"USD": 1.08},
                }
            )
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr("services.market_data_service.requests.get", fake_get)
    data = service.get_multi_asset_quotes(["BTC", "SPY", "EUR"])

    assert data["prices"]["BTC"] == 50000.0
    assert data["prices"]["SPY"] == 500.0
    assert data["prices"]["EUR"] == 1.08
    assert data["quotes"]["BTC"]["asset_class"] == "crypto"
    assert data["quotes"]["SPY"]["asset_class"] == "equity"
    assert data["quotes"]["EUR"]["asset_class"] == "currency"
    assert data["integrity"]["validated_count"] == 3


def test_outlier_price_rejected_and_last_good_preserved(monkeypatch):
    service = MarketDataService(cache_ttl_seconds=0)
    calls = {"coingecko": 0}

    def fake_get(url, params=None, timeout=None, headers=None):
        if "coingecko.com" in url:
            calls["coingecko"] += 1
            if calls["coingecko"] == 1:
                return StubResponse(json_payload={"bitcoin": {"usd": 50000.0}})
            return StubResponse(json_payload={"bitcoin": {"usd": 5000000.0}})
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr("services.market_data_service.requests.get", fake_get)

    first = service.get_multi_asset_quotes(["BTC"])
    second = service.get_multi_asset_quotes(["BTC"])

    assert first["prices"]["BTC"] == 50000.0
    assert second["prices"]["BTC"] == 50000.0
    assert second["quotes"]["BTC"]["status"] == "stale_last_good"
    assert second["integrity"]["outliers_blocked"][0]["symbol"] == "BTC"


def test_bloomberg_provider_adapter_parses_enterprise_payload(monkeypatch):
    service = MarketDataService(cache_ttl_seconds=0)
    monkeypatch.setenv("PHINS_BLOOMBERG_QUOTES_API_URL", "https://example.com/bbg")

    def fake_get(url, params=None, timeout=None, headers=None):
        if "example.com/bbg" in url:
            return StubResponse(
                json_payload={
                    "quotes": [
                        {
                            "symbol": "SPY",
                            "price": "501.25",
                            "change_pct": "0.42",
                            "bid": "501.10",
                            "ask": "501.30",
                        }
                    ]
                }
            )
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr("services.market_data_service.requests.get", fake_get)
    data = service.get_multi_asset_quotes(["SPY"], provider_preference="bloomberg")

    assert data["provider"] == "bloomberg"
    assert data["prices"]["SPY"] == 501.25
    assert data["quotes"]["SPY"]["source"] == "bloomberg"


class StubTradingPlatform:
    def __init__(self, bars_by_symbol=None, connected=True):
        self._bars = bars_by_symbol or {}
        self.is_connected = connected
        self.requested_symbols = []

    def get_bars(self, symbol, timeframe="1Day", limit=100):
        self.requested_symbols.append(symbol)
        return self._bars.get(symbol, [])


def test_alpaca_preferred_for_securities(monkeypatch):
    service = MarketDataService(cache_ttl_seconds=0)
    platform = StubTradingPlatform(
        bars_by_symbol={
            "SPY": [
                {"date": f"{_day(1)}T04:00:00Z", "open": 495.0, "high": 499.0,
                 "low": 494.0, "close": 498.0, "volume": 1000000},
                {"date": f"{TODAY}T04:00:00Z", "open": 499.0, "high": 503.0,
                 "low": 498.5, "close": 501.0, "volume": 1100000},
            ]
        }
    )
    monkeypatch.setattr(
        "services.trading_platform_service.get_trading_platform", lambda: platform
    )

    def no_network(url, params=None, timeout=None, headers=None):
        raise AssertionError(f"Unexpected network call to {url}")

    monkeypatch.setattr("services.market_data_service.requests.get", no_network)

    data = service.get_multi_asset_quotes(["SPY"])

    quote = data["quotes"]["SPY"]
    assert quote["source"] == "alpaca"
    assert quote["price"] == 501.0
    assert quote["date"] == TODAY
    assert quote["status"] == "ok"
    assert quote["age_days"] == 0
    assert quote["change_pct"] == pytest.approx((501.0 - 498.0) / 498.0 * 100.0)
    assert data["prices"]["SPY"] == 501.0
    assert platform.requested_symbols == ["SPY"]


def test_alpaca_disconnected_falls_back_to_public_sources(monkeypatch):
    service = MarketDataService(cache_ttl_seconds=0)
    platform = StubTradingPlatform(connected=False)
    monkeypatch.setattr(
        "services.trading_platform_service.get_trading_platform", lambda: platform
    )

    def fake_get(url, params=None, timeout=None, headers=None):
        if "stooq.com" in url:
            return StubResponse(
                text_payload=(
                    "Symbol,Date,Time,Open,High,Low,Close,Volume\n"
                    f"SPY.US,{TODAY},20:00:00,498.00,502.00,497.50,500.00,1200000\n"
                )
            )
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr("services.market_data_service.requests.get", fake_get)

    data = service.get_multi_asset_quotes(["SPY"])

    assert platform.requested_symbols == []
    assert data["quotes"]["SPY"]["source"] == "stooq"
    assert data["prices"]["SPY"] == 500.0


def test_alpaca_skips_index_symbols(monkeypatch):
    service = MarketDataService(cache_ttl_seconds=0)
    platform = StubTradingPlatform(connected=True)
    monkeypatch.setattr(
        "services.trading_platform_service.get_trading_platform", lambda: platform
    )

    def fake_get(url, params=None, timeout=None, headers=None):
        if "stooq.com" in url:
            return StubResponse(
                text_payload=(
                    "Symbol,Date,Time,Open,High,Low,Close,Volume\n"
                    f"^SPX,{TODAY},20:00:00,4980.00,5020.00,4975.00,5000.00,0\n"
                )
            )
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr("services.market_data_service.requests.get", fake_get)

    data = service.get_multi_asset_quotes(["^SPX"])

    # Alpaca serves stocks/ETFs only; indexes go straight to Stooq.
    assert platform.requested_symbols == []
    assert data["quotes"]["^SPX"]["source"] == "stooq"


def test_crypto_compatibility_response_shape(monkeypatch):
    service = MarketDataService(cache_ttl_seconds=0)

    def fake_get(url, params=None, timeout=None, headers=None):
        if "coingecko.com" in url:
            return StubResponse(json_payload={"bitcoin": {"usd": 51000.0}})
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr("services.market_data_service.requests.get", fake_get)
    result = service.get_crypto_prices_usd(["BTC", "UNKNOWN"])

    assert result["prices"]["BTC"] == 51000.0
    assert "UNKNOWN" in result["unknown"]


# ---------------------------------------------------------------------
# A price from an earlier session is not a current price
# ---------------------------------------------------------------------


def _stooq(symbol: str, day: str, close: float) -> StubResponse:
    return StubResponse(text_payload=(
        "Symbol,Date,Time,Open,High,Low,Close,Volume\n"
        f"{symbol},{day},20:00:00,{close},{close},{close},{close},1000\n"
    ))


def _alpaca_with(monkeypatch, bars):
    platform = StubTradingPlatform(bars_by_symbol={"SPY": bars})
    monkeypatch.setattr("services.trading_platform_service.get_trading_platform", lambda: platform)
    return platform


def test_an_alpaca_bar_from_an_earlier_session_is_passed_over_for_the_next_provider(monkeypatch):
    """The bar Alpaca returned on 13 Dec 2026 was dated 30 Nov; it was served as the current price."""
    service = MarketDataService(cache_ttl_seconds=0)
    _alpaca_with(monkeypatch, [
        {"date": f"{_day(14)}T05:00:00Z", "close": 722.56},
        {"date": f"{_day(13)}T05:00:00Z", "close": 732.13},
    ])
    monkeypatch.setattr("services.market_data_service.requests.get",
                        lambda url, params=None, timeout=None, headers=None: _stooq("SPY.US", TODAY, 741.20))

    data = service.get_multi_asset_quotes(["SPY"])

    assert data["quotes"]["SPY"]["source"] == "stooq"
    assert data["quotes"]["SPY"]["date"] == TODAY
    assert data["prices"] == {"SPY": 741.20}


def test_a_quote_dated_too_long_ago_is_named_stale_and_is_not_a_price(monkeypatch):
    service = MarketDataService(cache_ttl_seconds=0)
    _alpaca_with(monkeypatch, [])
    answers = iter([_stooq("SPY.US", TODAY, 741.20), _stooq("SPY.US", _day(13), 732.13)])
    monkeypatch.setattr("services.market_data_service.requests.get",
                        lambda url, params=None, timeout=None, headers=None: next(answers))

    assert service.get_multi_asset_quotes(["SPY"])["prices"] == {"SPY": 741.20}
    data = service.get_multi_asset_quotes(["SPY"])

    quote = data["quotes"]["SPY"]
    assert quote["status"] == "stale"
    assert quote["integrity_note"] == "quote_date_too_old"
    assert quote["age_days"] == 13
    assert quote["price"] == 732.13 and quote["date"] == _day(13)  # shown as it was reported
    assert data["prices"] == {}
    assert data["integrity"]["stale"] == ["SPY"]
    assert data["integrity"]["validated_count"] == 0
    # The old price did not replace the last good one.
    assert service._last_good_quotes["SPY"] == 741.20


@pytest.mark.parametrize("symbol,stooq_symbol,days_ago,served", [
    ("SPY", "SPY.US", 5, True),      # Friday's close on the Wednesday after a Monday and Tuesday closure
    ("SPY", "SPY.US", 6, False),
    ("^SPX", "^SPX", 5, True),
    ("^SPX", "^SPX", 6, False),
    ("BND", "BND.US", 6, False),
    ("GLD", "GLD.US", 6, False),
])
def test_the_age_limit_for_a_security_covers_a_long_weekend(monkeypatch, symbol, stooq_symbol, days_ago, served):
    service = MarketDataService(cache_ttl_seconds=0)
    _alpaca_with(monkeypatch, [])
    monkeypatch.setattr("services.market_data_service.requests.get",
                        lambda url, params=None, timeout=None, headers=None: _stooq(stooq_symbol, _day(days_ago), 100.0))

    data = service.get_multi_asset_quotes([symbol])

    assert (symbol in data["prices"]) is served
    assert data["quotes"][symbol]["status"] == ("ok" if served else "stale")
    assert data["quotes"][symbol]["age_days"] == days_ago


@pytest.mark.parametrize("days_ago,served", [(6, True), (7, False)])
def test_a_currency_rate_has_the_same_rule_with_the_ecb_easter_break(monkeypatch, days_ago, served):
    service = MarketDataService(cache_ttl_seconds=0)
    monkeypatch.setattr(
        "services.market_data_service.requests.get",
        lambda url, params=None, timeout=None, headers=None: StubResponse(
            json_payload={"amount": 1.0, "base": "EUR", "date": _day(days_ago), "rates": {"USD": 1.08}}),
    )

    data = service.get_multi_asset_quotes(["EUR"])

    assert ("EUR" in data["prices"]) is served
    assert data["quotes"]["EUR"]["status"] == ("ok" if served else "stale")


def test_a_quote_with_no_market_date_is_not_judged_by_age(monkeypatch):
    service = MarketDataService(cache_ttl_seconds=0)
    monkeypatch.setattr(
        "services.market_data_service.requests.get",
        lambda url, params=None, timeout=None, headers=None: StubResponse(
            json_payload={"bitcoin": {"usd": 48478.0}}),
    )

    quote = service.get_multi_asset_quotes(["BTC"])["quotes"]["BTC"]

    assert quote["status"] == "ok"
    assert "age_days" not in quote


# ---------------------------------------------------------------------
# A source that is failing is not asked once per symbol on every load
# ---------------------------------------------------------------------


def test_a_failing_stooq_is_asked_once_and_then_left_alone(monkeypatch):
    """On 13 Dec 2026 Stooq answered 404 slowly; 18 symbols held one quote call for 115 seconds."""
    service = MarketDataService(cache_ttl_seconds=0)
    asked = []

    def fake_get(url, params=None, timeout=None, headers=None):
        asked.append((params or {}).get("s"))
        return StubResponse(status_code=404)

    monkeypatch.setattr("services.market_data_service.requests.get", fake_get)

    first = service.get_multi_asset_quotes(["SPY", "QQQ", "^SPX"])
    second = service.get_multi_asset_quotes(["SPY", "QQQ", "^SPX"])

    assert asked == ["spy.us"]
    for result in (first, second):
        assert result["prices"] == {}
        assert sorted(result["unknown"]) == ["QQQ", "SPY", "^SPX"]
        paused = result["integrity"]["providers_paused"]["stooq"]
        assert paused["fault"] == "RuntimeError"
        assert 0 < paused["retry_in_seconds"] <= MarketDataService.STOOQ_PAUSE_SECONDS


def test_stooq_is_asked_again_when_the_pause_ends(monkeypatch):
    service = MarketDataService(cache_ttl_seconds=0)
    answers = iter([StubResponse(status_code=404), _stooq("SPY.US", TODAY, 741.20)])
    monkeypatch.setattr("services.market_data_service.requests.get",
                        lambda url, params=None, timeout=None, headers=None: next(answers))

    assert service.get_multi_asset_quotes(["SPY"])["prices"] == {}
    service._stooq_paused_until = 0.0
    data = service.get_multi_asset_quotes(["SPY"])

    assert data["prices"] == {"SPY": 741.20}
    assert data["integrity"]["providers_paused"] == {}


def test_a_symbol_stooq_does_not_carry_does_not_pause_the_source(monkeypatch):
    service = MarketDataService(cache_ttl_seconds=0)
    no_data = StubResponse(text_payload="Symbol,Date,Time,Open,High,Low,Close,Volume\nXYZ.US,N/D,N/D,N/D,N/D,N/D,N/D,N/D\n")
    answers = iter([no_data, _stooq("SPY.US", TODAY, 741.20)])
    monkeypatch.setattr("services.market_data_service.requests.get",
                        lambda url, params=None, timeout=None, headers=None: next(answers))

    data = service.get_multi_asset_quotes(["XYZ", "SPY"])

    assert data["prices"] == {"SPY": 741.20}
    assert data["unknown"] == ["XYZ"]
    assert data["integrity"]["providers_paused"] == {}
