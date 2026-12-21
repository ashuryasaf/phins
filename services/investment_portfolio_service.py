"""
PHINS Investment Portfolio Service
===================================
World-class AI-driven investment portfolio management for insurance-linked savings.

Features:
- Multi-asset portfolio management (equities, bonds, crypto, indexes, currencies)
- Real-time market data integration
- Actuarial-based savings projections
- AI-powered portfolio optimization and recommendations
- Risk-adjusted return calculations
- Tax-efficient rebalancing suggestions
- Monte Carlo simulations for retirement planning
- ADL-adjusted benefit projections

This integrates with PHINS disability insurance to provide:
- Savings component management (25-90% of premium)
- Lump sum benefit projections
- Monthly income stream calculations
- Investment allocation adjustments
"""

import functools
import math
import random
import hashlib
import threading
import types
import typing
import dataclasses
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional, Any, Tuple
from dataclasses import dataclass, field, asdict
from enum import Enum
import json

from services.hydrated_store import from_jsonable, to_jsonable
from services.market_data_service import no_live_price, quote_stamp

# Asset class definitions
class AssetClass(str, Enum):
    EQUITY = "equity"
    FIXED_INCOME = "fixed_income"
    CRYPTO = "crypto"
    COMMODITY = "commodity"
    CURRENCY = "currency"
    INDEX = "index"
    REAL_ESTATE = "real_estate"
    ALTERNATIVE = "alternative"

class RiskProfile(str, Enum):
    CONSERVATIVE = "conservative"
    MODERATE_CONSERVATIVE = "moderate_conservative"
    MODERATE = "moderate"
    MODERATE_AGGRESSIVE = "moderate_aggressive"
    AGGRESSIVE = "aggressive"

@dataclass
class Asset:
    """Individual asset in portfolio"""
    symbol: str
    name: str
    asset_class: AssetClass
    quantity: float
    avg_cost: float
    current_price: float = 0.0
    currency: str = "USD"
    
    @property
    def market_value(self) -> float:
        return self.quantity * self.current_price
    
    @property
    def cost_basis(self) -> float:
        return self.quantity * self.avg_cost
    
    @property
    def unrealized_gain(self) -> float:
        return self.market_value - self.cost_basis
    
    @property
    def return_pct(self) -> float:
        if self.cost_basis == 0:
            return 0.0
        return (self.unrealized_gain / self.cost_basis) * 100

@dataclass
class PortfolioAllocation:
    """Target portfolio allocation"""
    equity_pct: float = 60.0
    fixed_income_pct: float = 25.0
    crypto_pct: float = 5.0
    commodity_pct: float = 5.0
    currency_pct: float = 3.0
    alternative_pct: float = 2.0
    
    def validate(self) -> bool:
        total = (self.equity_pct + self.fixed_income_pct + self.crypto_pct +
                self.commodity_pct + self.currency_pct + self.alternative_pct)
        return abs(total - 100.0) < 0.01

@dataclass
class SavingsAccount:
    """Customer savings account linked to insurance policy"""
    account_id: str
    customer_id: str
    policy_id: str
    balance: float = 0.0
    monthly_contribution: float = 0.0
    savings_rate_pct: float = 25.0  # Percentage of premium going to savings
    risk_profile: RiskProfile = RiskProfile.MODERATE
    target_allocation: PortfolioAllocation = field(default_factory=PortfolioAllocation)
    assets: List[Asset] = field(default_factory=list)
    transactions: List[Dict] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    
    def __post_init__(self):
        if not self.created_at:
            self.created_at = datetime.now().isoformat()
        self.updated_at = datetime.now().isoformat()

@dataclass
class InvestmentRecommendation:
    """AI-generated investment recommendation"""
    recommendation_id: str
    action: str  # buy, sell, hold, rebalance
    symbol: str
    asset_class: AssetClass
    reason: str
    confidence_score: float
    expected_return_pct: float
    risk_score: float
    time_horizon: str
    created_at: str = ""
    
    def __post_init__(self):
        if not self.created_at:
            self.created_at = datetime.now().isoformat()


# --------------------------------------------------------------------------
# Sealed book records
#
# A savings account and an algo order are kept with the ledger snapshot as
# one sealed record each: the plain JSON of the dataclass and the SHA-256 of
# that JSON. A stored record that cannot be applied is kept as it was read.
# --------------------------------------------------------------------------

SAVINGS_ACCOUNT_FORMAT = "phins-savings-account/1"

NOT_A_SEALED_RECORD = "not_a_sealed_record"
UNKNOWN_FORMAT = "unknown_format"
CHECKSUM_MISMATCH = "checksum_mismatch"
STORED_UNDER_ANOTHER_ID = "stored_under_another_id"
DOES_NOT_RESTORE = "does_not_restore_to_the_stored_record"
# The slot of a stored section that is not a mapping of records.
WHOLE_SECTION = "*"


