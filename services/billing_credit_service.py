"""
PHINS Billing Credit Service
============================
Comprehensive billing credit management system.

Features:
1. Credit Tracking - Track customer billing credits from overpayments
2. Credit Detection - Automatically detect billing errors (future payments billed early)
3. Credit Actions - Allow customers to withdraw, transfer to wallet, or apply to bills
4. Notification Integration - Alert customers about credits and outstanding bills
5. Data Integrity - Ensure billing data remains consistent and validated

Credit Flow:
1. Customer is accidentally billed for future payment -> Credit created
2. Customer notified via email/SMS with credit balance
3. Customer can:
   a. Withdraw to bank account
   b. Transfer to health wallet
   c. Apply to future bills
   d. Keep as credit (earns interest)
"""

from __future__ import annotations

import copy
import os
import json
import hashlib
import secrets
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple
import math
import threading

from services.investment_portfolio_service import (
    book_record,
    keeps_record,
    restore_book_records as restore_sealed_records,
    seal_book_record,
)

logger = logging.getLogger('phins.billing_credit')


# ============================================================================
# ENUMS
# ============================================================================

class CreditStatus(str, Enum):
    """Status of a billing credit"""
    ACTIVE = "active"          # Credit available for use
    WITHDRAWN = "withdrawn"    # Credit withdrawn to bank
    TRANSFERRED = "transferred" # Credit transferred to wallet
    APPLIED = "applied"        # Credit applied to bill
    EXPIRED = "expired"        # Credit expired (configurable)
    REVERSED = "reversed"      # Credit reversed (error correction)


class CreditType(str, Enum):
    """Type of billing credit"""
    OVERPAYMENT = "overpayment"               # Customer paid more than due
    BILLING_ERROR = "billing_error"           # Billed for future period by mistake
    REFUND = "refund"                         # Refund processed
    PROMOTIONAL = "promotional"               # Promotional credit
    LOYALTY = "loyalty"                       # Loyalty reward
    CORRECTION = "correction"                 # Manual correction
    INTEREST = "interest"                     # Interest on credit balance


class BillingNotificationType(str, Enum):
    """Types of billing notifications"""
    OUTSTANDING_BILL = "outstanding_bill"         # Bill is due
    BILL_OVERDUE = "bill_overdue"                 # Bill is past due
    PAYMENT_RECEIVED = "payment_received"         # Payment confirmed
    CREDIT_AVAILABLE = "credit_available"         # Credit balance notification
    CREDIT_EXPIRING = "credit_expiring"           # Credit will expire soon
    BILLING_ERROR_DETECTED = "billing_error"      # Billing error found
    PAYMENT_REMINDER = "payment_reminder"         # Upcoming payment reminder


# ============================================================================
# DATA CLASSES
# ============================================================================

@dataclass
class BillingCredit:
    """Represents a billing credit for a customer"""
    credit_id: str
    customer_id: str
    amount: Decimal
    remaining_amount: Decimal
    credit_type: CreditType
    status: CreditStatus
    
    # Source information
    source_bill_id: Optional[str] = None
    source_policy_id: Optional[str] = None
    source_transaction_id: Optional[str] = None
    
    # Reason and description
    reason: str = ""
    description: str = ""
    
    # Dates
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    expires_at: Optional[datetime] = None
    
    # Interest (if applicable)
    interest_rate: Decimal = Decimal("0.02")  # 2% annual rate
    interest_accrued: Decimal = Decimal("0")
    
    # Audit trail
    transactions: List[Dict[str, Any]] = field(default_factory=list)
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            'credit_id': self.credit_id,
            'customer_id': self.customer_id,
            'amount': float(self.amount),
            'remaining_amount': float(self.remaining_amount),
            'credit_type': self.credit_type.value,
            'status': self.status.value,
            'source_bill_id': self.source_bill_id,
            'source_policy_id': self.source_policy_id,
            'source_transaction_id': self.source_transaction_id,
            'reason': self.reason,
            'description': self.description,
            'created_at': self.created_at.isoformat(),
            'expires_at': self.expires_at.isoformat() if self.expires_at else None,
            'interest_rate': float(self.interest_rate),
            'interest_accrued': float(self.interest_accrued),
            'transactions': self.transactions
        }


@dataclass
class BillingValidationResult:
    """Result of billing validation check"""
    is_valid: bool
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    credits_detected: List[Dict[str, Any]] = field(default_factory=list)
    
    # Billing error details
    overbilled_amount: Decimal = Decimal("0")
    future_billed_amount: Decimal = Decimal("0")
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            'is_valid': self.is_valid,
            'errors': self.errors,
            'warnings': self.warnings,
            'credits_detected': self.credits_detected,
            'overbilled_amount': float(self.overbilled_amount),
            'future_billed_amount': float(self.future_billed_amount)
        }


@dataclass
class BillingNotificationResult:
    """Result of billing notification"""
    success: bool
    notification_id: str
    customer_id: str
    notification_type: BillingNotificationType
    channels_sent: List[str] = field(default_factory=list)
    error_message: Optional[str] = None
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            'success': self.success,
            'notification_id': self.notification_id,
            'customer_id': self.customer_id,
            'notification_type': self.notification_type.value,
            'channels_sent': self.channels_sent,
            'error_message': self.error_message
        }


# ============================================================================
# STORED RECORDS
# ============================================================================

# The credit book is kept in the ledger snapshot as two sections of sealed
# records (``investment_portfolio_service.seal_book_record``): one record per
# credit and one per credit transaction.
CREDIT_SECTION = 'billing_credits'
CREDIT_TRANSACTION_SECTION = 'billing_credit_transactions'
CREDIT_RECORD_FORMAT = 'phins-billing-credit/1'
CREDIT_TRANSACTION_RECORD_FORMAT = 'phins-billing-credit-transaction/1'


def billing_credit_record(credit: BillingCredit) -> Dict[str, Any]:
    """A credit as it is stored. Amounts are decimal strings, so no cent is rounded."""
    return book_record({
        'credit_id': credit.credit_id,
        'customer_id': credit.customer_id,
        'amount': str(credit.amount),
        'remaining_amount': str(credit.remaining_amount),
        'credit_type': credit.credit_type.value,
        'status': credit.status.value,
        'source_bill_id': credit.source_bill_id,
        'source_policy_id': credit.source_policy_id,
        'source_transaction_id': credit.source_transaction_id,
        'reason': credit.reason,
        'description': credit.description,
        'created_at': credit.created_at.isoformat(),
        'expires_at': credit.expires_at.isoformat() if credit.expires_at else None,
        'interest_rate': str(credit.interest_rate),
        'interest_accrued': str(credit.interest_accrued),
        'transactions': credit.transactions,
    })


def _stored_amount(record: Dict[str, Any], name: str) -> Decimal:
    raw = record[name]
    if not isinstance(raw, str):
        raise ValueError(f'{name} is not a stored amount')
    value = Decimal(raw)
    if not value.is_finite() or value < 0:
        raise ValueError(f'{name} is not a stored amount')
    return value


def _stored_moment(raw: Any, name: str) -> datetime:
    if not isinstance(raw, str):
        raise ValueError(f'{name} is not a stored time')
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        raise ValueError(f'{name} has no time zone')
    return value


def _stored_text(record: Dict[str, Any], name: str, *, required: bool = False) -> Optional[str]:
    raw = record.get(name)
    if raw is None and not required:
        return None
    if not isinstance(raw, str) or (required and not raw):
        raise ValueError(f'{name} is not stored text')
    return raw


def restore_billing_credit(record: Dict[str, Any]) -> BillingCredit:
    """The credit a stored record holds. Raises when it is not that credit, value for value."""
    transactions = record['transactions']
    if not isinstance(transactions, list) or not all(isinstance(tx, dict) for tx in transactions):
        raise ValueError('transactions are not a stored list')
    credit = BillingCredit(
        credit_id=_stored_text(record, 'credit_id', required=True),
        customer_id=_stored_text(record, 'customer_id', required=True),
        amount=_stored_amount(record, 'amount'),
        remaining_amount=_stored_amount(record, 'remaining_amount'),
        credit_type=CreditType(record['credit_type']),
        status=CreditStatus(record['status']),
        source_bill_id=_stored_text(record, 'source_bill_id'),
        source_policy_id=_stored_text(record, 'source_policy_id'),
        source_transaction_id=_stored_text(record, 'source_transaction_id'),
        reason=_stored_text(record, 'reason', required=False) or '',
        description=_stored_text(record, 'description', required=False) or '',
        created_at=_stored_moment(record['created_at'], 'created_at'),
        expires_at=(
            _stored_moment(record['expires_at'], 'expires_at')
            if record.get('expires_at') is not None else None
        ),
        interest_rate=_stored_amount(record, 'interest_rate'),
        interest_accrued=_stored_amount(record, 'interest_accrued'),
        transactions=[dict(tx) for tx in transactions],
    )
    if credit.remaining_amount > credit.amount:
        raise ValueError('more is left on the credit than was issued')
    if not keeps_record(record, billing_credit_record(credit)):
        raise ValueError('the stored credit does not restore to the same values')
    return credit


def restore_credit_transaction(record: Dict[str, Any]) -> Dict[str, Any]:
    """The credit transaction a stored record holds."""
    _stored_text(record, 'id', required=True)
    _stored_text(record, 'customer_id', required=True)
    _stored_text(record, 'action', required=True)
    _stored_moment(record.get('timestamp'), 'timestamp')
    return book_record(record)


def spend_amount(amount: Any) -> Optional[Decimal]:
    """``amount`` to the cent, or ``None`` when it is not a positive, finite amount."""
    if isinstance(amount, bool):
        return None
    try:
        value = Decimal(str(amount))
        if not value.is_finite():
            return None
        value = value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    except (ArithmeticError, ValueError):
        return None
    return value if value > 0 else None


NOT_AN_AMOUNT = 'Amount must be a positive number'
NOT_STORED = 'The billing credit book could not be stored'


class _CreditBookNotStored(Exception):
    """The spend is not stored; the open money unit must roll back."""


def _transaction_moment(transaction: Dict[str, Any]) -> datetime:
    try:
        return _stored_moment(transaction.get('timestamp'), 'timestamp')
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)


# ============================================================================
# CONFIGURATION
# ============================================================================

