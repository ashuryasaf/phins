import inspect
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import services.trading_platform_service as trading_platform_module
from services.algo_trading_service import AlgoTradingService


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DYNAMIC_CUSTOMERS_FILE = PROJECT_ROOT / "database" / "dynamic_customers.json"
INVITATION_CODES_FILE = PROJECT_ROOT / "database" / "invitation_codes.json"


def test_algo_trading_live_history_preserves_crypto_pair_separator(monkeypatch):
    class FakeTradingPlatform:
        is_connected = True

        def __init__(self):
            self.crypto_calls = []

        def get_crypto_bars(self, symbol, timeframe, limit):
            self.crypto_calls.append(symbol)
            return {
                "bars": {
                    symbol: [
                        {
                            "t": "2026-04-23T00:00:00Z",
                            "o": 1.0,
                            "h": 1.0,
                            "l": 1.0,
                            "c": 1.0,
                            "v": 1.0,
                        }
                    ]
                }
            }

        def get_bars(self, symbol, timeframe, limit):
            return []

    fake_platform = FakeTradingPlatform()
    monkeypatch.setattr(
        trading_platform_module,
        "get_trading_platform",
        lambda: fake_platform,
    )

    service = AlgoTradingService.__new__(AlgoTradingService)
    service.portfolio_service = SimpleNamespace(MARKET_DATA={})
    service.price_history = {}

    service._try_load_live_history()

    assert "BTC/USD" in fake_platform.crypto_calls
    assert "ETH/USD" in fake_platform.crypto_calls
    assert "BTCUSD" not in fake_platform.crypto_calls
    assert "ETHUSD" not in fake_platform.crypto_calls


def test_algo_indicators_read_crypto_bars_from_the_crypto_endpoint(monkeypatch):
    """BTC and ETH are also the tickers of listed funds: the stock endpoint is not asked for a coin."""
    from services.investment_portfolio_service import AssetClass

    class FakeTradingPlatform:
        is_connected = True

        def __init__(self):
            self.stock_calls = []
            self.crypto_calls = []

        def _bars(self, base):
            return [{"date": f"2026-12-{day:02d}T00:00:00Z", "open": base, "high": base + 2, "low": base - 2,
                     "close": base + day, "volume": 10.0} for day in range(1, 14)]

        def get_bars(self, symbol, timeframe, limit):
            self.stock_calls.append(symbol)
            return self._bars(700.0)

        def get_historical_bars(self, symbol, timeframe="1Day", limit=500, **_):
            self.crypto_calls.append(symbol)
            return self._bars(48000.0)

    fake_platform = FakeTradingPlatform()
    monkeypatch.setattr(trading_platform_module, "get_trading_platform", lambda: fake_platform)

    service = AlgoTradingService.__new__(AlgoTradingService)
    service.portfolio_service = SimpleNamespace(MARKET_DATA={
        "BTC": {"class": AssetClass.CRYPTO}, "SPY": {"class": AssetClass.INDEX},
    })

    for symbol in ("BTC", "ETH/USD"):
        coin = service._try_ai_engine_indicators(symbol)
        assert coin is not None and coin.current_price == 48013.0
    assert fake_platform.crypto_calls == ["BTC", "ETH/USD"]
    assert fake_platform.stock_calls == []

    fund = service._try_ai_engine_indicators("SPY")
    assert fund is not None and fund.current_price == 713.0
    assert fake_platform.stock_calls == ["SPY"]


