"""
PHINS Savings Pipeline Service
================================
AI/BI-Integrated Savings Pipeline for Insurance Platform

This service creates a unified pipeline that:
1. Receives funds from premium payments
2. Uses AI to determine optimal allocation
3. Distributes to Wallet, Investments, and Algo Trading
4. Provides BI analytics and recommendations
5. Tracks all flows on ledgers

Pipeline Flow:
    Premium Payment
         │
         ▼
    ┌─────────────────┐
    │  Cash Balance   │ ◄── Additional deposits
    │   (Staging)     │
    └────────┬────────┘
             │
             ▼
    ┌─────────────────────────────────────┐
    │        AI Allocation Engine         │
    │  (Risk Profile, Market, Goals)      │
    └────────┬──────────┬────────┬────────┘
             │          │        │
             ▼          ▼        ▼
    ┌─────────┐  ┌──────────┐  ┌─────────┐
    │ Health  │  │Investment│  │  Algo   │
    │ Wallet  │  │Portfolio │  │ Trading │
    │(10-20%) │  │(50-70%)  │  │(10-30%) │
    └─────────┘  └──────────┘  └─────────┘
"""

import math
import random
import hashlib
from datetime import datetime, timedelta
from decimal import Decimal
import threading
from typing import Callable, Dict, List, Any, Optional, Tuple
from dataclasses import dataclass, field, asdict
from enum import Enum
import json

from services.agent_helpers import is_finite_number


class AllocationStrategy(str, Enum):
    """AI allocation strategies"""
    CONSERVATIVE = "conservative"      # More bonds, less crypto/algo
    BALANCED = "balanced"              # Equal distribution
    GROWTH = "growth"                  # More equity/crypto
    AGGRESSIVE = "aggressive"          # Max algo trading
    AI_OPTIMIZED = "ai_optimized"      # AI-determined optimal
    CUSTOM = "custom"                  # User-defined


class RiskLevel(str, Enum):
    """Customer risk levels"""
    LOW = "low"
    MODERATE = "moderate"
    HIGH = "high"
    VERY_HIGH = "very_high"


@dataclass
class AllocationConfig:
    """Configuration for fund allocation.

    Defaults are the canonical savings distribution (30/65/5, then 60/30/10).
    The moderate AI mix (15/60/25) is a recommendation only and is not applied
    to a fresh deposit.
    """
    wallet_pct: float = 30.0          # Health wallet
    investment_pct: float = 65.0      # Investment portfolio
    algo_trading_pct: float = 5.0     # Algo trading
    
    # Investment breakdown
    index_pct: float = 60.0           # Index funds (of investment)
    bonds_pct: float = 30.0           # Bonds (of investment)
    crypto_pct: float = 10.0          # Crypto (of investment)

    # Algo trading strategy preferences
    algo_momentum_pct: float = 40.0
    algo_mean_reversion_pct: float = 30.0
    algo_dca_pct: float = 30.0


def _safe_amount(value: Any) -> float:
    try:
        amount = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    if amount != amount or amount == float('inf') or amount == float('-inf'):
        return 0.0
    return amount


def _balance_includes_holdings(account: Dict[str, Any], cash: float, invested: float) -> bool:
    """True when the sub-balances are already counted inside ``balance``."""
    if invested <= 0 or invested > cash + 0.01:
        return False
    deposit_breakdown = 0.0
    deposits = account.get('deposits') or []
    if isinstance(deposits, list):
        for row in deposits:
            if not isinstance(row, dict):
                continue
            deposit_breakdown += (
                _safe_amount(row.get('index_amount'))
                + _safe_amount(row.get('bonds_amount'))
                + _safe_amount(row.get('crypto_amount'))
            )
    if deposit_breakdown > 0 and abs(deposit_breakdown - invested) <= 0.01:
        return True
    if abs(invested - cash) > 0.01:
        return False
    allocated = 0.0
    allocations = account.get('allocations') or []
    if isinstance(allocations, list):
        for row in allocations:
            if not isinstance(row, dict):
                continue
            if row.get('total_amount') is not None:
                allocated += _safe_amount(row.get('total_amount'))
            elif row.get('index') is not None or row.get('index_amount') is not None:
                allocated += _safe_amount(row.get('amount'))
    if allocated > 0 and allocated + 0.01 >= invested:
        return False
    return True