def book_record(value: Any) -> Any:
    """``value`` as the plain JSON that is written. What is sealed is what is stored."""
    return json.loads(json.dumps(to_jsonable(value), default=str))


def seal_book_record(record_format: str, record: Dict[str, Any]) -> Dict[str, Any]:
    body = {"format": record_format, "record": record}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return {**body, "sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest()}


def open_book_record(stored: Any, record_format: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """The record inside a sealed entry, or ``None`` and why it is not applied."""
    if not isinstance(stored, dict) or set(stored) != {"format", "record", "sha256"}:
        return None, NOT_A_SEALED_RECORD
    record = stored["record"]
    if not isinstance(record, dict):
        return None, NOT_A_SEALED_RECORD
    if stored["format"] != record_format:
        return None, UNKNOWN_FORMAT
    if stored["sha256"] != seal_book_record(record_format, record)["sha256"]:
        return None, CHECKSUM_MISMATCH
    return record, ""


def keeps_record(stored: Any, restored: Any) -> bool:
    """Whether ``restored`` holds every value ``stored`` does. A field added since may be extra."""
    if isinstance(stored, dict):
        return isinstance(restored, dict) and all(
            key in restored and keeps_record(value, restored[key]) for key, value in stored.items()
        )
    if isinstance(stored, list):
        return (
            isinstance(restored, list)
            and len(stored) == len(restored)
            and all(keeps_record(a, b) for a, b in zip(stored, restored))
        )
    if type(stored) is not type(restored):
        return False
    if isinstance(stored, float) and stored != stored:
        return restored != restored
    return stored == restored


def holds_declared_types(value: Any, declared: Any) -> bool:
    """Whether ``value`` is what its field declares: a number where a number is kept, text where text is.

    The codec passes a plain value through as it finds it, so a sealed record
    can carry text or a flag in a money field. Such a record would be applied
    and then fail the first time the figure is used. A whole number is a
    number; a flag is not. A field declared ``Any``, and the inside of a
    plain ``Dict`` or ``List``, is not looked into.
    """
    if declared is Any or isinstance(declared, (str, typing.TypeVar)):
        return True
    if declared is type(None):
        return value is None
    origin = typing.get_origin(declared)
    if origin is typing.Union or origin is types.UnionType:
        return any(holds_declared_types(value, option) for option in typing.get_args(declared))
    if dataclasses.is_dataclass(declared):
        if not isinstance(value, declared):
            return False
        hints = typing.get_type_hints(declared)
        return all(
            holds_declared_types(getattr(value, item.name), hints.get(item.name, Any))
            for item in dataclasses.fields(declared)
        )
    if isinstance(declared, type) and issubclass(declared, Enum):
        return isinstance(value, declared)
    if declared is float:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if declared is int:
        return isinstance(value, int) and not isinstance(value, bool)
    if declared is str or declared is bool:
        return isinstance(value, declared)
    container = origin or declared
    if container is list:
        inner = typing.get_args(declared)
        return isinstance(value, list) and all(holds_declared_types(item, inner[0]) for item in value if inner)
    if container is dict:
        inner = typing.get_args(declared)
        return isinstance(value, dict) and (
            len(inner) != 2 or all(holds_declared_types(item, inner[1]) for item in value.values())
        )
    return True


def restore_book_records(
    stored_section: Any,
    record_format: str,
    id_field: str,
    decode: Callable[[Dict[str, Any]], Any],
    live: Dict[str, Any],
    withheld: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """Apply a stored section to ``live``.

    A record already in ``live`` is left as it is. A record whose seal does
    not match, whose format is not this one, that sits under another id, or
    that does not decode to the same values is not applied: it goes to
    ``withheld`` as it was read, with the reason, and is written back
    unchanged on the next save.
    """
    report: Dict[str, Any] = {"restored": 0, "kept_live": 0, "withheld": {}}
    if stored_section is None:
        return report
    entries = stored_section if isinstance(stored_section, dict) else {WHOLE_SECTION: stored_section}
    for key, stored in entries.items():
        slot = str(key)
        if slot in live:
            report["kept_live"] += 1
            continue
        record, reason = open_book_record(stored, record_format)
        restored = None
        if record is not None and str(record.get(id_field) or "") != slot:
            reason = STORED_UNDER_ANOTHER_ID
        elif record is not None:
            try:
                restored = decode(record)
            except Exception as exc:
                reason = f"{DOES_NOT_RESTORE}:{type(exc).__name__}"
        if restored is None:
            withheld[slot] = {"stored": stored, "reason": reason}
            report["withheld"][slot] = reason
            continue
        live[slot] = restored
        withheld.pop(slot, None)
        report["restored"] += 1
    return report


def savings_account_record(account: "SavingsAccount") -> Dict[str, Any]:
    return book_record(account)


def restore_savings_account(record: Dict[str, Any]) -> "SavingsAccount":
    """The account a stored record holds. Raises when it would not be the same account."""
    account = from_jsonable(SavingsAccount, record)
    if not isinstance(account, SavingsAccount):
        raise ValueError(DOES_NOT_RESTORE)
    if not holds_declared_types(account, SavingsAccount):
        raise TypeError(DOES_NOT_RESTORE)
    # ``__post_init__`` stamps the time of construction.
    if "updated_at" in record:
        account.updated_at = record["updated_at"]
    if not keeps_record(record, savings_account_record(account)):
        raise ValueError(DOES_NOT_RESTORE)
    return account


def savings_account_mark(stored: Any) -> str:
    """What a stored account entry holds, apart from the price mark on each held asset.

    Reading a portfolio refreshes ``current_price`` from the price book. That
    alone is not a change to the customer's account, so the periodic save
    does not write for it. Anything else in the entry counts.
    """
    record = stored.get("record") if isinstance(stored, dict) else None
    assets = record.get("assets") if isinstance(record, dict) else None
    if not isinstance(assets, list) or not all(isinstance(asset, dict) for asset in assets):
        return json.dumps(stored, sort_keys=True, default=str)
    unmarked = [{key: value for key, value in asset.items() if key != "current_price"} for asset in assets]
    return json.dumps(
        {**stored, "sha256": None, "record": {**record, "assets": unmarked}}, sort_keys=True, default=str,
    )


class SavingsAccountWithheld(Exception):
    """A stored account with this id failed its check and was not applied."""


def writes_book(method):
    """Run a writer under the book lock.

    The snapshot is read under the same lock, so it never holds half of a write.
    """
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self.book_lock:
            return method(self, *args, **kwargs)
    return wrapper


class InvestmentPortfolioService:
    """
    Core service for managing investment portfolios linked to insurance policies.
    """
    
    # Expected returns by asset class (annual)
    EXPECTED_RETURNS = {
        AssetClass.EQUITY: 0.08,
        AssetClass.FIXED_INCOME: 0.04,
        AssetClass.CRYPTO: 0.15,
        AssetClass.COMMODITY: 0.05,
        AssetClass.CURRENCY: 0.02,
        AssetClass.INDEX: 0.07,
        AssetClass.REAL_ESTATE: 0.06,
        AssetClass.ALTERNATIVE: 0.10,
    }
    
    # Risk (standard deviation) by asset class
    RISK_PROFILES = {
        AssetClass.EQUITY: 0.18,
        AssetClass.FIXED_INCOME: 0.05,
        AssetClass.CRYPTO: 0.60,
        AssetClass.COMMODITY: 0.20,
        AssetClass.CURRENCY: 0.08,
        AssetClass.INDEX: 0.15,
        AssetClass.REAL_ESTATE: 0.12,
        AssetClass.ALTERNATIVE: 0.25,
    }
    
    # Risk profile allocations
    RISK_ALLOCATIONS = {
        RiskProfile.CONSERVATIVE: PortfolioAllocation(
            equity_pct=20, fixed_income_pct=60, crypto_pct=0,
            commodity_pct=5, currency_pct=10, alternative_pct=5
        ),
        RiskProfile.MODERATE_CONSERVATIVE: PortfolioAllocation(
            equity_pct=35, fixed_income_pct=45, crypto_pct=2,
            commodity_pct=8, currency_pct=5, alternative_pct=5
        ),
        RiskProfile.MODERATE: PortfolioAllocation(
            equity_pct=50, fixed_income_pct=30, crypto_pct=5,
            commodity_pct=7, currency_pct=3, alternative_pct=5
        ),
        RiskProfile.MODERATE_AGGRESSIVE: PortfolioAllocation(
            equity_pct=65, fixed_income_pct=15, crypto_pct=10,
            commodity_pct=5, currency_pct=2, alternative_pct=3
        ),
        RiskProfile.AGGRESSIVE: PortfolioAllocation(
            equity_pct=75, fixed_income_pct=5, crypto_pct=15,
            commodity_pct=3, currency_pct=0, alternative_pct=2
        ),
    }
    
    # Market data (will be updated by real-time service)
    MARKET_DATA: Dict[str, Dict] = {}
    
    def __init__(self):
        self.accounts: Dict[str, SavingsAccount] = {}
        # Stored accounts that were not applied: id -> {"stored", "reason"}.
        self.withheld_accounts: Dict[str, Dict[str, Any]] = {}
        # Held by every writer of an account and by the snapshot. The algo
        # order list shares it, so an order and its position are read together.
        self.book_lock = threading.RLock()
        self.recommendations: Dict[str, List[InvestmentRecommendation]] = {}
        self._init_market_data()

    def export_account_records(self) -> Dict[str, Any]:
        """Every savings account as a sealed record. A withheld one is written as it was read."""
        with self.book_lock:
            sealed: Dict[str, Any] = {}
            for account_id, account in list(self.accounts.items()):
                if isinstance(account, SavingsAccount):
                    sealed[str(account_id)] = seal_book_record(
                        SAVINGS_ACCOUNT_FORMAT, savings_account_record(account),
                    )
            for slot, entry in self.withheld_accounts.items():
                sealed[slot] = entry["stored"]
            return sealed

    def restore_account_records(self, stored_section: Any) -> Dict[str, Any]:
        """Apply the stored accounts. See ``restore_book_records``."""
        with self.book_lock:
            return restore_book_records(
                stored_section, SAVINGS_ACCOUNT_FORMAT, "account_id", restore_savings_account,
                self.accounts, self.withheld_accounts,
            )
    
    def _init_market_data(self):
        """Initialize market data with realistic values"""
        self.MARKET_DATA = {
            # Equities
            "SPY": {"price": 478.50, "name": "S&P 500 ETF", "class": AssetClass.EQUITY, "change_24h": 0.45},
            "QQQ": {"price": 405.20, "name": "NASDAQ 100 ETF", "class": AssetClass.EQUITY, "change_24h": 0.82},
            "VTI": {"price": 245.30, "name": "Total Stock Market ETF", "class": AssetClass.EQUITY, "change_24h": 0.38},
            "VXUS": {"price": 58.90, "name": "International Stock ETF", "class": AssetClass.EQUITY, "change_24h": -0.25},
            "VWO": {"price": 42.15, "name": "Emerging Markets ETF", "class": AssetClass.EQUITY, "change_24h": 0.15},
            
            # Fixed Income
            "BND": {"price": 72.50, "name": "Total Bond Market ETF", "class": AssetClass.FIXED_INCOME, "change_24h": 0.05},
            "TLT": {"price": 92.30, "name": "20+ Year Treasury ETF", "class": AssetClass.FIXED_INCOME, "change_24h": 0.12},
            "LQD": {"price": 108.45, "name": "Investment Grade Corp Bond", "class": AssetClass.FIXED_INCOME, "change_24h": 0.08},
            "HYG": {"price": 76.20, "name": "High Yield Corp Bond ETF", "class": AssetClass.FIXED_INCOME, "change_24h": 0.15},
            
            # Crypto
            "BTC": {"price": 97500.00, "name": "Bitcoin", "class": AssetClass.CRYPTO, "change_24h": 2.35},
            "ETH": {"price": 3450.00, "name": "Ethereum", "class": AssetClass.CRYPTO, "change_24h": 1.85},
            "SOL": {"price": 185.00, "name": "Solana", "class": AssetClass.CRYPTO, "change_24h": 3.20},
            "USDC": {"price": 1.00, "name": "USD Coin", "class": AssetClass.CRYPTO, "change_24h": 0.00},
            
            # Commodities
            "GLD": {"price": 188.50, "name": "Gold ETF", "class": AssetClass.COMMODITY, "change_24h": 0.25},
            "SLV": {"price": 22.30, "name": "Silver ETF", "class": AssetClass.COMMODITY, "change_24h": 0.45},
            "USO": {"price": 78.90, "name": "Oil ETF", "class": AssetClass.COMMODITY, "change_24h": -1.20},
            
            # Currencies
            "EUR": {"price": 1.08, "name": "Euro", "class": AssetClass.CURRENCY, "change_24h": 0.15},
            "GBP": {"price": 1.27, "name": "British Pound", "class": AssetClass.CURRENCY, "change_24h": 0.08},
            "JPY": {"price": 0.0067, "name": "Japanese Yen", "class": AssetClass.CURRENCY, "change_24h": -0.22},
            "CHF": {"price": 1.13, "name": "Swiss Franc", "class": AssetClass.CURRENCY, "change_24h": 0.05},
            "ILS": {"price": 0.28, "name": "Israeli Shekel", "class": AssetClass.CURRENCY, "change_24h": 0.10},
            
            # Indexes
            "^SPX": {"price": 4785.00, "name": "S&P 500 Index", "class": AssetClass.INDEX, "change_24h": 0.45},
            "^NDX": {"price": 16850.00, "name": "NASDAQ 100 Index", "class": AssetClass.INDEX, "change_24h": 0.82},
            "^DJI": {"price": 37850.00, "name": "Dow Jones Index", "class": AssetClass.INDEX, "change_24h": 0.35},
            "^FTSE": {"price": 7680.00, "name": "FTSE 100 Index", "class": AssetClass.INDEX, "change_24h": 0.28},
            "^DAX": {"price": 16780.00, "name": "DAX Index", "class": AssetClass.INDEX, "change_24h": 0.55},
            "^TA125": {"price": 1920.00, "name": "Tel Aviv 125 Index", "class": AssetClass.INDEX, "change_24h": 0.42},
        }
    
    def update_market_prices(self, prices: Dict[str, float]):
        """Update market prices from real-time feed"""
        for symbol, price in prices.items():
            if symbol in self.MARKET_DATA:
                old_price = self.MARKET_DATA[symbol]["price"]
                self.MARKET_DATA[symbol]["price"] = price
                if old_price > 0:
                    self.MARKET_DATA[symbol]["change_24h"] = ((price - old_price) / old_price) * 100
    
    @writes_book
    def create_savings_account(self, customer_id: str, policy_id: str,
                               monthly_contribution: float, savings_rate_pct: float = 25.0,
                               risk_profile: RiskProfile = RiskProfile.MODERATE) -> SavingsAccount:
        """Create a new savings account linked to policy"""
        # Generate account ID using sanitized customer and policy IDs
        cust_part = customer_id.replace('-', '').replace('_', '')[:8].upper()
        pol_part = policy_id.replace('-', '').replace('_', '')[-4:].upper()
        account_id = f"SAV-{cust_part}-{pol_part}"
        # A new account here would take the place of the stored one.
        if account_id in self.withheld_accounts:
            raise SavingsAccountWithheld(account_id)
        
        account = SavingsAccount(
            account_id=account_id,
            customer_id=customer_id,
            policy_id=policy_id,
            monthly_contribution=monthly_contribution,
            savings_rate_pct=savings_rate_pct,
            risk_profile=risk_profile,
            target_allocation=self.RISK_ALLOCATIONS[risk_profile]
        )
        
        self.accounts[account_id] = account
        return account
    
    def get_account(self, account_id: str) -> Optional[SavingsAccount]:
        """Get savings account by ID"""
        return self.accounts.get(account_id)
    
    def get_customer_accounts(self, customer_id: str) -> List[SavingsAccount]:
        """Get all savings accounts for a customer"""
        return [acc for acc in self.accounts.values() if acc.customer_id == customer_id]
    
    @writes_book
    def deposit(self, account_id: str, amount: float, source: str = "premium_allocation") -> Dict:
        """Deposit funds into savings account"""
        account = self.accounts.get(account_id)
        if not account:
            return {"success": False, "error": "Account not found"}
        
        account.balance += amount
        transaction = {
            "id": f"TXN-{datetime.now().strftime('%Y%m%d%H%M%S')}-{random.randint(1000,9999)}",
            "type": "deposit",
            "amount": amount,
            "source": source,
            "timestamp": datetime.now().isoformat(),
            "balance_after": account.balance
        }
        account.transactions.append(transaction)
        account.updated_at = datetime.now().isoformat()
        
        return {"success": True, "transaction": transaction, "new_balance": account.balance}
    
    @writes_book
    def withdraw(self, account_id: str, amount: float, reason: str = "withdrawal") -> Dict:
        """Withdraw funds from savings account"""
        account = self.accounts.get(account_id)
        if not account:
            return {"success": False, "error": "Account not found"}
        
        if amount > account.balance:
            return {"success": False, "error": "Insufficient funds"}
        
        account.balance -= amount
        transaction = {
            "id": f"TXN-{datetime.now().strftime('%Y%m%d%H%M%S')}-{random.randint(1000,9999)}",
            "type": "withdrawal",
            "amount": -amount,
            "reason": reason,
            "timestamp": datetime.now().isoformat(),
            "balance_after": account.balance
        }
        account.transactions.append(transaction)
        account.updated_at = datetime.now().isoformat()
        
        return {"success": True, "transaction": transaction, "new_balance": account.balance}
    
    def _quoted_price(self, symbol: str, quote: Optional[Dict]) -> Optional[float]:
        """The price of a dated live quote, written to the price book; ``None`` when the quote is not one."""
        if not isinstance(quote, dict) or not quote.get("ok"):
            return None
        try:
            price = float(quote.get("price"))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(price) or price <= 0:
            return None
        if symbol in self.MARKET_DATA:
            self.MARKET_DATA[symbol]["price"] = price
        return price

    @writes_book
    def invest(self, account_id: str, symbol: str, amount: float, *, spend_cash: bool = True,
               quote: Optional[Dict] = None) -> Dict:
        """Invest funds into a specific asset.

        ``spend_cash`` is false when the caller already reserved the cash on
        the investment row and the health wallet. The caller then removes
        the investment-row portion from this cash figure. Wallet cash that
        was never on the portfolio is not removed here.

        ``quote`` is the dated live quote a customer's own buy is priced from
        (``MarketDataService.trade_quote``). A quote that is not one refuses
        the buy. With no quote the price book is used, as the bots do.
        """
        account = self.accounts.get(account_id)
        if not account:
            return {"success": False, "error": "Account not found"}
        
        if spend_cash and amount > account.balance:
            return {"success": False, "error": "Insufficient funds"}
        
        market = self.MARKET_DATA.get(symbol)
        if not market:
            return {"success": False, "error": f"Unknown asset: {symbol}"}
        
        stamp: Dict = {}
        if quote is not None:
            price = self._quoted_price(symbol, quote)
            if price is None:
                return no_live_price(quote, symbol)
            stamp = quote_stamp(quote)
        else:
            price = market["price"]
        quantity = amount / price
        
        # Check if we already have this asset
        existing = next((a for a in account.assets if a.symbol == symbol), None)
        if existing:
            # Average up/down
            total_cost = existing.cost_basis + amount
            total_qty = existing.quantity + quantity
            existing.quantity = total_qty
            existing.avg_cost = total_cost / total_qty
            existing.current_price = price
        else:
            asset = Asset(
                symbol=symbol,
                name=market["name"],
                asset_class=market["class"],
                quantity=quantity,
                avg_cost=price,
                current_price=price
            )
            account.assets.append(asset)
        
        if spend_cash:
            account.balance -= amount
        transaction = {
            "id": f"INV-{datetime.now().strftime('%Y%m%d%H%M%S')}-{random.randint(1000,9999)}",
            "type": "invest",
            "symbol": symbol,
            "quantity": quantity,
            "price": price,
            "amount": amount,
            "timestamp": datetime.now().isoformat(),
            "balance_after": account.balance,
            **stamp,
        }
        account.transactions.append(transaction)
        account.updated_at = datetime.now().isoformat()
        
        return {
            "success": True,
            "transaction": transaction,
            "asset": symbol,
            "quantity": quantity,
            "price": price,
            "cash_balance": account.balance,
            **stamp,
        }
    
    @writes_book
    def sell_asset(self, account_id: str, symbol: str, quantity: float, *,
                   quote: Optional[Dict] = None) -> Dict:
        """Sell asset from portfolio.

        ``quote`` is the dated live quote a customer's own sale is priced from.
        A quote that is not one refuses the sale.
        """
        account = self.accounts.get(account_id)
        if not account:
            return {"success": False, "error": "Account not found"}
        
        asset = next((a for a in account.assets if a.symbol == symbol), None)
        if not asset:
            return {"success": False, "error": f"Asset {symbol} not in portfolio"}
        
        if quantity > asset.quantity:
            return {"success": False, "error": "Insufficient quantity"}
        
        stamp: Dict = {}
        if quote is not None:
            price = self._quoted_price(symbol, quote)
            if price is None:
                return no_live_price(quote, symbol)
            stamp = quote_stamp(quote)
        else:
            market = self.MARKET_DATA.get(symbol, {})
            price = market.get("price", asset.current_price)
        proceeds = quantity * price
        
        # Calculate realized gain
        cost_basis = quantity * asset.avg_cost
        realized_gain = proceeds - cost_basis
        
        asset.quantity -= quantity
        if asset.quantity < 0.0001:
            account.assets.remove(asset)
        
        account.balance += proceeds
        transaction = {
            "id": f"SELL-{datetime.now().strftime('%Y%m%d%H%M%S')}-{random.randint(1000,9999)}",
            "type": "sell",
            "symbol": symbol,
            "quantity": quantity,
            "price": price,
            "proceeds": proceeds,
            "realized_gain": realized_gain,
            "timestamp": datetime.now().isoformat(),
            "balance_after": account.balance,
            **stamp,
        }
        account.transactions.append(transaction)
        account.updated_at = datetime.now().isoformat()
        
        return {
            "success": True,
            "transaction": transaction,
            "proceeds": proceeds,
            "realized_gain": realized_gain,
            "price": price,
            "cash_balance": account.balance,
            **stamp,
        }
    
    def get_portfolio_summary(self, account_id: str) -> Dict:
        """Get comprehensive portfolio summary with analytics"""
        account = self.accounts.get(account_id)
        if not account:
            return {"error": "Account not found"}
        
        # Update current prices
        for asset in account.assets:
            if asset.symbol in self.MARKET_DATA:
                asset.current_price = self.MARKET_DATA[asset.symbol]["price"]
        
        # Calculate totals
        total_invested = sum(a.cost_basis for a in account.assets)
        total_market_value = sum(a.market_value for a in account.assets)
        total_unrealized_gain = total_market_value - total_invested
        total_return_pct = (total_unrealized_gain / total_invested * 100) if total_invested > 0 else 0
        
        # Calculate allocation by asset class
        allocation = {}
        for asset_class in AssetClass:
            class_assets = [a for a in account.assets if a.asset_class == asset_class]
            class_value = sum(a.market_value for a in class_assets)
            allocation[asset_class.value] = {
                "value": class_value,
                "percentage": (class_value / total_market_value * 100) if total_market_value > 0 else 0,
                "target_percentage": getattr(account.target_allocation, f"{asset_class.value}_pct", 0),
                "assets": [{"symbol": a.symbol, "name": a.name, "value": a.market_value, "return_pct": a.return_pct} for a in class_assets]
            }
        
        # Calculate portfolio metrics
        portfolio_risk = self._calculate_portfolio_risk(account)
        sharpe_ratio = self._calculate_sharpe_ratio(account)
        
        return {
            "account_id": account_id,
            "customer_id": account.customer_id,
            "policy_id": account.policy_id,
            "risk_profile": account.risk_profile.value,
            "cash_balance": account.balance,
            "total_invested": total_invested,
            "total_market_value": total_market_value,
            "total_account_value": account.balance + total_market_value,
            "unrealized_gain": total_unrealized_gain,
            "return_pct": total_return_pct,
            "monthly_contribution": account.monthly_contribution,
            "savings_rate_pct": account.savings_rate_pct,
            "allocation": allocation,
            "risk_metrics": {
                "portfolio_volatility": portfolio_risk,
                "sharpe_ratio": sharpe_ratio,
                "var_95": total_market_value * portfolio_risk * 1.65,  # 95% VaR
                "max_drawdown_estimate": portfolio_risk * 2.5
            },
            "assets": [
                {
                    "symbol": a.symbol,
                    "name": a.name,
                    "asset_class": a.asset_class.value,
                    "quantity": a.quantity,
                    "avg_cost": a.avg_cost,
                    "current_price": a.current_price,
                    "market_value": a.market_value,
                    "cost_basis": a.cost_basis,
                    "unrealized_gain": a.unrealized_gain,
                    "return_pct": a.return_pct
                }
                for a in account.assets
            ],
            "updated_at": account.updated_at
        }
    
    def _calculate_portfolio_risk(self, account: SavingsAccount) -> float:
        """Calculate portfolio volatility using asset class risks"""
        if not account.assets:
            return 0.0
        
        total_value = sum(a.market_value for a in account.assets)
        if total_value == 0:
            return 0.0
        
        weighted_risk = 0.0
        for asset in account.assets:
            weight = asset.market_value / total_value
            risk = self.RISK_PROFILES.get(asset.asset_class, 0.15)
            weighted_risk += weight * risk
        
        return weighted_risk
    
    def _calculate_sharpe_ratio(self, account: SavingsAccount, risk_free_rate: float = 0.04) -> float:
        """Calculate Sharpe ratio"""
        if not account.assets:
            return 0.0
        
        total_value = sum(a.market_value for a in account.assets)
        if total_value == 0:
            return 0.0
        
        # Expected return
        expected_return = 0.0
        for asset in account.assets:
            weight = asset.market_value / total_value
            exp_ret = self.EXPECTED_RETURNS.get(asset.asset_class, 0.05)
            expected_return += weight * exp_ret
        
        risk = self._calculate_portfolio_risk(account)
        if risk == 0:
            return 0.0
        
        return (expected_return - risk_free_rate) / risk
    
    def generate_projections(self, account_id: str, years: int = 25) -> Dict:
        """Generate long-term savings projections using Monte Carlo simulation"""
        account = self.accounts.get(account_id)
        if not account:
            return {"error": "Account not found"}
        
        current_value = account.balance + sum(a.market_value for a in account.assets)
        monthly_contribution = account.monthly_contribution
        risk = self._calculate_portfolio_risk(account) or 0.10
        
        # Expected return based on allocation
        expected_return = 0.0
        total_value = sum(a.market_value for a in account.assets)
        if total_value > 0:
            for asset in account.assets:
                weight = asset.market_value / total_value
                exp_ret = self.EXPECTED_RETURNS.get(asset.asset_class, 0.06)
                expected_return += weight * exp_ret
        else:
            expected_return = 0.06  # Default moderate return
        
        # Monte Carlo simulation (1000 runs)
        num_simulations = 1000
        projections = {
            "years": [],
            "percentiles": {"10th": [], "25th": [], "50th": [], "75th": [], "90th": []},
            "expected": []
        }
        
        for year in range(1, years + 1):
            year_values = []
            for _ in range(num_simulations):
                value = current_value
                for month in range(year * 12):
                    # Random monthly return
                    monthly_return = random.gauss(expected_return / 12, risk / math.sqrt(12))
                    value = value * (1 + monthly_return) + monthly_contribution
                year_values.append(value)
            
            year_values.sort()
            projections["years"].append(year)
            projections["percentiles"]["10th"].append(year_values[int(0.10 * num_simulations)])
            projections["percentiles"]["25th"].append(year_values[int(0.25 * num_simulations)])
            projections["percentiles"]["50th"].append(year_values[int(0.50 * num_simulations)])
            projections["percentiles"]["75th"].append(year_values[int(0.75 * num_simulations)])
            projections["percentiles"]["90th"].append(year_values[int(0.90 * num_simulations)])
            projections["expected"].append(current_value * ((1 + expected_return) ** year) + 
                                          monthly_contribution * 12 * (((1 + expected_return) ** year - 1) / expected_return))
        
        return {
            "account_id": account_id,
            "current_value": current_value,
            "monthly_contribution": monthly_contribution,
            "expected_annual_return": expected_return,
            "portfolio_volatility": risk,
            "projections": projections,
            "lump_sum_at_retirement": projections["percentiles"]["50th"][-1],
            "monthly_income_at_retirement": projections["percentiles"]["50th"][-1] * 0.04 / 12  # 4% safe withdrawal rate
        }
    
    def generate_ai_recommendations(self, account_id: str) -> List[Dict]:
        """Generate AI-powered investment recommendations"""
        account = self.accounts.get(account_id)
        if not account:
            return []
        
        recommendations = []
        portfolio = self.get_portfolio_summary(account_id)
        allocation = portfolio.get("allocation", {})
        target_alloc = account.target_allocation
        
        # Check for rebalancing needs
        for asset_class, data in allocation.items():
            current_pct = data.get("percentage", 0)
            target_pct = data.get("target_percentage", 0)
            diff = current_pct - target_pct
            
            if abs(diff) > 5:  # 5% threshold
                action = "sell" if diff > 0 else "buy"
                rec = InvestmentRecommendation(
                    recommendation_id=f"REC-{hashlib.sha256(f'{account_id}-{asset_class}-{datetime.now().isoformat()}'.encode()).hexdigest()[:8]}",
                    action=action,
                    symbol=asset_class.upper(),
                    asset_class=AssetClass(asset_class) if asset_class in [e.value for e in AssetClass] else AssetClass.EQUITY,
                    reason=f"{asset_class.title()} allocation is {abs(diff):.1f}% {'above' if diff > 0 else 'below'} target. Consider {'reducing' if diff > 0 else 'increasing'} exposure.",
                    confidence_score=min(0.95, 0.6 + abs(diff) / 20),
                    expected_return_pct=self.EXPECTED_RETURNS.get(AssetClass(asset_class), 0.06) * 100 if asset_class in [e.value for e in AssetClass] else 6.0,
                    risk_score=self.RISK_PROFILES.get(AssetClass(asset_class), 0.15) if asset_class in [e.value for e in AssetClass] else 0.15,
                    time_horizon="short-term"
                )
                recommendations.append(asdict(rec))
        
        # Specific asset recommendations based on market conditions
        market_recommendations = [
            {
                "action": "buy",
                "symbol": "BTC",
                "reason": "Bitcoin showing strong momentum with institutional adoption. Consider small allocation for crypto exposure.",
                "confidence_score": 0.72,
                "expected_return_pct": 15.0,
                "risk_score": 0.60
            },
            {
                "action": "hold",
                "symbol": "SPY",
                "reason": "S&P 500 remains strong. Maintain core equity position for long-term growth.",
                "confidence_score": 0.85,
                "expected_return_pct": 8.0,
                "risk_score": 0.18
            },
            {
                "action": "buy",
                "symbol": "BND",
                "reason": "Fixed income allocation below target. Bond yields attractive for income generation.",
                "confidence_score": 0.78,
                "expected_return_pct": 4.5,
                "risk_score": 0.05
            }
        ]
        
        for rec in market_recommendations:
            symbol = rec["symbol"]
            rec["recommendation_id"] = f"REC-{hashlib.sha256(f'{account_id}-{symbol}'.encode()).hexdigest()[:8]}"
            rec["asset_class"] = self.MARKET_DATA.get(symbol, {}).get("class", AssetClass.EQUITY).value
            rec["time_horizon"] = "medium-term"
            rec["created_at"] = datetime.now().isoformat()
            recommendations.append(rec)
        
        return recommendations
    
    def get_market_data(self, symbols: List[str] = None) -> Dict:
        """Get current market data"""
        if symbols:
            return {s: self.MARKET_DATA.get(s) for s in symbols if s in self.MARKET_DATA}
        return self.MARKET_DATA
    
    def get_available_assets(self) -> List[Dict]:
        """Get list of all available assets for investment"""
        return [
            {
                "symbol": symbol,
                "name": data["name"],
                "asset_class": data["class"].value,
                "price": data["price"],
                "change_24h": data["change_24h"]
            }
            for symbol, data in self.MARKET_DATA.items()
        ]


# Singleton instance
_portfolio_service: Optional[InvestmentPortfolioService] = None

def get_portfolio_service() -> InvestmentPortfolioService:
    """Get singleton instance of portfolio service"""
    global _portfolio_service
    if _portfolio_service is None:
        _portfolio_service = InvestmentPortfolioService()
    return _portfolio_service