def test_indicators_do_not_use_an_alpaca_close_the_quote_path_rejected(monkeypatch):
    """A latest bar older than the quote-age limit is not the current price.

    Market overview prices a symbol from ``calculate_indicators``. When a
    fallback quote put that symbol in ``prices``, the synced close is the one
    shown; the Alpaca close the quote path left out is not.
    """
    from collections import deque
    from datetime import datetime, timedelta, timezone

    def _day(days_ago: int) -> str:
        return (datetime.now(timezone.utc).date() - timedelta(days=days_ago)).isoformat()

    old = _day(13)
    fresh = _day(0)
    rejected_close = 658.03
    synced_close = 741.20

    class FakeTradingPlatform:
        is_connected = True

        def __init__(self, close: float, day: str):
            self.close = close
            self.day = day

        def get_bars(self, symbol, timeframe, limit):
            return [
                {
                    "date": f"{self.day}T05:00:00Z",
                    "open": self.close,
                    "high": self.close + 1,
                    "low": self.close - 1,
                    "close": self.close,
                    "volume": 10.0,
                }
                for _ in range(8)
            ]

        def get_historical_bars(self, symbol, timeframe="1Day", limit=500, **_):
            return self.get_bars(symbol, timeframe, limit)

    stale = FakeTradingPlatform(rejected_close, old)
    monkeypatch.setattr(trading_platform_module, "get_trading_platform", lambda: stale)

    service = AlgoTradingService.__new__(AlgoTradingService)
    service.portfolio_service = SimpleNamespace(MARKET_DATA={})
    service.indicators_cache = {}
    service.signals = {}

    assert service._try_ai_engine_indicators("SPY") is None
    # Crypto is not on the quote-age table, so an old coin bar is unchanged.
    assert service._try_ai_engine_indicators("BTC/USD") is not None

    service.price_history = {
        "SPY": deque(
            [{"price": synced_close, "volume": 1.0, "timestamp": fresh, "source": "live"}] * 20
        )
    }
    indicators = service.calculate_indicators("SPY", live_only=True)
    assert indicators.current_price == synced_close

    service.price_history = {
        "SPY": deque(
            [{"price": rejected_close, "volume": 1.0, "timestamp": f"{old}T05:00:00Z", "source": "alpaca"}] * 20
        )
    }
    assert service._symbol_history_is_live("SPY") is False
    assert service.calculate_indicators("SPY", live_only=True).current_price == 0
    assert all(row["symbol"] != "SPY" for row in service.get_market_overview()["assets"])

    # Inside the limit, the Alpaca close is still the indicator price.
    monkeypatch.setattr(
        trading_platform_module,
        "get_trading_platform",
        lambda: FakeTradingPlatform(synced_close, _day(5)),
    )
    accepted = service._try_ai_engine_indicators("SPY")
    assert accepted is not None and accepted.current_price == synced_close
    monkeypatch.setattr(
        trading_platform_module,
        "get_trading_platform",
        lambda: FakeTradingPlatform(rejected_close, _day(6)),
    )
    assert service._try_ai_engine_indicators("SPY") is None


def _day(days_ago: int) -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc).date() - timedelta(days=days_ago)).isoformat()


def _bare_algo(monkeypatch):
    """An algo service with the trading platform disconnected, so indicators use local bars."""
    class Disconnected:
        is_connected = False

    monkeypatch.setattr(trading_platform_module, "get_trading_platform", lambda: Disconnected())
    service = AlgoTradingService.__new__(AlgoTradingService)
    service.portfolio_service = SimpleNamespace(MARKET_DATA={})
    service.indicators_cache = {}
    service.signals = {}
    service.bots = {}
    service.orders = {}
    service.price_history = {}
    return service


def test_seed_timestamps_are_not_session_closes(monkeypatch):
    """A portfolio_seed bar is a placeholder, not an earlier session close.

    The quote-age limit applies to a provider close. Seed bars dated at fill
    time stay usable after that limit, including when they were appended after
    a shorter live series and are now the last bar.
    """
    from collections import deque

    service = _bare_algo(monkeypatch)
    old = _day(10)
    fresh = _day(0)
    seed_price = 478.50
    live_price = 741.20
    service.price_history = {
        "SPY": deque(
            [{"price": seed_price, "volume": 0, "timestamp": old, "source": "portfolio_seed"}] * 50
        )
    }
    seeded = service.calculate_indicators("SPY", live_only=False)
    assert seeded.current_price == seed_price

    service.price_history = {
        "SPY": deque(
            [{"price": live_price, "volume": 1.0, "timestamp": fresh, "source": "live"}] * 16
            + [{"price": seed_price, "volume": 0, "timestamp": old, "source": "portfolio_seed"}] * 50
        )
    }
    # The offline series still has a price. The live reading is the fresh close.
    offline = service.calculate_indicators("SPY", live_only=False)
    live = service.calculate_indicators("SPY", live_only=True)
    assert offline.current_price == seed_price
    assert live.current_price == live_price