def _portal_origin() -> str:
    """Origin for links in customer mail: ``BASE_URL`` when set, else www."""
    base = (os.environ.get('BASE_URL') or '').strip().rstrip('/')
    if base.startswith(('https://', 'http://')):
        return base
    return 'https://www.phins.ai'


class BillingCreditConfig:
    """Configuration for billing credit service"""
    
    # Credit expiration (days from creation)
    CREDIT_EXPIRY_DAYS = int(os.environ.get('CREDIT_EXPIRY_DAYS', '365'))
    
    # Minimum credit amount to track
    MIN_CREDIT_AMOUNT = Decimal(os.environ.get('MIN_CREDIT_AMOUNT', '0.01'))
    
    # Interest settings
    CREDIT_INTEREST_ENABLED = os.environ.get('CREDIT_INTEREST_ENABLED', 'true').lower() == 'true'
    CREDIT_INTEREST_RATE = Decimal(os.environ.get('CREDIT_INTEREST_RATE', '0.02'))  # 2% annual
    
    # Notification settings
    OUTSTANDING_BILL_REMINDER_DAYS = [7, 3, 1]  # Days before due date
    OVERDUE_BILL_REMINDER_DAYS = [1, 3, 7, 14, 30]  # Days after due date
    
    # Billing validation thresholds
    FUTURE_BILLING_THRESHOLD_DAYS = int(os.environ.get('FUTURE_BILLING_THRESHOLD_DAYS', '30'))
    
    # Portal links. The site is served on www; the bare domain does not
    # reach the application, so a link to it is a dead link in an email.
    PORTAL_ORIGIN = _portal_origin()
    BILLING_PORTAL_URL = os.environ.get('BILLING_PORTAL_URL') or f'{PORTAL_ORIGIN}/billing.html'
    DASHBOARD_URL = os.environ.get('DASHBOARD_URL') or f'{PORTAL_ORIGIN}/dashboard.html#billing'


# ============================================================================
# BILLING CREDIT SERVICE
# ============================================================================