def investment_books(account: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Read an investment row without writing it.

    A flagged row stores unallocated cash in ``balance`` and the holdings
    beside it. The position is those two added. An older row stores the
    position in ``balance`` and the sub-balances are the breakdown already
    inside that total, so they are not added again.
    """
    account = account if isinstance(account, dict) else {}
    cash_field = _safe_amount(account.get('balance'))
    index = _safe_amount(account.get('index_balance'))
    bonds = _safe_amount(account.get('bonds_balance'))
    crypto = _safe_amount(account.get('crypto_balance'))
    invested = index + bonds + crypto
    flagged = bool(account.get('balance_is_unallocated_cash'))
    if flagged:
        cash = cash_field
        position = cash + invested
    else:
        position = cash_field
        cash = max(0.0, cash_field - invested)
    return {
        'cash': round(cash, 2),
        'invested': round(invested, 2),
        'position': round(position, 2),
        'index': round(index, 2),
        'bonds': round(bonds, 2),
        'crypto': round(crypto, 2),
        'unallocated_cash': flagged,
    }


def apply_investment_withdrawal(account: Dict[str, Any], amount: float) -> Dict[str, Any]:
    """Move cash, then holdings, out of an investment row.

    The amount cannot exceed the position, and neither cash nor a
    sub-balance is taken below zero. A flagged row's ``balance`` stays
    unallocated cash. An older row's ``balance`` stays the position.
    """
    if not isinstance(account, dict):
        return {'applied': 0.0, 'cash_taken': 0.0, 'invested_taken': 0.0}
    books = investment_books(account)
    requested = _safe_amount(amount)
    applied = min(requested, books['position'])
    if applied <= 0:
        return {'applied': 0.0, 'cash_taken': 0.0, 'invested_taken': 0.0}
    cash_take = min(books['cash'], applied)
    remaining = round(applied - cash_take, 2)
    index = books['index']
    bonds = books['bonds']
    crypto = books['crypto']
    invested = books['invested']
    if remaining > 0 and invested > 0:
        ratio = remaining / invested
        index_take = round(index * ratio, 2)
        bonds_take = round(bonds * ratio, 2)
        crypto_take = round(remaining - index_take - bonds_take, 2)
        if crypto_take < -0.001:
            crypto_take = 0.0
            bonds_take = round(remaining - index_take, 2)
        account['index_balance'] = round(max(0.0, index - index_take), 2)
        account['bonds_balance'] = round(max(0.0, bonds - bonds_take), 2)
        account['crypto_balance'] = round(max(0.0, crypto - max(0.0, crypto_take)), 2)
    if account.get('balance_is_unallocated_cash'):
        account['balance'] = round(max(0.0, books['cash'] - cash_take), 2)
    else:
        account['balance'] = round(max(0.0, books['position'] - applied), 2)
    return {
        'applied': round(applied, 2),
        'cash_taken': round(cash_take, 2),
        'invested_taken': round(remaining, 2),
    }


def settle_investment_to_algo(
    account: Dict[str, Any],
    credited: float,
    algo_bucket: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Keep an algo credit equal to the cash and holdings that actually moved.

    ``credited`` is the amount already added to the algo available balance.
    The investment row gives up at most its position. Any excess already
    sitting in ``algo_bucket['available']`` is removed, and
    ``algo_trading_profits`` grows only by the amount that left the row.
    """
    if not isinstance(account, dict):
        return {'applied': 0.0, 'shortfall': round(_safe_amount(credited), 2)}
    moved = apply_investment_withdrawal(account, credited)
    applied = round(_safe_amount(moved.get('applied')), 2)
    shortfall = round(_safe_amount(credited) - applied, 2)
    if shortfall > 0 and isinstance(algo_bucket, dict):
        algo_bucket['available'] = round(
            max(0.0, _safe_amount(algo_bucket.get('available')) - shortfall),
            2,
        )
    account['algo_trading_profits'] = round(
        _safe_amount(account.get('algo_trading_profits')) + applied,
        2,
    )
    return {'applied': applied, 'shortfall': max(0.0, shortfall)}


_INVESTMENT_TRANSFER_FIELDS = (
    'balance',
    'index_balance',
    'bonds_balance',
    'crypto_balance',
    'algo_trading_profits',
)
_investment_transfer_locks: Dict[int, threading.RLock] = {}
_investment_transfer_guard = threading.Lock()


def account_book_lock(account: Dict[str, Any]) -> threading.RLock:
    """Lock for one live balance row.

    Investment transfers and health-wallet debits that touch the same row
    object take this lock, so one path cannot restore a snapshot over a
    withdrawal the other path already credited. Re-entrant so a caller that
    already holds the row can record the ledger.
    """
    key = id(account)
    with _investment_transfer_guard:
        lock = _investment_transfer_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _investment_transfer_locks[key] = lock
        return lock


def _investment_row_lock(account: Dict[str, Any]) -> threading.RLock:
    return account_book_lock(account)


_named_row_locks: Dict[str, threading.RLock] = {}
_named_row_guard = threading.Lock()


def named_row_lock(name: str) -> threading.RLock:
    """Lock for one bill or one savings account, keyed by name.

    Callers that take several of these locks acquire them in sorted name
    order. The lock is re-entrant.
    """
    key = str(name or "")
    with _named_row_guard:
        lock = _named_row_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _named_row_locks[key] = lock
        return lock


def debit_account_balance(account: Dict[str, Any], amount: float) -> Optional[float]:
    """Subtract ``amount`` from a row under its lock.

    Returns the new balance. Returns None when the row is missing or the
    live balance cannot cover the debit, and leaves that row unchanged.
    The balance is not taken below zero. An amount that is not a finite
    number is not a debit, and a balance that is not one covers nothing.
    """
    if not isinstance(account, dict):
        return None
    needed = float(amount or 0)
    if not math.isfinite(needed):
        return None
    needed = round(needed, 2)
    if needed <= 0:
        return None
    with account_book_lock(account):
        live = float(account.get('balance', 0) or 0)
        if not math.isfinite(live):
            return None
        live = round(live, 2)
        if live + 1e-9 < needed:
            return None
        account['balance'] = round(live - needed, 2)
        return account['balance']


def credit_account_balance(account: Dict[str, Any], amount: float) -> Optional[float]:
    """Add ``amount`` back to a row under its lock.

    Used when a debit already landed and a later step in the same request
    did not. The add is applied to the live balance. An amount that is not a
    finite number is not a credit: the row is left as it is.
    """
    if not isinstance(account, dict):
        return None
    credit = float(amount or 0)
    if not math.isfinite(credit):
        return None
    credit = round(credit, 2)
    if credit <= 0:
        return None
    with account_book_lock(account):
        account['balance'] = round(float(account.get('balance', 0) or 0) + credit, 2)
        return account['balance']


def split_invested_amount(
    amount: Any, index_pct: Any, bonds_pct: Any, crypto_pct: Any,
) -> Tuple[float, float, float]:
    """Divide an amount across index, bonds, and crypto to the cent.

    The three parts add up to the amount and none is negative. A mix that
    is not three percents between 0 and 100 summing to 100 is replaced by
    the canonical 60/30/10.
    """
    mix = bounded_distribution(index_pct, bonds_pct, crypto_pct)
    if mix is None:
        canonical = AllocationConfig()
        mix = (canonical.index_pct, canonical.bonds_pct, canonical.crypto_pct)
    cents = int(round(_safe_amount(amount) * 100))
    if cents <= 0:
        return (0.0, 0.0, 0.0)
    weights = [Decimal(repr(part)) for part in mix]
    total = sum(weights)
    shares = [cents * weight / total for weight in weights]
    parts = [int(share) for share in shares]
    # A cent the floors left over goes to the part that was cut the most.
    by_cut = sorted(range(3), key=lambda at: (parts[at] - shares[at], at))
    for at in by_cut[:max(0, cents - sum(parts))]:
        parts[at] += 1
    return (parts[0] / 100.0, parts[1] / 100.0, parts[2] / 100.0)


def _add_whole_cents(stored: Any, cents_amount: float) -> float:
    """Add an amount in whole cents to a stored figure.

    A premium's savings slice is written unrounded, so a holding can carry
    a fraction of a cent. Rounding the sum would move that fraction and the
    position would change by a cent more or less than the amount. The sum is
    tidied to cents only when it already is one.
    """
    total = float(stored or 0) + cents_amount
    nearest = round(total, 2)
    return nearest if abs(nearest - total) < 1e-9 else total


def credit_invested_deposit(
    account: Dict[str, Any],
    amount: Any,
    index_pct: Any,
    bonds_pct: Any,
    crypto_pct: Any,
) -> Optional[Dict[str, float]]:
    """Land a deposit that is invested by the customer's mix.

    The position grows by the amount and the unallocated cash stays as it
    was, on either row shape. A flagged row takes the amount on its
    holdings only, because a reader adds those to ``balance``. An older row
    stores the position in ``balance``, so it takes the amount there and the
    parts as the breakdown inside it.

    Returns None, with the row unchanged, when the row or the amount cannot
    be used. A stored figure that cannot be read raises before any line is
    written.
    """
    if not isinstance(account, dict):
        return None
    credit = round(_safe_amount(amount), 2)
    if credit <= 0:
        return None
    index, bonds, crypto = split_invested_amount(credit, index_pct, bonds_pct, crypto_pct)
    with account_book_lock(account):
        written = {
            'index_balance': _add_whole_cents(account.get('index_balance'), index),
            'bonds_balance': _add_whole_cents(account.get('bonds_balance'), bonds),
            'crypto_balance': _add_whole_cents(account.get('crypto_balance'), crypto),
        }
        if not account.get('balance_is_unallocated_cash'):
            written['balance'] = round(float(account.get('balance') or 0) + credit, 2)
        account.update(written)
        books = investment_books(account)
    return {
        'amount': credit,
        'index': index,
        'bonds': bonds,
        'crypto': crypto,
        'position': books['position'],
        'cash': books['cash'],
    }


_algo_credit_locks: Dict[str, threading.RLock] = {}
_algo_credit_guard = threading.Lock()


def algo_credit_lock(customer_id: str) -> threading.RLock:
    """Lock for one customer's algo available balance.

    The source-row lock does not cover this bucket. A transfer from the
    wallet and a transfer from investments can both seal while the other
    has already read ``available``. Both must add to the live figure.
    """
    key = str(customer_id)
    with _algo_credit_guard:
        lock = _algo_credit_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _algo_credit_locks[key] = lock
        return lock


def _snapshot_investment_transfer(account: Dict[str, Any]) -> Dict[str, Any]:
    return {
        field: account[field]
        for field in _INVESTMENT_TRANSFER_FIELDS
        if field in account
    }


def _restore_investment_transfer(account: Dict[str, Any], prior: Dict[str, Any]) -> None:
    for field in _INVESTMENT_TRANSFER_FIELDS:
        if field in prior:
            account[field] = prior[field]
        else:
            account.pop(field, None)


def credit_settled_investment(
    account: Dict[str, Any],
    amount: float,
    credit: Callable[[float, float], Dict[str, Any]],
) -> Dict[str, Any]:
    """Withdraw from one investment row, then credit algo for that amount.

    The row lock covers the pre-image, the withdrawal, ``credit``, and any
    restore. A second caller waits, so it cannot write an older snapshot
    over a withdrawal that already stuck. ``credit(applied, remaining)``
    runs after the withdrawal. If it raises, or returns a result that did
    not succeed, this withdrawal is put back. A request that moves nothing
    puts back only the state it observed while holding the lock.
    """
    if not isinstance(account, dict):
        return {
            'success': False,
            'applied': 0.0,
            'available_balance': 0.0,
            'error': 'insufficient',
        }
    with _investment_row_lock(account):
        position = investment_books(account)['position']
        requested = float(amount)
        if requested > position + 1e-9:
            return {
                'success': False,
                'applied': 0.0,
                'available_balance': position,
                'error': 'insufficient',
            }
        prior = _snapshot_investment_transfer(account)
        settled = settle_investment_to_algo(account, requested)
        applied = round(_safe_amount(settled.get('applied')), 2)
        if applied <= 0:
            _restore_investment_transfer(account, prior)
            return {
                'success': False,
                'applied': 0.0,
                'available_balance': investment_books(account)['position'],
                'error': 'insufficient',
            }
        remaining = investment_books(account)['position']
        try:
            result = credit(applied, remaining)
        except Exception:
            _restore_investment_transfer(account, prior)
            raise
        if not isinstance(result, dict) or not result.get('success'):
            _restore_investment_transfer(account, prior)
            available = investment_books(account)['position']
            if isinstance(result, dict):
                result = dict(result)
                result['success'] = False
                result.setdefault('available_balance', available)
                return result
            return {
                'success': False,
                'applied': 0.0,
                'available_balance': available,
                'error': 'insufficient',
            }
        return result


def mark_unallocated_cash(account: Dict[str, Any]) -> None:
    """Make a later sub-balance credit show up on an older investment row.

    Readers add the index, bond, and crypto balances only when
    ``balance_is_unallocated_cash`` is set. Peel a stored total once, so
    ``balance`` becomes the unallocated cash and the reported position does
    not change. A stored total repeats itself as the sub-balances, or repeats
    the index, bond, and crypto amounts already on its deposits. Leftover
    cash that already sits beside holdings is not part of that total, so it
    is not subtracted. Holdings larger than ``balance`` are that same
    side-by-side shape and are left there.
    """
    if not isinstance(account, dict) or account.get('balance_is_unallocated_cash'):
        return
    cash = float(account.get('balance', 0) or 0)
    invested = (
        float(account.get('index_balance', 0) or 0)
        + float(account.get('bonds_balance', 0) or 0)
        + float(account.get('crypto_balance', 0) or 0)
    )
    if _balance_includes_holdings(account, cash, invested):
        account['balance'] = round(max(0.0, cash - invested), 2)
    account['balance_is_unallocated_cash'] = True


def bounded_distribution(wallet_pct: Any, investment_pct: Any, algo_pct: Any):
    """Return a split only when it cannot mint more than the cash collected.

    Each percent must be finite and between 0 and 100, and the three must
    sum to 100. A caller value such as 10000 is refused.
    """
    try:
        parts = (float(wallet_pct), float(investment_pct), float(algo_pct))
    except (TypeError, ValueError):
        return None
    if any(part != part or part == float('inf') or part == float('-inf') for part in parts):
        return None
    if any(part < 0.0 or part > 100.0 for part in parts):
        return None
    if abs((parts[0] + parts[1] + parts[2]) - 100.0) > 0.05:
        return None
    return parts


@dataclass
class SavingsPipelineAccount:
    """Customer's savings pipeline account"""
    customer_id: str
    account_id: str
    
    # Cash balance (staging area)
    cash_balance: float = 0.0
    
    # Allocated balances
    wallet_balance: float = 0.0
    investment_balance: float = 0.0
    algo_trading_balance: float = 0.0
    
    # Performance tracking
    total_deposits: float = 0.0
    total_allocated: float = 0.0
    total_returns: float = 0.0
    
    # Settings
    allocation_strategy: AllocationStrategy = AllocationStrategy.AI_OPTIMIZED
    risk_level: RiskLevel = RiskLevel.MODERATE
    auto_allocate: bool = True
    allocation_config: AllocationConfig = field(default_factory=AllocationConfig)
    
    # Timestamps
    created_at: str = ""
    last_deposit_at: str = ""
    last_allocation_at: str = ""
    
    def __post_init__(self):
        if not self.created_at:
            self.created_at = datetime.now().isoformat()


@dataclass
class PipelineTransaction:
    """Transaction in the savings pipeline"""
    tx_id: str
    customer_id: str
    tx_type: str  # deposit, allocate, transfer, withdrawal
    amount: float
    source: str
    destination: str
    description: str
    ai_recommended: bool = False
    allocation_breakdown: Dict[str, float] = field(default_factory=dict)
    timestamp: str = ""
    nft_token_id: Optional[str] = None
    
    def __post_init__(self):
        if not self.timestamp:
            self.timestamp = datetime.now().isoformat()


class SavingsPipelineService:
    """
    AI/BI-Integrated Savings Pipeline Service
    
    Features:
    - Unified cash balance management
    - AI-powered allocation recommendations
    - Automatic fund distribution
    - BI analytics and projections
    - Real-time pipeline tracking
    - DATA INTEGRITY VALIDATION after every operation
    
    NOTE: This service integrates with global data stores:
    - HEALTH_WALLETS
    - INVESTMENT_ACCOUNTS
    - TRANSACTION_LEDGER
    - NFT_LEDGER
    All deposits and allocations are persisted to these stores.
    
    INTEGRITY GUARANTEE:
    After any operation: total_deposits == cash_balance + wallet_balance + investment_balance + algo_balance + withdrawn
    """
    
    def __init__(self, 
                 unified_balance_service=None,
                 portfolio_service=None,
                 algo_trading_service=None,
                 record_transaction_func=None,
                 generate_nft_token_func=None,
                 health_wallets=None,
                 investment_accounts=None,
                 transaction_ledger=None,
                 nft_ledger=None,
                 integrity_service=None):
        
        self.unified_balance = unified_balance_service
        self.portfolio_service = portfolio_service
        self.algo_trading = algo_trading_service
        self.record_transaction = record_transaction_func
        self.generate_nft_token = generate_nft_token_func
        
        # Direct references to global data stores for proper persistence
        # NOTE: Use 'if X is None' instead of 'X or {}' to preserve empty dict references
        self.health_wallets = health_wallets if health_wallets is not None else {}
        self.investment_accounts = investment_accounts if investment_accounts is not None else {}
        self.transaction_ledger = transaction_ledger if transaction_ledger is not None else {}
        self.nft_ledger = nft_ledger if nft_ledger is not None else {}
        
        # Data integrity service for validation
        self.integrity_service = integrity_service
        
        # Pipeline accounts
        self.accounts: Dict[str, SavingsPipelineAccount] = {}
        
        # Pipeline transactions
        self.transactions: List[PipelineTransaction] = []
        
        # AI model parameters (simplified)
        self.market_sentiment = 0.6  # 0-1, higher = bullish
        self.volatility_index = 0.3  # 0-1, higher = more volatile
        
    def create_pipeline_account(self, customer_id: str, 
                                 risk_level: RiskLevel = RiskLevel.MODERATE,
                                 strategy: AllocationStrategy = AllocationStrategy.AI_OPTIMIZED) -> SavingsPipelineAccount:
        """Create a new savings pipeline account for a customer."""
        account_id = f"PIPE-{customer_id}-{datetime.now().strftime('%Y%m%d%H%M%S')}"
        
        # Fresh accounts take the canonical 30/65/5 split. An explicit CUSTOM
        # allocation is the only one a later deposit will keep.
        config = AllocationConfig()
        
        account = SavingsPipelineAccount(
            customer_id=customer_id,
            account_id=account_id,
            allocation_strategy=strategy,
            risk_level=risk_level,
            allocation_config=config
        )
        
        self.accounts[customer_id] = account
        return account
    
    def get_or_create_account(self, customer_id: str) -> SavingsPipelineAccount:
        """Get existing account or create new one."""
        if customer_id not in self.accounts:
            return self.create_pipeline_account(customer_id)
        return self.accounts[customer_id]
    
    def deposit_to_pipeline(self, customer_id: str, amount: float, 
                            source: str = "premium_payment",
                            auto_allocate: bool = True) -> Dict[str, Any]:
        """
        Deposit funds into the savings pipeline with integrity validation.
        
        Args:
            customer_id: Customer ID
            amount: Amount to deposit
            source: Source of funds (premium_payment, direct_deposit, transfer, credit_card)
            auto_allocate: Whether to automatically allocate based on AI
            
        Returns:
            Deposit result with allocation details and integrity status
            
        INTEGRITY GUARANTEE:
        - Total deposits will increase by exactly 'amount'
        - Cash balance will increase by exactly 'amount' (before allocation)
        - If auto_allocate: cash_balance + allocated_amounts == amount
        """
        # Validate deposit
        if not is_finite_number(amount):
            return {'success': False, 'error': 'Deposit amount must be a number'}
        if amount <= 0:
            return {'success': False, 'error': 'Deposit amount must be positive'}
        if amount > 1000000:
            return {'success': False, 'error': 'Maximum single deposit is $1,000,000'}
        
        account = self.get_or_create_account(customer_id)
        
        # Capture pre-deposit state for integrity check
        pre_cash = account.cash_balance
        pre_deposits = account.total_deposits
        pre_total = account.wallet_balance + account.investment_balance + account.algo_trading_balance + account.cash_balance
        
        # Add to cash balance
        account.cash_balance += amount
        account.total_deposits += amount
        account.last_deposit_at = datetime.now().isoformat()
        
        # Also sync to INVESTMENT_ACCOUNTS for unified balance tracking
        if customer_id not in self.investment_accounts:
            self.investment_accounts[customer_id] = {
                'customer_id': customer_id,
                'balance': 0,
                'index_balance': 0,
                'bonds_balance': 0,
                'crypto_balance': 0,
                'deposits': [],
                'created_at': datetime.now().isoformat(),
                'balance_is_unallocated_cash': True,
            }
        else:
            # Peel a stored-total breakdown before this deposit is added as cash.
            mark_unallocated_cash(self.investment_accounts[customer_id])
        
        # Update investment account balance (cash portion)
        self.investment_accounts[customer_id]['balance'] = \
            float(self.investment_accounts[customer_id].get('balance', 0) or 0) + amount
        
        # Create transaction record
        tx = PipelineTransaction(
            tx_id=f"DEP-{datetime.now().strftime('%Y%m%d%H%M%S')}-{random.randint(1000, 9999)}",
            customer_id=customer_id,
            tx_type="deposit",
            amount=amount,
            source=source,
            destination="cash_balance",
            description=f"Deposit from {source}: ${amount:.2f}"
        )
        self.transactions.append(tx)
        
        # Record deposit in INVESTMENT_ACCOUNTS deposits list
        self.investment_accounts[customer_id].setdefault('deposits', []).append({
            'id': tx.tx_id,
            'type': 'pipeline_deposit',
            'amount': amount,
            'source': source,
            'timestamp': datetime.now().isoformat()
        })
        
        # Record on ledger
        if self.record_transaction:
            ledger_tx = self.record_transaction(
                customer_id=customer_id,
                tx_type="pipeline_deposit",
                amount=amount,
                description=tx.description,
                metadata={
                    'pipeline_tx_id': tx.tx_id,
                    'source': source,
                    'cash_balance_after': account.cash_balance,
                    'total_deposits_after': account.total_deposits,
                    'investment_balance_after': self.investment_accounts[customer_id]['balance']
                }
            )
            tx.nft_token_id = ledger_tx.get('nft_token_id')
        
        # Calculate post-deposit state
        post_total = account.wallet_balance + account.investment_balance + account.algo_trading_balance + account.cash_balance
        
        result = {
            'success': True,
            'transaction': asdict(tx),
            'cash_balance': account.cash_balance,
            'total_deposits': account.total_deposits,
            'account_id': account.account_id,
            'investment_account_synced': True,
            'investment_balance': self.investment_accounts[customer_id]['balance'],
            'integrity': {
                'pre_total': pre_total,
                'post_total': post_total,
                'delta': post_total - pre_total,
                'expected_delta': amount,
                'is_valid': abs((post_total - pre_total) - amount) < 0.01,
                'cash_increase': account.cash_balance - pre_cash,
                'deposits_increase': account.total_deposits - pre_deposits
            }
        }
        
        # Auto-allocate if enabled
        if auto_allocate and account.auto_allocate:
            allocation_result = self.allocate_cash_balance(customer_id)
            result['allocation'] = allocation_result
            
            # Re-validate integrity after allocation
            final_total = account.wallet_balance + account.investment_balance + account.algo_trading_balance + account.cash_balance
            result['integrity']['final_total'] = final_total
            result['integrity']['allocation_valid'] = abs(final_total - post_total) < 0.01
        
        # Run integrity service validation if available
        if self.integrity_service:
            integrity_report = self.integrity_service.validate_customer_integrity(customer_id)
            result['integrity']['service_validation'] = integrity_report.is_valid
            result['integrity']['service_issues'] = integrity_report.issues
        
        return result
    
    def allocate_cash_balance(self, customer_id: str, 
                               amount: Optional[float] = None,
                               use_ai: bool = True) -> Dict[str, Any]:
        """
        Allocate cash balance to wallet, investments, and algo trading.
        
        Args:
            customer_id: Customer ID
            amount: Specific amount to allocate (None = all cash balance)
            use_ai: Whether to use AI for optimal allocation
            
        Returns:
            Allocation result with breakdown
        """
        account = self.get_or_create_account(customer_id)
        
        # Determine amount to allocate
        allocate_amount = amount if amount is not None else account.cash_balance
        if allocate_amount <= 0:
            return {'success': False, 'error': 'No funds to allocate'}
        
        if allocate_amount > account.cash_balance:
            return {'success': False, 'error': 'Insufficient cash balance'}
        
        # Cash moves on the canonical 30/65/5 split unless the customer
        # already has an explicit CUSTOM allocation. The AI mix stays on
        # the recommendation path and does not move this deposit.
        config = AllocationConfig()
        if account.allocation_strategy == AllocationStrategy.CUSTOM:
            custom = bounded_distribution(
                account.allocation_config.wallet_pct,
                account.allocation_config.investment_pct,
                account.allocation_config.algo_trading_pct,
            )
            if custom is not None:
                config = account.allocation_config
        use_ai = False
        
        # Calculate allocations
        wallet_amount = allocate_amount * (config.wallet_pct / 100)
        investment_amount = allocate_amount * (config.investment_pct / 100)
        algo_amount = allocate_amount * (config.algo_trading_pct / 100)
        
        # Investment breakdown. An unbounded sub-split cannot enlarge the slice.
        detail = bounded_distribution(config.index_pct, config.bonds_pct, config.crypto_pct)
        if detail is None:
            index_pct, bonds_pct, crypto_pct = 60.0, 30.0, 10.0
        else:
            index_pct, bonds_pct, crypto_pct = detail
        index_amount = investment_amount * (index_pct / 100)
        bonds_amount = investment_amount * (bonds_pct / 100)
        crypto_amount = investment_amount * (crypto_pct / 100)
        
        # Deduct from cash balance
        account.cash_balance -= allocate_amount
        
        # Add to allocated balances
        account.wallet_balance += wallet_amount
        account.investment_balance += investment_amount
        account.algo_trading_balance += algo_amount
        account.total_allocated += allocate_amount
        account.last_allocation_at = datetime.now().isoformat()
        
        # Create allocation breakdown
        allocation_breakdown = {
            'wallet': wallet_amount,
            'investment': investment_amount,
            'algo_trading': algo_amount,
            'investment_detail': {
                'index_funds': index_amount,
                'bonds': bonds_amount,
                'crypto': crypto_amount
            }
        }
        
        # Create transaction record
        tx = PipelineTransaction(
            tx_id=f"ALLOC-{datetime.now().strftime('%Y%m%d%H%M%S')}-{random.randint(1000, 9999)}",
            customer_id=customer_id,
            tx_type="allocate",
            amount=allocate_amount,
            source="cash_balance",
            destination="multi",
            description=f"Savings allocation: ${allocate_amount:.2f}",
            ai_recommended=account.allocation_strategy == AllocationStrategy.CUSTOM and use_ai,
            allocation_breakdown=allocation_breakdown
        )
        self.transactions.append(tx)
        
        # Transfer to actual accounts - use direct data stores for reliable persistence
        # INTEGRITY: Ensure total remains constant during internal reallocation
        transfers_executed = []
        
        # Get the appropriate data stores (prefer direct, fallback to unified_balance)
        wallets = self.health_wallets if self.health_wallets else (self.unified_balance.health_wallets if self.unified_balance else {})
        investments = self.investment_accounts if self.investment_accounts else (self.unified_balance.investment_accounts if self.unified_balance else {})
        algo_balances = self.unified_balance.algo_trading_balances if self.unified_balance else {}
        
        # CRITICAL: Deduct total allocation from INVESTMENT_ACCOUNTS cash balance
        # Since deposit added to this balance, allocation must deduct from it.
        # Mark the row first so a contained breakdown becomes unallocated cash
        # and a pipeline row that already keeps invested money beside cash is
        # not peeled. The new sub-balance credit then shows up for flag-aware
        # readers.
        if customer_id in investments:
            mark_unallocated_cash(investments[customer_id])
            old_balance = float(investments[customer_id].get('balance', 0) or 0)
            # Deduct full allocation (we'll add back investment portion to sub-balances)
            investments[customer_id]['balance'] = max(0, old_balance - allocate_amount)
            transfers_executed.append({
                'source': 'investment_account_cash',
                'amount_deducted': allocate_amount,
                'old_balance': old_balance,
                'new_balance': investments[customer_id]['balance']
            })
        
        # Transfer to health wallet
        if wallet_amount > 0 and wallets is not None:
            try:
                if customer_id in wallets:
                    wallets[customer_id]['balance'] = float(wallets[customer_id].get('balance', 0) or 0) + wallet_amount
                else:
                    wallets[customer_id] = {
                        'customer_id': customer_id,
                        'balance': wallet_amount,
                        'transactions': [],
                        'monthly_deposit': 0,
                        'created_at': datetime.now().isoformat()
                    }
                wallets[customer_id].setdefault('transactions', []).append({
                    'id': tx.tx_id,
                    'type': 'pipeline_allocation',
                    'amount': wallet_amount,
                    'timestamp': datetime.now().isoformat()
                })
                transfers_executed.append({'destination': 'wallet', 'amount': wallet_amount, 'persisted': True})
            except Exception as e:
                print(f"Wallet transfer error: {e}")
        
        # Transfer to investment account (add to sub-balances only, NOT main balance)
        # The main 'balance' field represents CASH available for investment
        # Sub-balances (index, bonds, crypto) represent INVESTED amounts
        if investment_amount > 0 and investments is not None:
            try:
                if customer_id not in investments:
                    investments[customer_id] = {
                        'balance': 0,  # Cash balance (available for investment)
                        'index_balance': 0,  # Invested in index funds
                        'bonds_balance': 0,  # Invested in bonds
                        'crypto_balance': 0,  # Invested in crypto
                        'deposits': [],
                        'allocations': [],
                        'created_at': datetime.now().isoformat(),
                        'balance_is_unallocated_cash': True,
                    }
                inv_acc = investments[customer_id]
                # NOTE: Don't add to 'balance' - that's cash. Add to sub-balances only.
                inv_acc['index_balance'] = float(inv_acc.get('index_balance', 0) or 0) + index_amount
                inv_acc['bonds_balance'] = float(inv_acc.get('bonds_balance', 0) or 0) + bonds_amount
                inv_acc['crypto_balance'] = float(inv_acc.get('crypto_balance', 0) or 0) + crypto_amount
                inv_acc.setdefault('allocations', []).append({
                    'id': tx.tx_id,
                    'type': 'pipeline_allocation',
                    'total_amount': investment_amount,
                    'index': index_amount,
                    'bonds': bonds_amount,
                    'crypto': crypto_amount,
                    'timestamp': datetime.now().isoformat()
                })
                transfers_executed.append({'destination': 'investment', 'amount': investment_amount, 'persisted': True})
            except Exception as e:
                print(f"Investment transfer error: {e}")
        
        # Transfer to algo trading
        if algo_amount > 0 and algo_balances is not None:
            try:
                if customer_id not in algo_balances:
                    algo_balances[customer_id] = {
                        'available': 0,
                        'in_positions': 0,
                        'total_pnl': 0,
                        'transfers': []
                    }
                algo_balances[customer_id]['available'] = float(algo_balances[customer_id].get('available', 0) or 0) + algo_amount
                algo_balances[customer_id].setdefault('transfers', []).append({
                    'id': tx.tx_id,
                    'type': 'pipeline_allocation',
                    'amount': algo_amount,
                    'timestamp': datetime.now().isoformat()
                })
                transfers_executed.append({'destination': 'algo_trading', 'amount': algo_amount, 'persisted': True})
            except Exception as e:
                print(f"Algo trading transfer error: {e}")
        
        # Record on ledger
        if self.record_transaction:
            ledger_tx = self.record_transaction(
                customer_id=customer_id,
                tx_type="pipeline_allocation",
                amount=allocate_amount,
                description=tx.description,
                metadata={
                    'pipeline_tx_id': tx.tx_id,
                    'ai_optimized': use_ai,
                    'allocation': allocation_breakdown,
                    'transfers': transfers_executed
                }
            )
            tx.nft_token_id = ledger_tx.get('nft_token_id')
        
        # Calculate post-allocation totals for integrity check
        post_total = account.cash_balance + account.wallet_balance + account.investment_balance + account.algo_trading_balance
        
        # Verify integrity: total should remain unchanged (internal reallocation)
        pre_total = allocate_amount + account.cash_balance + account.wallet_balance + account.investment_balance + account.algo_trading_balance - allocate_amount
        
        return {
            'success': True,
            'transaction': asdict(tx),
            'amount_allocated': allocate_amount,
            'allocation_breakdown': allocation_breakdown,
            'transfers_executed': transfers_executed,
            'remaining_cash_balance': account.cash_balance,
            'ai_recommended': use_ai,
            'integrity': {
                'total_after_allocation': post_total,
                'wallet_balance': account.wallet_balance,
                'investment_balance': account.investment_balance,
                'algo_trading_balance': account.algo_trading_balance,
                'cash_balance': account.cash_balance,
                'sum_equals_total_deposits': abs(post_total - account.total_deposits) < 0.01,
                'allocation_sum_check': abs(wallet_amount + investment_amount + algo_amount - allocate_amount) < 0.01
            }
        }
    
    def _get_ai_allocation_config(self, risk_level: RiskLevel, 
                                    strategy: AllocationStrategy) -> AllocationConfig:
        """
        AI-powered allocation configuration based on risk level and market conditions.
        
        Uses simplified ML model considering:
        - Customer risk tolerance
        - Market sentiment
        - Volatility index
        - Historical performance
        """
        # Base allocations by risk level
        base_configs = {
            RiskLevel.LOW: {
                'wallet_pct': 25.0,
                'investment_pct': 65.0,
                'algo_trading_pct': 10.0,
                'index_pct': 40.0,
                'bonds_pct': 50.0,
                'crypto_pct': 10.0,
            },
            RiskLevel.MODERATE: {
                'wallet_pct': 15.0,
                'investment_pct': 60.0,
                'algo_trading_pct': 25.0,
                'index_pct': 50.0,
                'bonds_pct': 30.0,
                'crypto_pct': 20.0,
            },
            RiskLevel.HIGH: {
                'wallet_pct': 10.0,
                'investment_pct': 55.0,
                'algo_trading_pct': 35.0,
                'index_pct': 45.0,
                'bonds_pct': 20.0,
                'crypto_pct': 35.0,
            },
            RiskLevel.VERY_HIGH: {
                'wallet_pct': 5.0,
                'investment_pct': 45.0,
                'algo_trading_pct': 50.0,
                'index_pct': 30.0,
                'bonds_pct': 10.0,
                'crypto_pct': 60.0,
            }
        }
        
        base = base_configs.get(risk_level, base_configs[RiskLevel.MODERATE])
        
        # AI adjustments based on market conditions
        if strategy == AllocationStrategy.AI_OPTIMIZED:
            # High market sentiment → increase equity/algo
            if self.market_sentiment > 0.7:
                base['algo_trading_pct'] += 5
                base['wallet_pct'] -= 5
                base['crypto_pct'] += 5
                base['bonds_pct'] -= 5
            # Low sentiment → increase safety
            elif self.market_sentiment < 0.3:
                base['wallet_pct'] += 5
                base['algo_trading_pct'] -= 5
                base['bonds_pct'] += 10
                base['crypto_pct'] -= 10
            
            # High volatility → reduce algo trading exposure
            if self.volatility_index > 0.6:
                base['algo_trading_pct'] = max(5, base['algo_trading_pct'] - 10)
                base['wallet_pct'] += 10
        
        # Normalize percentages
        total_main = base['wallet_pct'] + base['investment_pct'] + base['algo_trading_pct']
        if total_main != 100:
            factor = 100 / total_main
            base['wallet_pct'] *= factor
            base['investment_pct'] *= factor
            base['algo_trading_pct'] *= factor
        
        total_inv = base['index_pct'] + base['bonds_pct'] + base['crypto_pct']
        if total_inv != 100:
            factor = 100 / total_inv
            base['index_pct'] *= factor
            base['bonds_pct'] *= factor
            base['crypto_pct'] *= factor
        
        return AllocationConfig(**base)
    
    def get_ai_recommendation(self, customer_id: str) -> Dict[str, Any]:
        """
        Get AI-powered recommendation for savings optimization.
        
        Returns:
            Recommendation with analysis and suggested actions
        """
        account = self.get_or_create_account(customer_id)
        
        # Calculate current allocation percentages
        total = account.wallet_balance + account.investment_balance + account.algo_trading_balance
        deposits = account.total_deposits or 0
        cash = account.cash_balance or 0
        optimal_config = self._get_ai_allocation_config(account.risk_level, AllocationStrategy.AI_OPTIMIZED)
        optimal_allocation = {
            'wallet': optimal_config.wallet_pct,
            'investment': optimal_config.investment_pct,
            'algo_trading': optimal_config.algo_trading_pct
        }
        if total <= 0 and cash <= 0 and deposits <= 0:
            return {
                'customer_id': customer_id,
                'timestamp': datetime.now().isoformat(),
                'current_allocation': {'wallet': 0, 'investment': 0, 'algo_trading': 0},
                'optimal_allocation': optimal_allocation,
                'deviations': {'wallet': 0, 'investment': 0, 'algo_trading': 0},
                'recommendations': [],
                'suggested_actions': [],
                'market_conditions': {
                    'sentiment': None,
                    'sentiment_label': 'Unknown',
                    'volatility': None,
                    'volatility_label': 'Unknown',
                },
                'performance': {
                    'total_deposits': 0,
                    'total_returns': account.total_returns or 0,
                    'roi': 0,
                },
                'risk_level': account.risk_level.value,
                'ai_confidence': 0,
                'data_source': 'none',
            }

        current_allocation = {
            'wallet': (account.wallet_balance / total) * 100 if total else 0,
            'investment': (account.investment_balance / total) * 100 if total else 0,
            'algo_trading': (account.algo_trading_balance / total) * 100 if total else 0
        }
        
        # Optimal allocation already resolved above from AllocationConfig targets.
        
        # Calculate deviations
        deviations = {
            key: optimal_allocation[key] - current_allocation[key]
            for key in current_allocation
        }
        
        # Generate recommendations
        recommendations = []
        actions = []

        # No destination balances yet — do not invent $0 transfer advice.
        if total <= 0:
            return {
                'customer_id': customer_id,
                'timestamp': datetime.now().isoformat(),
                'current_allocation': current_allocation,
                'optimal_allocation': optimal_allocation,
                'deviations': deviations,
                'recommendations': [],
                'suggested_actions': [],
                'market_conditions': {
                    'sentiment': None,
                    'sentiment_label': 'Unknown',
                    'volatility': None,
                    'volatility_label': 'Unknown',
                },
                'performance': {
                    'total_deposits': deposits,
                    'total_returns': account.total_returns or 0,
                    'roi': 0,
                },
                'risk_level': account.risk_level.value,
                'ai_confidence': 0,
                'data_source': 'pipeline',
            }
        
        # Check wallet (emergency fund)
        if deviations['wallet'] > 5:
            recommendations.append({
                'type': 'increase_wallet',
                'priority': 'high',
                'message': f"Increase emergency fund by ${total * (deviations['wallet'] / 100):.2f}",
                'reason': "Emergency fund below recommended level for risk protection"
            })
            actions.append({
                'action': 'transfer',
                'from': 'investment' if current_allocation['investment'] > optimal_allocation['investment'] else 'algo_trading',
                'to': 'wallet',
                'amount': total * (deviations['wallet'] / 100)
            })
        
        # Check algo trading opportunity
        if deviations['algo_trading'] > 5 and self.market_sentiment > 0.5:
            recommendations.append({
                'type': 'increase_algo',
                'priority': 'medium',
                'message': f"Market conditions favorable for algo trading. Consider increasing allocation.",
                'reason': f"Market sentiment: {self.market_sentiment:.0%}, current algo trading below optimal"
            })
        
        # Risk adjustment
        if self.volatility_index > 0.5 and current_allocation['algo_trading'] > 30:
            recommendations.append({
                'type': 'reduce_risk',
                'priority': 'high',
                'message': "High market volatility detected. Consider reducing algo trading exposure.",
                'reason': f"Volatility index: {self.volatility_index:.0%}"
            })
            actions.append({
                'action': 'transfer',
                'from': 'algo_trading',
                'to': 'investment',
                'amount': total * 0.05
            })
        
        # Performance analysis
        roi = (account.total_returns / account.total_deposits * 100) if account.total_deposits > 0 else 0
        
        return {
            'customer_id': customer_id,
            'timestamp': datetime.now().isoformat(),
            'current_allocation': current_allocation,
            'optimal_allocation': optimal_allocation,
            'deviations': deviations,
            'recommendations': recommendations,
            'suggested_actions': actions,
            'market_conditions': {
                'sentiment': self.market_sentiment,
                'sentiment_label': 'Bullish' if self.market_sentiment > 0.6 else 'Bearish' if self.market_sentiment < 0.4 else 'Neutral',
                'volatility': self.volatility_index,
                'volatility_label': 'High' if self.volatility_index > 0.6 else 'Low' if self.volatility_index < 0.3 else 'Moderate'
            },
            'performance': {
                'total_deposits': account.total_deposits,
                'total_returns': account.total_returns,
                'roi': roi
            },
            'risk_level': account.risk_level.value,
            'ai_confidence': 0.85 if recommendations else 0,
            'data_source': 'pipeline',
        }
    
    def get_pipeline_analytics(self, customer_id: str) -> Dict[str, Any]:
        """
        Get comprehensive BI analytics for the savings pipeline.
        
        Returns:
            Analytics dashboard data with metrics and projections
        """
        account = self.get_or_create_account(customer_id)
        
        # Calculate totals
        total_balance = account.wallet_balance + account.investment_balance + account.algo_trading_balance
        
        # Calculate allocation percentages
        if total_balance > 0:
            allocation_pct = {
                'wallet': (account.wallet_balance / total_balance) * 100,
                'investment': (account.investment_balance / total_balance) * 100,
                'algo_trading': (account.algo_trading_balance / total_balance) * 100
            }
        else:
            allocation_pct = {'wallet': 0, 'investment': 0, 'algo_trading': 0}
        
        # Transaction history analysis
        recent_txs = [t for t in self.transactions if t.customer_id == customer_id][-20:]
        
        # Calculate monthly averages
        deposits_30d = sum(t.amount for t in recent_txs if t.tx_type == 'deposit')
        allocations_30d = sum(t.amount for t in recent_txs if t.tx_type == 'allocate')
        
        # Projections (simplified Monte Carlo)
        projections = self._calculate_projections(account, years=[1, 5, 10, 20])
        
        return {
            'customer_id': customer_id,
            'timestamp': datetime.now().isoformat(),
            'account': {
                'account_id': account.account_id,
                'risk_level': account.risk_level.value,
                'strategy': account.allocation_strategy.value,
                'auto_allocate': account.auto_allocate
            },
            'balances': {
                'cash_balance': account.cash_balance,
                'wallet_balance': account.wallet_balance,
                'investment_balance': account.investment_balance,
                'algo_trading_balance': account.algo_trading_balance,
                'total_balance': total_balance
            },
            'allocation': allocation_pct,
            'performance': {
                'total_deposits': account.total_deposits,
                'total_allocated': account.total_allocated,
                'total_returns': account.total_returns,
                'roi_pct': (account.total_returns / account.total_deposits * 100) if account.total_deposits > 0 else 0,
                'allocation_efficiency': (account.total_allocated / account.total_deposits * 100) if account.total_deposits > 0 else 0
            },
            'activity': {
                'deposits_30d': deposits_30d,
                'allocations_30d': allocations_30d,
                'transaction_count': len(recent_txs)
            },
            'projections': projections,
            'pipeline_health': self._calculate_pipeline_health(account)
        }
    
    def _calculate_projections(self, account: SavingsPipelineAccount, 
                                years: List[int] = [1, 5, 10, 20]) -> Dict[str, Any]:
        """Calculate future value projections using Monte Carlo simulation."""
        total_balance = account.wallet_balance + account.investment_balance + account.algo_trading_balance
        
        # Assumed returns by asset class
        returns = {
            'wallet': 0.02,  # 2% (savings rate)
            'investment': 0.07,  # 7% (blended)
            'algo_trading': 0.12  # 12% (with higher volatility)
        }
        
        volatility = {
            'wallet': 0.01,
            'investment': 0.15,
            'algo_trading': 0.25
        }
        
        projections = {}
        
        for year in years:
            # Simple projection with weighted returns
            total = account.wallet_balance + account.investment_balance + account.algo_trading_balance
            if total == 0:
                projections[f'year_{year}'] = {'conservative': 0, 'expected': 0, 'optimistic': 0}
                continue
            
            weighted_return = (
                (account.wallet_balance / total) * returns['wallet'] +
                (account.investment_balance / total) * returns['investment'] +
                (account.algo_trading_balance / total) * returns['algo_trading']
            ) if total > 0 else 0.05
            
            weighted_vol = (
                (account.wallet_balance / total) * volatility['wallet'] +
                (account.investment_balance / total) * volatility['investment'] +
                (account.algo_trading_balance / total) * volatility['algo_trading']
            ) if total > 0 else 0.10
            
            # Monte Carlo percentiles
            expected = total * math.pow(1 + weighted_return, year)
            conservative = total * math.pow(1 + weighted_return - weighted_vol, year)
            optimistic = total * math.pow(1 + weighted_return + weighted_vol, year)
            
            projections[f'year_{year}'] = {
                'conservative': round(conservative, 2),
                'expected': round(expected, 2),
                'optimistic': round(optimistic, 2),
                'assumed_return': weighted_return * 100,
                'volatility': weighted_vol * 100
            }
        
        return projections
    
    def _calculate_pipeline_health(self, account: SavingsPipelineAccount) -> Dict[str, Any]:
        """Calculate pipeline health score and metrics."""
        total = account.wallet_balance + account.investment_balance + account.algo_trading_balance
        cash = account.cash_balance or 0
        deposits = account.total_deposits or 0
        if total <= 0 and cash <= 0 and deposits <= 0:
            return {
                'score': 0,
                'status': 'no_activity',
                'issues': ['No live pipeline balances']
            }

        health_score = 100
        issues = []
        
        # Check emergency fund (should be 10-25% for most risk levels)
        if total > 0:
            wallet_pct = (account.wallet_balance / total) * 100
            if wallet_pct < 5:
                health_score -= 20
                issues.append("Emergency fund critically low")
            elif wallet_pct < 10:
                health_score -= 10
                issues.append("Emergency fund below recommended")
        
        # Check diversification
        if account.investment_balance == 0 and total > 1000:
            health_score -= 15
            issues.append("No investment allocation")
        
        # Check if auto-allocate is enabled
        if not account.auto_allocate:
            health_score -= 5
            issues.append("Auto-allocation disabled")
        
        # Check cash balance (should be allocated)
        if account.cash_balance > total * 0.1 and account.cash_balance > 100:
            health_score -= 10
            issues.append("Unallocated cash balance")
        
        return {
            'score': max(0, health_score),
            'status': 'excellent' if health_score >= 90 else 'good' if health_score >= 70 else 'needs_attention' if health_score >= 50 else 'critical',
            'issues': issues
        }
    
    def update_market_conditions(self, sentiment: float = None, volatility: float = None):
        """Update market condition parameters for AI allocation."""
        if sentiment is not None:
            self.market_sentiment = max(0, min(1, sentiment))
        if volatility is not None:
            self.volatility_index = max(0, min(1, volatility))
    
    def get_pipeline_summary(self) -> Dict[str, Any]:
        """Get summary of all pipeline accounts for BI dashboard."""
        total_accounts = len(self.accounts)
        total_deposits = sum(a.total_deposits for a in self.accounts.values())
        total_balance = sum(
            a.wallet_balance + a.investment_balance + a.algo_trading_balance
            for a in self.accounts.values()
        )
        
        # Aggregate allocation
        total_wallet = sum(a.wallet_balance for a in self.accounts.values())
        total_investment = sum(a.investment_balance for a in self.accounts.values())
        total_algo = sum(a.algo_trading_balance for a in self.accounts.values())
        
        return {
            'timestamp': datetime.now().isoformat(),
            'total_accounts': total_accounts,
            'total_deposits': total_deposits,
            'total_balance': total_balance,
            'aggregate_allocation': {
                'wallet': total_wallet,
                'investment': total_investment,
                'algo_trading': total_algo
            },
            'market_conditions': {
                'sentiment': self.market_sentiment,
                'volatility': self.volatility_index
            },
            'transaction_count': len(self.transactions)
        }


# Singleton instance
_savings_pipeline_service: Optional[SavingsPipelineService] = None


def get_savings_pipeline_service(**kwargs) -> SavingsPipelineService:
    """Get singleton instance of savings pipeline service."""
    global _savings_pipeline_service
    if _savings_pipeline_service is None:
        _savings_pipeline_service = SavingsPipelineService(**kwargs)
    return _savings_pipeline_service


def init_savings_pipeline_service(unified_balance_service=None,
                                    portfolio_service=None,
                                    algo_trading_service=None,
                                    record_transaction_func=None,
                                    generate_nft_token_func=None,
                                    health_wallets=None,
                                    investment_accounts=None,
                                    transaction_ledger=None,
                                    nft_ledger=None,
                                    integrity_service=None) -> SavingsPipelineService:
    """Initialize the savings pipeline service with all dependencies."""
    global _savings_pipeline_service
    _savings_pipeline_service = SavingsPipelineService(
        unified_balance_service=unified_balance_service,
        portfolio_service=portfolio_service,
        algo_trading_service=algo_trading_service,
        record_transaction_func=record_transaction_func,
        generate_nft_token_func=generate_nft_token_func,
        health_wallets=health_wallets,
        investment_accounts=investment_accounts,
        transaction_ledger=transaction_ledger,
        nft_ledger=nft_ledger,
        integrity_service=integrity_service
    )
    return _savings_pipeline_service