def test_indicators_route_does_not_call_a_seed_tail_live(monkeypatch):
    """A short fresh series can pass the live gate while a seed is the last bar.

    The route must report the live close, and must not label an empty reading live.
    """
    import json
    import os
    import urllib.request
    from collections import deque

    import web_portal.server as portal
    from web_portal.server import price_history_is_live

    service = portal.algo_trading_service
    assert service is not None
    symbol = "TAILSEED"
    old = _day(10)
    fresh = _day(0)
    live_price = 741.20
    history = (
        [{"price": live_price, "volume": 1.0, "timestamp": fresh, "source": "live"}] * 16
        + [{"price": 478.50, "volume": 0, "timestamp": old, "source": "portfolio_seed"}] * 50
    )
    assert price_history_is_live(history, symbol=symbol) is True

    class Disconnected:
        is_connected = False

    monkeypatch.setattr(trading_platform_module, "get_trading_platform", lambda: Disconnected())
    service.price_history[symbol] = deque(history)
    try:
        base = os.environ["TEST_BASE_URL"].rstrip("/")
        with urllib.request.urlopen(f"{base}/api/algo/indicators?symbol={symbol}", timeout=20) as response:
            body = json.loads(response.read().decode("utf-8"))
    finally:
        service.price_history.pop(symbol, None)

    assert body["is_live"] is True
    assert body["current_price"] == live_price
    assert isinstance(body["rsi_14"], (int, float))


def test_missing_price_does_not_become_a_dca_buy(monkeypatch):
    """A rejected close is an empty indicator set. Default RSI 50 is not a DCA buy."""
    from collections import deque

    from services.algo_trading_service import SignalType, TradingStrategy

    class Book:
        def __init__(self):
            self.MARKET_DATA = {"SPY": {"price": 478.50}, "OSC": {"price": 100.0}}
            self.invests = []

        def invest(self, account_id, symbol, amount):
            self.invests.append((account_id, symbol, amount))
            return {"success": True}

    book = Book()
    service = _bare_algo(monkeypatch)
    service.portfolio_service = book
    old = _day(13)
    fresh = _day(0)
    service.price_history = {
        "SPY": deque(
            [{"price": 658.03, "volume": 1.0, "timestamp": f"{old}T05:00:00Z", "source": "alpaca"}] * 20
        )
    }

    signal = service.generate_signal("SPY", TradingStrategy.DCA)
    assert signal.signal_type == SignalType.HOLD
    assert signal.confidence < 0.70
    assert signal.is_live is False

    bot = service.create_bot(
        account_id="DCA-STALE",
        name="Stale DCA",
        strategy=TradingStrategy.DCA,
        symbols=["SPY"],
    )
    assert service.run_bot_cycle(bot.bot_id) == []
    assert book.invests == []

    # A real price whose RSI is the same default 50 still buys. The guard is the missing price.
    price = 100.0
    bars = []
    for i in range(30):
        price += 1.0 if i % 2 == 0 else -1.0
        bars.append({"price": price, "volume": 1.0, "timestamp": fresh, "source": "live"})
    service.price_history["OSC"] = deque(bars)
    live_signal = service.generate_signal("OSC", TradingStrategy.DCA)
    assert live_signal.signal_type == SignalType.BUY
    assert live_signal.confidence == 0.70
    live_bot = service.create_bot(
        account_id="DCA-LIVE",
        name="Live DCA",
        strategy=TradingStrategy.DCA,
        symbols=["OSC"],
    )
    results = service.run_bot_cycle(live_bot.bot_id)
    assert [row["action"] for row in results] == ["buy"]
    assert book.invests == [("DCA-LIVE", "OSC", 100.0)]


def test_run_server_seeds_sample_data_when_db_init_already_done():
    import web_portal.server as server

    source = inspect.getsource(server.run_server)
    guarded_branch = source.split(
        "elif USE_DATABASE and database_enabled and _db_init_done:",
        1,
    )[1].split(
        "# Seed customer accounts",
        1,
    )[0]

    assert "seed_sample_data()" in guarded_branch


def test_seed_invitation_usage_customer_ids_match_dynamic_customers():
    dynamic_customers = json.loads(DYNAMIC_CUSTOMERS_FILE.read_text())
    invitation_codes = json.loads(INVITATION_CODES_FILE.read_text())

    customer_ids_by_email = {
        customer["email"]: customer["customer_id"]
        for customer in dynamic_customers
        if customer.get("email") and customer.get("customer_id")
    }

    mismatches = []
    for code in invitation_codes.get("admin_codes", {}).values():
        for usage in code.get("used_by", []):
            email = usage.get("email")
            if not email or email not in customer_ids_by_email:
                continue
            if usage.get("customer_id") != customer_ids_by_email[email]:
                mismatches.append(email)

    assert not mismatches, f"Invitation usage records reference wrong customer IDs: {mismatches}"