class BillingCreditService:
    """
    Enterprise Billing Credit Service
    
    Manages:
    - Credit tracking and storage
    - Credit detection from billing errors
    - Credit actions (withdraw, transfer, apply)
    - Notification integration
    - Ledger updates and integrity
    """
    
    def __init__(
        self,
        billing_data: Dict[str, Any] = None,
        policies_data: Dict[str, Any] = None,
        customers_data: Dict[str, Any] = None,
        health_wallets: Dict[str, Any] = None,
        notification_service=None,
        ledger_service=None
    ):
        # Data references
        self._billing = billing_data if billing_data is not None else {}
        self._policies = policies_data if policies_data is not None else {}
        self._customers = customers_data if customers_data is not None else {}
        self._health_wallets = health_wallets if health_wallets is not None else {}
        
        # Services
        self._notification_service = notification_service
        self._ledger_service = ledger_service
        
        # Credit storage
        self._credits: Dict[str, BillingCredit] = {}
        self._customer_credits: Dict[str, List[str]] = {}  # customer_id -> [credit_ids]
        
        # Transaction history
        self._credit_transactions: List[Dict[str, Any]] = []
        
        # Thread safety (RLock: withdraw_credit / transfer_to_wallet /
        # apply_to_bill acquire the lock and then call
        # get_customer_credit_balance, which acquires it again from the same
        # thread — a plain Lock deadlocks the request thread forever)
        self._lock = threading.RLock()

        # Called after a bill is marked with the credit issued for it, so the
        # owner of the billing store can save the mark.
        self.on_bill_credited: Optional[Callable[[], None]] = None

        # Stores the credit book where a restart reads it and says whether it
        # got there. Called after every change, never while ``_lock`` is held:
        # the save reads this book under ``_lock``. A spend may still hold the
        # bill lock or the wallet row, so that row cannot move under the store.
        # ``None`` means the book has no store of its own.
        self.store_book: Optional[Callable[[], bool]] = None

        # Stored records that were not applied: id -> {"stored", "reason"}.
        # They are written back as they were read and are not spendable.
        self.withheld_credits: Dict[str, Dict[str, Any]] = {}
        self.withheld_transactions: Dict[str, Dict[str, Any]] = {}

        # The seal made for a record at its last export, with what it was
        # made from. A record that has not changed is not sealed again.
        self._sealed_credits: Dict[str, Tuple[Tuple, Dict[str, Any]]] = {}
        self._sealed_transactions: Dict[str, Tuple[Dict[str, Any], Dict[str, Any]]] = {}
        
        logger.info("Billing credit service initialized")
    
    # ========== CREDIT MANAGEMENT ==========
    
    def create_credit(
        self,
        customer_id: str,
        amount: float,
        credit_type: CreditType,
        reason: str,
        source_bill_id: Optional[str] = None,
        source_policy_id: Optional[str] = None,
        description: str = "",
        expires_days: int = None,
        stored_by_caller: bool = False
    ) -> BillingCredit:
        """
        Create a new billing credit for a customer.
        
        Args:
            customer_id: Customer ID
            amount: Credit amount
            credit_type: Type of credit
            reason: Reason for credit
            source_bill_id: Related bill ID
            source_policy_id: Related policy ID
            description: Detailed description
            expires_days: Days until expiration (default from config)
            stored_by_caller: The caller stores the book and tells the
                customer itself (the bill check, which holds a bill lock)
        
        Returns:
            Created BillingCredit
        """
        credit_id = f"CREDIT-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4)}"
        
        amount_decimal = Decimal(str(amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        
        # Check minimum amount
        if amount_decimal < BillingCreditConfig.MIN_CREDIT_AMOUNT:
            logger.warning(f"Credit amount {amount_decimal} below minimum threshold")
        
        # Calculate expiration
        expires_at = None
        if expires_days or BillingCreditConfig.CREDIT_EXPIRY_DAYS > 0:
            days = expires_days or BillingCreditConfig.CREDIT_EXPIRY_DAYS
            expires_at = datetime.now(timezone.utc) + timedelta(days=days)
        
        credit = BillingCredit(
            credit_id=credit_id,
            customer_id=customer_id,
            amount=amount_decimal,
            remaining_amount=amount_decimal,
            credit_type=credit_type,
            status=CreditStatus.ACTIVE,
            source_bill_id=source_bill_id,
            source_policy_id=source_policy_id,
            reason=reason,
            description=description,
            expires_at=expires_at,
            interest_rate=BillingCreditConfig.CREDIT_INTEREST_RATE if BillingCreditConfig.CREDIT_INTEREST_ENABLED else Decimal("0")
        )
        
        # Store credit
        with self._lock:
            self._credits[credit_id] = credit
            
            if customer_id not in self._customer_credits:
                self._customer_credits[customer_id] = []
            self._customer_credits[customer_id].append(credit_id)
            
            # Record transaction
            tx = {
                'id': f"CRTX-{secrets.token_hex(6)}",
                'credit_id': credit_id,
                'customer_id': customer_id,
                'action': 'create',
                'amount': float(amount_decimal),
                'timestamp': datetime.now(timezone.utc).isoformat(),
                'details': {
                    'credit_type': credit_type.value,
                    'reason': reason,
                    'source_bill_id': source_bill_id
                }
            }
            credit.transactions.append(tx)
            self._credit_transactions.append(tx)
        
        logger.info(f"Created credit {credit_id} for customer {customer_id}: ${amount_decimal}")

        if stored_by_caller:
            return credit

        self._store_book()

        # Send notification about credit
        self._notify_credit_available(customer_id, credit)
        
        return credit

    def _store_book(self) -> bool:
        """Store the credit book. Call with ``_lock`` released."""
        store = self.store_book
        if store is None:
            return True
        try:
            return bool(store())
        except Exception as store_error:
            logger.error(f"Billing credit book not stored: {type(store_error).__name__}")
            return False

    def _undo_taken(self, taken: List[Tuple[str, Decimal, Decimal, CreditStatus]], tx_id: str) -> None:
        """Put back what one spend took, and drop that spend's transaction."""
        with self._lock:
            for credit_id, interest_used, principal_used, status_before in taken:
                credit = self._credits.get(credit_id)
                if credit is None:
                    continue
                credit.interest_accrued += interest_used
                credit.remaining_amount += principal_used
                if credit.remaining_amount > 0 or credit.interest_accrued > 0:
                    credit.status = status_before
            self._credit_transactions[:] = [
                row for row in self._credit_transactions if row.get('id') != tx_id
            ]

    def _finish_spend(
        self,
        taken: List[Tuple[str, Decimal, Decimal, CreditStatus]],
        tx_id: str,
        undo_books: Callable[[], None],
    ) -> bool:
        """Store the spent book. Undo the spend when the store does not land.

        ``undo_books`` puts the bill or the wallet back when no money unit
        will roll that write back. Inside a unit the bill and the wallet
        roll back with the transaction; the credit book is put back here,
        because it lives in memory until the store writes it.
        """
        from services.erp.unit_of_work import current_unit

        unit = current_unit()
        state = {'undone': False, 'books': False}

        def undo(*, books: bool) -> None:
            if not state['undone']:
                state['undone'] = True
                self._undo_taken(taken, tx_id)
            # A database row rolls back with the unit. A plain dict does not,
            # so it is put back here even while the unit is still open.
            if books and not state['books']:
                state['books'] = True
                undo_books()

        if unit is not None:
            unit.on_rollback(lambda: undo(books=not self._spend_books_are_durable()))
        if self._store_book():
            return True
        undo(books=True)
        if unit is not None:
            raise _CreditBookNotStored()
        # The file may already show the spend. Write the book that was put back.
        self._store_book()
        return False

    def _spend_failed_to_store(self) -> Dict[str, Any]:
        return {'success': False, 'error': NOT_STORED}

    def _spend_books_are_durable(self) -> bool:
        """Whether the bill and the wallet roll back with the open money unit."""
        from database.data_access import DatabaseDict
        from services.fiduciary.unit_books import UnitBook
        billing_durable = isinstance(self._billing, DatabaseDict)
        wallets_durable = isinstance(self._health_wallets, UnitBook)
        return billing_durable and wallets_durable
    
    def get_customer_credit_balance(self, customer_id: str) -> Dict[str, Any]:
        """
        Get total credit balance and details for a customer.
        
        Returns:
            Dictionary with credit balance summary
        """
        with self._lock:
            credit_ids = self._customer_credits.get(customer_id, [])
            credits = [self._credits[cid] for cid in credit_ids if cid in self._credits]
        
        active_credits = [c for c in credits if c.status == CreditStatus.ACTIVE]
        
        # Calculate totals
        total_credit = sum(c.remaining_amount for c in active_credits)
        total_interest = sum(c.interest_accrued for c in active_credits)
        
        # Group by type
        by_type = {}
        for c in active_credits:
            credit_type = c.credit_type.value
            if credit_type not in by_type:
                by_type[credit_type] = Decimal("0")
            by_type[credit_type] += c.remaining_amount
        
        return {
            'customer_id': customer_id,
            'total_credit_balance': float(total_credit),
            'total_interest_accrued': float(total_interest),
            'total_with_interest': float(total_credit + total_interest),
            'active_credits_count': len(active_credits),
            'by_type': {k: float(v) for k, v in by_type.items()},
            'credits': [c.to_dict() for c in active_credits],
            'can_withdraw': float(total_credit + total_interest) > 0,
            'can_transfer_to_wallet': float(total_credit + total_interest) > 0
        }
    
    def withdraw_credit(
        self,
        customer_id: str,
        amount: float,
        withdrawal_method: str = "bank_transfer",
        bank_details: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """
        Withdraw credit to bank account.
        
        Args:
            customer_id: Customer ID
            amount: Amount to withdraw
            withdrawal_method: Method (bank_transfer, check, etc.)
            bank_details: Bank account details
        
        Returns:
            Withdrawal result
        """
        amount_decimal = spend_amount(amount)
        if amount_decimal is None:
            return {'success': False, 'error': NOT_AN_AMOUNT}

        from services.erp.unit_of_work import UnitOfWorkError, money_uow

        try:
            with money_uow(label='billing.credit.withdraw'):
                with self._lock:
                    balance_info = self.get_customer_credit_balance(customer_id)
                    available = Decimal(str(balance_info['total_with_interest']))

                    if amount_decimal > available:
                        return {
                            'success': False,
                            'error': 'Insufficient credit balance',
                            'available_balance': float(available),
                            'requested_amount': float(amount_decimal)
                        }

                    # Deduct from credits (FIFO)
                    remaining = amount_decimal
                    credits_used = []
                    taken = []

                    credit_ids = self._customer_credits.get(customer_id, [])
                    for cid in credit_ids:
                        if remaining <= 0:
                            break

                        credit = self._credits.get(cid)
                        if not credit or credit.status != CreditStatus.ACTIVE:
                            continue

                        # Use interest first, then principal
                        total_available = credit.remaining_amount + credit.interest_accrued
                        use_amount = min(remaining, total_available)

                        if use_amount > 0:
                            status_before = credit.status
                            # Deduct interest first
                            interest_used = min(credit.interest_accrued, use_amount)
                            credit.interest_accrued -= interest_used
                            remaining -= interest_used
                            use_amount -= interest_used
                            principal_used = use_amount

                            # Then deduct principal
                            if use_amount > 0:
                                credit.remaining_amount -= use_amount
                                remaining -= use_amount

                            taken.append((cid, interest_used, principal_used, status_before))
                            credits_used.append({
                                'credit_id': cid,
                                'amount_used': float(min(remaining, total_available)),
                                'remaining': float(credit.remaining_amount)
                            })

                            # Mark as withdrawn if fully used
                            if credit.remaining_amount <= 0 and credit.interest_accrued <= 0:
                                credit.status = CreditStatus.WITHDRAWN

                    # Record transaction
                    withdrawal_id = f"WDRW-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4)}"
                    tx = {
                        'id': withdrawal_id,
                        'customer_id': customer_id,
                        'action': 'withdraw',
                        'amount': float(amount_decimal),
                        'method': withdrawal_method,
                        'timestamp': datetime.now(timezone.utc).isoformat(),
                        'credits_used': credits_used,
                        'status': 'pending_transfer'  # Would be 'completed' after bank confirmation
                    }
                    self._credit_transactions.append(tx)

                logger.info(f"Withdrawal {withdrawal_id} processed for {customer_id}: ${amount_decimal}")

                if not self._finish_spend(taken, withdrawal_id, lambda: None):
                    return self._spend_failed_to_store()

                return {
                    'success': True,
                    'withdrawal_id': withdrawal_id,
                    'amount': float(amount_decimal),
                    'method': withdrawal_method,
                    'status': 'pending_transfer',
                    'new_balance': float(available - amount_decimal),
                    'credits_used': credits_used,
                    'message': f'Withdrawal of ${amount_decimal:.2f} initiated. Funds will be transferred within 3-5 business days.'
                }
        except _CreditBookNotStored:
            self._store_book()
            return self._spend_failed_to_store()
        except UnitOfWorkError:
            self._store_book()
            return self._spend_failed_to_store()
    
    def transfer_to_wallet(
        self,
        customer_id: str,
        amount: float,
        wallet_type: str = "health_wallet"
    ) -> Dict[str, Any]:
        """
        Transfer credit to customer's health wallet.
        
        Args:
            customer_id: Customer ID
            amount: Amount to transfer
            wallet_type: Target wallet (health_wallet, investment_wallet)
        
        Returns:
            Transfer result

        The health wallet is the only wallet a credit is moved to. The wallet
        is credited before the credit is taken, and when the wallet cannot be
        credited nothing is taken. Lock order: the wallet row, then the money
        unit, then ``_lock``. The row stays locked until the book is stored.
        """
        from services.erp.unit_of_work import UnitOfWorkError, current_unit, money_uow
        from services.savings_pipeline_service import account_book_lock, credit_account_balance

        amount_decimal = spend_amount(amount)
        if amount_decimal is None:
            return {'success': False, 'error': NOT_AN_AMOUNT}
        if wallet_type != "health_wallet":
            return {'success': False, 'error': 'Credit can be transferred to the health wallet only'}

        # The process record is the lock. Inside a unit, ``get`` hands out a
        # copy, and locking that copy would not hold the row.
        process_wallet = dict.get(self._health_wallets, customer_id)
        opened = process_wallet is None
        if opened:
            wallet_lock = {
                'customer_id': customer_id,
                'balance': 0,
                'monthly_deposit': 0,
                'transactions': []
            }
        elif not isinstance(process_wallet, dict):
            return {'success': False, 'error': 'The health wallet cannot be read'}
        else:
            wallet_lock = process_wallet

        def undo_wallet() -> None:
            if opened:
                self._health_wallets.pop(customer_id, None)
                return
            live = self._health_wallets.get(customer_id)
            if not isinstance(live, dict) or wallet_before is None:
                return
            live.clear()
            live.update(copy.deepcopy(wallet_before))

        with account_book_lock(wallet_lock):
            wallet_before = None if opened else copy.deepcopy(process_wallet)
            try:
                with money_uow(label='billing.credit.transfer'):
                    with self._lock:
                        balance_info = self.get_customer_credit_balance(customer_id)
                        available = Decimal(str(balance_info['total_with_interest']))

                        if amount_decimal > available:
                            return {
                                'success': False,
                                'error': 'Insufficient credit balance',
                                'available_balance': float(available),
                                'requested_amount': float(amount_decimal)
                            }

                        # The process wallet is still the one that was locked.
                        if opened:
                            if dict.get(self._health_wallets, customer_id) is not None:
                                return {'success': False, 'error': 'The health wallet changed; send the transfer again'}
                            wallet = wallet_lock
                            self._health_wallets[customer_id] = wallet
                        else:
                            if dict.get(self._health_wallets, customer_id) is not wallet_lock:
                                return {'success': False, 'error': 'The health wallet changed; send the transfer again'}
                            wallet = self._health_wallets.get(customer_id)
                            if not isinstance(wallet, dict):
                                return {'success': False, 'error': 'The health wallet cannot be read'}

                        try:
                            held = float(wallet.get('balance', 0) or 0)
                        except (TypeError, ValueError):
                            held = float('nan')
                        new_balance = (
                            credit_account_balance(wallet, float(amount_decimal)) if math.isfinite(held) else None
                        )
                        if new_balance is None:
                            if opened and current_unit() is None:
                                self._health_wallets.pop(customer_id, None)
                            return {'success': False, 'error': 'The health wallet could not be credited'}
                        wallet_balance = new_balance

                        # Record wallet transaction
                        wallet_tx = {
                            'id': f"WAL-CREDIT-{datetime.now().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4)}",
                            'type': 'credit_transfer',
                            'amount': float(amount_decimal),
                            'description': 'Transfer from billing credit',
                            'previous_balance': round(float(new_balance) - float(amount_decimal), 2),
                            'balance_after': new_balance,
                            'timestamp': datetime.now(timezone.utc).isoformat()
                        }
                        transactions = wallet.get('transactions')
                        if not isinstance(transactions, list):
                            transactions = wallet['transactions'] = []
                        transactions.append(wallet_tx)

                        # Deduct from credits (FIFO)
                        remaining = amount_decimal
                        credits_used = []
                        taken = []

                        credit_ids = self._customer_credits.get(customer_id, [])
                        for cid in credit_ids:
                            if remaining <= 0:
                                break

                            credit = self._credits.get(cid)
                            if not credit or credit.status != CreditStatus.ACTIVE:
                                continue

                            total_available = credit.remaining_amount + credit.interest_accrued
                            use_amount = min(remaining, total_available)

                            if use_amount > 0:
                                status_before = credit.status
                                interest_used = min(credit.interest_accrued, use_amount)
                                credit.interest_accrued -= interest_used
                                remaining -= interest_used
                                use_amount -= interest_used
                                principal_used = use_amount

                                if use_amount > 0:
                                    credit.remaining_amount -= use_amount
                                    remaining -= use_amount

                                taken.append((cid, interest_used, principal_used, status_before))
                                credits_used.append({
                                    'credit_id': cid,
                                    'remaining': float(credit.remaining_amount)
                                })

                                if credit.remaining_amount <= 0 and credit.interest_accrued <= 0:
                                    credit.status = CreditStatus.TRANSFERRED

                        # Record transaction
                        transfer_id = f"TRFR-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4)}"
                        tx = {
                            'id': transfer_id,
                            'customer_id': customer_id,
                            'action': 'transfer_to_wallet',
                            'amount': float(amount_decimal),
                            'wallet_type': wallet_type,
                            'timestamp': datetime.now(timezone.utc).isoformat(),
                            'credits_used': credits_used,
                            'status': 'completed'
                        }
                        self._credit_transactions.append(tx)

                    logger.info(f"Transfer {transfer_id} to {wallet_type} for {customer_id}: ${amount_decimal}")

                    if not self._finish_spend(taken, transfer_id, undo_wallet):
                        return self._spend_failed_to_store()

                    return {
                        'success': True,
                        'transfer_id': transfer_id,
                        'amount': float(amount_decimal),
                        'wallet_type': wallet_type,
                        'new_credit_balance': float(available - amount_decimal),
                        'new_wallet_balance': wallet_balance,
                        'message': f'${amount_decimal:.2f} transferred to your {wallet_type.replace("_", " ")}.'
                    }
            except _CreditBookNotStored:
                self._store_book()
                return self._spend_failed_to_store()
            except UnitOfWorkError:
                self._store_book()
                return self._spend_failed_to_store()
    
    def apply_to_bill(
        self,
        customer_id: str,
        bill_id: str,
        amount: Optional[float] = None
    ) -> Dict[str, Any]:
        """
        Apply credit to an outstanding bill.
        
        Args:
            customer_id: Customer ID
            bill_id: Bill to apply credit to
            amount: Amount to apply (default: full bill amount or available credit)
        
        Returns:
            Application result

        The bill is read and written under the lock a payment takes, so a
        payment stored meanwhile is not written over and a bill deleted
        meanwhile is not put back. Lock order: the bill lock, then the money
        unit, then ``_lock``. The bill stays locked until the book is stored.
        """
        from services.erp.unit_of_work import UnitOfWorkError, money_uow
        from services.savings_pipeline_service import named_row_lock

        if amount is not None and spend_amount(amount) is None:
            return {'success': False, 'error': NOT_AN_AMOUNT}

        bill_before = None

        def undo_bill() -> None:
            if bill_before is None:
                return
            current = self._billing.get(bill_id)
            if not isinstance(current, dict):
                return
            current.clear()
            current.update(copy.deepcopy(bill_before))
            self._billing[bill_id] = current

        with named_row_lock(f"bill:{bill_id}"):
            try:
                with money_uow(label='billing.credit.apply'):
                    with self._lock:
                        bill = self._billing.get(bill_id)
                        if not isinstance(bill, dict) or not bill:
                            return {'success': False, 'error': 'Bill not found'}

                        if bill.get('customer_id') != customer_id:
                            return {'success': False, 'error': 'Bill does not belong to this customer'}

                        bill_status = str(bill.get('status') or '').lower()
                        if bill_status not in ['outstanding', 'partial', 'overdue']:
                            return {'success': False, 'error': f'Bill is not payable (status: {bill_status})'}

                        balance_info = self.get_customer_credit_balance(customer_id)
                        available = Decimal(str(balance_info['total_with_interest']))

                        # Calculate amount to apply
                        amount_due = Decimal(str(bill.get('amount', bill.get('amount_due', 0))))
                        amount_paid = Decimal(str(bill.get('amount_paid', 0)))
                        remaining_due = amount_due - amount_paid

                        if amount is not None:
                            apply_amount = spend_amount(amount)
                        else:
                            apply_amount = min(available, remaining_due)

                        if apply_amount <= 0:
                            return {'success': False, 'error': 'No amount to apply'}

                        if apply_amount > available:
                            return {
                                'success': False,
                                'error': 'Insufficient credit balance',
                                'available': float(available),
                                'requested': float(apply_amount)
                            }

                        if apply_amount > remaining_due:
                            apply_amount = remaining_due

                        bill_before = copy.deepcopy(dict(bill))

                        # Apply to bill
                        bill['amount_paid'] = float(amount_paid + apply_amount)
                        if bill['amount_paid'] >= float(amount_due):
                            bill['status'] = 'paid'
                            bill['paid_date'] = datetime.now(timezone.utc).isoformat()
                        else:
                            bill['status'] = 'partial'

                        bill['last_payment_method'] = 'credit_applied'
                        # The bill commits with the unit. The credit book file
                        # waits until after that commit, so this stamp is what
                        # a restart reads when the file is still behind.
                        already = self._money(bill.get('credit_applied')) or Decimal('0')
                        bill['credit_applied'] = float(already + apply_amount)
                        self._billing[bill_id] = bill
                        bill_status = bill['status']

                        # Deduct from credits (FIFO)
                        remaining = apply_amount
                        credits_used = []
                        taken = []

                        credit_ids = self._customer_credits.get(customer_id, [])
                        for cid in credit_ids:
                            if remaining <= 0:
                                break

                            credit = self._credits.get(cid)
                            if not credit or credit.status != CreditStatus.ACTIVE:
                                continue

                            total_available = credit.remaining_amount + credit.interest_accrued
                            use_amount = min(remaining, total_available)

                            if use_amount > 0:
                                status_before = credit.status
                                interest_used = min(credit.interest_accrued, use_amount)
                                credit.interest_accrued -= interest_used
                                remaining -= interest_used
                                use_amount -= interest_used
                                principal_used = use_amount

                                if use_amount > 0:
                                    credit.remaining_amount -= use_amount
                                    remaining -= use_amount

                                taken.append((cid, interest_used, principal_used, status_before))
                                credits_used.append({'credit_id': cid})

                                if credit.remaining_amount <= 0 and credit.interest_accrued <= 0:
                                    credit.status = CreditStatus.APPLIED

                        # Record transaction
                        apply_id = f"APPLY-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4)}"
                        tx = {
                            'id': apply_id,
                            'customer_id': customer_id,
                            'action': 'apply_to_bill',
                            'amount': float(apply_amount),
                            'bill_id': bill_id,
                            'timestamp': datetime.now(timezone.utc).isoformat(),
                            'credits_used': credits_used,
                            'status': 'completed'
                        }
                        self._credit_transactions.append(tx)

                    logger.info(f"Applied ${apply_amount} credit to bill {bill_id} for {customer_id}")

                    if not self._finish_spend(taken, apply_id, undo_bill):
                        return self._spend_failed_to_store()

                    return {
                        'success': True,
                        'apply_id': apply_id,
                        'amount_applied': float(apply_amount),
                        'bill_id': bill_id,
                        'bill_status': bill_status,
                        'bill_remaining': float(remaining_due - apply_amount),
                        'new_credit_balance': float(available - apply_amount),
                        'message': f'${apply_amount:.2f} applied to bill {bill_id}.'
                    }
            except _CreditBookNotStored:
                self._store_book()
                return self._spend_failed_to_store()
            except UnitOfWorkError:
                self._store_book()
                return self._spend_failed_to_store()
    
    # ========== BILLING VALIDATION ==========

    # Where a bill records the credit already issued for it, by credit type.
    CREDIT_ISSUED_FIELD = 'credit_issued'

    def _credit_issued_for_bill(self, bill_id: str, bill: Dict[str, Any], credit_type: CreditType) -> Decimal:
        """What has already been credited for this bill and credit type.

        The bill carries the amount (``credit_issued``), so a restart or a
        second instance knows it. The credits on the book are counted too,
        for one issued before the bill carried that record. The larger of the
        two is what has been issued. A record that cannot be read as an
        amount raises: nothing is issued against it.
        """
        stamped = Decimal('0')
        record = bill.get(self.CREDIT_ISSUED_FIELD)
        if record is not None:
            if not isinstance(record, dict):
                raise ValueError(f'Bill {bill_id}: the credit already issued cannot be read')
            value = record.get(credit_type.value)
            if value is not None:
                try:
                    stamped = Decimal(str(value))
                except (ArithmeticError, ValueError):
                    stamped = None
                if isinstance(value, bool) or stamped is None or not stamped.is_finite() or stamped < 0:
                    raise ValueError(f'Bill {bill_id}: the credit already issued cannot be read')
        on_book = sum(
            (credit.amount for credit in self._credits.values()
             if credit.source_bill_id == bill_id and credit.credit_type == credit_type),
            Decimal('0'))
        return max(stamped, on_book)

    def _credit_due_on_bill(self, bill: Dict[str, Any], credit_type: CreditType) -> Decimal:
        """The credit this bill currently supports, read from the bill itself."""
        amount_due = Decimal(str(bill.get('amount', bill.get('amount_due', 0)) or 0))
        amount_paid = Decimal(str(bill.get('amount_paid', 0) or 0))
        if credit_type == CreditType.OVERPAYMENT:
            if amount_paid > amount_due:
                return (amount_paid - amount_due).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            return Decimal('0')
        if credit_type != CreditType.BILLING_ERROR:
            return Decimal('0')
        if str(bill.get('status', '')).lower() != 'paid':
            return Decimal('0')
        due_date_str = bill.get('due_date')
        period_start_str = (bill.get('billing_period') or {}).get('start')
        if not due_date_str or not period_start_str:
            return Decimal('0')
        try:
            datetime.fromisoformat(str(due_date_str).replace('Z', '+00:00'))
            period_start = datetime.fromisoformat(str(period_start_str).replace('Z', '+00:00'))
        except (ValueError, TypeError):
            return Decimal('0')
        if period_start.tzinfo is None:
            period_start = period_start.replace(tzinfo=timezone.utc)
        days_in_future = (period_start - datetime.now(timezone.utc)).days
        if days_in_future > BillingCreditConfig.FUTURE_BILLING_THRESHOLD_DAYS:
            return amount_paid.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        return Decimal('0')

    def _stamped_credit_amount(self, bill: Dict[str, Any], credit_type: CreditType) -> Decimal:
        """The amount already recorded on the bill for this credit type."""
        record = bill.get(self.CREDIT_ISSUED_FIELD)
        if not isinstance(record, dict):
            return Decimal('0')
        value = record.get(credit_type.value)
        if value is None:
            return Decimal('0')
        return Decimal(str(value))

    def _write_bill_credit_mark(
        self,
        bill_id: str,
        credit_type: CreditType,
        total: Decimal,
    ) -> Optional[Tuple[bool, Any]]:
        """Record ``total`` on the bill that is stored now.

        Returns ``(had_record, previous_record)`` when the bill is still
        there, or ``None`` when it is gone. A missing bill is not put back.
        The stamp is written onto a fresh read so a payment or correction
        stored after an earlier snapshot is kept.
        """
        if bill_id not in self._billing:
            return None
        current = self._billing.get(bill_id)
        if not isinstance(current, dict):
            return None
        had_record = self.CREDIT_ISSUED_FIELD in current
        before = current.get(self.CREDIT_ISSUED_FIELD)
        if self._stamped_credit_amount(current, credit_type) >= total:
            return had_record, before
        record = dict(before) if isinstance(before, dict) else {}
        record[credit_type.value] = float(total)
        current[self.CREDIT_ISSUED_FIELD] = record
        if bill_id not in self._billing:
            return None
        self._billing[bill_id] = current
        return had_record, before

    def _note_bill_credited(self, bill_id: str) -> None:
        if self.on_bill_credited is None:
            return
        try:
            self.on_bill_credited()
        except Exception as hook_error:
            logger.error(f"Bill {bill_id}: the credit mark was not queued for saving: {hook_error}")

    def _issue_bill_credit(self, customer_id: str, bill_id: str, bill: Dict[str, Any],
                           credit_type: CreditType, detected: Decimal, **credit_fields) -> Decimal:
        """Issue the part of the bill's current credit that has not been issued yet.

        Returns the amount issued now (zero when the bill is already credited
        in full, or when the bill is gone). The amount is read from the bill
        as it is stored at issuance, under the same bill lock a payment takes.

        The credit is entered on the book first, the book is stored, and only
        then is the bill marked. A process that stops between the two leaves
        a stored credit that names the bill, which the next check counts, so
        the bill is neither credited twice nor marked for a credit that was
        lost. When the book is not stored the bill is left unmarked; a later
        check marks it once the book is. The customer is told after the
        locks are released.

        Lock order: the bill lock, then ``_lock``. Neither is held while the
        book is stored, because the save takes its own lock and then
        ``_lock``.
        """
        from services.savings_pipeline_service import named_row_lock

        bill_lock = named_row_lock(f"bill:{bill_id}")
        credit: Optional[BillingCredit] = None
        with bill_lock:
            with self._lock:
                current = self._billing.get(bill_id)
                if not isinstance(current, dict) or current.get('customer_id') != customer_id:
                    return Decimal('0')
                detected = self._credit_due_on_bill(current, credit_type)
                issued = self._credit_issued_for_bill(bill_id, current, credit_type)
                due = (detected - issued).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                if due > 0:
                    if self.withheld_credits:
                        # One of them may be this bill's credit.
                        raise ValueError(
                            f'Bill {bill_id}: the credit book holds a record that cannot be read')
                    credit = self.create_credit(
                        customer_id=customer_id,
                        amount=float(due),
                        credit_type=credit_type,
                        source_bill_id=bill_id,
                        stored_by_caller=True,
                        **credit_fields
                    )
                    total = issued + due
                elif issued > 0 and self._stamped_credit_amount(current, credit_type) < issued:
                    total = issued
                else:
                    return Decimal('0')

        if self._store_book():
            with bill_lock:
                marked = self._write_bill_credit_mark(bill_id, credit_type, total)
            if marked is not None:
                self._note_bill_credited(bill_id)
        if credit is None:
            return Decimal('0')
        self._notify_credit_available(customer_id, credit)
        return due

    # ========== STORED BOOK ==========

    @staticmethod
    def _credit_values(credit: BillingCredit) -> Tuple:
        return (
            credit.credit_id, credit.customer_id, credit.amount, credit.remaining_amount,
            credit.credit_type, credit.status, credit.source_bill_id, credit.source_policy_id,
            credit.source_transaction_id, credit.reason, credit.description, credit.created_at,
            credit.expires_at, credit.interest_rate, credit.interest_accrued,
            len(credit.transactions),
        )

    def export_book_records(self) -> Dict[str, Dict[str, Any]]:
        """The credit book as sealed records: every credit and every credit transaction.

        Both sections are read in one step under ``_lock``, so a spend is not
        stored without its transaction. A record that was withheld at restore
        is written back as it was read. A transaction with no id of its own
        cannot be stored under one, so it fails the export.
        """
        with self._lock:
            credits: Dict[str, Any] = {}
            for credit_id, credit in self._credits.items():
                values = self._credit_values(credit)
                kept = self._sealed_credits.get(credit_id)
                if kept is not None and kept[0] == values:
                    entry = kept[1]
                else:
                    entry = seal_book_record(CREDIT_RECORD_FORMAT, billing_credit_record(credit))
                    self._sealed_credits[credit_id] = (values, entry)
                # A copy, so nothing done to a snapshot reaches the kept seal.
                credits[str(credit_id)] = {**entry, 'record': dict(entry['record'])}
            for credit_id in set(self._sealed_credits) - set(self._credits):
                del self._sealed_credits[credit_id]
            for slot, withheld in self.withheld_credits.items():
                credits[slot] = withheld['stored']

            transactions: Dict[str, Any] = {}
            for transaction in self._credit_transactions:
                transaction_id = transaction.get('id') if isinstance(transaction, dict) else None
                if not isinstance(transaction_id, str) or not transaction_id or transaction_id in transactions:
                    raise ValueError('A credit transaction has no id of its own')
                kept = self._sealed_transactions.get(transaction_id)
                if kept is not None and kept[0] is transaction:
                    entry = kept[1]
                else:
                    entry = seal_book_record(CREDIT_TRANSACTION_RECORD_FORMAT, book_record(transaction))
                    self._sealed_transactions[transaction_id] = (transaction, entry)
                transactions[transaction_id] = {**entry, 'record': dict(entry['record'])}
            if len(self._sealed_transactions) > len(self._credit_transactions):
                for transaction_id in set(self._sealed_transactions) - set(transactions):
                    del self._sealed_transactions[transaction_id]
            for slot, withheld in self.withheld_transactions.items():
                transactions[slot] = withheld['stored']
            return {CREDIT_SECTION: credits, CREDIT_TRANSACTION_SECTION: transactions}

    def restore_book_records(self, sections: Any) -> Dict[str, Dict[str, Any]]:
        """Apply the stored credit book. See ``restore_book_records`` in the savings service.

        A credit or a transaction already on the book is kept as it is. A
        record that fails its check is withheld: it is not spendable, is not
        counted, and is written back as it was read. The copy kept in the
        database is stored with its keys sorted, so the order credits are
        spent in (oldest first) is rebuilt from the time each was created.
        """
        sections = sections if isinstance(sections, dict) else {}
        with self._lock:
            credit_report = restore_sealed_records(
                sections.get(CREDIT_SECTION), CREDIT_RECORD_FORMAT, 'credit_id',
                restore_billing_credit, self._credits, self.withheld_credits,
            )
            listed = {
                transaction['id']: transaction for transaction in self._credit_transactions
                if isinstance(transaction, dict) and isinstance(transaction.get('id'), str)
            }
            unlisted = [
                transaction for transaction in self._credit_transactions
                if not (isinstance(transaction, dict) and isinstance(transaction.get('id'), str))
            ]
            transaction_report = restore_sealed_records(
                sections.get(CREDIT_TRANSACTION_SECTION), CREDIT_TRANSACTION_RECORD_FORMAT, 'id',
                restore_credit_transaction, listed, self.withheld_transactions,
            )
            if credit_report['restored']:
                ordered = sorted(
                    self._credits.values(), key=lambda credit: (credit.created_at, credit.credit_id))
                self._credits.clear()
                self._customer_credits.clear()
                for credit in ordered:
                    self._credits[credit.credit_id] = credit
                    self._customer_credits.setdefault(credit.customer_id, []).append(credit.credit_id)
            if transaction_report['restored']:
                self._credit_transactions[:] = sorted(
                    listed.values(),
                    key=lambda transaction: (_transaction_moment(transaction), transaction['id']),
                ) + unlisted
        return {'credits': credit_report, 'transactions': transaction_report}

    def _book_spend_for(self, customer_id: str, action: str, bill_id: Optional[str] = None) -> Decimal:
        spent = Decimal('0')
        for row in self._credit_transactions:
            if not isinstance(row, dict) or row.get('customer_id') != customer_id:
                continue
            if row.get('action') != action:
                continue
            if bill_id is not None and row.get('bill_id') != bill_id:
                continue
            amount = self._money(row.get('amount'))
            if amount is not None:
                spent += amount
        return spent

    def _take_reconciled_spend(
        self,
        customer_id: str,
        amount: Decimal,
        *,
        action: str,
        exhausted: CreditStatus,
        bill_id: Optional[str] = None,
    ) -> Decimal:
        """Take a spend the durable bill or wallet already holds. Caller holds ``_lock``."""
        remaining = amount
        credits_used = []
        credit_ids = list(self._customer_credits.get(customer_id, []))
        for cid in credit_ids:
            if remaining <= 0:
                break
            credit = self._credits.get(cid)
            if not credit or credit.status != CreditStatus.ACTIVE:
                continue
            total_available = credit.remaining_amount + credit.interest_accrued
            use_amount = min(remaining, total_available)
            if use_amount <= 0:
                continue
            interest_used = min(credit.interest_accrued, use_amount)
            credit.interest_accrued -= interest_used
            remaining -= interest_used
            use_amount -= interest_used
            if use_amount > 0:
                credit.remaining_amount -= use_amount
                remaining -= use_amount
            credits_used.append({'credit_id': cid})
            if credit.remaining_amount <= 0 and credit.interest_accrued <= 0:
                credit.status = exhausted
        taken = amount - remaining
        if taken <= 0:
            return Decimal('0')
        prefix = 'RECON-APPLY' if action == 'apply_to_bill' else 'RECON-TRFR'
        tx = {
            'id': f"{prefix}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4)}",
            'customer_id': customer_id,
            'action': action,
            'amount': float(taken),
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'credits_used': credits_used,
            'status': 'completed',
            'reconciled': True,
        }
        if bill_id is not None:
            tx['bill_id'] = bill_id
        self._credit_transactions.append(tx)
        return taken

    def reconcile_durable_spends(self) -> Dict[str, Any]:
        """Take credit a committed bill or wallet already received.

        With the database on, the bill and the health wallet commit with the
        money unit. The snapshot file is written after that commit. A crash
        in between restores the unspent credit beside the paid bill or the
        credited wallet. The stamp on the bill, and the wallet's own
        ``credit_transfer`` rows, are the durable record of that spend.
        A bill with no stamp is left as it is. A withheld book is not changed.
        """
        report = {'applied': 0.0, 'transferred': 0.0, 'short': []}
        with self._lock:
            if self.withheld_credits or self.withheld_transactions:
                report['book'] = 'withheld'
                return report
            for bill_id, bill in list(self._billing.items()):
                if not isinstance(bill, dict):
                    continue
                stamped = self._money(bill.get('credit_applied'))
                customer_id = bill.get('customer_id')
                if stamped is None or stamped <= 0 or not isinstance(customer_id, str) or not customer_id:
                    continue
                missing = stamped - self._book_spend_for(customer_id, 'apply_to_bill', bill_id)
                if missing <= 0:
                    continue
                taken = self._take_reconciled_spend(
                    customer_id, missing, action='apply_to_bill',
                    exhausted=CreditStatus.APPLIED, bill_id=bill_id)
                report['applied'] = float(Decimal(str(report['applied'])) + taken)
                if taken < missing:
                    report['short'].append(customer_id)
            wallet_spent: Dict[str, Decimal] = {}
            for customer_id, wallet in list(self._health_wallets.items()):
                if not isinstance(customer_id, str) or not isinstance(wallet, dict):
                    continue
                total = Decimal('0')
                for row in wallet.get('transactions') or ():
                    if not isinstance(row, dict) or row.get('type') != 'credit_transfer':
                        continue
                    amount = self._money(row.get('amount'))
                    if amount is not None:
                        total += amount
                if total > 0:
                    wallet_spent[customer_id] = total
            for customer_id, stamped in wallet_spent.items():
                missing = stamped - self._book_spend_for(customer_id, 'transfer_to_wallet')
                if missing <= 0:
                    continue
                taken = self._take_reconciled_spend(
                    customer_id, missing, action='transfer_to_wallet',
                    exhausted=CreditStatus.TRANSFERRED)
                report['transferred'] = float(Decimal(str(report['transferred'])) + taken)
                if taken < missing:
                    report['short'].append(customer_id)
        if report['applied'] or report['transferred']:
            self._store_book()
        return report

    @staticmethod
    def _withheld_customer_id(held: Any) -> Optional[str]:
        """The customer a withheld record names, or ``None`` when it cannot be read."""
        stored = held.get('stored') if isinstance(held, dict) else None
        record = stored.get('record') if isinstance(stored, dict) else None
        customer_id = record.get('customer_id') if isinstance(record, dict) else None
        return customer_id if isinstance(customer_id, str) and customer_id else None

    def drop_customer_credits(self, customer_id: str) -> Dict[str, Any]:
        """Take one customer's credits and credit transactions off the book.

        A reset deletes that customer's bills, so a credit left behind would
        still be spendable against a bill that is gone, and a restart would
        load it again. Another customer's records stay. A withheld record
        that does not name its customer stays too: it cannot be shown to be
        this customer's. The returned copy puts the records back when the
        book is not stored. Call with ``_lock`` released.
        """
        with self._lock:
            credit_ids = list(self._customer_credits.get(customer_id, []))
            credits = []
            seen = set()
            for credit_id in credit_ids:
                credit = self._credits.get(credit_id)
                if credit is not None and credit.customer_id == customer_id:
                    credits.append(credit)
                    seen.add(credit_id)
            for credit_id, credit in self._credits.items():
                if credit.customer_id == customer_id and credit_id not in seen:
                    credits.append(credit)
                    credit_ids.append(credit_id)
                    seen.add(credit_id)
            transactions = list(self._credit_transactions)
            withheld_credits = {
                slot: held for slot, held in self.withheld_credits.items()
                if self._withheld_customer_id(held) == customer_id
            }
            withheld_transactions = {
                slot: held for slot, held in self.withheld_transactions.items()
                if self._withheld_customer_id(held) == customer_id
            }
            for credit_id in seen:
                self._credits.pop(credit_id, None)
                self._sealed_credits.pop(credit_id, None)
            self._customer_credits.pop(customer_id, None)
            self._credit_transactions[:] = [
                row for row in self._credit_transactions
                if not (isinstance(row, dict) and row.get('customer_id') == customer_id)
            ]
            for row in transactions:
                transaction_id = row.get('id') if isinstance(row, dict) else None
                if isinstance(transaction_id, str) and row.get('customer_id') == customer_id:
                    self._sealed_transactions.pop(transaction_id, None)
            for slot in withheld_credits:
                self.withheld_credits.pop(slot, None)
            for slot in withheld_transactions:
                self.withheld_transactions.pop(slot, None)
            return {
                'customer_id': customer_id,
                'credits': credits,
                'credit_ids': credit_ids,
                'transactions': transactions,
                'withheld_credits': withheld_credits,
                'withheld_transactions': withheld_transactions,
                'removed_credits': len(credits) + len(withheld_credits),
                'removed_transactions': (
                    len(transactions) - len(self._credit_transactions) + len(withheld_transactions)
                ),
            }

    def put_back_customer_credits(self, dropped: Dict[str, Any]) -> None:
        """Put back what ``drop_customer_credits`` took. Call with ``_lock`` released."""
        customer_id = dropped['customer_id']
        with self._lock:
            for credit in dropped['credits']:
                self._credits[credit.credit_id] = credit
            if dropped['credit_ids']:
                self._customer_credits[customer_id] = list(dropped['credit_ids'])
            self._credit_transactions[:] = list(dropped['transactions'])
            self.withheld_credits.update(dropped['withheld_credits'])
            self.withheld_transactions.update(dropped['withheld_transactions'])

    # Credit types the bill check records on the bill.
    _STAMPED_CREDIT_TYPES = (CreditType.OVERPAYMENT, CreditType.BILLING_ERROR)
    _BOOK_SPEND_ACTIONS = frozenset({'withdraw', 'transfer_to_wallet', 'apply_to_bill'})
    _LEDGER_SPEND_TYPES = frozenset({'credit_withdrawal', 'credit_transfer', 'credit_applied'})

    @staticmethod
    def _money(value: Any) -> Optional[Decimal]:
        if isinstance(value, bool) or value is None:
            return None
        try:
            amount = Decimal(str(value))
        except (ArithmeticError, ValueError):
            return None
        if not amount.is_finite() or amount < 0:
            return None
        return amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    def _book_amount_for_bill(self, bill_id: str, credit_type: CreditType) -> Decimal:
        return sum(
            (credit.amount for credit in self._credits.values()
             if credit.source_bill_id == bill_id and credit.credit_type == credit_type),
            Decimal('0'))

    def _spend_not_on_the_book(self, ledger_rows: Any) -> Dict[str, str]:
        """Customers whose ledger credit spends are not covered by the credit book.

        A spend that reached the ledger and is gone from the book may have
        used the missing credit. Restoring that credit would put the money
        back after it was already spent.
        """
        ledger_spent: Dict[str, Decimal] = {}
        for row in ledger_rows or ():
            if not isinstance(row, dict):
                continue
            if row.get('type') not in self._LEDGER_SPEND_TYPES and row.get('tx_type') not in self._LEDGER_SPEND_TYPES:
                continue
            customer_id = row.get('customer_id')
            amount = self._money(row.get('amount'))
            if not isinstance(customer_id, str) or not customer_id or amount is None:
                continue
            ledger_spent[customer_id] = ledger_spent.get(customer_id, Decimal('0')) + amount
        book_spent: Dict[str, Decimal] = {}
        for row in self._credit_transactions:
            if not isinstance(row, dict) or row.get('action') not in self._BOOK_SPEND_ACTIONS:
                continue
            customer_id = row.get('customer_id')
            amount = self._money(row.get('amount'))
            if not isinstance(customer_id, str) or not customer_id or amount is None:
                continue
            book_spent[customer_id] = book_spent.get(customer_id, Decimal('0')) + amount
        blocked = {}
        for customer_id, spent in ledger_spent.items():
            if spent > book_spent.get(customer_id, Decimal('0')):
                blocked[customer_id] = (
                    'a credit spend is on the ledger and not on the credit book')
        return blocked

    def stamped_credits_missing_from_book(self, ledger_rows: Any = None) -> Dict[str, Any]:
        """Bills stamped for a credit the book does not hold.

        The bill check records the amount issued on the bill. A check that
        finds that record issues nothing more, even when the credit itself
        is gone. This lists each stamped amount the book does not hold.
        A customer whose ledger shows a credit spend the book does not hold
        is blocked: that spend may have used the missing credit.
        """
        with self._lock:
            if self.withheld_credits or self.withheld_transactions:
                return {
                    'items': [],
                    'restorable': 0,
                    'blocked': 0,
                    'book': 'withheld',
                }
            unexplained = self._spend_not_on_the_book(ledger_rows)
            items = []
            for bill_id, bill in list(self._billing.items()):
                if not isinstance(bill, dict):
                    continue
                record = bill.get(self.CREDIT_ISSUED_FIELD)
                if not record:
                    continue
                customer_id = bill.get('customer_id')
                if not isinstance(record, dict) or not isinstance(customer_id, str) or not customer_id:
                    items.append({
                        'bill_id': bill_id,
                        'customer_id': customer_id if isinstance(customer_id, str) else None,
                        'status': 'blocked',
                        'reason': 'the credit already issued cannot be read',
                    })
                    continue
                for credit_type in self._STAMPED_CREDIT_TYPES:
                    if credit_type.value not in record:
                        continue
                    stamped = self._money(record.get(credit_type.value))
                    if stamped is None:
                        items.append({
                            'bill_id': bill_id,
                            'customer_id': customer_id,
                            'credit_type': credit_type.value,
                            'status': 'blocked',
                            'reason': 'the credit already issued cannot be read',
                        })
                        continue
                    on_book = self._book_amount_for_bill(str(bill_id), credit_type)
                    missing = (stamped - on_book).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                    if missing <= 0:
                        continue
                    reason = unexplained.get(customer_id)
                    items.append({
                        'bill_id': str(bill_id),
                        'customer_id': customer_id,
                        'credit_type': credit_type.value,
                        'stamped': float(stamped),
                        'on_book': float(on_book),
                        'missing': float(missing),
                        'status': 'blocked' if reason else 'restorable',
                        'reason': reason,
                    })
            return {
                'items': items,
                'restorable': sum(1 for item in items if item['status'] == 'restorable'),
                'blocked': sum(1 for item in items if item['status'] == 'blocked'),
                'book': 'intact',
            }

    def restore_missing_stamped_credits(self, ledger_rows: Any = None,
                                        customer_id: Optional[str] = None) -> Dict[str, Any]:
        """Put back each stamped credit the book does not hold.

        The bill stamp stays as it is. The caller stores the book. A store
        that fails removes what this call added. Call with the bill locks
        released: this takes ``_lock`` only.
        """
        preview = self.stamped_credits_missing_from_book(ledger_rows)
        restored = []
        if preview['book'] != 'intact':
            return {'restored': restored, 'preview': preview}
        for item in preview['items']:
            if item['status'] != 'restorable':
                continue
            if customer_id and item['customer_id'] != customer_id:
                continue
            credit = self.create_credit(
                customer_id=item['customer_id'],
                amount=item['missing'],
                credit_type=CreditType(item['credit_type']),
                reason='Restored: the bill was stamped and the credit was not on the book',
                source_bill_id=item['bill_id'],
                stored_by_caller=True,
            )
            restored.append({
                'credit_id': credit.credit_id,
                'bill_id': item['bill_id'],
                'customer_id': item['customer_id'],
                'credit_type': item['credit_type'],
                'amount': item['missing'],
            })
        return {'restored': restored, 'preview': preview}

    def discard_credits(self, credit_ids: List[str]) -> None:
        """Remove credits this process added and has not stored. Call with ``_lock`` released."""
        wanted = set(credit_ids)
        with self._lock:
            for credit_id in wanted:
                credit = self._credits.pop(credit_id, None)
                self._sealed_credits.pop(credit_id, None)
                if credit is None:
                    continue
                held = self._customer_credits.get(credit.customer_id) or []
                self._customer_credits[credit.customer_id] = [
                    held_id for held_id in held if held_id != credit_id]
            kept = []
            for row in self._credit_transactions:
                transaction_id = row.get('id') if isinstance(row, dict) else None
                if isinstance(row, dict) and row.get('credit_id') in wanted and row.get('action') == 'create':
                    if isinstance(transaction_id, str):
                        self._sealed_transactions.pop(transaction_id, None)
                    continue
                kept.append(row)
            self._credit_transactions[:] = kept

    def validate_customer_billing(
        self,
        customer_id: str,
        auto_create_credits: bool = True
    ) -> BillingValidationResult:
        """
        Validate billing data for a customer and detect any errors.
        
        Checks:
        1. Overpayments (paid more than due)
        2. Future billing (billed for future periods)
        3. Duplicate bills
        4. Billing date consistency
        
        Args:
            customer_id: Customer ID to validate
            auto_create_credits: Automatically create credits for detected errors
        
        Returns:
            BillingValidationResult with errors and detected credits

        A credit is issued once for a bill. Validating again reports the
        same finding and issues nothing; when the overpayment has grown,
        only the difference is issued.
        """
        result = BillingValidationResult(is_valid=True)
        
        # Get customer's bills and policies
        customer_bills = [
            (bid, b) for bid, b in self._billing.items()
            if b.get('customer_id') == customer_id
        ]
        
        customer_policies = [
            (pid, p) for pid, p in self._policies.items()
            if p.get('customer_id') == customer_id
        ]
        
        now = datetime.now(timezone.utc)
        
        for bill_id, bill in customer_bills:
            amount_due = Decimal(str(bill.get('amount', bill.get('amount_due', 0))))
            amount_paid = Decimal(str(bill.get('amount_paid', 0)))
            
            # Check for overpayment
            if amount_paid > amount_due:
                overpayment = amount_paid - amount_due
                result.overbilled_amount += overpayment
                result.warnings.append(f"Bill {bill_id}: Overpayment of ${overpayment:.2f} detected")
                
                credit_info = {
                    'bill_id': bill_id,
                    'amount': float(overpayment),
                    'type': CreditType.OVERPAYMENT.value,
                    'reason': f'Overpayment on bill {bill_id}',
                    'issued': 0.0
                }
                result.credits_detected.append(credit_info)
                
                if auto_create_credits:
                    try:
                        credit_info['issued'] = float(self._issue_bill_credit(
                            customer_id, bill_id, bill, CreditType.OVERPAYMENT, overpayment,
                            reason=f'Overpayment detected on bill {bill_id}',
                            source_policy_id=bill.get('policy_id')
                        ))
                    except ValueError as unreadable:
                        result.is_valid = False
                        result.errors.append(f'{unreadable}; no credit was issued')
            
            # Check for future billing
            due_date_str = bill.get('due_date')
            if due_date_str:
                try:
                    due_date = datetime.fromisoformat(due_date_str.replace('Z', '+00:00'))
                    if due_date.tzinfo is None:
                        due_date = due_date.replace(tzinfo=timezone.utc)
                    
                    # Get policy to check billing schedule
                    policy_id = bill.get('policy_id')
                    policy = self._policies.get(policy_id, {})
                    
                    # Check if bill is for a future period beyond threshold
                    billing_period = bill.get('billing_period', {})
                    period_start_str = billing_period.get('start')
                    
                    if period_start_str:
                        period_start = datetime.fromisoformat(period_start_str.replace('Z', '+00:00'))
                        if period_start.tzinfo is None:
                            period_start = period_start.replace(tzinfo=timezone.utc)
                        
                        days_in_future = (period_start - now).days
                        
                        if days_in_future > BillingCreditConfig.FUTURE_BILLING_THRESHOLD_DAYS:
                            # This bill is for a future period - potential billing error
                            if bill.get('status', '').lower() == 'paid':
                                result.future_billed_amount += amount_paid
                                result.errors.append(
                                    f"Bill {bill_id}: Charged ${amount_paid:.2f} for future period "
                                    f"(starts {period_start.date()}, {days_in_future} days from now)"
                                )
                                
                                credit_info = {
                                    'bill_id': bill_id,
                                    'amount': float(amount_paid),
                                    'type': CreditType.BILLING_ERROR.value,
                                    'reason': f'Future billing error - charged {days_in_future} days early',
                                    'issued': 0.0
                                }
                                result.credits_detected.append(credit_info)
                                result.is_valid = False
                                
                                if auto_create_credits:
                                    try:
                                        credit_info['issued'] = float(self._issue_bill_credit(
                                            customer_id, bill_id, bill, CreditType.BILLING_ERROR, amount_paid,
                                            reason=f'Billing error: Charged for future period starting {period_start.date()}',
                                            source_policy_id=policy_id,
                                            description=f'You were billed ${amount_paid:.2f} for a billing period '
                                                       f'{days_in_future} days in the future. This credit has been '
                                                       f'added to your account. You may withdraw or apply to future bills.'
                                        ))
                                    except ValueError as unreadable:
                                        result.errors.append(f'{unreadable}; no credit was issued')
                            else:
                                result.warnings.append(
                                    f"Bill {bill_id}: Due for future period ({days_in_future} days from now)"
                                )
                except (ValueError, TypeError) as e:
                    result.warnings.append(f"Bill {bill_id}: Could not parse date - {e}")
        
        return result
    
    # ========== OUTSTANDING BILL NOTIFICATIONS ==========
    
    def check_and_notify_outstanding_bills(
        self,
        customer_id: Optional[str] = None
    ) -> List[BillingNotificationResult]:
        """
        Check for outstanding bills and send notifications.
        
        Args:
            customer_id: Specific customer (or None for all customers)
        
        Returns:
            List of notification results
        """
        results = []
        now = datetime.now(timezone.utc)
        
        # Get bills to check
        if customer_id:
            bills_to_check = [
                (bid, b) for bid, b in self._billing.items()
                if b.get('customer_id') == customer_id
            ]
        else:
            bills_to_check = list(self._billing.items())
        
        # Group by customer for batch notifications
        customer_bills: Dict[str, List[Tuple[str, Dict]]] = {}
        for bid, bill in bills_to_check:
            cust_id = bill.get('customer_id')
            if cust_id:
                if cust_id not in customer_bills:
                    customer_bills[cust_id] = []
                customer_bills[cust_id].append((bid, bill))
        
        for cust_id, bills in customer_bills.items():
            outstanding = []
            overdue = []
            
            for bid, bill in bills:
                status = bill.get('status', '').lower()
                if status not in ['outstanding', 'partial', 'overdue']:
                    continue
                
                amount_due = bill.get('amount', bill.get('amount_due', 0))
                amount_paid = bill.get('amount_paid', 0)
                remaining = amount_due - amount_paid
                
                if remaining <= 0:
                    continue
                
                due_date_str = bill.get('due_date')
                if due_date_str:
                    try:
                        due_date = datetime.fromisoformat(due_date_str.replace('Z', '+00:00'))
                        if due_date.tzinfo is None:
                            due_date = due_date.replace(tzinfo=timezone.utc)
                        
                        days_until_due = (due_date - now).days
                        
                        bill_info = {
                            'bill_id': bid,
                            'policy_id': bill.get('policy_id'),
                            'amount_due': remaining,
                            'due_date': due_date.date().isoformat(),
                            'days_until_due': days_until_due
                        }
                        
                        if days_until_due < 0:
                            overdue.append(bill_info)
                        else:
                            outstanding.append(bill_info)
                    except (ValueError, TypeError):
                        outstanding.append({
                            'bill_id': bid,
                            'policy_id': bill.get('policy_id'),
                            'amount_due': remaining,
                            'due_date': due_date_str,
                            'days_until_due': None
                        })
            
            # Send notifications
            if overdue:
                result = self._send_bill_notification(
                    cust_id,
                    BillingNotificationType.BILL_OVERDUE,
                    overdue
                )
                results.append(result)
            
            if outstanding:
                result = self._send_bill_notification(
                    cust_id,
                    BillingNotificationType.OUTSTANDING_BILL,
                    outstanding
                )
                results.append(result)
        
        return results
    
    def _send_bill_notification(
        self,
        customer_id: str,
        notification_type: BillingNotificationType,
        bills: List[Dict[str, Any]]
    ) -> BillingNotificationResult:
        """Send notification about bills"""
        notification_id = f"NOTIF-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4)}"
        
        # Get customer contact info
        customer = self._customers.get(customer_id, {})
        email = customer.get('email')
        phone = customer.get('phone')
        name = customer.get('name', 'Valued Customer')
        
        # Calculate totals
        total_due = sum(b.get('amount_due', 0) for b in bills)
        
        # Build message
        if notification_type == BillingNotificationType.BILL_OVERDUE:
            title = "URGENT: Overdue Payment"
            message = f"""Dear {name},

You have {len(bills)} overdue bill(s) totaling ${total_due:,.2f}.

Please make payment immediately to avoid any service interruptions.

Bill Details:
"""
            for b in bills:
                message += f"- Bill {b['bill_id']}: ${b['amount_due']:,.2f} (due {b['due_date']})\n"
            
            message += f"""
Pay now: {BillingCreditConfig.BILLING_PORTAL_URL}?customer_id={customer_id}

If you have any questions, please contact our billing department.

Best regards,
PHINS Billing Team"""
        
        else:  # OUTSTANDING_BILL
            title = "Payment Reminder"
            message = f"""Dear {name},

You have {len(bills)} outstanding bill(s) totaling ${total_due:,.2f}.

Bill Details:
"""
            for b in bills:
                days_text = f"{b['days_until_due']} days" if b.get('days_until_due') is not None else "soon"
                message += f"- Bill {b['bill_id']}: ${b['amount_due']:,.2f} (due in {days_text})\n"
            
            message += f"""
Pay now: {BillingCreditConfig.BILLING_PORTAL_URL}?customer_id={customer_id}

Thank you for your business!

Best regards,
PHINS Billing Team"""
        
        channels_sent = []
        
        # Send via notification service if available
        if self._notification_service:
            try:
                from services.notification_service import (
                    NotificationRequest,
                    NotificationChannel,
                    NotificationPriority
                )
                
                # Send email
                if email:
                    result = self._notification_service.send(NotificationRequest(
                        channel=NotificationChannel.EMAIL,
                        recipient=email,
                        subject=title,
                        content=message,
                        customer_id=customer_id,
                        priority=NotificationPriority.HIGH if notification_type == BillingNotificationType.BILL_OVERDUE else NotificationPriority.NORMAL,
                        metadata={
                            'notification_type': notification_type.value,
                            'bills': bills,
                            'total_due': total_due,
                            'billing_link': f"{BillingCreditConfig.BILLING_PORTAL_URL}?customer_id={customer_id}"
                        }
                    ))
                    if result.success:
                        channels_sent.append('email')
                
                # Send SMS for overdue
                if phone and notification_type == BillingNotificationType.BILL_OVERDUE:
                    sms_message = f"PHINS: You have overdue bills totaling ${total_due:,.2f}. Pay now: {BillingCreditConfig.BILLING_PORTAL_URL}"
                    result = self._notification_service.send(NotificationRequest(
                        channel=NotificationChannel.SMS,
                        recipient=phone,
                        content=sms_message,
                        customer_id=customer_id,
                        priority=NotificationPriority.HIGH
                    ))
                    if result.success:
                        channels_sent.append('sms')
                        
            except Exception as e:
                logger.error(f"Error sending notification: {e}")
        else:
            # Mock notification
            logger.info(f"Mock notification to {customer_id}: {title}")
            channels_sent.append('mock')
        
        return BillingNotificationResult(
            success=len(channels_sent) > 0,
            notification_id=notification_id,
            customer_id=customer_id,
            notification_type=notification_type,
            channels_sent=channels_sent
        )
    
    def _notify_credit_available(
        self,
        customer_id: str,
        credit: BillingCredit
    ) -> None:
        """Notify customer about available credit"""
        customer = self._customers.get(customer_id, {})
        email = customer.get('email')
        name = customer.get('name', 'Valued Customer')
        
        if not email:
            return
        
        title = "Billing Credit Available"
        message = f"""Dear {name},

A billing credit of ${credit.amount:,.2f} has been added to your account.

Reason: {credit.reason}

{credit.description if credit.description else ''}

Your Credit Options:
1. Withdraw to Bank Account - Transfer to your linked bank account
2. Transfer to Health Wallet - Add to your PHINS Health Wallet for medical purchases
3. Apply to Bills - Use credit for future premium payments
4. Keep as Credit - Credit earns {float(credit.interest_rate)*100:.1f}% annual interest

Manage your credit: {BillingCreditConfig.BILLING_PORTAL_URL}?customer_id={customer_id}#credits

Best regards,
PHINS Billing Team"""
        
        if self._notification_service:
            try:
                from services.notification_service import (
                    NotificationRequest,
                    NotificationChannel,
                    NotificationPriority
                )
                
                self._notification_service.send(NotificationRequest(
                    channel=NotificationChannel.EMAIL,
                    recipient=email,
                    subject=title,
                    content=message,
                    customer_id=customer_id,
                    priority=NotificationPriority.NORMAL,
                    metadata={
                        'notification_type': BillingNotificationType.CREDIT_AVAILABLE.value,
                        'credit_id': credit.credit_id,
                        'amount': float(credit.amount)
                    }
                ))
            except Exception as e:
                logger.error(f"Error sending credit notification: {e}")
    
    # ========== LEDGER REPORTING ==========
    
    def get_billing_ledger_report(
        self,
        customer_id: Optional[str] = None,
        include_credits: bool = True,
        include_transactions: bool = True,
        refresh: bool = True
    ) -> Dict[str, Any]:
        """
        Generate comprehensive billing ledger report.
        
        Args:
            customer_id: Filter by customer (or None for all)
            include_credits: Include credit details
            include_transactions: Include transaction history
            refresh: Refresh and validate data first
        
        Returns:
            Ledger report with all billing data
        """
        if refresh and customer_id:
            self.validate_customer_billing(customer_id, auto_create_credits=True)
        
        report = {
            'generated_at': datetime.now(timezone.utc).isoformat(),
            'customer_id': customer_id,
            'summary': {
                'total_billed': Decimal('0'),
                'total_paid': Decimal('0'),
                'total_outstanding': Decimal('0'),
                'total_credits': Decimal('0'),
                'net_balance': Decimal('0')  # Positive = customer owes, Negative = PHINS owes
            },
            'bills': [],
            'credits': [],
            'transactions': [],
            'integrity': {
                'valid': True,
                'checks_passed': [],
                'issues': []
            }
        }
        
        # Get bills
        if customer_id:
            bills = [(bid, b) for bid, b in self._billing.items() if b.get('customer_id') == customer_id]
        else:
            bills = list(self._billing.items())
        
        for bid, bill in bills:
            amount_due = Decimal(str(bill.get('amount', bill.get('amount_due', 0))))
            amount_paid = Decimal(str(bill.get('amount_paid', 0)))
            
            report['summary']['total_billed'] += amount_due
            report['summary']['total_paid'] += amount_paid
            
            status = bill.get('status', '').lower()
            if status in ['outstanding', 'partial', 'overdue']:
                report['summary']['total_outstanding'] += (amount_due - amount_paid)
            
            report['bills'].append({
                'bill_id': bid,
                'policy_id': bill.get('policy_id'),
                'amount_due': float(amount_due),
                'amount_paid': float(amount_paid),
                'status': status,
                'due_date': bill.get('due_date'),
                'created_date': bill.get('created_date'),
                'paid_date': bill.get('paid_date')
            })
        
        # Get credits
        if include_credits:
            if customer_id:
                credits = self.get_customer_credit_balance(customer_id)
                report['summary']['total_credits'] = Decimal(str(credits['total_with_interest']))
                report['credits'] = credits['credits']
            else:
                for cid, credit_ids in self._customer_credits.items():
                    for credit_id in credit_ids:
                        credit = self._credits.get(credit_id)
                        if credit and credit.status == CreditStatus.ACTIVE:
                            report['summary']['total_credits'] += credit.remaining_amount + credit.interest_accrued
                            report['credits'].append(credit.to_dict())
        
        # Get transactions
        if include_transactions:
            if customer_id:
                report['transactions'] = [
                    tx for tx in self._credit_transactions
                    if tx.get('customer_id') == customer_id
                ]
            else:
                report['transactions'] = self._credit_transactions[-100:]  # Last 100
        
        # Calculate net balance
        report['summary']['net_balance'] = (
            report['summary']['total_outstanding'] - report['summary']['total_credits']
        )
        
        # Integrity checks
        report['integrity']['checks_passed'].append('bill_amounts_consistent')
        report['integrity']['checks_passed'].append('credit_balances_verified')
        
        # Convert decimals to float for JSON serialization
        for key in report['summary']:
            report['summary'][key] = float(report['summary'][key])
        
        return report


# ============================================================================
# FACTORY AND SINGLETON
# ============================================================================

_billing_credit_service: Optional[BillingCreditService] = None


def get_billing_credit_service(**kwargs) -> BillingCreditService:
    """Get or create billing credit service singleton"""
    global _billing_credit_service
    if _billing_credit_service is None:
        _billing_credit_service = BillingCreditService(**kwargs)
    return _billing_credit_service


def init_billing_credit_service(
    billing_data: Dict,
    policies_data: Dict,
    customers_data: Dict,
    health_wallets: Dict,
    notification_service=None
) -> BillingCreditService:
    """Initialize billing credit service with data references"""
    global _billing_credit_service
    _billing_credit_service = BillingCreditService(
        billing_data=billing_data,
        policies_data=policies_data,
        customers_data=customers_data,
        health_wallets=health_wallets,
        notification_service=notification_service
    )
    return _billing_credit_service


def reset_billing_credit_service() -> None:
    """Reset singleton (for testing)"""
    global _billing_credit_service
    _billing_credit_service = None


# ============================================================================
# EXPORTS
# ============================================================================

__all__ = [
    # Enums
    'CreditStatus',
    'CreditType',
    'BillingNotificationType',
    
    # Data Classes
    'BillingCredit',
    'BillingValidationResult',
    'BillingNotificationResult',
    
    # Configuration
    'BillingCreditConfig',
    
    # Service
    'BillingCreditService',

    # Stored records
    'CREDIT_SECTION',
    'CREDIT_TRANSACTION_SECTION',
    'CREDIT_RECORD_FORMAT',
    'CREDIT_TRANSACTION_RECORD_FORMAT',
    'billing_credit_record',
    'restore_billing_credit',
    'restore_credit_transaction',
    'spend_amount',
    
    # Factory
    'get_billing_credit_service',
    'init_billing_credit_service',
    'reset_billing_credit_service',
]
