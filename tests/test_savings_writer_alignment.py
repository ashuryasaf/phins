"""Writer alignment for the testing-phase savings path.

Premium cash is split by the kernel pin. Only a savings add-on or growth
add is addressed to savings. A missing election is pure risk. That savings
figure is 30% health wallet, 65% investments, 5% algo, and the investment
piece is 60/30/10. ``balance`` stays unallocated cash.
"""

from services.data_integrity_service import DataIntegrityService
from services.financial_unification_service import resolve_premium_split
from services.nft_ledger import mint_token, verify_token
from services.portfolio_tracker_service import PortfolioTrackerService
from services.process_pipeline_orchestrator import ProcessPipelineOrchestrator
import threading

import pytest

from services.savings_pipeline_service import (
    AllocationStrategy,
    SavingsPipelineService,
    apply_investment_withdrawal,
    bounded_distribution,
    credit_settled_investment,
    investment_books,
    mark_unallocated_cash,
    settle_investment_to_algo,
)
from services.unified_balance_service import UnifiedBalanceService


def _live_quote(symbol, price, **more):
    """A dated live quote, as ``MarketDataService.trade_quotes`` answers one."""
    quote = {"ok": True, "symbol": symbol, "price": price, "date": "2026-12-14", "time": "14:30:00",
             "quoted_at": "2026-12-14T14:30:00+00:00", "as_of": "2026-12-14T14:30:05+00:00",
             "source": "test-feed", "asset_class": "crypto"}
    quote.update(more)
    return quote


def _no_quote(reason):
    return lambda symbols: {symbol: {"ok": False, "symbol": symbol, "reason": reason} for symbol in symbols}


@pytest.fixture(autouse=True)
def _the_live_quote_is_the_price_on_the_book(monkeypatch):
    """A customer's buy or sell is priced from a dated live quote and refused without one.

    Most tests here are about the cash, so the quote they get is the price
    already on the book and no market data provider is read. A test about the
    price sets its own quotes. The book is put back afterwards, because a
    trade writes the price it was made at.
    """
    import web_portal.server as portal

    book = portal.portfolio_service.MARKET_DATA
    before = {symbol: row.get("price") for symbol, row in book.items()}

    def quotes(symbols):
        return {symbol: _live_quote(symbol, book[symbol]["price"]) if symbol in book
                else {"ok": False, "symbol": symbol, "reason": "no_quote"} for symbol in symbols}

    monkeypatch.setattr(portal._market_data, "trade_quotes", quotes)
    yield
    for symbol, price in before.items():
        book[symbol]["price"] = price


def test_kernel_savings_excludes_expense_and_profit():
    policy = {
        "id": "POL-SPLIT",
        "annual_premium": 181.50,
        "risk_premium_annual": 100.0,
        "savings_premium_annual": 50.0,
        "expense_loading_annual": 15.0,
        "profit_margin_annual": 16.50,
        "pricing_source": "pricing_kernel",
        "integrity_hash": "pin-unchanged",
    }
    split = resolve_premium_split(181.50, policy, fallback_risk_pct=0)
    assert split["risk_amount"] == 100.0
    assert split["savings_amount"] == 50.0
    assert split["expense_amount"] == 15.0
    assert split["profit_amount"] == 16.50
    assert split["company_remainder"] == 0.0
    assert split["split_label"] == "kernel"
    assert split["integrity_hash"] == "pin-unchanged"
    assert policy["integrity_hash"] == "pin-unchanged"


def test_shrunk_annual_cannot_credit_more_than_the_cash_collected():
    """A rewritten annual premium must not mint savings above the payment."""
    policy = {
        "id": "POL-SHRUNK",
        "annual_premium": 12.0,
        "risk_premium_annual": 100.0,
        "savings_premium_annual": 50.0,
        "expense_loading_annual": 15.0,
        "profit_margin_annual": 16.50,
        "pricing_source": "pricing_kernel",
        "integrity_hash": "pin-unchanged",
    }
    split = resolve_premium_split(10.0, policy)
    credited = (
        split["risk_amount"]
        + split["savings_amount"]
        + split["expense_amount"]
        + split["profit_amount"]
    )
    assert abs(credited - 10.0) < 0.001
    assert split["savings_amount"] == 0.0
    assert split["risk_amount"] == 8.33
    assert split["expense_amount"] == 1.25
    assert split["profit_amount"] == 0.42
    assert split["company_remainder"] == 0.0
    assert split["split_label"] == "kernel"
    assert split["integrity_hash"] == "pin-unchanged"
    assert policy["integrity_hash"] == "pin-unchanged"
    assert policy["savings_premium_annual"] == 50.0


def test_missing_pin_is_pure_risk():
    split = resolve_premium_split(
        200.0,
        {"id": "POL-OPEN", "annual_premium": 2400.0},
        fallback_risk_pct=100,
    )
    assert split["risk_amount"] == 200.0
    assert split["savings_amount"] == 0.0
    assert split["split_source"] == "no_savings_election"
    assert split["split_label"] == "no_savings_election"
    assert split["expense_amount"] == 0.0
    assert split["profit_amount"] == 0.0


def test_a_dollar_over_a_finished_month_keeps_the_add_on():
    """Pins that do not fit the annual premium must not drop the add-on.

    Monthly risk 200 plus a growth add of 200 is a 400 stack. The annual
    premium is only the risk, so the pins do not fit. 401 is one finished
    month plus a dollar of the next month's risk, not a quarterly risk
    bucket that swallows the add-on.
    """
    policy = {
        "annual_premium": 2400.0,
        "risk_premium_annual": 2400.0,
        "savings_addon": "growth",
    }
    exact = resolve_premium_split(400.0, policy)
    assert exact["risk_amount"] == 200.0
    assert exact["savings_amount"] == 200.0
    over = resolve_premium_split(401.0, policy)
    assert over["savings_amount"] == 200.0
    assert over["risk_amount"] == 201.0
    short = resolve_premium_split(200.0, policy)
    assert short["risk_amount"] == 200.0
    assert short["savings_amount"] == 0.0
    many = resolve_premium_split(400.0 * 40 + 1, policy)
    assert many["savings_amount"] == 8000.0
    assert many["risk_amount"] == 8001.0
    assert many["company_remainder"] == 0.0


def test_growth_add_is_the_only_savings_on_top_of_risk():
    split = resolve_premium_split(
        400.0,
        {
            "annual_premium": 4800.0,
            "risk_premium_annual": 2400.0,
            "savings_addon": "growth",
        },
    )
    assert split["risk_amount"] == 200.0
    assert split["savings_amount"] == 200.0
    assert split["split_label"] == "growth"
    assert split["split_source"] == "addon:growth"


def test_explicit_zero_savings_pin_is_not_the_default():
    split = resolve_premium_split(
        80.0,
        {
            "annual_premium": 1200.0,
            "risk_premium_annual": 1200.0,
            "savings_premium_annual": 0.0,
            "pricing_source": "pricing_kernel",
        },
    )
    assert split["savings_amount"] == 0.0
    assert split["risk_amount"] == 80.0
    assert split["split_label"] == "kernel"


def _pipeline(customer_id="CUST-PIPE"):
    wallets = {}
    investments = {}
    algo = {}

    class _Balance:
        def __init__(self):
            self.health_wallets = wallets
            self.investment_accounts = investments
            self.algo_trading_balances = algo

    service = SavingsPipelineService(
        unified_balance_service=_Balance(),
        health_wallets=wallets,
        investment_accounts=investments,
    )
    return service, wallets, investments, algo


def test_fresh_pipeline_deposit_uses_canonical_split_and_unallocated_cash():
    service, wallets, investments, algo = _pipeline("CUST-FRESH")
    result = service.deposit_to_pipeline(
        "CUST-FRESH", 100.0, source="premium_payment", auto_allocate=True
    )
    assert result["success"] is True
    account = service.accounts["CUST-FRESH"]
    assert account.allocation_strategy != AllocationStrategy.CUSTOM
    assert account.wallet_balance == 30.0
    assert account.investment_balance == 65.0
    assert account.algo_trading_balance == 5.0
    assert wallets["CUST-FRESH"]["balance"] == 30.0
    row = investments["CUST-FRESH"]
    assert row["balance_is_unallocated_cash"] is True
    assert row["balance"] == 0.0
    assert round(row["index_balance"], 2) == 39.0
    assert round(row["bonds_balance"], 2) == 19.5
    assert round(row["crypto_balance"], 2) == 6.5
    assert algo["CUST-FRESH"]["available"] == 5.0


def test_existing_custom_allocation_is_kept():
    service, wallets, investments, algo = _pipeline("CUST-CUSTOM")
    account = service.get_or_create_account("CUST-CUSTOM")
    account.allocation_strategy = AllocationStrategy.CUSTOM
    account.allocation_config.wallet_pct = 10.0
    account.allocation_config.investment_pct = 80.0
    account.allocation_config.algo_trading_pct = 10.0
    result = service.deposit_to_pipeline("CUST-CUSTOM", 100.0, auto_allocate=True)
    assert result["success"] is True
    assert account.wallet_balance == 10.0
    assert account.investment_balance == 80.0
    assert account.algo_trading_balance == 10.0
    assert wallets["CUST-CUSTOM"]["balance"] == 10.0
    assert investments["CUST-CUSTOM"]["balance"] == 0.0
    assert algo["CUST-CUSTOM"]["available"] == 10.0


def test_orchestrator_credits_thirty_percent_of_savings_and_appends_seals():
    wallets = {"CUST-ORCH": {"balance": 100.0, "transactions": []}}
    investments = {}
    ledger = {}
    nft = {}
    existing = mint_token(
        nft,
        owner_id="CUST-ORCH",
        transaction_type="record",
        transaction_id="TX-EXISTING",
        amount=1.0,
        description="already sealed",
        metadata={"note": "do not edit"},
    )
    sealed_hash = existing["verification_hash"]
    orchestrator = ProcessPipelineOrchestrator(
        policies={
            "POL-ORCH": {
                "id": "POL-ORCH",
                "customer_id": "CUST-ORCH",
                "status": "active",
                "monthly_premium": 200.0,
                "annual_premium": 2400.0,
                "risk_premium_annual": 1200.0,
                "savings_premium_annual": 1200.0,
                "savings_addon": "balanced",
                "health_wallet": {"allocation_percentage": 25},
            }
        },
        health_wallets=wallets,
        investment_accounts=investments,
        transaction_ledger=ledger,
        nft_ledger=nft,
    )
    generated = orchestrator.automate_billing_cycle("POL-ORCH")
    breakdown = generated["premium_breakdown"]
    assert breakdown["savings_amount"] == 100.0
    assert breakdown["risk_amount"] == 100.0
    assert breakdown["split_label"] == "kernel"
    assert breakdown["health_wallet_amount"] == 30.0
    assert breakdown["investment_amount"] == 65.0
    assert breakdown["algo_amount"] == 5.0
    paid = orchestrator.process_billing_payment(generated["bill_id"], 200.0)
    assert paid["wallet_credit"]["amount"] == 30.0
    assert wallets["CUST-ORCH"]["balance"] == 130.0
    row = investments["CUST-ORCH"]
    assert row["balance"] == 0.0
    assert row["balance_is_unallocated_cash"] is True
    assert round(row["index_balance"] + row["bonds_balance"] + row["crypto_balance"], 2) == 65.0
    assert orchestrator.algo_balances["CUST-ORCH"]["available"] == 5.0
    assert nft[existing["token_id"]]["verification_hash"] == sealed_hash
    assert len(nft) > 1
    assert any(tx.get("type") == "premium_payment" for tx in ledger.values())


def test_auto_correct_does_not_add_a_gap_to_balance():
    customer_id = "CUST-GAP"
    investments = {
        customer_id: {
            "balance": 0.0,
            "index_balance": 40.0,
            "bonds_balance": 20.0,
            "crypto_balance": 10.0,
            "balance_is_unallocated_cash": True,
        }
    }
    wallets = {customer_id: {"balance": 30.0}}
    ledger = {
        "TX-DEP": {
            "id": "TX-DEP",
            "customer_id": customer_id,
            "type": "pipeline_deposit",
            "amount": 120.0,
        }
    }
    service = DataIntegrityService(
        health_wallets=wallets,
        investment_accounts=investments,
        transaction_ledger=ledger,
    )
    report = service.validate_customer_integrity(customer_id, auto_correct=True)
    assert report.discrepancy < -10
    assert investments[customer_id]["balance"] == 0.0
    assert report.corrections_applied
    assert report.corrections_applied[0]["action"] == "gap_left_in_place"
    historical = {
        "balance": 5000.0,
        "index_balance": 3000.0,
        "bonds_balance": 1500.0,
        "crypto_balance": 500.0,
    }
    assert service._investment_position(historical) == 5000.0


def test_checkout_payment_uses_kernel_savings_not_the_complement_of_risk():
    import web_portal.server as portal

    customer_id = "CUST-WRITER-ALIGN"
    policy_id = "POL-WRITER-ALIGN"
    portal.CUSTOMERS[customer_id] = {"id": customer_id, "name": "Writer Align"}
    portal.POLICIES[policy_id] = {
        "id": policy_id,
        "customer_id": customer_id,
        "status": "active",
        "annual_premium": 181.50,
        "monthly_premium": 181.50,
        "risk_premium_annual": 100.0,
        "savings_premium_annual": 50.0,
        "expense_loading_annual": 15.0,
        "profit_margin_annual": 16.50,
        "pricing_source": "pricing_kernel",
        "integrity_hash": "issued-pin",
    }
    portal.CUSTOMER_ALLOCATIONS.pop(customer_id, None)
    portal.HEALTH_WALLETS.pop(customer_id, None)
    portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
    existing = mint_token(
        portal.NFT_LEDGER,
        owner_id=customer_id,
        transaction_type="record",
        transaction_id="TX-WRITER-EXISTING",
        amount=1.0,
        description="existing seal",
    )
    sealed_hash = existing["verification_hash"]
    before_txs = set(portal.TRANSACTION_LEDGER.keys())
    before_nft = set(portal.NFT_LEDGER.keys())
    try:
        result = portal.process_customer_premium_payment(
            customer_id=customer_id,
            amount=181.50,
            policy_id=policy_id,
            allocate_to_investments=True,
            notify_customer=False,
        )
        assert result["success"] is True
        assert result["savings_allocated"] == 50.0
        assert result["risk_allocated"] == 100.0
        assert result["expense_amount"] == 15.0
        assert result["profit_amount"] == 16.50
        assert result["split_label"] == "kernel"
        assert result["allocation_source"] == "pipeline"
        assert portal.POLICIES[policy_id]["integrity_hash"] == "issued-pin"
        row = portal.INVESTMENT_ACCOUNTS[customer_id]
        assert row.get("balance_is_unallocated_cash") is True
        assert abs(float(row.get("balance") or 0)) < 0.02
        invested = (
            float(row.get("index_balance") or 0)
            + float(row.get("bonds_balance") or 0)
            + float(row.get("crypto_balance") or 0)
        )
        assert abs(invested - 32.50) < 0.05
        assert abs(float(portal.HEALTH_WALLETS[customer_id]["balance"]) - 15.0) < 0.05
        assert portal.NFT_LEDGER[existing["token_id"]]["verification_hash"] == sealed_hash
        new_txs = [
            tx for tx_id, tx in portal.TRANSACTION_LEDGER.items()
            if tx_id not in before_txs and tx.get("customer_id") == customer_id
        ]
        assert any(tx.get("type") == "premium_payment" for tx in new_txs)
    finally:
        portal.CUSTOMERS.pop(customer_id, None)
        portal.POLICIES.pop(policy_id, None)
        portal.HEALTH_WALLETS.pop(customer_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
        portal.CUSTOMER_ALLOCATIONS.pop(customer_id, None)
        for token_id in list(portal.NFT_LEDGER.keys()):
            if token_id not in before_nft:
                portal.NFT_LEDGER.pop(token_id, None)
        for tx_id in list(portal.TRANSACTION_LEDGER.keys()):
            if tx_id not in before_txs:
                portal.TRANSACTION_LEDGER.pop(tx_id, None)
        pipeline = getattr(portal, "savings_pipeline_service", None)
        if pipeline is not None and hasattr(pipeline, "accounts"):
            pipeline.accounts.pop(customer_id, None)
            pipeline.transactions = [
                row for row in pipeline.transactions
                if getattr(row, "customer_id", None) != customer_id
            ]
        unified = getattr(portal, "unified_balance_service", None)
        if unified is not None and hasattr(unified, "algo_trading_balances"):
            unified.algo_trading_balances.pop(customer_id, None)


def test_existing_breakdown_stays_visible_after_the_next_credit():
    """An older row stores the total in balance. The next slice must show up."""
    service, wallets, investments, algo = _pipeline("CUST-OLD")
    investments["CUST-OLD"] = {
        "balance": 1000.0,
        "index_balance": 600.0,
        "bonds_balance": 300.0,
        "crypto_balance": 100.0,
    }
    result = service.deposit_to_pipeline("CUST-OLD", 100.0, auto_allocate=True)
    assert result["success"] is True
    row = investments["CUST-OLD"]
    assert row["balance_is_unallocated_cash"] is True
    invested = row["index_balance"] + row["bonds_balance"] + row["crypto_balance"]
    assert abs((row["balance"] + invested) - 1065.0) < 0.05
    assert abs(wallets["CUST-OLD"]["balance"] - 30.0) < 0.05
    assert abs(algo["CUST-OLD"]["available"] - 5.0) < 0.05
    reader = UnifiedBalanceService(
        health_wallets=wallets,
        investment_accounts=investments,
        transaction_ledger={},
        nft_ledger={},
        record_transaction_func=lambda **kwargs: {},
        generate_nft_token_func=lambda **kwargs: {},
    )
    reader.algo_trading_balances = algo
    view = reader.get_unified_balance("CUST-OLD")
    assert abs(view["balances"]["investment_account"]["total_balance"] - (row["balance"] + invested)) < 0.05


def test_unbounded_custom_split_cannot_mint_more_than_collected_cash():
    assert bounded_distribution(10000, 0, 0) is None
    assert bounded_distribution(40, 50, 10) == (40.0, 50.0, 10.0)
    service, wallets, investments, algo = _pipeline("CUST-WILD")
    account = service.get_or_create_account("CUST-WILD")
    account.allocation_strategy = AllocationStrategy.CUSTOM
    account.allocation_config.wallet_pct = 10000.0
    account.allocation_config.investment_pct = 10000.0
    account.allocation_config.algo_trading_pct = 10000.0
    result = service.deposit_to_pipeline("CUST-WILD", 100.0, auto_allocate=True)
    assert result["success"] is True
    assert account.wallet_balance == 30.0
    assert account.investment_balance == 65.0
    assert account.algo_trading_balance == 5.0
    assert wallets["CUST-WILD"]["balance"] == 30.0
    assert investments["CUST-WILD"]["balance"] == 0.0
    assert algo["CUST-WILD"]["available"] == 5.0


def test_side_by_side_subs_are_not_peeled_out_of_cash():
    account = {
        "balance": 0.0,
        "index_balance": 39.0,
        "bonds_balance": 19.5,
        "crypto_balance": 6.5,
    }
    mark_unallocated_cash(account)
    assert account["balance"] == 0.0
    assert account["balance_is_unallocated_cash"] is True
    assert account["index_balance"] == 39.0


def test_leftover_pipeline_cash_is_not_reduced_by_invested_subs():
    """Cash that already sits beside invested sub-balances stays put."""
    account = {
        "balance": 600.0,
        "index_balance": 156.0,
        "bonds_balance": 78.0,
        "crypto_balance": 26.0,
        "allocations": [{
            "type": "pipeline_allocation",
            "total_amount": 260.0,
        }],
    }
    mark_unallocated_cash(account)
    assert account["balance"] == 600.0
    assert account["balance_is_unallocated_cash"] is True
    assert account["index_balance"] == 156.0


def test_bare_leftover_cash_beside_holdings_is_not_peeled():
    account = {
        "balance": 600.0,
        "index_balance": 240.0,
        "bonds_balance": 120.0,
        "crypto_balance": 40.0,
    }
    mark_unallocated_cash(account)
    assert account["balance"] == 600.0
    assert account["balance_is_unallocated_cash"] is True
    assert account["index_balance"] == 240.0


def test_matching_cash_funded_by_an_allocation_stays_beside_holdings():
    account = {
        "balance": 65.0,
        "index_balance": 39.0,
        "bonds_balance": 19.5,
        "crypto_balance": 6.5,
        "allocations": [{
            "total_amount": 65.0,
            "index": 39.0,
            "bonds": 19.5,
            "crypto": 6.5,
        }],
    }
    mark_unallocated_cash(account)
    assert account["balance"] == 65.0
    assert account["balance_is_unallocated_cash"] is True
    assert account["index_balance"] == 39.0


def test_deposit_breakdown_inside_the_total_is_still_peeled():
    account = {
        "balance": 1200.0,
        "index_balance": 600.0,
        "bonds_balance": 300.0,
        "crypto_balance": 100.0,
        "deposits": [{
            "amount": 1000.0,
            "index_amount": 600.0,
            "bonds_amount": 300.0,
            "crypto_amount": 100.0,
        }],
    }
    mark_unallocated_cash(account)
    assert account["balance"] == 200.0
    assert account["balance_is_unallocated_cash"] is True
    assert account["index_balance"] == 600.0


def test_later_deposit_keeps_pipeline_cash_beside_invested_subs():
    service, wallets, investments, algo = _pipeline("CUST-BESIDE")
    investments["CUST-BESIDE"] = {
        "balance": 600.0,
        "index_balance": 156.0,
        "bonds_balance": 78.0,
        "crypto_balance": 26.0,
        "deposits": [],
        "allocations": [{
            "type": "pipeline_allocation",
            "total_amount": 260.0,
        }],
    }
    result = service.deposit_to_pipeline("CUST-BESIDE", 100.0, auto_allocate=True)
    assert result["success"] is True
    row = investments["CUST-BESIDE"]
    invested = row["index_balance"] + row["bonds_balance"] + row["crypto_balance"]
    assert row["balance_is_unallocated_cash"] is True
    assert abs(row["balance"] - 600.0) < 0.05
    assert abs(invested - 325.0) < 0.05
    assert abs(wallets["CUST-BESIDE"]["balance"] - 30.0) < 0.05
    assert abs(algo["CUST-BESIDE"]["available"] - 5.0) < 0.05


def test_allocate_marks_cash_so_the_new_slice_is_visible():
    service, wallets, investments, algo = _pipeline("CUST-ALLOC")
    account = service.get_or_create_account("CUST-ALLOC")
    account.cash_balance = 100.0
    investments["CUST-ALLOC"] = {
        "balance": 600.0,
        "index_balance": 156.0,
        "bonds_balance": 78.0,
        "crypto_balance": 26.0,
        "allocations": [{
            "type": "pipeline_allocation",
            "total_amount": 260.0,
        }],
    }
    result = service.allocate_cash_balance("CUST-ALLOC")
    assert result["success"] is True
    row = investments["CUST-ALLOC"]
    invested = row["index_balance"] + row["bonds_balance"] + row["crypto_balance"]
    assert row["balance_is_unallocated_cash"] is True
    assert abs(row["balance"] - 500.0) < 0.05
    assert abs(invested - 325.0) < 0.05
    reader = UnifiedBalanceService(
        health_wallets=wallets,
        investment_accounts=investments,
        transaction_ledger={},
        nft_ledger={},
        record_transaction_func=lambda **kwargs: {},
        generate_nft_token_func=lambda **kwargs: {},
    )
    reader.algo_trading_balances = algo
    view = reader.get_unified_balance("CUST-ALLOC")
    assert abs(view["balances"]["investment_account"]["total_balance"] - 825.0) < 0.05


def test_checkout_without_pipeline_service_still_credits_savings():
    import web_portal.server as portal

    customer_id = "CUST-NO-PIPE"
    policy_id = "POL-NO-PIPE"
    portal.CUSTOMERS[customer_id] = {"id": customer_id, "name": "No Pipe"}
    portal.POLICIES[policy_id] = {
        "id": policy_id,
        "customer_id": customer_id,
        "status": "active",
        "annual_premium": 200.0,
        "monthly_premium": 200.0,
        "risk_premium_annual": 100.0,
        "savings_premium_annual": 100.0,
        "pricing_source": "pricing_kernel",
    }
    portal.CUSTOMER_ALLOCATIONS.pop(customer_id, None)
    portal.HEALTH_WALLETS.pop(customer_id, None)
    portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
    saved_enabled = portal.savings_pipeline_enabled
    saved_service = portal.savings_pipeline_service
    portal.savings_pipeline_enabled = False
    portal.savings_pipeline_service = None
    try:
        result = portal.process_customer_premium_payment(
            customer_id=customer_id,
            amount=200.0,
            policy_id=policy_id,
            use_pipeline=True,
            notify_customer=False,
        )
        assert result["success"] is True
        assert result["allocation_source"] == "direct_investment"
        assert result["savings_allocated"] == 100.0
        assert abs(float(portal.HEALTH_WALLETS[customer_id]["balance"]) - 30.0) < 0.05
        row = portal.INVESTMENT_ACCOUNTS[customer_id]
        invested = (
            float(row["index_balance"]) + float(row["bonds_balance"]) + float(row["crypto_balance"])
        )
        assert abs(invested - 65.0) < 0.05
        assert abs(float(row["balance"])) < 0.02
    finally:
        portal.savings_pipeline_enabled = saved_enabled
        portal.savings_pipeline_service = saved_service
        portal.CUSTOMERS.pop(customer_id, None)
        portal.POLICIES.pop(policy_id, None)
        portal.HEALTH_WALLETS.pop(customer_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)


def test_orchestrator_algo_credit_lands_in_the_injected_store():
    shared = {}
    investments = {
        "CUST-OLD": {
            "balance": 1000.0,
            "index_balance": 600.0,
            "bonds_balance": 300.0,
            "crypto_balance": 100.0,
        }
    }
    wallets = {"CUST-OLD": {"balance": 0.0, "transactions": []}}
    orchestrator = ProcessPipelineOrchestrator(
        policies={
            "POL-OLD": {
                "id": "POL-OLD",
                "customer_id": "CUST-OLD",
                "status": "active",
                "monthly_premium": 200.0,
                "annual_premium": 2400.0,
                "risk_premium_annual": 1200.0,
                "savings_premium_annual": 1200.0,
                "pricing_source": "pricing_kernel",
            }
        },
        health_wallets=wallets,
        investment_accounts=investments,
        algo_balances=shared,
    )
    generated = orchestrator.automate_billing_cycle("POL-OLD")
    paid = orchestrator.process_billing_payment(generated["bill_id"], 200.0)
    assert paid["success"] is True
    assert shared["CUST-OLD"]["available"] == 5.0
    assert orchestrator.algo_balances is shared
    row = investments["CUST-OLD"]
    invested = row["index_balance"] + row["bonds_balance"] + row["crypto_balance"]
    assert row["balance_is_unallocated_cash"] is True
    assert abs((row["balance"] + invested) - 1065.0) < 0.05


def test_flagged_position_keeps_holdings_when_cash_is_zero():
    books = investment_books({
        "balance": 0.0,
        "index_balance": 390.0,
        "bonds_balance": 195.0,
        "crypto_balance": 65.0,
        "balance_is_unallocated_cash": True,
    })
    assert books["cash"] == 0.0
    assert books["invested"] == 650.0
    assert books["position"] == 650.0


def test_legacy_total_is_not_added_to_its_own_breakdown():
    books = investment_books({
        "balance": 1000.0,
        "index_balance": 600.0,
        "bonds_balance": 300.0,
        "crypto_balance": 100.0,
    })
    assert books["position"] == 1000.0
    assert books["cash"] == 0.0
    assert books["unallocated_cash"] is False


def _cents(value):
    return int(round(value * 100))


@pytest.mark.parametrize("mix", [(60.0, 30.0, 10.0), (50.0, 50.0, 0.0), (33.33, 33.33, 33.34), (0.0, 0.0, 100.0),
                                 (70.0, 0.0, 30.0), (0.0, 50.0, 50.0)])
def test_an_invested_amount_is_divided_to_the_cent_and_no_part_is_negative(mix):
    from services.savings_pipeline_service import split_invested_amount

    for cents in list(range(100, 400)) + [1001, 3333, 99999, 100000000]:
        amount = cents / 100.0
        parts = split_invested_amount(amount, *mix)
        assert sum(_cents(part) for part in parts) == cents, (amount, parts)
        assert all(part >= 0 for part in parts), (amount, parts)
        for part, percent in zip(parts, mix):
            assert abs(part - amount * percent / 100.0) < 0.01 + 1e-9, (amount, parts)
            if percent == 0:
                assert part == 0.0, (amount, parts)


@pytest.mark.parametrize("mix", [(150.0, -50.0, 0.0), (10000.0, 30.0, 10.0), (60.0, 30.0, 30.0), (0.0, 0.0, 0.0),
                                 ("sixty", 30.0, 10.0), (None, None, None), (float("nan"), 30.0, 10.0)])
def test_a_mix_that_is_not_three_percents_summing_to_100_is_divided_60_30_10(mix):
    from services.savings_pipeline_service import split_invested_amount

    assert split_invested_amount(200.0, *mix) == (120.0, 60.0, 20.0)


def test_an_invested_deposit_raises_the_position_by_its_amount_on_either_row_shape():
    from services.savings_pipeline_service import credit_invested_deposit

    flagged = {"balance": 40.0, "index_balance": 6.0, "bonds_balance": 3.0, "crypto_balance": 1.0,
               "balance_is_unallocated_cash": True}
    older = {"balance": 50.0, "index_balance": 6.0, "bonds_balance": 3.0, "crypto_balance": 1.0,
             "deposits": [{"amount": 10.0, "index_amount": 6.0, "bonds_amount": 3.0, "crypto_amount": 1.0}]}
    assert investment_books(flagged)["position"] == investment_books(older)["position"] == 50.0

    for row in (flagged, older):
        landed = credit_invested_deposit(row, 5.0, 60.0, 30.0, 10.0)
        assert landed == {"amount": 5.0, "index": 3.0, "bonds": 1.5, "crypto": 0.5, "position": 55.0, "cash": 40.0}
        books = investment_books(row)
        assert (books["cash"], books["invested"], books["position"]) == (40.0, 15.0, 55.0)

    # The cash on a flagged row is not touched. An older row keeps its total in balance.
    assert flagged["balance"] == 40.0 and older["balance"] == 55.0
    assert "balance_is_unallocated_cash" not in older

    # An older row reads the same after it is peeled as the flagged row does now.
    older["deposits"].append({"amount": 5.0, "index_amount": 3.0, "bonds_amount": 1.5, "crypto_amount": 0.5})
    mark_unallocated_cash(older)
    for field in ("balance", "index_balance", "bonds_balance", "crypto_balance"):
        assert older[field] == flagged[field], field


def test_an_invested_deposit_does_not_move_the_fraction_of_a_cent_a_holding_carries():
    """A premium's savings slice is written unrounded. Rounding it away would change the position by 4.99."""
    from services.savings_pipeline_service import credit_invested_deposit

    row = {"balance": 40.0, "index_balance": 6.004, "bonds_balance": 3.004, "crypto_balance": 1.004,
           "balance_is_unallocated_cash": True}
    assert investment_books(row)["position"] == 50.01

    landed = credit_invested_deposit(row, 5.0, 60.0, 30.0, 10.0)

    assert landed["position"] == investment_books(row)["position"] == 55.01
    held = row["index_balance"] + row["bonds_balance"] + row["crypto_balance"]
    assert abs(held - 15.012) < 1e-9
    # A holding that is in whole cents stays in whole cents.
    tidy = {"balance": 0.0, "index_balance": 0.1, "bonds_balance": 0.2, "crypto_balance": 0.7,
            "balance_is_unallocated_cash": True}
    credit_invested_deposit(tidy, 1.0, 20.0, 10.0, 70.0)
    assert (tidy["index_balance"], tidy["bonds_balance"], tidy["crypto_balance"]) == (0.3, 0.3, 1.4)


@pytest.mark.parametrize("amount", [0, -5.0, float("nan"), float("inf"), None, "ten", 0.004])
def test_an_invested_deposit_that_has_no_amount_lands_nothing(amount):
    from services.savings_pipeline_service import credit_invested_deposit

    row = {"balance": 40.0, "index_balance": 6.0, "bonds_balance": 3.0, "crypto_balance": 1.0,
           "balance_is_unallocated_cash": True}
    before = dict(row)
    assert credit_invested_deposit(row, amount, 60.0, 30.0, 10.0) is None
    assert credit_invested_deposit(None, 5.0, 60.0, 30.0, 10.0) is None
    assert row == before


@pytest.mark.parametrize("flag", [True, False])
def test_an_invested_deposit_on_a_row_it_cannot_read_writes_none_of_it(flag):
    from services.savings_pipeline_service import credit_invested_deposit

    row = {"balance": 40.0, "index_balance": 6.0, "bonds_balance": 3.0, "crypto_balance": "unreadable"}
    if flag:
        row["balance_is_unallocated_cash"] = True
    before = dict(row)
    with pytest.raises(ValueError):
        credit_invested_deposit(row, 5.0, 60.0, 30.0, 10.0)
    assert row == before


def _investment_deposit_books(portal, monkeypatch, customer_id, row, wallet=100.0):
    _keep_injected_portal_state()
    monkeypatch.setitem(portal.INVESTMENT_ACCOUNTS, customer_id, row)
    monkeypatch.setitem(portal.HEALTH_WALLETS, customer_id, {"balance": wallet, "transactions": []})
    monkeypatch.delitem(portal.CUSTOMER_ALLOCATIONS, customer_id, raising=False)
    return _trade_session(portal, "phins_invdep_" + customer_id.lower(), "customer", customer_id)


def _total_assets(customer_id, as_owner):
    status, body = _post_json("/api/unified-payment/balances", {"customer_id": customer_id}, as_owner)
    assert status == 200, body
    return body["total_assets"], body["balances"]["investment"]


def test_a_transfer_into_the_investment_account_is_counted_once(monkeypatch):
    """A row whose ``balance`` is unallocated cash took the amount there and again on its holdings."""
    import web_portal.server as portal

    customer_id = "CUST-INVDEP-1"
    row = {"balance": 40.0, "index_balance": 6.0, "bonds_balance": 3.0, "crypto_balance": 1.0,
           "allocations": [], "balance_is_unallocated_cash": True}
    as_owner = _investment_deposit_books(portal, monkeypatch, customer_id, row)
    total_before, investment_before = _total_assets(customer_id, as_owner)
    assert investment_before["balance"] == 50.0 and investment_before["cash_balance"] == 40.0
    rows, record = [], portal.record_transaction

    def recorded(**row):
        rows.append(row)
        return record(**row)

    monkeypatch.setattr(portal, "record_transaction", recorded)

    status, body = _post_json("/api/unified-payment/deposit", {
        "customer_id": customer_id, "amount": 5.0, "destination": "investment",
        "payment_method": "internal_transfer", "source_account": "health_wallet"}, as_owner)

    assert status == 200 and body["success"] is True, body
    assert portal.HEALTH_WALLETS[customer_id]["balance"] == 95.0
    # The money is invested by the mix. The unallocated cash is not touched.
    assert (row["balance"], row["index_balance"], row["bonds_balance"], row["crypto_balance"]) == (40.0, 9.0, 4.5, 1.5)
    assert body["investment_allocation"] == {"index": 3.0, "bonds": 1.5, "crypto": 0.5}
    assert body["destination_new_balance"] == 55.0
    # The row had no deposit list. The deposit is still recorded, with the parts it landed as.
    assert [(d["id"], d["amount"], d["index_amount"], d["bonds_amount"], d["crypto_amount"], d["source"])
            for d in row["deposits"]] == [(body["transaction_id"], 5.0, 3.0, 1.5, 0.5, "health_wallet")]

    total_after, investment_after = _total_assets(customer_id, as_owner)
    assert investment_after["balance"] == 55.0 and investment_after["cash_balance"] == 40.0
    # Moving money between a customer's own accounts does not change what they hold.
    assert total_after == total_before
    assert [(made["tx_type"], made["amount"], made["metadata"]["new_balance"]) for made in rows] == [
        ("internal_transfer", 5.0, 55.0)]


def test_a_card_deposit_into_the_investment_account_is_counted_once_in_the_customers_mix(monkeypatch):
    import web_portal.server as portal

    customer_id = "CUST-INVDEP-2"
    row = {"balance": 0.0, "index_balance": 0.0, "bonds_balance": 0.0, "crypto_balance": 0.0,
           "deposits": [], "balance_is_unallocated_cash": True}
    as_owner = _investment_deposit_books(portal, monkeypatch, customer_id, row, wallet=0.0)
    monkeypatch.setitem(portal.CUSTOMER_ALLOCATIONS, customer_id, {"index_pct": 50.0, "bonds_pct": 50.0,
                                                                  "crypto_pct": 0.0})
    total_before, _investment = _total_assets(customer_id, as_owner)

    status, body = _post_json("/api/unified-payment/deposit", {
        "customer_id": customer_id, "amount": 1.01, "destination": "investment",
        "payment_method": "credit_card"}, as_owner)

    assert status == 200 and body["success"] is True and body.get("status") == "completed", body
    parts = body["investment_allocation"]
    assert sorted([parts["index"], parts["bonds"]]) == [0.5, 0.51] and parts["crypto"] == 0.0
    assert row["balance"] == 0.0 and row["crypto_balance"] == 0.0
    assert _cents(row["index_balance"]) + _cents(row["bonds_balance"]) == 101
    assert body["destination_new_balance"] == 1.01
    total_after, investment_after = _total_assets(customer_id, as_owner)
    assert investment_after["balance"] == 1.01
    assert _cents(total_after) - _cents(total_before) == 101


def test_a_transfer_into_an_older_investment_row_still_lands_in_its_total(monkeypatch):
    import web_portal.server as portal

    customer_id = "CUST-INVDEP-3"
    row = {"balance": 50.0, "index_balance": 6.0, "bonds_balance": 3.0, "crypto_balance": 1.0, "deposits": []}
    as_owner = _investment_deposit_books(portal, monkeypatch, customer_id, row)
    total_before, _investment = _total_assets(customer_id, as_owner)

    status, body = _post_json("/api/unified-payment/deposit", {
        "customer_id": customer_id, "amount": 5.0, "destination": "investment",
        "payment_method": "internal_transfer", "source_account": "health_wallet"}, as_owner)

    assert status == 200 and body["success"] is True, body
    assert (row["balance"], row["index_balance"], row["bonds_balance"], row["crypto_balance"]) == (55.0, 9.0, 4.5, 1.5)
    assert "balance_is_unallocated_cash" not in row
    assert body["destination_new_balance"] == 55.0
    total_after, investment_after = _total_assets(customer_id, as_owner)
    assert investment_after["balance"] == 55.0 and total_after == total_before


def test_a_transfer_the_investment_row_cannot_take_goes_back_to_the_wallet(monkeypatch):
    import web_portal.server as portal

    customer_id = "CUST-INVDEP-6"
    row = {"balance": 40.0, "index_balance": 6.0, "bonds_balance": 3.0, "crypto_balance": "unreadable",
           "deposits": [], "balance_is_unallocated_cash": True}
    as_owner = _investment_deposit_books(portal, monkeypatch, customer_id, row)
    before = dict(row)
    rows = []
    monkeypatch.setattr(portal, "record_transaction", lambda **made: rows.append(made) or {})

    status, body = _post_json("/api/unified-payment/deposit", {
        "customer_id": customer_id, "amount": 5.0, "destination": "investment",
        "payment_method": "internal_transfer", "source_account": "health_wallet"}, as_owner)

    assert status == 500 and set(body) == {"error"}, body
    assert portal.HEALTH_WALLETS[customer_id]["balance"] == 100.0
    assert row == before and rows == []

    # A credit that does not land opens no row for a customer who had none.
    stranger = "CUST-INVDEP-7"
    monkeypatch.delitem(portal.INVESTMENT_ACCOUNTS, stranger, raising=False)
    import services.savings_pipeline_service as pipeline

    monkeypatch.setattr(pipeline, "credit_invested_deposit", lambda *_row_and_amount: None)
    as_stranger = _trade_session(portal, "phins_invdep_stranger", "customer", stranger)
    status, body = _post_json("/api/unified-payment/deposit", {
        "customer_id": stranger, "amount": 5.0, "destination": "investment",
        "payment_method": "credit_card"}, as_stranger)
    assert status == 500 and body == {"error": "Investment deposit was not credited"}, body
    assert stranger not in portal.INVESTMENT_ACCOUNTS and rows == []


@pytest.mark.parametrize("request_fields", [
    {"destination": "investment", "payment_method": "internal_transfer", "source_account": "health_wallet"},
    {"destination": "health_wallet", "payment_method": "internal_transfer", "source_account": "investment"},
    {"destination": "investment", "payment_method": "credit_card"},
    {"destination": "health_wallet", "payment_method": "credit_card"},
])
@pytest.mark.parametrize("amount, refusal", [
    (float("nan"), "A number in the request is not a finite number"),
    (float("inf"), "A number in the request is not a finite number"),
    (float("-inf"), "A number in the request is not a finite number"),
    ("nan", "amount must be a number"), ("inf", "amount must be a number"), ("-inf", "amount must be a number"),
    (0.99, "Amount must be between $1 and $1,000,000"), (1000000.01, "Amount must be between $1 and $1,000,000"),
])
def test_a_payment_whose_amount_is_not_from_1_to_1000000_moves_nothing(monkeypatch, request_fields, amount,
                                                                       refusal):
    """NaN is neither below 1 nor above the cap. It was debited, and left the wallet balance as NaN.

    A number that is not finite is now refused when the request is read, before the route's own range check.
    """
    import web_portal.server as portal

    customer_id = "CUST-INVDEP-9"
    row = {"balance": 40.0, "index_balance": 6.0, "bonds_balance": 3.0, "crypto_balance": 1.0,
           "deposits": [], "balance_is_unallocated_cash": True}
    as_owner = _investment_deposit_books(portal, monkeypatch, customer_id, row)
    wallet = portal.HEALTH_WALLETS[customer_id]
    row_before = dict(row, deposits=list(row["deposits"]))
    wallet_before = dict(wallet, transactions=list(wallet["transactions"]))
    rows = []
    monkeypatch.setattr(portal, "record_transaction", lambda **made: rows.append(made) or {})

    status, body = _post_json("/api/unified-payment/deposit",
                              dict(request_fields, customer_id=customer_id, amount=amount), as_owner)

    assert status == 400 and body == {"error": refusal}, body
    assert row == row_before and wallet == wallet_before and rows == []


def test_an_added_investment_deposit_is_counted_once(monkeypatch):
    """``POST /api/customer/investment/deposit`` wrote the same two lines for one amount."""
    import web_portal.server as portal

    customer_id = "CUST-INVDEP-4"
    row = {"balance": 40.0, "index_balance": 6.0, "bonds_balance": 3.0, "crypto_balance": 1.0,
           "allocations": [], "balance_is_unallocated_cash": True}
    as_owner = _investment_deposit_books(portal, monkeypatch, customer_id, row)
    request = {"customer_id": customer_id, "amount": 20.0, "deposit_type": "additional_savings"}
    rows, record = [], portal.record_transaction

    def recorded(**made):
        rows.append(made)
        return record(**made)

    monkeypatch.setattr(portal, "record_transaction", recorded)

    status, body = _post_json("/api/customer/investment/deposit", request, as_owner)

    assert status == 200 and body["success"] is True, body
    assert [(made["tx_type"], made["amount"], made["metadata"]["new_balance"]) for made in rows] == [
        ("investment_deposit", 20.0, 70.0)]
    assert (row["balance"], row["index_balance"], row["bonds_balance"], row["crypto_balance"]) == (40.0, 18.0, 9.0, 3.0)
    assert body["investment_breakdown"] == {"index": 12.0, "bonds": 6.0, "crypto": 2.0}
    assert body["account_balance"] == 70.0
    assert body["account_details"] == {"index_balance": 18.0, "bonds_balance": 9.0, "crypto_balance": 3.0}
    assert [(d["amount"], d["index_amount"], d["bonds_amount"], d["crypto_amount"]) for d in row["deposits"]] == [
        (20.0, 12.0, 6.0, 2.0)]
    status, account = _post_json("/api/customer/investment/account", {"customer_id": customer_id}, as_owner)
    assert status == 200 and (account["total_balance"], account["cash_balance"]) == (70.0, 40.0), account
    _total, investment = _total_assets(customer_id, as_owner)
    assert investment["balance"] == 70.0 and investment["cash_balance"] == 40.0

    # An amount that is not a number lands nothing.
    before = {key: value for key, value in row.items() if key != "deposits"}
    deposits_before = len(row["deposits"])
    status, body = _post_json("/api/customer/investment/deposit", dict(request, amount=float("nan")), as_owner)
    assert status == 400 and set(body) == {"error"}, body
    assert {key: value for key, value in row.items() if key != "deposits"} == before
    assert len(row["deposits"]) == deposits_before and len(rows) == 1

    # And it opens no row for a customer who had none.
    stranger = "CUST-INVDEP-8"
    monkeypatch.delitem(portal.INVESTMENT_ACCOUNTS, stranger, raising=False)
    as_stranger = _trade_session(portal, "phins_invdep_added_stranger", "customer", stranger)
    status, body = _post_json("/api/customer/investment/deposit",
                              {"customer_id": stranger, "amount": float("nan")}, as_stranger)
    assert status == 400 and set(body) == {"error"}, body
    assert stranger not in portal.INVESTMENT_ACCOUNTS and len(rows) == 1


def test_an_added_investment_deposit_on_an_older_row_still_lands_in_its_total(monkeypatch):
    import web_portal.server as portal

    customer_id = "CUST-INVDEP-5"
    row = {"balance": 50.0, "index_balance": 6.0, "bonds_balance": 3.0, "crypto_balance": 1.0, "deposits": []}
    as_owner = _investment_deposit_books(portal, monkeypatch, customer_id, row)

    status, body = _post_json("/api/customer/investment/deposit", {
        "customer_id": customer_id, "amount": 20.0, "deposit_type": "additional_savings"}, as_owner)

    assert status == 200 and body["success"] is True, body
    assert (row["balance"], row["index_balance"], row["bonds_balance"], row["crypto_balance"]) == (70.0, 18.0, 9.0, 3.0)
    assert body["account_balance"] == 70.0


def test_an_added_investment_deposit_is_recorded_at_the_amount_that_was_credited(monkeypatch):
    """The credit is in whole cents. The deposit row and the ledger row say the same amount."""
    import web_portal.server as portal

    customer_id = "CUST-INVDEP-10"
    row = {"balance": 40.0, "index_balance": 6.0, "bonds_balance": 3.0, "crypto_balance": 1.0,
           "deposits": [], "balance_is_unallocated_cash": True}
    as_owner = _investment_deposit_books(portal, monkeypatch, customer_id, row)
    rows, record = [], portal.record_transaction

    def recorded(**made):
        rows.append(made)
        return record(**made)

    monkeypatch.setattr(portal, "record_transaction", recorded)

    status, body = _post_json("/api/customer/investment/deposit",
                              {"customer_id": customer_id, "amount": 20.014}, as_owner)

    assert status == 200 and body["success"] is True, body
    assert body["account_balance"] == 70.01 and body["deposit"]["amount"] == 20.01
    assert [d["amount"] for d in row["deposits"]] == [20.01]
    assert [(made["amount"], made["metadata"]["new_balance"]) for made in rows] == [(20.01, 70.01)]
    parts = body["investment_breakdown"]
    assert _cents(parts["index"]) + _cents(parts["bonds"]) + _cents(parts["crypto"]) == 2001

    # Less than a cent is not a deposit.
    status, body = _post_json("/api/customer/investment/deposit",
                              {"customer_id": customer_id, "amount": 0.004}, as_owner)
    assert status == 400 and set(body) == {"error"}, body
    assert len(row["deposits"]) == 1 and len(rows) == 1


def test_withdrawal_takes_flagged_cash_before_holdings():
    account = {
        "balance": 100.0,
        "index_balance": 390.0,
        "bonds_balance": 195.0,
        "crypto_balance": 65.0,
        "balance_is_unallocated_cash": True,
    }
    moved = apply_investment_withdrawal(account, 150.0)
    assert moved["applied"] == 150.0
    assert moved["cash_taken"] == 100.0
    assert account["balance"] == 0.0
    remaining = account["index_balance"] + account["bonds_balance"] + account["crypto_balance"]
    assert abs(remaining - 600.0) < 0.05
    assert investment_books(account)["position"] == 600.0


def test_withdrawal_cannot_mint_past_the_position():
    account = {
        "balance": 0.0,
        "index_balance": 60.0,
        "bonds_balance": 30.0,
        "crypto_balance": 10.0,
        "balance_is_unallocated_cash": True,
    }
    moved = apply_investment_withdrawal(account, 500.0)
    assert moved["applied"] == 100.0
    assert account["balance"] == 0.0
    assert account["index_balance"] == 0.0
    assert account["bonds_balance"] == 0.0
    assert account["crypto_balance"] == 0.0


def test_algo_credit_cannot_exceed_the_position():
    """A credit already posted for more than the position is clawed back."""
    account = {
        "balance": 0.0,
        "index_balance": 60.0,
        "bonds_balance": 30.0,
        "crypto_balance": 10.0,
        "balance_is_unallocated_cash": True,
        "algo_trading_profits": 5.0,
    }
    algo = {"available": 500.0}
    settled = settle_investment_to_algo(account, 500.0, algo)
    assert settled["applied"] == 100.0
    assert settled["shortfall"] == 400.0
    assert algo["available"] == 100.0
    assert account["algo_trading_profits"] == 105.0
    assert investment_books(account)["position"] == 0.0


def _balance_service(accounts):
    recorded = []

    def _record(**kwargs):
        recorded.append(kwargs)
        return {"id": "TX-1", "nft_token_id": "NFT-1"}

    service = UnifiedBalanceService(
        health_wallets={},
        investment_accounts=accounts,
        transaction_ledger={},
        nft_ledger={},
        record_transaction_func=_record,
        generate_nft_token_func=lambda *args, **kwargs: {},
    )
    return service, recorded


def test_transfer_to_algo_refuses_more_than_the_position():
    accounts = {
        "CUST-1": {
            "balance": 0.0,
            "index_balance": 60.0,
            "bonds_balance": 30.0,
            "crypto_balance": 10.0,
            "balance_is_unallocated_cash": True,
        }
    }
    service, recorded = _balance_service(accounts)
    result = service.transfer_to_algo_trading("CUST-1", 500.0, "investment_account")
    assert result["success"] is False
    assert result["available_balance"] == 100.0
    assert accounts["CUST-1"]["index_balance"] == 60.0
    assert "CUST-1" not in service.algo_trading_balances
    assert recorded == []


def test_transfer_to_algo_keeps_holdings_when_cash_covers_it():
    accounts = {
        "CUST-1": {
            "balance": 200.0,
            "index_balance": 390.0,
            "bonds_balance": 195.0,
            "crypto_balance": 65.0,
            "balance_is_unallocated_cash": True,
        }
    }
    service, recorded = _balance_service(accounts)
    result = service.transfer_to_algo_trading("CUST-1", 100.0, "investment_account")
    assert result["success"] is True
    assert result["amount"] == 100.0
    assert result["new_algo_balance"] == 100.0
    assert result["new_source_balance"] == 750.0
    assert accounts["CUST-1"]["balance"] == 100.0
    assert accounts["CUST-1"]["index_balance"] == 390.0
    assert accounts["CUST-1"]["bonds_balance"] == 195.0
    assert accounts["CUST-1"]["crypto_balance"] == 65.0
    assert service.algo_trading_balances["CUST-1"]["available"] == 100.0
    assert recorded[0]["amount"] == 100.0
    assert investment_books(accounts["CUST-1"])["position"] == 750.0


def test_shared_tracker_deposit_keeps_the_canonical_row():
    """The tracker book is the customer row. Crediting algo must not replace it."""
    accounts = {
        "CUST-1": {
            "balance": 40.0,
            "index_balance": 60.0,
            "bonds_balance": 30.0,
            "crypto_balance": 10.0,
            "balance_is_unallocated_cash": True,
            "deposits": [{"id": "DEP-1", "amount": 100.0}],
            "algo_trading_profits": 0.0,
        }
    }
    recorded = []

    def _record(**kwargs):
        recorded.append(kwargs)
        return {"id": "TX-1", "nft_token_id": "NFT-1"}

    tracker = PortfolioTrackerService(
        investment_accounts=accounts,
        record_transaction_func=_record,
    )
    assert tracker.investment_accounts is accounts
    row = accounts["CUST-1"]
    settled = settle_investment_to_algo(row, 50.0)
    remaining = investment_books(row)["position"]
    result = tracker.deposit_to_algo(
        "CUST-1",
        settled["applied"],
        "investment",
        debit_source=False,
        source_balance_after=remaining,
    )
    assert result["success"] is True
    assert settled["applied"] == 50.0
    assert remaining == 90.0
    assert result["source_balance"] == 90.0
    assert recorded[0]["metadata"]["source_balance_after"] == 90.0
    assert row["deposits"][0]["id"] == "DEP-1"
    assert row["balance_is_unallocated_cash"] is True
    assert row["balance"] == 0.0
    assert investment_books(row)["position"] == 90.0
    assert tracker.algo_balances["CUST-1"]["available"] == 50.0
    assert row["algo_trading_profits"] == 50.0


def _flagged_row():
    return {
        "balance": 40.0,
        "index_balance": 60.0,
        "bonds_balance": 30.0,
        "crypto_balance": 10.0,
        "balance_is_unallocated_cash": True,
        "deposits": [{"id": "DEP-1", "amount": 100.0}],
        "algo_trading_profits": 7.0,
    }


def test_overlapping_transfers_credit_the_position_once():
    account = _flagged_row()
    credited = []
    ready = threading.Barrier(4)

    def credit(applied, remaining):
        credited.append((applied, remaining))
        return {"success": True}

    def worker():
        ready.wait(timeout=5)
        credit_settled_investment(account, 140.0, credit)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()

    assert sum(item[0] for item in credited) == 140.0
    assert credited[0][1] == 0.0
    assert investment_books(account)["position"] == 0.0
    assert account["deposits"][0]["id"] == "DEP-1"
    assert account["balance_is_unallocated_cash"] is True


def test_failed_seal_restores_the_row_and_a_retry_moves_the_funds_once():
    account = _flagged_row()
    accounts = {"CUST-1": account}
    calls = {"raised": False}
    recorded = []

    def _record(**kwargs):
        if not calls["raised"]:
            calls["raised"] = True
            raise RuntimeError("seal failed")
        recorded.append(kwargs)
        return {"id": "TX-1", "nft_token_id": "NFT-1"}

    tracker = PortfolioTrackerService(
        investment_accounts=accounts,
        record_transaction_func=_record,
    )

    def credit(applied, remaining):
        return tracker.deposit_to_algo(
            "CUST-1",
            applied,
            "investment",
            debit_source=False,
            source_balance_after=remaining,
        )

    try:
        credit_settled_investment(account, 50.0, credit)
        raised = False
    except RuntimeError:
        raised = True
    assert raised is True
    assert investment_books(account)["position"] == 140.0
    assert account["balance"] == 40.0
    assert account["index_balance"] == 60.0
    assert account["algo_trading_profits"] == 7.0
    assert account["deposits"][0]["id"] == "DEP-1"
    assert tracker.algo_balances.get("CUST-1", {}).get("available", 0) == 0

    result = credit_settled_investment(account, 50.0, credit)
    assert result["success"] is True
    assert result["source_balance"] == 90.0
    assert recorded[0]["metadata"]["source_balance_after"] == 90.0
    assert tracker.algo_balances["CUST-1"]["available"] == 50.0
    assert investment_books(account)["position"] == 90.0
    assert account["algo_trading_profits"] == 57.0


def test_portfolio_transfer_cannot_duplicate_a_settled_withdrawal():
    account = _flagged_row()
    service, _recorded = _balance_service({"CUST-1": account})
    moved = []
    ready = threading.Barrier(2)

    def credit(applied, _remaining):
        moved.append(applied)
        return {"success": True}

    def settle():
        ready.wait(timeout=5)
        credit_settled_investment(account, 140.0, credit)

    def transfer():
        ready.wait(timeout=5)
        result = service.transfer_to_algo_trading("CUST-1", 140.0, "investment_account")
        if result.get("success"):
            moved.append(result["amount"])

    threads = [threading.Thread(target=settle), threading.Thread(target=transfer)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()

    assert sum(moved) == 140.0
    assert investment_books(account)["position"] == 0.0
    assert account["deposits"][0]["id"] == "DEP-1"
    assert account["balance_is_unallocated_cash"] is True


def test_overlapping_wallet_deposits_credit_algo_once():
    wallet = {"balance": 100.0, "transactions": []}
    wallets = {"CUST-1": wallet}
    tracker = PortfolioTrackerService(
        health_wallets=wallets,
        record_transaction_func=lambda **_kwargs: {"id": "TX", "nft_token_id": "NFT"},
    )
    service, _recorded = _balance_service({})
    service.health_wallets = wallets
    results = []
    ready = threading.Barrier(2)

    def deposit():
        ready.wait(timeout=5)
        results.append(tracker.deposit_to_algo("CUST-1", 80.0, "health_wallet"))

    def transfer():
        ready.wait(timeout=5)
        results.append(service.transfer_to_algo_trading("CUST-1", 80.0, "health_wallet"))

    threads = [threading.Thread(target=deposit), threading.Thread(target=transfer)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()

    assert sum(1 for row in results if row.get("success")) == 1
    assert wallet["balance"] == 20.0
    algo = float(tracker.algo_balances.get("CUST-1", {}).get("available", 0) or 0)
    algo += float(service.algo_trading_balances.get("CUST-1", {}).get("available", 0) or 0)
    assert algo == 80.0


def test_wallet_is_reserved_before_the_seal_and_a_bill_cannot_take_it():
    from services.savings_pipeline_service import debit_account_balance

    wallet = {"balance": 100.0, "transactions": []}
    service, _recorded = _balance_service({})
    service.health_wallets = {"CUST-1": wallet}
    in_seal = threading.Event()
    release = threading.Event()

    def _record(**_kwargs):
        in_seal.set()
        assert release.wait(timeout=5)
        return {"id": "TX-1", "nft_token_id": "NFT-1"}

    service.record_transaction = _record
    result = {}

    def _transfer():
        result["row"] = service.transfer_to_algo_trading("CUST-1", 80.0, "health_wallet")

    transfer = threading.Thread(target=_transfer)
    transfer.start()
    assert in_seal.wait(timeout=5)
    assert wallet["balance"] == 20.0

    bill = {}

    def _pay_bill():
        bill["left"] = debit_account_balance(wallet, 80.0)

    payer = threading.Thread(target=_pay_bill)
    payer.start()
    payer.join(timeout=0.2)
    assert payer.is_alive()
    release.set()
    transfer.join(timeout=5)
    payer.join(timeout=5)
    assert not transfer.is_alive()
    assert not payer.is_alive()
    assert result["row"]["success"] is True
    assert bill["left"] is None
    assert wallet["balance"] == 20.0
    assert service.algo_trading_balances["CUST-1"]["available"] == 80.0


def test_wallet_deposit_cannot_restore_cash_reserved_for_algo():
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-WAL-RACE"
    portal.HEALTH_WALLETS[customer_id] = {"balance": 100.0, "transactions": []}
    service = portal.unified_balance_service
    original = service.record_transaction
    seen = {}

    def _record(**kwargs):
        def _deposit():
            seen["deposit"] = _post_json("/api/health-wallet/deposit", {
                "customer_id": customer_id,
                "amount": 40.0,
            })

        worker = threading.Thread(target=_deposit)
        worker.start()
        worker.join(0.4)
        seen["blocked"] = worker.is_alive()
        seen["during"] = portal.HEALTH_WALLETS[customer_id]["balance"]
        seen["worker"] = worker
        return original(**kwargs)

    service.record_transaction = _record
    try:
        status, body = _post_json("/api/balance/transfer-to-algo", {
            "customer_id": customer_id,
            "amount": 100.0,
            "source": "health_wallet",
        })
        worker = seen.get("worker")
        if worker is not None:
            worker.join(3)
        assert status == 200, body
        assert seen.get("blocked") is True
        assert seen["during"] == 0.0
        assert seen["deposit"][0] == 200, seen["deposit"]
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 40.0
        algo = service.algo_trading_balances.get(customer_id, {})
        assert float(algo.get("available", 0) or 0) == 100.0
    finally:
        service.record_transaction = original
        worker = seen.get("worker")
        if worker is not None:
            worker.join(3)
        portal.HEALTH_WALLETS.pop(customer_id, None)
        service.algo_trading_balances.pop(customer_id, None)


def test_failed_wallet_seal_returns_the_reservation():
    wallet = {"balance": 100.0, "transactions": []}
    service, _recorded = _balance_service({})
    service.health_wallets = {"CUST-1": wallet}

    def _record(**_kwargs):
        wallet["balance"] += 15.0
        raise RuntimeError("seal failed")

    service.record_transaction = _record
    try:
        service.transfer_to_algo_trading("CUST-1", 40.0, "health_wallet")
        raised = False
    except RuntimeError:
        raised = True
    assert raised is True
    assert wallet["balance"] == 115.0
    assert wallet["transactions"] == []
    assert float(service.algo_trading_balances.get("CUST-1", {}).get("available", 0) or 0) == 0.0


def _keep_injected_portal_state():
    import os
    import web_portal.server as portal

    port = int(os.environ.get("TEST_PORT", "0") or 0)
    if port:
        portal._TEST_PORTS_INITIALIZED.add(port)


def test_failed_bill_pay_returns_the_wallet_debit():
    import json
    import os
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-HOLD-1"
    bill_id = "BILL-HOLD-1"
    portal.HEALTH_WALLETS[customer_id] = {"balance": 100.0, "transactions": []}
    portal.BILLING[bill_id] = {
        "bill_id": bill_id,
        "customer_id": customer_id,
        "amount": 40.0,
        "amount_due": 40.0,
        "amount_paid": 0.0,
        "status": "outstanding",
    }
    original = portal.record_transaction
    called = {"n": 0}

    def _boom_counted(**_kwargs):
        called["n"] += 1
        raise RuntimeError("seal failed")

    portal.record_transaction = _boom_counted
    try:
        payload = json.dumps({
            "bill_id": bill_id,
            "amount": 40.0,
            "payment_method": "health_wallet",
        }).encode()
        request = Request(
            os.environ["TEST_BASE_URL"] + "/api/billing/pay",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        try:
            urlopen(request)
            status, detail = 200, ""
        except HTTPError as exc:
            status, detail = exc.code, exc.read().decode()
        assert status == 400, detail
        assert called["n"] == 1
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 100.0
        assert portal.HEALTH_WALLETS[customer_id]["transactions"] == []
        assert portal.BILLING[bill_id]["status"] == "outstanding"
        assert portal.BILLING[bill_id]["amount_paid"] == 0.0
    finally:
        portal.record_transaction = original
        portal.HEALTH_WALLETS.pop(customer_id, None)
        portal.BILLING.pop(bill_id, None)


def test_failed_purchase_returns_the_wallet_debit():
    import json
    import os
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-HOLD-2"
    portal.HEALTH_WALLETS[customer_id] = {"balance": 500.0, "transactions": []}
    original = portal.record_transaction
    called = {"n": 0}

    def _boom_counted(**_kwargs):
        called["n"] += 1
        raise RuntimeError("seal failed")

    portal.record_transaction = _boom_counted
    try:
        payload = json.dumps({
            "customer_id": customer_id,
            "product_id": "med-hold-1",
            "product_name": "Visit",
            "amount": 40.0,
            "payment_method": "health_wallet",
        }).encode()
        request = Request(
            os.environ["TEST_BASE_URL"] + "/api/health-wallet/purchase",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        try:
            urlopen(request)
            status, detail = 200, ""
        except HTTPError as exc:
            status, detail = exc.code, exc.read().decode()
        assert status == 500, detail
        assert called["n"] == 1
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 500.0
    finally:
        portal.record_transaction = original
        portal.HEALTH_WALLETS.pop(customer_id, None)


def test_failed_bulk_pay_returns_the_wallet_debit_and_the_bill():
    import json
    import os
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-HOLD-3"
    bill_id = "BILL-HOLD-3"
    portal.HEALTH_WALLETS[customer_id] = {"balance": 100.0, "transactions": []}
    portal.BILLING[bill_id] = {
        "bill_id": bill_id,
        "customer_id": customer_id,
        "amount": 40.0,
        "amount_paid": 0.0,
        "status": "outstanding",
    }
    original = portal.record_transaction
    called = {"n": 0}

    def _boom_counted(**_kwargs):
        called["n"] += 1
        raise RuntimeError("seal failed")

    portal.record_transaction = _boom_counted
    try:
        payload = json.dumps({"customer_id": customer_id}).encode()
        request = Request(
            os.environ["TEST_BASE_URL"] + "/api/billing/pay-all-from-wallet",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        try:
            urlopen(request)
            status, detail = 200, ""
        except HTTPError as exc:
            status, detail = exc.code, exc.read().decode()
        assert status == 400, detail
        assert called["n"] == 1
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 100.0
        assert portal.HEALTH_WALLETS[customer_id]["transactions"] == []
        assert portal.BILLING[bill_id]["status"] == "outstanding"
        assert portal.BILLING[bill_id]["amount_paid"] == 0.0
    finally:
        portal.record_transaction = original
        portal.HEALTH_WALLETS.pop(customer_id, None)
        portal.BILLING.pop(bill_id, None)


def _post_json(path, payload, headers=None):
    import json
    import os
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen

    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    request = Request(
        os.environ["TEST_BASE_URL"] + path,
        data=json.dumps(payload).encode(),
        headers=hdrs,
    )
    try:
        with urlopen(request) as response:
            return response.status, json.loads(response.read().decode())
    except HTTPError as exc:
        raw = exc.read().decode()
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {"error": raw}
        return exc.code, body


def test_invest_reserves_wallet_cash_before_the_trade_is_booked():
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-INV-1"
    portal.HEALTH_WALLETS[customer_id] = {"balance": 100.0, "transactions": []}
    portal.INVESTMENT_ACCOUNTS[customer_id] = {"balance": 60.0, "balance_is_unallocated_cash": True}
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-1", 0.0)
    seen = {}
    original = portal.portfolio_service.invest

    def _spy(account_id, symbol, amount, **kwargs):
        seen["wallet"] = portal.HEALTH_WALLETS[customer_id]["balance"]
        seen["investment"] = portal.INVESTMENT_ACCOUNTS[customer_id]["balance"]
        return original(account_id, symbol, amount, **kwargs)

    portal.portfolio_service.invest = _spy
    try:
        status, body = _post_json("/api/savings/invest", {
            "account_id": account.account_id,
            "symbol": "USDC",
            "amount": 100.0,
        })
        assert status == 200, body
        assert body.get("success") is True
        assert seen["wallet"] == 60.0
        assert seen["investment"] == 0.0
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 60.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 0.0
        assert account.assets and account.assets[-1].symbol == "USDC"
    finally:
        portal.portfolio_service.invest = original
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.HEALTH_WALLETS.pop(customer_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)


def test_invest_refuses_a_short_wallet_and_does_not_book_the_trade():
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-INV-2"
    portal.HEALTH_WALLETS[customer_id] = {"balance": 40.0, "transactions": []}
    portal.INVESTMENT_ACCOUNTS[customer_id] = {"balance": 0.0, "balance_is_unallocated_cash": True}
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-2", 0.0)
    try:
        status, body = _post_json("/api/savings/invest", {
            "account_id": account.account_id,
            "symbol": "USDC",
            "amount": 100.0,
        })
        assert status == 400, body
        assert body.get("success") is False
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 40.0
        assert account.assets == []
        assert account.balance == 0.0
    finally:
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.HEALTH_WALLETS.pop(customer_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)


def test_invest_returns_reserved_cash_when_the_trade_is_not_booked():
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-INV-3"
    portal.HEALTH_WALLETS[customer_id] = {"balance": 100.0, "transactions": []}
    portal.INVESTMENT_ACCOUNTS[customer_id] = {"balance": 25.0, "balance_is_unallocated_cash": True}
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-3", 0.0)
    original = portal.portfolio_service.invest

    def _reject(account_id, symbol, amount, **_kwargs):
        return {"success": False, "error": "rejected"}

    portal.portfolio_service.invest = _reject
    try:
        status, body = _post_json("/api/savings/invest", {
            "account_id": account.account_id,
            "symbol": "USDC",
            "amount": 80.0,
        })
        assert status == 400, body
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 100.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 25.0
        assert account.balance == 0.0
        assert account.assets == []
    finally:
        portal.portfolio_service.invest = original
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.HEALTH_WALLETS.pop(customer_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)


def test_store_funded_invest_leaves_portfolio_cash_unchanged():
    """Wallet cash is not the portfolio figure. That $25 stays put."""
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-INV-6"
    portal.HEALTH_WALLETS[customer_id] = {"balance": 100.0, "transactions": []}
    portal.INVESTMENT_ACCOUNTS[customer_id] = {"balance": 0.0, "balance_is_unallocated_cash": True}
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-6", 0.0)
    account.balance = 25.0
    try:
        status, body = _post_json("/api/savings/invest", {
            "account_id": account.account_id,
            "symbol": "USDC",
            "amount": 80.0,
        })
        assert status == 200, body
        assert account.balance == 25.0
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 20.0
        assert len(account.assets) == 1
    finally:
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.HEALTH_WALLETS.pop(customer_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)


def test_store_funded_invest_spends_the_mirrored_portfolio_cash():
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-INV-8"
    portal.INVESTMENT_ACCOUNTS[customer_id] = {"balance": 100.0}
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-8", 0.0)
    account.balance = 100.0
    try:
        status, body = _post_json("/api/savings/invest", {
            "account_id": account.account_id,
            "symbol": "USDC",
            "amount": 80.0,
        })
        assert status == 200, body
        assert account.balance == 20.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 20.0
        assert len(account.assets) == 1
        withdraw_status, withdraw_body = _post_json("/api/savings/withdraw", {
            "account_id": account.account_id,
            "amount": 100.0,
        })
        assert withdraw_status == 400, withdraw_body
        assert account.balance == 20.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 20.0
        transfer_status, transfer_body = _post_json("/api/balance/transfer-to-algo", {
            "customer_id": customer_id,
            "amount": 100.0,
            "source": "investment_account",
        })
        assert transfer_status == 400, transfer_body
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 20.0
        assert account.balance == 20.0
        remainder_status, remainder_body = _post_json("/api/savings/withdraw", {
            "account_id": account.account_id,
            "amount": 20.0,
        })
        assert remainder_status == 200, remainder_body
        assert account.balance == 0.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 0.0
    finally:
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)


def test_store_funded_invest_peels_the_mirror_on_every_savings_account():
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-INV-11"
    portal.INVESTMENT_ACCOUNTS[customer_id] = {
        "balance": 100.0,
        "balance_is_unallocated_cash": True,
    }
    first = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-11A", 0.0)
    second = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-11B", 0.0)
    first.balance = 50.0
    second.balance = 50.0
    try:
        status, body = _post_json("/api/savings/invest", {
            "account_id": first.account_id,
            "symbol": "USDC",
            "amount": 100.0,
        })
        assert status == 200, body
        assert first.balance == 0.0
        assert second.balance == 0.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 0.0
        assert len(first.assets) == 1
        assert second.assets == []
        withdraw_status, withdraw_body = _post_json("/api/savings/withdraw", {
            "account_id": second.account_id,
            "amount": 50.0,
        })
        assert withdraw_status == 400, withdraw_body
        assert second.balance == 0.0
    finally:
        portal.portfolio_service.accounts.pop(first.account_id, None)
        portal.portfolio_service.accounts.pop(second.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)


def test_internal_transfer_cannot_spend_cash_an_invest_already_reserved():
    import threading
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-INV-12"
    portal.INVESTMENT_ACCOUNTS[customer_id] = {
        "balance": 100.0,
        "balance_is_unallocated_cash": True,
    }
    portal.HEALTH_WALLETS[customer_id] = {"balance": 0.0, "transactions": []}
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-12", 0.0)
    account.balance = 100.0
    original = portal.portfolio_service.invest
    seen = {}

    def _invest(account_id, symbol, amount, **kwargs):
        def _transfer():
            seen["transfer"] = _post_json("/api/unified-payment/deposit", {
                "customer_id": customer_id,
                "amount": 100.0,
                "destination": "health_wallet",
                "payment_method": "internal_transfer",
                "source_account": "investment",
            })

        worker = threading.Thread(target=_transfer)
        worker.start()
        worker.join(0.4)
        seen["blocked"] = worker.is_alive()
        seen["row_during"] = portal.INVESTMENT_ACCOUNTS[customer_id]["balance"]
        seen["worker"] = worker
        return original(account_id, symbol, amount, **kwargs)

    portal.portfolio_service.invest = _invest
    try:
        status, body = _post_json("/api/savings/invest", {
            "account_id": account.account_id,
            "symbol": "USDC",
            "amount": 100.0,
        })
        worker = seen.get("worker")
        if worker is not None:
            worker.join(3)
        assert status == 200, body
        assert seen.get("blocked") is True
        assert seen["row_during"] == 0.0
        assert seen["transfer"][0] == 400, seen["transfer"]
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 0.0
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 0.0
        assert len(account.assets) == 1
        assert account.balance == 0.0
    finally:
        portal.portfolio_service.invest = original
        worker = seen.get("worker")
        if worker is not None:
            worker.join(3)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
        portal.HEALTH_WALLETS.pop(customer_id, None)


def test_internal_transfer_refuses_when_savings_accounts_cannot_be_listed():
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-INV-14"
    portal.INVESTMENT_ACCOUNTS[customer_id] = {
        "balance": 100.0,
        "balance_is_unallocated_cash": True,
    }
    portal.HEALTH_WALLETS[customer_id] = {"balance": 0.0, "transactions": []}
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-14", 0.0)
    account.balance = 100.0
    original = portal.portfolio_service.get_customer_accounts

    def _boom(_customer_id):
        raise RuntimeError("account list failed")

    portal.portfolio_service.get_customer_accounts = _boom
    try:
        status, body = _post_json("/api/unified-payment/deposit", {
            "customer_id": customer_id,
            "amount": 100.0,
            "destination": "health_wallet",
            "payment_method": "internal_transfer",
            "source_account": "investment",
        })
        assert status == 503, body
        assert body.get("error") == "Savings accounts unavailable"
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 100.0
        assert account.balance == 100.0
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 0.0
        withdrawn, withdraw_body = _post_json("/api/savings/withdraw", {
            "account_id": account.account_id,
            "amount": 100.0,
        })
        assert withdrawn == 200, withdraw_body
        assert account.balance == 0.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 0.0
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 0.0
    finally:
        portal.portfolio_service.get_customer_accounts = original
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
        portal.HEALTH_WALLETS.pop(customer_id, None)


def test_algo_withdrawal_credits_the_live_investment_balance():
    import threading
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-INV-15"
    portal.INVESTMENT_ACCOUNTS[customer_id] = {
        "balance": 100.0,
        "balance_is_unallocated_cash": True,
    }
    portal.unified_balance_service.algo_trading_balances[customer_id] = {
        "available": 40.0,
        "in_positions": 0.0,
        "total_pnl": 0.0,
        "transfers": [],
    }
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-15", 0.0)
    account.balance = 100.0
    original = portal.portfolio_service.invest
    seen = {}

    def _invest(account_id, symbol, amount, **kwargs):
        def _withdraw():
            seen["withdraw"] = _post_json("/api/balance/withdraw-from-algo", {
                "customer_id": customer_id,
                "amount": 40.0,
                "destination": "investment_account",
            })

        worker = threading.Thread(target=_withdraw)
        worker.start()
        worker.join(0.4)
        seen["blocked"] = worker.is_alive()
        seen["row_during"] = portal.INVESTMENT_ACCOUNTS[customer_id]["balance"]
        seen["worker"] = worker
        return original(account_id, symbol, amount, **kwargs)

    portal.portfolio_service.invest = _invest
    try:
        status, body = _post_json("/api/savings/invest", {
            "account_id": account.account_id,
            "symbol": "USDC",
            "amount": 100.0,
        })
        worker = seen.get("worker")
        if worker is not None:
            worker.join(3)
        assert status == 200, body
        assert seen.get("blocked") is True
        assert seen["row_during"] == 0.0
        assert seen["withdraw"][0] == 200, seen["withdraw"]
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 40.0
        assert account.balance == 40.0
        assert len(account.assets) == 1
        algo = portal.unified_balance_service.algo_trading_balances[customer_id]
        assert float(algo.get("available", 0) or 0) == 0.0
    finally:
        portal.portfolio_service.invest = original
        worker = seen.get("worker")
        if worker is not None:
            worker.join(3)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
        portal.unified_balance_service.algo_trading_balances.pop(customer_id, None)


def test_invest_peels_the_algo_mirror_before_the_buying_accounts_other_cash():
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-INV-16"
    portal.INVESTMENT_ACCOUNTS[customer_id] = {
        "balance": 0.0,
        "balance_is_unallocated_cash": True,
    }
    portal.unified_balance_service.algo_trading_balances[customer_id] = {
        "available": 40.0,
        "in_positions": 0.0,
        "total_pnl": 0.0,
        "transfers": [],
    }
    earlier = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-16A", 0.0)
    later = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-16B", 0.0)
    if str(later.account_id) < str(earlier.account_id):
        earlier, later = later, earlier
    earlier.balance = 0.0
    later.balance = 50.0
    try:
        status, body = _post_json("/api/balance/withdraw-from-algo", {
            "customer_id": customer_id,
            "amount": 40.0,
            "destination": "investment_account",
        })
        assert status == 200, body
        assert earlier.balance == 40.0
        assert later.balance == 50.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 40.0
        invested, invest_body = _post_json("/api/savings/invest", {
            "account_id": later.account_id,
            "symbol": "USDC",
            "amount": 40.0,
        })
        assert invested == 200, invest_body
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 0.0
        assert earlier.balance == 0.0
        assert later.balance == 50.0
        assert len(later.assets) == 1
        refused, refused_body = _post_json("/api/savings/withdraw", {
            "account_id": earlier.account_id,
            "amount": 40.0,
        })
        assert refused == 400, refused_body
        kept, kept_body = _post_json("/api/savings/withdraw", {
            "account_id": later.account_id,
            "amount": 50.0,
        })
        assert kept == 200, kept_body
        assert later.balance == 0.0
    finally:
        portal.portfolio_service.accounts.pop(earlier.account_id, None)
        portal.portfolio_service.accounts.pop(later.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
        portal.unified_balance_service.algo_trading_balances.pop(customer_id, None)


def test_invest_from_the_algo_mirror_does_not_spend_a_sibling_surplus():
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-INV-17"
    portal.INVESTMENT_ACCOUNTS[customer_id] = {
        "balance": 0.0,
        "balance_is_unallocated_cash": True,
    }
    portal.unified_balance_service.algo_trading_balances[customer_id] = {
        "available": 40.0,
        "in_positions": 0.0,
        "total_pnl": 0.0,
        "transfers": [],
    }
    earlier = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-17A", 0.0)
    later = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-17B", 0.0)
    if str(later.account_id) < str(earlier.account_id):
        earlier, later = later, earlier
    earlier.balance = 0.0
    later.balance = 50.0
    try:
        status, body = _post_json("/api/balance/withdraw-from-algo", {
            "customer_id": customer_id,
            "amount": 40.0,
            "destination": "investment_account",
        })
        assert status == 200, body
        assert earlier.balance == 40.0
        assert later.balance == 50.0
        invested, invest_body = _post_json("/api/savings/invest", {
            "account_id": earlier.account_id,
            "symbol": "USDC",
            "amount": 40.0,
        })
        assert invested == 200, invest_body
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 0.0
        assert earlier.balance == 0.0
        assert later.balance == 50.0
        assert len(earlier.assets) == 1
        refused, refused_body = _post_json("/api/savings/withdraw", {
            "account_id": earlier.account_id,
            "amount": 40.0,
        })
        assert refused == 400, refused_body
        kept, kept_body = _post_json("/api/savings/withdraw", {
            "account_id": later.account_id,
            "amount": 50.0,
        })
        assert kept == 200, kept_body
        assert later.balance == 0.0
    finally:
        portal.portfolio_service.accounts.pop(earlier.account_id, None)
        portal.portfolio_service.accounts.pop(later.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
        portal.unified_balance_service.algo_trading_balances.pop(customer_id, None)


def test_internal_transfer_peels_mirrored_portfolio_cash():
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-INV-13"
    portal.INVESTMENT_ACCOUNTS[customer_id] = {
        "balance": 100.0,
        "balance_is_unallocated_cash": True,
    }
    portal.HEALTH_WALLETS[customer_id] = {"balance": 0.0, "transactions": []}
    first = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-13A", 0.0)
    second = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-13B", 0.0)
    first.balance = 60.0
    second.balance = 65.0
    try:
        status, body = _post_json("/api/unified-payment/deposit", {
            "customer_id": customer_id,
            "amount": 100.0,
            "destination": "health_wallet",
            "payment_method": "internal_transfer",
            "source_account": "investment",
        })
        assert status == 200, body
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 0.0
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 100.0
        assert round(first.balance + second.balance, 2) == 25.0
        keeper = first if first.balance > 0 else second
        emptied = second if keeper is first else first
        assert emptied.balance == 0.0
        refused, refused_body = _post_json("/api/savings/withdraw", {
            "account_id": emptied.account_id,
            "amount": 60.0,
        })
        assert refused == 400, refused_body
        leftover, leftover_body = _post_json("/api/savings/withdraw", {
            "account_id": keeper.account_id,
            "amount": 25.0,
        })
        assert leftover == 200, leftover_body
        assert keeper.balance == 0.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 0.0
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 100.0
        again, again_body = _post_json("/api/savings/withdraw", {
            "account_id": keeper.account_id,
            "amount": 25.0,
        })
        assert again == 400, again_body
    finally:
        portal.portfolio_service.accounts.pop(first.account_id, None)
        portal.portfolio_service.accounts.pop(second.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
        portal.HEALTH_WALLETS.pop(customer_id, None)


def test_unflagged_invest_blocks_an_algo_transfer_of_the_reserved_cash():
    import threading
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-INV-11"
    portal.INVESTMENT_ACCOUNTS[customer_id] = {"balance": 100.0}
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-11", 0.0)
    account.balance = 100.0
    original = portal.portfolio_service.invest
    seen = {}

    def _spy(account_id, symbol, amount, spend_cash=True, **priced):
        def _transfer():
            seen["transfer"] = _post_json("/api/balance/transfer-to-algo", {
                "customer_id": customer_id,
                "amount": 100.0,
                "source": "investment_account",
            })

        worker = threading.Thread(target=_transfer)
        worker.start()
        worker.join(0.4)
        seen["blocked"] = worker.is_alive()
        seen["row_during"] = portal.INVESTMENT_ACCOUNTS[customer_id]["balance"]
        seen["worker"] = worker
        return original(account_id, symbol, amount, spend_cash=spend_cash, **priced)

    portal.portfolio_service.invest = _spy
    try:
        status, body = _post_json("/api/savings/invest", {
            "account_id": account.account_id,
            "symbol": "USDC",
            "amount": 100.0,
        })
        worker = seen.get("worker")
        if worker is not None:
            worker.join(3)
        assert status == 200, body
        assert seen.get("blocked") is True
        assert seen["row_during"] == 0.0
        assert account.balance == 0.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 0.0
        assert len(account.assets) == 1
        assert seen["transfer"][0] == 400, seen["transfer"]
        algo = portal.unified_balance_service.algo_trading_balances.get(customer_id, {})
        assert float(algo.get("available", 0) or 0) == 0.0
    finally:
        portal.portfolio_service.invest = original
        worker = seen.get("worker")
        if worker is not None:
            worker.join(3)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
        portal.unified_balance_service.algo_trading_balances.pop(customer_id, None)


def test_withdraw_removes_the_same_cash_from_the_investment_row():
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-INV-9"
    portal.INVESTMENT_ACCOUNTS[customer_id] = {
        "balance": 100.0,
        "index_balance": 60.0,
        "bonds_balance": 0.0,
        "crypto_balance": 0.0,
    }
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-9", 0.0)
    account.balance = 50.0
    try:
        status, body = _post_json("/api/savings/withdraw", {
            "account_id": account.account_id,
            "amount": 50.0,
        })
        assert status == 200, body
        assert account.balance == 0.0
        row = portal.INVESTMENT_ACCOUNTS[customer_id]
        assert row["balance"] == 60.0
        assert row["index_balance"] == 60.0
    finally:
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)


def test_failed_deposit_seal_returns_both_cash_books():
    from datetime import datetime, timedelta
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-DEP-1"
    token = "phins_dep_seal_token"
    portal.SESSIONS[token] = {
        "username": "dep_customer",
        "role": "customer",
        "customer_id": customer_id,
        "expires": (datetime.now() + timedelta(hours=2)).isoformat(),
    }
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-DEP-1", 0.0)
    account.balance = 10.0
    portal.INVESTMENT_ACCOUNTS[customer_id] = {"balance": 10.0, "deposits": []}
    original = portal.record_transaction

    def _boom(**_kwargs):
        raise RuntimeError("seal failed")

    portal.record_transaction = _boom
    try:
        status, body = _post_json(
            "/api/savings/deposit",
            {"account_id": account.account_id, "amount": 40.0, "customer_id": customer_id},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert status == 400, body
        assert account.balance == 10.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 10.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id].get("deposits") == []
    finally:
        portal.record_transaction = original
        portal.SESSIONS.pop(token, None)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)


def test_failed_deposit_seal_restores_cash_when_a_debit_would_refuse():
    from datetime import datetime, timedelta
    import services.savings_pipeline_service as pipeline
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-DEP-3"
    token = "phins_dep_norev_token"
    portal.SESSIONS[token] = {
        "username": "dep_norev_customer",
        "role": "customer",
        "customer_id": customer_id,
        "expires": (datetime.now() + timedelta(hours=2)).isoformat(),
    }
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-DEP-3", 0.0)
    account.balance = 10.0
    portal.INVESTMENT_ACCOUNTS[customer_id] = {"balance": 10.0, "deposits": []}
    original_tx = portal.record_transaction
    original_debit = pipeline.debit_account_balance

    def _boom(**_kwargs):
        raise RuntimeError("seal failed")

    def _refuse(_account, _amount):
        return None

    portal.record_transaction = _boom
    pipeline.debit_account_balance = _refuse
    try:
        status, body = _post_json(
            "/api/savings/deposit",
            {"account_id": account.account_id, "amount": 40.0, "customer_id": customer_id},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert status == 400, body
        assert account.balance == 10.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 10.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id].get("deposits") == []
    finally:
        portal.record_transaction = original_tx
        pipeline.debit_account_balance = original_debit
        portal.SESSIONS.pop(token, None)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)


def test_failed_deposit_seal_blocks_an_algo_transfer_of_the_credit():
    from datetime import datetime, timedelta
    import threading
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-DEP-4"
    token = "phins_dep_xfer_token"
    portal.SESSIONS[token] = {
        "username": "dep_xfer_customer",
        "role": "customer",
        "customer_id": customer_id,
        "expires": (datetime.now() + timedelta(hours=2)).isoformat(),
    }
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-DEP-4", 0.0)
    portal.INVESTMENT_ACCOUNTS[customer_id] = {
        "balance": 0.0,
        "deposits": [],
        "balance_is_unallocated_cash": True,
    }
    original = portal.record_transaction
    seen = {}

    def _boom(**_kwargs):
        def _transfer():
            seen["transfer"] = portal.unified_balance_service.transfer_to_algo_trading(
                customer_id, 40.0, "investment_account"
            )

        worker = threading.Thread(target=_transfer)
        worker.start()
        worker.join(0.3)
        seen["blocked"] = worker.is_alive()
        seen["worker"] = worker
        raise RuntimeError("seal failed")

    portal.record_transaction = _boom
    try:
        status, body = _post_json(
            "/api/savings/deposit",
            {"account_id": account.account_id, "amount": 40.0, "customer_id": customer_id},
            headers={"Authorization": f"Bearer {token}"},
        )
        worker = seen.get("worker")
        if worker is not None:
            worker.join(2)
        assert status == 400, body
        assert seen.get("blocked") is True
        assert account.balance == 0.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 0.0
        assert seen["transfer"]["success"] is False
        algo = portal.unified_balance_service.algo_trading_balances.get(customer_id, {})
        assert float(algo.get("available", 0) or 0) == 0.0
    finally:
        portal.record_transaction = original
        worker = seen.get("worker")
        if worker is not None:
            worker.join(2)
        portal.SESSIONS.pop(token, None)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
        portal.unified_balance_service.algo_trading_balances.pop(customer_id, None)


def test_withdraw_blocks_an_algo_transfer_of_the_same_cash():
    import threading
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-INV-10"
    portal.INVESTMENT_ACCOUNTS[customer_id] = {
        "balance": 100.0,
        "balance_is_unallocated_cash": True,
    }
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-10", 0.0)
    account.balance = 100.0
    original = portal.portfolio_service.withdraw
    seen = {}

    def _spy(account_id, amount, reason="withdrawal"):
        result = original(account_id, amount, reason)

        def _transfer():
            seen["transfer"] = portal.unified_balance_service.transfer_to_algo_trading(
                customer_id, 100.0, "investment_account"
            )

        worker = threading.Thread(target=_transfer)
        worker.start()
        worker.join(0.3)
        seen["blocked"] = worker.is_alive()
        seen["worker"] = worker
        return result

    portal.portfolio_service.withdraw = _spy
    try:
        status, body = _post_json("/api/savings/withdraw", {
            "account_id": account.account_id,
            "amount": 100.0,
        })
        worker = seen.get("worker")
        if worker is not None:
            worker.join(2)
        assert status == 200, body
        assert seen.get("blocked") is True
        assert account.balance == 0.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 0.0
        assert seen["transfer"]["success"] is False
        algo = portal.unified_balance_service.algo_trading_balances.get(customer_id, {})
        assert float(algo.get("available", 0) or 0) == 0.0
    finally:
        portal.portfolio_service.withdraw = original
        worker = seen.get("worker")
        if worker is not None:
            worker.join(2)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
        portal.unified_balance_service.algo_trading_balances.pop(customer_id, None)


def test_transfer_publish_does_not_restore_cash_a_withdraw_already_took():
    import threading
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-XFER-2"
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-XFER-2", 0.0)
    account.balance = 100.0
    portal.INVESTMENT_ACCOUNTS[customer_id] = {
        "balance": 100.0,
        "balance_is_unallocated_cash": True,
    }
    original = portal.portfolio_service.get_customer_accounts
    state = {"calls": 0, "fired": False}

    def _accounts(customer):
        accounts = original(customer)
        if customer != customer_id:
            return accounts
        state["calls"] += 1
        # The pre-transfer sync, the transfer itself, and the handler
        # publish each read the accounts. The transfer has already written
        # the debited cash onto the portfolio. A withdraw started on that
        # later read waits for the savings lock, then takes what remains.
        if state["calls"] == 3 and not state["fired"]:
            state["fired"] = True
            state["before"] = (
                account.balance,
                portal.INVESTMENT_ACCOUNTS[customer_id]["balance"],
            )

            def _withdraw():
                state["withdraw"] = _post_json("/api/savings/withdraw", {
                    "account_id": account.account_id,
                    "amount": 60.0,
                })

            worker = threading.Thread(target=_withdraw)
            worker.start()
            worker.join(0.4)
            state["blocked"] = worker.is_alive()
            state["worker"] = worker
        return accounts

    portal.portfolio_service.get_customer_accounts = _accounts
    try:
        status, body = _post_json("/api/balance/transfer-to-algo", {
            "customer_id": customer_id,
            "amount": 40.0,
            "source": "investment_account",
        })
        worker = state.get("worker")
        if worker is not None:
            worker.join(3)
        assert status == 200, body
        assert state["fired"] is True
        assert state.get("blocked") is True
        assert state["withdraw"][0] == 200, state["withdraw"]
        assert state["before"] == (60.0, 60.0)
        assert account.balance == 0.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 0.0
        algo = portal.unified_balance_service.algo_trading_balances.get(customer_id, {})
        assert float(algo.get("available", 0) or 0) == 40.0
    finally:
        portal.portfolio_service.get_customer_accounts = original
        worker = state.get("worker")
        if worker is not None:
            worker.join(3)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
        portal.unified_balance_service.algo_trading_balances.pop(customer_id, None)


def test_transfer_publish_does_not_restore_the_tracker_book_after_a_withdraw():
    import services.savings_pipeline_service as pipeline
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-XFER-4"
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-XFER-4", 0.0)
    account.balance = 100.0
    portal.INVESTMENT_ACCOUNTS[customer_id] = {
        "balance": 100.0,
        "balance_is_unallocated_cash": True,
    }
    assert portal.portfolio_tracker_service.investment_accounts is portal.INVESTMENT_ACCOUNTS
    original_named = pipeline.named_row_lock
    state = {"releases": 0, "fired": False, "inflight": False}
    savings_name = f"savings:{account.account_id}"

    class _LockProxy:
        def __init__(self, lock):
            self._lock = lock

        def acquire(self, *args, **kwargs):
            return self._lock.acquire(*args, **kwargs)

        def release(self):
            self._lock.release()
            _after_release()

        def __enter__(self):
            self.acquire()
            return self

        def __exit__(self, exc_type, exc, tb):
            self.release()
            return False

    def _named_row_lock(name):
        lock = original_named(name)
        if str(name) != savings_name:
            return lock
        return _LockProxy(lock)

    def _after_release():
        if state["inflight"] or state["fired"]:
            return
        state["releases"] += 1
        # The transfer releases its own savings hold, the handler publish
        # releases the next one, and the outer hold taken before the debit
        # is the last. The withdraw runs only once that outer hold is gone.
        if state["releases"] != 3:
            return
        state["fired"] = True
        state["inflight"] = True
        try:
            status, body = _post_json("/api/savings/withdraw", {
                "account_id": account.account_id,
                "amount": 60.0,
            })
            state["withdraw"] = (status, body)
        finally:
            state["inflight"] = False

    pipeline.named_row_lock = _named_row_lock
    try:
        status, body = _post_json("/api/balance/transfer-to-algo", {
            "customer_id": customer_id,
            "amount": 40.0,
            "source": "investment_account",
        })
        assert status == 200, body
        assert state["fired"] is True
        assert state["withdraw"][0] == 200, state["withdraw"]
        assert account.balance == 0.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 0.0
        assert portal.portfolio_tracker_service.investment_accounts[customer_id]["balance"] == 0.0
        algo = portal.unified_balance_service.algo_trading_balances.get(customer_id, {})
        assert float(algo.get("available", 0) or 0) == 40.0
    finally:
        pipeline.named_row_lock = original_named
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
        portal.unified_balance_service.algo_trading_balances.pop(customer_id, None)


def test_withdraw_cannot_spend_portfolio_cash_an_algo_transfer_already_took():
    import threading
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-XFER-5"
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-XFER-5", 0.0)
    account.balance = 100.0
    portal.INVESTMENT_ACCOUNTS[customer_id] = {
        "balance": 100.0,
        "balance_is_unallocated_cash": True,
    }
    service = portal.unified_balance_service
    original = service.transfer_to_algo_trading
    seen = {}

    def _transfer(*args, **kwargs):
        result = original(*args, **kwargs)

        def _withdraw():
            seen["withdraw"] = _post_json("/api/savings/withdraw", {
                "account_id": account.account_id,
                "amount": 100.0,
            })

        worker = threading.Thread(target=_withdraw)
        worker.start()
        worker.join(0.4)
        seen["blocked"] = worker.is_alive()
        seen["portfolio_during"] = account.balance
        seen["row_during"] = portal.INVESTMENT_ACCOUNTS[customer_id]["balance"]
        seen["worker"] = worker
        return result

    service.transfer_to_algo_trading = _transfer
    try:
        status, body = _post_json("/api/balance/transfer-to-algo", {
            "customer_id": customer_id,
            "amount": 100.0,
            "source": "investment_account",
        })
        worker = seen.get("worker")
        if worker is not None:
            worker.join(3)
        assert status == 200, body
        assert seen.get("blocked") is True
        assert seen["row_during"] == 0.0
        assert seen["portfolio_during"] == 0.0
        assert seen["withdraw"][0] == 400, seen["withdraw"]
        assert account.balance == 0.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 0.0
        algo = service.algo_trading_balances.get(customer_id, {})
        assert float(algo.get("available", 0) or 0) == 100.0
    finally:
        service.transfer_to_algo_trading = original
        worker = seen.get("worker")
        if worker is not None:
            worker.join(3)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
        service.algo_trading_balances.pop(customer_id, None)


def test_transfer_publish_waits_for_a_deposit_holding_the_savings_lock():
    from datetime import datetime, timedelta
    import threading
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-XFER-3"
    token = "phins_xfer_dep_token"
    portal.SESSIONS[token] = {
        "username": "xfer_dep_customer",
        "role": "customer",
        "customer_id": customer_id,
        "expires": (datetime.now() + timedelta(hours=2)).isoformat(),
    }
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-XFER-3", 0.0)
    account.balance = 100.0
    portal.INVESTMENT_ACCOUNTS[customer_id] = {
        "balance": 100.0,
        "balance_is_unallocated_cash": True,
        "deposits": [],
    }
    original = portal.portfolio_service.deposit
    seen = {}

    def _spy(account_id, amount, source="premium_allocation"):
        result = original(account_id, amount, source)

        def _transfer():
            seen["transfer"] = _post_json("/api/balance/transfer-to-algo", {
                "customer_id": customer_id,
                "amount": 40.0,
                "source": "investment_account",
            })

        worker = threading.Thread(target=_transfer)
        worker.start()
        worker.join(0.4)
        seen["blocked"] = worker.is_alive()
        seen["portfolio_while_deposit_holds_lock"] = account.balance
        seen["worker"] = worker
        return result

    portal.portfolio_service.deposit = _spy
    try:
        status, body = _post_json(
            "/api/savings/deposit",
            {"account_id": account.account_id, "amount": 50.0, "customer_id": customer_id},
            headers={"Authorization": f"Bearer {token}"},
        )
        worker = seen.get("worker")
        if worker is not None:
            worker.join(3)
        assert status == 200, body
        assert seen.get("blocked") is True
        assert seen["portfolio_while_deposit_holds_lock"] == 150.0
        transfer_status, transfer_body = seen["transfer"]
        assert transfer_status == 200, transfer_body
        assert account.balance == 110.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 110.0
        algo = portal.unified_balance_service.algo_trading_balances.get(customer_id, {})
        assert float(algo.get("available", 0) or 0) == 40.0
    finally:
        portal.portfolio_service.deposit = original
        worker = seen.get("worker")
        if worker is not None:
            worker.join(3)
        portal.SESSIONS.pop(token, None)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
        portal.unified_balance_service.algo_trading_balances.pop(customer_id, None)


def test_algo_transfer_publishes_the_debited_balance_when_the_rows_differ():
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-XFER-1"
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-XFER-1", 0.0)
    account.balance = 100.0
    portal.INVESTMENT_ACCOUNTS[customer_id] = {
        "balance": 100.0,
        "balance_is_unallocated_cash": True,
    }
    service = portal.unified_balance_service
    original_rows = service.investment_accounts
    service.investment_accounts = {
        customer_id: {
            "balance": 100.0,
            "balance_is_unallocated_cash": True,
        }
    }
    try:
        status, body = _post_json("/api/balance/transfer-to-algo", {
            "customer_id": customer_id,
            "amount": 40.0,
            "source": "investment_account",
        })
        assert status == 200, body
        assert service.investment_accounts[customer_id]["balance"] == 60.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 60.0
        assert account.balance == 60.0
    finally:
        service.investment_accounts = original_rows
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
        service.algo_trading_balances.pop(customer_id, None)


def test_algo_transfer_peels_cash_and_does_not_copy_the_position():
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-XFER-POS"
    first = portal.portfolio_service.create_savings_account(customer_id, "POL-XFER-POS-1", 0.0)
    second = portal.portfolio_service.create_savings_account(customer_id, "POL-XFER-POS-2", 0.0)
    first.balance = 25.0
    second.balance = 15.0
    portal.INVESTMENT_ACCOUNTS[customer_id] = {
        "balance": 100.0,
        "index_balance": 60.0,
        "bonds_balance": 0.0,
        "crypto_balance": 0.0,
    }
    service = portal.unified_balance_service
    service.investment_accounts[customer_id] = portal.INVESTMENT_ACCOUNTS[customer_id]
    try:
        status, body = _post_json("/api/balance/transfer-to-algo", {
            "customer_id": customer_id,
            "amount": 50.0,
            "source": "investment_account",
        })
        assert status == 200, body
        assert first.balance == 0.0
        assert second.balance == 0.0
        row = portal.INVESTMENT_ACCOUNTS[customer_id]
        assert row["balance"] == 50.0
        assert row["index_balance"] == 50.0
        algo = service.algo_trading_balances.get(customer_id, {})
        assert float(algo.get("available", 0) or 0) == 50.0
    finally:
        portal.portfolio_service.accounts.pop(first.account_id, None)
        portal.portfolio_service.accounts.pop(second.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
        service.investment_accounts.pop(customer_id, None)
        service.algo_trading_balances.pop(customer_id, None)


def test_algo_transfer_peels_cash_across_savings_accounts():
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-XFER-MANY"
    first = portal.portfolio_service.create_savings_account(customer_id, "POL-XFER-MANY-1", 0.0)
    second = portal.portfolio_service.create_savings_account(customer_id, "POL-XFER-MANY-2", 0.0)
    first.balance = 60.0
    second.balance = 40.0
    portal.INVESTMENT_ACCOUNTS[customer_id] = {
        "balance": 100.0,
        "balance_is_unallocated_cash": True,
    }
    service = portal.unified_balance_service
    service.investment_accounts[customer_id] = portal.INVESTMENT_ACCOUNTS[customer_id]
    try:
        status, body = _post_json("/api/balance/transfer-to-algo", {
            "customer_id": customer_id,
            "amount": 70.0,
            "source": "investment_account",
        })
        assert status == 200, body
        assert first.balance + second.balance == 30.0
        assert first.balance >= 0.0
        assert second.balance >= 0.0
        assert max(first.balance, second.balance) == 30.0
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 30.0
        algo = service.algo_trading_balances.get(customer_id, {})
        assert float(algo.get("available", 0) or 0) == 70.0
    finally:
        portal.portfolio_service.accounts.pop(first.account_id, None)
        portal.portfolio_service.accounts.pop(second.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
        service.investment_accounts.pop(customer_id, None)
        service.algo_trading_balances.pop(customer_id, None)


def test_deposit_credit_waits_for_the_savings_lock():
    from datetime import datetime, timedelta
    import threading
    import services.savings_pipeline_service as pipeline
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-DEP-2"
    token = "phins_dep_lock_token"
    portal.SESSIONS[token] = {
        "username": "dep_lock_customer",
        "role": "customer",
        "customer_id": customer_id,
        "expires": (datetime.now() + timedelta(hours=2)).isoformat(),
    }
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-DEP-2", 0.0)
    account.balance = 100.0
    portal.INVESTMENT_ACCOUNTS[customer_id] = {"balance": 100.0, "deposits": []}
    original_credit = pipeline.credit_account_balance
    seen = {}

    def _credit(row, amount):
        def _invest():
            seen["invest"] = _post_json("/api/savings/invest", {
                "account_id": account.account_id,
                "symbol": "USDC",
                "amount": 80.0,
            })

        worker = threading.Thread(target=_invest)
        worker.start()
        worker.join(0.3)
        seen["blocked"] = worker.is_alive()
        seen["balance_at_credit"] = row.get("balance")
        seen["worker"] = worker
        return original_credit(row, amount)

    pipeline.credit_account_balance = _credit
    try:
        status, body = _post_json(
            "/api/savings/deposit",
            {"account_id": account.account_id, "amount": 40.0, "customer_id": customer_id},
            headers={"Authorization": f"Bearer {token}"},
        )
        worker = seen.get("worker")
        if worker is not None:
            worker.join(2)
        assert status == 200, body
        assert seen.get("blocked") is True
        assert seen.get("balance_at_credit") == 100.0
        assert seen["invest"][0] == 200
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 60.0
        assert account.balance == 60.0
        assert len(account.assets) == 1
    finally:
        pipeline.credit_account_balance = original_credit
        worker = seen.get("worker")
        if worker is not None:
            worker.join(2)
        portal.SESSIONS.pop(token, None)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)


def test_failed_store_funded_invest_does_not_change_portfolio_cash():
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-INV-7"
    portal.HEALTH_WALLETS[customer_id] = {"balance": 100.0, "transactions": []}
    portal.INVESTMENT_ACCOUNTS[customer_id] = {"balance": 0.0, "balance_is_unallocated_cash": True}
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-7", 0.0)
    account.balance = 25.0
    original = portal.portfolio_service.invest

    def _reject(account_id, symbol, amount, spend_cash=True):
        return {"success": False, "error": "rejected"}

    portal.portfolio_service.invest = _reject
    try:
        status, body = _post_json("/api/savings/invest", {
            "account_id": account.account_id,
            "symbol": "USDC",
            "amount": 80.0,
        })
        assert status == 400, body
        assert account.balance == 25.0
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 100.0
        assert account.assets == []
    finally:
        portal.portfolio_service.invest = original
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.HEALTH_WALLETS.pop(customer_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)


def test_failed_bulk_pay_does_not_restore_an_unlocked_bill():
    import services.savings_pipeline_service as pipeline
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-HOLD-5"
    portal.HEALTH_WALLETS[customer_id] = {"balance": 100.0, "transactions": []}
    portal.BILLING["BILL-HOLD-5"] = {
        "bill_id": "BILL-HOLD-5",
        "customer_id": customer_id,
        "amount": 40.0,
        "amount_paid": 0.0,
        "status": "outstanding",
    }
    original_lock = pipeline.named_row_lock
    original_tx = portal.record_transaction
    inserted = {"done": False}

    def _lock(name):
        if not inserted["done"]:
            inserted["done"] = True
            portal.BILLING["BILL-NEW-5"] = {
                "bill_id": "BILL-NEW-5",
                "customer_id": customer_id,
                "amount": 30.0,
                "amount_paid": 0.0,
                "status": "outstanding",
            }
        return original_lock(name)

    def _boom(**_kwargs):
        portal.BILLING["BILL-NEW-5"]["status"] = "paid"
        portal.BILLING["BILL-NEW-5"]["amount_paid"] = 30.0
        portal.BILLING["BILL-NEW-5"]["paid_date"] = "concurrent"
        raise RuntimeError("seal failed")

    pipeline.named_row_lock = _lock
    portal.record_transaction = _boom
    try:
        status, body = _post_json("/api/billing/pay-all-from-wallet", {
            "customer_id": customer_id,
        })
        assert status == 400, body
        assert portal.BILLING["BILL-HOLD-5"]["status"] == "outstanding"
        assert portal.BILLING["BILL-HOLD-5"]["amount_paid"] == 0.0
        assert portal.BILLING["BILL-NEW-5"]["paid_date"] == "concurrent"
        assert portal.BILLING["BILL-NEW-5"]["amount_paid"] == 30.0
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 100.0
    finally:
        pipeline.named_row_lock = original_lock
        portal.record_transaction = original_tx
        portal.HEALTH_WALLETS.pop(customer_id, None)
        portal.BILLING.pop("BILL-HOLD-5", None)
        portal.BILLING.pop("BILL-NEW-5", None)


def test_invest_does_not_spend_a_stale_portfolio_balance():
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-INV-4"
    portal.HEALTH_WALLETS[customer_id] = {"balance": 40.0, "transactions": []}
    portal.INVESTMENT_ACCOUNTS[customer_id] = {"balance": 0.0, "balance_is_unallocated_cash": True}
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-4", 0.0)
    account.balance = 100.0
    try:
        status, body = _post_json("/api/savings/invest", {
            "account_id": account.account_id,
            "symbol": "USDC",
            "amount": 100.0,
        })
        assert status == 400, body
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 40.0
        assert account.balance == 100.0
        assert account.assets == []
    finally:
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.HEALTH_WALLETS.pop(customer_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)


def test_second_invest_waits_and_does_not_book_the_reserved_cash():
    import threading
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-INV-5"
    portal.HEALTH_WALLETS[customer_id] = {"balance": 100.0, "transactions": []}
    portal.INVESTMENT_ACCOUNTS[customer_id] = {"balance": 0.0, "balance_is_unallocated_cash": True}
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-INV-5", 0.0)
    original = portal.portfolio_service.invest
    seen = {"n": 0}

    def _spy(account_id, symbol, amount, **kwargs):
        seen["n"] += 1
        if seen["n"] == 1:
            def _second():
                seen["second"] = _post_json("/api/savings/invest", {
                    "account_id": account.account_id,
                    "symbol": "USDC",
                    "amount": 100.0,
                })
            worker = threading.Thread(target=_second)
            worker.start()
            worker.join(0.2)
            seen["blocked"] = worker.is_alive()
            seen["worker"] = worker
        return original(account_id, symbol, amount, **kwargs)

    portal.portfolio_service.invest = _spy
    try:
        status, body = _post_json("/api/savings/invest", {
            "account_id": account.account_id,
            "symbol": "USDC",
            "amount": 100.0,
        })
        seen["worker"].join(2)
        assert status == 200, body
        assert seen["blocked"] is True
        assert seen["second"][0] == 400
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 0.0
        assert len(account.assets) == 1
    finally:
        portal.portfolio_service.invest = original
        worker = seen.get("worker")
        if worker is not None:
            worker.join(2)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.HEALTH_WALLETS.pop(customer_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)


def test_failed_bill_pay_does_not_book_premium_revenue():
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-HOLD-4"
    bill_id = "BILL-HOLD-4"
    portal.HEALTH_WALLETS[customer_id] = {"balance": 100.0, "transactions": []}
    portal.BILLING[bill_id] = {
        "bill_id": bill_id,
        "customer_id": customer_id,
        "amount": 40.0,
        "amount_paid": 0.0,
        "status": "outstanding",
    }
    original_tx = portal.record_transaction
    original_revenue = portal.record_premium_revenue
    revenue_calls = {"n": 0}

    def _boom(**_kwargs):
        raise RuntimeError("seal failed")

    def _revenue(*_args, **_kwargs):
        revenue_calls["n"] += 1

    portal.record_transaction = _boom
    portal.record_premium_revenue = _revenue
    try:
        status, body = _post_json("/api/billing/pay", {
            "bill_id": bill_id,
            "amount": 40.0,
            "payment_method": "health_wallet",
        })
        assert status == 400, body
        assert revenue_calls["n"] == 0
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 100.0
        assert portal.BILLING[bill_id]["status"] == "outstanding"
        assert portal.BILLING[bill_id]["amount_paid"] == 0.0
    finally:
        portal.record_transaction = original_tx
        portal.record_premium_revenue = original_revenue
        portal.HEALTH_WALLETS.pop(customer_id, None)
        portal.BILLING.pop(bill_id, None)


def test_debit_account_balance_refuses_to_go_negative():
    from services.savings_pipeline_service import credit_account_balance, debit_account_balance

    wallet = {"balance": 25.0}
    assert debit_account_balance(wallet, 40.0) is None
    assert wallet["balance"] == 25.0
    assert debit_account_balance(wallet, 10.0) == 15.0
    assert wallet["balance"] == 15.0
    assert credit_account_balance(wallet, 10.0) == 25.0
    assert credit_account_balance(wallet, 0) is None
    assert wallet["balance"] == 25.0


def test_wallet_credit_during_the_seal_is_not_replaced():
    wallet = {"balance": 100.0, "transactions": []}
    service, _recorded = _balance_service({})
    service.health_wallets = {"CUST-1": wallet}

    def _record(**_kwargs):
        wallet["balance"] += 30.0
        return {"id": "TX-1", "nft_token_id": "NFT-1"}

    service.record_transaction = _record
    result = service.transfer_to_algo_trading("CUST-1", 40.0, "health_wallet")
    assert result["success"] is True
    assert wallet["balance"] == 90.0
    assert service.algo_trading_balances["CUST-1"]["available"] == 40.0


def test_algo_credit_during_the_seal_is_not_replaced():
    account = _flagged_row()
    service, _recorded = _balance_service({"CUST-1": account})
    service.algo_trading_balances["CUST-1"] = {
        "available": 0.0,
        "in_positions": 0.0,
        "total_pnl": 0.0,
        "transfers": [],
    }

    def _record(**_kwargs):
        service.algo_trading_balances["CUST-1"]["available"] += 25.0
        return {"id": "TX-1", "nft_token_id": "NFT-1"}

    service.record_transaction = _record
    result = service.transfer_to_algo_trading("CUST-1", 50.0, "investment_account")
    assert result["success"] is True
    assert service.algo_trading_balances["CUST-1"]["available"] == 75.0
    assert investment_books(account)["position"] == 90.0


def test_replaced_algo_bucket_still_receives_the_credit():
    account = _flagged_row()
    service, _recorded = _balance_service({"CUST-1": account})
    service.algo_trading_balances["CUST-1"] = {
        "available": 0.0,
        "in_positions": 0.0,
        "total_pnl": 0.0,
        "transfers": [],
    }

    def _record(**_kwargs):
        service.algo_trading_balances["CUST-1"] = {
            "available": 10.0,
            "in_positions": 0.0,
            "total_pnl": 0.0,
            "transfers": [],
        }
        return {"id": "TX-1", "nft_token_id": "NFT-1"}

    service.record_transaction = _record
    result = service.transfer_to_algo_trading("CUST-1", 50.0, "investment_account")
    assert result["success"] is True
    assert result["new_algo_balance"] == 60.0
    assert service.algo_trading_balances["CUST-1"]["available"] == 60.0
    assert investment_books(account)["position"] == 90.0


def test_refused_credit_puts_the_withdrawal_back():
    account = _flagged_row()

    def credit(applied, remaining):
        return {"success": False, "error": "declined"}

    result = credit_settled_investment(account, 50.0, credit)
    assert result["success"] is False
    assert result["error"] == "declined"
    assert result["available_balance"] == 140.0
    assert investment_books(account)["position"] == 140.0
    assert account["algo_trading_profits"] == 7.0
    assert account["deposits"][0]["id"] == "DEP-1"


# ── A buy or a sell is priced from a dated live quote, or it is not made ──────────────────────────────

NO_LIVE_PRICE = {"success": False, "code": "no_live_price", "symbol": "USDC",
                 "error": "No live price is available for USDC. The trade was not made."}


def _funded_savings_account(customer_id, wallet=100.0, investment=60.0):
    import web_portal.server as portal

    _keep_injected_portal_state()
    portal.HEALTH_WALLETS[customer_id] = {"balance": wallet, "transactions": []}
    portal.INVESTMENT_ACCOUNTS[customer_id] = {"balance": investment, "balance_is_unallocated_cash": True}
    return portal.portfolio_service.create_savings_account(customer_id, "POL-" + customer_id, 0.0)


def _drop_savings_account(customer_id, account):
    import web_portal.server as portal

    portal.portfolio_service.accounts.pop(account.account_id, None)
    portal.HEALTH_WALLETS.pop(customer_id, None)
    portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)


@pytest.mark.parametrize("reason", ["no_quote", "earlier_session", "held_price", "undated", "too_old"])
def test_invest_is_refused_with_no_live_price_and_moves_nothing(monkeypatch, reason):
    import web_portal.server as portal

    customer_id = "CUST-QUOTE-1"
    account = _funded_savings_account(customer_id)
    booked = []
    monkeypatch.setattr(portal._market_data, "trade_quotes", _no_quote(reason))
    monkeypatch.setattr(portal.portfolio_service, "invest", lambda *args, **kwargs: booked.append(args) or {})
    book_price = portal.portfolio_service.MARKET_DATA["USDC"]["price"]
    try:
        status, body = _post_json("/api/savings/invest", {
            "account_id": account.account_id, "symbol": "USDC", "amount": 100.0})
        assert status == 503, body
        assert body == dict(NO_LIVE_PRICE, reason=reason)
        assert booked == []
        assert portal.HEALTH_WALLETS[customer_id] == {"balance": 100.0, "transactions": []}
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 60.0
        assert account.assets == [] and account.transactions == [] and account.balance == 0.0
        assert portal.portfolio_service.MARKET_DATA["USDC"]["price"] == book_price
    finally:
        _drop_savings_account(customer_id, account)


def test_a_quote_read_that_fails_refuses_the_buy(monkeypatch):
    import web_portal.server as portal

    customer_id = "CUST-QUOTE-2"
    account = _funded_savings_account(customer_id)

    def _fails(symbols):
        raise RuntimeError("provider down")

    monkeypatch.setattr(portal._market_data, "trade_quotes", _fails)
    try:
        status, body = _post_json("/api/savings/invest", {
            "account_id": account.account_id, "symbol": "USDC", "amount": 100.0})
        assert status == 503, body
        assert body == dict(NO_LIVE_PRICE, reason="quote_read_failed")
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 100.0 and account.assets == []
    finally:
        _drop_savings_account(customer_id, account)


def test_invest_is_priced_from_the_live_quote_and_keeps_what_it_was_priced_from(monkeypatch):
    import web_portal.server as portal

    customer_id = "CUST-QUOTE-3"
    account = _funded_savings_account(customer_id)
    asked = []

    def quotes(symbols):
        asked.append(list(symbols))
        return {symbol: _live_quote(symbol, 1.25) for symbol in symbols}

    monkeypatch.setattr(portal._market_data, "trade_quotes", quotes)
    assert portal.portfolio_service.MARKET_DATA["USDC"]["price"] != 1.25
    try:
        status, body = _post_json("/api/savings/invest", {
            "account_id": account.account_id, "symbol": "usdc", "amount": 100.0})
        assert status == 200, body
        assert asked == [["USDC"]]
        stamp = {"price_source": "test-feed", "price_date": "2026-12-14", "price_time": "14:30:00",
                 "price_read_at": "2026-12-14T14:30:05+00:00"}
        assert body["price"] == 1.25 and body["quantity"] == 80.0
        assert {key: body[key] for key in stamp} == stamp
        [asset] = account.assets
        assert (asset.symbol, asset.quantity, asset.avg_cost, asset.current_price) == ("USDC", 80.0, 1.25, 1.25)
        [transaction] = account.transactions
        assert transaction["price"] == 1.25 and {key: transaction[key] for key in stamp} == stamp
        # The holding is valued at the price it was bought at.
        assert portal.portfolio_service.MARKET_DATA["USDC"]["price"] == 1.25
    finally:
        _drop_savings_account(customer_id, account)


def test_a_buy_of_an_asset_that_is_not_offered_is_refused_before_a_quote_is_read(monkeypatch):
    import web_portal.server as portal

    customer_id = "CUST-QUOTE-4"
    account = _funded_savings_account(customer_id)
    asked = []
    monkeypatch.setattr(portal._market_data, "trade_quotes", lambda symbols: asked.append(symbols) or {})
    try:
        status, body = _post_json("/api/savings/invest", {
            "account_id": account.account_id, "symbol": "ZZZZ", "amount": 100.0})
        assert status == 400, body
        assert body.get("code") != "no_live_price" and asked == []
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 100.0 and account.assets == []
    finally:
        _drop_savings_account(customer_id, account)


def _holding(customer_id, quantity=80.0, price=1.0):
    """A savings account that holds USDC, bought on the price book as a bot buys."""
    import web_portal.server as portal

    account = _funded_savings_account(customer_id, wallet=0.0, investment=0.0)
    account.balance = quantity * price
    portal.portfolio_service.MARKET_DATA["USDC"]["price"] = price
    assert portal.portfolio_service.invest(account.account_id, "USDC", quantity * price)["success"] is True
    assert account.balance == 0.0 and account.assets[0].quantity == quantity
    return account


@pytest.mark.parametrize("reason", ["no_quote", "held_price"])
def test_sell_is_refused_with_no_live_price_and_the_holding_stays(monkeypatch, reason):
    import web_portal.server as portal

    customer_id = "CUST-QUOTE-5"
    account = _holding(customer_id)
    sold = []
    monkeypatch.setattr(portal._market_data, "trade_quotes", _no_quote(reason))
    monkeypatch.setattr(portal.portfolio_service, "sell_asset", lambda *args, **kwargs: sold.append(args) or {})
    try:
        status, body = _post_json("/api/savings/sell", {
            "account_id": account.account_id, "symbol": "USDC", "quantity": 30.0})
        assert status == 503, body
        assert body == dict(NO_LIVE_PRICE, reason=reason)
        assert sold == []
        assert account.assets[0].quantity == 80.0 and account.balance == 0.0 and len(account.transactions) == 1
    finally:
        _drop_savings_account(customer_id, account)


def test_sell_is_priced_from_the_live_quote_and_keeps_what_it_was_priced_from(monkeypatch):
    import web_portal.server as portal

    customer_id = "CUST-QUOTE-6"
    account = _holding(customer_id)
    monkeypatch.setattr(portal._market_data, "trade_quotes",
                        lambda symbols: {symbol: _live_quote(symbol, 1.5) for symbol in symbols})
    try:
        status, body = _post_json("/api/savings/sell", {
            "account_id": account.account_id, "symbol": "USDC", "quantity": 30.0})
        assert status == 200, body
        assert body["price"] == 1.5 and body["proceeds"] == 45.0
        assert (body["price_source"], body["price_date"]) == ("test-feed", "2026-12-14")
        assert account.assets[0].quantity == 50.0
        sale = account.transactions[-1]
        assert sale["price"] == 1.5 and sale["price_source"] == "test-feed" and sale["price_date"] == "2026-12-14"
    finally:
        _drop_savings_account(customer_id, account)


@pytest.mark.parametrize("payload", [{"symbol": "USDC", "quantity": 80.5}, {"symbol": "BTC", "quantity": 1.0}])
def test_a_sale_the_holding_cannot_cover_is_refused_before_a_quote_is_read(monkeypatch, payload):
    import web_portal.server as portal

    customer_id = "CUST-QUOTE-7"
    account = _holding(customer_id)
    asked = []
    monkeypatch.setattr(portal._market_data, "trade_quotes", lambda symbols: asked.append(symbols) or {})
    try:
        status, body = _post_json("/api/savings/sell", dict(payload, account_id=account.account_id))
        assert status == 400, body
        assert body.get("code") != "no_live_price" and asked == []
        assert account.assets[0].quantity == 80.0 and len(account.transactions) == 1
    finally:
        _drop_savings_account(customer_id, account)


@pytest.mark.parametrize("quotes, status, left", [
    (lambda symbols: {symbol: _live_quote(symbol, 1.5) for symbol in symbols}, 200, 20.0),
    (_no_quote("held_price"), 503, 120.0),
])
def test_a_sale_the_holding_comes_to_cover_is_priced_from_a_quote_read_then(monkeypatch, quotes, status, left):
    """A buy lands between the route's look at the holding and the account lock.

    No quote was read for a sale the holding could not cover. The sale is not
    refused for that: the quote is read then, and decides.
    """
    import web_portal.server as portal

    customer_id = "CUST-QUOTE-10"
    account = _holding(customer_id)
    asked = []
    sell = portal.portfolio_service.sell_asset

    def after_a_buy(account_id, symbol, quantity, **priced):
        account.assets[0].quantity = 120.0
        return sell(account_id, symbol, quantity, **priced)

    monkeypatch.setattr(portal.portfolio_service, "sell_asset", after_a_buy)
    monkeypatch.setattr(portal._market_data, "trade_quotes",
                        lambda symbols: asked.append(list(symbols)) or quotes(symbols))
    try:
        answered, body = _post_json("/api/savings/sell", {
            "account_id": account.account_id, "symbol": "USDC", "quantity": 100.0})
        assert answered == status, body
        assert asked == [["USDC"]]
        assert account.assets[0].quantity == left
        if status == 200:
            assert body["price"] == 1.5 and body["price_source"] == "test-feed"
            assert account.transactions[-1]["price_source"] == "test-feed"
        else:
            assert body == dict(NO_LIVE_PRICE, reason="held_price")
            assert len(account.transactions) == 1
    finally:
        _drop_savings_account(customer_id, account)


def test_the_savings_service_refuses_a_quote_that_is_not_a_live_one_and_keeps_the_price_book_for_bots():
    from services.investment_portfolio_service import InvestmentPortfolioService

    service = InvestmentPortfolioService()
    book = dict(service.MARKET_DATA["USDC"])
    try:
        account = service.create_savings_account("CUST-QUOTE-8", "POL-QUOTE-8", 0.0)
        account.balance = 300.0
        for quote in ({"ok": False, "symbol": "USDC", "reason": "too_old"}, {"ok": True, "price": 0},
                      {"ok": True, "price": "n/a"}, {"ok": True, "price": float("nan")}, {}):
            refused = service.invest(account.account_id, "USDC", 100.0, quote=quote)
            assert refused["success"] is False and refused["code"] == "no_live_price"
        assert account.balance == 300.0 and account.assets == [] and account.transactions == []
        assert service.MARKET_DATA["USDC"]["price"] == book["price"]
        # A bot order carries no quote and is priced from the book, as before.
        bought = service.invest(account.account_id, "USDC", 100.0)
        assert bought["success"] is True and bought["price"] == book["price"] and "price_source" not in bought
        refused = service.sell_asset(account.account_id, "USDC", 10.0, quote={"ok": False, "reason": "undated"})
        assert refused["code"] == "no_live_price" and refused["reason"] == "undated"
        assert account.assets[0].quantity == 100.0 / book["price"]
    finally:
        service.MARKET_DATA["USDC"].update(book)


def _tracker(quotes=None, cash=500.0):
    from services.portfolio_tracker_service import PortfolioTrackerService

    recorded = []

    def record_transaction(**row):
        recorded.append(row)
        return {"id": f"TX-{len(recorded)}", "nft_token_id": f"NFT-{len(recorded)}"}

    tracker = PortfolioTrackerService(investment_accounts={"CUST-T": {"balance": cash}},
                                      record_transaction_func=record_transaction, quote_source=quotes)
    return tracker, recorded


def _raises(symbols):
    raise RuntimeError("provider down")


@pytest.mark.parametrize("quotes, reason", [
    (None, "no_quote"), (_no_quote("held_price"), "held_price"), (lambda symbols: {}, "no_quote"),
    (lambda symbols: None, "no_quote"), (_raises, "no_quote"),
])
def test_tracker_trade_is_refused_with_no_live_quote_and_writes_nothing(quotes, reason):
    from services.portfolio_tracker_service import PortfolioType, TradeType

    tracker, recorded = _tracker(quotes)
    result = tracker.execute_trade("CUST-T", "BTC", TradeType.BUY, 100.0, PortfolioType.INVESTMENT)
    assert result == {"success": False, "code": "no_live_price", "symbol": "BTC", "reason": reason,
                      "error": "No live price is available for BTC. The trade was not made."}
    assert tracker.investment_accounts["CUST-T"]["balance"] == 500.0
    assert tracker.positions["CUST-T"] == {} and tracker.trades["CUST-T"] == [] and recorded == []
    market = tracker.get_market_price("btc")
    assert (market["symbol"], market["price"], market["status"], market["reason"]) == (
        "BTC", None, "unavailable", reason)


def test_tracker_trade_is_priced_from_the_quote_and_the_ledger_row_says_which():
    from services.portfolio_tracker_service import PortfolioType, TradeType

    prices = {"BTC": 50000.0}
    tracker, recorded = _tracker(lambda symbols: {
        symbol: _live_quote(symbol, prices[symbol]) if symbol in prices
        else {"ok": False, "symbol": symbol, "reason": "no_quote"} for symbol in symbols})
    stamp = {"price_source": "test-feed", "price_date": "2026-12-14", "price_time": "14:30:00",
             "price_read_at": "2026-12-14T14:30:05+00:00"}

    bought = tracker.execute_trade("CUST-T", "BTC", TradeType.BUY, 100.0, PortfolioType.INVESTMENT)
    assert bought["success"] is True and bought["price"] == 50000.0
    assert {key: bought[key] for key in stamp} == stamp
    assert {key: bought["trade"][key] for key in stamp} == stamp and bought["trade"]["quantity"] == 0.002
    assert {key: recorded[0]["metadata"][key] for key in stamp} == stamp and recorded[0]["metadata"]["price"] == 50000.0
    assert tracker.investment_accounts["CUST-T"]["balance"] == 400.0

    # A position is marked to its live quote, and keeps its last price when there is none.
    prices["BTC"] = 55000.0
    [position] = tracker.get_all_positions("CUST-T", PortfolioType.INVESTMENT)
    assert (position["current_price"], position["price_status"], position["price_date"]) == (
        55000.0, "live", "2026-12-14")
    del prices["BTC"]
    [position] = tracker.get_all_positions("CUST-T", PortfolioType.INVESTMENT)
    assert (position["current_price"], position["price_status"]) == (55000.0, "held")

    # With no live quote the sale is refused and the position stays; a held price is not sold at.
    refused = tracker.execute_trade("CUST-T", "BTC", TradeType.SELL, 50.0, PortfolioType.INVESTMENT)
    assert refused["code"] == "no_live_price" and len(tracker.trades["CUST-T"]) == 1
    assert tracker.investment_accounts["CUST-T"]["balance"] == 400.0

    prices["BTC"] = 60000.0
    sold = tracker.execute_trade("CUST-T", "BTC", TradeType.SELL, 60.0, PortfolioType.INVESTMENT)
    assert sold["success"] is True and sold["price"] == 60000.0 and round(sold["realized_pnl"], 6) == 10.0
    assert tracker.investment_accounts["CUST-T"]["balance"] == 460.0


def test_a_tracker_trade_that_cannot_be_made_is_refused_before_a_quote_is_read():
    from services.portfolio_tracker_service import PortfolioType, TradeType

    asked = []
    tracker, recorded = _tracker(lambda symbols: asked.append(symbols) or {})
    short = tracker.execute_trade("CUST-T", "BTC", TradeType.BUY, 900.0, PortfolioType.INVESTMENT)
    absent = tracker.execute_trade("CUST-T", "BTC", TradeType.SELL, 10.0, PortfolioType.INVESTMENT)
    assert short == {"success": False, "error": "Insufficient investment balance"}
    assert absent == {"success": False, "error": "No position found for BTC"}
    assert asked == [] and recorded == []


def test_a_tracker_trade_checks_its_cover_again_after_the_quote_is_read():
    """Two trades pass the first check, and the second lands while the first is reading its quote."""
    from services.portfolio_tracker_service import PortfolioType, TradeType

    tracker, recorded = _tracker(cash=150.0)
    landed = []

    def while_reading(trade_type):
        reads = []

        def quotes(symbols):
            reads.append(symbols)
            if len(reads) == 1:
                landed.append(tracker.execute_trade("CUST-T", "BTC", trade_type, 100.0, PortfolioType.INVESTMENT))
            return {symbol: _live_quote(symbol, 50000.0) for symbol in symbols}
        return quotes

    tracker.quote_source = while_reading(TradeType.BUY)
    second = tracker.execute_trade("CUST-T", "BTC", TradeType.BUY, 100.0, PortfolioType.INVESTMENT)
    assert landed[0]["success"] is True
    assert second == {"success": False, "error": "Insufficient investment balance"}
    assert tracker.investment_accounts["CUST-T"]["balance"] == 50.0
    assert len(recorded) == 1

    # The same for a sale: the position is sold once, not twice.
    del landed[:]
    tracker.quote_source = while_reading(TradeType.SELL)
    second = tracker.execute_trade("CUST-T", "BTC", TradeType.SELL, 100.0, PortfolioType.INVESTMENT)
    assert landed[0]["success"] is True
    assert second == {"success": False, "error": "No position found for BTC"}
    assert tracker.investment_accounts["CUST-T"]["balance"] == 150.0
    assert tracker.positions["CUST-T"] == {} and len(recorded) == 2


def test_tracker_trades_at_the_same_moment_do_not_overdraw_the_cash():
    import threading
    from services.portfolio_tracker_service import PortfolioType, TradeType

    reading = threading.Barrier(4, timeout=10)

    def quotes(symbols):
        try:
            reading.wait()          # every trade has passed its first check before any is priced
        except threading.BrokenBarrierError:
            pass
        return {symbol: _live_quote(symbol, 50000.0) for symbol in symbols}

    tracker, recorded = _tracker(quotes, cash=250.0)
    results = []
    threads = [threading.Thread(target=lambda: results.append(
        tracker.execute_trade("CUST-T", "BTC", TradeType.BUY, 100.0, PortfolioType.INVESTMENT))) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)

    assert sorted(result["success"] for result in results) == [False, False, True, True]
    assert tracker.investment_accounts["CUST-T"]["balance"] == 50.0
    assert len(recorded) == 2


def test_the_tracker_price_and_trade_routes_answer_503_with_no_live_price(monkeypatch):
    import os
    from urllib.error import HTTPError
    from urllib.request import urlopen
    import json

    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-QUOTE-9"
    balances = (portal.unified_balance_service.algo_trading_balances if portal.unified_balance_enabled
                else portal.portfolio_tracker_service.algo_balances)
    balances[customer_id] = {"available": 500.0, "in_positions": 0, "total_pnl": 0}

    def price_of(symbol):
        try:
            with urlopen(os.environ["TEST_BASE_URL"] + "/api/portfolio/price?symbol=" + symbol) as response:
                return response.status, json.loads(response.read().decode())
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    try:
        monkeypatch.setattr(portal._market_data, "trade_quotes", _no_quote("earlier_session"))
        status, body = price_of("ZZZZ")
        assert status == 503 and body == {"error": "No live price is available for ZZZZ", "symbol": "ZZZZ",
                                          "status": "unavailable", "reason": "earlier_session"}
        for path, payload in (
            ("/api/portfolio/trade", {"type": "buy", "amount": 100.0}),
            ("/api/portfolio/buy", {"amount": 100.0}),
        ):
            status, body = _post_json(path, dict(payload, customer_id=customer_id, symbol="BTC"))
            assert status == 503, body
            assert body["code"] == "no_live_price" and body["reason"] == "earlier_session"
        assert balances[customer_id] == {"available": 500.0, "in_positions": 0, "total_pnl": 0}
        assert portal.portfolio_tracker_service.trades.get(customer_id, []) == []

        monkeypatch.setattr(portal._market_data, "trade_quotes",
                            lambda symbols: {symbol: _live_quote(symbol, 50000.0) for symbol in symbols})
        status, body = price_of("btc")
        assert status == 200 and body["price"] == 50000.0 and body["status"] == "live"
        assert (body["price_source"], body["price_date"]) == ("test-feed", "2026-12-14")
        status, body = _post_json("/api/portfolio/trade", {
            "customer_id": customer_id, "symbol": "BTC", "type": "buy", "amount": 100.0})
        assert status == 200, body
        assert body["price"] == 50000.0 and body["price_source"] == "test-feed"
        assert balances[customer_id]["available"] == 400.0
    finally:
        balances.pop(customer_id, None)
        portal.portfolio_tracker_service.positions.pop(customer_id, None)
        portal.portfolio_tracker_service.trades.pop(customer_id, None)


_TRADE_ROUTES = (
    ("/api/portfolio/trade", {"type": "buy", "amount": 100.0}),
    ("/api/portfolio/buy", {"amount": 100.0}),
    ("/api/portfolio/sell", {"amount": 100.0}),
    ("/api/algo/trade", {"side": "buy", "amount": 100.0}),
)


def _trade_body(path, payload, customer_id, account_id=None):
    body = dict(payload, customer_id=customer_id, symbol="BTC")
    if path == "/api/algo/trade":
        body["account_id"] = account_id or customer_id
    return body


def _trade_session(portal, token, role, customer_id=None):
    from datetime import datetime, timedelta

    # Stamped like a login, so a crisis drop an earlier test left in effect does not close it.
    portal.SESSIONS[token] = portal._stamp_session_payload({
        "username": token, "role": role, "expires": (datetime.now() + timedelta(hours=2)).isoformat()})
    if customer_id:
        portal.SESSIONS[token]["customer_id"] = customer_id
    return {"Authorization": f"Bearer {token}"}


def test_a_trade_is_refused_on_a_book_the_caller_does_not_own(monkeypatch):
    import web_portal.server as portal
    from services.algo_trading_service import get_algo_trading_service

    _keep_injected_portal_state()
    owner, other = "CUST-OWN-1", "CUST-OWN-2"
    balances = (portal.unified_balance_service.algo_trading_balances if portal.unified_balance_enabled
                else portal.portfolio_tracker_service.algo_balances)
    balances[owner] = {"available": 500.0, "in_positions": 0, "total_pnl": 0}
    account = portal.portfolio_service.create_savings_account(owner, "POL-OWN-1", 0.0)
    orders = get_algo_trading_service().orders
    orders_before = set(orders)
    as_other = _trade_session(portal, "phins_own_other", "customer", other)
    as_admin = _trade_session(portal, "phins_own_admin", "admin")
    as_agent = _trade_session(portal, "phins_own_agent", "agent")
    as_nobody = _trade_session(portal, "phins_own_blank", "customer")

    def untouched():
        return (balances[owner] == {"available": 500.0, "in_positions": 0, "total_pnl": 0}
                and portal.portfolio_tracker_service.trades.get(owner, []) == []
                and set(orders) == orders_before
                and owner not in portal.INVESTMENT_ACCOUNTS)

    try:
        for path, payload in _TRADE_ROUTES:
            # Another customer, and a customer session with no customer id.
            for headers in (as_other, as_nobody):
                status, body = _post_json(path, _trade_body(path, payload, owner), headers=headers)
                assert status == 403, (path, body)
                assert body["error"].startswith("Access denied - you can only modify your own"), (path, body)
            # Staff and other roles do not trade a customer's book.
            for headers in (as_admin, as_agent):
                status, body = _post_json(path, _trade_body(path, payload, owner), headers=headers)
                assert (status, body) == (403, {"error": "Access denied"}), (path, body)
            assert untouched(), path

        # The caller's own id with somebody else's account, or an account nobody holds.
        for account_id in (account.account_id, owner, "ACC-NOT-THERE"):
            status, body = _post_json(
                "/api/algo/trade",
                {"account_id": account_id, "customer_id": other, "symbol": "BTC", "side": "buy", "amount": 100.0},
                headers=as_other)
            assert (status, body) == (403, {"error": "Access denied - you can only modify your own algo account"})
        # No customer id in the body: the trade is for whoever holds the account, and is checked the same way.
        for customer_id in (None, ""):
            for account_id in (owner, account.account_id, "ACC-NOT-THERE"):
                status, body = _post_json(
                    "/api/algo/trade",
                    {"account_id": account_id, "customer_id": customer_id, "symbol": "BTC", "side": "buy",
                     "amount": 100.0},
                    headers=as_other)
                assert status == 403, body
        assert untouched()

        # Signed out, outside test mode.
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        for path, payload in _TRADE_ROUTES:
            status, body = _post_json(path, _trade_body(path, payload, owner))
            assert (status, body) == (401, {"error": "Unauthorized"}), (path, body)
        assert untouched()
    finally:
        for token in ("phins_own_other", "phins_own_admin", "phins_own_agent", "phins_own_blank"):
            portal.SESSIONS.pop(token, None)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        balances.pop(owner, None)


def test_the_owner_still_trades_their_own_book():
    import web_portal.server as portal
    from services.algo_trading_service import get_algo_trading_service, get_profit_engine

    _keep_injected_portal_state()
    owner = "CUST-OWN-3"
    balances = (portal.unified_balance_service.algo_trading_balances if portal.unified_balance_enabled
                else portal.portfolio_tracker_service.algo_balances)
    balances[owner] = {"available": 500.0, "in_positions": 0, "total_pnl": 0}
    account = portal.portfolio_service.create_savings_account(owner, "POL-OWN-3", 0.0)
    orders = get_algo_trading_service().orders
    orders_before = set(orders)
    engine = get_profit_engine()
    history_before = len(engine.trade_history) if engine else 0
    as_owner = _trade_session(portal, "phins_own_owner", "customer", owner)
    try:
        status, body = _post_json("/api/portfolio/trade", {
            "customer_id": owner, "symbol": "BTC", "type": "buy", "amount": 100.0}, headers=as_owner)
        assert status == 200 and body["success"] is True, body
        status, body = _post_json("/api/portfolio/buy", {
            "customer_id": owner, "symbol": "BTC", "amount": 100.0}, headers=as_owner)
        assert status == 200 and body["success"] is True, body
        status, body = _post_json("/api/portfolio/sell", {
            "customer_id": owner, "symbol": "BTC", "amount": 50.0}, headers=as_owner)
        assert status == 200 and body["success"] is True, body
        assert balances[owner]["available"] == pytest.approx(350.0)

        # The algo order is taken on a savings account the customer holds, and it is executed.
        account.balance = 1000.0
        status, body = _post_json("/api/algo/trade", {
            "account_id": account.account_id, "customer_id": owner, "symbol": "BTC", "side": "buy",
            "amount": 100.0}, headers=as_owner)
        assert status == 200 and body["success"] is True, body
        assert (body["order"]["account_id"], body["order"]["status"]) == (account.account_id, "executed")

        # With no customer id, their own savings account is enough, and the rows are written to them.
        history = len(engine.trade_history) if engine else 0
        for customer_id in (None, ""):
            status, body = _post_json("/api/algo/trade", {
                "account_id": account.account_id, "customer_id": customer_id, "symbol": "BTC", "side": "buy",
                "amount": 100.0}, headers=as_owner)
            assert status == 200 and body["success"] is True, body
            assert body["order"]["status"] == "executed"
        if engine:
            assert {row["customer_id"] for row in engine.trade_history[history:]} == {owner}
        assert account.balance == pytest.approx(700.0)
        assert len(set(orders) - orders_before) == 3

        # Their own id is theirs to name, but it is not a savings account: the owner is let through
        # and the order is not executed.
        status, body = _post_json("/api/algo/trade", {
            "account_id": owner, "customer_id": owner, "symbol": "BTC", "side": "buy", "amount": 100.0},
            headers=as_owner)
        assert (status, body["success"], body["error"]) == (400, False, "Account not found"), body
        assert account.account_id not in portal.INVESTMENT_ACCOUNTS
    finally:
        portal.SESSIONS.pop("phins_own_owner", None)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        balances.pop(owner, None)
        portal.portfolio_tracker_service.positions.pop(owner, None)
        portal.portfolio_tracker_service.trades.pop(owner, None)
        portal.INVESTMENT_ACCOUNTS.pop(owner, None)
        for order_id in set(orders) - orders_before:
            orders.pop(order_id, None)
        if engine:
            del engine.trade_history[history_before:]
            engine.customer_profits.pop(owner, None)


def _algo_book(portal, engine, owner, account, balances):
    """Everything an algo trade writes for one customer, as plain values."""
    return {
        "algo_balance": dict(balances[owner]),
        "savings_cash": account.balance,
        "savings_assets": [(asset.symbol, asset.quantity) for asset in account.assets],
        "savings_transactions": len(account.transactions),
        "profit_history": len(engine.trade_history) if engine else 0,
        "profit_total": engine.total_realized_profit if engine else 0,
        "profit_row": owner in engine.customer_profits if engine else False,
        "investment_row": owner in portal.INVESTMENT_ACCOUNTS,
        "ledger_rows": sorted(key for key, row in portal.TRANSACTION_LEDGER.items()
                              if row.get("customer_id") == owner),
        "nft_tokens": sorted(key for key, row in portal.NFT_LEDGER.items()
                             if row.get("customer_id") == owner),
    }


def _drop_algo_test_rows(portal, engine, owner, account, balances, orders, orders_before, history_before):
    portal.portfolio_service.accounts.pop(account.account_id, None)
    balances.pop(owner, None)
    portal.INVESTMENT_ACCOUNTS.pop(owner, None)
    for order_id in set(orders) - orders_before:
        orders.pop(order_id, None)
    if engine:
        del engine.trade_history[history_before:]
        engine.customer_profits.pop(owner, None)


def test_an_algo_order_that_was_not_executed_is_a_failure_and_writes_nothing():
    """The order used to be answered ``success: true`` and written to the ledger as a trade."""
    import json
    import os
    from urllib.request import urlopen

    import web_portal.server as portal
    from services.algo_trading_service import get_algo_trading_service, get_profit_engine

    _keep_injected_portal_state()
    if not portal.unified_balance_enabled:
        pytest.skip("unified balance service is off")
    owner = "CUST-ALGOFAIL-1"
    balances = portal.unified_balance_service.algo_trading_balances
    balances[owner] = {"available": 500.0, "in_positions": 0, "total_pnl": 0}
    account = portal.portfolio_service.create_savings_account(owner, "POL-ALGOFAIL-1", 0.0)
    account.balance = 50.0
    orders = get_algo_trading_service().orders
    orders_before = set(orders)
    engine = get_profit_engine()
    history_before = len(engine.trade_history) if engine else 0
    before = _algo_book(portal, engine, owner, account, balances)
    refused = [
        # The customer's own id is not a savings account.
        ({"account_id": owner, "side": "buy", "amount": 100.0}, "Account not found"),
        # More than the account holds.
        ({"account_id": account.account_id, "side": "buy", "amount": 100.0}, "Insufficient funds"),
        # Nothing held to sell.
        ({"account_id": account.account_id, "side": "sell", "amount": 10.0}, "Asset BTC not in portfolio"),
    ]
    try:
        seen = set(orders_before)
        for payload, reason in refused:
            status, body = _post_json("/api/algo/trade", dict(payload, customer_id=owner, symbol="BTC"))
            assert status == 400, body
            assert body["success"] is False and body["error"] == reason, body
            assert "profit_data" not in body and "nft_token_id" not in body["order"]
            assert "ledger_recorded" not in body["order"]
            order = body["order"]
            assert (order["status"], order["failure_reason"]) == ("failed", reason)
            # The attempt stays on the order list, as failed.
            (order_id,) = set(orders) - seen
            seen.add(order_id)
            assert order_id == order["order_id"] and orders[order_id].status == "failed"
            assert _algo_book(portal, engine, owner, account, balances) == before, payload

        with urlopen(os.environ["TEST_BASE_URL"] + f"/api/algo/orders?account_id={account.account_id}") as response:
            listed = json.loads(response.read().decode())
        assert {(row["status"], row["failure_reason"]) for row in listed["orders"]} == {
            ("failed", "Insufficient funds"), ("failed", "Asset BTC not in portfolio")}

        # An order the account can pay for is executed and written as before.
        status, body = _post_json("/api/algo/trade", {
            "account_id": account.account_id, "customer_id": owner, "symbol": "BTC", "side": "buy",
            "amount": 40.0})
        assert status == 200 and body["success"] is True, body
        assert (body["order"]["status"], body["order"]["failure_reason"]) == ("executed", "")
        assert body["order"]["ledger_recorded"] is True and body["order"]["nft_token_id"]
        after = _algo_book(portal, engine, owner, account, balances)
        assert after["savings_cash"] == pytest.approx(10.0)
        assert after["algo_balance"]["available"] == pytest.approx(460.0)
        assert after["algo_balance"]["in_positions"] == pytest.approx(40.0)
        assert after["profit_history"] == before["profit_history"] + (1 if engine else 0)
        assert len(after["ledger_rows"]) > len(before["ledger_rows"])
    finally:
        _drop_algo_test_rows(portal, engine, owner, account, balances, orders, orders_before, history_before)


def test_a_bot_order_that_was_not_executed_is_not_recorded(monkeypatch):
    import web_portal.server as portal
    from types import SimpleNamespace

    _keep_injected_portal_state()
    if not portal.unified_balance_enabled:
        pytest.skip("unified balance service is off")
    owner = "CUST-ALGOFAIL-2"
    service = portal.unified_balance_service
    service.algo_trading_balances[owner] = {"available": 500.0, "in_positions": 0, "total_pnl": 0}

    def order(order_id, status):
        return {"order_id": order_id, "account_id": owner, "symbol": "BTC", "side": "buy",
                "quantity": 0.5, "price": 100.0, "status": status}

    def rows():
        return sorted(key for key, row in portal.TRANSACTION_LEDGER.items() if row.get("customer_id") == owner)

    cycle = [{"action": "buy", "symbol": "BTC", "order": order("ORD-BOT-FAILED", "failed")},
             {"action": "buy", "symbol": "BTC", "order": order("ORD-BOT-DONE", "executed")},
             {"status": "limit_reached", "message": "Daily trade limit reached"}]
    monkeypatch.setitem(portal.algo_trading_service.bots, "BOT-ALGOFAIL", SimpleNamespace(account_id=owner))
    monkeypatch.setattr(portal.algo_trading_service, "run_bot_cycle", lambda bot_id: [dict(row) for row in cycle])
    try:
        before = rows()
        status, body = _post_json("/api/algo/bots/run-cycle", {"bot_id": "BOT-ALGOFAIL"})
        assert status == 200 and body["success"] is True, body
        failed, done, limit = body["results"]
        assert failed["ledger_recorded"] is False and "nft_token_id" not in failed
        assert done["ledger_recorded"] is True and done["nft_token_id"]
        assert "ledger_recorded" not in limit
        # Only the executed order moved the balance and reached the ledger.
        assert service.algo_trading_balances[owner] == {"available": 450.0, "in_positions": 50.0, "total_pnl": 0}
        assert len(rows()) == len(before) + 1

        # The recorder itself refuses an order that says it was not executed.
        recorded = rows()
        for status_value in ("failed", "pending", "cancelled", "partially_filled", ""):
            with pytest.raises(ValueError, match="was not executed"):
                service.record_algo_trade(owner, order("ORD-BOT-NOT", status_value))
            # The route reads an order from the order list only, and this one is not on it.
            status, body = _post_json("/api/balance/record-algo-trade", {
                "customer_id": owner, "order_data": order("ORD-BOT-NOT", status_value)})
            assert status == 404 and "is not on the order list for this customer" in body["error"], body
        assert rows() == recorded
        assert service.algo_trading_balances[owner] == {"available": 450.0, "in_positions": 50.0, "total_pnl": 0}
        # An order with no status is recorded, as it was.
        unmarked = order("ORD-BOT-PLAIN", None)
        del unmarked["status"]
        assert service.record_algo_trade(owner, unmarked)["success"] is True
        assert len(rows()) == len(recorded) + 1
    finally:
        service.algo_trading_balances.pop(owner, None)


def _trail_row(transactions, nft, tx_id, owner, tx_type, amount, metadata, timestamp):
    """A ledger row and its seal, as ``record_transaction`` leaves them."""
    token = mint_token(nft, owner_id=owner, transaction_type=tx_type, transaction_id=tx_id,
                       amount=amount, description=tx_type, metadata=metadata)
    transactions[tx_id] = {"id": tx_id, "customer_id": owner, "type": tx_type, "amount": amount,
                           "metadata": dict(metadata), "timestamp": timestamp, "status": "completed",
                           "nft_token_id": token["token_id"]}


_NO_MOVE = {"rows": 0, "available": 0.0, "in_positions": 0.0, "total_pnl": 0.0}


def _kept_status(status="executed", account="SAV-1", source="order_list"):
    """What a row keeps of its order, as ``algo_order_stamp`` writes it."""
    return {"order_status": status, "account_id": account, "order_status_source": source,
            "order_executed_at": "2026-12-15T10:00:00" if status == "executed" else None}


def _trail_order(transactions, nft, owner, order_id, side, value, stamp, *, manual=True, trade=True, pnl=0.0,
                 moved=True, kept=None):
    """The rows of one order. ``moved`` is the row's ``balance_updated`` (``None``: a row from before rows
    kept it). ``kept`` is the order status the rows keep (``None``: a row from before rows kept one)."""
    quantity, price = value / 100.0, 100.0
    if manual:
        _trail_row(transactions, nft, f"TX-M-{order_id}", owner, "algo_manual_trade", 0.0,
                   dict({"order_id": order_id, "symbol": "BTC", "side": side, "is_winner": False}, **(kept or {})),
                   stamp + ".100")
    if trade:
        metadata = {"order_id": order_id, "symbol": "BTC", "side": side, "quantity": quantity, "price": price,
                    "total_value": value, "pnl": pnl}
        if moved is not None:
            metadata["balance_updated"] = moved
        _trail_row(transactions, nft, f"TX-T-{order_id}", owner, f"algo_trade_{side}", value,
                   dict(metadata, **(kept or {})), stamp + ".200")
    return {"order_id": order_id, "account_id": "SAV-1", "symbol": "BTC", "side": side,
            "quantity": quantity, "price": price, "created_at": stamp}


def test_the_algo_order_trail_classes_an_order_only_from_the_order_list_on_hand():
    import copy
    from services.algo_trading_service import OrderStatus
    from services.unified_balance_service import algo_order_trail

    owner, other = "CUST-TRAIL-1", "CUST-TRAIL-2"
    transactions, nft, orders = {}, {}, {}
    day = "2026-12-15T10:00:0"

    def held(order, status, reason=""):
        orders[order["order_id"]] = dict(order, status=status, failure_reason=reason)

    # On the list as not executed: the rows should not be there.
    held(_trail_order(transactions, nft, owner, "ORD-FAIL-BUY", "buy", 1000.0, day + "1"),
         OrderStatus.FAILED, "Insufficient funds")
    held(_trail_order(transactions, nft, owner, "ORD-FAIL-SELL", "sell", 30.0, day + "2", pnl=5.0),
         "failed", "Asset BTC not in portfolio")
    # Not executed, and only the manual row was written for it.
    held(_trail_order(transactions, nft, owner, "ORD-FAIL-MANUAL", "buy", 70.0, day + "3", trade=False),
         OrderStatus.FAILED, "Account not found")
    # On the list as executed.
    held(_trail_order(transactions, nft, owner, "ORD-DONE", "buy", 40.0, day + "4"), OrderStatus.EXECUTED)
    # Not on the list: placed before the last restart.
    _trail_order(transactions, nft, owner, "ORD-GONE", "buy", 25.0, day + "5")
    # The id is on the list for another order.
    reused = _trail_order(transactions, nft, owner, "ORD-REUSED", "buy", 15.0, day + "6", manual=False)
    held(dict(reused, symbol="ETH"), OrderStatus.FAILED, "Insufficient funds")
    # A row with no order id, another customer's order, and a row that is not an order row.
    _trail_row(transactions, nft, "TX-T-BARE", owner, "algo_trade_buy", 5.0,
               {"symbol": "BTC", "side": "buy", "quantity": 0.05, "price": 100.0, "total_value": 5.0},
               day + "7.000")
    held(_trail_order(transactions, nft, other, "ORD-OTHER", "buy", 9.0, day + "8"), OrderStatus.FAILED, "x")
    _trail_row(transactions, nft, "TX-DEPOSIT", owner, "algo_trading_deposit", 300.0, {}, day + "9.000")
    # A seal that no longer matches its row is reported, not repaired.
    nft[transactions["TX-T-ORD-GONE"]["nft_token_id"]]["amount"] = 26.0

    balances = {owner: {"available": -500.0, "in_positions": 1100.0, "total_pnl": 5.0, "transfers": []}}
    books = (transactions, nft, balances, orders)
    before = copy.deepcopy(books)

    trail = algo_order_trail(*books, customer_id=owner)
    assert copy.deepcopy(books) == before and trail["read_only"] is True
    by_order = {item["order_id"] or item["rows"][0]["tx_id"]: item for item in trail["items"]}
    assert {key: item["class"] for key, item in by_order.items()} == {
        "ORD-FAIL-BUY": "failed_order", "ORD-FAIL-SELL": "failed_order", "ORD-FAIL-MANUAL": "failed_order",
        "ORD-DONE": "filled", "ORD-GONE": "unconfirmed", "ORD-REUSED": "unconfirmed", "TX-T-BARE": "unconfirmed"}
    assert [item["order_id"] for item in trail["items"]][-1] == "ORD-FAIL-BUY"  # newest first

    failed = by_order["ORD-FAIL-BUY"]
    assert failed["evidence"] == {"order_on_hand": True, "reason": "order_on_hand", "order_status": "failed",
                                  "failure_reason": "Insufficient funds", "account_id": "SAV-1"}
    assert [(row["tx_id"], row["type"], row["seal"]["valid"]) for row in failed["rows"]] == [
        ("TX-M-ORD-FAIL-BUY", "algo_manual_trade", True), ("TX-T-ORD-FAIL-BUY", "algo_trade_buy", True)]
    assert failed["balance_move"] == {"available": -1000.0, "in_positions": 1000.0, "total_pnl": 0.0}
    assert by_order["ORD-FAIL-SELL"]["balance_move"] == {"available": 35.0, "in_positions": -30.0, "total_pnl": 5.0}
    assert by_order["ORD-FAIL-MANUAL"]["flags"] == ["no_trade_row"]
    assert by_order["ORD-FAIL-MANUAL"]["balance_move"] == {"available": 0.0, "in_positions": 0.0, "total_pnl": 0.0}
    assert by_order["ORD-DONE"]["evidence"]["order_status"] == "executed"
    assert by_order["ORD-GONE"]["evidence"] == {"order_on_hand": False, "reason": "order_not_on_hand"}
    assert by_order["ORD-GONE"]["flags"] == ["broken_seal"]
    assert [row["seal"]["reason"] for row in by_order["ORD-GONE"]["rows"]] == ["ok", "hash_mismatch"]
    assert by_order["ORD-REUSED"]["evidence"] == {"order_on_hand": False, "reason": "order_on_hand_differs"}
    assert by_order["TX-T-BARE"]["evidence"]["reason"] == "no_order_id"

    summary = trail["summary"]
    assert (summary["orders"], summary["rows"], summary["customers"], summary["broken_seals"]) == (7, 11, 1, 1)
    assert summary["by_class"]["failed_order"] == {
        "orders": 3, "rows": 5, "value": 1030.0, "available": -965.0, "in_positions": 970.0, "total_pnl": 5.0,
        "move_not_recorded": _NO_MOVE}
    assert summary["by_class"]["filled"]["value"] == 40.0
    # The bare row is from before rows recorded the move, so its move is kept apart.
    assert summary["by_class"]["unconfirmed"] == {
        "orders": 3, "rows": 4, "value": 45.0, "available": -40.0, "in_positions": 40.0, "total_pnl": 0.0,
        "move_not_recorded": {"rows": 1, "available": -5.0, "in_positions": 5.0, "total_pnl": 0.0}}
    assert summary["rows_move_not_recorded"] == 1
    assert by_order["TX-T-BARE"]["flags"] == ["balance_move_not_recorded"]
    assert by_order["TX-T-BARE"]["balance_move"] == {"available": 0.0, "in_positions": 0.0, "total_pnl": 0.0}
    (customer,) = trail["customers"]
    assert customer["stored_balance"] == {"available": -500.0, "in_positions": 1100.0, "total_pnl": 5.0}
    assert customer["available_below_zero"] is True
    # The stored balance less what the orders that were not executed moved. A figure only.
    assert customer["without_failed_orders"] == {"available": 465.0, "in_positions": 130.0, "total_pnl": 0.0}
    assert balances[owner]["available"] == -500.0
    assert trail["evidence"]["orders_on_hand"] == 6 and trail["evidence"]["order_list_available"] is True
    assert trail["evidence"]["orders_on_hand_by_status"] == {"executed": 1, "failed": 5}

    # Every customer, one class, one page.
    everyone = algo_order_trail(*books, row_class="failed_order", page=2, page_size=3)
    assert (everyone["total"], everyone["page"], everyone["page_size"]) == (4, 2, 3)
    assert [item["order_id"] for item in everyone["items"]] == ["ORD-FAIL-BUY"]
    assert [row["customer_id"] for row in everyone["customers"]] == [owner, other]
    # A customer with no stored algo balance has no figure made up for them.
    assert everyone["customers"][1]["stored_balance"] is None
    assert everyone["customers"][1]["without_failed_orders"] is None

    # With no order list at all, nothing is confirmed either way.
    blind = algo_order_trail(transactions, nft, balances, None, customer_id=owner)
    assert {item["class"] for item in blind["items"]} == {"unconfirmed"}
    assert blind["evidence"]["order_list_available"] is False
    assert blind["customers"][0]["without_failed_orders"] is None
    with pytest.raises(ValueError, match="class must be one of"):
        algo_order_trail(*books, row_class="paid")
    assert copy.deepcopy(books) == before


def _get_json(path, headers=None):
    import json
    import os
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen

    try:
        with urlopen(Request(os.environ["TEST_BASE_URL"] + path, headers=headers or {})) as response:
            return response.status, json.loads(response.read().decode())
    except HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return exc.code, {"error": raw}


def test_the_algo_order_trail_route_reads_the_books_and_writes_nothing(monkeypatch):
    import copy
    from dataclasses import asdict

    import web_portal.server as portal
    from services.algo_trading_service import OrderType, get_algo_trading_service, get_profit_engine

    _keep_injected_portal_state()
    if not portal.unified_balance_enabled:
        pytest.skip("unified balance service is off")
    owner = "CUST-TRAIL-HTTP"
    service = portal.unified_balance_service
    balances = service.algo_trading_balances
    balances[owner] = {"available": 500.0, "in_positions": 0, "total_pnl": 0}
    account = portal.portfolio_service.create_savings_account(owner, "POL-TRAIL-HTTP", 0.0)
    account.balance = 50.0
    algo = get_algo_trading_service()
    orders = algo.orders
    orders_before = set(orders)
    engine = get_profit_engine()
    history_before = len(engine.trade_history) if engine else 0
    path = "/api/admin/cashflow/algo-order-trail"
    staff = {role: _trade_session(portal, f"phins_trail_{role}", role) for role in ("admin", "accountant", "actuary")}
    as_claims = _trade_session(portal, "phins_trail_claims", "claims")
    as_customer = _trade_session(portal, "phins_trail_customer", "customer", owner)
    try:
        # An order that is executed, through the route.
        status, body = _post_json("/api/algo/trade", {
            "account_id": account.account_id, "customer_id": owner, "symbol": "BTC", "side": "buy", "amount": 40.0})
        assert status == 200 and body["order"]["status"] == "executed", body
        done_id = body["order"]["order_id"]

        # An order that was not executed, with the rows the trade route used to write for it.
        failed = algo.create_order(account_id=owner, symbol="BTC", side="buy", amount=100.0,
                                   order_type=OrderType.MARKET)
        assert (failed.status, failed.failure_reason) == ("failed", "Account not found")
        old_rows = asdict(failed)
        del old_rows["status"]
        portal.record_transaction(customer_id=owner, tx_type="algo_manual_trade", amount=0.0,
                                  description="Manual trade", metadata={
                                      "order_id": failed.order_id, "symbol": "BTC", "side": "buy",
                                      "is_winner": False})
        # The recorder now reads the order list and refuses this order, so the
        # old rows are written the way they were: without the list in sight.
        with pytest.raises(ValueError, match="was not executed"):
            service.record_algo_trade(owner, old_rows)
        orders.pop(failed.order_id)
        assert service.record_algo_trade(owner, old_rows)["success"] is True
        orders[failed.order_id] = failed
        # And one whose order is no longer on the list.
        gone = dict(old_rows, order_id="ORD-TRAIL-GONE")
        assert service.record_algo_trade(owner, gone)["success"] is True
        assert balances[owner] == {"available": 260.0, "in_positions": 240.0, "total_pnl": 0}

        def books():
            return copy.deepcopy({
                "ledger": dict(portal.TRANSACTION_LEDGER),
                "nft": {key: dict(row) for key, row in portal.NFT_LEDGER.items()},
                "balances": {key: dict(row) for key, row in balances.items()},
                "orders": {key: asdict(row) for key, row in orders.items()},
                "savings": (account.balance, len(account.transactions), len(account.assets)),
                "profit": len(engine.trade_history) if engine else 0,
            })

        before = books()
        for role, headers in staff.items():
            status, body = _get_json(f"{path}?customer_id={owner}", headers)
            assert status == 200 and body["success"] is True and body["read_only"] is True, (role, body)
            assert {item["order_id"]: item["class"] for item in body["items"]} == {
                done_id: "filled", failed.order_id: "failed_order", "ORD-TRAIL-GONE": "unconfirmed"}, role
        assert (body["page"], body["page_size"], body["total"]) == (1, 50, 3)
        by_order = {item["order_id"]: item for item in body["items"]}
        not_done = by_order[failed.order_id]
        assert not_done["evidence"]["failure_reason"] == "Account not found"
        assert [row["type"] for row in not_done["rows"]] == ["algo_manual_trade", "algo_trade_buy"]
        assert all(row["seal"]["valid"] for row in not_done["rows"])
        assert not_done["balance_move"] == {"available": -100.0, "in_positions": 100.0, "total_pnl": 0.0}
        assert by_order[done_id]["evidence"]["account_id"] == account.account_id
        (customer,) = body["customers"]
        assert customer["stored_balance"] == {"available": 260.0, "in_positions": 240.0, "total_pnl": 0.0}
        assert customer["without_failed_orders"] == {"available": 360.0, "in_positions": 140.0, "total_pnl": 0.0}
        assert customer["moved"]["unconfirmed"]["value"] == 100.0 and customer["name"]
        assert body["summary"]["broken_seals"] == 0 and "not stored" in body["evidence"]["basis"]

        # One class, one page.
        status, body = _get_json(f"{path}?customer_id={owner}&class=failed_order&page_size=1", staff["admin"])
        assert status == 200 and [item["order_id"] for item in body["items"]] == [failed.order_id]
        assert (body["total"], body["page_size"], body["filters"]["class"]) == (1, 1, "failed_order")
        status, body = _get_json(f"{path}?class=paid", staff["admin"])
        assert (status, body) == (400, {"error": "class must be one of: failed_order, filled, unconfirmed"})
        # The whole book, every customer.
        status, body = _get_json(path, staff["accountant"])
        assert status == 200 and owner in {row["customer_id"] for row in body["customers"]}

        # Only admin, accountant, and actuary read it.
        for headers in (as_claims, as_customer):
            status, body = _get_json(f"{path}?customer_id={owner}", headers)
            assert status == 403 and set(body) == {"error"}, body
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        status, body = _get_json(f"{path}?customer_id={owner}")
        assert status == 401 and set(body) == {"error"}, body
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", True)

        # Nothing was written by any of those reads, and there is no write on this path.
        assert books() == before
        status, body = _post_json(path, {"customer_id": owner}, headers=staff["admin"])
        assert status in (404, 405), body
        assert books() == before
    finally:
        for token in ("admin", "accountant", "actuary", "claims", "customer"):
            portal.SESSIONS.pop(f"phins_trail_{token}", None)
        _drop_algo_test_rows(portal, engine, owner, account, balances, orders, orders_before, history_before)


class _OrderList:
    """The part of the algo trading service the recorder reads."""

    def __init__(self, orders):
        self.orders = orders


def _recorder(orders, balances):
    """A balance service over plain books, writing rows and seals as the portal does."""
    from services.unified_balance_service import UnifiedBalanceService

    transactions, nft = {}, {}

    def record(customer_id, tx_type, amount, description, metadata=None):
        tx_id = f"TX-{len(transactions) + 1}"
        _trail_row(transactions, nft, tx_id, customer_id, tx_type, amount, metadata or {},
                   f"2026-12-20T09:00:{len(transactions):02d}")
        return transactions[tx_id]

    service = UnifiedBalanceService({}, {}, transactions, nft, record, None,
                                    algo_trading_service=_OrderList(orders))
    service.algo_trading_balances = balances
    return service, transactions, nft


def test_the_algo_recorder_keeps_the_order_status_the_order_list_holds():
    """After a restart the order list is empty, so the row is the only record of what the order did."""
    import copy
    from services.algo_trading_service import OrderStatus
    from services.unified_balance_service import ALGO_ORDER_STAMP_FIELDS

    owner = "CUST-STAMP-1"
    order = {"order_id": "ORD-STAMP-1", "account_id": "SAV-9", "symbol": "BTC", "side": "buy",
             "quantity": 0.4, "price": 100.0, "pnl": 0.0}
    orders = {"ORD-STAMP-1": dict(order, status=OrderStatus.EXECUTED, executed_at="2026-12-20T08:59:59")}
    balances = {owner: {"available": 500.0, "in_positions": 0.0, "total_pnl": 0.0}}
    service, transactions, nft = _recorder(orders, balances)

    # The order is on the list as executed: the row keeps that, and the savings account.
    assert service.record_algo_trade(owner, dict(order, status="executed"))["success"] is True
    (row,) = transactions.values()
    kept = {name: row["metadata"].get(name) for name in ALGO_ORDER_STAMP_FIELDS}
    assert kept == {"order_status": "executed", "account_id": "SAV-9", "order_status_source": "order_list",
                    "order_executed_at": "2026-12-20T08:59:59"}
    assert row["metadata"]["balance_updated"] is True
    assert nft[row["nft_token_id"]]["metadata"] == row["metadata"]  # the seal covers what the row kept
    assert balances[owner] == {"available": 460.0, "in_positions": 40.0, "total_pnl": 0.0}

    before = copy.deepcopy((transactions, nft, balances))
    # The list says the order was not executed. What the caller says does not matter.
    orders["ORD-STAMP-2"] = dict(order, order_id="ORD-STAMP-2", status=OrderStatus.FAILED)
    for sent in ({"status": "executed"}, {}, {"order_status": "executed", "order_status_source": "order_list"}):
        with pytest.raises(ValueError, match=r"ORD-STAMP-2 was not executed \(failed\)"):
            service.record_algo_trade(owner, dict(order, order_id="ORD-STAMP-2", **sent))
    # Neither a buy nor a sell: the recorder used to move the balance as a sale.
    for side in ("hold", "BUY ME", "short"):
        with pytest.raises(ValueError, match="neither a buy nor a sell"):
            service.record_algo_trade(owner, dict(order, side=side))
    # The list holds the id as executed, for an order with other figures.
    orders["ORD-STAMP-4"] = dict(order, order_id="ORD-STAMP-4", status=OrderStatus.EXECUTED)
    for other in ({"symbol": "ETH"}, {"side": "sell"}, {"quantity": 4.0}):
        with pytest.raises(ValueError, match="ORD-STAMP-4 on the order list is a different order"):
            service.record_algo_trade(owner, dict(order, order_id="ORD-STAMP-4", **other))
    assert copy.deepcopy((transactions, nft, balances)) == before

    # Not on the list: recorded as before, and the row keeps no status, whatever the caller sent.
    assert service.record_algo_trade(owner, dict(order, order_id="ORD-STAMP-3", status="executed",
                                                 order_status="executed", order_status_source="order_list",
                                                 account_id="SAV-9"))["success"] is True
    # A side that is not lowercase is recorded as the side it is.
    assert service.record_algo_trade(owner, dict(order, order_id="ORD-STAMP-5", side=" BUY "))["success"] is True
    for row in list(transactions.values())[1:]:
        assert not set(ALGO_ORDER_STAMP_FIELDS) & set(row["metadata"]), row
        assert (row["type"], row["metadata"]["side"]) == ("algo_trade_buy", "buy")
    assert balances[owner] == {"available": 380.0, "in_positions": 120.0, "total_pnl": 0.0}


def test_the_algo_order_trail_confirms_an_order_from_the_status_its_sealed_row_kept():
    import copy
    from services.unified_balance_service import algo_order_trail

    owner = "CUST-TRAIL-KEPT"
    transactions, nft = {}, {}
    day = "2026-12-20T10:00:0"
    done = _kept_status()
    _trail_order(transactions, nft, owner, "ORD-KEPT", "buy", 40.0, day + "1", kept=done)
    # Not a status the recorder writes, but read the same way if a row has it.
    _trail_order(transactions, nft, owner, "ORD-KEPT-FAILED", "buy", 60.0, day + "2", kept=_kept_status("failed"))
    # A status that did not come from the order list.
    _trail_order(transactions, nft, owner, "ORD-SAID", "buy", 10.0, day + "3",
                 kept=_kept_status(source="caller"))
    # A status put on the row after it was sealed.
    _trail_order(transactions, nft, owner, "ORD-LATER", "buy", 11.0, day + "4", manual=False)
    transactions["TX-T-ORD-LATER"]["metadata"].update(done)
    # A status on a row whose seal is the older kind, which does not cover the metadata.
    _trail_order(transactions, nft, owner, "ORD-OLD-SEAL", "buy", 12.0, day + "5", manual=False, kept=done)
    old = nft[transactions["TX-T-ORD-OLD-SEAL"]["nft_token_id"]]
    old.pop("integrity_version")
    from services.nft_ledger import legacy_verification_hash
    old["verification_hash"] = legacy_verification_hash(old)
    # A status on a row whose seal is broken.
    _trail_order(transactions, nft, owner, "ORD-BROKEN", "buy", 13.0, day + "6", manual=False, kept=done)
    nft[transactions["TX-T-ORD-BROKEN"]["nft_token_id"]]["metadata"]["order_status"] = "failed"
    # Two rows of one order that kept different statuses.
    _trail_order(transactions, nft, owner, "ORD-TWO", "buy", 14.0, day + "7", trade=False, kept=done)
    _trail_order(transactions, nft, owner, "ORD-TWO", "buy", 14.0, day + "7", manual=False,
                 kept=_kept_status("failed"))
    # A row from before rows kept a status.
    _trail_order(transactions, nft, owner, "ORD-BEFORE", "buy", 15.0, day + "8", moved=None)
    balances = {owner: {"available": 325.0, "in_positions": 175.0, "total_pnl": 0.0}}

    # After a restart: an empty order list, and no order list at all.
    for orders in ({}, None):
        books = (transactions, nft, balances, orders)
        before = copy.deepcopy(books)
        trail = algo_order_trail(*books, customer_id=owner)
        assert copy.deepcopy(books) == before
        by_order = {item["order_id"]: item for item in trail["items"]}
        assert {key: (item["class"], item["evidence"]["reason"]) for key, item in by_order.items()} == {
            "ORD-KEPT": ("filled", "row_status"),
            "ORD-KEPT-FAILED": ("failed_order", "row_status"),
            "ORD-SAID": ("unconfirmed", "status_not_from_order_list"),
            "ORD-LATER": ("unconfirmed", "status_not_sealed"),
            "ORD-OLD-SEAL": ("unconfirmed", "status_not_sealed"),
            "ORD-BROKEN": ("unconfirmed", "status_not_sealed"),
            "ORD-TWO": ("unconfirmed", "row_statuses_differ"),
            "ORD-BEFORE": ("unconfirmed", "order_not_on_hand"),
        }
        assert by_order["ORD-KEPT"]["evidence"] == {
            "order_on_hand": False, "reason": "row_status", "order_status": "executed", "account_id": "SAV-1",
            "order_executed_at": "2026-12-15T10:00:00"}
        assert [row["order_status"] for row in by_order["ORD-KEPT"]["rows"]] == ["executed", "executed"]
        assert [row["order_status"] for row in by_order["ORD-LATER"]["rows"]] == [None]
        assert [row["seal"]["reason"] for row in by_order["ORD-OLD-SEAL"]["rows"]] == ["legacy"]
        assert by_order["ORD-BROKEN"]["flags"] == ["broken_seal"]
        assert trail["summary"]["by_class"]["filled"]["orders"] == 1
        assert trail["evidence"]["orders_on_hand"] == 0
        # The order that was not executed is taken out of the stored balance, as a figure only.
        (customer,) = trail["customers"]
        assert customer["without_failed_orders"] == {"available": 385.0, "in_positions": 115.0, "total_pnl": 0.0}

    # The order list, when it holds the order, is still what classes it.
    orders = {
        "ORD-KEPT": {"order_id": "ORD-KEPT", "account_id": "SAV-2", "symbol": "BTC", "side": "buy",
                     "quantity": 0.4, "status": "failed", "failure_reason": "Insufficient funds"},
        "ORD-SAID": {"order_id": "ORD-SAID", "account_id": "SAV-1", "symbol": "BTC", "side": "buy",
                     "quantity": 0.1, "status": "executed"},
    }
    trail = algo_order_trail(transactions, nft, balances, orders, customer_id=owner)
    by_order = {item["order_id"]: item for item in trail["items"]}
    assert by_order["ORD-KEPT"]["class"] == "failed_order"
    assert by_order["ORD-KEPT"]["evidence"]["reason"] == "order_on_hand"
    assert by_order["ORD-KEPT"]["flags"] == ["row_status_differs_from_order_list"]
    assert (by_order["ORD-SAID"]["class"], by_order["ORD-SAID"]["flags"]) == (
        "filled", ["status_not_from_order_list"])
    assert by_order["ORD-KEPT-FAILED"]["evidence"]["reason"] == "row_status"


def test_the_algo_order_trail_counts_a_balance_move_only_when_the_row_records_it():
    """A row moved the balance only if the customer had an algo balance then, and only as the writer read its side."""
    import copy
    from services.unified_balance_service import algo_order_trail

    owner, other = "CUST-TRAIL-MOVE", "CUST-TRAIL-MOVE-2"
    transactions, nft, orders = {}, {}, {}
    day = "2026-12-10T10:00:0"
    nothing = {"available": 0.0, "in_positions": 0.0, "total_pnl": 0.0}

    def held(order, status="failed"):
        orders[order["order_id"]] = dict(order, status=status, failure_reason="Insufficient funds")

    # The row records that the balance was moved, and that it was not.
    held(_trail_order(transactions, nft, owner, "ORD-MOVED", "buy", 100.0, day + "1", manual=False, moved=True))
    held(_trail_order(transactions, nft, owner, "ORD-NOT-MOVED", "buy", 200.0, day + "2", manual=False, moved=False))
    # A row from before rows recorded it, whatever its time and whatever the balance looks like now.
    held(_trail_order(transactions, nft, owner, "ORD-OPEN", "buy", 50.0, day + "3", manual=False, moved=None))
    held(_trail_order(transactions, nft, owner, "ORD-OPEN-SELL", "sell", 30.0, day + "4", manual=False, moved=None,
                      pnl=5.0))
    # A side written in capitals, from when only the exact side "buy" was a buy: it was booked as a sale.
    capitals = _trail_order(transactions, nft, owner, "ORD-CAPITALS", "BUY", 20.0, day + "5", manual=False,
                            moved=None, pnl=2.0)
    assert transactions["TX-T-ORD-CAPITALS"]["type"] == "algo_trade_BUY"
    held(capitals)
    held(_trail_order(transactions, nft, other, "ORD-OTHER-OPEN", "buy", 9.0, day + "6", manual=False, moved=None))
    balances = {owner: {"available": 1000.0, "in_positions": 0.0, "total_pnl": 0.0, "created_at": day + "0"}}
    books = (transactions, nft, balances, orders)
    before = copy.deepcopy(books)

    trail = algo_order_trail(*books)
    assert copy.deepcopy(books) == before
    by_order = {item["order_id"]: item for item in trail["items"]}
    assert {item["class"] for item in trail["items"]} == {"failed_order"}

    assert by_order["ORD-MOVED"]["balance_move"] == {"available": -100.0, "in_positions": 100.0, "total_pnl": 0.0}
    assert by_order["ORD-MOVED"]["flags"] == [] and by_order["ORD-MOVED"]["rows"][0]["balance_updated"] is True
    assert by_order["ORD-NOT-MOVED"]["balance_move"] == nothing
    assert by_order["ORD-NOT-MOVED"]["move_not_recorded"] == dict(nothing, rows=0)
    assert by_order["ORD-NOT-MOVED"]["flags"] == ["balance_not_updated"]
    assert by_order["ORD-NOT-MOVED"]["rows"][0]["balance_updated"] is False

    for order_id, would_move in (
        ("ORD-OPEN", {"available": -50.0, "in_positions": 50.0, "total_pnl": 0.0}),
        ("ORD-OPEN-SELL", {"available": 35.0, "in_positions": -30.0, "total_pnl": 5.0}),
        # Booked as a sale: value and P&L into available, value out of positions.
        ("ORD-CAPITALS", {"available": 22.0, "in_positions": -20.0, "total_pnl": 2.0}),
    ):
        item = by_order[order_id]
        assert item["balance_move"] == nothing, order_id
        assert item["move_not_recorded"] == dict(would_move, rows=1), order_id
        assert item["rows"][0]["balance_updated"] is None
        assert "balance_move_not_recorded" in item["flags"]
    assert by_order["ORD-CAPITALS"]["side"] == "buy"
    assert by_order["ORD-CAPITALS"]["flags"] == ["side_not_lowercase", "balance_move_not_recorded"]
    assert by_order["ORD-CAPITALS"]["evidence"]["order_on_hand"] is True

    failed = trail["summary"]["by_class"]["failed_order"]
    assert (failed["available"], failed["in_positions"], failed["total_pnl"]) == (-100.0, 100.0, 0.0)
    assert failed["move_not_recorded"] == {"rows": 4, "available": -2.0, "in_positions": 9.0, "total_pnl": 7.0}
    assert trail["summary"]["rows_move_not_recorded"] == 4
    mine, theirs = trail["customers"]
    # No figure is given as fact while a row leaves the move open; the conditional one is named as such.
    assert mine["without_failed_orders"] is None
    assert mine["without_failed_orders_if_rows_moved"] == {
        "available": 1093.0, "in_positions": -100.0, "total_pnl": -7.0}
    assert (theirs["stored_balance"], theirs["without_failed_orders"],
            theirs["without_failed_orders_if_rows_moved"]) == (None, None, None)


def test_a_trade_row_keeps_the_order_status_so_the_order_stays_confirmed_after_a_restart():
    """An order that is no longer on the order list is still confirmed by the rows it left."""
    import web_portal.server as portal
    from services.algo_trading_service import get_algo_trading_service, get_profit_engine

    _keep_injected_portal_state()
    if not portal.unified_balance_enabled:
        pytest.skip("unified balance service is off")
    owner = "CUST-STAMP-HTTP"
    balances = portal.unified_balance_service.algo_trading_balances
    balances[owner] = {"available": 500.0, "in_positions": 0, "total_pnl": 0}
    account = portal.portfolio_service.create_savings_account(owner, "POL-STAMP-HTTP", 0.0)
    account.balance = 200.0
    orders = get_algo_trading_service().orders
    orders_before = set(orders)
    engine = get_profit_engine()
    history_before = len(engine.trade_history) if engine else 0
    as_admin = _trade_session(portal, "phins_stamp_admin", "admin")
    trade = {"account_id": account.account_id, "customer_id": owner, "symbol": "BTC", "amount": 40.0}

    def mine():
        return [row for row in portal.TRANSACTION_LEDGER.values() if row.get("customer_id") == owner]

    try:
        # A side that is neither is refused before an order exists.
        for side in ("hold", "buy;sell"):
            status, body = _post_json("/api/algo/trade", dict(trade, side=side))
            assert (status, body) == (400, {"error": "side must be buy or sell"})
        assert set(orders) == orders_before and mine() == [] and account.balance == 200.0
        assert balances[owner] == {"available": 500.0, "in_positions": 0, "total_pnl": 0}

        # A side in capitals used to buy on the savings account and book a sale on the algo balance.
        status, body = _post_json("/api/algo/trade", dict(trade, side="BUY"))
        assert status == 200 and body["success"] is True, body
        order = body["order"]
        assert (order["status"], order["side"]) == ("executed", "buy")
        assert account.balance == pytest.approx(160.0) and [asset.symbol for asset in account.assets] == ["BTC"]
        assert balances[owner] == {"available": 460.0, "in_positions": 40.0, "total_pnl": 0}

        # Both rows keep the status and the savings account from the order list, under a seal that covers them.
        rows = {row["type"]: row for row in mine()}
        assert set(rows) == {"algo_manual_trade", "algo_trade_buy"}
        for row in rows.values():
            metadata = row["metadata"]
            assert (metadata["order_id"], metadata["side"]) == (order["order_id"], "buy")
            assert (metadata["order_status"], metadata["order_status_source"], metadata["account_id"]) == (
                "executed", "order_list", account.account_id)
            assert metadata["order_executed_at"] == orders[order["order_id"]].executed_at
            token = portal.NFT_LEDGER[row["nft_token_id"]]
            assert verify_token(token)["reason"] == "ok" and token["metadata"] == metadata
        assert rows["algo_trade_buy"]["metadata"]["balance_updated"] is True

        path = f"/api/admin/cashflow/algo-order-trail?customer_id={owner}"
        status, body = _get_json(path, as_admin)
        (item,) = body["items"]
        assert (item["class"], item["evidence"]["reason"], item["flags"]) == ("filled", "order_on_hand", [])

        # The order is gone from the order list. The rows still say what it did.
        held = orders.pop(order["order_id"])
        status, body = _get_json(path, as_admin)
        assert status == 200, body
        (item,) = body["items"]
        assert item["class"] == "filled" and item["flags"] == []
        assert item["evidence"] == {
            "order_on_hand": False, "reason": "row_status", "order_status": "executed",
            "account_id": account.account_id, "order_executed_at": held.executed_at}
        assert item["balance_move"] == {"available": -40.0, "in_positions": 40.0, "total_pnl": 0.0}
        assert body["summary"]["by_class"]["unconfirmed"]["orders"] == 0

        # A status changed on the row afterwards is not taken: the seal no longer matches.
        rows["algo_trade_buy"]["metadata"]["order_status"] = "failed"
        if portal.TRANSACTION_LEDGER.get(rows["algo_trade_buy"]["id"], {}).get("metadata", {}).get(
                "order_status") == "failed":
            status, body = _get_json(path, as_admin)
            (item,) = body["items"]
            assert (item["class"], item["evidence"]["reason"]) == ("unconfirmed", "status_not_sealed")
    finally:
        portal.SESSIONS.pop("phins_stamp_admin", None)
        _drop_algo_test_rows(portal, engine, owner, account, balances, orders, orders_before, history_before)


def test_an_algo_order_is_a_buy_or_a_sell_and_nothing_else():
    """``execute_order`` sells whatever is not exactly ``buy``, so the side is settled before an order exists."""
    import web_portal.server as portal  # noqa: F401  (wires the algo service to the savings accounts)
    from services.algo_trading_service import OrderType, get_algo_trading_service

    _keep_injected_portal_state()
    algo = get_algo_trading_service()
    orders_before = set(algo.orders)
    try:
        for side in ("hold", "", None, "buy or sell"):
            with pytest.raises(ValueError, match="side must be buy or sell"):
                algo.create_order(account_id="SAV-NOT-THERE", symbol="BTC", side=side, amount=10.0,
                                  order_type=OrderType.MARKET)
        assert set(algo.orders) == orders_before
        for sent, kept in ((" BUY ", "buy"), ("Sell", "sell")):
            order = algo.create_order(account_id="SAV-NOT-THERE", symbol="BTC", side=sent, amount=10.0,
                                      order_type=OrderType.MARKET)
            assert (order.side, order.status, order.failure_reason) == (kept, "failed", "Account not found")
    finally:
        for order_id in set(algo.orders) - orders_before:
            algo.orders.pop(order_id, None)


def test_the_algo_recorder_writes_one_balance_row_for_an_order_and_moves_the_balance_only_with_its_row():
    import copy
    from services.algo_trading_service import OrderStatus
    from services.unified_balance_service import (
        AlgoOrderAlreadyRecorded, AlgoOrderListUnavailable, AlgoOrderNotListed,
    )

    owner, start = "CUST-ONCE-1", {"available": 500.0, "in_positions": 200.0, "total_pnl": 0.0}
    sale = {"order_id": "ORD-ONCE-1", "account_id": "SAV-ONCE", "symbol": "BTC", "side": "sell",
            "quantity": 0.5, "price": 100.0, "pnl": 7.0, "status": OrderStatus.EXECUTED}
    orders = {"ORD-ONCE-1": dict(sale), "ORD-ONCE-2": dict(sale, order_id="ORD-ONCE-2", account_id=owner),
              "ORD-ONCE-3": dict(sale, order_id="ORD-ONCE-3", account_id="SAV-ELSE"),
              "ORD-ONCE-4": dict(sale, order_id="ORD-ONCE-4", status=OrderStatus.FAILED)}
    balances = {owner: dict(start)}
    service, transactions, nft = _recorder(orders, balances)
    holders = {"SAV-ONCE": owner, "SAV-ELSE": "CUST-ONCE-2"}

    # The row could not be written: the balance was not moved, so there is nothing to take back.
    write = service.record_transaction

    def no_row(**kwargs):
        raise RuntimeError("the ledger is not answering")

    service.record_transaction = no_row
    with pytest.raises(RuntimeError, match="not answering"):
        service.record_listed_algo_order(owner, "ORD-ONCE-1", holders.get)
    assert (balances[owner], transactions, nft) == (start, {}, {})

    # Another writer changed the balance while the row was being written. Whatever it read before it
    # wrote, its figure stays as it left it: this order adds nothing and takes nothing away.
    def other_writer_then_no_row(**kwargs):
        balances[owner]["available"] = 800.0
        balances[owner]["in_positions"] += 25.0
        raise RuntimeError("the ledger is not answering")

    service.record_transaction = other_writer_then_no_row
    with pytest.raises(RuntimeError, match="not answering"):
        service.record_listed_algo_order(owner, "ORD-ONCE-1", holders.get)
    assert (balances[owner], transactions, nft) == (dict(start, available=800.0, in_positions=225.0), {}, {})
    balances[owner] = dict(start)

    # The customer's algo balance is held for the row and the move, so a transfer to it waits.
    # Another customer's balance is not held.
    import threading
    from services.savings_pipeline_service import algo_credit_lock

    def lock_is_free(customer):
        found = []

        def attempt():
            lock = algo_credit_lock(customer)
            free = lock.acquire(timeout=0.2)
            if free:
                lock.release()
            found.append(free)

        asker = threading.Thread(target=attempt)
        asker.start()
        asker.join()
        return found[0]

    held = []

    def look_then_no_row(**kwargs):
        held.extend([lock_is_free(owner), lock_is_free("CUST-ONCE-2")])
        raise RuntimeError("the ledger is not answering")

    service.record_transaction = look_then_no_row
    with pytest.raises(RuntimeError, match="not answering"):
        service.record_listed_algo_order(owner, "ORD-ONCE-1", holders.get)
    assert held == [False, True] and lock_is_free(owner) is True
    assert (balances[owner], transactions, nft) == (start, {}, {})

    # A balance record this order cannot move is refused before anything is written.
    service.record_transaction = write
    for broken, error, said in (({"available": 500.0, "in_positions": 200.0}, KeyError, "total_pnl"),
                                (dict(start, available="500"), TypeError, "available is not a number"),
                                (dict(start, in_positions=None), TypeError, "in_positions is not a number"),
                                (dict(start, total_pnl=True), TypeError, "total_pnl is not a number")):
        balances[owner] = dict(broken)
        with pytest.raises(error, match=said):
            service.record_listed_algo_order(owner, "ORD-ONCE-1", holders.get)
        assert (balances[owner], transactions, nft) == (broken, {}, {})
    balances[owner] = dict(start)

    # The row was written and the writer failed after it: the row says the balance moved, and it did.
    def row_then_error(**kwargs):
        write(**kwargs)
        raise RuntimeError("the save after the row failed")

    service.record_transaction = row_then_error
    with pytest.raises(RuntimeError, match="after the row failed"):
        service.record_listed_algo_order(owner, "ORD-ONCE-1", holders.get)
    service.record_transaction = write
    moved = {"available": 557.0, "in_positions": 150.0, "total_pnl": 7.0}
    (row,) = transactions.values()
    assert balances[owner] == moved and row["metadata"]["balance_updated"] is True
    assert service.algo_trade_rows("ORD-ONCE-1") == [row["id"]]

    # One order, one balance row, by either door.
    before = copy.deepcopy((transactions, nft, balances))
    with pytest.raises(AlgoOrderAlreadyRecorded, match="ORD-ONCE-1 already has its balance row"):
        service.record_listed_algo_order(owner, "ORD-ONCE-1", holders.get)
    with pytest.raises(AlgoOrderAlreadyRecorded):
        service.record_algo_trade(owner, dict(sale, status="executed"))
    # Not on the list, on it for an account somebody else holds, or no owner lookup for a savings account.
    for order_id, lookup in (("ORD-NOT-THERE", holders.get), ("ORD-ONCE-3", holders.get), ("ORD-ONCE-1", None),
                             ("", holders.get), (None, holders.get), (["ORD-ONCE-2"], holders.get)):
        with pytest.raises(AlgoOrderNotListed, match="is not on the order list for this customer"):
            service.record_listed_algo_order(owner, order_id, lookup)
    with pytest.raises(AlgoOrderNotListed):
        service.record_listed_algo_order("CUST-ONCE-2", "ORD-ONCE-1", holders.get)
    with pytest.raises(ValueError, match=r"ORD-ONCE-4 was not executed \(failed\)"):
        service.record_listed_algo_order(owner, "ORD-ONCE-4", holders.get)
    assert copy.deepcopy((transactions, nft, balances)) == before

    # An order placed on the customer id itself needs no account lookup. Its figures are the list's.
    assert service.record_listed_algo_order(owner, "ORD-ONCE-2")["success"] is True
    second = list(transactions.values())[1]
    assert (second["type"], second["amount"], second["metadata"]["pnl"]) == ("algo_trade_sell", 50.0, 7.0)
    assert second["metadata"]["order_status"] == "executed" and second["metadata"]["account_id"] == owner
    assert balances[owner] == {"available": 614.0, "in_positions": 100.0, "total_pnl": 14.0}

    # Requests for one order that arrive together: the first writes the row, the rest find it.
    import threading
    import time

    orders["ORD-ONCE-5"] = dict(sale, order_id="ORD-ONCE-5", account_id=owner)

    def slow_row(**kwargs):
        time.sleep(0.05)
        return write(**kwargs)

    service.record_transaction = slow_row
    outcomes = []

    def ask():
        try:
            outcomes.append(service.record_listed_algo_order(owner, "ORD-ONCE-5")["success"])
        except AlgoOrderAlreadyRecorded:
            outcomes.append("already recorded")

    callers = [threading.Thread(target=ask) for _ in range(6)]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join()
    service.record_transaction = write
    assert sorted(outcomes, key=str) == [True] + ["already recorded"] * 5
    assert len(service.algo_trade_rows("ORD-ONCE-5")) == 1 and len(transactions) == 3
    assert balances[owner] == {"available": 671.0, "in_positions": 50.0, "total_pnl": 21.0}

    # No order list at all is not the same answer as an order that is not on it.
    service.algo_trading_service = None
    with pytest.raises(AlgoOrderListUnavailable):
        service.record_listed_algo_order(owner, "ORD-ONCE-2")


def test_the_algo_recorder_moves_the_balance_record_the_books_hold_after_the_row_is_written():
    """Writing the row can replace the customer's balance record. The move goes onto the one now held."""
    from services.algo_trading_service import OrderStatus

    owner, start = "CUST-LIVE-1", {"available": 500.0, "in_positions": 200.0, "total_pnl": 0.0}
    sale = {"order_id": "ORD-LIVE-1", "account_id": owner, "symbol": "BTC", "side": "sell",
            "quantity": 0.5, "price": 100.0, "pnl": 7.0, "status": OrderStatus.EXECUTED}
    buy = dict(sale, order_id="ORD-LIVE-2", side="buy", pnl=0.0)
    balances = {owner: dict(start)}
    service, transactions, _nft = _recorder({"ORD-LIVE-1": dict(sale), "ORD-LIVE-2": dict(buy)}, balances)
    write, read_before = service.record_transaction, balances[owner]

    def row_and_a_new_record(**kwargs):
        balances[owner] = {"available": 900.0, "in_positions": 300.0, "total_pnl": 1.0}
        return write(**kwargs)

    service.record_transaction = row_and_a_new_record
    assert service.record_listed_algo_order(owner, "ORD-LIVE-1")["success"] is True
    assert read_before == start and balances[owner] is not read_before
    assert balances[owner] == {"available": 957.0, "in_positions": 250.0, "total_pnl": 8.0}

    # The record is gone when the row comes back: the one that was read takes the move and is put back.
    def row_and_no_record(**kwargs):
        balances.pop(owner)
        return write(**kwargs)

    read_before = balances[owner]
    service.record_transaction = row_and_no_record
    assert service.record_listed_algo_order(owner, "ORD-LIVE-2")["success"] is True
    assert balances[owner] is read_before
    assert balances[owner] == {"available": 907.0, "in_positions": 300.0, "total_pnl": 8.0}
    assert [row["metadata"]["balance_updated"] for row in transactions.values()] == [True, True]

    # A customer with no algo balance gets the row and no balance record.
    service.record_transaction = write
    assert service.record_algo_trade("CUST-LIVE-2", dict(sale, order_id="ORD-LIVE-3", status="executed"))["success"]
    assert set(balances) == {owner} and list(transactions.values())[-1]["metadata"]["balance_updated"] is False


def test_an_account_reset_waits_for_a_trade_that_has_its_row_and_not_yet_its_balance_move(monkeypatch):
    """The reset reads and replaces the algo balance under the customer's algo lock, the one a trade holds."""
    import threading
    import web_portal.server as portal
    from services.algo_trading_service import OrderStatus, OrderType, TradeOrder

    _keep_injected_portal_state()
    if not portal.unified_balance_enabled:
        pytest.skip("unified balance service is off")
    owner, order_id = "CUST-RESET-TRADE-1", "ORD-RESET-TRADE-1"
    service = portal.unified_balance_service
    start = {"available": 500.0, "in_positions": 200.0, "total_pnl": 0.0}
    portal.CUSTOMERS[owner] = {"id": owner, "name": "Reset Trade"}
    monkeypatch.setitem(service.algo_trading_balances, owner, dict(start))
    monkeypatch.setitem(service.algo_trading_service.orders, order_id, TradeOrder(
        order_id=order_id, account_id=owner, symbol="BTC", order_type=OrderType.MARKET, side="sell",
        quantity=0.5, price=100.0, status=OrderStatus.EXECUTED, pnl=7.0, executed_at="2026-12-21T09:00:00"))
    as_admin = _trade_session(portal, "phins_reset_trade_admin", "admin")

    write, in_row, release, outcome = service.record_transaction, threading.Event(), threading.Event(), {}

    def row_that_waits(**kwargs):
        in_row.set()
        release.wait(15)
        return write(**kwargs)

    monkeypatch.setattr(service, "record_transaction", row_that_waits)
    trade = threading.Thread(target=lambda: outcome.update(trade=service.record_listed_algo_order(owner, order_id)))
    reset = threading.Thread(target=lambda: outcome.update(
        reset=_post_json("/api/admin/reset-customer-account", {"customer_id": owner}, as_admin)))
    try:
        trade.start()
        assert in_row.wait(10)
        reset.start()
        reset.join(1.5)
        # The trade's row is being written and its move has not landed. The reset has not read the balance.
        assert reset.is_alive() and service.algo_trading_balances[owner] == start
    finally:
        release.set()
        trade.join(20)
        if reset.ident:
            reset.join(20)
    assert not trade.is_alive() and not reset.is_alive()

    assert outcome["trade"]["success"] is True
    status, body = outcome["reset"]
    assert status == 200 and body["algo_reset"] is True
    assert service.algo_trading_balances[owner] == {"available": 0, "in_positions": 0, "total_pnl": 0}
    rows = [row for row in portal.TRANSACTION_LEDGER.values() if row.get("customer_id") == owner]
    resets = [row for row in rows if row["type"] == "algo_reset"]
    # The sale put 57.00 into available and took 50.00 out of positions before the reset counted them.
    assert [(row["amount"], row["metadata"]["old_available"], row["metadata"]["old_positions"]) for row in resets] \
        == [(-707.0, 557.0, 150.0)]
    trades = [row for row in rows if (row.get("metadata") or {}).get("order_id") == order_id]
    assert [row["metadata"]["balance_updated"] for row in trades] == [True]


def test_two_orders_made_in_the_same_second_do_not_share_an_id_and_each_gets_its_balance_row(monkeypatch):
    """An order id is a second and a four-digit draw. The same draw in the same second is not given out twice."""
    import datetime as real_datetime
    import services.algo_trading_service as algo_module
    from services.algo_trading_service import AlgoTradingService
    from services.investment_portfolio_service import InvestmentPortfolioService

    class OneSecond(real_datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 21, 9, 30, 0)

    monkeypatch.setattr(algo_module, "datetime", OneSecond)
    monkeypatch.setattr(algo_module.random, "randint", lambda low, high: 4321)
    savings = InvestmentPortfolioService()
    algo = AlgoTradingService(savings)
    owner = "CUST-SAMEID-1"
    account = savings.create_savings_account(owner, "POL-SAMEID-1", 0.0)
    account.balance = 1000.0
    quote = {"ok": True, "symbol": "BTC", "price": 50.0, "date": "2026-12-21", "time": "09:30:00",
             "quoted_at": "2026-12-21T09:30:00+00:00", "as_of": "2026-12-21T09:30:01+00:00",
             "source": "test", "asset_class": "crypto"}
    placed = [algo.create_order(account.account_id, "BTC", "buy", amount, quote=quote) for amount in (100.0, 50.0, 25.0)]
    base = "ORD-20261221093000-4321"
    assert [order.order_id for order in placed] == [base, base + "-2", base + "-3"]
    assert list(algo.orders) == [base, base + "-2", base + "-3"]
    assert [algo.orders[order.order_id] is order for order in placed] == [True, True, True]
    assert [order.status.value for order in placed] == ["executed"] * 3

    # Each order gets its own balance row, so each one's move is on the algo balance.
    from services.unified_balance_service import UnifiedBalanceService
    transactions, nft = {}, {}

    def record(customer_id, tx_type, amount, description, metadata=None):
        tx_id = f"TX-{len(transactions) + 1}"
        _trail_row(transactions, nft, tx_id, customer_id, tx_type, amount, metadata or {},
                   f"2026-12-21T09:30:{len(transactions):02d}")
        return transactions[tx_id]

    service = UnifiedBalanceService({}, {}, transactions, nft, record, None, algo_trading_service=algo)
    service.algo_trading_balances = {owner: {"available": 500.0, "in_positions": 0.0, "total_pnl": 0.0}}
    for order in placed:
        assert service.record_listed_algo_order(owner, order.order_id, {account.account_id: owner}.get)["success"] is True
    assert [row["metadata"]["order_id"] for row in transactions.values()] == [base, base + "-2", base + "-3"]
    assert service.algo_trading_balances[owner] == {"available": 325.0, "in_positions": 175.0, "total_pnl": 0.0}

    # Orders made at the same moment on several threads still get an id each: the id is chosen and
    # the order is listed in one step, however long the order takes to make.
    import threading
    import time
    make_order = algo_module.TradeOrder

    def slow_order(**fields):
        time.sleep(0.01)
        return make_order(**fields)

    monkeypatch.setattr(algo_module, "TradeOrder", slow_order)
    made = []

    def place():
        made.append(algo.create_order(account.account_id, "BTC", "buy", 1.0, quote=quote).order_id)

    callers = [threading.Thread(target=place) for _ in range(12)]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join()
    assert len(set(made)) == 12 and len(algo.orders) == 15 and set(made) <= set(algo.orders)


def test_the_algo_recorder_route_is_the_owners_and_reads_the_figures_from_the_order_list(monkeypatch):
    import copy
    import web_portal.server as portal
    from services.algo_trading_service import OrderStatus, OrderType, TradeOrder

    _keep_injected_portal_state()
    if not portal.unified_balance_enabled:
        pytest.skip("unified balance service is off")
    path = "/api/balance/record-algo-trade"
    owner, other = "CUST-RECORD-1", "CUST-RECORD-2"
    service = portal.unified_balance_service
    orders = service.algo_trading_service.orders
    start = {"available": 500.0, "in_positions": 200.0, "total_pnl": 0.0}
    service.algo_trading_balances[owner] = dict(start)
    service.algo_trading_balances[other] = dict(start)
    account = portal.portfolio_service.create_savings_account(owner, "POL-RECORD-1", 0.0)

    def listed(order_id, account_id, status=OrderStatus.EXECUTED, side="sell", pnl=7.0):
        monkeypatch.setitem(orders, order_id, TradeOrder(
            order_id=order_id, account_id=account_id, symbol="BTC", order_type=OrderType.MARKET, side=side,
            quantity=0.5, price=100.0, status=status, pnl=pnl, executed_at="2026-12-21T09:00:00"))

    listed("ORD-RECORD-SALE", owner)
    listed("ORD-RECORD-SAVINGS", account.account_id, side="buy", pnl=0.0)
    listed("ORD-RECORD-FAILED", owner, status=OrderStatus.FAILED)
    listed("ORD-RECORD-OTHER", other)
    # What a caller used to be able to dictate. None of it is read.
    lie = {"order_id": "ORD-RECORD-SALE", "symbol": "ETH", "side": "buy", "quantity": 5000.0, "price": 1000000.0,
           "pnl": 1000000.0, "status": "executed", "account_id": other}

    as_owner = _trade_session(portal, "phins_record_owner", "customer", owner)
    as_other = _trade_session(portal, "phins_record_other", "customer", other)
    as_blank = _trade_session(portal, "phins_record_blank", "customer")
    as_admin = _trade_session(portal, "phins_record_admin", "admin")
    as_agent = _trade_session(portal, "phins_record_agent", "agent")

    def books():
        return copy.deepcopy((
            sorted((key, row) for key, row in portal.TRANSACTION_LEDGER.items()
                   if row.get("customer_id") in (owner, other)),
            sorted(key for key, token in portal.NFT_LEDGER.items() if token.get("owner_id") in (owner, other)),
            service.algo_trading_balances[owner], service.algo_trading_balances[other]))

    try:
        before = books()
        assert before[0] == []

        # Signed out, outside test mode: the route used to answer this caller.
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        # No order named. An empty order used to be written as a sealed zero-value row.
        unnamed = ({"customer_id": owner}, {"customer_id": owner, "order_data": {}},
                   {"customer_id": owner, "order": lie}, {"customer_id": owner, "order_data": "ORD-RECORD-SALE"},
                   {"customer_id": owner, "order_id": ["ORD-RECORD-SALE"]})
        named = ({"customer_id": owner, "order_id": "ORD-RECORD-SALE"}, {"customer_id": owner, "order_data": lie})
        # Who is asking is settled before the order is looked at.
        for payload in named + unnamed:
            assert _post_json(path, payload) == (401, {"error": "Unauthorized"}), payload
            # Another customer, a customer session with no customer id, staff, and another role.
            for headers in (as_other, as_blank):
                assert _post_json(path, payload, headers=headers) == (
                    403, {"error": "Access denied - you can only modify your own algo balance"}), payload
            for headers in (as_admin, as_agent):
                assert _post_json(path, payload, headers=headers) == (403, {"error": "Access denied"}), payload

        for payload in unnamed:
            assert _post_json(path, payload, headers=as_owner) == (400, {"error": "order_id required"}), payload
        for payload in ({"order_id": "ORD-RECORD-SALE"}, {"customer_id": ["CUST"], "order_id": "ORD-RECORD-SALE"},
                        ["ORD-RECORD-SALE"]):
            assert _post_json(path, payload, headers=as_owner) == (400, {"error": "customer_id required"}), payload

        # Not on the list, and on the list for somebody else, are one answer.
        answers = set()
        for headers, customer_id, order_id in ((as_owner, owner, "ORD-RECORD-NOT-THERE"),
                                               (as_owner, owner, "ORD-RECORD-OTHER"),
                                               (as_other, other, "ORD-RECORD-SALE"),
                                               (as_other, other, "ORD-RECORD-SAVINGS")):
            status, body = _post_json(path, {"customer_id": customer_id, "order_id": order_id}, headers=headers)
            assert status == 404, body
            answers.add(body["error"].replace(order_id, "ORD"))
        assert answers == {"Order ORD is not on the order list for this customer. Nothing was recorded."}

        # The list says it failed. The caller saying otherwise changes nothing.
        status, body = _post_json(path, {"customer_id": owner, "order_data": dict(lie, order_id="ORD-RECORD-FAILED")},
                                  headers=as_owner)
        assert status == 400 and "ORD-RECORD-FAILED was not executed (failed)" in body["error"], body
        assert books() == before

        # The owner's executed order: the row and the move are the list's figures, not the body's.
        status, body = _post_json(path, {"customer_id": owner, "order_data": lie}, headers=as_owner)
        assert status == 200 and body["success"] is True and body["order_id"] == "ORD-RECORD-SALE", body
        row = portal.TRANSACTION_LEDGER[body["transaction"]["id"]]
        assert (row["customer_id"], row["type"], row["amount"]) == (owner, "algo_trade_sell", 50.0)
        kept = {name: row["metadata"][name] for name in (
            "symbol", "side", "quantity", "price", "pnl", "balance_updated", "order_status", "account_id",
            "order_status_source", "order_executed_at")}
        assert kept == {"symbol": "BTC", "side": "sell", "quantity": 0.5, "price": 100.0, "pnl": 7.0,
                        "balance_updated": True, "order_status": "executed", "account_id": owner,
                        "order_status_source": "order_list", "order_executed_at": "2026-12-21T09:00:00"}
        assert portal.NFT_LEDGER[row["nft_token_id"]]["metadata"] == row["metadata"]
        assert service.algo_trading_balances[owner] == {"available": 557.0, "in_positions": 150.0, "total_pnl": 7.0}

        # The same order again: refused, and the balance is not moved a second time.
        recorded = books()
        for payload in ({"customer_id": owner, "order_id": "ORD-RECORD-SALE"}, {"customer_id": owner, "order_data": lie}):
            status, body = _post_json(path, payload, headers=as_owner)
            assert status == 409 and "ORD-RECORD-SALE already has its balance row" in body["error"], body
        assert books() == recorded

        # An order placed on a savings account the owner holds.
        status, body = _post_json(path, {"customer_id": owner, "order_id": "ORD-RECORD-SAVINGS"}, headers=as_owner)
        assert status == 200 and body["transaction"]["type"] == "algo_trade_buy", body
        assert body["transaction"]["metadata"]["account_id"] == account.account_id
        assert service.algo_trading_balances[owner] == {"available": 507.0, "in_positions": 200.0, "total_pnl": 7.0}
        assert service.algo_trading_balances[other] == start
        assert len(books()[0]) == 2
    finally:
        for token in ("phins_record_owner", "phins_record_other", "phins_record_blank", "phins_record_admin",
                      "phins_record_agent"):
            portal.SESSIONS.pop(token, None)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        service.algo_trading_balances.pop(owner, None)
        service.algo_trading_balances.pop(other, None)


# ---------------------------------------------------------------------------
# The order list and the savings accounts are stored, sealed one record each
# ---------------------------------------------------------------------------


def _trading_books():
    from services.algo_trading_service import AlgoTradingService
    from services.investment_portfolio_service import InvestmentPortfolioService

    savings = InvestmentPortfolioService()
    return savings, AlgoTradingService(savings)


def _traded_books():
    """A savings account with a position, and an executed and a failed order on it."""
    import json

    savings, algo = _trading_books()
    account = savings.create_savings_account("CUST-KEPT-1", "POL-KEPT-1", 120.0)
    savings.deposit(account.account_id, 500.0)
    quote = _live_quote("BTC", 50.0)
    bought = algo.create_order(account.account_id, "BTC", "buy", 100.0, quote=quote, signal_id="SIG-1")
    failed = algo.create_order(account.account_id, "BTC", "buy", 5000.0, quote=quote)
    assert (bought.status.value, failed.status.value) == ("executed", "failed")
    # What a restart reads is what a JSON file gave back.
    stored = json.loads(json.dumps({"savings_accounts": savings.export_account_records(),
                                    "algo_orders": algo.export_order_records()}))
    return savings, algo, account, stored


def test_a_savings_account_and_an_algo_order_are_stored_sealed_and_come_back_as_they_were():
    from services.algo_trading_service import ALGO_ORDER_FORMAT, OrderStatus, OrderType
    from services.investment_portfolio_service import SAVINGS_ACCOUNT_FORMAT, RiskProfile

    savings, algo, account, stored = _traded_books()
    assert set(stored["savings_accounts"]) == {account.account_id} and set(stored["algo_orders"]) == set(algo.orders)
    for section, record_format in (("savings_accounts", SAVINGS_ACCOUNT_FORMAT), ("algo_orders", ALGO_ORDER_FORMAT)):
        for entry in stored[section].values():
            assert set(entry) == {"format", "record", "sha256"} and entry["format"] == record_format
            assert len(entry["sha256"]) == 64

    restarted_savings, restarted_algo = _trading_books()
    assert restarted_savings.restore_account_records(stored["savings_accounts"]) == {
        "restored": 1, "kept_live": 0, "withheld": {}}
    assert restarted_algo.restore_order_records(stored["algo_orders"]) == {
        "restored": 2, "kept_live": 0, "withheld": {}}

    # The same account: cash, position, history, and the time it was last written.
    restored = restarted_savings.accounts[account.account_id]
    assert restored == account and restored is not account
    assert restored.updated_at == account.updated_at
    assert (restored.balance, restored.risk_profile) == (400.0, RiskProfile.MODERATE)
    assert [(asset.symbol, asset.quantity, asset.avg_cost) for asset in restored.assets] == [("BTC", 2.0, 50.0)]
    assert restored.assets[0].asset_class is account.assets[0].asset_class
    # The same orders, in the order they were placed, with their status as a status.
    assert list(restarted_algo.orders) == list(algo.orders)
    for order_id, order in algo.orders.items():
        assert restarted_algo.orders[order_id] == order
        assert isinstance(restarted_algo.orders[order_id].status, OrderStatus)
        assert restarted_algo.orders[order_id].order_type is OrderType.MARKET
    assert sorted((order.status.value, order.failure_reason) for order in restarted_algo.orders.values()) == [
        ("executed", ""), ("failed", "Insufficient funds")]

    # Stored again it is the same snapshot, so a restart changes no record.
    assert restarted_savings.export_account_records() == stored["savings_accounts"]
    assert restarted_algo.export_order_records() == stored["algo_orders"]
    # The order list sits on the savings book's lock, so both are read in one step.
    assert restarted_algo.book_lock is restarted_savings.book_lock

    # A record already live is kept: the stored one does not replace it.
    restored.balance = 1.0
    assert restarted_savings.restore_account_records(stored["savings_accounts"]) == {
        "restored": 0, "kept_live": 1, "withheld": {}}
    assert restarted_savings.accounts[account.account_id].balance == 1.0


def test_an_order_is_sealed_again_whenever_one_of_its_values_changes():
    """The seal of an order is kept between saves. It is made again when the order is not the same."""
    from services.algo_trading_service import ALGO_ORDER_FORMAT, OrderStatus
    from services.investment_portfolio_service import open_book_record

    _savings, algo, _account, _stored = _traded_books()
    executed_id, failed_id = list(algo.orders)
    first = algo.export_order_records()
    # A snapshot is a copy: what is done to it does not reach the next one.
    first[executed_id]["record"]["pnl"] = 1000000.0
    first[failed_id]["sha256"] = "0" * 64
    second = algo.export_order_records()
    assert second[executed_id]["record"]["pnl"] == 0.0
    assert all(open_book_record(entry, ALGO_ORDER_FORMAT)[1] == "" for entry in second.values())

    changes = (("pnl", 12.5), ("status", OrderStatus.CANCELLED), ("failure_reason", "taken back"),
               ("filled_quantity", 1), ("filled_quantity", 1.0), ("signal_id", None), ("executed_at", ""))
    seen = {second[executed_id]["sha256"]}
    for name, value in changes:
        setattr(algo.orders[executed_id], name, value)
        exported = algo.export_order_records()
        record, reason = open_book_record(exported[executed_id], ALGO_ORDER_FORMAT)
        assert reason == "" and record[name] == getattr(value, "value", value), name
        assert type(record[name]) is type(getattr(value, "value", value)), name
        assert exported[executed_id]["sha256"] not in seen, name
        seen.add(exported[executed_id]["sha256"])
        # The order that did not change keeps its record.
        assert exported[failed_id] == second[failed_id]

    # A value that can change in place is sealed from the order every time.
    algo.orders[failed_id].signal_id = ["SIG-1"]
    assert algo.export_order_records()[failed_id]["record"]["signal_id"] == ["SIG-1"]
    algo.orders[failed_id].signal_id.append("SIG-2")
    assert algo.export_order_records()[failed_id]["record"]["signal_id"] == ["SIG-1", "SIG-2"]
    # An order taken off the list is not exported from a kept seal.
    del algo.orders[executed_id]
    assert set(algo.export_order_records()) == {failed_id}
    assert set(algo._sealed_orders) <= {failed_id}


def _resealed(entry, **changes):
    from services.investment_portfolio_service import seal_book_record

    return seal_book_record(changes.pop("record_format", entry["format"]), dict(entry["record"], **changes))


_DOES_NOT_RESTORE = "does_not_restore_to_the_stored_record"
_NOT_APPLIED = {
    # A figure changed in the file: the seal no longer matches.
    "a figure was changed": ("checksum_mismatch", lambda entry: dict(
        entry, record=dict(entry["record"], balance=999999.0))),
    "the seal was removed": ("not_a_sealed_record", lambda entry: entry["record"]),
    "something was added beside the seal": ("not_a_sealed_record", lambda entry: dict(entry, note="checked")),
    # A seal written by a later version of the record.
    "a format this version does not read": ("unknown_format", lambda entry: _resealed(
        entry, record_format=entry["format"] + "9")),
    # Sealed, but it does not make the account it says it is.
    "a value this version does not have": (_DOES_NOT_RESTORE + ":ValueError", lambda entry: _resealed(
        entry, risk_profile="reckless")),
    "a position with no figures": (_DOES_NOT_RESTORE + ":TypeError", lambda entry: _resealed(
        entry, assets=[{"symbol": "BTC"}])),
    # Applying it would drop the field, and the next save would store the account without it.
    "a field this version would drop": (_DOES_NOT_RESTORE + ":ValueError", lambda entry: _resealed(
        entry, pledged_to="LOAN-1")),
    # Sealed and read back unchanged, but the first sum on the figure would fail.
    "text where the cash is kept": (_DOES_NOT_RESTORE + ":ValueError", lambda entry: _resealed(
        entry, balance="500.0")),
    "a flag where a figure is kept": (_DOES_NOT_RESTORE + ":ValueError", lambda entry: _resealed(
        entry, monthly_contribution=True)),
    "a figure left empty": (_DOES_NOT_RESTORE + ":ValueError", lambda entry: _resealed(
        entry, savings_rate_pct=None)),
    "a position whose quantity is text": (_DOES_NOT_RESTORE + ":ValueError", lambda entry: _resealed(
        entry, assets=[dict(entry["record"]["assets"][0], quantity="2.0")])),
    "a share of the allocation that is text": (_DOES_NOT_RESTORE + ":ValueError", lambda entry: _resealed(
        entry, target_allocation=dict(entry["record"]["target_allocation"], crypto_pct="5"))),
    "transactions that are not a list": (_DOES_NOT_RESTORE + ":ValueError", lambda entry: _resealed(
        entry, transactions={})),
    "a number where the customer id is kept": (_DOES_NOT_RESTORE + ":ValueError", lambda entry: _resealed(
        entry, customer_id=7)),
}


@pytest.mark.parametrize("case", sorted(_NOT_APPLIED))
def test_a_stored_savings_account_that_fails_its_check_is_not_applied_and_is_written_back_as_read(case):
    import copy
    from services.investment_portfolio_service import SavingsAccountWithheld

    _savings, _algo, account, stored = _traded_books()
    account_id = account.account_id
    reason, change = _NOT_APPLIED[case]
    stored["savings_accounts"][account_id] = change(stored["savings_accounts"][account_id])
    as_read = copy.deepcopy(stored["savings_accounts"])

    savings, algo = _trading_books()
    report = savings.restore_account_records(stored["savings_accounts"])
    assert report == {"restored": 0, "kept_live": 0, "withheld": {account_id: reason}}
    assert savings.accounts == {} and savings.get_customer_accounts("CUST-KEPT-1") == []
    # Every save writes the record back as it was read. It is never resealed or dropped.
    assert savings.export_account_records() == as_read
    assert savings.export_account_records() == as_read
    # A new account is not opened in its place, and nothing is traded on it.
    with pytest.raises(SavingsAccountWithheld):
        savings.create_savings_account("CUST-KEPT-1", "POL-KEPT-1", 0.0)
    assert savings.deposit(account_id, 10.0) == {"success": False, "error": "Account not found"}
    assert savings.accounts == {} and savings.export_account_records() == as_read
    # Another customer's account is not held up by it.
    other = savings.create_savings_account("CUST-KEPT-2", "POL-KEPT-2", 0.0)
    exported = savings.export_account_records()
    assert set(exported) == {account_id, other.account_id} and exported[account_id] == as_read[account_id]

    # The orders on that account are their own records and are still listed.
    assert algo.restore_order_records(stored["algo_orders"])["restored"] == 2


def test_a_stored_order_with_an_empty_figure_or_a_list_for_one_is_withheld_and_an_empty_optional_is_kept():
    """Beside text and flags: a figure left empty, a list where a figure is kept, a number where a time is."""
    import copy

    _savings, listed, account, stored = _traded_books()
    executed_id, failed_id = list(listed.orders)
    reason = _DOES_NOT_RESTORE + ":ValueError"
    for change in ({"pnl": None}, {"filled_quantity": [2.0]}, {"created_at": 20261221}, {"symbol": 7}):
        sections = copy.deepcopy(stored)
        sections["algo_orders"][executed_id] = _resealed(sections["algo_orders"][executed_id], **change)
        as_read = copy.deepcopy(sections["algo_orders"])
        _books, algo = _trading_books()
        report = algo.restore_order_records(sections["algo_orders"])
        assert report == {"restored": 1, "kept_live": 0, "withheld": {executed_id: reason}}, change
        assert set(algo.orders) == {failed_id} and algo.export_order_records() == as_read, change

    # A whole number is a number, and an optional figure that is empty stays empty.
    sections = copy.deepcopy(stored)
    sections["algo_orders"][executed_id] = _resealed(
        sections["algo_orders"][executed_id], quantity=2, price=50, stop_loss=45, take_profit=None)
    sections["savings_accounts"][account.account_id] = _resealed(
        sections["savings_accounts"][account.account_id], balance=400, monthly_contribution=120)
    savings, algo = _trading_books()
    assert savings.restore_account_records(sections["savings_accounts"])["withheld"] == {}
    assert algo.restore_order_records(sections["algo_orders"])["withheld"] == {}
    assert (algo.orders[executed_id].stop_loss, algo.orders[executed_id].take_profit) == (45, None)
    assert savings.export_account_records() == sections["savings_accounts"]
    assert algo.export_order_records() == sections["algo_orders"]


class _WatchedBookLock:
    """The book lock, and which hold of it this thread is in (0 when it holds none)."""

    def __init__(self, lock):
        import threading

        self._lock, self._mine, self._holds = lock, threading.local(), 0

    def acquire(self, *args, **kwargs):
        taken = self._lock.acquire(*args, **kwargs)
        if taken:
            depth = getattr(self._mine, "depth", 0)
            if depth == 0:
                self._holds += 1
                self._mine.hold = self._holds
            self._mine.depth = depth + 1
        return taken

    def release(self):
        self._mine.depth -= 1
        self._lock.release()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *_exc):
        self.release()

    def hold(self):
        return self._mine.hold if getattr(self._mine, "depth", 0) else 0


def _watch_account_writes(monkeypatch, portal, accounts):
    """Every change of an account's cash or transaction list, with the hold of the book lock it was made in.

    An account id put in ``failing`` refuses its next cash write.
    """
    lock = _WatchedBookLock(portal.portfolio_service.book_lock)
    monkeypatch.setattr(portal.portfolio_service, "book_lock", lock)
    writes, failing = [], set()

    class _Transactions(list):
        owner = None

        def pop(self, *args):
            writes.append((self.owner, "transaction removed", lock.hold()))
            return super().pop(*args)

    class _Watched(type(accounts[0])):
        def __setattr__(self, name, value):
            if name == "balance":
                if self.account_id in failing:
                    failing.discard(self.account_id)
                    raise RuntimeError("write failed")
                writes.append((self.account_id, value, lock.hold()))
            super().__setattr__(name, value)

    for account in accounts:
        account.__class__ = _Watched
        watched = _Transactions(account.transactions)
        watched.owner = account.account_id
        account.transactions = watched
    return writes, failing


def test_a_position_that_was_booked_keeps_the_cash_reserved_for_it_when_the_account_write_fails(monkeypatch):
    """The reserve goes back only when no position was booked. Returning it after one would be a free position."""
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-STEP-1"
    monkeypatch.setitem(portal.INVESTMENT_ACCOUNTS, customer_id, {"balance": 60.0, "balance_is_unallocated_cash": True})
    monkeypatch.setitem(portal.HEALTH_WALLETS, customer_id, {"balance": 0.0, "transactions": []})
    book = portal.portfolio_service
    account = book.create_savings_account(customer_id, "POL-STEP-1", 0.0)
    account.balance = 60.0
    _writes, failing = _watch_account_writes(monkeypatch, portal, [account])
    original = book.invest
    try:
        # The service refuses before it books anything: the reserved cash goes back.
        monkeypatch.setattr(book, "invest", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("no booking")))
        status, body = _post_json("/api/savings/invest", {
            "account_id": account.account_id, "symbol": "USDC", "amount": 50.0})
        assert status >= 400 and body.get("success") is not True, body
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 60.0 and account.assets == []

        # The position is booked and the account's own cash write then fails: the reserve stays taken.
        monkeypatch.setattr(book, "invest", original)
        failing.add(account.account_id)
        status, body = _post_json("/api/savings/invest", {
            "account_id": account.account_id, "symbol": "USDC", "amount": 50.0})
        assert status >= 400 and body.get("success") is not True, body
        assert [held.symbol for held in account.assets] == ["USDC"]
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 10.0
    finally:
        book.accounts.pop(account.account_id, None)


def test_route_changes_of_savings_cash_are_made_in_one_hold_of_the_book_lock(monkeypatch):
    """Cash taken across a customer's accounts, cash put back, and a deposit taken back: each is one stored step."""
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-STEP-2"
    monkeypatch.setitem(portal.INVESTMENT_ACCOUNTS, customer_id, {
        "balance": 100.0, "deposits": [], "balance_is_unallocated_cash": True})
    monkeypatch.setitem(portal.HEALTH_WALLETS, customer_id, {"balance": 0.0, "transactions": []})
    book = portal.portfolio_service
    first = book.create_savings_account(customer_id, "POL-STEP-2A", 0.0)
    second = book.create_savings_account(customer_id, "POL-STEP-2B", 0.0)
    first.balance, second.balance = 60.0, 65.0
    as_owner = _trade_session(portal, "phins_step_owner", "customer", customer_id)
    writes, failing = _watch_account_writes(monkeypatch, portal, [first, second])
    transfer = {"customer_id": customer_id, "amount": 100.0, "destination": "health_wallet",
                "payment_method": "internal_transfer", "source_account": "investment"}

    def _no_row(**_kwargs):
        raise RuntimeError("seal failed")

    def one_hold(expected):
        made, writes[:] = list(writes), []
        assert [(name, value) for name, value, _hold in made] == expected
        holds = {hold for _name, _value, hold in made}
        assert len(holds) == 1 and 0 not in holds, made
        return holds.pop()

    try:
        # The cash comes off both accounts in one step.
        status, body = _post_json("/api/unified-payment/deposit", transfer, as_owner)
        assert status == 200, body
        assert (first.balance, second.balance) == (0.0, 25.0)
        one_hold([(first.account_id, 0.0), (second.account_id, 25.0)])

        # The second account refuses: what the first gave goes back, in a step of its own.
        first.balance, second.balance = 60.0, 65.0
        portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] = 100.0
        portal.HEALTH_WALLETS[customer_id]["balance"] = 0.0
        del writes[:]
        failing.add(second.account_id)
        status, body = _post_json("/api/unified-payment/deposit", transfer, as_owner)
        assert status == 500 and body == {"error": "write failed"}, body
        assert (first.balance, second.balance) == (60.0, 65.0)
        assert portal.INVESTMENT_ACCOUNTS[customer_id]["balance"] == 100.0
        assert portal.HEALTH_WALLETS[customer_id]["balance"] == 0.0
        taken, put_back = writes[:1], writes[1:]
        writes[:] = taken
        taking = one_hold([(first.account_id, 0.0)])
        writes[:] = put_back
        assert one_hold([(first.account_id, 60.0)]) != taking

        # A deposit whose ledger row fails: the cash and its transaction row leave the account together.
        monkeypatch.setattr(portal, "record_transaction", _no_row)
        status, body = _post_json("/api/savings/deposit", {
            "account_id": first.account_id, "amount": 40.0, "customer_id": customer_id}, as_owner)
        assert status == 400, body
        assert first.balance == 60.0 and list(first.transactions) == []
        credited, taken_back = writes[:1], writes[1:]
        assert [(name, value) for name, value, _hold in credited] == [(first.account_id, 100.0)] and credited[0][2]
        writes[:] = taken_back
        one_hold([(first.account_id, 60.0), (first.account_id, "transaction removed")])

        # Cash moved to algo trading comes off both accounts in one step as well.
        second.balance = 65.0
        del writes[:]
        moved = portal.unified_balance_service.transfer_to_algo_trading(customer_id, 100.0, "investment_account")
        assert moved["success"] is True, moved
        one_hold([(first.account_id, 0.0), (second.account_id, 25.0)])
    finally:
        portal.unified_balance_service.algo_trading_balances.pop(customer_id, None)
        book.accounts.pop(first.account_id, None)
        book.accounts.pop(second.account_id, None)


def test_a_stored_order_that_fails_its_check_is_not_applied_and_its_id_is_not_given_out_again(monkeypatch):
    import copy
    from datetime import datetime
    import services.algo_trading_service as algo_module

    _savings, listed, account, stored = _traded_books()
    executed_id, failed_id = list(listed.orders)
    # A failed order edited to say it was executed, and an order filed under another order's id.
    stored["algo_orders"][failed_id]["record"]["status"] = "executed"
    moved = stored["algo_orders"].pop(executed_id)
    stored["algo_orders"]["ORD-SOMEWHERE-ELSE"] = moved
    as_read = copy.deepcopy(stored["algo_orders"])

    savings, algo = _trading_books()
    assert savings.restore_account_records(stored["savings_accounts"])["restored"] == 1
    assert algo.restore_order_records(stored["algo_orders"]) == {"restored": 0, "kept_live": 0, "withheld": {
        failed_id: "checksum_mismatch", "ORD-SOMEWHERE-ELSE": "stored_under_another_id"}}
    assert algo.orders == {} and algo.get_order_history(account.account_id) == []
    assert algo.export_order_records() == as_read

    # A new order made in the same second with the same draw takes another id.
    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 21, 9, 0, 0)

    monkeypatch.setattr(algo_module, "datetime", _Clock)
    monkeypatch.setattr(algo_module.random, "randint", lambda low, high: 4321)
    taken = "ORD-20261221090000-4321"
    algo.withheld_orders[taken] = {"stored": {"kept": "as read"}, "reason": "not_a_sealed_record"}
    quote = _live_quote("BTC", 50.0)
    first = algo.create_order(account.account_id, "BTC", "buy", 50.0, quote=quote)
    second = algo.create_order(account.account_id, "BTC", "buy", 50.0, quote=quote)
    assert (first.order_id, second.order_id) == (taken + "-2", taken + "-3")
    exported = algo.export_order_records()
    assert list(exported) == [first.order_id, second.order_id, failed_id, "ORD-SOMEWHERE-ELSE", taken]
    assert exported[taken] == {"kept": "as read"} and exported[failed_id] == as_read[failed_id]

    # A section that is not a set of records is kept whole, and the list still takes orders.
    _savings, odd = _trading_books()
    assert odd.restore_order_records(["not", "records"]) == {
        "restored": 0, "kept_live": 0, "withheld": {"*": "not_a_sealed_record"}}
    assert odd.export_order_records() == {"*": ["not", "records"]}
    # A snapshot written before orders were stored has no section, and changes nothing.
    assert odd.restore_order_records(None) == {"restored": 0, "kept_live": 0, "withheld": {}}
    assert odd.export_order_records() == {"*": ["not", "records"]}


@pytest.fixture
def _snapshot_file(monkeypatch, tmp_path):
    """The ledger snapshot in a file of this test's own, read back as JSON."""
    import json
    import web_portal.server as portal

    path = tmp_path / "phins_ledger_data.json"
    monkeypatch.setattr(portal, "LEDGER_PERSISTENCE_FILE", str(path))
    monkeypatch.setattr(portal, "PERSISTENCE_ENABLED", True)

    def read():
        return json.loads(path.read_text()) if path.exists() else None

    read.path = path
    yield read
    portal._unapplied_trading_records.clear()


def test_an_order_and_the_account_it_moved_are_in_the_snapshot_and_come_back_after_a_restart(_snapshot_file):
    """The order list used to be in memory only, so after a restart the trail and the recorder had no order."""
    import web_portal.server as portal
    from services.algo_trading_service import get_algo_trading_service, get_profit_engine

    _keep_injected_portal_state()
    if not portal.unified_balance_enabled:
        pytest.skip("unified balance service is off")
    owner = "CUST-RESTART-1"
    balances = portal.unified_balance_service.algo_trading_balances
    balances[owner] = {"available": 500.0, "in_positions": 0, "total_pnl": 0}
    account = portal.portfolio_service.create_savings_account(owner, "POL-RESTART-1", 0.0)
    account.balance = 200.0
    algo = get_algo_trading_service()
    assert algo is portal.algo_trading_service
    orders = algo.orders
    orders_before = set(orders)
    engine = get_profit_engine()
    history_before = len(engine.trade_history) if engine else 0
    as_admin = _trade_session(portal, "phins_restart_admin", "admin")
    as_owner = _trade_session(portal, "phins_restart_owner", "customer", owner)
    trade = {"account_id": account.account_id, "customer_id": owner, "symbol": "BTC"}
    trail = f"/api/admin/cashflow/algo-order-trail?customer_id={owner}"
    try:
        # A filled order and a refused one. Both answers come after the snapshot is written.
        status, body = _post_json("/api/algo/trade", dict(trade, side="buy", amount=40.0), headers=as_owner)
        assert status == 200 and body["order"]["status"] == "executed", body
        filled = body["order"]["order_id"]
        assert _snapshot_file()["algo_orders"][filled]["record"]["status"] == "executed"
        status, body = _post_json("/api/algo/trade", dict(trade, side="buy", amount=5000.0), headers=as_owner)
        assert status == 400 and body["order"]["status"] == "failed", body
        refused = body["order"]["order_id"]

        snapshot = _snapshot_file()
        assert {filled, refused} <= set(snapshot["algo_orders"])
        kept = snapshot["algo_orders"][filled]["record"]
        assert (kept["status"], kept["account_id"], kept["side"], kept["executed_at"]) == (
            "executed", account.account_id, "buy", orders[filled].executed_at)
        assert snapshot["algo_orders"][refused]["record"]["failure_reason"] == "Insufficient funds"
        stored_account = snapshot["savings_accounts"][account.account_id]["record"]
        assert stored_account["customer_id"] == owner and stored_account["balance"] == pytest.approx(160.0)
        assert [asset["symbol"] for asset in stored_account["assets"]] == ["BTC"]
        assert portal._trading_records_changed() is False
        before = (orders[filled], orders[refused], account)

        # A restart: the process starts with no order and no savings account, and reads the snapshot.
        del orders[filled], orders[refused]
        del portal.portfolio_service.accounts[account.account_id]
        status, body = _post_json("/api/balance/record-algo-trade", {"customer_id": owner, "order_id": filled},
                                  headers=as_owner)
        assert status == 404, body
        assert portal.load_ledger_data() is True
        portal.sync_loaded_algo_data()
        assert portal._unapplied_trading_records == {}

        # The same orders and the same account, and nothing waiting to be stored again.
        assert (orders[filled], orders[refused]) == before[:2]
        account = portal.portfolio_service.accounts[account.account_id]
        assert account == before[2] and account is not before[2]
        assert portal._trading_records_changed() is False
        assert portal._trading_records_health() == {"state": "intact", "withheld": 0, "unapplied_sections": 0}

        status, body = _get_json(f"/api/algo/orders?account_id={account.account_id}")
        assert {(row["order_id"], row["status"]) for row in body["orders"]} == {
            (filled, "executed"), (refused, "failed")}
        # The trail reads the order itself again, not only what its row kept.
        status, body = _get_json(trail, as_admin)
        assert status == 200, body
        by_order = {item["order_id"]: item for item in body["items"]}
        assert (by_order[filled]["class"], by_order[filled]["evidence"]["reason"]) == ("filled", "order_on_hand")
        # The recorder finds the order and answers from it: this one already has its balance row.
        status, body = _post_json("/api/balance/record-algo-trade", {"customer_id": owner, "order_id": filled},
                                  headers=as_owner)
        assert status == 409 and f"{filled} already has its balance row" in body["error"], body
        status, body = _post_json("/api/balance/record-algo-trade", {"customer_id": owner, "order_id": refused},
                                  headers=as_owner)
        assert status == 400 and f"{refused} was not executed (failed)" in body["error"], body
        # The owner still holds the account, and sells what the order bought.
        status, body = _post_json("/api/algo/trade", dict(trade, side="sell", amount=40.0), headers=as_owner)
        assert status == 200 and body["order"]["status"] == "executed", body
        assert account.assets == [] and account.balance == pytest.approx(200.0)
        snapshot = _snapshot_file()
        assert snapshot["savings_accounts"][account.account_id]["record"]["assets"] == []
        assert snapshot["algo_orders"][body["order"]["order_id"]]["record"]["side"] == "sell"
    finally:
        for token in ("phins_restart_admin", "phins_restart_owner"):
            portal.SESSIONS.pop(token, None)
        _drop_algo_test_rows(portal, engine, owner, account, balances, orders, orders_before, history_before)


def test_a_withheld_savings_account_is_not_opened_again_and_the_snapshot_keeps_it_as_read(_snapshot_file):
    import copy
    import web_portal.server as portal

    _keep_injected_portal_state()
    owner = "CUST-WITHHELD-1"
    savings = portal.portfolio_service
    account = savings.create_savings_account(owner, "POL-WITHHELD-1", 0.0)
    account_id = account.account_id
    account.balance = 75.0
    as_owner = _trade_session(portal, "phins_withheld_owner", "customer", owner)
    create = {"customer_id": owner, "policy_id": "POL-WITHHELD-1", "monthly_contribution": 100}
    try:
        assert portal.save_ledger_data() is True
        stored = _snapshot_file()["savings_accounts"]
        # The file is edited while the server is down.
        stored[account_id]["record"]["balance"] = 7500.0
        as_read = copy.deepcopy(stored[account_id])
        del savings.accounts[account_id]
        portal._unapplied_trading_records["savings_accounts"] = stored
        portal._apply_loaded_trading_records()

        assert account_id not in savings.accounts and savings.get_customer_accounts(owner) == []
        assert savings.withheld_accounts[account_id] == {"stored": as_read, "reason": "checksum_mismatch"}
        health = _get_json("/api/health")[1]["persistence"]["trading_records"]
        assert health == {"state": "withheld", "withheld": 1, "unapplied_sections": 0}

        # The customer is told, and no empty account takes its place.
        status, body = _post_json("/api/savings/create-account", create, headers=as_owner)
        assert status == 409 and "did not pass its integrity check" in body["error"], body
        assert account_id not in body["error"] and account_id not in savings.accounts
        status, body = _post_json("/api/savings/deposit", {"account_id": account_id, "amount": 10.0},
                                  headers=as_owner)
        assert status >= 400, body
        assert portal.save_ledger_data() is True
        assert _snapshot_file()["savings_accounts"][account_id] == as_read
    finally:
        portal.SESSIONS.pop("phins_withheld_owner", None)
        savings.withheld_accounts.pop(account_id, None)
        savings.accounts.pop(account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(owner, None)


def test_an_order_no_request_stored_is_stored_by_the_next_periodic_save(_snapshot_file, monkeypatch):
    """A bot places an order with no request behind it. The periodic save finds the records differ from the file."""
    import web_portal.server as portal

    _keep_injected_portal_state()
    owner = "CUST-PERIODIC-1"
    account = portal.portfolio_service.create_savings_account(owner, "POL-PERIODIC-1", 0.0)
    account.balance = 100.0
    orders = portal.algo_trading_service.orders
    orders_before = set(orders)
    book_price = portal.portfolio_service.MARKET_DATA["BTC"]["price"]
    try:
        assert portal.save_ledger_data() is True
        assert portal._trading_records_changed() is False
        # Nothing changed: the periodic save leaves the file alone.
        _snapshot_file.path.unlink()
        monkeypatch.setattr(portal, "_persistence_dirty", False)
        portal.save_ledger_data(_periodic=True)
        assert _snapshot_file() is None

        order = portal.algo_trading_service.create_order(
            account.account_id, "BTC", "buy", 25.0, quote=_live_quote("BTC", 50.0))
        assert order.status.value == "executed" and portal._trading_records_changed() is True
        portal.save_ledger_data(_periodic=True)
        snapshot = _snapshot_file()
        assert snapshot["algo_orders"][order.order_id]["record"]["status"] == "executed"
        assert snapshot["savings_accounts"][account.account_id]["record"]["balance"] == pytest.approx(75.0)
        assert portal._trading_records_changed() is False

        # Reading the portfolio refreshes the price mark on the held asset. That is not a change to
        # the account, so a process nobody wrote to does not save.
        held = account.assets[0]
        portal.portfolio_service.MARKET_DATA["BTC"]["price"] = 61.0
        assert portal.portfolio_service.get_portfolio_summary(account.account_id)["account_id"] == account.account_id
        assert held.current_price == 61.0
        assert portal._trading_records_changed() is False
        _snapshot_file.path.unlink()
        monkeypatch.setattr(portal, "_persistence_dirty", False)
        portal.save_ledger_data(_periodic=True)
        assert _snapshot_file() is None
        # The position itself still counts, and the save that stores it stores the mark with it.
        held.quantity += 0.25
        assert portal._trading_records_changed() is True
        portal.save_ledger_data(_periodic=True)
        stored_asset = _snapshot_file()["savings_accounts"][account.account_id]["record"]["assets"][0]
        assert (stored_asset["quantity"], stored_asset["current_price"]) == (0.75, 61.0)
        assert portal._trading_records_changed() is False

        # A writer that does not go through the savings service (a transfer that takes cash off the
        # account, or the undo of one that failed) is found the same way.
        account.balance = 60.0
        assert portal._trading_records_changed() is True
        monkeypatch.setattr(portal, "_persistence_dirty", False)
        portal.save_ledger_data(_periodic=True)
        assert _snapshot_file()["savings_accounts"][account.account_id]["record"]["balance"] == pytest.approx(60.0)
        assert portal._trading_records_changed() is False
        order.pnl = 3.5
        assert portal._trading_records_changed() is True
        monkeypatch.setattr(portal, "_persistence_dirty", False)
        portal.save_ledger_data(_periodic=True)
        assert _snapshot_file()["algo_orders"][order.order_id]["record"]["pnl"] == 3.5

        # A restart reads the file back. The records are the file's, so nothing is waiting to be stored.
        del orders[order.order_id], portal.portfolio_service.accounts[account.account_id]
        monkeypatch.setattr(portal, "_trading_records_stored_digest", "a new process has stored nothing")
        assert portal._trading_records_changed() is True
        assert portal.load_ledger_data() is True
        portal.sync_loaded_algo_data()
        assert portal._trading_records_changed() is False
        portal.portfolio_service.accounts[account.account_id].balance = 10.0
        assert portal._trading_records_changed() is True
        portal.portfolio_service.accounts[account.account_id].balance = 60.0
        assert portal._trading_records_changed() is False
    finally:
        portal.portfolio_service.MARKET_DATA["BTC"]["price"] = book_price
        account = portal.portfolio_service.accounts.get(account.account_id, account)
        for order_id in set(orders) - orders_before:
            orders.pop(order_id, None)
        portal.portfolio_service.accounts.pop(account.account_id, None)


def test_stored_orders_with_no_order_list_to_take_them_are_written_back_as_read(_snapshot_file, monkeypatch):
    import web_portal.server as portal

    _keep_injected_portal_state()
    listed = portal.algo_trading_service
    _savings, _algo, _account, stored = _traded_books()
    monkeypatch.setattr(portal, "algo_trading_service", None)
    portal._unapplied_trading_records["algo_orders"] = stored["algo_orders"]
    try:
        # The algo service did not load. Its stored orders wait, and a save does not write an empty list over them.
        portal._apply_loaded_trading_records()
        assert portal._unapplied_trading_records == {"algo_orders": stored["algo_orders"]}
        health = portal._trading_records_health()
        assert (health["state"], health["unapplied_sections"]) == ("unapplied", 1)
        assert portal.save_ledger_data() is True
        assert _snapshot_file()["algo_orders"] == stored["algo_orders"]

        # With the order list back, the sync applies them.
        monkeypatch.setattr(portal, "algo_trading_service", listed)
        portal.sync_loaded_algo_data()
        assert portal._unapplied_trading_records == {}
        assert set(stored["algo_orders"]) <= set(listed.orders)
    finally:
        for order_id in stored["algo_orders"]:
            listed.orders.pop(order_id, None)


def test_each_savings_route_stores_the_account_before_it_answers(_snapshot_file):
    """These routes changed the account in memory and answered. A restart then lost the change."""
    import web_portal.server as portal

    _keep_injected_portal_state()
    owner = "CUST-ROUTES-1"
    savings = portal.portfolio_service
    portal.HEALTH_WALLETS[owner] = {"balance": 0.0, "transactions": []}
    portal.INVESTMENT_ACCOUNTS[owner] = {"balance": 300.0, "balance_is_unallocated_cash": True}
    as_owner = _trade_session(portal, "phins_routes_owner", "customer", owner)
    account_id = None

    def stored():
        return _snapshot_file()["savings_accounts"][account_id]["record"]

    try:
        status, body = _post_json("/api/savings/create-account", {
            "customer_id": owner, "policy_id": "POL-ROUTES-1", "monthly_contribution": 100,
            "risk_profile": "conservative"}, headers=as_owner)
        assert status == 201, body
        account_id = body["account_id"]
        assert (stored()["customer_id"], stored()["monthly_contribution"], stored()["risk_profile"]) == (
            owner, 100.0, "conservative")
        account = savings.accounts[account_id]
        account.balance = 300.0

        status, body = _post_json("/api/savings/update-contribution", {
            "account_id": account_id, "monthly_contribution": 250}, headers=as_owner)
        assert status == 200 and stored()["monthly_contribution"] == 250.0, body
        status, body = _post_json("/api/savings/update-risk-profile", {
            "account_id": account_id, "risk_profile": "aggressive"}, headers=as_owner)
        assert status == 200 and stored()["risk_profile"] == "aggressive", body
        assert stored()["target_allocation"] == portal.portfolio_service.export_account_records()[
            account_id]["record"]["target_allocation"]

        status, body = _post_json("/api/savings/invest", {
            "account_id": account_id, "symbol": "USDC", "amount": 100.0}, headers=as_owner)
        assert status == 200, body
        assert [(asset["symbol"], asset["quantity"]) for asset in stored()["assets"]] == [("USDC", body["quantity"])]
        assert stored()["balance"] == pytest.approx(account.balance)
        status, body = _post_json("/api/savings/sell", {
            "account_id": account_id, "symbol": "USDC", "quantity": body["quantity"]}, headers=as_owner)
        assert status == 200 and stored()["assets"] == [], body
        status, body = _post_json("/api/savings/withdraw", {"account_id": account_id, "amount": 50.0},
                                  headers=as_owner)
        assert status == 200, body
        assert stored()["balance"] == pytest.approx(account.balance)
        assert [row["type"] for row in stored()["transactions"]] == [row["type"] for row in account.transactions]
        # What is stored is the account as it stands.
        assert stored() == portal.portfolio_service.export_account_records()[account_id]["record"]
    finally:
        portal.SESSIONS.pop("phins_routes_owner", None)
        savings.accounts.pop(account_id, None)
        portal.HEALTH_WALLETS.pop(owner, None)
        portal.INVESTMENT_ACCOUNTS.pop(owner, None)


def test_a_bot_order_and_an_order_whose_answer_failed_are_stored(_snapshot_file, monkeypatch):
    import web_portal.server as portal
    from dataclasses import asdict
    from types import SimpleNamespace

    _keep_injected_portal_state()
    if not portal.unified_balance_enabled:
        pytest.skip("unified balance service is off")
    owner = "CUST-BOTSAVE-1"
    algo = portal.algo_trading_service
    balances = portal.unified_balance_service.algo_trading_balances
    balances[owner] = {"available": 500.0, "in_positions": 0, "total_pnl": 0}
    account = portal.portfolio_service.create_savings_account(owner, "POL-BOTSAVE-1", 0.0)
    account.balance = 100.0
    orders_before = set(algo.orders)
    as_owner = _trade_session(portal, "phins_botsave_owner", "customer", owner)

    def cycle(bot_id):
        # More than the account holds: the order fails, and nothing else in the cycle writes a row for it.
        order = algo.create_order(account.account_id, "BTC", "buy", 5000.0, quote=_live_quote("BTC", 50.0))
        return [{"action": "buy", "symbol": "BTC", "order": asdict(order)}, {"status": "limit_reached"}]

    monkeypatch.setitem(algo.bots, "BOT-BOTSAVE", SimpleNamespace(account_id=owner))
    monkeypatch.setattr(algo, "run_bot_cycle", cycle)
    try:
        assert portal.save_ledger_data() is True
        status, body = _post_json("/api/algo/bots/run-cycle", {"bot_id": "BOT-BOTSAVE"})
        assert status == 200 and body["success"] is True, body
        bot_order = body["results"][0]["order"]["order_id"]
        snapshot = _snapshot_file()
        assert body["results"][0]["ledger_recorded"] is False
        kept = snapshot["algo_orders"][bot_order]["record"]
        assert (kept["status"], kept["failure_reason"]) == ("failed", "Insufficient funds")
        assert snapshot["savings_accounts"][account.account_id]["record"]["balance"] == pytest.approx(100.0)

        # The order is made and the position is bought, and then the route fails before it answers.
        def broken(quote):
            raise RuntimeError("the answer could not be written")

        monkeypatch.setattr(portal, "quote_stamp", broken)
        status, body = _post_json("/api/algo/trade", {
            "account_id": account.account_id, "customer_id": owner, "symbol": "BTC", "side": "buy",
            "amount": 30.0}, headers=as_owner)
        assert (status, body) == (400, {"error": "the answer could not be written"})
        (made,) = set(algo.orders) - orders_before - {bot_order}
        snapshot = _snapshot_file()
        assert snapshot["algo_orders"][made]["record"]["status"] == "executed"
        assert snapshot["savings_accounts"][account.account_id]["record"]["balance"] == pytest.approx(70.0)

        # A request refused before an order exists stores nothing and still answers.
        _snapshot_file.path.unlink()
        status, body = _post_json("/api/algo/trade", {"account_id": account.account_id, "customer_id": owner,
                                                      "symbol": "BTC", "side": "buy", "amount": "a lot"},
                                  headers=as_owner)
        assert status == 400 and "error" in body and _snapshot_file() is None
    finally:
        portal.SESSIONS.pop("phins_botsave_owner", None)
        for order_id in set(algo.orders) - orders_before:
            algo.orders.pop(order_id, None)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        balances.pop(owner, None)
        portal.INVESTMENT_ACCOUNTS.pop(owner, None)
        for key in [key for key, row in portal.TRANSACTION_LEDGER.items() if row.get("customer_id") == owner]:
            portal.TRANSACTION_LEDGER.pop(key, None)


def test_restore_withholds_wrong_primitive_field_types_and_accepts_int_for_float():
    import copy

    _savings, _algo, account, stored = _traded_books()
    account_id = account.account_id
    order_id = next(iter(stored["algo_orders"]))
    base_account = stored["savings_accounts"][account_id]
    base_order = stored["algo_orders"][order_id]

    bad_accounts = (
        {"balance": "400.0"},
        {"balance": True},
        {"balance": None},
        {"updated_at": 123},
        {"target_allocation": "moderate"},
        {"target_allocation": {**base_account["record"]["target_allocation"], "equity_pct": "60"}},
        {"assets": [{**base_account["record"]["assets"][0], "quantity": "2.0"}]},
        {"assets": [{**base_account["record"]["assets"][0], "avg_cost": False}]},
        {"transactions": ["not-a-dict"]},
    )
    for changes in bad_accounts:
        entry = _resealed(base_account, **changes)
        as_read = {account_id: copy.deepcopy(entry)}
        savings, _ = _trading_books()
        report = savings.restore_account_records({account_id: entry})
        assert report == {
            "restored": 0,
            "kept_live": 0,
            "withheld": {account_id: _DOES_NOT_RESTORE + ":ValueError"},
        }, changes
        assert savings.accounts == {}
        assert savings.export_account_records() == as_read

    bad_orders = (
        {"quantity": "2.0"},
        {"quantity": True},
        {"price": "50.0"},
        {"stop_loss": "10.0"},
        {"stop_loss": False},
        {"signal_id": 123},
        {"side": 1},
    )
    for changes in bad_orders:
        entry = _resealed(base_order, **changes)
        as_read = {order_id: copy.deepcopy(entry)}
        _, algo = _trading_books()
        report = algo.restore_order_records({order_id: entry})
        assert report == {
            "restored": 0,
            "kept_live": 0,
            "withheld": {order_id: _DOES_NOT_RESTORE + ":ValueError"},
        }, changes
        assert algo.orders == {}
        assert algo.export_order_records() == as_read

    # Integer values in float fields remain valid and round-trip cleanly.
    int_account = _resealed(base_account, balance=400)
    int_order = _resealed(base_order, quantity=2, price=50)
    savings, algo = _trading_books()
    assert savings.restore_account_records({account_id: int_account})["restored"] == 1
    assert algo.restore_order_records({order_id: int_order})["restored"] == 1
    assert savings.accounts[account_id].balance == 400
    assert algo.orders[order_id].quantity == 2


def test_invest_peel_and_deposit_undo_hold_book_lock(monkeypatch):
    import threading
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-BOOKLOCK-1"
    token = "phins_booklock_token"
    as_owner = _trade_session(portal, token, "customer", customer_id)
    first = portal.portfolio_service.create_savings_account(customer_id, "POL-BOOKLOCK-1", 0.0)
    second = portal.portfolio_service.create_savings_account(customer_id, "POL-BOOKLOCK-2", 0.0)
    first.balance = 60.0
    second.balance = 40.0
    portal.INVESTMENT_ACCOUNTS[customer_id] = {"balance": 100.0, "deposits": []}

    # 1) Invest must hold book_lock across invest() + sibling cash peel so a
    # concurrent snapshot cannot observe the new asset with unpeeled cash.
    seen = {}
    original_invest = portal.portfolio_service.invest

    def _wrapped_invest(*args, **kwargs):
        res = original_invest(*args, **kwargs)

        def _snapshot_reader():
            seen["exported"] = portal.portfolio_service.export_account_records()

        reader = threading.Thread(target=_snapshot_reader)
        reader.start()
        reader.join(0.25)
        seen["blocked_during_invest"] = reader.is_alive()
        seen["reader"] = reader
        return res

    monkeypatch.setattr(portal.portfolio_service, "invest", _wrapped_invest)
    try:
        status, body = _post_json(
            "/api/savings/invest",
            {"account_id": first.account_id, "symbol": "USDC", "amount": 80.0},
            headers=as_owner,
        )
        reader = seen.get("reader")
        if reader is not None:
            reader.join(2)
        assert status == 200 and body.get("success") is True, body
        assert seen.get("blocked_during_invest") is True
        exported = seen["exported"]
        # Snapshot taken concurrently waited until both accounts were peeled.
        assert exported[first.account_id]["record"]["balance"] == pytest.approx(0.0)
        assert exported[second.account_id]["record"]["balance"] == pytest.approx(20.0)
        assert exported[first.account_id]["record"]["transactions"][-1]["balance_after"] == pytest.approx(0.0)

        # 2) Failed deposit undo must hold book_lock while reverting balance + tx.
        monkeypatch.setattr(portal.portfolio_service, "invest", original_invest)
        undo_seen = {}

        class _CheckingLock:
            def __init__(self, inner):
                self._inner = inner
                self.depth = 0

            def __enter__(self):
                self._inner.acquire()
                self.depth += 1
                return self

            def __exit__(self, *exc):
                self.depth -= 1
                self._inner.release()

        wrapped_lock = _CheckingLock(portal.portfolio_service.book_lock)
        monkeypatch.setattr(portal.portfolio_service, "book_lock", wrapped_lock)

        original_record_tx = portal.record_transaction

        def _fail_record_tx(*args, **kwargs):
            raise RuntimeError("ledger unavailable")

        monkeypatch.setattr(portal, "record_transaction", _fail_record_tx)
        original_pop = list.pop

        class _TrackedTxList(list):
            def pop(self, *args, **kwargs):
                undo_seen["lock_depth_on_undo"] = wrapped_lock.depth
                return original_pop(self, *args, **kwargs)

        first.transactions = _TrackedTxList(first.transactions)
        status, body = _post_json(
            "/api/savings/deposit",
            {"account_id": first.account_id, "amount": 25.0, "customer_id": customer_id},
            headers=as_owner,
        )
        assert status == 400
        assert undo_seen.get("lock_depth_on_undo", 0) >= 1
        assert first.balance == pytest.approx(0.0)
        monkeypatch.setattr(portal, "record_transaction", original_record_tx)
    finally:
        portal.SESSIONS.pop(token, None)
        portal.portfolio_service.accounts.pop(first.account_id, None)
        portal.portfolio_service.accounts.pop(second.account_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
        for key in [key for key, row in portal.TRANSACTION_LEDGER.items() if row.get("customer_id") == customer_id]:
            portal.TRANSACTION_LEDGER.pop(key, None)


def test_non_string_signal_id_is_rejected_before_creating_an_order(monkeypatch):
    import web_portal.server as portal
    from services.algo_trading_service import OrderType

    _keep_injected_portal_state()
    customer_id = "CUST-SIGID-1"
    token = "phins_sigid_token"
    as_owner = _trade_session(portal, token, "customer", customer_id)
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-SIGID-1", 0.0)
    account.balance = 500.0
    orders_before = set(portal.algo_trading_service.orders)
    monkeypatch.setattr(portal, "customer_trade_quote", lambda sym: _live_quote(sym, 50.0))

    try:
        for bad_signal_id in (123, 12.5, True, ["SIG-1"], {"id": "SIG-1"}):
            with pytest.raises(ValueError, match="signal_id must be a string"):
                portal.algo_trading_service.create_order(
                    account_id=account.account_id,
                    symbol="BTC",
                    side="buy",
                    amount=50.0,
                    order_type=OrderType.MARKET,
                    signal_id=bad_signal_id,
                    quote=_live_quote("BTC", 50.0),
                )

            status, body = _post_json(
                "/api/algo/trade",
                {
                    "account_id": account.account_id,
                    "customer_id": customer_id,
                    "symbol": "BTC",
                    "side": "buy",
                    "amount": 50.0,
                    "signal_id": bad_signal_id,
                },
                headers=as_owner,
            )
            assert status == 400
            assert "signal_id" in body.get("error", "")

        assert set(portal.algo_trading_service.orders) == orders_before
        assert account.balance == pytest.approx(500.0)
        assert account.assets == []

        status, body = _post_json(
            "/api/algo/trade",
            {
                "account_id": account.account_id,
                "customer_id": customer_id,
                "symbol": "BTC",
                "side": "buy",
                "amount": 50.0,
                "signal_id": "SIG-123",
            },
            headers=as_owner,
        )
        assert status == 200 and body.get("success") is True, body
        order_id = body["order"]["order_id"]
        exported = portal.algo_trading_service.export_order_records()
        _, restarted_algo = _trading_books()
        assert restarted_algo.restore_order_records({order_id: exported[order_id]}) == {
            "restored": 1,
            "kept_live": 0,
            "withheld": {},
        }
        assert restarted_algo.orders[order_id].signal_id == "SIG-123"
    finally:
        portal.SESSIONS.pop(token, None)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        for order_id in set(portal.algo_trading_service.orders) - orders_before:
            portal.algo_trading_service.orders.pop(order_id, None)
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)
        for key in [key for key, row in portal.TRANSACTION_LEDGER.items() if row.get("customer_id") == customer_id]:
            portal.TRANSACTION_LEDGER.pop(key, None)


PAYMENT_GATE_ROLES = (("owner", "customer"), ("other", "customer"), ("blank", "customer"), ("admin", "admin"),
                      ("accountant", "accountant"), ("actuary", "actuary"), ("agent", "agent"))


def _payment_gate_sessions(portal, owner, other):
    """One session per caller: the customer, another customer, a customer with no row, and four staff roles."""
    holders = {"owner": owner, "other": other}
    return {name: _trade_session(portal, f"phins_pay_{name}", role, holders.get(name))
            for name, role in PAYMENT_GATE_ROLES}


def _close_payment_gate_sessions(portal):
    for name, _role in PAYMENT_GATE_ROLES:
        portal.SESSIONS.pop(f"phins_pay_{name}", None)


def _payment_gate_money(monkeypatch, portal, owner, other):
    """A wallet, an investment row, and one outstanding bill for each of the two customers."""
    bills = {}
    for number, customer_id in enumerate((owner, other), start=1):
        monkeypatch.setitem(portal.HEALTH_WALLETS, customer_id, {"balance": 300.0, "transactions": []})
        monkeypatch.setitem(portal.INVESTMENT_ACCOUNTS, customer_id, {
            "balance": 0.0, "deposits": [], "balance_is_unallocated_cash": True})
        bills[customer_id] = f"BILL-PAY-GATE-{number}"
        monkeypatch.setitem(portal.BILLING, bills[customer_id], {
            "id": bills[customer_id], "customer_id": customer_id, "amount": 40.0, "amount_paid": 0,
            "status": "outstanding"})
    return bills


def test_a_unified_payment_is_made_only_by_the_customer_it_names(monkeypatch):
    import copy

    import web_portal.server as portal

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-PAY-GATE-1", "CUST-PAY-GATE-2"
    bills = _payment_gate_money(monkeypatch, portal, owner, other)
    callers = _payment_gate_sessions(portal, owner, other)
    rows, record = [], portal.record_transaction

    def _recorded(customer_id, tx_type, amount, *args, **kwargs):
        rows.append((customer_id, tx_type, amount))
        return record(customer_id, tx_type, amount, *args, **kwargs)

    monkeypatch.setattr(portal, "record_transaction", _recorded)

    def books():
        return copy.deepcopy((
            {cid: dict(portal.HEALTH_WALLETS[cid]) for cid in (owner, other)},
            {cid: dict(portal.INVESTMENT_ACCOUNTS[cid]) for cid in (owner, other)},
            {bill_id: dict(portal.BILLING[bill_id]) for bill_id in bills.values()}))

    as_opened = books()
    path = "/api/unified-payment/deposit"
    payments = (
        {"amount": 50.0, "destination": "investment", "payment_method": "internal_transfer",
         "source_account": "health_wallet"},
        {"amount": 50.0, "destination": "health_wallet", "payment_method": "credit_card"},
        {"amount": 40.0, "destination": "premium", "payment_method": "internal_transfer",
         "source_account": "health_wallet", "bill_id": bills[owner]},
    )
    try:
        for payment in payments:
            named = dict(payment, customer_id=owner)
            for caller in ("other", "blank"):
                status, body = _post_json(path, named, headers=callers[caller])
                assert (status, body) == (
                    403, {"error": "Access denied - you can only modify your own accounts"}), (caller, payment)
            # The route is customer-private: no staff role makes a customer's payment.
            for caller in ("admin", "accountant", "actuary", "agent"):
                status, body = _post_json(path, named, headers=callers[caller])
                assert (status, body) == (403, {"error": "Access denied"}), (caller, payment)
            # A customer nobody holds is refused the same way.
            status, body = _post_json(path, dict(payment, customer_id="CUST-NOT-THERE"), headers=callers["other"])
            assert (status, body) == (
                403, {"error": "Access denied - you can only modify your own accounts"}), payment
        assert books() == as_opened and rows == []

        # A bill is paid by the customer it was issued to, and is asked about before the wallet is debited.
        theirs = dict(payments[2], customer_id=owner, bill_id=bills[other])
        status, body = _post_json(path, theirs, headers=callers["owner"])
        assert (status, body) == (403, {"error": "Access denied - you can only pay your own bill"})
        assert books() == as_opened and rows == []

        # Signed out, outside test mode: nobody is told whether the customer exists.
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        for customer_id in (owner, "CUST-NOT-THERE"):
            status, body = _post_json(path, dict(payments[0], customer_id=customer_id))
            assert (status, body) == (401, {"error": "Unauthorized"}), customer_id
        # A request that names no customer is answered as before.
        status, body = _post_json(path, dict(payments[0], customer_id=""), headers=callers["owner"])
        assert (status, body) == (400, {"error": "customer_id required"})
        assert books() == as_opened and rows == []

        # The customer moves their own money and pays their own bill.
        status, body = _post_json(path, dict(payments[0], customer_id=owner), headers=callers["owner"])
        assert status == 200 and body["success"] is True, body
        assert portal.HEALTH_WALLETS[owner]["balance"] == 250.0
        status, body = _post_json(path, dict(payments[2], customer_id=owner), headers=callers["owner"])
        assert status == 200 and (body["bill_id"], body["bill_status"]) == (bills[owner], "paid"), body
        assert portal.HEALTH_WALLETS[owner]["balance"] == 210.0
        assert rows and {customer_id for customer_id, _type, _amount in rows} == {owner}
        # The other customer's wallet, investment row, and bill are as they were.
        now = books()
        assert [part[other] for part in now[:2]] == [part[other] for part in as_opened[:2]]
        assert now[2][bills[other]] == as_opened[2][bills[other]]
    finally:
        _close_payment_gate_sessions(portal)
        if portal.unified_balance_enabled:
            for customer_id in (owner, other):
                portal.unified_balance_service.algo_trading_balances.pop(customer_id, None)


def test_unified_payment_balances_are_read_by_their_customer_and_by_staff_who_read_the_book(monkeypatch):
    import copy

    import web_portal.server as portal

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-PAY-GATE-1", "CUST-PAY-GATE-2"
    _payment_gate_money(monkeypatch, portal, owner, other)
    callers = _payment_gate_sessions(portal, owner, other)
    for number, customer_id in enumerate((owner, other), start=1):
        monkeypatch.setitem(portal.TRANSACTION_LEDGER, f"TX-PAY-GATE-{number}", {
            "id": f"TX-PAY-GATE-{number}", "customer_id": customer_id, "type": "deposit", "amount": 300.0,
            "timestamp": "2026-12-22T08:00:00"})
    asked = {"customer_id": owner, "amount": 20.0, "destination": "investment",
             "payment_method": "internal_transfer", "source_account": "health_wallet"}
    reads = (("/api/unified-payment/balances", "account balances"),
             ("/api/unified-payment/validate", "account balances"),
             ("/api/unified-payment/history", "transactions"))

    def answered(path, status, body):
        assert status == 200, (path, body)
        if path.endswith("/balances"):
            assert (body["customer_id"], body["balances"]["health_wallet"]["balance"]) == (owner, 300.0), body
        elif path.endswith("/validate"):
            assert (body["valid"], body["source_balance"]) == (True, 300.0), body
        else:
            assert [row["id"] for row in body["transactions"]] == ["TX-PAY-GATE-1"], body

    as_opened = copy.deepcopy((dict(portal.HEALTH_WALLETS[owner]), dict(portal.INVESTMENT_ACCOUNTS[owner])))
    try:
        for path, resource in reads:
            status, body = _post_json(path, asked, headers=callers["other"])
            assert (status, body) == (
                403, {"error": f"Access denied - you can only access your own {resource}"}), path
            # A session with no customer row reads nobody's money.
            for caller in ("blank", "agent"):
                status, body = _post_json(path, asked, headers=callers[caller])
                assert (status, body) == (403, {"error": "Customer session invalid - no customer_id"}), (path, caller)
            # A staff role that does not read a customer's book is refused as well.
            status, body = _post_json(path, asked, headers=callers["actuary"])
            assert (status, body) == (403, {"error": "Access denied - invalid role"}), path
            # The customer, and the staff roles that read a customer's book, are answered.
            for caller in ("owner", "admin", "accountant"):
                answered(path, *_post_json(path, asked, headers=callers[caller]))
            # A tokenless probe in test mode is answered, as it is on the write gate.
            answered(path, *_post_json(path, asked))

        # Signed out, outside test mode: nobody is told whether the customer exists.
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        for path, _resource in reads:
            for customer_id in (owner, "CUST-NOT-THERE"):
                status, body = _post_json(path, dict(asked, customer_id=customer_id))
                assert (status, body) == (401, {"error": "Unauthorized"}), path
            answered(path, *_post_json(path, asked, headers=callers["owner"]))
        # Requests that name no customer are answered as before.
        for path in ("/api/unified-payment/balances", "/api/unified-payment/history"):
            status, body = _post_json(path, {}, headers=callers["owner"])
            assert (status, body) == (400, {"error": "customer_id required"}), path
        status, body = _post_json("/api/unified-payment/validate", dict(asked, customer_id=""),
                                  headers=callers["owner"])
        assert status == 200 and (body["valid"], body["errors"][0]) == (False, "Customer ID required"), body
        # Reading wrote nothing.
        assert (portal.HEALTH_WALLETS[owner], portal.INVESTMENT_ACCOUNTS[owner]) == as_opened
    finally:
        _close_payment_gate_sessions(portal)


def test_nft_tokens_are_read_by_their_owner_and_by_staff_who_read_the_book(monkeypatch):
    import web_portal.server as portal

    _keep_injected_portal_state()
    if not portal.unified_balance_enabled:
        pytest.skip("unified balance service is off")
    # Customers of their own: a payment made by an earlier test leaves its tokens on the ledger.
    owner, other = "CUST-NFT-GATE-1", "CUST-NFT-GATE-2"
    callers = _payment_gate_sessions(portal, owner, other)
    ledger = portal.unified_balance_service.nft_ledger
    for number, customer_id in enumerate((owner, other), start=1):
        monkeypatch.setitem(ledger, f"NFT-PAY-GATE-{number}", {
            "token_id": f"NFT-PAY-GATE-{number}", "owner_id": customer_id, "amount": 10.0 * number,
            "created_at": "2026-12-22T08:00:00"})
    as_opened = {token_id: dict(ledger[token_id]) for token_id in ("NFT-PAY-GATE-1", "NFT-PAY-GATE-2")}
    path = "/api/balance/nft-tokens"

    def tokens(headers, query=f"?customer_id={owner}"):
        status, body = _get_json(path + query, headers=headers)
        assert status == 200 and body["customer_id"] == owner, body
        return [token["token_id"] for token in body["nft_tokens"]]

    try:
        # Signed out, the same answer the other balance reads give, in test mode too.
        for query in (f"?customer_id={owner}", "?customer_id=CUST-NOT-THERE", ""):
            status, body = _get_json(path + query)
            assert (status, body) == (403, {"error": "Authentication required"}), query
        status, body = _get_json(f"{path}?customer_id={owner}", headers=callers["other"])
        assert (status, body) == (403, {"error": "Access denied - you can only access your own NFT tokens"})
        for caller in ("blank", "agent"):
            status, body = _get_json(f"{path}?customer_id={owner}", headers=callers[caller])
            assert (status, body) == (403, {"error": "Customer session invalid - no customer_id"}), caller
        status, body = _get_json(f"{path}?customer_id={owner}", headers=callers["actuary"])
        assert (status, body) == (403, {"error": "Access denied - invalid role"})

        # The owner reads their own tokens, named or not, and the book readers read the customer they name.
        assert tokens(callers["owner"]) == ["NFT-PAY-GATE-1"]
        assert tokens(callers["owner"], "") == ["NFT-PAY-GATE-1"]
        for caller in ("admin", "accountant"):
            assert tokens(callers[caller]) == ["NFT-PAY-GATE-1"], caller
        status, body = _get_json(path, headers=callers["admin"])
        assert (status, body) == (400, {"error": "customer_id required"})
        assert {token_id: dict(ledger[token_id]) for token_id in as_opened} == as_opened
    finally:
        _close_payment_gate_sessions(portal)


def _owned_savings_books(portal, monkeypatch, owner, other):
    """Two customers with a savings account each, one order on each account and one on the owner's customer id."""
    from services.algo_trading_service import OrderStatus, OrderType, TradeOrder

    algo = portal.algo_trading_service
    account = portal.portfolio_service.create_savings_account(owner, "POL-GATE-1", 500.0)
    theirs = portal.portfolio_service.create_savings_account(other, "POL-GATE-2", 500.0)
    placed = {}
    for order_id, account_id, created_at in (
            ("ORD-GATE-OWNER", account.account_id, "2026-12-21T10:00:00"),
            ("ORD-GATE-OWNER-ID", owner, "2026-12-21T11:00:00"),
            ("ORD-GATE-OTHER", theirs.account_id, "2026-12-21T12:00:00")):
        placed[order_id] = TradeOrder(order_id, account_id, "BTC", OrderType.MARKET, "buy", 1.0, 100.0,
                                      status=OrderStatus.EXECUTED, created_at=created_at)
        monkeypatch.setitem(algo.orders, order_id, placed[order_id])
    return account, theirs, placed


def test_a_savings_setting_is_changed_only_by_the_holder_of_the_account(monkeypatch):
    import copy

    import web_portal.server as portal
    from services.investment_portfolio_service import RiskProfile, book_record

    _keep_injected_portal_state()
    owner, other = "CUST-GATE-1", "CUST-GATE-2"
    account, theirs, _orders = _owned_savings_books(portal, monkeypatch, owner, other)
    as_owner = _trade_session(portal, "phins_gate_owner", "customer", owner)
    as_other = _trade_session(portal, "phins_gate_other", "customer", other)
    as_blank = _trade_session(portal, "phins_gate_blank", "customer")
    as_admin = _trade_session(portal, "phins_gate_admin", "admin")
    as_agent = _trade_session(portal, "phins_gate_agent", "agent")
    as_accountant = _trade_session(portal, "phins_gate_accountant", "accountant")
    routes = (("/api/savings/update-risk-profile", {"risk_profile": "aggressive"}),
              ("/api/savings/update-contribution", {"monthly_contribution": 77.0}))
    as_stored = copy.deepcopy(book_record(account))
    saves = []
    monkeypatch.setattr(portal, "_store_trading_records", lambda: saves.append(1))
    try:
        for path, change in routes:
            body_for = dict(change, account_id=account.account_id)
            for headers in (as_other, as_blank):
                status, body = _post_json(path, body_for, headers=headers)
                assert (status, body) == (
                    403, {"error": "Access denied - you can only modify your own savings account"}), path
            # The staff gate answers the risk profile and the route answers the contribution: both refuse.
            for headers in (as_admin, as_accountant, as_agent):
                status, body = _post_json(path, body_for, headers=headers)
                assert status == 403 and body["error"].startswith("Access denied"), (path, body)
            # An account nobody holds is refused the same way, so the answer does not say which ids exist.
            status, body = _post_json(path, dict(change, account_id="SAV-NOT-THERE"), headers=as_other)
            assert (status, body) == (
                403, {"error": "Access denied - you can only modify your own savings account"}), path
        assert book_record(account) == as_stored and saves == []

        # Signed out, outside test mode: nobody is told whether the account exists.
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        for path, change in routes:
            for account_id in (account.account_id, "SAV-NOT-THERE"):
                status, body = _post_json(path, dict(change, account_id=account_id))
                assert (status, body) == (401, {"error": "Unauthorized"}), path
        assert book_record(account) == as_stored and saves == []

        # The holder changes both, and the account is stored each time.
        status, body = _post_json(routes[0][0], dict(routes[0][1], account_id=account.account_id), headers=as_owner)
        assert status == 200 and (body["old_risk_profile"], body["new_risk_profile"]) == ("moderate", "aggressive")
        status, body = _post_json(routes[1][0], dict(routes[1][1], account_id=account.account_id), headers=as_owner)
        assert status == 200 and (body["old_monthly_contribution"], body["new_monthly_contribution"]) == (500.0, 77.0)
        assert (account.risk_profile, account.monthly_contribution) == (RiskProfile.AGGRESSIVE, 77.0)
        assert account.target_allocation == portal.portfolio_service.RISK_ALLOCATIONS[RiskProfile.AGGRESSIVE]
        assert saves == [1, 1]
        # A request that names no account is still answered as before.
        status, body = _post_json(routes[1][0], {"account_id": "", "monthly_contribution": 5.0}, headers=as_owner)
        assert status == 400, body
        # The other customer's account was never touched.
        assert (theirs.risk_profile, theirs.monthly_contribution) == (RiskProfile.MODERATE, 500.0)
    finally:
        for token in ("owner", "other", "blank", "admin", "agent", "accountant"):
            portal.SESSIONS.pop(f"phins_gate_{token}", None)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.portfolio_service.accounts.pop(theirs.account_id, None)


def test_the_order_list_is_read_by_the_holder_of_the_account_and_by_staff_who_read_the_book(monkeypatch):
    import web_portal.server as portal

    _keep_injected_portal_state()
    owner, other = "CUST-GATE-3", "CUST-GATE-4"
    account, theirs, placed = _owned_savings_books(portal, monkeypatch, owner, other)
    as_owner = _trade_session(portal, "phins_gate_owner", "customer", owner)
    as_other = _trade_session(portal, "phins_gate_other", "customer", other)
    as_blank = _trade_session(portal, "phins_gate_blank", "customer")
    as_admin = _trade_session(portal, "phins_gate_admin", "admin")
    as_actuary = _trade_session(portal, "phins_gate_actuary", "actuary")
    as_nobody = {"Authorization": "Bearer phins_gate_no_such_session"}

    def listed(query, headers):
        status, body = _get_json("/api/algo/orders" + query, headers)
        assert status == 200, (query, body)
        return [order["order_id"] for order in body["orders"] if order["order_id"] in placed]

    try:
        # The holder: one account, their customer id, and with no account named all of theirs and no others.
        assert listed(f"?account_id={account.account_id}", as_owner) == ["ORD-GATE-OWNER"]
        assert listed(f"?account_id={owner}", as_owner) == ["ORD-GATE-OWNER-ID"]
        assert listed("", as_owner) == ["ORD-GATE-OWNER-ID", "ORD-GATE-OWNER"]
        assert listed("?limit=1", as_owner) == ["ORD-GATE-OWNER-ID"]
        status, body = _get_json("/api/algo/orders?limit=500", as_owner)
        assert {order["account_id"] for order in body["orders"]} == {account.account_id, owner}
        assert listed("", as_other) == ["ORD-GATE-OTHER"]
        # A reader with no account of their own is given none, not the whole list.
        assert portal.algo_trading_service.get_order_history(account_ids=set()) == []

        # Another customer's account, their customer id, and an account nobody holds.
        for account_id in (theirs.account_id, other, "SAV-NOT-THERE"):
            status, body = _get_json(f"/api/algo/orders?account_id={account_id}", as_owner)
            assert (status, body) == (403, {"error": "Access denied - you can only access your own algo orders"})
        # A customer session with no customer id, and a role that does not read a customer's book.
        for query in ("", f"?account_id={account.account_id}"):
            status, body = _get_json("/api/algo/orders" + query, as_blank)
            assert (status, body) == (403, {"error": "Customer session invalid - no customer_id"})
            status, body = _get_json("/api/algo/orders" + query, as_actuary)
            assert (status, body) == (403, {"error": "Access denied - invalid role"})

        # Staff who read the book read any account, and the whole list when none is named.
        assert listed(f"?account_id={theirs.account_id}", as_admin) == ["ORD-GATE-OTHER"]
        assert listed("", as_admin) == ["ORD-GATE-OTHER", "ORD-GATE-OWNER-ID", "ORD-GATE-OWNER"]

        # Signed out, or with a token that is no session, outside test mode.
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        for query in ("", f"?account_id={account.account_id}", "?account_id=SAV-NOT-THERE"):
            for headers in (None, as_nobody):
                status, body = _get_json("/api/algo/orders" + query, headers)
                assert (status, body) == (401, {"error": "Unauthorized"}), query
        assert listed(f"?account_id={account.account_id}", as_owner) == ["ORD-GATE-OWNER"]
    finally:
        for token in ("owner", "other", "blank", "admin", "actuary"):
            portal.SESSIONS.pop(f"phins_gate_{token}", None)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.portfolio_service.accounts.pop(theirs.account_id, None)


def test_a_bot_cycle_is_run_only_by_the_holder_of_the_account_the_bot_trades(monkeypatch):
    import web_portal.server as portal
    from types import SimpleNamespace

    _keep_injected_portal_state()
    owner, other = "CUST-GATE-5", "CUST-GATE-6"
    account, theirs, _orders = _owned_savings_books(portal, monkeypatch, owner, other)
    algo = portal.algo_trading_service
    as_owner = _trade_session(portal, "phins_gate_owner", "customer", owner)
    as_other = _trade_session(portal, "phins_gate_other", "customer", other)
    as_admin = _trade_session(portal, "phins_gate_admin", "admin")
    # One bot on the savings account, one on the customer id. Each says it belongs to the other customer:
    # what the bot was created with does not decide who runs it.
    monkeypatch.setitem(algo.bots, "BOT-GATE-ACCOUNT", SimpleNamespace(account_id=account.account_id, customer_id=other))
    monkeypatch.setitem(algo.bots, "BOT-GATE-CUSTOMER", SimpleNamespace(account_id=owner, customer_id=other))
    ran = []
    monkeypatch.setattr(algo, "run_bot_cycle", lambda bot_id: ran.append(bot_id) or [])
    try:
        for bot_id in ("BOT-GATE-ACCOUNT", "BOT-GATE-CUSTOMER", "BOT-NOT-THERE"):
            status, body = _post_json("/api/algo/bots/run-cycle", {"bot_id": bot_id}, headers=as_other)
            assert (status, body) == (403, {"error": "Access denied - you can only modify your own trading bot"})
            status, body = _post_json("/api/algo/bots/run-cycle", {"bot_id": bot_id}, headers=as_admin)
            assert (status, body) == (403, {"error": "Access denied"})
        assert ran == []

        for bot_id in ("BOT-GATE-ACCOUNT", "BOT-GATE-CUSTOMER"):
            status, body = _post_json("/api/algo/bots/run-cycle", {"bot_id": bot_id}, headers=as_owner)
            assert (status, body) == (200, {"success": True, "bot_id": bot_id, "results": []})
        assert ran == ["BOT-GATE-ACCOUNT", "BOT-GATE-CUSTOMER"]
        # The holder's own session does not run a bot that is not there.
        status, body = _post_json("/api/algo/bots/run-cycle", {"bot_id": "BOT-NOT-THERE"}, headers=as_owner)
        assert status == 403, body

        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        for bot_id in ("BOT-GATE-ACCOUNT", "BOT-NOT-THERE"):
            status, body = _post_json("/api/algo/bots/run-cycle", {"bot_id": bot_id})
            assert (status, body) == (401, {"error": "Unauthorized"})
        assert ran == ["BOT-GATE-ACCOUNT", "BOT-GATE-CUSTOMER"]
    finally:
        for token in ("owner", "other", "admin"):
            portal.SESSIONS.pop(f"phins_gate_{token}", None)
        portal.portfolio_service.accounts.pop(account.account_id, None)
        portal.portfolio_service.accounts.pop(theirs.account_id, None)


def _gate_bot(monkeypatch, portal, bot_id, account_id, said_customer):
    """A bot on ``account_id`` that says it belongs to ``said_customer``."""
    from services.algo_trading_service import TradingBot, TradingStrategy

    bot = TradingBot(bot_id=bot_id, account_id=account_id, name=bot_id,
                     strategy=TradingStrategy.MOMENTUM, symbols=["SPY"])
    bot.customer_id = said_customer
    monkeypatch.setitem(portal.algo_trading_service.bots, bot_id, bot)
    return bot


def _gate_sessions(portal, monkeypatch, owner, other):
    # Each route is asked by every caller, which is more requests than the test-mode limit of one minute.
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    return {
        "owner": _trade_session(portal, "phins_gate_owner", "customer", owner),
        "other": _trade_session(portal, "phins_gate_other", "customer", other),
        "blank": _trade_session(portal, "phins_gate_blank", "customer"),
        "admin": _trade_session(portal, "phins_gate_admin", "admin"),
        "accountant": _trade_session(portal, "phins_gate_accountant", "accountant"),
        "actuary": _trade_session(portal, "phins_gate_actuary", "actuary"),
        "agent": _trade_session(portal, "phins_gate_agent", "agent"),
    }


def _close_gate_books(portal, sessions, accounts, customers, bots_before):
    for name in sessions:
        portal.SESSIONS.pop(f"phins_gate_{name}", None)
    for held in accounts:
        portal.portfolio_service.accounts.pop(held.account_id, None)
    for bot_id in set(portal.algo_trading_service.bots) - bots_before:
        portal.algo_trading_service.bots.pop(bot_id, None)
    for customer_id in customers:
        portal.INVESTMENT_ACCOUNTS.pop(customer_id, None)


NOT_YOUR_BOT = {"error": "Access denied - you can only modify your own trading bot"}


def test_a_trading_bot_is_started_changed_and_removed_only_by_the_holder_of_its_account(monkeypatch):
    import web_portal.server as portal
    from dataclasses import asdict

    _keep_injected_portal_state()
    owner, other = "CUST-GATE-7", "CUST-GATE-8"
    account, theirs, _orders = _owned_savings_books(portal, monkeypatch, owner, other)
    algo = portal.algo_trading_service
    bots_before = set(algo.bots)
    sessions = _gate_sessions(portal, monkeypatch, owner, other)
    # Each bot says it belongs to the other customer: the account it is on decides, not that.
    on_account = _gate_bot(monkeypatch, portal, "BOT-GATE-ACCOUNT", account.account_id, other)
    on_customer = _gate_bot(monkeypatch, portal, "BOT-GATE-CUSTOMER", owner, other)
    on_theirs = _gate_bot(monkeypatch, portal, "BOT-GATE-THEIRS", theirs.account_id, owner)
    replayed = []
    monkeypatch.setattr(algo, "simulate_bot_trades",
                        lambda bot_id, days=30: replayed.append((bot_id, days)) or {"bot_id": bot_id, "days": days})
    routes = (("/api/algo/bots/stop", {}),
              ("/api/algo/bots/start", {}),
              ("/api/algo/bots/update", {"name": "Renamed", "max_daily_trades": 3, "symbols": ["BTC"]}),
              ("/api/algo/bots/simulate", {"days": 5}),
              ("/api/algo/bots/delete", {}))
    as_stored = {bot.bot_id: asdict(bot) for bot in (on_account, on_customer, on_theirs)}

    def unchanged():
        return ({bot_id: asdict(algo.bots[bot_id]) for bot_id in as_stored if bot_id in algo.bots} == as_stored
                and replayed == [])

    try:
        for path, change in routes:
            for bot_id in ("BOT-GATE-ACCOUNT", "BOT-GATE-CUSTOMER", "BOT-NOT-THERE"):
                for name in ("other", "blank"):
                    status, body = _post_json(path, dict(change, bot_id=bot_id), headers=sessions[name])
                    assert (status, body) == (403, NOT_YOUR_BOT), (path, bot_id, name)
                for name in ("admin", "accountant", "actuary", "agent"):
                    status, body = _post_json(path, dict(change, bot_id=bot_id), headers=sessions[name])
                    assert (status, body) == (403, {"error": "Access denied"}), (path, bot_id, name)
            # The holder's own session does not reach someone else's bot, or one that is not there.
            for bot_id in ("BOT-GATE-THEIRS", "BOT-NOT-THERE"):
                status, body = _post_json(path, dict(change, bot_id=bot_id), headers=sessions["owner"])
                assert (status, body) == (403, NOT_YOUR_BOT), (path, bot_id)
        assert unchanged()

        # Signed out, outside test mode: nobody is told whether the bot exists.
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        for path, change in routes:
            for bot_id in ("BOT-GATE-ACCOUNT", "BOT-NOT-THERE"):
                status, body = _post_json(path, dict(change, bot_id=bot_id))
                assert (status, body) == (401, {"error": "Unauthorized"}), (path, bot_id)
        assert unchanged()

        # The holder: a bot on the savings account and a bot on the customer id.
        for bot in (on_account, on_customer):
            bot_id = bot.bot_id
            status, body = _post_json("/api/algo/bots/stop", {"bot_id": bot_id}, headers=sessions["owner"])
            assert (status, body) == (200, {"success": True, "bot_id": bot_id, "status": "stopped"})
            assert bot.is_active is False
            status, body = _post_json("/api/algo/bots/start", {"bot_id": bot_id}, headers=sessions["owner"])
            assert (status, body) == (200, {"success": True, "bot_id": bot_id, "status": "running"})
            assert bot.is_active is True
            status, body = _post_json("/api/algo/bots/update", dict(routes[2][1], bot_id=bot_id),
                                      headers=sessions["owner"])
            assert status == 200 and body["success"] is True and body["bot"]["name"] == "Renamed", body
            assert (bot.name, bot.max_daily_trades, bot.symbols) == ("Renamed", 3, ["BTC"])
            status, body = _post_json("/api/algo/bots/simulate", {"bot_id": bot_id, "days": 5},
                                      headers=sessions["owner"])
            assert (status, body) == (200, {"bot_id": bot_id, "days": 5})
            status, body = _post_json("/api/algo/bots/delete", {"bot_id": bot_id}, headers=sessions["owner"])
            assert (status, body) == (200, {"success": True})
            assert bot_id not in algo.bots
        assert replayed == [("BOT-GATE-ACCOUNT", 5), ("BOT-GATE-CUSTOMER", 5)]
        # The other customer's bot was never touched.
        assert asdict(algo.bots["BOT-GATE-THEIRS"]) == as_stored["BOT-GATE-THEIRS"]

        # A test-mode probe with no session is answered as before.
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", True)
        status, body = _post_json("/api/algo/bots/start", {"bot_id": "BOT-NOT-THERE"})
        assert (status, body) == (200, {"success": False, "error": "Bot not found"})
        status, body = _post_json("/api/algo/bots/delete", {"bot_id": "BOT-NOT-THERE"})
        assert (status, body) == (404, {"error": "Bot not found"})
    finally:
        _close_gate_books(portal, sessions, (account, theirs), (owner, other), bots_before)


def test_a_trading_bot_is_put_on_an_account_only_by_the_holder_of_that_account(monkeypatch):
    import web_portal.server as portal
    import services.algo_trading_service as algo_module
    from types import SimpleNamespace

    _keep_injected_portal_state()
    owner, other = "CUST-GATE-9", "CUST-GATE-10"
    account, theirs, _orders = _owned_savings_books(portal, monkeypatch, owner, other)
    algo = portal.algo_trading_service
    bots_before = set(algo.bots)
    sessions = _gate_sessions(portal, monkeypatch, owner, other)
    recorded = []
    monkeypatch.setattr(portal, "record_transaction",
                        lambda **row: recorded.append((row["customer_id"], row["tx_type"])) or {})
    monkeypatch.setattr(algo, "simulate_bot_trades", lambda bot_id, days=30: {"bot_id": bot_id})
    monkeypatch.setattr(algo_module, "_profit_engine", SimpleNamespace(
        get_customer_trading_summary=lambda customer_id: {"customer_id": customer_id}))
    demo_templates = {"conservative_dca", "balanced_momentum", "crypto_swing"}
    templates = [template["bot_id"] for template in algo.get_smart_bot_templates()]
    # A template the demo does not use, so its bot id is not reused within the same second.
    template = next((name for name in templates if name not in demo_templates), templates[0])
    on_account = (("/api/algo/bots/create", {"name": "Gate bot", "strategy": "momentum", "symbols": ["SPY"],
                                             "auto_start": True}),
                  ("/api/algo/smart-bots/create", {"template_id": template}))
    for_customer = (("/api/algo/activate-demo", {}),
                    ("/api/algo/activate-profits", {"risk_level": "low", "initial_capital": 500}))

    def new_bots():
        return {bot_id: algo.bots[bot_id] for bot_id in set(algo.bots) - bots_before}

    try:
        for path, change in on_account:
            for account_id in (account.account_id, owner, "SAV-NOT-THERE"):
                # A customer id sent beside the account does not open it.
                sent = dict(change, account_id=account_id, customer_id=other)
                for name in ("other", "blank"):
                    status, body = _post_json(path, sent, headers=sessions[name])
                    assert (status, body) == (403, NOT_YOUR_BOT), (path, account_id, name)
                for name in ("admin", "accountant", "actuary", "agent"):
                    status, body = _post_json(path, sent, headers=sessions[name])
                    assert (status, body) == (403, {"error": "Access denied"}), (path, account_id, name)
            for account_id in (theirs.account_id, other):
                status, body = _post_json(path, dict(change, account_id=account_id), headers=sessions["owner"])
                assert (status, body) == (403, NOT_YOUR_BOT), (path, account_id)
        for path, change in for_customer:
            for name, expected in (("other", NOT_YOUR_BOT), ("blank", NOT_YOUR_BOT),
                                   ("admin", {"error": "Access denied"}), ("agent", {"error": "Access denied"})):
                status, body = _post_json(path, dict(change, customer_id=owner), headers=sessions[name])
                assert (status, body) == (403, expected), (path, name)
            status, body = _post_json(path, dict(change, customer_id=other), headers=sessions["owner"])
            assert (status, body) == (403, NOT_YOUR_BOT), path
        assert new_bots() == {} and recorded == []
        assert owner not in portal.INVESTMENT_ACCOUNTS and other not in portal.INVESTMENT_ACCOUNTS

        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        for path, change in on_account:
            for account_id in (account.account_id, "SAV-NOT-THERE"):
                status, body = _post_json(path, dict(change, account_id=account_id))
                assert (status, body) == (401, {"error": "Unauthorized"}), (path, account_id)
        for path, change in for_customer:
            status, body = _post_json(path, dict(change, customer_id=owner))
            assert (status, body) == (401, {"error": "Unauthorized"}), path
        assert new_bots() == {} and recorded == []

        # The holder, on the savings account: the bot is tracked under the holder, not the id sent beside it.
        status, body = _post_json("/api/algo/bots/create",
                                  dict(on_account[0][1], account_id=account.account_id, customer_id=other),
                                  headers=sessions["owner"])
        assert status == 201 and body["success"] is True, body
        created = algo.bots[body["bot_id"]]
        assert (created.account_id, created.customer_id, created.is_active) == (account.account_id, owner, True)
        # The holder, on their customer id.
        status, body = _post_json("/api/algo/smart-bots/create", {"account_id": owner, "template_id": template},
                                  headers=sessions["owner"])
        assert status == 200 and body["success"] is True, body
        assert algo.bots[body["bot"]["bot_id"]].account_id == owner
        assert recorded == [(owner, "algo_bot_created")]
        status, body = _post_json("/api/algo/activate-demo", {"customer_id": owner}, headers=sessions["owner"])
        assert status == 200 and len(body["bots_created"]) == len(demo_templates & set(templates)), body
        status, body = _post_json("/api/algo/activate-profits", dict(for_customer[1][1], customer_id=owner),
                                  headers=sessions["owner"])
        assert status == 200, body
        assert recorded == [(owner, "algo_bot_created"), (owner, "algo_profit_activated")]
        assert len(new_bots()) >= 3
        assert {bot.account_id for bot in new_bots().values()} == {account.account_id, owner}
        assert other not in portal.INVESTMENT_ACCOUNTS
        # A request that names no account is still answered as before.
        status, body = _post_json("/api/algo/bots/create", {"name": "No account"}, headers=sessions["owner"])
        assert (status, body) == (400, {"error": "account_id is required"})
    finally:
        _close_gate_books(portal, sessions, (account, theirs), (owner, other), bots_before)


def test_trading_bots_are_read_by_the_holder_of_their_account_and_by_staff_who_read_the_book(monkeypatch):
    import web_portal.server as portal

    _keep_injected_portal_state()
    owner, other = "CUST-GATE-11", "CUST-GATE-12"
    account, theirs, _orders = _owned_savings_books(portal, monkeypatch, owner, other)
    algo = portal.algo_trading_service
    bots_before = set(algo.bots)
    sessions = _gate_sessions(portal, monkeypatch, owner, other)
    ours = {"BOT-GATE-ACCOUNT", "BOT-GATE-CUSTOMER", "BOT-GATE-THEIRS"}
    _gate_bot(monkeypatch, portal, "BOT-GATE-ACCOUNT", account.account_id, other)
    _gate_bot(monkeypatch, portal, "BOT-GATE-CUSTOMER", owner, other)
    _gate_bot(monkeypatch, portal, "BOT-GATE-THEIRS", theirs.account_id, owner)
    monkeypatch.setattr(algo, "get_market_overview", lambda: {})
    not_yours = {"error": "Access denied - you can only access your own trading bots"}

    def listed(query, name):
        status, body = _get_json("/api/algo/bots" + query, sessions[name] if name else None)
        assert status == 200, (query, name, body)
        return sorted(bot["bot_id"] for bot in body["bots"] if bot["bot_id"] in ours)

    def counted(query, name):
        status, body = _get_json("/api/algo/bots/stats" + query, sessions[name] if name else None)
        assert status == 200, (query, name, body)
        return body["total_bots"]

    def shown(query, name):
        status, body = _get_json("/api/algo/dashboard" + query, sessions[name] if name else None)
        assert status == 200, (query, name, body)
        return body["all_bots_count"], body["bot_stats"]["total_bots"]

    try:
        # The holder: one account, their customer id, and with no account named all of theirs and no others.
        assert listed(f"?account_id={account.account_id}", "owner") == ["BOT-GATE-ACCOUNT"]
        assert listed(f"?account_id={owner}", "owner") == ["BOT-GATE-CUSTOMER"]
        assert listed("", "owner") == ["BOT-GATE-ACCOUNT", "BOT-GATE-CUSTOMER"]
        assert listed("", "other") == ["BOT-GATE-THEIRS"]
        status, body = _get_json("/api/algo/bots", sessions["owner"])
        assert {bot["account_id"] for bot in body["bots"]} == {account.account_id, owner}
        assert counted(f"?account_id={account.account_id}", "owner") == 1
        assert (counted("", "owner"), counted("", "other")) == (2, 1)
        assert algo.get_all_bot_stats(account_ids=set())["total_bots"] == 0
        assert (shown("", "owner"), shown(f"?customer_id={owner}", "owner")) == ((2, 2), (2, 2))
        assert shown("", "other") == (1, 1)
        for bot_id in ("BOT-GATE-ACCOUNT", "BOT-GATE-CUSTOMER"):
            status, body = _get_json(f"/api/algo/bots/performance?bot_id={bot_id}", sessions["owner"])
            assert status == 200 and body["bot_id"] == bot_id, body

        # Another customer's account, their customer id, an account nobody holds; their bot, a bot that is not there.
        for account_id in (theirs.account_id, other, "SAV-NOT-THERE"):
            for path in ("/api/algo/bots", "/api/algo/bots/stats"):
                status, body = _get_json(f"{path}?account_id={account_id}", sessions["owner"])
                assert (status, body) == (403, not_yours), (path, account_id)
        for bot_id in ("BOT-GATE-THEIRS", "BOT-NOT-THERE"):
            status, body = _get_json(f"/api/algo/bots/performance?bot_id={bot_id}", sessions["owner"])
            assert (status, body) == (403, not_yours), bot_id
        # A customer session with no customer id, and a role that does not read a customer's book.
        for path in ("/api/algo/bots", f"/api/algo/bots?account_id={account.account_id}",
                     "/api/algo/bots/stats", f"/api/algo/bots/stats?account_id={account.account_id}",
                     "/api/algo/bots/performance?bot_id=BOT-GATE-ACCOUNT", "/api/algo/dashboard"):
            status, body = _get_json(path, sessions["blank"])
            assert (status, body) == (403, {"error": "Customer session invalid - no customer_id"}), path
            status, body = _get_json(path, sessions["actuary"])
            assert (status, body) == (403, {"error": "Access denied - invalid role"}), path

        # Staff who read the book read any account, and the whole list when none is named.
        for name in ("admin", "accountant"):
            assert listed(f"?account_id={theirs.account_id}", name) == ["BOT-GATE-THEIRS"]
            assert listed("", name) == sorted(ours)
            assert counted("", name) == len(algo.bots) >= 3
            assert shown("", name) == (len(algo.bots), len(algo.bots))
            assert shown(f"?customer_id={owner}", name) == (2, 2)
            status, body = _get_json("/api/algo/bots/performance?bot_id=BOT-GATE-THEIRS", sessions[name])
            assert status == 200 and body["bot_id"] == "BOT-GATE-THEIRS", body
            status, body = _get_json("/api/algo/bots/performance?bot_id=BOT-NOT-THERE", sessions[name])
            assert (status, body) == (200, {"error": "Bot not found"})
        # A test-mode probe with no session is answered as before.
        assert listed("", None) == sorted(ours) and counted("", None) == len(algo.bots)

        # Signed out, or with a token that is no session, outside test mode.
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        for path in ("/api/algo/bots", f"/api/algo/bots?account_id={account.account_id}",
                     "/api/algo/bots?account_id=SAV-NOT-THERE", "/api/algo/bots/stats",
                     f"/api/algo/bots/stats?account_id={account.account_id}",
                     "/api/algo/bots/performance?bot_id=BOT-GATE-ACCOUNT",
                     "/api/algo/bots/performance?bot_id=BOT-NOT-THERE", "/api/algo/dashboard"):
            for headers in (None, {"Authorization": "Bearer phins_gate_no_such_session"}):
                status, body = _get_json(path, headers)
                assert (status, body) == (401, {"error": "Unauthorized"}), path
        assert listed(f"?account_id={account.account_id}", "owner") == ["BOT-GATE-ACCOUNT"]
    finally:
        _close_gate_books(portal, sessions, (account, theirs), (owner, other), bots_before)


def test_a_profit_cycle_is_run_and_read_only_for_the_customer_it_credits(monkeypatch):
    import web_portal.server as portal
    import services.algo_trading_service as algo_module

    _keep_injected_portal_state()
    owner, other = "CUST-GATE-13", "CUST-GATE-14"
    account, theirs, _orders = _owned_savings_books(portal, monkeypatch, owner, other)
    algo = portal.algo_trading_service
    bots_before = set(algo.bots)
    sessions = _gate_sessions(portal, monkeypatch, owner, other)
    ran, read, recorded, rebalanced = [], [], [], []

    class _Engine:
        def run_profit_cycle(self, customer_id, account_id):
            ran.append((customer_id, account_id))
            return {"customer_id": customer_id, "timestamp": "2026-12-21T10:00:00",
                    "trades_closed": [{"is_winner": True}], "total_profit_this_cycle": 12.5}

        def get_real_time_profits(self, customer_id):
            read.append(("realtime", customer_id))
            return {"customer_id": customer_id, "unrealized_pnl": 1.0}

        def get_customer_trading_summary(self, customer_id):
            read.append(("summary", customer_id))
            return {"customer_id": customer_id, "total_trades": 4}

    monkeypatch.setattr(algo_module, "_profit_engine", _Engine())
    monkeypatch.setattr(portal, "record_transaction",
                        lambda **row: recorded.append((row["customer_id"], row["tx_type"], row["amount"])) or {})
    monkeypatch.setattr(algo, "auto_rebalance",
                        lambda account_id, tolerance_pct=5.0: rebalanced.append(account_id) or [{"action": "buy"}])
    cycle = "/api/algo/run-profit-cycle"
    not_yours = {"error": "Access denied - you can only modify your own algo trading"}
    not_your_read = {"error": "Access denied - you can only access your own algo trading profits"}
    not_your_account = {"error": "Access denied - you can only modify your own savings account"}
    reads = ("/api/algo/profits/realtime", "/api/algo/profits/summary")
    try:
        # The cycle credits the named customer, so only that customer runs it.
        for name in ("other", "blank"):
            status, body = _post_json(cycle, {"customer_id": owner}, headers=sessions[name])
            assert (status, body) == (403, not_yours), name
        for name in ("admin", "accountant", "actuary", "agent"):
            status, body = _post_json(cycle, {"customer_id": owner}, headers=sessions[name])
            assert (status, body) == (403, {"error": "Access denied"}), name
        status, body = _post_json(cycle, {"customer_id": other}, headers=sessions["owner"])
        assert (status, body) == (403, not_yours)
        # Their own customer id does not run the bots on an account they do not hold.
        for account_id in (theirs.account_id, other, "SAV-NOT-THERE"):
            status, body = _post_json(cycle, {"customer_id": owner, "account_id": account_id},
                                      headers=sessions["owner"])
            assert (status, body) == (403, not_yours), account_id
            # The same holds for a test-mode probe with no session: the credit follows the account.
            status, body = _post_json(cycle, {"customer_id": owner, "account_id": account_id})
            assert (status, body) == (403, not_yours), account_id
        assert ran == [] and recorded == []
        assert owner not in portal.INVESTMENT_ACCOUNTS and other not in portal.INVESTMENT_ACCOUNTS

        # A customer's trading result is read by that customer and by staff who read the book.
        for path in reads:
            status, body = _post_json(path, {"customer_id": owner}, headers=sessions["other"])
            assert (status, body) == (403, not_your_read), path
            status, body = _post_json(path, {"customer_id": owner}, headers=sessions["blank"])
            assert (status, body) == (403, {"error": "Customer session invalid - no customer_id"}), path
            status, body = _post_json(path, {"customer_id": owner}, headers=sessions["actuary"])
            assert (status, body) == (403, {"error": "Access denied - invalid role"}), path
        assert read == []
        for name in ("owner", "admin", "accountant"):
            status, body = _post_json(reads[0], {"customer_id": owner}, headers=sessions[name])
            assert (status, body) == (200, {"customer_id": owner, "unrealized_pnl": 1.0}), name
            status, body = _post_json(reads[1], {"customer_id": owner}, headers=sessions[name])
            assert (status, body) == (200, {"customer_id": owner, "total_trades": 4}), name
        assert read == [("realtime", owner), ("summary", owner)] * 3

        # The rebalance answer is worked from the account, so only its holder asks for it.
        for account_id in (account.account_id, owner, "SAV-NOT-THERE", None):
            for name in ("other", "blank"):
                status, body = _post_json("/api/algo/rebalance", {"account_id": account_id}, headers=sessions[name])
                assert (status, body) == (403, not_your_account), (account_id, name)
            status, body = _post_json("/api/algo/rebalance", {"account_id": account_id}, headers=sessions["admin"])
            assert (status, body) == (403, {"error": "Access denied"}), account_id
        status, body = _post_json("/api/algo/rebalance", {"account_id": theirs.account_id}, headers=sessions["owner"])
        assert (status, body) == (403, not_your_account)
        assert rebalanced == []
        status, body = _post_json("/api/algo/rebalance", {"account_id": account.account_id}, headers=sessions["owner"])
        assert (status, body) == (200, {"success": True, "account_id": account.account_id,
                                        "actions": [{"action": "buy"}]})
        assert rebalanced == [account.account_id]

        # Signed out, outside test mode.
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        for path, sent in ((cycle, {"customer_id": owner}), (reads[0], {"customer_id": owner}),
                           (reads[1], {"customer_id": owner}),
                           ("/api/algo/rebalance", {"account_id": account.account_id}),
                           ("/api/algo/rebalance", {"account_id": "SAV-NOT-THERE"})):
            status, body = _post_json(path, sent)
            assert (status, body) == (401, {"error": "Unauthorized"}), path
        assert ran == [] and recorded == [] and rebalanced == [account.account_id]

        # The customer runs it on their customer id and on the savings account they hold.
        status, body = _post_json(cycle, {"customer_id": owner}, headers=sessions["owner"])
        assert status == 200 and body["total_profit_this_cycle"] == 12.5, body
        status, body = _post_json(cycle, {"customer_id": owner, "account_id": account.account_id},
                                  headers=sessions["owner"])
        assert status == 200, body
        status, body = _post_json(cycle, {"customer_id": owner, "account_id": None}, headers=sessions["owner"])
        assert status == 200, body
        assert ran == [(owner, owner), (owner, account.account_id), (owner, owner)]
        assert portal.INVESTMENT_ACCOUNTS[owner]["algo_trading_profits"] == 37.5
        assert recorded == [(owner, "algo_trading_profit", 12.5)] * 3
        assert other not in portal.INVESTMENT_ACCOUNTS
    finally:
        _close_gate_books(portal, sessions, (account, theirs), (owner, other), bots_before)


def test_a_savings_account_is_read_by_its_holder_and_by_staff_who_read_the_book(monkeypatch):
    import web_portal.server as portal

    _keep_injected_portal_state()
    owner, other = "CUST-GATE-15", "CUST-GATE-16"
    account, theirs, _orders = _owned_savings_books(portal, monkeypatch, owner, other)
    bots_before = set(portal.algo_trading_service.bots)
    sessions = _gate_sessions(portal, monkeypatch, owner, other)
    read = []
    service = portal.portfolio_service
    monkeypatch.setattr(service, "generate_projections",
                        lambda account_id, years: read.append(("projections", account_id)) or {"years": years})
    monkeypatch.setattr(service, "generate_ai_recommendations",
                        lambda account_id: read.append(("recommendations", account_id)) or ["hold"])
    monkeypatch.setattr(service, "get_portfolio_summary",
                        lambda account_id: read.append(("portfolio", account_id)) or {"account_id": account_id})
    by_account = ("/api/savings/transactions", "/api/savings/projections", "/api/savings/recommendations")
    not_yours = {"error": "Access denied - you can only access your own savings account"}
    not_your_portfolio = {"error": "Access denied - can only view your own portfolio"}
    try:
        for path in by_account:
            for account_id in (account.account_id, "SAV-NOT-THERE"):
                query = f"{path}?account_id={account_id}"
                status, body = _get_json(query, sessions["other"])
                assert (status, body) == (403, not_yours), query
                for name in ("blank", "agent"):
                    status, body = _get_json(query, sessions[name])
                    assert (status, body) == (403, {"error": "Customer session invalid - no customer_id"}), query
                status, body = _get_json(query, sessions["actuary"])
                assert (status, body) == (403, {"error": "Access denied - invalid role"}), query
            # The account is on the customer, so the customer's id is not a key to it either.
            status, body = _get_json(f"{path}?account_id={other}", sessions["owner"])
            assert (status, body) == (403, not_yours), path
        # The portfolio by account id: the customer who holds the account, and staff.
        for account_id in (account.account_id, "SAV-NOT-THERE"):
            for name in ("other", "blank"):
                status, body = _get_json(f"/api/savings/portfolio?account_id={account_id}", sessions[name])
                assert (status, body) == (403, not_your_portfolio), (account_id, name)
            status, body = _get_json(f"/api/savings/portfolio?account_id={account_id}", sessions["agent"])
            assert (status, body) == (403, {"error": "Access denied"}), account_id
        status, body = _get_json(f"/api/savings/portfolio?customer_id={owner}", sessions["agent"])
        assert (status, body) == (403, {"error": "Access denied"})
        assert read == []

        # The holder.
        status, body = _get_json(f"/api/savings/transactions?account_id={account.account_id}", sessions["owner"])
        assert status == 200 and body["account_id"] == account.account_id, body
        assert body["total_transactions"] == len(account.transactions)
        status, body = _get_json(f"/api/savings/projections?account_id={account.account_id}&years=7", sessions["owner"])
        assert (status, body) == (200, {"years": 7})
        status, body = _get_json(f"/api/savings/recommendations?account_id={account.account_id}", sessions["owner"])
        assert (status, body) == (200, {"account_id": account.account_id, "recommendations": ["hold"]})
        status, body = _get_json(f"/api/savings/portfolio?account_id={account.account_id}", sessions["owner"])
        assert (status, body) == (200, {"account_id": account.account_id})
        status, body = _get_json("/api/savings/portfolio", sessions["owner"])
        assert (status, body) == (200, {"account_id": account.account_id})
        assert read == [("projections", account.account_id), ("recommendations", account.account_id),
                        ("portfolio", account.account_id), ("portfolio", account.account_id)]

        # Staff who read the book read any account; one that is not there is answered as before.
        for name in ("admin", "accountant"):
            for path in by_account:
                status, body = _get_json(f"{path}?account_id={theirs.account_id}", sessions[name])
                assert status == 200, (path, name, body)
            status, body = _get_json("/api/savings/transactions?account_id=SAV-NOT-THERE", sessions[name])
            assert (status, body) == (404, {"error": "Account not found"})
            status, body = _get_json(f"/api/savings/portfolio?account_id={theirs.account_id}", sessions[name])
            assert (status, body) == (200, {"account_id": theirs.account_id})
        # A request that names no account, and a test-mode probe with no session, are answered as before.
        status, body = _get_json("/api/savings/transactions", sessions["owner"])
        assert (status, body) == (400, {"error": "account_id required"})
        status, body = _get_json(f"/api/savings/transactions?account_id={account.account_id}")
        assert status == 200 and body["account_id"] == account.account_id, body

        # Signed out, or with a token that is no session, outside test mode.
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        read.clear()
        for path in by_account + ("/api/savings/portfolio",):
            for account_id in (account.account_id, "SAV-NOT-THERE"):
                for headers in (None, {"Authorization": "Bearer phins_gate_no_such_session"}):
                    status, body = _get_json(f"{path}?account_id={account_id}", headers)
                    assert (status, body) == (401, {"error": "Unauthorized"}), (path, account_id)
        assert read == []
    finally:
        _close_gate_books(portal, sessions, (account, theirs), (owner, other), bots_before)


# --- An amount that is not a finite number -----------------------------------------------------------------

NOT_FINITE_JSON = ("NaN", "Infinity", "-Infinity", "1e999", "-1e999")
NOT_FINITE_TEXT = ('"nan"', '"inf"', '"-inf"', '"Infinity"', '"1e999"')
NOT_FINITE_VALUES = (float("nan"), float("inf"), float("-inf"))
NOT_FINITE_REFUSAL = {"error": "A number in the request is not a finite number"}
NAN_CUSTOMER = "CUST-NAN-1"

# Each body carries "@" where the figure goes and "$SAV" where the customer's savings account id goes.
NOT_FINITE_ROUTES = [
    ("/api/admin/balance-sheet/deposit", {"amount": "@", "reserve_type": "claims_reserve"}),
    ("/api/admin/balance-sheet/transfer", {"amount": "@", "from_reserve": "operating_reserve",
                                           "to_reserve": "claims_reserve"}),
    ("/api/admin/balance-sheet/record-revenue", {"amount": "@", "category": "other_income"}),
    ("/api/admin/balance-sheet/record-expense", {"amount": "@", "category": "other_expenses"}),
    ("/api/billing/charge", {"customer_id": NAN_CUSTOMER, "amount": "@", "policy_id": "POL-NAN-1",
                             "payment_token": "tok_test"}),
    ("/api/payment/process", {"method": "credit_card", "amount": "@", "customer_id": NAN_CUSTOMER,
                              "card_number": "4242424242424242", "expiry_month": "12", "expiry_year": "2030",
                              "cvv": "123"}),
    ("/api/payment/paypal/create", {"amount": "@"}),
    ("/api/payment/apple-pay/session", {"amount": "@"}),
    ("/api/payment/google-pay/session", {"amount": "@"}),
    ("/api/payment/crypto/create", {"amount": "@", "crypto": "BTC", "customer_id": NAN_CUSTOMER}),
    ("/api/unified-payment/deposit", {"customer_id": NAN_CUSTOMER, "amount": "@", "destination": "investment",
                                      "payment_method": "internal_transfer", "source_account": "health_wallet"}),
    ("/api/unified-payment/validate", {"customer_id": NAN_CUSTOMER, "amount": "@", "destination": "investment",
                                       "payment_method": "internal_transfer", "source_account": "health_wallet"}),
    ("/api/health-wallet/deposit", {"customer_id": NAN_CUSTOMER, "amount": "@"}),
    ("/api/health-wallet/purchase", {"customer_id": NAN_CUSTOMER, "product_name": "Checkup", "quantity": 1,
                                     "amount": "@"}),
    ("/api/health-wallet/purchase", {"customer_id": NAN_CUSTOMER, "product_name": "Checkup", "quantity": "@",
                                     "amount": 10}),
    ("/api/marketplace/wallet/deposit", {"customer_id": NAN_CUSTOMER, "amount": "@"}),
    ("/api/marketplace/claim/pay", {"claim_id": "CLM-NAN-1", "customer_id": NAN_CUSTOMER, "policy_id": "POL-NAN-1",
                                    "amount": "@"}),
    ("/api/savings/deposit", {"account_id": "$SAV", "amount": "@", "customer_id": NAN_CUSTOMER}),
    ("/api/savings/withdraw", {"account_id": "$SAV", "amount": "@"}),
    ("/api/savings/invest", {"account_id": "$SAV", "symbol": "BTC", "amount": "@"}),
    ("/api/savings/sell", {"account_id": "$SAV", "symbol": "BTC", "quantity": "@"}),
    ("/api/savings/update-contribution", {"account_id": "$SAV", "monthly_contribution": "@"}),
    ("/api/savings/create-account", {"customer_id": NAN_CUSTOMER, "policy_id": "POL-NAN-2",
                                     "monthly_contribution": "@"}),
    ("/api/savings/create-account", {"customer_id": NAN_CUSTOMER, "policy_id": "POL-NAN-2",
                                     "savings_rate_pct": "@"}),
    ("/api/algo/trade", {"account_id": "$SAV", "customer_id": NAN_CUSTOMER, "symbol": "BTC", "side": "buy",
                         "amount": "@"}),
    ("/api/algo/trade", {"account_id": "$SAV", "customer_id": NAN_CUSTOMER, "symbol": "BTC", "side": "buy",
                         "amount": 10, "stop_loss_pct": "@"}),
    ("/api/algo/trade", {"account_id": "$SAV", "customer_id": NAN_CUSTOMER, "symbol": "BTC", "side": "buy",
                         "amount": 10, "take_profit_pct": "@"}),
    ("/api/algo/bots/create", {"account_id": "$SAV", "customer_id": NAN_CUSTOMER, "max_position_size": "@"}),
    ("/api/algo/bots/create", {"account_id": "$SAV", "customer_id": NAN_CUSTOMER, "stop_loss_pct": "@"}),
    ("/api/algo/bots/create", {"account_id": "$SAV", "customer_id": NAN_CUSTOMER, "take_profit_pct": "@"}),
    ("/api/algo/bots/create", {"account_id": "$SAV", "customer_id": NAN_CUSTOMER, "dca_amount": "@"}),
    ("/api/algo/activate-profits", {"customer_id": NAN_CUSTOMER, "initial_capital": "@"}),
    ("/api/algo/rebalance", {"account_id": "$SAV", "tolerance_pct": "@"}),
    ("/api/balance/transfer-to-algo", {"customer_id": NAN_CUSTOMER, "amount": "@", "source": "investment_account"}),
    ("/api/balance/transfer-to-algo", {"customer_id": NAN_CUSTOMER, "amount": "@", "source": "health_wallet"}),
    ("/api/balance/withdraw-from-algo", {"customer_id": NAN_CUSTOMER, "amount": "@",
                                         "destination": "investment_account"}),
    ("/api/portfolio/deposit-to-algo", {"customer_id": NAN_CUSTOMER, "amount": "@", "source": "investment"}),
    ("/api/portfolio/trade", {"customer_id": NAN_CUSTOMER, "symbol": "BTC", "type": "buy", "amount": "@"}),
    ("/api/portfolio/buy", {"customer_id": NAN_CUSTOMER, "symbol": "BTC", "amount": "@"}),
    ("/api/portfolio/sell", {"customer_id": NAN_CUSTOMER, "symbol": "BTC", "amount": "@"}),
    ("/api/portfolio/transfer", {"customer_id": NAN_CUSTOMER, "amount": "@", "from": "investment",
                                 "to": "algo_trading"}),
    ("/api/pipeline/deposit", {"customer_id": NAN_CUSTOMER, "amount": "@"}),
    ("/api/pipeline/allocate", {"customer_id": NAN_CUSTOMER, "amount": "@"}),
    ("/api/billing/create", {"policy_id": "POL-NAN-1", "amount_due": "@"}),
    ("/api/billing/pay", {"bill_id": "BILL-NAN-1", "amount": "@"}),
    ("/api/billing/customer-refund", {"bill_id": "BILL-NAN-2", "customer_id": NAN_CUSTOMER, "amount": "@"}),
    ("/api/billing/credits/withdraw", {"customer_id": NAN_CUSTOMER, "amount": "@"}),
    ("/api/billing/credits/transfer-to-wallet", {"customer_id": NAN_CUSTOMER, "amount": "@"}),
    ("/api/billing/credits/apply-to-bill", {"customer_id": NAN_CUSTOMER, "bill_id": "BILL-NAN-1", "amount": "@"}),
    ("/api/billing/auto-pay/configure", {"customer_id": NAN_CUSTOMER, "policy_id": "POL-NAN-1", "enabled": True,
                                         "max_amount": "@"}),
    ("/api/customer/payment", {"customer_id": NAN_CUSTOMER, "amount": "@"}),
    ("/api/customer/allocation", {"customer_id": NAN_CUSTOMER, "index_pct": "@", "bonds_pct": 30, "crypto_pct": 10}),
    ("/api/customer/allocation", {"customer_id": NAN_CUSTOMER, "wallet_pct": "@", "investment_pct": 65,
                                  "algo_pct": 5}),
    ("/api/customer/investment/deposit", {"customer_id": NAN_CUSTOMER, "amount": "@"}),
    ("/api/customer/action", {"customer_id": NAN_CUSTOMER, "action_type": "deposit", "amount": "@"}),
    ("/api/claims/create", {"policy_id": "POL-NAN-1", "customer_id": NAN_CUSTOMER, "claimed_amount": "@",
                            "description": "x"}),
    ("/api/claims/approve", {"id": "CLM-NAN-1", "approved_amount": "@"}),
    ("/api/claim/CLM-NAN-1/approve", {"approved_amount": "@"}),
    ("/api/policy/create", {"customer_id": NAN_CUSTOMER, "coverage_amount": "@"}),
    ("/api/policy/create", {"customer_id": NAN_CUSTOMER, "coverage_amount": 100000, "monthly_premium": "@"}),
    ("/api/policy/update", {"policy_id": "POL-NAN-1", "monthly_premium": "@"}),
    ("/api/policy/update", {"policy_id": "POL-NAN-1", "coverage_amount": "@"}),
    ("/api/policies/quote", {"coverage_amount": "@", "age": 40}),
    ("/api/policies/create_simple", {"customer_id": NAN_CUSTOMER, "coverage_amount": "@", "age": 40}),
    ("/api/underwriting/approve", {"id": "UW-NAN-1", "premium_adjustment": "@"}),
    ("/api/admin/cleanup-customer-pipeline", {"customer_id": NAN_CUSTOMER, "investment_adjustment": "@",
                                              "create_new_application": False}),
]

# Text here is junk the route already ignores: the policy is priced from the tables, as it is for "abc".
NOT_FINITE_TEXT_IGNORED = {("/api/policy/create", "monthly_premium")}


def _send_raw(path, text, headers=None, method="POST"):
    """Send ``text`` as the body unchanged, so a JSON number ``json.dumps`` cannot write can be sent."""
    import json
    import os
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen

    hdrs = {"Content-Type": "application/json"}
    hdrs.update(headers or {})
    request = Request(os.environ["TEST_BASE_URL"] + path, data=text.encode(), headers=hdrs, method=method)
    try:
        with urlopen(request, timeout=60) as response:
            raw, status = response.read().decode(), response.status
    except HTTPError as exc:
        raw, status = exc.read().decode(), exc.code
    try:
        return status, json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return status, {"error": raw}


_PORTAL_RUNTIME_ONLY = {"RATE_LIMIT", "BULK_RATE_LIMIT", "SESSIONS", "FAILED_LOGINS", "_REPEAT_LOG_STATE",
                        "MALICIOUS_ATTEMPTS", "SUSPICIOUS_PATTERNS", "BLOCKED_IPS", "_MEDIA_WEBHOOK_SEEN",
                        "BUSINESS_INQUIRY_NOTIFY_HITS"}


def _collect_not_finite(value, path, found, seen, depth=0):
    import math

    if isinstance(value, float):
        if not math.isfinite(value):
            found.add(path)
        return
    if depth > 9 or isinstance(value, (str, bytes, int, bool, type(None))) or id(value) in seen:
        return
    seen.add(id(value))
    if hasattr(value, "items") and hasattr(value, "keys"):
        try:
            items = list(value.items())
        except Exception:
            return
        for key, item in items:
            _collect_not_finite(item, f"{path}.{key}", found, seen, depth + 1)
    elif isinstance(value, (list, tuple, set)):
        for index, item in enumerate(list(value)):
            _collect_not_finite(item, f"{path}[{index}]", found, seen, depth + 1)
    elif hasattr(value, "__dict__") and type(value).__module__.split(".")[0] in (
            "services", "billing_engine", "accounting_engine", "web_portal"):
        for key, item in list(vars(value).items()):
            _collect_not_finite(item, f"{path}.{key}", found, seen, depth + 1)


def _not_finite_stored(portal):
    """Where a number that is not finite sits in the portal's stores and in the services it holds."""
    found, seen = set(), set()
    for name, value in list(vars(portal).items()):
        if name in _PORTAL_RUNTIME_ONLY or name.startswith("__") or isinstance(value, type):
            continue
        if type(value).__name__ in ("module", "function", "builtin_function_or_method"):
            continue
        _collect_not_finite(value, name, found, seen)
    return found


def _nan_books(portal, account, balances):
    """The customer's money, the records that price it, and the company sheet, as one comparable text."""
    import json

    customer_id = NAN_CUSTOMER
    sheet = {key: value for key, value in portal.PHINS_BALANCE_SHEET.items() if key != "transactions"}
    return json.dumps({
        "wallet": portal.HEALTH_WALLETS.get(customer_id),
        "investment": portal.INVESTMENT_ACCOUNTS.get(customer_id),
        "algo": balances.get(customer_id),
        "tracker_algo": portal.portfolio_tracker_service.algo_balances.get(customer_id),
        "marketplace_wallet": portal.marketplace.wallet_balances.get(customer_id) if portal.marketplace else None,
        "policy": portal.POLICIES.get("POL-NAN-1"),
        "bills": [portal.BILLING.get(bill_id) for bill_id in ("BILL-NAN-1", "BILL-NAN-2")],
        "bill_count": sum(1 for row in portal.BILLING.values() if row.get("customer_id") == customer_id),
        "claim": portal.CLAIMS.get("CLM-NAN-1"),
        "application": portal.UNDERWRITING_APPLICATIONS.get("UW-NAN-1"),
        "allocation": portal.CUSTOMER_ALLOCATIONS.get(customer_id),
        "savings_cash": account.balance,
        "savings_contribution": account.monthly_contribution,
        "savings_assets": [(asset.symbol, asset.quantity) for asset in account.assets],
        "savings_transactions": len(account.transactions),
        "sheet": sheet,
        "sheet_rows": len(portal.PHINS_BALANCE_SHEET.get("transactions") or []),
        "ledger_rows": sum(1 for row in portal.TRANSACTION_LEDGER.values()
                           if row.get("customer_id") == customer_id),
    }, sort_keys=True, default=str)


@pytest.fixture
def nan_books(monkeypatch):
    """One customer with a funded wallet, investment row, algo balance, savings account, policy, bills and claim."""
    import copy

    import web_portal.server as portal

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 1_000_000)
    customer_id = NAN_CUSTOMER
    balances = (portal.unified_balance_service.algo_trading_balances if portal.unified_balance_enabled
                else portal.portfolio_tracker_service.algo_balances)
    sessions = {
        "owner": _trade_session(portal, "phins_nan_owner", "customer", customer_id),
        "admin": _trade_session(portal, "phins_nan_admin", "admin"),
    }
    sheet_before = copy.deepcopy(dict(portal.PHINS_BALANCE_SHEET))
    bots_before = set(portal.algo_trading_service.bots) if portal.algo_trading_service else set()

    def seed():
        portal.CUSTOMERS[customer_id] = {"id": customer_id, "name": "Nan Books", "email": "nan@example.com"}
        portal.HEALTH_WALLETS[customer_id] = {"balance": 300.0, "transactions": []}
        portal.INVESTMENT_ACCOUNTS[customer_id] = {
            "balance": 200.0, "deposits": [], "balance_is_unallocated_cash": True,
            "index_value": 50.0, "bonds_value": 30.0, "crypto_value": 20.0}
        portal.POLICIES["POL-NAN-1"] = {
            "id": "POL-NAN-1", "customer_id": customer_id, "status": "active", "annual_premium": 1200.0,
            "monthly_premium": 100.0, "coverage_amount": 100000}
        portal.BILLING["BILL-NAN-1"] = {
            "id": "BILL-NAN-1", "customer_id": customer_id, "policy_id": "POL-NAN-1", "amount": 40.0,
            "amount_due": 40.0, "amount_paid": 0, "status": "outstanding"}
        portal.BILLING["BILL-NAN-2"] = {
            "id": "BILL-NAN-2", "customer_id": customer_id, "policy_id": "POL-NAN-1", "amount": 40.0,
            "amount_due": 40.0, "amount_paid": 40.0, "status": "paid", "paid_date": "2026-12-20T10:00:00"}
        portal.UNDERWRITING_APPLICATIONS["UW-NAN-1"] = {
            "id": "UW-NAN-1", "customer_id": customer_id, "policy_id": "POL-NAN-1", "status": "pending",
            "coverage_amount": 100000, "age": 40}
        portal.CLAIMS["CLM-NAN-1"] = {
            "id": "CLM-NAN-1", "customer_id": customer_id, "policy_id": "POL-NAN-1", "claimed_amount": 500.0,
            "status": "pending", "type": "general"}
        balances[customer_id] = {"available": 500.0, "in_positions": 0, "total_pnl": 0}
        portal.portfolio_tracker_service.algo_balances[customer_id] = {
            "available": 500.0, "in_positions": 0, "total_pnl": 0}
        portal.CUSTOMER_ALLOCATIONS.pop(customer_id, None)

    seed()
    account = portal.portfolio_service.create_savings_account(customer_id, "POL-NAN-1", 500.0)

    def reset():
        seed()
        account.balance, account.monthly_contribution = 500.0, 0.0
        del account.assets[:]

    yield {"portal": portal, "sessions": sessions, "account": account, "balances": balances, "reset": reset,
           "books": lambda: _nan_books(portal, account, balances)}

    portal.portfolio_service.accounts.pop(account.account_id, None)
    for store in (portal.CUSTOMERS, portal.HEALTH_WALLETS, portal.INVESTMENT_ACCOUNTS, balances,
                  portal.portfolio_tracker_service.algo_balances, portal.CUSTOMER_ALLOCATIONS):
        store.pop(customer_id, None)
    for store in (portal.POLICIES, portal.BILLING, portal.CLAIMS, portal.UNDERWRITING_APPLICATIONS,
                  portal.TRANSACTION_LEDGER, portal.NFT_LEDGER):
        for key in [key for key, row in list(store.items())
                    if isinstance(row, dict) and row.get("customer_id") == customer_id]:
            store.pop(key, None)
    if portal.marketplace:
        portal.marketplace.wallet_balances.pop(customer_id, None)
    if portal.algo_trading_service:
        for bot_id in set(portal.algo_trading_service.bots) - bots_before:
            portal.algo_trading_service.bots.pop(bot_id, None)
    portal.PHINS_BALANCE_SHEET.clear()
    portal.PHINS_BALANCE_SHEET.update(sheet_before)
    for token in ("phins_nan_owner", "phins_nan_admin"):
        portal.SESSIONS.pop(token, None)


def _nan_route_id(route):
    path, template = route
    return f"{path}[{next(key for key, value in template.items() if value == '@')}]"


def _nan_body(template, account, literal):
    import json

    filled = {key: (account.account_id if value == "$SAV" else value) for key, value in template.items()}
    return json.dumps(filled).replace('"@"', literal)


@pytest.mark.parametrize("route", NOT_FINITE_ROUTES, ids=_nan_route_id)
def test_a_json_number_that_is_not_finite_is_refused_and_no_book_moves(nan_books, route):
    """``NaN`` passes ``amount <= 0`` and ``amount > balance``; an infinity passes one side of every limit."""
    path, template = route
    portal = nan_books["portal"]
    already = _not_finite_stored(portal)
    for literal in NOT_FINITE_JSON:
        refused_as_not_finite = 0
        for who, headers in nan_books["sessions"].items():
            nan_books["reset"]()
            before = nan_books["books"]()
            status, body = _send_raw(path, _nan_body(template, nan_books["account"], literal), headers)
            if status != 403:  # the dashboard hierarchy turns this role away before the body is read
                assert (status, body) == (400, NOT_FINITE_REFUSAL), (path, literal, who)
                refused_as_not_finite += 1
            assert nan_books["books"]() == before, (path, literal, who)
        assert refused_as_not_finite, (path, literal)
    assert _not_finite_stored(portal) - already == set(), path


@pytest.mark.parametrize("route", NOT_FINITE_ROUTES, ids=_nan_route_id)
def test_text_that_reads_as_not_finite_is_answered_as_other_text_that_is_not_a_number(nan_books, route):
    """``float("nan")`` and ``float("inf")`` succeed, so a route that only calls ``float`` took them as amounts."""
    path, template = route
    field = next(key for key, value in template.items() if value == "@")
    portal = nan_books["portal"]
    already = _not_finite_stored(portal)
    for literal in NOT_FINITE_TEXT:
        for who, headers in nan_books["sessions"].items():
            nan_books["reset"]()
            before = nan_books["books"]()
            status, body = _send_raw(path, _nan_body(template, nan_books["account"], literal), headers)
            assert _not_finite_stored(portal) - already == set(), (path, literal, who, status, body)
            if (path, field) in NOT_FINITE_TEXT_IGNORED:
                continue
            assert status >= 400, (path, literal, who, body)
            assert nan_books["books"]() == before, (path, literal, who, status, body)


@pytest.mark.parametrize("path, payload, key", [
    ("/api/billing/charge", {"customer_id": NAN_CUSTOMER, "amount": "@", "policy_id": "POL-NAN-1",
                             "payment_token": "tok_test"}, "amount"),
    ("/api/payment/process", {"method": "credit_card", "amount": "@", "customer_id": NAN_CUSTOMER}, "amount"),
    ("/api/payment/paypal/create", {"amount": "@"}, "amount"),
    ("/api/payment/apple-pay/session", {"amount": "@"}, "amount"),
    ("/api/payment/google-pay/session", {"amount": "@"}, "amount"),
    ("/api/payment/crypto/create", {"amount": "@", "crypto": "BTC", "customer_id": NAN_CUSTOMER}, "amount"),
    ("/api/unified-payment/validate", {"customer_id": NAN_CUSTOMER, "amount": "@", "destination": "investment",
                                       "payment_method": "internal_transfer",
                                       "source_account": "health_wallet"}, "amount"),
    ("/api/marketplace/claim/pay", {"claim_id": "CLM-NAN-1", "customer_id": NAN_CUSTOMER,
                                    "policy_id": "POL-NAN-1", "amount": "@"}, "amount"),
    ("/api/billing/credits/withdraw", {"customer_id": NAN_CUSTOMER, "amount": "@"}, "amount"),
    ("/api/billing/credits/transfer-to-wallet", {"customer_id": NAN_CUSTOMER, "amount": "@"}, "amount"),
    ("/api/billing/credits/apply-to-bill", {"customer_id": NAN_CUSTOMER, "bill_id": "BILL-NAN-1",
                                            "amount": "@"}, "amount"),
    ("/api/billing/customer-refund", {"bill_id": "BILL-NAN-2", "customer_id": NAN_CUSTOMER,
                                      "amount": "@"}, "amount"),
    ("/api/billing/auto-pay/configure", {"customer_id": NAN_CUSTOMER, "policy_id": "POL-NAN-1", "enabled": True,
                                         "max_amount": "@"}, "max_amount"),
    ("/api/claim/CLM-NAN-1/approve", {"approved_amount": "@"}, "approved_amount"),
    ("/api/customer/allocation", {"customer_id": NAN_CUSTOMER, "index_pct": "@", "bonds_pct": 30,
                                  "crypto_pct": 10}, "index_pct"),
])
def test_an_amount_that_is_text_is_a_400_that_names_the_field(nan_books, path, payload, key):
    """These routes answered 500, or took the text as a figure; text that is not a number is the caller's error."""
    answers = []
    for literal in NOT_FINITE_TEXT + ('"abc"',):
        for who, headers in nan_books["sessions"].items():
            nan_books["reset"]()
            before = nan_books["books"]()
            status, body = _send_raw(path, _nan_body(payload, nan_books["account"], literal), headers)
            assert nan_books["books"]() == before, (path, literal, who)
            if status != 403:
                answers.append((literal, who, status, body))
    assert answers
    assert [row for row in answers if row[2:] != (400, {"error": f"{key} must be a number"})] == []


def test_a_claim_is_not_left_approved_when_its_approved_amount_is_not_a_number(nan_books):
    """The route marked the claim approved and then failed on the figure."""
    portal = nan_books["portal"]
    for literal in NOT_FINITE_JSON + NOT_FINITE_TEXT + ('"abc"',):
        nan_books["reset"]()
        status, _body = _send_raw("/api/claim/CLM-NAN-1/approve", '{"approved_amount": %s}' % literal,
                                  nan_books["sessions"]["admin"])
        claim = portal.CLAIMS["CLM-NAN-1"]
        assert (status, claim["status"], claim.get("approved_amount")) == (400, "pending", None), literal


def test_a_finite_number_still_reaches_the_route(nan_books):
    """The refusal is for the figure, not for the request: the same bodies with a number in them are served."""
    portal = nan_books["portal"]
    owner, admin = nan_books["sessions"]["owner"], nan_books["sessions"]["admin"]
    nan_books["reset"]()

    status, body = _send_raw("/api/health-wallet/deposit", '{"customer_id": "%s", "amount": 25.5}' % NAN_CUSTOMER,
                             owner)
    assert status == 200 and body.get("success") is True, body
    assert portal.HEALTH_WALLETS[NAN_CUSTOMER]["balance"] == 325.5

    status, body = _send_raw("/api/savings/withdraw",
                             '{"account_id": "%s", "amount": 1e2}' % nan_books["account"].account_id, owner)
    assert status == 200 and body.get("success") is True, body
    assert nan_books["account"].balance == 400.0

    status, body = _send_raw("/api/admin/balance-sheet/deposit", '{"amount": "75", "reserve_type": "claims_reserve"}',
                             admin)
    assert status == 200 and body.get("success") is True, body

    status, body = _send_raw("/api/billing/auto-pay/configure", json_text({
        "customer_id": NAN_CUSTOMER, "policy_id": "POL-NAN-1", "enabled": True, "max_amount": None}), owner)
    assert status != 400 or "must be a number" not in str(body.get("error")), body

    # A word that only looks like one of the refused numbers is text, and is served as text.
    status, body = _send_raw("/api/health-wallet/deposit", json_text({
        "customer_id": NAN_CUSTOMER, "amount": 1, "note": "NaN Infinity -Infinity 1e999"}), owner)
    assert status == 200 and body.get("success") is True, body


def json_text(value):
    import json

    return json.dumps(value)


# Early body reads: each of these sections reads the request before the shared reader does. The last value is
# the status a body of finite numbers gets where that answer writes nothing, as proof the route is still reached.
NOT_FINITE_EARLY_READS = [
    ("POST", "/api/delivery/request", "owner", None),
    ("POST", "/api/delivery/bid", "owner", None),
    ("POST", "/api/agent/invitations", "owner", 403),
    ("POST", "/api/admin/agents/commissions/clawback", "admin", None),
    ("POST", "/api/foundations", "owner", 400),
    ("POST", "/api/admin/ai-agents/thresholds/promote", "admin", 400),
    ("POST", "/api/admin/ai-bi/query", "admin", 400),
    ("POST", "/api/security/autopilot", "admin", 400),
    ("POST", "/api/chat-application/start", "owner", None),
    ("POST", "/api/claims-chat/start", "owner", None),
    ("POST", "/api/business-plan/factors", "admin", None),
    ("POST", "/api/actuarial/config", "admin", None),
    ("POST", "/api/actuarial/tables", "admin", 400),
    ("POST", "/api/actuarial/table-update", "admin", 400),
    ("POST", "/api/actuarial/simulate", "admin", None),
    ("POST", "/api/actuarial/reserves/project", "admin", 400),
    ("POST", "/api/actuarial/annuity-reserve/forecast", "admin", None),
    ("POST", "/api/actuarial/valuation", "admin", 404),
    ("POST", "/api/actuarial/savings-allocation", "admin", 404),
    ("POST", "/api/actuarial/phinsafe/bind", "admin", 409),
    ("POST", "/api/actuarial/ltc-life-research/stage", "admin", None),
    ("POST", "/api/actuarial/ltc-life-research/promote", "admin", None),
    ("POST", "/api/actuarial/reset-table", "admin", None),
    ("POST", "/api/actuarial/versions/restore", "admin", None),
    ("POST", "/api/actuarial/reconcile", "admin", None),
    ("POST", "/api/actuarial/uploaded-tables/use", "admin", None),
    ("POST", "/api/actuarial/uploaded-tables/cohort/remove", "admin", None),
    ("POST", "/api/actuarial/reports/export", "admin", None),
    ("POST", "/api/terminal/bracket-order", "admin", None),
    ("POST", "/api/terminal/oco-order", "admin", None),
    ("POST", "/api/terminal/options/order", "admin", None),
    ("POST", "/api/customer/wallet-withdrawals", "owner", None),
    ("POST", "/api/admin/referral-rewards/plan", "admin", 400),
    ("POST", "/api/admin/cashflow/post-claim-transfers", "admin", None),
    ("PUT", "/api/admin/foundations/FND-NAN-1/members/MEM-NAN-1", "admin", None),
]


@pytest.mark.parametrize("method, path, who, served", NOT_FINITE_EARLY_READS,
                         ids=[f"{row[0]} {row[1]}" for row in NOT_FINITE_EARLY_READS])
def test_a_section_that_reads_the_body_itself_refuses_a_number_that_is_not_finite(nan_books, method, path, who,
                                                                                  served):
    portal = nan_books["portal"]
    already = _not_finite_stored(portal)
    headers = nan_books["sessions"][who]
    before = nan_books["books"]()
    for literal in NOT_FINITE_JSON:
        for body in ('{"amount": %s}' % literal, '{"rows": [{"a": 1}, {"rate": [0.5, %s]}]}' % literal):
            answer = _send_raw(path, body, headers, method=method)
            assert answer == (400, NOT_FINITE_REFUSAL), (path, body)
    if served is not None:
        status, body = _send_raw(path, '{"amount": 5, "rows": [{"rate": [0.5, 1e3]}]}', headers, method=method)
        assert status == served and body != NOT_FINITE_REFUSAL, (path, status, body)
    assert nan_books["books"]() == before
    assert _not_finite_stored(portal) - already == set()


# --- The movers refuse it themselves, whoever calls them -------------------------------------------------


@pytest.mark.parametrize("bad", NOT_FINITE_VALUES, ids=["nan", "inf", "-inf"])
def test_the_shared_debit_and_credit_leave_the_row_alone_for_an_amount_that_is_not_finite(bad):
    from services.savings_pipeline_service import credit_account_balance, debit_account_balance

    row = {"balance": 100.0}
    assert debit_account_balance(row, bad) is None
    assert credit_account_balance(row, bad) is None
    assert row == {"balance": 100.0}
    for text in ("nan", "inf", "-inf", "Infinity", "1e999"):
        assert debit_account_balance(row, text) is None and credit_account_balance(row, text) is None
        assert row == {"balance": 100.0}
    assert debit_account_balance(row, 40) == 60.0 and credit_account_balance(row, 15.5) == 75.5


@pytest.mark.parametrize("bad", NOT_FINITE_VALUES, ids=["nan", "inf", "-inf"])
def test_a_balance_that_is_not_finite_covers_no_debit(bad):
    """``inf`` covered any debit and stayed ``inf``; ``nan`` was written back as the new balance."""
    import math

    from services.savings_pipeline_service import debit_account_balance

    row = {"balance": bad}
    assert debit_account_balance(row, 10) is None
    assert row["balance"] is bad or (math.isnan(bad) and math.isnan(row["balance"]))


@pytest.mark.parametrize("bad", NOT_FINITE_VALUES + ("nan", None), ids=["nan", "inf", "-inf", "text", "none"])
def test_unified_balance_moves_nothing_for_an_amount_that_is_not_finite(bad):
    accounts = {"CUST-1": {"balance": 100.0, "balance_is_unallocated_cash": True}}
    service, recorded = _balance_service(accounts)
    service.health_wallets["CUST-1"] = {"balance": 80.0, "transactions": []}
    service.algo_trading_balances["CUST-1"] = {"available": 50.0, "in_positions": 0, "total_pnl": 0}
    refused = {"success": False, "error": "Amount must be a number"}

    for source in ("investment_account", "health_wallet"):
        assert service.transfer_to_algo_trading("CUST-1", bad, source=source) == refused
    for destination in ("investment_account", "health_wallet"):
        assert service.withdraw_from_algo_trading("CUST-1", bad, destination=destination) == refused
    assert accounts["CUST-1"] == {"balance": 100.0, "balance_is_unallocated_cash": True}
    assert service.health_wallets["CUST-1"] == {"balance": 80.0, "transactions": []}
    assert service.algo_trading_balances["CUST-1"] == {"available": 50.0, "in_positions": 0, "total_pnl": 0}
    assert recorded == [] and service.transaction_ledger == {} and service.nft_ledger == {}

    assert service.transfer_to_algo_trading("CUST-1", 30.0, source="investment_account")["success"] is True
    assert (accounts["CUST-1"]["balance"], service.algo_trading_balances["CUST-1"]["available"]) == (70.0, 80.0)


@pytest.mark.parametrize("bad", NOT_FINITE_VALUES + ("nan",), ids=["nan", "inf", "-inf", "text"])
def test_the_tracker_moves_nothing_for_an_amount_that_is_not_finite(bad):
    from services.portfolio_tracker_service import PortfolioType, TradeType

    tracker, recorded = _tracker(lambda symbols: {symbol: {"price": 10.0} for symbol in symbols})
    refused = {"success": False, "error": "Amount must be a number"}
    for debit_source in (True, False):
        assert tracker.deposit_to_algo("CUST-T", bad, "investment", debit_source=debit_source) == refused
    assert tracker.deposit_to_algo("CUST-T", bad, "health_wallet") == refused
    for trade_type in (TradeType.BUY, TradeType.SELL):
        for book in (PortfolioType.INVESTMENT, PortfolioType.ALGO_TRADING):
            assert tracker.execute_trade("CUST-T", "BTC", trade_type, bad, book) == refused
    assert tracker.investment_accounts == {"CUST-T": {"balance": 500.0}}
    assert tracker.algo_balances.get("CUST-T") in (None, {"available": 0, "in_positions": 0, "total_pnl": 0})
    assert not tracker.positions.get("CUST-T") and not tracker.trades.get("CUST-T") and recorded == []


@pytest.mark.parametrize("bad", NOT_FINITE_VALUES + ("nan",), ids=["nan", "inf", "-inf", "text"])
def test_the_savings_account_moves_nothing_for_an_amount_that_is_not_finite(bad):
    from services.investment_portfolio_service import InvestmentPortfolioService

    service = InvestmentPortfolioService()
    account = service.create_savings_account("CUST-NF", "POL-NF", 0.0)
    service.deposit(account.account_id, 200.0)
    quote = _live_quote("BTC", 10.0)
    bought = service.invest(account.account_id, "BTC", 50.0, quote=quote)
    assert bought["success"] is True, bought
    held = [(asset.symbol, asset.quantity) for asset in account.assets]
    rows = len(account.transactions)
    refused = {"success": False, "error": "Amount must be a number"}

    assert service.deposit(account.account_id, bad) == refused
    assert service.withdraw(account.account_id, bad) == refused
    for spend_cash in (True, False):
        assert service.invest(account.account_id, "BTC", bad, spend_cash=spend_cash, quote=quote) == refused
    assert service.sell_asset(account.account_id, "BTC", bad, quote=quote) == {
        "success": False, "error": "Quantity must be a number"}
    assert account.balance == 150.0
    assert [(asset.symbol, asset.quantity) for asset in account.assets] == held
    assert len(account.transactions) == rows


@pytest.mark.parametrize("bad", NOT_FINITE_VALUES + ("nan",), ids=["nan", "inf", "-inf", "text"])
def test_the_pipeline_and_the_marketplace_wallet_take_no_deposit_that_is_not_finite(bad):
    from services.marketplace_service import MarketplaceService

    pipeline = SavingsPipelineService()
    pipeline.create_pipeline_account("CUST-NF")
    before = repr(vars(pipeline.accounts["CUST-NF"]))
    assert pipeline.deposit_to_pipeline("CUST-NF", bad) == {
        "success": False, "error": "Deposit amount must be a number"}
    assert repr(vars(pipeline.accounts["CUST-NF"])) == before and pipeline.transactions == []

    marketplace = MarketplaceService()
    marketplace.wallet_balances["CUST-NF"] = 40.0
    assert marketplace.add_funds_to_wallet("CUST-NF", bad) == {"success": False, "error": "Invalid amount"}
    assert marketplace.wallet_balances == {"CUST-NF": 40.0} and marketplace.nft_registry == {}
    assert marketplace.add_funds_to_wallet("CUST-NF", 10.0)["success"] is True
    assert marketplace.wallet_balances["CUST-NF"] == 50.0


@pytest.mark.parametrize("bad", NOT_FINITE_VALUES, ids=["nan", "inf", "-inf"])
def test_the_billing_engine_writes_no_payment_or_refund_for_an_amount_that_is_not_finite(monkeypatch, bad):
    from billing_engine import BillingEngine

    import billing_engine

    monkeypatch.setattr(billing_engine.random, "random", lambda: 0.0)  # the demo gateway declines 1 in 20
    engine = BillingEngine()
    paid = engine.process_payment("CUST-NF", 100.0, "POL-NF")
    assert paid["success"] is True, paid
    rows = copy_of(engine.transactions)
    history = copy_of(engine.billing_history)

    refused = engine.process_payment("CUST-NF", bad, "POL-NF")
    assert (refused["success"], refused["error"]) == (False, "Amount must be a number")
    assert engine.refund_payment(paid["transaction_id"], bad) == {
        "success": False, "error": "Refund amount must be a number"}
    assert engine.transactions == rows and engine.billing_history == history


def copy_of(value):
    import copy

    return copy.deepcopy(value)


@pytest.mark.parametrize("bad", NOT_FINITE_VALUES + ("nan", "inf", "-inf", "1e999", 10 ** 400),
                         ids=["nan", "inf", "-inf", "text-nan", "text-inf", "text--inf", "text-1e999", "huge"])
def test_a_premium_adjustment_that_is_not_finite_is_no_adjustment(bad):
    """``max(-0.5, min(2.0, nan))`` is ``2.0``: NaN was billed as the largest loading there is."""
    from services.underwriting_integrity_service import apply_premium_adjustment

    def priced(adjustment):
        policy = {"id": "POL-NF", "annual_premium": 1200.0, "monthly_premium": 100.0}
        app = {"id": "UW-NF"}
        apply_premium_adjustment(policy=policy, app=app, adjustment=adjustment)
        return policy, app

    assert priced(bad) == priced(0)
    assert priced(0.25) != priced(0)


@pytest.mark.parametrize("field", ["wallet_pct", "investment_pct", "algo_pct", "index_pct", "bonds_pct",
                                   "crypto_pct"])
def test_an_allocation_percent_that_is_not_a_finite_number_is_refused_and_not_stored(field):
    import web_portal.server as portal

    _keep_injected_portal_state()
    customer_id = "CUST-NF-ALLOC"
    good = {"wallet_pct": 30, "investment_pct": 65, "algo_pct": 5, "index_pct": 60, "bonds_pct": 30,
            "crypto_pct": 10}
    try:
        stored = copy_of(portal.update_customer_allocation(customer_id, dict(good)))
        for bad in NOT_FINITE_VALUES + ("60", None, True):
            with pytest.raises(ValueError, match=f"{field} must be a number"):
                portal.update_customer_allocation(customer_id, {**good, field: bad})
            assert portal.CUSTOMER_ALLOCATIONS[customer_id] == stored
    finally:
        portal.CUSTOMER_ALLOCATIONS.pop(customer_id, None)


def test_is_finite_number_is_true_only_for_a_finite_number():
    from decimal import Decimal

    from services.agent_helpers import is_finite_number

    assert all(is_finite_number(value) for value in (0, 5, -2.5, 1e308, Decimal("3.10"), True))
    assert not any(is_finite_number(value) for value in (
        float("nan"), float("inf"), float("-inf"), Decimal("NaN"), Decimal("Infinity"), "5", "nan", None, [], {}))
    assert is_finite_number(10 ** 400) is False


def test_the_portal_number_readers_do_not_pass_on_a_number_that_is_not_finite():
    import math

    import web_portal.server as portal

    for bad in NOT_FINITE_VALUES + ("nan", "inf", "-inf", "Infinity", "1e999", 10 ** 400):
        assert portal.safe_float(bad, 7.0, finite_only=True) == 7.0
        assert portal.safe_int(bad, 3) == 3
    assert portal.safe_float("12.5", finite_only=True) == 12.5 and portal.safe_float(4, finite_only=True) == 4.0
    assert portal.safe_float(10 ** 400, 7.0) == 7.0
    # Reading a stored figure for display is unchanged: the reader of a book does not rewrite it.
    assert math.isnan(portal.safe_float(float("nan")))


# --- Figures the money routes above do not carry ---------------------------------------------------------

BROKER_ORDERS = [
    ("/api/terminal/bracket-order", "submit_bracket_order",
     {"symbol": "AAPL", "side": "sell", "qty": 3, "take_profit_price": 5, "stop_loss_price": 1, "limit_price": 4}),
    ("/api/terminal/oco-order", "submit_oco_order",
     {"symbol": "AAPL", "qty": 3, "take_profit_price": 5, "stop_loss_price": 1}),
    ("/api/terminal/options/order", "place_option_order",
     {"symbol": "AAPL", "side": "sell", "order_type": "limit", "qty": 3, "limit_price": 4}),
]


@pytest.mark.parametrize("path, method, order", BROKER_ORDERS, ids=[row[0] for row in BROKER_ORDERS])
def test_no_order_goes_to_the_broker_with_a_figure_that_is_not_a_number(nan_books, monkeypatch, path, method,
                                                                        order):
    """These routes called ``float`` on the request and passed the result to the broker."""
    import json

    portal = nan_books["portal"]
    sent = []

    class Broker:
        pass

    setattr(Broker, method, lambda self, **figures: sent.append(figures) or {"success": True})
    monkeypatch.setattr(portal, "_trading_platform", Broker())
    monkeypatch.setattr(portal, "trading_platform_enabled", True)
    monkeypatch.setattr(portal, "terminal_access_enabled", True)
    monkeypatch.setattr(portal, "validate_terminal_access", lambda key: True)
    admin = nan_books["sessions"]["admin"]
    figures = [key for key, value in order.items() if not isinstance(value, str)]
    for key in figures:
        for literal in NOT_FINITE_TEXT + ('"abc"', "[1]"):
            body = json.dumps(dict(order, **{key: "@"})).replace('"@"', literal)
            assert _send_raw(path, body, admin) == (400, {"error": f"{key} must be a number"}), (key, literal)
        for literal in NOT_FINITE_JSON:
            body = json.dumps(dict(order, **{key: "@"})).replace('"@"', literal)
            assert _send_raw(path, body, admin) == (400, NOT_FINITE_REFUSAL), (key, literal)
    assert sent == []

    # The order as written, with one figure as text that is a number, and with the optional figures left out.
    assert _send_raw(path, json.dumps(dict(order, qty="3")), admin) == (200, {"success": True})
    assert _send_raw(path, json.dumps({"symbol": "AAPL"}), admin) == (200, {"success": True})
    asked = {key: (float(value) if key in figures else value) for key, value in order.items()}
    bare = {"symbol": "AAPL", "qty": 1.0}
    if "side" in order:
        bare["side"] = "buy"
    if "order_type" in order:
        bare["order_type"] = "market"
    for key in figures:
        bare.setdefault(key, None if key == "limit_price" else 0.0)
    assert sent == [asked, bare]
    assert all(type(row[key]) is float for row in sent for key in figures if row[key] is not None)


# (path, body with "@" where the figure goes, the session that sends it)
NOT_FINITE_TEXT_ELSEWHERE = [
    *[("/api/pipeline/settings", {"customer_id": NAN_CUSTOMER, "allocation_config": {field: "@"}}, "owner")
      for field in ("wallet_pct", "investment_pct", "algo_trading_pct", "index_pct", "bonds_pct", "crypto_pct")],
    ("/api/pipeline/market-conditions", {"sentiment": "@"}, "admin"),
    ("/api/pipeline/market-conditions", {"volatility": "@"}, "admin"),
    ("/api/secure/initiate", {"customer_id": NAN_CUSTOMER, "operation_type": "withdrawal",
                              "email": "nan@example.com", "amount": "@"}, "owner"),
    *[("/api/marketplace/providers/search", {field: "@"}, "owner")
      for field in ("latitude", "longitude", "radius_km")],
    *[("/api/actuarial/simulate", {field: "@"}, "admin")
      for field in ("age_mean", "age_std", "coverage_min", "coverage_max", "coverage_median", "male_pct",
                    "female_pct", "smoker_pct", "former_smoker_pct")],
]


def _elsewhere_id(row):
    import json

    return f"{row[0]} {json.dumps(row[1]).split(chr(34) + '@' + chr(34))[0].rsplit(chr(34), 2)[-2]}"


@pytest.mark.parametrize("path, template, who", NOT_FINITE_TEXT_ELSEWHERE,
                         ids=[_elsewhere_id(row) for row in NOT_FINITE_TEXT_ELSEWHERE])
def test_text_that_reads_as_not_finite_is_refused_where_a_route_turns_it_into_a_figure(nan_books, path, template,
                                                                                      who):
    import json
    from dataclasses import asdict

    portal = nan_books["portal"]
    pipeline = portal.savings_pipeline_service

    def kept():
        account = pipeline.accounts.get(NAN_CUSTOMER)
        return json.dumps({"config": asdict(account.allocation_config) if account else None,
                           "market": [pipeline.market_sentiment, pipeline.volatility_index],
                           "books": nan_books["books"]()}, sort_keys=True, default=str)

    pipeline.get_or_create_account(NAN_CUSTOMER)
    already = _not_finite_stored(portal)
    before = kept()
    try:
        for literal in NOT_FINITE_TEXT:
            status, body = _send_raw(path, json.dumps(template).replace('"@"', literal),
                                     nan_books["sessions"][who])
            assert status >= 400 and "not a finite number" in str(body.get("error")), (path, literal, status, body)
            assert kept() == before, (path, literal)
        assert _not_finite_stored(portal) - already == set()
    finally:
        pipeline.accounts.pop(NAN_CUSTOMER, None)


def test_a_risk_upload_writes_no_score_or_cover_that_is_not_a_finite_number(nan_books):
    import json

    portal = nan_books["portal"]
    admin = nan_books["sessions"]["admin"]
    already = _not_finite_stored(portal)
    applications = set(portal.UNDERWRITING_APPLICATIONS)
    try:
        for literal in NOT_FINITE_TEXT:
            nan_books["reset"]()
            figure = json.loads(literal)
            on_file = portal.UNDERWRITING_APPLICATIONS["UW-NAN-1"]
            kept = (on_file.get("risk_score"), on_file.get("coverage_amount"))
            # The bulk sheet: an application that is on file keeps its figures, and a new row takes the defaults.
            status, body = _send_raw("/api/risk-dashboard/upload", json.dumps([
                {"application_id": "UW-NAN-1", "risk_score": figure, "coverage_amount": figure},
                {"application_id": "UW-NAN-NEW", "risk_score": figure, "coverage": figure}]), admin)
            assert status == 201 and body["errors"] == [], body
            on_file = portal.UNDERWRITING_APPLICATIONS["UW-NAN-1"]
            assert (on_file.get("risk_score"), on_file.get("coverage_amount")) == kept and kept[1] == 100000
            added = portal.UNDERWRITING_APPLICATIONS.pop("UW-NAN-NEW")
            # The database keeps a score as text, so both are compared as numbers.
            assert (float(added["risk_score"]), float(added["coverage_amount"])) == (50.0, 0.0)

            # The per-customer sheet names the row it does not take.
            status, body = _send_raw("/api/risk-assessment/upload", json.dumps({
                "filename": "scores.json", "data": [{"customer_id": NAN_CUSTOMER, "risk_score": figure}]}), admin)
            assert status == 200 and (body["processed"], body["created"], body["updated"]) == (0, 0, 0), body
            assert body["errors"] == ["Row 1: risk_score must be a number"]
            assert _not_finite_stored(portal) - already == set(), literal

        # A score that is a number is still taken.
        status, body = _send_raw("/api/risk-dashboard/upload", json.dumps([
            {"application_id": "UW-NAN-1", "risk_score": "72.5", "coverage_amount": "250000"}]), admin)
        assert status == 201, body
        on_file = portal.UNDERWRITING_APPLICATIONS["UW-NAN-1"]
        assert (float(on_file["risk_score"]), float(on_file["coverage_amount"])) == (72.5, 250000.0)
    finally:
        for key in set(portal.UNDERWRITING_APPLICATIONS) - applications - {"UW-NAN-1"}:
            portal.UNDERWRITING_APPLICATIONS.pop(key, None)


def test_a_bot_keeps_its_limits_when_the_new_one_is_not_a_finite_number(nan_books, monkeypatch):
    import json
    from dataclasses import asdict

    portal = nan_books["portal"]
    owner = nan_books["sessions"]["owner"]
    bot = _gate_bot(monkeypatch, portal, "BOT-NAN-1", nan_books["account"].account_id, NAN_CUSTOMER)
    as_stored = asdict(bot)
    for field in ("max_position_size", "stop_loss_pct", "take_profit_pct", "trailing_stop_pct"):
        for literal in NOT_FINITE_TEXT:
            status, body = _send_raw("/api/algo/bots/update",
                                     json.dumps({"bot_id": bot.bot_id, field: "@"}).replace('"@"', literal), owner)
            assert status >= 400 and "not a finite number" in str(body.get("error")), (field, literal, body)
            assert asdict(bot) == as_stored, (field, literal)
        status, body = _send_raw("/api/algo/bots/update", json.dumps({"bot_id": bot.bot_id, field: "2.5"}), owner)
        assert status == 200 and getattr(bot, field) == 2.5, (field, body)
        as_stored = asdict(bot)


def test_a_supplier_offer_takes_no_price_or_fee_that_is_not_a_finite_number(nan_books, monkeypatch):
    """The portal's own writer, used when the supply chain service is off, and the service's reader."""
    import json

    from services.supply_chain_ecosystem_service import SupplyChainEcosystemService as Service

    portal = nan_books["portal"]
    admin = nan_books["sessions"]["admin"]
    monkeypatch.setattr(portal, "supply_chain_enabled", False)
    offer = {"supplier_id": "SUP-NAN-1", "id": "OFF-NAN-1", "category": "consultation", "name": "Visit"}
    already = _not_finite_stored(portal)
    try:
        status, body = _send_raw("/api/supplier/offers/upsert", json.dumps(dict(
            offer, price="40", delivery_fee="3", tax_rate_pct="17")), admin)
        assert status == 201, body
        stored = copy_of(portal.SUPPLIER_OFFERS["OFF-NAN-1"])
        assert (stored["price"], stored["delivery_config"]["fee"], stored["billing_config"]["tax_rate_pct"]) == (
            40.0, 3.0, 17.0)
        for literal in NOT_FINITE_TEXT:
            figure = json.loads(literal)
            answer = _send_raw("/api/supplier/offers/upsert", json.dumps(dict(offer, price=figure)), admin)
            assert answer == (400, {"error": "Invalid price"}), literal
            kept = {key: value for key, value in portal.SUPPLIER_OFFERS["OFF-NAN-1"].items()}
            assert kept == stored, literal
            # A fee or a tax rate that is not a number is no fee and no tax, as it is for other text.
            status, body = _send_raw("/api/supplier/offers/upsert", json.dumps(dict(
                offer, price=40, delivery_fee=figure, tax_rate_pct=figure)), admin)
            assert status == 200, body
            row = portal.SUPPLIER_OFFERS["OFF-NAN-1"]
            assert (row["price"], row["delivery_config"]["fee"], row["billing_config"]["tax_rate_pct"]) == (
                40.0, 0.0, 0.0)
            portal.SUPPLIER_OFFERS["OFF-NAN-1"] = copy_of(stored)
        assert _not_finite_stored(portal) - already == set()
    finally:
        portal.SUPPLIER_OFFERS.pop("OFF-NAN-1", None)

    for bad in NOT_FINITE_VALUES + ("nan", "inf", "-inf", "Infinity", "1e999", 10 ** 400):
        assert Service._safe_float(bad, -1) == -1
        assert Service._safe_float(bad, None) is None
        assert Service._normalize_percentage(bad, 0.25) == 0.25
    assert Service._safe_float("12.5", -1) == 12.5 and Service._safe_float(None, 4.0) == 4.0


@pytest.mark.parametrize("bad", NOT_FINITE_VALUES, ids=["nan", "inf", "-inf"])
def test_the_foundation_book_moves_nothing_for_an_amount_that_is_not_finite(tmp_path, bad):
    import json

    from services.foundation_service import FoundationCreateRequest, FoundationService

    service = FoundationService(enable_persistence=False, enable_backup=False, enable_billing_integration=False,
                                data_dir=str(tmp_path))
    created = service.create_foundation(FoundationCreateRequest(
        name="Not Finite Foundation", foundation_type="family", description="x", founder_id="CUST-NF-F1"))
    assert created.success, created.error_message
    foundation_id = created.foundation_id
    service._foundations[foundation_id]["status"] = "active"
    fund_id = service.get_foundation_funds(foundation_id)[0]["id"]
    paid = service.make_contribution(foundation_id=foundation_id, fund_id=fund_id, member_id="CUST-NF-F1",
                                     amount=1000.0)
    assert paid["success"], paid
    claim = service.submit_claim(foundation_id=foundation_id, fund_id=fund_id, claimant_id="CUST-NF-F1",
                                 claim_type="general", amount=100.0, description="x")
    assert claim["success"], claim
    claim_id = claim["claim"]["id"] if "claim" in claim else claim["claim_id"]

    def book():
        return json.dumps([service._foundations, service._funds, service._members, service._claims,
                           service._contributions, service._billing_integration_records], sort_keys=True,
                          default=str)

    before = book()
    refusal = {"success": False, "error": "Amount must be a number"}
    assert service.make_contribution(foundation_id=foundation_id, fund_id=fund_id, member_id="CUST-NF-F1",
                                     amount=bad) == refusal
    assert service.make_contribution_with_billing(foundation_id=foundation_id, fund_id=fund_id,
                                                  member_id="CUST-NF-F1", amount=bad) == refusal
    assert service.submit_claim(foundation_id=foundation_id, fund_id=fund_id, claimant_id="CUST-NF-F1",
                                claim_type="general", amount=bad, description="x") == refusal
    assert service.approve_claim(claim_id=claim_id, approver_id="CUST-NF-F1", approved_amount=bad) == refusal
    assert service.deposit_to_wallet(customer_id="CUST-NF-F1", amount=bad, payment_method="credit_card") == refusal
    assert book() == before
    assert "nan" not in before.lower() and "infinity" not in before.lower()

    # The same claim is still approved for a figure that is a number.
    approved = service.approve_claim(claim_id=claim_id, approver_id="CUST-NF-F1", approved_amount=60.0)
    assert approved["success"], approved
    assert service._funds[fund_id]["balance"] == 940.0


def test_the_foundation_and_threshold_handlers_read_no_text_as_a_figure_that_is_not_finite(tmp_path,
                                                                                          monkeypatch):
    import json

    from services.ai_threshold_config import get_threshold_config
    from services.foundation_service import FoundationCreateRequest, FoundationService
    from web_portal import api_extensions as ext

    service = FoundationService(enable_persistence=False, enable_backup=False, enable_billing_integration=False,
                                data_dir=str(tmp_path))
    monkeypatch.setattr(ext, "get_foundation_service", lambda *args, **kwargs: service)
    created = service.create_foundation(FoundationCreateRequest(
        name="Not Finite Handlers", foundation_type="family", description="x", founder_id="CUST-NF-F2"))
    assert created.success, created.error_message
    foundation_id = created.foundation_id
    service._foundations[foundation_id]["status"] = "active"
    fund_id = service.get_foundation_funds(foundation_id)[0]["id"]

    def book():
        return json.dumps({name: value for name, value in vars(service).items()
                           if isinstance(value, dict)}, sort_keys=True, default=str)

    member = {"customer_id": "CUST-NF-F2", "username": "nf", "role": "customer"}
    admin = {"username": "nf-admin", "role": "admin"}
    before = book()
    thresholds = get_threshold_config().export()
    for text in ("nan", "inf", "-inf", "Infinity", "1e999"):
        for call in (
                lambda: ext.handle_wallet_deposit(member, {"amount": text}),
                lambda: ext.handle_foundation_contribute(member, foundation_id, {"amount": text}),
                lambda: ext.handle_contribution_with_billing(member, foundation_id, {"amount": text}),
                lambda: ext.handle_foundation_claim_submit(member, foundation_id,
                                                           {"fund_id": fund_id, "amount": text}),
                lambda: ext.handle_foundation_claim_approve(member, foundation_id, "FCLAIM-NF-1",
                                                            {"approved_amount": text}),
                lambda: ext.handle_foundation_vote_create(member, foundation_id,
                                                          {"title": "x", "threshold": text})):
            with pytest.raises(ValueError, match="not a finite number"):
                call()
        assert ext.handle_ai_agent_threshold_promote(admin, {
            "segment": "nf-segment", "approve": text, "reject": 0.1, "reason": "x"}) == (
                400, {"error": "approve and reject must be numbers"})
        assert ext.handle_ai_agent_threshold_promote(admin, {
            "segment": "nf-segment", "approve": 0.9, "reject": text, "reason": "x"}) == (
                400, {"error": "approve and reject must be numbers"})
        assert ext.handle_ai_agent_eval("ai_automation_controller", admin, {"target_precision": [text]}) == (
            400, {"error": "Invalid query parameter: not a finite number"})
    assert book() == before
    assert get_threshold_config().export() == thresholds

    # Text that is a number is still a contribution.
    status, body = ext.handle_foundation_contribute(member, foundation_id, {"amount": "25"})
    assert status == 200 and service._funds[fund_id]["balance"] == 25.0, body


def test_a_stored_simulation_is_not_repriced_with_a_rate_that_is_not_finite(nan_books, monkeypatch):
    import json

    import services.actuarial_service as actuarial

    portal = nan_books["portal"]
    admin = nan_books["sessions"]["admin"]
    asked = []

    class Calculator:
        def project(self, simulation, config):
            return {"projection": []}

    monkeypatch.setitem(portal.ACTUARIAL_SIMULATIONS, "SIM-NAN-1", {"simulation_id": "SIM-NAN-1", "policies": []})
    monkeypatch.setattr(actuarial, "apply_savings_allocation",
                        lambda simulation, share: asked.append(("allocation", share)) or {"share": share})
    monkeypatch.setattr(actuarial, "get_reserve_calculator", lambda: Calculator())

    def reference(**rates):
        asked.append(("reference", rates["savings_rate"]))
        raise RuntimeError("stop after the rate is read")

    monkeypatch.setattr(actuarial, "build_risk_reference", reference)
    for literal in NOT_FINITE_TEXT:
        figure = json.loads(literal)
        status, body = _send_raw("/api/actuarial/savings-allocation", json.dumps({
            "simulation_id": "SIM-NAN-1", "savings_allocation_pct": figure}), admin)
        assert (status, body) == (500, {"error": "not a finite number"}), literal
        status, body = _send_raw("/api/actuarial/reports/export", json.dumps({
            "simulation_id": "SIM-NAN-1", "reference_savings_rate": figure}), admin)
        assert status == 500 and body["error"] == "not a finite number", (literal, body)
    assert asked == []

    status, body = _send_raw("/api/actuarial/savings-allocation", json.dumps({
        "simulation_id": "SIM-NAN-1", "savings_allocation_pct": "20"}), admin)
    assert (status, body) == (200, {"success": True, "allocation": {"share": 0.2}})
    status, body = _send_raw("/api/actuarial/reports/export", json.dumps({
        "simulation_id": "SIM-NAN-1", "reference_savings_rate": "0.2"}), admin)
    assert status == 500 and body["error"] == "stop after the rate is read"
    assert asked == [("allocation", 0.2), ("reference", 0.2)]


def test_a_simulation_is_not_run_on_a_savings_rate_that_is_not_finite(nan_books, monkeypatch):
    """These four knobs have always read text that is not a number as zero."""
    import json
    import math

    import services.actuarial_service as actuarial

    portal = nan_books["portal"]
    admin = nan_books["sessions"]["admin"]
    runs = []

    class Simulator:
        def generate_portfolio(self, params):
            runs.append((params.savings_allocation_pct, params.savings_rate, params.savings_yield_pct))
            return {"simulation_id": "SIM-NAN-2"}

    monkeypatch.setattr(actuarial, "get_portfolio_simulator", lambda: Simulator())
    monkeypatch.setitem(portal.ACTUARIAL_SIMULATIONS, "SIM-NAN-2", {})
    for literal in NOT_FINITE_TEXT + ('"abc"',):
        figure = json.loads(literal)
        for body in ({"savings_rate": figure}, {"savings_allocation_pct": figure}, {"savings_yield_pct": figure},
                     {"savings_rate": figure, "savings_allocation_pct": figure, "savings_yield_pct": figure}):
            status, answer = _send_raw("/api/actuarial/simulate", json.dumps(dict(body, customer_count=1)), admin)
            assert status == 200, (literal, answer)
            assert runs.pop() == (0.0, 0.0, 0.0), (literal, body)
    status, answer = _send_raw("/api/actuarial/simulate", json.dumps({
        "customer_count": 1, "savings_rate": "3", "savings_allocation_pct": "30", "savings_yield_pct": "5"}), admin)
    assert status == 200 and runs == [(0.3, 3.0, 0.05)], (answer, runs)
    status, answer = _send_raw("/api/actuarial/simulate", json.dumps({
        "customer_count": 1, "savings_allocation_pct": "30"}), admin)
    assert status == 200 and runs[-1][:2] == (0.3, 0.3) and all(math.isfinite(value) for value in runs[-1])


def test_a_wallet_purchase_is_not_priced_on_an_amount_that_is_not_finite(nan_books):
    """Text that is not a number has always been no amount here; the price plan is not worked out on NaN."""
    import json

    owner = nan_books["sessions"]["owner"]
    purchase = {"customer_id": NAN_CUSTOMER, "product_id": "P-NAN-1", "product_name": "Checkup", "quantity": 1}
    before = nan_books["books"]()
    for literal in NOT_FINITE_TEXT + ('"abc"',):
        answer = _send_raw("/api/health-wallet/purchase", json.dumps(dict(purchase, amount=json.loads(literal))),
                           owner)
        assert answer == (400, {"error": "Product ID and amount required"}), literal
    assert nan_books["books"]() == before


def test_a_query_figure_that_is_not_finite_is_read_as_absent(nan_books):
    from services.referral_reward_service import _money
    from web_portal import api_delivery_bidding as delivery

    admin = nan_books["sessions"]["admin"]
    for text in ("nan", "inf", "-inf", "Infinity", "1e999", "abc"):
        status, body = _get_json(f"/api/admin/cashflow/trust?bank_balance={text}", admin)
        assert status == 200 and body["trust"]["bank"]["balance"] is None and body["trust"]["deficit"] is None
        status, body = _get_json(f"/api/admin/cashflow/cession?expense_loading={text}", admin)
        assert status == 200, body
        analytical = body["cession"]["divergence"]["analytical"]
        assert set(analytical.values()) == {0.0}, (text, analytical)
        assert delivery._float(text) is None and delivery._float(text, 7.5) == 7.5
        assert _money(text) == 0.0
    status, body = _get_json("/api/admin/cashflow/trust?bank_balance=12.5", admin)
    assert status == 200 and body["trust"]["bank"]["balance"] == 12.5
    status, body = _get_json("/api/admin/cashflow/cession?expense_loading=12.5", admin)
    assert status == 200 and body["cession"]["divergence"]["analytical"]["phins_operations"] > 0
    for bad in NOT_FINITE_VALUES + (10 ** 400,):
        assert delivery._float(bad) is None and _money(bad) == 0.0
    assert delivery._float("12.5") == 12.5 and _money("12.345") == 12.35 and _money(None) == 0.0


CLEANUP_ROUTE = "/api/admin/cleanup-customer-pipeline"
ADMIN_ONLY = {"error": "Unauthorized. Admin access required."}
NOT_YOUR_CREDIT = {"error": "Access denied - you can only modify your own billing credit"}


def _cleanup_books(portal, keep, other):
    """A customer to keep and another whose application, policy and claim are older than the cut-off."""
    portal.INVESTMENT_ACCOUNTS[keep] = {"balance": 100.0, "deposits": [], "balance_is_unallocated_cash": True}
    portal.UNDERWRITING_APPLICATIONS["UW-CLEAN-1"] = {
        "id": "UW-CLEAN-1", "customer_id": other, "status": "pending", "submitted_date": "2000-06-01T10:00:00"}
    portal.POLICIES["POL-CLEAN-1"] = {
        "id": "POL-CLEAN-1", "customer_id": other, "status": "active", "created_at": "2000-06-01T10:00:00"}
    portal.CLAIMS["CLM-CLEAN-1"] = {
        "id": "CLM-CLEAN-1", "customer_id": other, "policy_id": "POL-CLEAN-1", "claimed_amount": 1200.0,
        "status": "pending", "filed_date": "2000-06-01T10:00:00"}
    portal.CLAIMS["CLM-CLEAN-2"] = {
        "id": "CLM-CLEAN-2", "customer_id": keep, "claimed_amount": 300.0, "status": "pending",
        "filed_date": "2000-06-01T10:00:00"}


def _drop_cleanup_books(portal, keep, other):
    portal.INVESTMENT_ACCOUNTS.pop(keep, None)
    for store in (portal.UNDERWRITING_APPLICATIONS, portal.POLICIES, portal.CLAIMS, portal.TRANSACTION_LEDGER,
                  portal.NFT_LEDGER):
        for key in [key for key, row in list(store.items())
                    if isinstance(row, dict) and row.get("customer_id") in (keep, other)]:
            store.pop(key, None)


def test_the_pipeline_cleanup_is_run_only_by_an_admin(monkeypatch):
    """The /api/admin/ prefix lets staff and a caller with no session reach the route; the route asks for admin."""
    import copy

    import web_portal.server as portal

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    keep, other = "CUST-CLEAN-1", "CUST-CLEAN-2"
    _cleanup_books(portal, keep, other)
    staff = ("claims", "claims_adjuster", "underwriter", "accountant", "actuary", "compliance", "founder", "media")
    callers = {role: _trade_session(portal, f"phins_clean_{role}", role) for role in staff + ("admin", "agent")}
    callers["customer"] = _trade_session(portal, "phins_clean_customer", "customer", keep)
    saves = []
    monkeypatch.setattr(portal, "save_ledger_data", lambda *args, **kwargs: saves.append(1))

    def books():
        return copy.deepcopy((
            {key: dict(row) for key, row in portal.UNDERWRITING_APPLICATIONS.items()},
            {key: dict(row) for key, row in portal.POLICIES.items()},
            {key: dict(row) for key, row in portal.CLAIMS.items()},
            dict(portal.INVESTMENT_ACCOUNTS[keep]),
            sum(1 for row in portal.TRANSACTION_LEDGER.values() if row.get("customer_id") == keep)))

    as_opened = books()
    requests = (
        {"customer_id": keep, "cutoff_date": "2001-01-01", "investment_adjustment": -40,
         "create_new_application": True},
        # The body the route runs with when the caller sends nothing.
        {},
    )
    try:
        for request in requests:
            # No session: the prefix check leaves this caller to the route.
            assert _post_json(CLEANUP_ROUTE, request) == (403, ADMIN_ONLY), request
            for role in staff:
                assert _post_json(CLEANUP_ROUTE, request, headers=callers[role]) == (403, ADMIN_ONLY), (role, request)
            for role in ("customer", "agent"):
                status, body = _post_json(CLEANUP_ROUTE, request, headers=callers[role])
                assert (status, body.get("error")) == (403, "Access denied"), (role, request)
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        for request in requests:
            assert _post_json(CLEANUP_ROUTE, request) == (403, ADMIN_ONLY), request
            assert _post_json(CLEANUP_ROUTE, request, headers=callers["claims"]) == (403, ADMIN_ONLY), request
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", True)
        assert books() == as_opened and saves == []

        # The admin still runs it, with the result it had.
        status, body = _post_json(CLEANUP_ROUTE, dict(requests[0], create_new_application=False),
                                  headers=callers["admin"])
        assert status == 200 and body["success"] is True, body
        assert body["removed"] == {"applications": 1, "claims": 2, "policies": 1, "customers": 0}
        assert body["investment_adjustment"] == {"old_balance": 100.0, "adjustment": -40.0, "new_balance": 60.0}
        assert portal.INVESTMENT_ACCOUNTS[keep]["balance"] == 60.0 and saves
        assert not {"UW-CLEAN-1"} & set(portal.UNDERWRITING_APPLICATIONS)
        assert not {"POL-CLEAN-1"} & set(portal.POLICIES)
        assert not {"CLM-CLEAN-1", "CLM-CLEAN-2"} & set(portal.CLAIMS)
    finally:
        for token in [token for token in portal.SESSIONS if token.startswith("phins_clean_")]:
            portal.SESSIONS.pop(token, None)
        _drop_cleanup_books(portal, keep, other)


def _credit_books(monkeypatch, portal, owner, other, credit=20.0):
    """A billing credit and two outstanding bills for the owner, and one bill for another customer."""
    from services.billing_credit_service import CreditType

    service = portal.billing_credit_service
    bills = {"first": "BILL-CREDIT-GATE-1", "second": "BILL-CREDIT-GATE-2", "theirs": "BILL-CREDIT-GATE-3"}
    for name, bill_id in bills.items():
        holder = other if name == "theirs" else owner
        portal.BILLING[bill_id] = {"id": bill_id, "customer_id": holder, "amount": 15.0, "amount_due": 15.0,
                                   "amount_paid": 0.0, "status": "outstanding"}
    monkeypatch.setattr(service, "_notify_credit_available", lambda *args, **kwargs: None)
    service.create_credit(owner, credit, CreditType.OVERPAYMENT, reason="Overpaid a bill")
    return bills


def _drop_credit_books(portal, customers, bills):
    service = portal.billing_credit_service
    for customer_id in customers:
        for credit_id in service._customer_credits.pop(customer_id, []):
            service._credits.pop(credit_id, None)
    service._credit_transactions[:] = [row for row in service._credit_transactions
                                       if row.get("customer_id") not in customers]
    for bill_id in bills.values():
        portal.BILLING.pop(bill_id, None)
    for store in (portal.TRANSACTION_LEDGER, portal.NFT_LEDGER):
        for key in [key for key, row in list(store.items())
                    if isinstance(row, dict) and row.get("customer_id") in customers]:
            store.pop(key, None)


def test_a_billing_credit_is_applied_only_by_its_customer_or_by_staff(monkeypatch):
    import copy

    import web_portal.server as portal

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-CREDIT-GATE-1", "CUST-CREDIT-GATE-2"
    path = "/api/billing/credits/apply-to-bill"
    service = portal.billing_credit_service
    bills = _credit_books(monkeypatch, portal, owner, other)
    callers = _payment_gate_sessions(portal, owner, other)
    rows, record = [], portal.record_transaction

    def _recorded(customer_id, tx_type, amount, *args, **kwargs):
        rows.append((customer_id, tx_type, amount))
        return record(customer_id, tx_type, amount, *args, **kwargs)

    monkeypatch.setattr(portal, "record_transaction", _recorded)

    def books():
        return copy.deepcopy((
            service.get_customer_credit_balance(owner)["total_with_interest"],
            {bill_id: dict(portal.BILLING[bill_id]) for bill_id in bills.values()},
            len(service._credit_transactions)))

    as_opened = books()
    assert as_opened[0] == 20.0
    named = {"customer_id": owner, "bill_id": bills["first"]}
    try:
        for request in (named, dict(named, amount=5)):
            for caller in ("other", "blank"):
                assert _post_json(path, request, headers=callers[caller]) == (403, NOT_YOUR_CREDIT), (caller, request)
            assert _post_json(path, request, headers=callers["agent"]) == (403, {"error": "Access denied"}), request
        # A customer nobody holds is refused the same way, so the answer does not say who has a credit.
        assert _post_json(path, dict(named, customer_id="CUST-NOT-THERE"), headers=callers["other"]) == (
            403, NOT_YOUR_CREDIT)
        # The caller's own customer is the one named when the request names none.
        status, body = _post_json(path, {"bill_id": bills["first"]}, headers=callers["other"])
        assert (status, body["error"]) == (400, "Bill does not belong to this customer"), body
        assert books() == as_opened and rows == []

        # Signed out, outside test mode.
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        for customer_id in (owner, "CUST-NOT-THERE"):
            assert _post_json(path, dict(named, customer_id=customer_id)) == (401, {"error": "Unauthorized"})
        # A request that names no customer or no bill is answered as before.
        for request in ({"bill_id": bills["first"]}, {"customer_id": owner}):
            assert _post_json(path, request) == (400, {"error": "customer_id and bill_id are required"}), request
        assert books() == as_opened and rows == []

        # The customer applies their own credit.
        status, body = _post_json(path, dict(named, amount=5), headers=callers["owner"])
        assert status == 200 and (body["amount_applied"], body["bill_status"], body["new_credit_balance"]) == (
            5.0, "partial", 15.0), body
        # Staff who work the billing book apply it for the customer, on that customer's bill.
        status, body = _post_json(path, {"customer_id": owner, "bill_id": bills["second"], "amount": 10},
                                  headers=callers["accountant"])
        assert status == 200 and (body["amount_applied"], body["bill_status"], body["new_credit_balance"]) == (
            10.0, "partial", 5.0), body
        status, body = _post_json(path, named, headers=callers["admin"])
        assert status == 200 and (body["amount_applied"], body["bill_status"], body["new_credit_balance"]) == (
            5.0, "partial", 0.0), body
        assert rows == [(owner, "credit_applied", 5.0), (owner, "credit_applied", 10.0),
                        (owner, "credit_applied", 5.0)]
        # A credit is not spent on another customer's bill, by anyone.
        status, body = _post_json(path, {"customer_id": owner, "bill_id": bills["theirs"]}, headers=callers["admin"])
        assert (status, body["error"]) == (400, "Bill does not belong to this customer"), body
        assert portal.BILLING[bills["theirs"]] == as_opened[1][bills["theirs"]]
    finally:
        _close_payment_gate_sessions(portal)
        _drop_credit_books(portal, (owner, other), bills)


def test_a_billing_credit_route_with_no_session_still_answers_in_test_mode(monkeypatch):
    """The harness calls customer routes with no token; that stays open only while PHINS_TEST_MODE is on."""
    import web_portal.server as portal

    _keep_injected_portal_state()
    owner, other = "CUST-CREDIT-PROBE-1", "CUST-CREDIT-PROBE-2"
    bills = _credit_books(monkeypatch, portal, owner, other)
    try:
        assert portal.PHINS_TEST_MODE
        status, body = _post_json("/api/billing/credits/apply-to-bill",
                                  {"customer_id": owner, "bill_id": bills["first"]})
        assert status == 200 and (body["amount_applied"], body["bill_status"]) == (15.0, "paid"), body
    finally:
        _drop_credit_books(portal, (owner, other), bills)


RESET_ROUTE = "/api/admin/reset-customer-account"
SIGNED_OUT = {"error": "Unauthorized"}


def _reset_books(portal, keep, default):
    """A customer with a policy, a claim, a bill and a wallet, and the customer the route resets by default."""
    added = []
    for customer_id in (keep, default):
        if customer_id not in portal.CUSTOMERS:
            portal.CUSTOMERS[customer_id] = {"id": customer_id, "name": "Reset Gate"}
            added.append(customer_id)
    portal.POLICIES["POL-RESET-GATE-1"] = {"id": "POL-RESET-GATE-1", "customer_id": keep, "status": "active"}
    portal.CLAIMS["CLM-RESET-GATE-1"] = {
        "id": "CLM-RESET-GATE-1", "customer_id": keep, "policy_id": "POL-RESET-GATE-1", "claimed_amount": 900.0,
        "status": "pending"}
    for bill_id, holder in (("BILL-RESET-GATE-1", keep), ("BILL-RESET-GATE-2", default)):
        portal.BILLING[bill_id] = {"id": bill_id, "customer_id": holder, "amount": 15.0, "amount_due": 15.0,
                                   "amount_paid": 0.0, "status": "outstanding"}
    portal.HEALTH_WALLETS[keep] = {"balance": 250.0, "transactions": []}
    return added


def _drop_reset_books(portal, keep, added):
    portal.HEALTH_WALLETS.pop(keep, None)
    for store, keys in ((portal.POLICIES, ("POL-RESET-GATE-1",)), (portal.CLAIMS, ("CLM-RESET-GATE-1",)),
                        (portal.BILLING, ("BILL-RESET-GATE-1", "BILL-RESET-GATE-2"))):
        for key in keys:
            store.pop(key, None)
    for store in (portal.TRANSACTION_LEDGER, portal.NFT_LEDGER):
        for key in [key for key, row in list(store.items())
                    if isinstance(row, dict) and row.get("customer_id") == keep]:
            store.pop(key, None)
    for customer_id in added:
        portal.CUSTOMERS.pop(customer_id, None)


def test_the_customer_reset_is_run_only_by_an_admin(monkeypatch):
    """The route deletes a customer's policies, claims and bills; the /api/admin/ prefix is not a role check."""
    import copy

    import web_portal.server as portal

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    keep, default = "CUST-RESET-GATE-1", "CUST-ASAF-001"
    added = _reset_books(portal, keep, default)
    staff = ("claims", "claims_adjuster", "underwriter", "accountant", "actuary", "compliance", "founder", "media")
    callers = {role: _trade_session(portal, f"phins_reset_gate_{role}", role) for role in staff + ("admin", "agent")}
    callers["customer"] = _trade_session(portal, "phins_reset_gate_customer", "customer", keep)
    saves = []
    monkeypatch.setattr(portal, "save_ledger_data", lambda *args, **kwargs: saves.append(1) or True)

    def books():
        return copy.deepcopy((
            {key: dict(row) for key, row in portal.POLICIES.items()},
            {key: dict(row) for key, row in portal.CLAIMS.items()},
            {key: dict(row) for key, row in portal.BILLING.items()},
            dict(portal.HEALTH_WALLETS[keep]),
            sum(1 for row in portal.TRANSACTION_LEDGER.values() if row.get("customer_id") in (keep, default))))

    as_opened = books()
    # The second body is the one the route runs with when the caller sends nothing.
    requests = ({"customer_id": keep}, {"customer_id": keep, "keep_ledger": False}, {})
    try:
        for request in requests:
            assert _post_json(RESET_ROUTE, request) == (403, ADMIN_ONLY), request
            for role in staff:
                assert _post_json(RESET_ROUTE, request, headers=callers[role]) == (403, ADMIN_ONLY), (role, request)
            for role in ("customer", "agent"):
                status, body = _post_json(RESET_ROUTE, request, headers=callers[role])
                assert (status, body.get("error")) == (403, "Access denied"), (role, request)
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        for request in requests:
            assert _post_json(RESET_ROUTE, request) == (403, ADMIN_ONLY), request
            assert _post_json(RESET_ROUTE, request, headers=callers["accountant"]) == (403, ADMIN_ONLY), request
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", True)
        assert books() == as_opened and saves == []

        # The admin still runs it, with the result it had.
        assert _post_json(RESET_ROUTE, {"customer_id": "CUST-NOT-THERE"}, headers=callers["admin"]) == (
            404, {"error": "Customer not found"})
        status, body = _post_json(RESET_ROUTE, {"customer_id": keep}, headers=callers["admin"])
        assert status == 200 and body["success"] is True and body["customer_id"] == keep, body
        # With the database on, the claim goes with its policy and is not counted a second time.
        assert (body["removed"]["policies"], body["removed"]["bills"]) == (1, 1) and body["removed"]["claims"] in (0, 1)
        assert body["wallet_reset"] is True and saves
        assert "POL-RESET-GATE-1" not in portal.POLICIES and "CLM-RESET-GATE-1" not in portal.CLAIMS
        assert "BILL-RESET-GATE-1" not in portal.BILLING and portal.HEALTH_WALLETS[keep]["balance"] == 0
        # Another customer's bill is where it was.
        assert dict(portal.BILLING["BILL-RESET-GATE-2"]) == as_opened[2]["BILL-RESET-GATE-2"]
    finally:
        for token in [token for token in portal.SESSIONS if token.startswith("phins_reset_gate_")]:
            portal.SESSIONS.pop(token, None)
        _drop_reset_books(portal, keep, added)


def test_a_customer_reset_removes_that_customers_billing_credits(monkeypatch):
    """A reset deleted the bills and left the credits, which a restart loaded again."""
    import web_portal.server as portal
    from services.billing_credit_service import CreditType, NOT_STORED

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    keep, default = "CUST-RESET-CREDIT-1", "CUST-ASAF-001"
    other = "CUST-RESET-CREDIT-2"
    added = _reset_books(portal, keep, default)
    if other not in portal.CUSTOMERS:
        portal.CUSTOMERS[other] = {"id": other, "name": "Reset Credit"}
        added.append(other)
    service = portal.billing_credit_service
    monkeypatch.setattr(service, "_notify_credit_available", lambda *args, **kwargs: None)
    callers = {"admin": _trade_session(portal, "phins_reset_credit_admin", "admin")}
    store_credit_book = portal._store_credit_book
    try:
        mine = service.create_credit(keep, 20.0, CreditType.OVERPAYMENT, reason="Overpaid")
        theirs = service.create_credit(other, 6.0, CreditType.REFUND, reason="Refund")
        monkeypatch.setattr(portal, "_store_credit_book", lambda: False)
        status, body = _post_json(RESET_ROUTE, {"customer_id": keep}, headers=callers["admin"])
        assert status == 503 and body == {"error": NOT_STORED}, body
        assert service.get_customer_credit_balance(keep)["total_credit_balance"] == 20.0
        assert mine.credit_id in service._credits
        assert service.get_customer_credit_balance(other)["total_credit_balance"] == 6.0
        # The store failed before the bills were removed, so the account is as it was.
        assert "BILL-RESET-GATE-1" in portal.BILLING and "POL-RESET-GATE-1" in portal.POLICIES

        monkeypatch.setattr(portal, "_store_credit_book", store_credit_book)
        status, body = _post_json(RESET_ROUTE, {"customer_id": keep}, headers=callers["admin"])
        assert status == 200 and body["success"] is True, body
        assert body["removed"]["billing_credits"] == 1
        assert body["removed"]["billing_credit_transactions"] == 1
        assert service.get_customer_credit_balance(keep)["total_credit_balance"] == 0.0
        assert mine.credit_id not in service._credits
        assert service.get_customer_credit_balance(other)["total_credit_balance"] == 6.0
        assert theirs.credit_id in service._credits
    finally:
        for token in [token for token in portal.SESSIONS if token.startswith("phins_reset_credit_")]:
            portal.SESSIONS.pop(token, None)
        _drop_credit_books(portal, (keep, other), {})
        _drop_reset_books(portal, keep, added)


def test_a_reset_credit_does_not_come_back_after_a_restart(monkeypatch, _credit_snapshot_file):
    """The reset has to store the book, or the next boot loads the credit again."""
    import web_portal.server as portal
    from services.billing_credit_service import CreditType

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    keep, default = "CUST-RESET-CREDIT-3", "CUST-ASAF-001"
    other = "CUST-RESET-CREDIT-4"
    added = _reset_books(portal, keep, default)
    if other not in portal.CUSTOMERS:
        portal.CUSTOMERS[other] = {"id": other, "name": "Reset Credit"}
        added.append(other)
    service = portal.billing_credit_service
    monkeypatch.setattr(service, "_notify_credit_available", lambda *args, **kwargs: None)
    admin = _trade_session(portal, "phins_reset_credit_restart", "admin")
    try:
        mine = service.create_credit(keep, 11.0, CreditType.OVERPAYMENT, reason="Overpaid")
        theirs = service.create_credit(other, 4.0, CreditType.REFUND, reason="Refund")
        assert portal.save_ledger_data(force_db=True) is True
        status, body = _post_json(RESET_ROUTE, {"customer_id": keep}, headers=admin)
        assert status == 200 and body["removed"]["billing_credits"] == 1, body
        stored = _credit_snapshot_file()
        assert mine.credit_id not in stored.get("billing_credits", {})
        assert theirs.credit_id in stored.get("billing_credits", {})

        _forget_credit_book(portal)
        portal._unapplied_credit_records.update(
            {key: stored[key] for key in portal._CREDIT_RECORD_KEYS if key in stored})
        portal._apply_loaded_credit_records()
        assert service.get_customer_credit_balance(keep)["total_credit_balance"] == 0.0
        assert service.get_customer_credit_balance(other)["total_credit_balance"] == 4.0
    finally:
        portal.SESSIONS.pop("phins_reset_credit_restart", None)
        _drop_credit_books(portal, (keep, other), {})
        _drop_reset_books(portal, keep, added)


def test_a_stamped_bill_is_restored_only_when_the_missing_credit_was_not_spent(monkeypatch):
    """The stamp stayed after the book was lost, and the billing check issued nothing."""
    import web_portal.server as portal

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-STAMP-RESTORE-1", "CUST-STAMP-RESTORE-2"
    for customer_id in (owner, other):
        portal.CUSTOMERS[customer_id] = {"id": customer_id, "name": "Stamp Restore"}
    bills = _overpaid_books(monkeypatch, portal, owner, other)
    service = portal.billing_credit_service
    admin = _trade_session(portal, "phins_stamp_restore_admin", "admin")
    customer = _trade_session(portal, "phins_stamp_restore_owner", "customer", owner)
    try:
        status, body = _post_json("/api/billing/validate", {"customer_id": owner}, headers=customer)
        assert status == 200 and body["credits_detected"][0]["issued"] == 15.0, body
        status, body = _post_json("/api/billing/validate", {"customer_id": other},
                                  headers=_trade_session(portal, "phins_stamp_restore_other", "customer", other))
        assert status == 200 and body["credits_detected"][0]["issued"] == 2.0, body
        assert portal.BILLING[bills["first"]]["credit_issued"] == {"overpayment": 15.0}

        service._credits.clear()
        service._customer_credits.clear()
        service._credit_transactions.clear()
        found = service.validate_customer_billing(owner, auto_create_credits=True).to_dict()
        assert found["credits_detected"][0]["issued"] == 0.0
        assert service.get_customer_credit_balance(owner)["total_credit_balance"] == 0.0

        assert _get_json("/api/admin/billing/stamped-credits")[0] == 403
        assert _post_json("/api/admin/billing/restore-stamped-credits", {}, headers=customer)[0] == 403
        accountant = _trade_session(portal, "phins_stamp_restore_accountant", "accountant")
        status, preview = _get_json("/api/admin/billing/stamped-credits", headers=accountant)
        assert status == 200 and preview["stamped_credits"]["restorable"] >= 1, preview
        missing = [row for row in preview["stamped_credits"]["items"] if row.get("bill_id") == bills["first"]]
        assert missing and missing[0]["status"] == "restorable" and missing[0]["missing"] == 15.0

        service.withheld_credits["CREDIT-STAMP-WITHHELD"] = {"customer_id": owner}
        assert _get_json("/api/admin/billing/stamped-credits", headers=admin)[0] == 409
        assert _post_json("/api/admin/billing/restore-stamped-credits",
                          {"customer_id": owner}, headers=admin)[0] == 409
        service.withheld_credits.pop("CREDIT-STAMP-WITHHELD", None)

        portal.BILLING[bills["first"]]["credit_issued"] = "unreadable"
        status, preview = _get_json("/api/admin/billing/stamped-credits", headers=admin)
        blocked = [row for row in preview["stamped_credits"]["items"] if row.get("bill_id") == bills["first"]]
        assert blocked and blocked[0]["status"] == "blocked", preview
        status, body = _post_json("/api/admin/billing/restore-stamped-credits",
                                  {"customer_id": owner}, headers=admin)
        assert status == 200 and body["restored"] == [], body
        portal.BILLING[bills["first"]]["credit_issued"] = {"overpayment": 15.0}

        store_credit_book = portal._store_credit_book
        monkeypatch.setattr(portal, "_store_credit_book", lambda: False)
        status, body = _post_json("/api/admin/billing/restore-stamped-credits",
                                  {"customer_id": owner}, headers=admin)
        assert status == 503 and body == {"error": "The billing credit book could not be stored"}, body
        assert service.get_customer_credit_balance(owner)["total_credit_balance"] == 0.0
        monkeypatch.setattr(portal, "_store_credit_book", store_credit_book)

        status, body = _post_json("/api/admin/billing/restore-stamped-credits",
                                  {"customer_id": owner}, headers=admin)
        assert status == 200 and len(body["restored"]) == 1 and body["restored"][0]["amount"] == 15.0, body
        assert service.get_customer_credit_balance(owner)["total_credit_balance"] == 15.0
        assert service.get_customer_credit_balance(other)["total_credit_balance"] == 0.0
        assert portal.BILLING[bills["first"]]["credit_issued"] == {"overpayment": 15.0}

        status, body = _post_json("/api/admin/billing/restore-stamped-credits",
                                  {"customer_id": owner}, headers=admin)
        assert status == 200 and body["restored"] == [], body
        assert service.get_customer_credit_balance(owner)["total_credit_balance"] == 15.0

        # The other customer's credit is still missing, and a spend on the ledger blocks that restore.
        portal.TRANSACTION_LEDGER["TX-STAMP-RESTORE-SPEND"] = {
            "id": "TX-STAMP-RESTORE-SPEND", "customer_id": other,
            "tx_type": "credit_applied", "type": "credit_applied", "amount": 2.0,
        }
        status, preview = _get_json("/api/admin/billing/stamped-credits", headers=admin)
        blocked = [row for row in preview["stamped_credits"]["items"] if row.get("bill_id") == bills["theirs"]]
        assert blocked and blocked[0]["status"] == "blocked", preview
        status, body = _post_json("/api/admin/billing/restore-stamped-credits",
                                  {"customer_id": other}, headers=admin)
        assert status == 200 and body["restored"] == [], body
        assert service.get_customer_credit_balance(other)["total_credit_balance"] == 0.0
    finally:
        for token in [token for token in portal.SESSIONS if token.startswith("phins_stamp_restore_")]:
            portal.SESSIONS.pop(token, None)
        portal.TRANSACTION_LEDGER.pop("TX-STAMP-RESTORE-SPEND", None)
        _drop_credit_books(portal, (owner, other), bills)
        for customer_id in (owner, other):
            portal.CUSTOMERS.pop(customer_id, None)


def test_a_restored_stamped_credit_is_still_there_after_a_restart(monkeypatch, _credit_snapshot_file):
    """The restore has to store the book, or the next boot loses the credit again."""
    import web_portal.server as portal

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-STAMP-RESTORE-3", "CUST-STAMP-RESTORE-4"
    for customer_id in (owner, other):
        portal.CUSTOMERS[customer_id] = {"id": customer_id, "name": "Stamp Restore"}
    bills = _overpaid_books(monkeypatch, portal, owner, other)
    service = portal.billing_credit_service
    admin = _trade_session(portal, "phins_stamp_restore_restart", "admin")
    customer = _trade_session(portal, "phins_stamp_restore_restart_owner", "customer", owner)
    try:
        status, body = _post_json("/api/billing/validate", {"customer_id": owner}, headers=customer)
        assert status == 200 and body["credits_detected"][0]["issued"] == 15.0, body
        service._credits.clear()
        service._customer_credits.clear()
        service._credit_transactions.clear()
        status, body = _post_json("/api/admin/billing/restore-stamped-credits",
                                  {"customer_id": owner}, headers=admin)
        assert status == 200 and len(body["restored"]) == 1, body
        stored = _credit_snapshot_file()
        credit_id = body["restored"][0]["credit_id"]
        assert credit_id in stored.get("billing_credits", {})

        _forget_credit_book(portal)
        portal._unapplied_credit_records.update(
            {key: stored[key] for key in portal._CREDIT_RECORD_KEYS if key in stored})
        portal._apply_loaded_credit_records()
        assert service.get_customer_credit_balance(owner)["total_credit_balance"] == 15.0
        assert portal.BILLING[bills["first"]]["credit_issued"] == {"overpayment": 15.0}
    finally:
        for token in [token for token in portal.SESSIONS if token.startswith("phins_stamp_restore_restart")]:
            portal.SESSIONS.pop(token, None)
        _drop_credit_books(portal, (owner, other), bills)
        for customer_id in (owner, other):
            portal.CUSTOMERS.pop(customer_id, None)


def _overpaid_books(monkeypatch, portal, owner, other):
    """The owner overpaid one bill by 15.00; another customer overpaid theirs by 2.00."""
    service = portal.billing_credit_service
    bills = {"first": "BILL-CHECK-GATE-1", "second": "BILL-CHECK-GATE-2", "theirs": "BILL-CHECK-GATE-3"}
    paid = {"first": 25.0, "second": 10.0, "theirs": 12.0}
    for name, bill_id in bills.items():
        holder = other if name == "theirs" else owner
        portal.BILLING[bill_id] = {"id": bill_id, "customer_id": holder, "amount": 10.0, "amount_due": 10.0,
                                   "amount_paid": paid[name], "status": "paid"}
    monkeypatch.setattr(service, "_notify_credit_available", lambda *args, **kwargs: None)
    return bills


def _unmark_bill(portal, bill_id):
    """Take the record of issued credit off a bill. Writing None is what removes the key from a stored row."""
    portal.BILLING[bill_id] = dict(portal.BILLING[bill_id], credit_issued=None)
    assert not portal.BILLING[bill_id].get("credit_issued")


def _credit_rows(portal, customer_id):
    """Every credit on the book for the customer, spent or not: (bill, type, amount)."""
    service = portal.billing_credit_service
    return sorted((credit.source_bill_id, credit.credit_type.value, float(credit.amount))
                  for credit in service._credits.values() if credit.customer_id == customer_id)


def test_a_billing_credit_balance_is_read_only_by_its_customer_or_by_staff(monkeypatch):
    import web_portal.server as portal

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-CREDIT-READ-1", "CUST-CREDIT-READ-2"
    path = "/api/billing/credits"
    bills = _credit_books(monkeypatch, portal, owner, other)
    callers = _payment_gate_sessions(portal, owner, other)
    not_yours = {"error": "Access denied - you can only access your own billing credits"}
    try:
        for customer_id in (owner, "CUST-NOT-THERE"):
            assert _post_json(path, {"customer_id": customer_id}, headers=callers["other"]) == (403, not_yours)
        assert _post_json(path, {"customer_id": owner}, headers=callers["blank"]) == (
            403, {"error": "Customer session invalid - no customer_id"})
        assert _post_json(path, {"customer_id": owner}, headers=callers["agent"]) == (
            403, {"error": "Customer session invalid - no customer_id"})
        # The actuary works the book but is not one of the roles that read a customer's money.
        assert _post_json(path, {"customer_id": owner}, headers=callers["actuary"]) == (
            403, {"error": "Access denied - invalid role"})
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        for customer_id in (owner, "CUST-NOT-THERE"):
            assert _post_json(path, {"customer_id": customer_id}) == (401, SIGNED_OUT)
        # A request that names no customer is answered as before.
        assert _post_json(path, {}) == (400, {"error": "customer_id is required"})

        # The customer reads their own, named or not, and the staff who read a customer's book read it.
        for caller, request in (("owner", {"customer_id": owner}), ("owner", {}), ("admin", {"customer_id": owner}),
                                ("accountant", {"customer_id": owner})):
            status, body = _post_json(path, request, headers=callers[caller])
            assert status == 200 and (body["customer_id"], body["total_credit_balance"]) == (owner, 20.0), (
                caller, body)
        # The other customer's own answer is their own empty balance.
        status, body = _post_json(path, {}, headers=callers["other"])
        assert status == 200 and (body["customer_id"], body["total_credit_balance"]) == (other, 0.0), body
    finally:
        _close_payment_gate_sessions(portal)
        _drop_credit_books(portal, (owner, other), bills)


def test_a_billing_check_is_run_only_by_its_customer_or_by_staff(monkeypatch):
    """The check issues credit, so it is a write on that customer's billing."""
    import copy

    import web_portal.server as portal

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-CHECK-GATE-1", "CUST-CHECK-GATE-2"
    path = "/api/billing/validate"
    bills = _overpaid_books(monkeypatch, portal, owner, other)
    callers = _payment_gate_sessions(portal, owner, other)
    saves = []
    monkeypatch.setattr(portal, "save_ledger_data", lambda *args, **kwargs: saves.append(kwargs) or True)

    def books():
        return copy.deepcopy((_credit_rows(portal, owner), _credit_rows(portal, other),
                              {bill_id: dict(portal.BILLING[bill_id]) for bill_id in bills.values()}))

    as_opened = books()
    assert as_opened[:2] == ([], [])
    try:
        for request in ({"customer_id": owner}, {"customer_id": owner, "auto_create_credits": False}):
            for caller in ("other", "blank"):
                assert _post_json(path, request, headers=callers[caller]) == (403, NOT_YOUR_CREDIT), (caller, request)
            assert _post_json(path, request, headers=callers["agent"]) == (403, {"error": "Access denied"}), request
        assert _post_json(path, {"customer_id": "CUST-NOT-THERE"}, headers=callers["other"]) == (403, NOT_YOUR_CREDIT)
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        for customer_id in (owner, "CUST-NOT-THERE"):
            assert _post_json(path, {"customer_id": customer_id}) == (401, SIGNED_OUT)
        assert _post_json(path, {}) == (400, {"error": "customer_id is required"})
        assert books() == as_opened and saves == []

        # A look that issues nothing leaves the books as they were, and says what it found.
        status, body = _post_json(path, {"customer_id": owner, "auto_create_credits": False}, headers=callers["owner"])
        assert status == 200 and body["overbilled_amount"] == 15.0, body
        assert [(row["bill_id"], row["amount"], row["issued"]) for row in body["credits_detected"]] == [
            (bills["first"], 15.0, 0.0)]
        assert books() == as_opened and saves == []

        # The customer checks their own billing: the overpayment is credited and the bill records it.
        status, body = _post_json(path, {}, headers=callers["owner"])
        assert status == 200, body
        assert [(row["bill_id"], row["amount"], row["issued"]) for row in body["credits_detected"]] == [
            (bills["first"], 15.0, 15.0)], body
        assert _credit_rows(portal, owner) == [(bills["first"], "overpayment", 15.0)]
        # The credit book is stored before the bill is marked, and then the mark is saved.
        assert portal.BILLING[bills["first"]]["credit_issued"] == {"overpayment": 15.0}
        assert saves == [{"force_db": True}, {}]
        # Staff who work the billing book run it for a customer.
        status, body = _post_json(path, {"customer_id": other}, headers=callers["accountant"])
        assert status == 200 and body["credits_detected"][0]["issued"] == 2.0, body
        assert _credit_rows(portal, other) == [(bills["theirs"], "overpayment", 2.0)]
        assert _credit_rows(portal, owner) == [(bills["first"], "overpayment", 15.0)]
    finally:
        _close_payment_gate_sessions(portal)
        _drop_credit_books(portal, (owner, other), bills)


def test_a_bill_is_credited_once_however_often_it_is_checked(monkeypatch):
    """Every check used to issue the whole overpayment again, and each copy could be spent."""
    import threading
    import time
    from decimal import Decimal

    import web_portal.server as portal

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-CHECK-ONCE-1", "CUST-CHECK-ONCE-2"
    service = portal.billing_credit_service
    bills = _overpaid_books(monkeypatch, portal, owner, other)
    first = bills["first"]
    callers = _payment_gate_sessions(portal, owner, other)
    marks = []
    # The server's own service sends the record on the bill to the next save.
    assert service.on_bill_credited is portal.mark_ledger_dirty
    monkeypatch.setattr(service, "on_bill_credited", lambda: marks.append(1))

    def balance():
        return service.get_customer_credit_balance(owner)["total_credit_balance"]

    try:
        # Checked through the route, the ledger report, and the service: one credit.
        for _ in range(3):
            status, body = _post_json("/api/billing/validate", {"customer_id": owner}, headers=callers["owner"])
            assert status == 200 and body["credits_detected"][0]["amount"] == 15.0, body
        status, body = _post_json("/api/billing/ledger-report", {"customer_id": owner}, headers=callers["owner"])
        assert status == 200 and body["summary"]["total_credits"] == 15.0, body
        found = service.validate_customer_billing(owner, auto_create_credits=True).to_dict()
        assert [(row["amount"], row["issued"]) for row in found["credits_detected"]] == [(15.0, 0.0)]
        assert found["overbilled_amount"] == 15.0 and found["warnings"]
        assert _credit_rows(portal, owner) == [(first, "overpayment", 15.0)] and balance() == 15.0 and marks == [1]

        # Spent credit is not issued again.
        status, body = _post_json("/api/billing/credits/apply-to-bill",
                                  {"customer_id": owner, "bill_id": bills["second"], "amount": 15},
                                  headers=callers["owner"])
        assert status in (200, 400), body
        spent = balance()
        for _ in range(2):
            service.validate_customer_billing(owner, auto_create_credits=True)
        assert balance() == spent and sum(row[2] for row in _credit_rows(portal, owner)) == 15.0

        # The bill carries the record, so a credit book that starts empty does not issue it again.
        kept = dict(service._credits), {key: list(ids) for key, ids in service._customer_credits.items()}
        service._credits.clear()
        service._customer_credits.clear()
        found = service.validate_customer_billing(owner, auto_create_credits=True).to_dict()
        assert found["credits_detected"][0]["issued"] == 0.0 and _credit_rows(portal, owner) == []
        service._credits.update(kept[0])
        service._customer_credits.update(kept[1])
        # A credit issued before bills carried the record is counted from the book
        # and written onto the bill, so a restart does not issue it again.
        _unmark_bill(portal, first)
        service.validate_customer_billing(owner, auto_create_credits=True)
        assert sum(row[2] for row in _credit_rows(portal, owner)) == 15.0
        assert portal.BILLING[first]["credit_issued"] == {"overpayment": 15.0}

        # A larger overpayment is credited by the difference only.
        row = dict(portal.BILLING[first], amount_paid=31.5)
        portal.BILLING[first] = row
        found = service.validate_customer_billing(owner, auto_create_credits=True).to_dict()
        assert [(row["amount"], row["issued"]) for row in found["credits_detected"]] == [(21.5, 6.5)]
        assert _credit_rows(portal, owner) == [(first, "overpayment", 6.5), (first, "overpayment", 15.0)]
        assert portal.BILLING[first]["credit_issued"] == {"overpayment": 21.5}
        # A smaller one takes nothing back and issues nothing.
        portal.BILLING[first] = dict(portal.BILLING[first], amount_paid=12.0)
        found = service.validate_customer_billing(owner, auto_create_credits=True).to_dict()
        assert [(row["amount"], row["issued"]) for row in found["credits_detected"]] == [(2.0, 0.0)]
        assert sum(row[2] for row in _credit_rows(portal, owner)) == 21.5

        # A record that cannot be read issues nothing, is left as it is, and is reported.
        for unreadable in ("15", 0, [15.0], {"overpayment": "a lot"}, {"overpayment": -1},
                           {"overpayment": float("inf")}):
            portal.BILLING[bills["theirs"]] = dict(portal.BILLING[bills["theirs"]], credit_issued=unreadable)
            found = service.validate_customer_billing(other, auto_create_credits=True).to_dict()
            assert found["is_valid"] is False and "no credit was issued" in found["errors"][-1], (unreadable, found)
            assert found["credits_detected"][0]["issued"] == 0.0 and _credit_rows(portal, other) == []
            assert portal.BILLING[bills["theirs"]]["credit_issued"] == unreadable

        # Two checks at once: the second waits for the first and finds the bill credited.
        _unmark_bill(portal, bills["theirs"])
        issued_for, started = service._credit_issued_for_bill, threading.Barrier(2, timeout=10)

        def slow_read(*args, **kwargs):
            amount = issued_for(*args, **kwargs)
            time.sleep(0.2)
            return amount

        monkeypatch.setattr(service, "_credit_issued_for_bill", slow_read)
        results = []

        def check():
            started.wait()
            results.append(service.validate_customer_billing(other, auto_create_credits=True).to_dict())

        threads = [threading.Thread(target=check) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        assert sorted(result["credits_detected"][0]["issued"] for result in results) == [0.0, 2.0]
        assert _credit_rows(portal, other) == [(bills["theirs"], "overpayment", 2.0)]
        monkeypatch.setattr(service, "_credit_issued_for_bill", issued_for)

        # A credit that is not created is not recorded on the bill, so the next check issues it.
        portal.BILLING[bills["second"]] = dict(portal.BILLING[bills["second"]], amount_paid=14.0, amount=10.0)
        before = _credit_rows(portal, owner)
        create = service.create_credit

        def refuses(*args, **kwargs):
            raise RuntimeError("the credit book is closed")

        monkeypatch.setattr(service, "create_credit", refuses)
        try:
            service.validate_customer_billing(owner, auto_create_credits=True)
        except RuntimeError:
            pass
        assert not portal.BILLING[bills["second"]].get("credit_issued") and _credit_rows(portal, owner) == before
        monkeypatch.setattr(service, "create_credit", create)
        found = service.validate_customer_billing(owner, auto_create_credits=True).to_dict()
        assert (bills["second"], 4.0, 4.0) in [
            (row["bill_id"], row["amount"], row["issued"]) for row in found["credits_detected"]]
        assert portal.BILLING[bills["second"]]["credit_issued"] == {"overpayment": 4.0}
        assert Decimal(str(sum(row[2] for row in _credit_rows(portal, owner)))) == Decimal("25.5")
    finally:
        _close_payment_gate_sessions(portal)
        _drop_credit_books(portal, (owner, other), bills)


def test_a_bill_paid_for_a_future_period_is_credited_once(monkeypatch):
    from datetime import datetime, timedelta, timezone

    import web_portal.server as portal

    _keep_injected_portal_state()
    owner = "CUST-CHECK-AHEAD-1"
    service = portal.billing_credit_service
    bill_id = "BILL-CHECK-AHEAD-1"
    later = datetime.now(timezone.utc) + timedelta(days=200)
    portal.BILLING[bill_id] = {
        "id": bill_id, "customer_id": owner, "amount": 40.0, "amount_due": 40.0, "amount_paid": 40.0,
        "status": "paid", "due_date": later.isoformat(), "billing_period": {"start": later.isoformat()}}
    monkeypatch.setattr(service, "_notify_credit_available", lambda *args, **kwargs: None)
    try:
        for issued in (40.0, 0.0, 0.0):
            found = service.validate_customer_billing(owner, auto_create_credits=True).to_dict()
            assert [(row["type"], row["amount"], row["issued"]) for row in found["credits_detected"]] == [
                ("billing_error", 40.0, issued)], found
            assert found["is_valid"] is False and found["future_billed_amount"] == 40.0
        assert _credit_rows(portal, owner) == [(bill_id, "billing_error", 40.0)]
        assert portal.BILLING[bill_id]["credit_issued"] == {"billing_error": 40.0}
    finally:
        _drop_credit_books(portal, (owner,), {"ahead": bill_id})


@pytest.fixture
def _credit_snapshot_file(_snapshot_file):
    """The ledger snapshot in a file of this test's own; what the test left on the credit book is dropped."""
    import web_portal.server as portal

    yield _snapshot_file
    portal._unapplied_credit_records.clear()
    service = portal.billing_credit_service
    service.withheld_credits.clear()
    service.withheld_transactions.clear()


def _forget_credit_book(portal):
    """What a restart does to the credit book: the process starts with none."""
    service = portal.billing_credit_service
    kept = (dict(service._credits), {key: list(ids) for key, ids in service._customer_credits.items()},
            list(service._credit_transactions))
    service._credits.clear()
    service._customer_credits.clear()
    del service._credit_transactions[:]
    return kept


def test_the_billing_credit_book_is_in_the_snapshot_and_comes_back_after_a_restart(monkeypatch,
                                                                                   _credit_snapshot_file):
    """The book used to be in memory only: a restart lost every credit, and a credited bill stayed credited."""
    import web_portal.server as portal

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-CREDIT-KEPT-1", "CUST-CREDIT-KEPT-2"
    service = portal.billing_credit_service
    assert service.store_book is portal._store_credit_book
    bills = _overpaid_books(monkeypatch, portal, owner, other)
    bills["open"] = "BILL-CHECK-GATE-4"
    portal.BILLING[bills["open"]] = {"id": bills["open"], "customer_id": owner, "amount": 9.0, "amount_due": 9.0,
                                     "amount_paid": 0.0, "status": "outstanding"}
    monkeypatch.setitem(portal.HEALTH_WALLETS, owner, {"balance": 100.0, "transactions": []})
    callers = _payment_gate_sessions(portal, owner, other)
    first = bills["first"]

    def stored_credits():
        return {key: entry["record"] for key, entry in _credit_snapshot_file()["billing_credits"].items()
                if entry["record"]["customer_id"] in (owner, other)}

    def stored_actions():
        rows = [entry["record"] for entry in _credit_snapshot_file()["billing_credit_transactions"].values()]
        return sorted(row["action"] for row in rows if row["customer_id"] == owner)

    try:
        # The credit is in the snapshot when the check answers, and the bill carries the mark.
        status, body = _post_json("/api/billing/validate", {}, headers=callers["owner"])
        assert status == 200 and body["credits_detected"][0]["issued"] == 15.0, body
        (credit_id, record), = stored_credits().items()
        assert (record["amount"], record["remaining_amount"], record["status"], record["source_bill_id"]) == (
            "15.00", "15.00", "active", first)
        assert portal.BILLING[first]["credit_issued"] == {"overpayment": 15.0}

        # Each way of spending it is in the snapshot when the request answers.
        status, body = _post_json("/api/billing/credits/apply-to-bill",
                                  {"customer_id": owner, "bill_id": bills["open"], "amount": 4},
                                  headers=callers["owner"])
        assert status == 200 and body["amount_applied"] == 4.0, body
        assert stored_credits()[credit_id]["remaining_amount"] == "11.00"
        status, body = _post_json("/api/billing/credits/transfer-to-wallet", {"customer_id": owner, "amount": 5},
                                  headers=callers["owner"])
        assert status == 200 and body["new_wallet_balance"] == 105.0, body
        assert stored_credits()[credit_id]["remaining_amount"] == "6.00"
        status, body = _post_json("/api/billing/credits/withdraw", {"customer_id": owner, "amount": 2},
                                  headers=callers["owner"])
        assert status == 200 and body["status"] == "pending_transfer", body
        withdrawal = body["withdrawal_id"]
        assert stored_credits()[credit_id]["remaining_amount"] == "4.00"
        assert stored_actions() == ["apply_to_bill", "create", "transfer_to_wallet", "withdraw"]
        before = (service._credits[credit_id], [row for row in service._credit_transactions
                                                if row["customer_id"] == owner])

        # A restart: the process starts with no credit book and reads the snapshot.
        _forget_credit_book(portal)
        status, body = _post_json("/api/billing/credits", {}, headers=callers["owner"])
        assert status == 200 and body["total_credit_balance"] == 0.0, body
        assert portal.load_ledger_data() is True
        portal.sync_loaded_algo_data()
        assert portal._unapplied_credit_records == {}
        assert portal._credit_records_health() == {"state": "intact", "withheld": 0, "unapplied_sections": 0}

        # The same credit with what was left on it, and the same transactions.
        assert service._credits[credit_id] == before[0] and service._credits[credit_id] is not before[0]
        assert [row for row in service._credit_transactions if row["customer_id"] == owner] == before[1]
        status, body = _post_json("/api/billing/credits", {}, headers=callers["owner"])
        assert status == 200 and body["total_credit_balance"] == 4.0, body
        status, body = _post_json("/api/billing/ledger-report", {"customer_id": owner}, headers=callers["owner"])
        assert status == 200 and body["summary"]["total_credits"] == 4.0, body
        assert withdrawal in {row["id"] for row in body["transactions"]}

        # Checked again, the bill is not credited again — with its mark or without it.
        for _ in range(2):
            status, body = _post_json("/api/billing/validate", {}, headers=callers["owner"])
            assert status == 200 and body["credits_detected"][0]["issued"] == 0.0, body
            assert _credit_rows(portal, owner) == [(first, "overpayment", 15.0)]
            assert portal.BILLING[first]["credit_issued"] == {"overpayment": 15.0}
            _unmark_bill(portal, first)
        service.validate_customer_billing(owner, auto_create_credits=True)

        # What is left is spent after the restart, and no more than that.
        status, body = _post_json("/api/billing/credits/withdraw", {"customer_id": owner, "amount": 4.01},
                                  headers=callers["owner"])
        assert status == 400 and body["error"] == "Insufficient credit balance", body
        status, body = _post_json("/api/billing/credits/withdraw", {"customer_id": owner, "amount": 4},
                                  headers=callers["owner"])
        assert status == 200 and body["new_balance"] == 0.0, body
        record = stored_credits()[credit_id]
        assert (record["remaining_amount"], record["status"]) == ("0.00", "withdrawn")
        assert len(stored_actions()) == 5
    finally:
        _close_payment_gate_sessions(portal)
        _drop_credit_books(portal, (owner, other), bills)


def test_a_withheld_billing_credit_is_not_spendable_and_the_snapshot_keeps_it_as_read(monkeypatch,
                                                                                      _credit_snapshot_file):
    import copy

    import web_portal.server as portal
    from services.billing_credit_service import CreditType

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-CREDIT-HELD-1", "CUST-CREDIT-HELD-2"
    service = portal.billing_credit_service
    bills = _overpaid_books(monkeypatch, portal, owner, other)
    callers = _payment_gate_sessions(portal, owner, other)
    try:
        credit = service.create_credit(owner, 20.0, CreditType.REFUND, reason="Refund")
        kept = service.create_credit(other, 3.0, CreditType.REFUND, reason="Refund")
        snapshot = _credit_snapshot_file()
        stored = {key: snapshot[key] for key in portal._CREDIT_RECORD_KEYS}
        # The file is edited while the server is down.
        stored["billing_credits"][credit.credit_id]["record"]["remaining_amount"] = "7500.00"
        as_read = copy.deepcopy(stored["billing_credits"][credit.credit_id])
        _forget_credit_book(portal)
        portal._unapplied_credit_records.update(stored)
        portal._apply_loaded_credit_records()

        assert portal._unapplied_credit_records == {}
        assert credit.credit_id not in service._credits and kept.credit_id in service._credits
        assert service.withheld_credits[credit.credit_id] == {"stored": as_read, "reason": "checksum_mismatch"}
        health = _get_json("/api/health")[1]["persistence"]["credit_records"]
        assert health == {"state": "withheld", "withheld": 1, "unapplied_sections": 0}

        # It is not a balance and cannot be spent; the other customer's credit is untouched.
        status, body = _post_json("/api/billing/credits", {}, headers=callers["owner"])
        assert status == 200 and body["total_credit_balance"] == 0.0, body
        status, body = _post_json("/api/billing/credits/withdraw", {"customer_id": owner, "amount": 1},
                                  headers=callers["owner"])
        assert status == 400 and body["error"] == "Insufficient credit balance", body
        status, body = _post_json("/api/billing/credits", {}, headers=callers["other"])
        assert status == 200 and body["total_credit_balance"] == 3.0, body
        # A bill is not credited while a credit record cannot be read, and is not marked.
        status, body = _post_json("/api/billing/validate", {}, headers=callers["owner"])
        assert status == 200 and body["is_valid"] is False and body["credits_detected"][0]["issued"] == 0.0, body
        assert "cannot be read; no credit was issued" in body["errors"][-1]
        assert not portal.BILLING[bills["first"]].get("credit_issued")

        # Every save writes the record back as it was read.
        assert portal.save_ledger_data() is True
        assert _credit_snapshot_file()["billing_credits"][credit.credit_id] == as_read
        assert kept.credit_id in _credit_snapshot_file()["billing_credits"]
    finally:
        _close_payment_gate_sessions(portal)
        _drop_credit_books(portal, (owner, other), bills)


def test_a_stored_credit_book_with_no_service_to_take_it_is_written_back_as_read(monkeypatch,
                                                                                  _credit_snapshot_file):
    import copy

    import web_portal.server as portal
    from services.billing_credit_service import CreditType

    _keep_injected_portal_state()
    owner = "CUST-CREDIT-WAIT-1"
    service = portal.billing_credit_service
    monkeypatch.setattr(service, "_notify_credit_available", lambda *args, **kwargs: None)
    try:
        credit = service.create_credit(owner, 12.0, CreditType.REFUND, reason="Refund")
        snapshot = _credit_snapshot_file()
        stored = copy.deepcopy({key: snapshot[key] for key in portal._CREDIT_RECORD_KEYS})
        _forget_credit_book(portal)

        # The snapshot is read before there is a credit service.
        monkeypatch.setattr(portal, "billing_credit_service", None)
        portal._unapplied_credit_records.update(copy.deepcopy(stored))
        portal._apply_loaded_credit_records()
        assert portal._unapplied_credit_records == stored
        assert portal._credit_records_health() == {"state": "unapplied", "withheld": 0, "unapplied_sections": 2}
        assert portal.save_ledger_data() is True
        assert {key: _credit_snapshot_file()[key] for key in portal._CREDIT_RECORD_KEYS} == stored

        # A credit issued before the stored book is taken is saved beside it, not instead of it.
        monkeypatch.setattr(portal, "billing_credit_service", service)
        with monkeypatch.context() as patch:
            patch.setattr(service, "restore_book_records", lambda sections: 1 / 0)
            portal._apply_loaded_credit_records()
            later = service.create_credit(owner, 1.5, CreditType.REFUND, reason="Refund")
        assert portal._unapplied_credit_records == stored
        assert set(_credit_snapshot_file()["billing_credits"]) >= {credit.credit_id, later.credit_id}
        assert _credit_snapshot_file()["billing_credits"][credit.credit_id] == stored["billing_credits"][
            credit.credit_id]

        # Once the service takes it, both are on the book.
        portal._apply_loaded_credit_records()
        assert portal._unapplied_credit_records == {}
        assert service.get_customer_credit_balance(owner)["total_credit_balance"] == 13.5
    finally:
        _drop_credit_books(portal, (owner,), {})


def test_a_waiting_credit_record_does_not_replace_the_live_one(monkeypatch, _credit_snapshot_file):
    """A spend on the book is what the next save writes, even while the stored copy is still waiting."""
    import copy

    import web_portal.server as portal
    from services.billing_credit_service import CreditType

    _keep_injected_portal_state()
    owner = "CUST-CREDIT-WAIT-2"
    service = portal.billing_credit_service
    monkeypatch.setattr(service, "_notify_credit_available", lambda *args, **kwargs: None)
    try:
        credit = service.create_credit(owner, 12.0, CreditType.REFUND, reason="Refund")
        stored = copy.deepcopy({key: _credit_snapshot_file()[key] for key in portal._CREDIT_RECORD_KEYS})
        assert service.withdraw_credit(owner, 5.0)["success"]
        live = copy.deepcopy(service.export_book_records()["billing_credits"][credit.credit_id])
        assert live["record"]["remaining_amount"] == "7.00"
        assert stored["billing_credits"][credit.credit_id]["record"]["remaining_amount"] == "12.00"

        # The stored copy is waiting, and the book already holds the spent credit.
        portal._unapplied_credit_records.update(copy.deepcopy(stored))
        assert portal.save_ledger_data() is True
        written = _credit_snapshot_file()["billing_credits"][credit.credit_id]
        assert written == live
        assert written["record"]["remaining_amount"] == "7.00"
    finally:
        portal._unapplied_credit_records.clear()
        _drop_credit_books(portal, (owner,), {})


def test_a_bill_is_not_marked_until_the_credit_book_is_where_a_restart_reads_it(monkeypatch):
    """The snapshot file is that place on a volume; off one, the copy in the database is."""
    import web_portal.server as portal

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-CREDIT-LATE-1", "CUST-CREDIT-LATE-2"
    service = portal.billing_credit_service
    bills = _overpaid_books(monkeypatch, portal, owner, other)
    callers = _payment_gate_sessions(portal, owner, other)
    first = bills["first"]
    saved = {"ok": False, "calls": []}

    def save(*args, **kwargs):
        saved["calls"].append(kwargs)
        return saved["ok"]

    class Copy:
        enabled = True
        state = "error"

        def status(self):
            return {"state": self.state}

    monkeypatch.setattr(portal, "save_ledger_data", save)
    monkeypatch.setattr(portal, "PERSISTENCE_ENABLED", True)
    try:
        # The save fails: the credit is issued, the bill is not marked, and the books wait for the next save.
        with portal._persistence_lock:
            portal._persistence_dirty = False
        status, body = _post_json("/api/billing/validate", {}, headers=callers["owner"])
        assert status == 200 and body["credits_detected"][0]["issued"] == 15.0, body
        assert _credit_rows(portal, owner) == [(first, "overpayment", 15.0)]
        assert not portal.BILLING[first].get("credit_issued") and portal._persistence_dirty is True
        assert saved["calls"][0] == {"force_db": True}
        # Checked again it is counted from the book: nothing more is issued and the bill is still not marked.
        status, body = _post_json("/api/billing/validate", {}, headers=callers["owner"])
        assert status == 200 and body["credits_detected"][0]["issued"] == 0.0, body
        assert _credit_rows(portal, owner) == [(first, "overpayment", 15.0)]
        assert not portal.BILLING[first].get("credit_issued")

        # The file is written but is not on a volume, and the copy in the database was not.
        saved["ok"] = True
        monkeypatch.setattr(portal, "persistence_file_on_volume", lambda: False)
        monkeypatch.setattr(portal, "_ledger_snapshot_store", Copy())
        assert portal._store_credit_book() is False
        service.validate_customer_billing(owner, auto_create_credits=True)
        assert not portal.BILLING[first].get("credit_issued")
        for state in ("pending", "blocked", "too_large", "empty"):
            Copy.state = state
            assert portal._store_credit_book() is False, state

        # The copy is written: the bill is marked, and the credit is still the one credit.
        Copy.state = "ok"
        assert portal._store_credit_book() is True
        service.validate_customer_billing(owner, auto_create_credits=True)
        assert portal.BILLING[first]["credit_issued"] == {"overpayment": 15.0}
        assert _credit_rows(portal, owner) == [(first, "overpayment", 15.0)]

        # A file on a volume is enough, and so is a file with no copy to keep beside it.
        Copy.state = "error"
        monkeypatch.setattr(portal, "persistence_file_on_volume", lambda: True)
        assert portal._store_credit_book() is True
        monkeypatch.setattr(portal, "persistence_file_on_volume", lambda: False)
        Copy.enabled = False
        assert portal._store_credit_book() is True
        monkeypatch.setattr(portal, "_ledger_snapshot_store", None)
        assert portal._store_credit_book() is True
        # A save that raises is a save that failed.
        monkeypatch.setattr(portal, "save_ledger_data", lambda *args, **kwargs: 1 / 0)
        assert portal._store_credit_book() is False
    finally:
        _close_payment_gate_sessions(portal)
        _drop_credit_books(portal, (owner, other), bills)


def test_a_credit_route_refuses_an_amount_or_a_wallet_that_moves_nothing(monkeypatch):
    """A negative withdrawal answered 200 and was entered on the ledger; another wallet type took the credit."""
    import copy

    import web_portal.server as portal
    from services.billing_credit_service import CreditType

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-CREDIT-SPEND-1", "CUST-CREDIT-SPEND-2"
    service = portal.billing_credit_service
    bills = _overpaid_books(monkeypatch, portal, owner, other)
    monkeypatch.setitem(portal.HEALTH_WALLETS, owner, {"balance": 100.0, "transactions": []})
    monkeypatch.setattr(service, "_notify_credit_available", lambda *args, **kwargs: None)
    callers = _payment_gate_sessions(portal, owner, other)
    ledger = []
    monkeypatch.setattr(portal, "record_transaction", lambda **row: ledger.append(row))
    try:
        service.create_credit(owner, 40.0, CreditType.REFUND, reason="Refund")

        def books():
            return copy.deepcopy((
                [credit.to_dict() for credit in service._credits.values() if credit.customer_id == owner],
                [row for row in service._credit_transactions if row["customer_id"] == owner],
                dict(portal.HEALTH_WALLETS[owner]), dict(portal.BILLING[bills["first"]])))

        before = books()
        for route, extra in (
            ("/api/billing/credits/withdraw", {}),
            ("/api/billing/credits/transfer-to-wallet", {}),
            ("/api/billing/credits/apply-to-bill", {"bill_id": bills["first"]}),
        ):
            for amount in (-5, -0.01, 0.004):
                status, body = _post_json(route, {"customer_id": owner, "amount": amount, **extra},
                                          headers=callers["owner"])
                assert status == 400 and body["error"] == "Amount must be a positive number", (route, amount, body)
        for wallet_type in ("investment_wallet", "savings", None):
            status, body = _post_json("/api/billing/credits/transfer-to-wallet",
                                      {"customer_id": owner, "amount": 10, "wallet_type": wallet_type},
                                      headers=callers["owner"])
            assert status == 400, (wallet_type, body)
            assert body["error"] == "Credit can be transferred to the health wallet only"
        assert books() == before and ledger == []

        # The health wallet, named or not, takes it.
        for payload in ({"wallet_type": "health_wallet"}, {}):
            status, body = _post_json("/api/billing/credits/transfer-to-wallet",
                                      {"customer_id": owner, "amount": 10, **payload}, headers=callers["owner"])
            assert status == 200 and body["success"] is True, body
        assert portal.HEALTH_WALLETS[owner]["balance"] == 120.0
        assert service.get_customer_credit_balance(owner)["total_credit_balance"] == 20.0
        assert [row["tx_type"] for row in ledger] == ["credit_transfer", "credit_transfer"]
    finally:
        _close_payment_gate_sessions(portal)
        _drop_credit_books(portal, (owner, other), bills)


def test_a_bill_is_deleted_under_its_lock_so_a_writer_that_read_it_does_not_put_it_back(monkeypatch):
    """The delete took no lock, so it could land between a credit check's read of the bill and its write."""
    import threading
    from decimal import Decimal

    import web_portal.server as portal
    from services.billing_credit_service import CreditType
    from services.savings_pipeline_service import named_row_lock

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    keep, default = "CUST-RESET-LOCK-1", "CUST-ASAF-001"
    added = _reset_books(portal, keep, default)
    admin = _trade_session(portal, "phins_reset_lock_admin", "admin")
    monkeypatch.setattr(portal, "save_ledger_data", lambda *args, **kwargs: True)
    service = portal.billing_credit_service
    monkeypatch.setattr(service, "_notify_credit_available", lambda *args, **kwargs: None)
    bill_id, other_bill = "BILL-RESET-GATE-1", "BILL-RESET-GATE-2"
    answers = []

    def reset():
        answers.append(_post_json(RESET_ROUTE, {"customer_id": keep}, headers=admin))

    try:
        # A writer holds the bill's lock: the reset waits for it and the bill is still on the book.
        with named_row_lock(f"bill:{bill_id}"):
            running = threading.Thread(target=reset)
            running.start()
            running.join(1.0)
            assert running.is_alive() and answers == [] and bill_id in portal.BILLING
            assert service._write_bill_credit_mark(bill_id, CreditType.OVERPAYMENT, Decimal("5.00")) is not None
        running.join(30)
        assert answers[0][0] == 200 and answers[0][1]["removed"]["bills"] == 1, answers
        assert bill_id not in portal.BILLING and other_bill in portal.BILLING

        # After the delete a writer finds no bill and writes none.
        assert service._write_bill_credit_mark(bill_id, CreditType.OVERPAYMENT, Decimal("5.00")) is None
        assert service.apply_to_bill(keep, bill_id) == {"success": False, "error": "Bill not found"}
        assert bill_id not in portal.BILLING

        # The helper every delete goes through waits the same way, and says whether there was a bill.
        with named_row_lock(f"bill:{other_bill}"):
            removed = []
            running = threading.Thread(target=lambda: removed.append(portal._remove_bill(other_bill)))
            running.start()
            running.join(0.5)
            assert running.is_alive() and other_bill in portal.BILLING
        running.join(30)
        assert removed == [True] and other_bill not in portal.BILLING
        assert portal._remove_bill(other_bill) is False
    finally:
        portal.SESSIONS.pop("phins_reset_lock_admin", None)
        _drop_reset_books(portal, keep, added)


def test_no_bill_is_deleted_without_its_lock():
    """Every delete of a bill in the portal goes through the helper that takes the bill lock."""
    import re
    from pathlib import Path

    import web_portal.server as portal

    source = Path(portal.__file__).read_text()
    deletes = re.findall(r"del BILLING\[|BILLING\.(?:pop|popitem|clear)\(", source)
    assert deletes == ["BILLING.pop("], deletes
    helper = source[source.index("def _remove_bill("):source.index("def verify_persistence_writable(")]
    assert 'named_row_lock(f"bill:{bill_id}")' in helper and "BILLING.pop(bill_id, None)" in helper


def test_a_bill_is_created_only_by_staff(monkeypatch):
    import web_portal.server as portal

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-BILL-GATE-1", "CUST-BILL-GATE-2"
    path, policy_id = "/api/billing/create", "POL-BILL-GATE-1"
    portal.POLICIES[policy_id] = {"id": policy_id, "customer_id": owner, "status": "active"}
    callers = _payment_gate_sessions(portal, owner, other)
    request = {"policy_id": policy_id, "amount_due": 120.0, "due_days": 30}
    saves = []
    monkeypatch.setattr(portal, "save_ledger_data", lambda *args, **kwargs: saves.append(1))

    def bills():
        return sorted(bill_id for bill_id, row in portal.BILLING.items() if row.get("policy_id") == policy_id)

    try:
        # The customer on the policy does not raise their own bill, and nobody else's.
        for caller in ("owner", "other", "blank", "agent"):
            for body in (request, {}, dict(request, amount_due="NaN")):
                assert _post_json(path, body, headers=callers[caller]) == (403, {"error": "Access denied"}), (
                    caller, body)
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        for body in (request, {}):
            assert _post_json(path, body) == (401, SIGNED_OUT), body
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", True)
        assert bills() == [] and saves == []

        # Staff who work the billing book raise it, with the checks the route had. Each bill is saved.
        created = []
        for caller in ("admin", "accountant", "actuary"):
            status, body = _post_json(path, request, headers=callers[caller])
            assert status == 201 and (body["bill"]["customer_id"], body["bill"]["amount_due"]) == (owner, 120.0), (
                caller, body)
            created.append(body["bill"]["bill_id"])
        assert bills() == sorted(created) and saves == [1, 1, 1]
        for body in ({"amount_due": 120.0}, dict(request, amount_due=-5)):
            assert _post_json(path, body, headers=callers["admin"]) == (
                400, {"error": "policy_id and valid amount_due required"}), body
        assert _post_json(path, dict(request, amount_due="NaN"), headers=callers["admin"]) == (
            400, {"error": "Invalid request", "details": "not a finite number"})
        assert bills() == sorted(created) and saves == [1, 1, 1]
    finally:
        _close_payment_gate_sessions(portal)
        for bill_id in bills():
            portal.BILLING.pop(bill_id, None)
        portal.POLICIES.pop(policy_id, None)


def test_the_billing_routes_with_no_session_still_answer_in_test_mode(monkeypatch):
    """The harness calls these routes with no token; that stays open only while PHINS_TEST_MODE is on."""
    import web_portal.server as portal

    _keep_injected_portal_state()
    owner, other = "CUST-BILL-PROBE-1", "CUST-BILL-PROBE-2"
    policy_id = "POL-BILL-PROBE-1"
    portal.POLICIES[policy_id] = {"id": policy_id, "customer_id": owner, "status": "active"}
    bills = _overpaid_books(monkeypatch, portal, owner, other)
    created = None
    try:
        assert portal.PHINS_TEST_MODE
        status, body = _post_json("/api/billing/create", {"policy_id": policy_id, "amount_due": 30.0})
        assert status == 201 and body["bill"]["customer_id"] == owner, body
        created = body["bill"]["bill_id"]
        status, body = _post_json("/api/billing/validate", {"customer_id": owner})
        assert status == 200 and body["credits_detected"][0]["issued"] == 15.0, body
        status, body = _post_json("/api/billing/credits", {"customer_id": owner})
        assert status == 200 and body["total_credit_balance"] == 15.0, body
    finally:
        _drop_credit_books(portal, (owner, other), dict(bills, created=created) if created else bills)
        portal.POLICIES.pop(policy_id, None)


def test_a_credit_spend_that_is_not_stored_leaves_the_bill_and_the_wallet(monkeypatch):
    """A spend used to answer success when the credit book was not stored."""
    import copy

    import web_portal.server as portal
    from services.billing_credit_service import CreditType, NOT_STORED

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-CREDIT-UNSTORED-1", "CUST-CREDIT-UNSTORED-2"
    service = portal.billing_credit_service
    bills = _overpaid_books(monkeypatch, portal, owner, other)
    bills["open"] = "BILL-CHECK-GATE-5"
    portal.BILLING[bills["open"]] = {"id": bills["open"], "customer_id": owner, "amount": 9.0, "amount_due": 9.0,
                                     "amount_paid": 0.0, "status": "outstanding"}
    monkeypatch.setitem(portal.HEALTH_WALLETS, owner, {"balance": 100.0, "transactions": []})
    monkeypatch.setattr(service, "_notify_credit_available", lambda *args, **kwargs: None)
    callers = _payment_gate_sessions(portal, owner, other)
    ledger = []
    monkeypatch.setattr(portal, "record_transaction", lambda **row: ledger.append(row))
    try:
        service.create_credit(owner, 20.0, CreditType.REFUND, reason="Refund")
        before = copy.deepcopy((
            service.get_customer_credit_balance(owner)["total_credit_balance"],
            dict(portal.BILLING[bills["open"]]),
            dict(portal.HEALTH_WALLETS[owner]),
            [row for row in service._credit_transactions if row["customer_id"] == owner],
        ))
        monkeypatch.setattr(service, "store_book", lambda: False)
        for route, body in (
            ("/api/billing/credits/withdraw", {"customer_id": owner, "amount": 4}),
            ("/api/billing/credits/transfer-to-wallet", {"customer_id": owner, "amount": 4}),
            ("/api/billing/credits/apply-to-bill", {"customer_id": owner, "bill_id": bills["open"], "amount": 4}),
        ):
            status, answer = _post_json(route, body, headers=callers["owner"])
            assert status == 503 and answer == {"success": False, "error": NOT_STORED}, (route, status, answer)
        assert service.get_customer_credit_balance(owner)["total_credit_balance"] == before[0]
        assert dict(portal.BILLING[bills["open"]])["amount_paid"] == before[1]["amount_paid"]
        assert portal.BILLING[bills["open"]]["status"] == "outstanding"
        assert portal.HEALTH_WALLETS[owner]["balance"] == before[2]["balance"]
        assert [row for row in service._credit_transactions if row["customer_id"] == owner] == before[3]
        assert ledger == []
    finally:
        _close_payment_gate_sessions(portal)
        _drop_credit_books(portal, (owner, other), bills)
        portal.HEALTH_WALLETS.pop(owner, None)


def test_a_credit_spend_is_one_transaction_with_the_bill_it_pays(monkeypatch):
    """With the database on, the paid bill and the spent credit book commit together."""
    import os

    import pytest

    import web_portal.server as portal
    from services.billing_credit_service import CreditType
    if os.environ.get("USE_DATABASE", "false").lower() in ("false", "0", "no") or not portal.USE_DATABASE:
        pytest.skip("the bill and the credit book share a transaction only with the database on")

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-CREDIT-UNIT-1", "CUST-CREDIT-UNIT-2"
    service = portal.billing_credit_service
    bills = _overpaid_books(monkeypatch, portal, owner, other)
    bills["open"] = "BILL-CHECK-UNIT-1"
    portal.BILLING[bills["open"]] = {"id": bills["open"], "customer_id": owner, "amount": 9.0, "amount_due": 9.0,
                                     "amount_paid": 0.0, "status": "outstanding"}
    monkeypatch.setattr(service, "_notify_credit_available", lambda *args, **kwargs: None)
    callers = _payment_gate_sessions(portal, owner, other)

    def stored_remaining():
        status, snapshot = portal._ledger_snapshot_store.load()
        assert status == "ok", status
        rows = (snapshot or {}).get("billing_credits") or {}
        mine = [entry["record"] for entry in rows.values()
                if isinstance(entry, dict) and (entry.get("record") or {}).get("customer_id") == owner]
        assert len(mine) == 1, mine
        return mine[0]["remaining_amount"], mine[0]["status"]

    def stored_bill():
        from database.manager import DatabaseManager
        with DatabaseManager() as db:
            row = db.billing.get_by_id(bills["open"])
        return None if row is None else (float(row.amount_paid or 0), str(row.status))

    try:
        store = portal._ledger_snapshot_store
        assert store is not None
        store.enable()
        credit = service.create_credit(owner, 12.0, CreditType.REFUND, reason="Refund")
        assert portal.save_ledger_data(force_db=True) is True
        assert stored_remaining() == ("12.00", "active")

        status, body = _post_json("/api/billing/credits/apply-to-bill",
                                  {"customer_id": owner, "bill_id": bills["open"], "amount": 4},
                                  headers=callers["owner"])
        assert status == 200 and body["amount_applied"] == 4.0, body
        assert stored_remaining() == ("8.00", "active")
        assert stored_bill() == (4.0, "partial")
        assert float(portal.BILLING[bills["open"]]["amount_paid"]) == 4.0

        assert store.enabled
        monkeypatch.setattr(store, "offer", lambda *args, **kwargs: "error")
        status, body = _post_json("/api/billing/credits/apply-to-bill",
                                  {"customer_id": owner, "bill_id": bills["open"], "amount": 3},
                                  headers=callers["owner"])
        assert status == 503 and body["success"] is False, body
        assert service.get_customer_credit_balance(owner)["total_credit_balance"] == 8.0
        assert float(portal.BILLING[bills["open"]]["amount_paid"]) == 4.0
        assert stored_remaining() == ("8.00", "active")
        assert stored_bill() == (4.0, "partial")
        assert credit.credit_id in service._credits
    finally:
        _close_payment_gate_sessions(portal)
        _drop_credit_books(portal, (owner, other), bills)


def test_a_file_only_credit_spend_waits_until_the_unit_commits(monkeypatch, _credit_snapshot_file):
    """With no database copy, the snapshot file used to show the spend before the unit committed."""
    import os

    import pytest

    import web_portal.server as portal
    from services.billing_credit_service import CreditType, NOT_STORED
    if os.environ.get("USE_DATABASE", "false").lower() in ("false", "0", "no") or not portal.USE_DATABASE:
        pytest.skip("the snapshot file waits for a money unit only with the database on")

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-CREDIT-FILE-1", "CUST-CREDIT-FILE-2"
    service = portal.billing_credit_service
    bills = _overpaid_books(monkeypatch, portal, owner, other)
    bills["open"] = "BILL-CHECK-FILE-1"
    portal.BILLING[bills["open"]] = {"id": bills["open"], "customer_id": owner, "amount": 9.0, "amount_due": 9.0,
                                     "amount_paid": 0.0, "status": "outstanding"}
    monkeypatch.setattr(service, "_notify_credit_available", lambda *args, **kwargs: None)
    callers = _payment_gate_sessions(portal, owner, other)
    store = portal._ledger_snapshot_store
    if store is not None:
        monkeypatch.setattr(store, "enabled", False)

    def file_remaining():
        snapshot = _credit_snapshot_file() or {}
        rows = snapshot.get("billing_credits") or {}
        mine = [entry["record"] for entry in rows.values()
                if isinstance(entry, dict) and (entry.get("record") or {}).get("customer_id") == owner]
        assert len(mine) == 1, mine
        return mine[0]["remaining_amount"], mine[0]["status"]

    seen = []
    real_store = portal._store_credit_book_in_unit

    def watching(unit):
        ok = real_store(unit)
        seen.append(file_remaining())
        return ok

    try:
        credit = service.create_credit(owner, 12.0, CreditType.REFUND, reason="Refund")
        assert portal.save_ledger_data(force_db=True) is True
        assert file_remaining() == ("12.00", "active")

        monkeypatch.setattr(portal, "_store_credit_book_in_unit", watching)
        status, body = _post_json("/api/billing/credits/apply-to-bill",
                                  {"customer_id": owner, "bill_id": bills["open"], "amount": 4},
                                  headers=callers["owner"])
        assert status == 200 and body["amount_applied"] == 4.0, body
        assert seen == [("12.00", "active")]
        assert file_remaining() == ("8.00", "active")
        assert float(portal.BILLING[bills["open"]]["amount_paid"]) == 4.0
        assert float(portal.BILLING[bills["open"]]["credit_applied"]) == 4.0
        assert portal.BILLING[bills["open"]]["status"] == "partial"

        def store_then_doom(unit):
            ok = real_store(unit)
            seen.append(file_remaining())
            if ok:
                unit.doom("file-only rollback")
            return ok

        seen.clear()
        monkeypatch.setattr(portal, "_store_credit_book_in_unit", store_then_doom)
        status, body = _post_json("/api/billing/credits/apply-to-bill",
                                  {"customer_id": owner, "bill_id": bills["open"], "amount": 3},
                                  headers=callers["owner"])
        assert status == 503 and body == {"success": False, "error": NOT_STORED}, body
        assert seen == [("8.00", "active")]
        assert file_remaining() == ("8.00", "active")
        assert service.get_customer_credit_balance(owner)["total_credit_balance"] == 8.0
        assert float(portal.BILLING[bills["open"]]["amount_paid"]) == 4.0
        assert float(portal.BILLING[bills["open"]]["credit_applied"]) == 4.0
        assert portal.BILLING[bills["open"]]["status"] == "partial"
        assert credit.credit_id in service._credits

        monkeypatch.setattr(portal, "_store_credit_book_in_unit", real_store)
        monkeypatch.setattr(portal, "verify_persistence_writable", lambda: False)
        status, body = _post_json("/api/billing/credits/apply-to-bill",
                                  {"customer_id": owner, "bill_id": bills["open"], "amount": 2},
                                  headers=callers["owner"])
        assert status == 503 and body == {"success": False, "error": NOT_STORED}, body
        assert file_remaining() == ("8.00", "active")
        assert service.get_customer_credit_balance(owner)["total_credit_balance"] == 8.0
        assert float(portal.BILLING[bills["open"]]["amount_paid"]) == 4.0
        assert float(portal.BILLING[bills["open"]]["credit_applied"]) == 4.0
    finally:
        _close_payment_gate_sessions(portal)
        _drop_credit_books(portal, (owner, other), bills)


def test_a_committed_credit_spend_is_taken_when_the_book_file_is_still_behind(monkeypatch):
    """A crash after the bill commits can restore the unspent credit. The bill stamp takes that spend."""
    import copy

    import web_portal.server as portal
    from services.billing_credit_service import CreditType

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-CREDIT-RECON-1", "CUST-CREDIT-RECON-2"
    service = portal.billing_credit_service
    bills = _overpaid_books(monkeypatch, portal, owner, other)
    bills["open"] = "BILL-CHECK-RECON-1"
    portal.BILLING[bills["open"]] = {"id": bills["open"], "customer_id": owner, "amount": 9.0, "amount_due": 9.0,
                                     "amount_paid": 0.0, "status": "outstanding"}
    monkeypatch.setattr(service, "_notify_credit_available", lambda *args, **kwargs: None)
    monkeypatch.setitem(portal.HEALTH_WALLETS, owner, {"balance": 20.0, "transactions": []})
    callers = _payment_gate_sessions(portal, owner, other)
    try:
        credit = service.create_credit(owner, 12.0, CreditType.REFUND, reason="Refund")
        before = copy.deepcopy(service.export_book_records())
        status, body = _post_json("/api/billing/credits/apply-to-bill",
                                  {"customer_id": owner, "bill_id": bills["open"], "amount": 4},
                                  headers=callers["owner"])
        assert status == 200 and body["amount_applied"] == 4.0, body
        assert float(portal.BILLING[bills["open"]]["credit_applied"]) == 4.0
        assert service.get_customer_credit_balance(owner)["total_credit_balance"] == 8.0

        # The bill kept the stamp. The book came back as it was before the spend.
        _forget_credit_book(portal)
        service.restore_book_records(before)
        assert service.get_customer_credit_balance(owner)["total_credit_balance"] == 12.0
        report = service.reconcile_durable_spends()
        assert report["applied"] == 4.0 and report["transferred"] == 0.0, report
        assert service.get_customer_credit_balance(owner)["total_credit_balance"] == 8.0
        assert float(portal.BILLING[bills["open"]]["amount_paid"]) == 4.0
        assert any(row.get("reconciled") and row.get("bill_id") == bills["open"]
                   for row in service._credit_transactions)

        again = service.reconcile_durable_spends()
        assert again["applied"] == 0.0 and again["transferred"] == 0.0, again
        assert service.get_customer_credit_balance(owner)["total_credit_balance"] == 8.0

        # A bill paid with credit before the stamp existed is left as it is.
        _forget_credit_book(portal)
        service.restore_book_records(before)
        portal.BILLING[bills["open"]] = dict(portal.BILLING[bills["open"]], credit_applied=None)
        report = service.reconcile_durable_spends()
        assert report["applied"] == 0.0, report
        assert service.get_customer_credit_balance(owner)["total_credit_balance"] == 12.0
        assert credit.credit_id in service._credits

        # A wallet transfer that the book missed is taken from the wallet row.
        portal.BILLING[bills["open"]] = dict(portal.BILLING[bills["open"]], credit_applied=4.0, amount_paid=4.0,
                                             status="partial")
        status, body = _post_json("/api/billing/credits/transfer-to-wallet",
                                  {"customer_id": owner, "amount": 3},
                                  headers=callers["owner"])
        assert status == 200 and body["new_wallet_balance"] == 23.0, body
        _forget_credit_book(portal)
        service.restore_book_records(before)
        # The apply stamp is still on the bill, and the wallet still holds the transfer.
        report = service.reconcile_durable_spends()
        assert report["applied"] == 4.0 and report["transferred"] == 3.0, report
        assert service.get_customer_credit_balance(owner)["total_credit_balance"] == 5.0
        assert portal.HEALTH_WALLETS[owner]["balance"] == 23.0
    finally:
        _close_payment_gate_sessions(portal)
        _drop_credit_books(portal, (owner, other), bills)
        portal.HEALTH_WALLETS.pop(owner, None)


def test_a_file_only_credit_spend_is_reconciled_after_a_crash_before_the_file_save(monkeypatch, _credit_snapshot_file):
    """With no database copy, a crash after commit left the file showing the credit unspent."""
    import os

    import pytest

    import web_portal.server as portal
    from services.billing_credit_service import CreditType
    if os.environ.get("USE_DATABASE", "false").lower() in ("false", "0", "no") or not portal.USE_DATABASE:
        pytest.skip("the bill commits apart from the snapshot file only with the database on")

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-CREDIT-CRASH-1", "CUST-CREDIT-CRASH-2"
    service = portal.billing_credit_service
    bills = _overpaid_books(monkeypatch, portal, owner, other)
    bills["open"] = "BILL-CHECK-CRASH-1"
    portal.BILLING[bills["open"]] = {"id": bills["open"], "customer_id": owner, "amount": 9.0, "amount_due": 9.0,
                                     "amount_paid": 0.0, "status": "outstanding"}
    monkeypatch.setattr(service, "_notify_credit_available", lambda *args, **kwargs: None)
    callers = _payment_gate_sessions(portal, owner, other)
    store = portal._ledger_snapshot_store
    if store is not None:
        monkeypatch.setattr(store, "enabled", False)

    def file_remaining():
        snapshot = _credit_snapshot_file() or {}
        rows = snapshot.get("billing_credits") or {}
        mine = [entry["record"] for entry in rows.values()
                if isinstance(entry, dict) and (entry.get("record") or {}).get("customer_id") == owner]
        assert len(mine) == 1, mine
        return mine[0]["remaining_amount"], mine[0]["status"]

    try:
        service.create_credit(owner, 12.0, CreditType.REFUND, reason="Refund")
        assert portal.save_ledger_data(force_db=True) is True
        assert file_remaining() == ("12.00", "active")
        stale = _credit_snapshot_file.path.read_bytes()

        status, body = _post_json("/api/billing/credits/apply-to-bill",
                                  {"customer_id": owner, "bill_id": bills["open"], "amount": 4},
                                  headers=callers["owner"])
        assert status == 200 and body["amount_applied"] == 4.0, body
        assert file_remaining() == ("8.00", "active")
        assert float(portal.BILLING[bills["open"]]["credit_applied"]) == 4.0

        # The unit committed the bill. The file save did not land.
        _credit_snapshot_file.path.write_bytes(stale)
        _forget_credit_book(portal)
        assert portal.load_ledger_data() is True
        portal.sync_loaded_algo_data()
        assert float(portal.BILLING[bills["open"]]["amount_paid"]) == 4.0
        assert float(portal.BILLING[bills["open"]]["credit_applied"]) == 4.0
        assert service.get_customer_credit_balance(owner)["total_credit_balance"] == 8.0
        assert file_remaining() == ("8.00", "active")

        status, body = _post_json("/api/billing/credits/apply-to-bill",
                                  {"customer_id": owner, "bill_id": bills["open"], "amount": 8.01},
                                  headers=callers["owner"])
        assert status == 400 and body["error"] == "Insufficient credit balance", body
    finally:
        _close_payment_gate_sessions(portal)
        _drop_credit_books(portal, (owner, other), bills)


def test_a_billing_ledger_report_is_read_only_by_its_customer_or_by_staff(monkeypatch):
    """The default refresh can issue credit, so a named report is a write."""
    import copy

    import web_portal.server as portal

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-LEDGER-GATE-1", "CUST-LEDGER-GATE-2"
    path = "/api/billing/ledger-report"
    bills = _overpaid_books(monkeypatch, portal, owner, other)
    callers = _payment_gate_sessions(portal, owner, other)

    def books():
        return copy.deepcopy((_credit_rows(portal, owner), _credit_rows(portal, other),
                              {bill_id: dict(portal.BILLING[bill_id]) for bill_id in bills.values()}))

    as_opened = books()
    try:
        for customer_id in (owner, "CUST-NOT-THERE"):
            assert _post_json(path, {"customer_id": customer_id}, headers=callers["other"]) == (403, NOT_YOUR_CREDIT)
        assert _post_json(path, {"customer_id": owner}, headers=callers["blank"]) == (403, NOT_YOUR_CREDIT)
        assert _post_json(path, {"customer_id": owner}, headers=callers["agent"]) == (
            403, {"error": "Access denied"})
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        assert _post_json(path, {"customer_id": owner}) == (401, SIGNED_OUT)
        assert _post_json(path, {}) == (403, {"error": "Admin or accountant role required for full ledger report"})
        assert books() == as_opened

        status, body = _post_json(path, {"customer_id": owner}, headers=callers["owner"])
        assert status == 200 and body["customer_id"] == owner, body
        assert _credit_rows(portal, owner) == [(bills["first"], "overpayment", 15.0)]
        status, body = _post_json(path, {"customer_id": other}, headers=callers["accountant"])
        assert status == 200 and body["customer_id"] == other, body
        assert _credit_rows(portal, other) == [(bills["theirs"], "overpayment", 2.0)]
        assert _credit_rows(portal, owner) == [(bills["first"], "overpayment", 15.0)]
    finally:
        _close_payment_gate_sessions(portal)
        _drop_credit_books(portal, (owner, other), bills)


def test_an_outstanding_bill_notice_is_sent_only_for_its_customer_or_by_staff(monkeypatch):
    import web_portal.server as portal

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-NOTICE-GATE-1", "CUST-NOTICE-GATE-2"
    path = "/api/billing/notify-outstanding"
    bills = {"owner": "BILL-NOTICE-GATE-1", "other": "BILL-NOTICE-GATE-2"}
    for name, customer_id in (("owner", owner), ("other", other)):
        portal.BILLING[bills[name]] = {
            "id": bills[name], "customer_id": customer_id, "amount": 10.0, "amount_due": 10.0,
            "amount_paid": 0.0, "status": "outstanding"}
    callers = _payment_gate_sessions(portal, owner, other)
    noticed = []
    service = portal.billing_credit_service
    original = service.check_and_notify_outstanding_bills

    def _noticed(customer_id=None):
        noticed.append(customer_id)
        return original(customer_id=customer_id)

    monkeypatch.setattr(service, "check_and_notify_outstanding_bills", _noticed)
    not_yours = {"error": "Access denied - you can only modify your own billing notice"}
    try:
        for customer_id in (owner, "CUST-NOT-THERE"):
            assert _post_json(path, {"customer_id": customer_id}, headers=callers["other"]) == (403, not_yours)
        assert _post_json(path, {"customer_id": owner}, headers=callers["blank"]) == (403, not_yours)
        assert _post_json(path, {"customer_id": owner}, headers=callers["agent"]) == (
            403, {"error": "Access denied"})
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        assert _post_json(path, {"customer_id": owner}) == (401, SIGNED_OUT)
        assert _post_json(path, {}) == (
            403, {"error": "Admin or accountant role required for system-wide notifications"})
        assert noticed == []

        status, body = _post_json(path, {"customer_id": owner}, headers=callers["owner"])
        assert status == 200 and body["success"] is True, body
        status, body = _post_json(path, {"customer_id": other}, headers=callers["admin"])
        assert status == 200 and body["success"] is True, body
        assert noticed == [owner, other]
    finally:
        _close_payment_gate_sessions(portal)
        for bill_id in bills.values():
            portal.BILLING.pop(bill_id, None)


def test_a_bill_overpayment_is_not_booked_as_premium(monkeypatch):
    """The cash collected stays on the bill. Only the amount still due is premium."""
    import web_portal.server as portal
    from services.financial_unification_service import ledger_cash_total

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner = "CUST-OVERPAY-BOOK-1"
    bill_id = "BILL-OVERPAY-BOOK-1"
    monkeypatch.setitem(portal.HEALTH_WALLETS, owner, {"balance": 100.0, "transactions": []})
    monkeypatch.setitem(portal.BILLING, bill_id, {
        "id": bill_id, "customer_id": owner, "amount": 10.0, "amount_due": 10.0,
        "amount_paid": 0.0, "status": "outstanding"})
    monkeypatch.setattr(portal.billing_credit_service, "_notify_credit_available", lambda *args, **kwargs: None)
    caller = _trade_session(portal, "phins_overpay_book", "customer", owner)
    booked = []
    original = portal.record_premium_cash_books

    def _books(**kwargs):
        booked.append(kwargs.get("amount"))
        return original(**kwargs)

    monkeypatch.setattr(portal, "record_premium_cash_books", _books)
    revenue_before = float(portal.PHINS_BALANCE_SHEET.get("total_revenue") or 0.0)
    try:
        status, body = _post_json("/api/billing/pay", {
            "bill_id": bill_id, "amount": 25.0, "payment_method": "health_wallet"}, headers=caller)
        assert status == 200, body
        assert (body["amount_paid"], body["premium_amount"], body["overpayment_amount"]) == (25.0, 10.0, 15.0)
        assert body["overpayment_credit"] == 15.0
        assert portal.HEALTH_WALLETS[owner]["balance"] == 75.0
        assert portal.BILLING[bill_id]["amount_paid"] == 25.0
        assert portal.BILLING[bill_id]["status"] == "paid"
        assert booked == [10.0]
        assert round(float(portal.PHINS_BALANCE_SHEET.get("total_revenue") or 0.0) - revenue_before, 2) == 10.0
        rows = [row for row in portal.TRANSACTION_LEDGER.values()
                if isinstance(row, dict) and row.get("customer_id") == owner
                and row.get("type") in ("premium_payment", "bill_payment")]
        assert len(rows) == 1 and rows[0]["amount"] == 25.0
        assert rows[0]["metadata"]["premium_amount"] == 10.0
        assert ledger_cash_total(rows, ("premium_payment", "bill_payment"))["total"] == 10.0
        assert _credit_rows(portal, owner) == [(bill_id, "overpayment", 15.0)]

        # A later check does not credit the same overpayment again, and books no more premium.
        status, body = _post_json("/api/billing/validate", {"customer_id": owner}, headers=caller)
        assert status == 200 and body["credits_detected"][0]["issued"] == 0.0, body
        assert _credit_rows(portal, owner) == [(bill_id, "overpayment", 15.0)]
        assert booked == [10.0]
    finally:
        portal.SESSIONS.pop("phins_overpay_book", None)
        _drop_credit_books(portal, (owner,), {"bill": bill_id})
        portal.HEALTH_WALLETS.pop(owner, None)


def test_remaining_billing_routes_are_closed_to_the_named_customer_or_staff(monkeypatch):
    """Charge, refund, history, statement, methods, auto-pay, stats, and transactions."""
    import copy

    import web_portal.server as portal

    _keep_injected_portal_state()
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 10_000)
    owner, other = "CUST-BILL-OPEN-1", "CUST-BILL-OPEN-2"
    policy_id, other_policy = "POL-BILL-OPEN-1", "POL-BILL-OPEN-2"
    bill_id, other_bill = "BILL-BILL-OPEN-1", "BILL-BILL-OPEN-2"
    txn_id = "TXN-BILL-OPEN-1"
    for customer_id, policy, bill in (
        (owner, policy_id, bill_id),
        (other, other_policy, other_bill),
    ):
        portal.CUSTOMERS[customer_id] = {
            "id": customer_id, "name": customer_id, "email": f"{customer_id.lower()}@example.com"}
        portal.POLICIES[policy] = {
            "id": policy, "customer_id": customer_id, "status": "active",
            "annual_premium": 120.0, "monthly_premium": 10.0,
            "payment_setup": {"auto_pay": True, "card_last4": "4242", "card_type": "visa",
                              "payment_method": "credit_card", "billing_frequency": "monthly"}}
        portal.BILLING[bill] = {
            "id": bill, "customer_id": customer_id, "policy_id": policy, "amount": 10.0,
            "amount_due": 10.0, "amount_paid": 10.0, "status": "paid",
            "paid_date": "2026-12-20T10:00:00", "created_date": "2026-12-01T10:00:00"}
        portal.HEALTH_WALLETS[customer_id] = {"customer_id": customer_id, "balance": 0.0, "transactions": []}
    portal.billing_engine.transactions[txn_id] = {
        "transaction_id": txn_id, "customer_id": owner, "policy_id": policy_id,
        "amount": 5.0, "status": "success", "timestamp": "2026-12-20T10:00:00"}
    callers = _payment_gate_sessions(portal, owner, other)
    not_yours_write = {
        "charge": {"error": "Access denied - you can only modify your own billing charge"},
        "payment method": {"error": "Access denied - you can only modify your own billing payment method"},
        "refund": {"error": "Access denied - you can only modify your own billing refund"},
        "auto-pay settings": {"error": "Access denied - you can only modify your own auto-pay settings"},
    }
    not_yours_read = {
        "history": {"error": "Access denied - you can only access your own billing history"},
        "statement": {"error": "Access denied - you can only access your own billing statement"},
        "methods": {"error": "Access denied - you can only access your own billing payment methods"},
        "refunds": {"error": "Access denied - you can only access your own billing refunds"},
        "auto-pay": {"error": "Access denied - you can only access your own auto-pay settings"},
    }
    card = {
        "card_number": "4242424242424242", "cardholder_name": "Owner", "cvv": "123",
        "expiry_month": "12", "expiry_year": "2030", "card_type": "visa"}

    def books():
        return copy.deepcopy((
            {bill: dict(portal.BILLING[bill]) for bill in (bill_id, other_bill)},
            {cid: dict(portal.HEALTH_WALLETS[cid]) for cid in (owner, other)},
            dict(portal.billing_engine.transactions.get(txn_id) or {}),
            dict(portal.POLICIES[policy_id].get("payment_setup") or {}),
        ))

    as_opened = books()
    try:
        for path, body, key in (
            ("/api/billing/charge", {"customer_id": owner, "policy_id": policy_id, "amount": 1.0}, "charge"),
            ("/api/billing/payment-method", {"customer_id": owner, **card}, "payment method"),
            ("/api/billing/customer-refund", {"customer_id": owner, "bill_id": bill_id, "amount": 1.0}, "refund"),
            ("/api/billing/auto-pay/configure",
             {"customer_id": owner, "policy_id": policy_id, "enabled": False}, "auto-pay settings"),
        ):
            assert _post_json(path, body, headers=callers["other"]) == (403, not_yours_write[key]), path
            assert _post_json(path, body, headers=callers["blank"]) == (403, not_yours_write[key]), path
            assert _post_json(path, body, headers=callers["agent"]) == (403, {"error": "Access denied"}), path
        assert _post_json("/api/billing/refund", {"transaction_id": txn_id}, headers=callers["other"]) == (
            403, not_yours_write["refund"])
        missing_refund = {"transaction_id": "TXN-BILL-OPEN-MISSING"}
        assert _post_json("/api/billing/refund", missing_refund, headers=callers["other"]) == (
            403, {"error": "Access denied"})
        assert _post_json("/api/billing/refund", missing_refund, headers=callers["owner"]) == (
            403, {"error": "Access denied"})
        assert _post_json("/api/billing/refund", missing_refund, headers=callers["agent"]) == (
            403, {"error": "Access denied"})
        status, body = _post_json("/api/billing/refund", missing_refund, headers=callers["accountant"])
        assert status == 400 and body == {
            "success": False, "error": "Transaction not found: TXN-BILL-OPEN-MISSING"}, body
        for path, body, key in (
            ("/api/billing/history", {"customer_id": owner}, "history"),
            ("/api/billing/statement", {"customer_id": owner}, "statement"),
            ("/api/billing/payment-methods", {"customer_id": owner}, "methods"),
            ("/api/billing/auto-pay/settings", {"customer_id": owner, "policy_id": policy_id}, "auto-pay"),
        ):
            assert _post_json(path, body, headers=callers["other"]) == (403, not_yours_read[key]), path
            assert _post_json(path, body, headers=callers["blank"]) == (
                403, {"error": "Customer session invalid - no customer_id"}), path
        assert _get_json(f"/api/billing/refundable?customer_id={owner}", headers=callers["other"]) == (
            403, not_yours_read["refunds"])
        assert _get_json(f"/api/billing/refundable?customer_id={owner}", headers=callers["blank"]) == (
            403, {"error": "Customer session invalid - no customer_id"})
        assert _get_json("/api/billing/stats", headers=callers["owner"]) == (
            403, {"error": "Admin or accountant role required for billing stats"})
        assert _post_json("/api/billing/stats", {}, headers=callers["owner"]) == (
            403, {"error": "Admin or accountant role required for billing stats"})
        assert _post_json("/api/billing/fraud-alerts", {}, headers=callers["owner"]) == (
            403, {"error": "Admin or accountant role required for billing fraud alerts"})
        status, body = _get_json("/api/billing/transactions", headers=callers["owner"])
        assert status == 200, body
        assert {row.get("customer_id") for row in body["transactions"]} <= {owner}
        assert other_bill not in {row.get("transaction_id") for row in body["transactions"]}
        status, body = _post_json("/api/billing/transactions", {}, headers=callers["owner"])
        assert status == 200, body
        assert {row.get("customer_id") for row in body["transactions"]} <= {owner}
        monkeypatch.setattr(portal, "PHINS_TEST_MODE", False)
        for path, body in (
            ("/api/billing/charge", {"customer_id": owner, "policy_id": policy_id, "amount": 1.0}),
            ("/api/billing/history", {"customer_id": owner}),
            ("/api/billing/statement", {"customer_id": owner}),
            ("/api/billing/payment-methods", {"customer_id": owner}),
            ("/api/billing/payment-method", {"customer_id": owner, **card}),
            ("/api/billing/refund", {"transaction_id": txn_id}),
            ("/api/billing/refund", {"transaction_id": "TXN-BILL-OPEN-MISSING"}),
            ("/api/billing/customer-refund", {"customer_id": owner, "bill_id": bill_id}),
            ("/api/billing/auto-pay/configure", {"customer_id": owner, "policy_id": policy_id}),
            ("/api/billing/auto-pay/settings", {"policy_id": policy_id}),
            ("/api/billing/stats", {}),
            ("/api/billing/transactions", {}),
            ("/api/billing/fraud-alerts", {}),
        ):
            assert _post_json(path, body) == (401, SIGNED_OUT), path
        assert _get_json("/api/billing/stats") == (401, SIGNED_OUT)
        assert _get_json("/api/billing/transactions") == (401, SIGNED_OUT)
        assert _get_json(f"/api/billing/refundable?customer_id={owner}") == (401, SIGNED_OUT)
        assert books() == as_opened

        monkeypatch.setattr(portal, "PHINS_TEST_MODE", True)
        status, body = _post_json("/api/billing/history", {"customer_id": owner}, headers=callers["owner"])
        assert status == 200 and "transactions" in body, body
        status, body = _post_json("/api/billing/statement", {"customer_id": owner}, headers=callers["accountant"])
        assert status == 200, body
        status, body = _post_json("/api/billing/payment-methods", {"customer_id": owner}, headers=callers["owner"])
        assert status == 200 and "payment_methods" in body, body
        status, body = _get_json(f"/api/billing/refundable?customer_id={owner}", headers=callers["owner"])
        assert status == 200 and body["count"] >= 1, body
        status, body = _post_json(
            "/api/billing/auto-pay/settings", {"policy_id": policy_id, "customer_id": owner},
            headers=callers["owner"])
        assert status == 200 and body["customer_id"] == owner, body
        status, body = _get_json("/api/billing/stats", headers=callers["admin"])
        assert status == 200 and "total_billed" in body, body
        status, body = _post_json("/api/billing/fraud-alerts", {}, headers=callers["accountant"])
        assert status == 200 and "alerts" in body, body
        status, body = _post_json(
            "/api/billing/auto-pay/configure",
            {"customer_id": owner, "policy_id": policy_id, "enabled": False},
            headers=callers["owner"])
        assert status == 200, body
        status, body = _post_json(
            "/api/billing/charge",
            {"customer_id": owner, "policy_id": policy_id, "amount": 1.0},
            headers=callers["admin"])
        assert status in (200, 400), body
        status, body = _post_json(
            "/api/billing/payment-method", {"customer_id": owner, **card}, headers=callers["owner"])
        assert status == 200 and body.get("success") is True, body
        status, body = _post_json(
            "/api/billing/customer-refund",
            {"customer_id": owner, "bill_id": bill_id, "amount": 1.0},
            headers=callers["owner"])
        assert status == 200 and body.get("success") is True, body
        status, body = _post_json(
            "/api/billing/refund", {"transaction_id": txn_id, "reason": "gate"},
            headers=callers["accountant"])
        assert status == 200 and body.get("success") is True, body
    finally:
        _close_payment_gate_sessions(portal)
        for customer_id in (owner, other):
            portal.CUSTOMERS.pop(customer_id, None)
            portal.HEALTH_WALLETS.pop(customer_id, None)
            portal.billing_engine.payment_methods.pop(customer_id, None)
            portal.billing_engine.billing_history.pop(customer_id, None)
        for key in (policy_id, other_policy):
            portal.POLICIES.pop(key, None)
        for key in (bill_id, other_bill):
            portal.BILLING.pop(key, None)
        portal.billing_engine.transactions.pop(txn_id, None)