def test_seed_dynamic_customers_rehashes_redacted_password_salt(tmp_path, monkeypatch):
    import database.seeds as seeds_module

    dynamic_customers_file = tmp_path / "dynamic_customers.json"
    dynamic_customers_file.write_text(
        json.dumps(
            [
                {
                    "username": "customer@example.com",
                    "email": "customer@example.com",
                    "password": "customer-password",
                    "password_hash": "stored-hash",
                    "password_salt": "REDACTED",
                }
            ]
        )
    )

    class StubUserRepo:
        def __init__(self):
            self.created = []

        def get_by_username(self, username):
            return None

        def create(self, **kwargs):
            self.created.append(kwargs)

    repo = StubUserRepo()
    monkeypatch.setattr(seeds_module, "DYNAMIC_CUSTOMERS_FILE", dynamic_customers_file)
    monkeypatch.setattr(
        seeds_module,
        "hash_password",
        lambda password: {"hash": "rehash", "salt": "fresh-salt"},
    )

    seeds_module.seed_dynamic_customers(None, repo)

    assert len(repo.created) == 1
    assert repo.created[0]["password_hash"] == "rehash"
    assert repo.created[0]["password_salt"] == "fresh-salt"


def test_seed_sample_data_wallet_claim_reconciliation_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("USE_SQLITE", "1")
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "seed_wallet_reconciliation.db"))
    monkeypatch.setenv("USE_DATABASE", "true")

    from database import init_database, reset_connection
    from database.seeds import seed_sample_data
    import web_portal.server as portal

    expected_transaction_ids = []
    expected_total = 0.0

    reset_connection()
    init_database(drop_existing=True)
    portal.HEALTH_WALLETS.clear()

    seed_sample_data()

    wallet = portal.HEALTH_WALLETS["CUST-ASAF-001"]
    claim_transaction_ids = [tx["id"] for tx in wallet["transactions"]]
    assert wallet["balance"] == pytest.approx(expected_total)
    assert claim_transaction_ids == expected_transaction_ids

    seed_sample_data()

    wallet = portal.HEALTH_WALLETS["CUST-ASAF-001"]
    claim_transaction_ids = [tx["id"] for tx in wallet["transactions"]]
    assert wallet["balance"] == pytest.approx(expected_total)
    assert claim_transaction_ids == expected_transaction_ids


def test_seed_policies_are_kernel_priced_phins_unified(tmp_path, monkeypatch):
    monkeypatch.setenv("USE_SQLITE", "1")
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "seed_kernel_only.db"))
    monkeypatch.setenv("USE_DATABASE", "true")

    from database import init_database, reset_connection
    from database.seeds import (
        FALSE_DEMO_POLICY_IDS,
        KERNEL_SEED_POLICY_TYPES,
        seed_sample_data,
    )
    from services.pricing_shadow_service import POLICY_TYPE_TO_PRODUCT
    import web_portal.server as portal

    reset_connection()
    init_database(drop_existing=True)
    portal.POLICIES.clear()
    portal.CLAIMS.clear()
    portal.BILLING.clear()
    portal.HEALTH_WALLETS.clear()
    portal.TRANSACTION_LEDGER.clear()

    seed_sample_data()

    for policy_id in FALSE_DEMO_POLICY_IDS:
        assert policy_id not in portal.POLICIES, policy_id

    active = [
        p for p in portal.POLICIES.values()
        if isinstance(p, dict) and str(p.get("status") or "").lower() not in (
            "cancelled", "canceled", "void", "retired"
        )
    ]
    for policy in active:
        ptype = str(policy.get("type") or "").strip().lower()
        assert ptype in KERNEL_SEED_POLICY_TYPES, policy.get("id")
        assert ptype in POLICY_TYPE_TO_PRODUCT, policy.get("id")
        assert policy.get("id") not in FALSE_DEMO_POLICY_IDS

    assert "CLM-ASAF-001" not in portal.CLAIMS
    assert "CLM-ASAF-002" not in portal.CLAIMS
    assert "CLM-ASAF-003" not in portal.CLAIMS
    assert "CLM-ASAF-004" not in portal.CLAIMS
    assert "CLM-ASAF-005" not in portal.CLAIMS
    cash_types = {
        str(tx.get("type") or "")
        for tx in portal.TRANSACTION_LEDGER.values()
        if isinstance(tx, dict)
        and str((tx.get("metadata") or {}).get("policy_id") or tx.get("policy_id") or "")
        in FALSE_DEMO_POLICY_IDS
    }
    assert not cash_types


def test_seed_removes_false_demo_efrat_policy_and_keeps_wallets():
    """Restart seed removes the false Efrat policy but keeps persisted wallets."""
    import web_portal.server as portal

    portal.CUSTOMERS['CUST-EFRAT-001'] = {
        'id': 'CUST-EFRAT-001',
        'name': 'Efrat PHINS',
        'email': 'efrat@phins.ai',
        'status': 'active',
        'date_of_birth': '1990-06-15',
    }
    portal.POLICIES['POL-EFRAT-UNIFIED-001'] = {
        'id': 'POL-EFRAT-UNIFIED-001',
        'customer_id': 'CUST-EFRAT-001',
        'type': 'life',
        'coverage_amount': 500000.0,
        'annual_premium': 1552.50,
        'monthly_premium': 129.38,
        'status': 'active',
        'risk_score': 'low',
    }
    portal.BILLING['BILL-EFRAT-UNIFIED-001'] = {
        'id': 'BILL-EFRAT-UNIFIED-001',
        'policy_id': 'POL-EFRAT-UNIFIED-001',
        'customer_id': 'CUST-EFRAT-001',
        'amount': 129.38,
        'amount_paid': 129.38,
        'status': 'paid',
    }
    portal.HEALTH_WALLETS['CUST-EFRAT-001'] = {
        'customer_id': 'CUST-EFRAT-001',
        'balance': 321.45,
        'monthly_deposit': 25.0,
        'transactions': [{'id': 'TX-LEGACY-WALLET'}],
    }
    portal.INVESTMENT_ACCOUNTS['CUST-EFRAT-001'] = {
        'customer_id': 'CUST-EFRAT-001',
        'balance': 654.32,
        'deposits': [{'id': 'DEP-LEGACY-INVESTMENT'}],
    }

    portal._seed_startup_demo_fixtures()

    policy = portal.POLICIES.get('POL-EFRAT-UNIFIED-001')
    assert policy is None
    assert 'BILL-EFRAT-UNIFIED-001' not in portal.BILLING
    wallet = portal.HEALTH_WALLETS['CUST-EFRAT-001']
    assert float(wallet['balance']) == pytest.approx(321.45)
    assert wallet['transactions'] == [{'id': 'TX-LEGACY-WALLET'}]
    invest = portal.INVESTMENT_ACCOUNTS['CUST-EFRAT-001']
    assert float(invest['balance']) == pytest.approx(654.32)


def test_false_demo_wallet_purge_does_not_go_negative():
    """Spent false claim cash must not drive the kept wallet negative."""
    from database.seeds import _purge_false_demo_seed
    import web_portal.server as portal

    portal.CLAIMS['CLM-ASAF-001'] = {
        'id': 'CLM-ASAF-001',
        'policy_id': 'POL-ASAF-LIFE-001',
        'customer_id': 'CUST-ASAF-001',
        'status': 'Paid',
        'claimed_amount': 5000.0,
        'approved_amount': 5000.0,
    }
    portal.HEALTH_WALLETS['CUST-ASAF-001'] = {
        'customer_id': 'CUST-ASAF-001',
        'balance': 0.0,
        'transactions': [
            {
                'id': 'CLAIM-PAY-SEED-CLM-ASAF-001',
                'type': 'deposit',
                'amount': 5000.0,
                'claim_id': 'CLM-ASAF-001',
            },
            {
                'id': 'TX-WALLET-SPEND-REAL',
                'type': 'purchase',
                'amount': 5000.0,
            },
        ],
    }

    _purge_false_demo_seed(sync_memory=True)

    wallet = portal.HEALTH_WALLETS['CUST-ASAF-001']
    assert float(wallet['balance']) >= 0
    assert float(wallet['balance']) == pytest.approx(0.0)
    assert [tx['id'] for tx in wallet['transactions']] == ['TX-WALLET-SPEND-REAL']
    assert 'CLM-ASAF-001' not in portal.CLAIMS


def test_seed_mirrors_phins_customers_without_policies(tmp_path, monkeypatch):
    """Efrat/Asi/Shosh accounts must land in CUSTOMERS even with no policy."""
    monkeypatch.setenv("USE_SQLITE", "1")
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "seed_phins_customers.db"))
    monkeypatch.setenv("USE_DATABASE", "false")

    from database import init_database, reset_connection
    from database.seeds import seed_sample_data
    import web_portal.server as portal

    reset_connection()
    init_database(drop_existing=True)
    portal.CUSTOMERS.clear()
    portal.POLICIES.clear()

    seed_sample_data()

    for customer_id, email in (
        ('CUST-EFRAT-001', 'efrat@phins.ai'),
        ('CUST-ASI-001', 'asi@phins.ai'),
        ('CUST-SHOSH-001', 'shosh@phins.ai'),
    ):
        row = portal.CUSTOMERS.get(customer_id)
        assert row is not None, customer_id
        assert row.get('email') == email

    assert 'POL-EFRAT-UNIFIED-001' not in portal.POLICIES
    assert 'POL-ASI-UNIFIED-001' not in portal.POLICIES
    assert 'POL-SHOSH-UNIFIED-001' not in portal.POLICIES
    for customer_id in ('CUST-TEST-100', 'CUST-TEST-101', 'CUST-TEST-102'):
        assert customer_id not in portal.CUSTOMERS
    for policy_id in ('POL-TEST-100', 'POL-TEST-101', 'POL-TEST-102'):
        assert policy_id not in portal.POLICIES


def test_false_test_customers_and_related_records_are_purged():
    """Sarah/David/Rachel and their policies/bills/claims/ledger must be removed."""
    from database.seeds import _purge_false_demo_seed
    import web_portal.server as portal

    portal.CUSTOMERS['CUST-TEST-100'] = {
        'id': 'CUST-TEST-100',
        'name': 'Sarah Cohen',
        'email': 'sarah.cohen@test.com',
    }
    portal.POLICIES['POL-TEST-100'] = {
        'id': 'POL-TEST-100',
        'customer_id': 'CUST-TEST-100',
        'type': 'phins_unified',
        'status': 'pending_underwriting',
    }
    portal.BILLING['BILL-TEST-100'] = {
        'id': 'BILL-TEST-100',
        'policy_id': 'POL-TEST-100',
        'customer_id': 'CUST-TEST-100',
        'amount': 150.0,
        'status': 'outstanding',
    }
    portal.CLAIMS['CLM-TEST-100'] = {
        'id': 'CLM-TEST-100',
        'policy_id': 'POL-TEST-100',
        'customer_id': 'CUST-TEST-100',
        'status': 'Submitted',
    }
    portal.UNDERWRITING_APPLICATIONS['UW-TEST-100'] = {
        'id': 'UW-TEST-100',
        'policy_id': 'POL-TEST-100',
        'customer_id': 'CUST-TEST-100',
        'status': 'pending',
    }
    portal.HEALTH_WALLETS['CUST-TEST-100'] = {
        'customer_id': 'CUST-TEST-100',
        'balance': 40.0,
        'transactions': [],
    }
    portal.INVESTMENT_ACCOUNTS['CUST-TEST-100'] = {
        'customer_id': 'CUST-TEST-100',
        'balance': 10.0,
    }
    portal.TRANSACTION_LEDGER['TX-TEST-CUST-100'] = {
        'id': 'TX-TEST-CUST-100',
        'customer_id': 'CUST-TEST-100',
        'type': 'premium_payment',
        'amount': 150.0,
        'metadata': {'policy_id': 'POL-TEST-100'},
    }
    portal.CUSTOMERS['CUST-ASAF-001'] = {
        'id': 'CUST-ASAF-001',
        'name': 'Asaf Assurance',
        'email': 'asaf@assurance.co.il',
    }

    _purge_false_demo_seed(sync_memory=True)

    assert 'CUST-TEST-100' not in portal.CUSTOMERS
    assert 'POL-TEST-100' not in portal.POLICIES
    assert 'BILL-TEST-100' not in portal.BILLING
    assert 'CLM-TEST-100' not in portal.CLAIMS
    assert 'UW-TEST-100' not in portal.UNDERWRITING_APPLICATIONS
    assert 'CUST-TEST-100' not in portal.HEALTH_WALLETS
    assert 'CUST-TEST-100' not in portal.INVESTMENT_ACCOUNTS
    assert 'TX-TEST-CUST-100' not in portal.TRANSACTION_LEDGER
    assert portal.CUSTOMERS.get('CUST-ASAF-001') is not None
