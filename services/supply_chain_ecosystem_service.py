"""
PHINS Supply Chain Ecosystem Service
=====================================
Enterprise-grade invitation-only B2B supply chain management system.

Core Features:
1. INVITATION-ONLY SUPPLIER REGISTRATION
   - Invitation code generation and validation
   - Multi-tier approval workflow (auto/manual/AI-assisted)
   - B2B connection management (lawyers, doctors, pharmacies, delivery)

2. GLOBAL LOCATION-BASED MARKETPLACE
   - Co-created marketplace with supplier catalog
   - Geographic service coverage zones
   - Real-time availability and pricing

3. ADJUSTABLE MANAGEMENT FEES (COMMISSION)
   - Default 11% commission with category adjustments
   - Volume-based discounts
   - Promotional rate support

4. HEALTH WALLET & BILLING INTEGRATION
   - Direct payment from customer health wallets
   - Automated billing and settlement
   - Multi-currency support

5. DATA INTEGRITY PIPELINE
   - Cryptographic transaction ledger
   - NFT token verification
   - Real-time P&L tracking
   - Audit trail with hash chains

6. SUPPLIER-SIDE REPORTING
   - Sales analytics and forecasting
   - Delivery performance metrics
   - B2B/B2C statistics
   - Commission and payout reports

Author: PHINS Engineering Team
Version: 2.0 - Supply Chain Architecture
"""

import hashlib
import hmac
import json
import logging
import math
import os
import random
import secrets
import threading
import uuid
from urllib.parse import parse_qs, quote, urlsplit
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Any, Optional, Tuple
from dataclasses import dataclass, field, asdict
from enum import Enum
from html import escape as html_escape

from services.delivery_provider_connectors import (
    create_delivery_provider_connector,
    DeliveryProviderConnectorError,
)

logger = logging.getLogger(__name__)

# Customer-facing settlement QR / email links always resolve to the live site.
# Deploy hosts (Railway, Render, …) are common BASE_URL values and must not
# appear in a customer QR or the "Approve or dispute" email.
_PUBLIC_SETTLEMENT_ORIGIN = "https://www.phins.ai"
_PUBLIC_SETTLEMENT_HOSTS = frozenset({"phins.ai", "www.phins.ai"})
_BLOCKED_SETTLEMENT_HOST_SUFFIXES = (
    ".railway.app",
    ".onrender.com",
    ".herokuapp.com",
    ".vercel.app",
    ".netlify.app",
)


# ============================================================================
# ENUMERATIONS
# ============================================================================

class SupplierType(str, Enum):
    """B2B Supplier categories"""
    DOCTOR = "doctor"
    LAWYER = "lawyer"
    PHARMACY = "pharmacy"
    DELIVERY = "delivery"
    HOSPITAL = "hospital"
    CLINIC = "clinic"
    LABORATORY = "laboratory"
    EQUIPMENT = "equipment"
    WELLNESS = "wellness"
    FINANCIAL = "financial"
    TECH_PROVIDER = "tech_provider"
    OTHER = "other"


class InvitationStatus(str, Enum):
    """Invitation code status"""
    ACTIVE = "active"
    USED = "used"
    EXPIRED = "expired"
    REVOKED = "revoked"


# Platform residential SKUs. A supplier offer must not reuse these ids.
PLATFORM_CATALOG_OFFER_IDS = frozenset({"res-home", "res-extra", "res-full"})


class SupplierStatus(str, Enum):
    """Supplier registration status"""
    PENDING = "pending"
    UNDER_REVIEW = "under_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    SUSPENDED = "suspended"
    TERMINATED = "terminated"


class OrderStatus(str, Enum):
    """Order/transaction status"""
    PENDING = "pending"
    CONFIRMED = "confirmed"
    PROCESSING = "processing"
    IN_TRANSIT = "in_transit"
    DELIVERED = "delivered"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    REFUNDED = "refunded"
    DISPUTED = "disputed"


class SettlementFrequency(str, Enum):
    """Payout settlement frequency"""
    DAILY = "daily"
    WEEKLY = "weekly"
    BI_WEEKLY = "bi_weekly"
    MONTHLY = "monthly"


# ============================================================================
# DATA MODELS
# ============================================================================

@dataclass
class SupplierInvitation:
    """Invitation code for supplier registration"""
    code: str
    created_at: str
    created_by: str
    supplier_type: Optional[str] = None  # Restrict to specific type
    expires_at: str = ""
    max_uses: int = 1
    used_count: int = 0
    used_by: List[str] = field(default_factory=list)
    status: str = "active"
    notes: str = ""
    referrer_id: Optional[str] = None  # Existing supplier referral
    commission_override: Optional[float] = None  # Special commission rate
    
    def __post_init__(self):
        if not self.expires_at:
            self.expires_at = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    
    def is_valid(self) -> bool:
        """Check if invitation is valid for use"""
        if self.status != "active":
            return False
        if datetime.fromisoformat(self.expires_at.replace('Z', '+00:00')) < datetime.now(timezone.utc):
            return False
        if self.used_count >= self.max_uses:
            return False
        return True
    
    def to_dict(self) -> Dict:
        return asdict(self)


def _finite_number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def commission_rate_percent(raw: Any) -> Optional[float]:
    """Read a stored supplier ``commission_rate`` as percent points.

    The supplier store holds two spellings of one rate. The supply-chain book
    writes percent points (11.0 is 11%); the public registration form and the
    database default write a fraction (0.11 is 11%). A value in (0, 1) is the
    fraction and 1 or more is percent points, so a 1% lock is never read as
    100%. Blank, zero, negative, and non-finite values are not a lock.
    """
    number = _finite_number(raw)
    if number is None or number <= 0.0:
        return None
    if number < 1.0:
        number *= 100.0
    return round(number, 6)


def commission_rate_for_storage(percent: float) -> float:
    """Percent points in the form ``commission_rate_percent`` reads back.

    A lock under 1% is stored as its fraction. Stored as percent points it
    would be read as a fraction, a hundred times the agreed rate.
    """
    percent = float(percent)
    return round(percent / 100.0, 8) if 0.0 < percent < 1.0 else percent


def _schedule_number(name: str, value: Any, upper: Optional[float] = None) -> float:
    number = _finite_number(value)
    if number is None or number < 0.0 or (upper is not None and number > upper):
        limit = f" from 0 to {upper:g}" if upper is not None else " of 0 or more"
        raise ValueError(f"{name} must be a number{limit}")
    return number


@dataclass
class FeeSchedule:
    """Commission/management fee configuration"""
    base_commission_pct: float = 11.0  # Default 11%
    category_adjustments: Dict[str, float] = field(default_factory=dict)
    volume_discounts: List[Dict] = field(default_factory=list)
    promotional_rates: List[Dict] = field(default_factory=list)
    minimum_fee: float = 1.0  # Minimum fee per transaction
    maximum_fee_pct: float = 25.0  # Maximum fee cap
    
    def __post_init__(self):
        # Default category adjustments
        if not self.category_adjustments:
            self.category_adjustments = {
                SupplierType.DOCTOR.value: 8.0,
                SupplierType.LAWYER.value: 12.0,
                SupplierType.PHARMACY.value: 9.0,
                SupplierType.DELIVERY.value: 15.0,
                SupplierType.HOSPITAL.value: 6.0,
                SupplierType.CLINIC.value: 8.0,
                SupplierType.LABORATORY.value: 10.0,
                SupplierType.EQUIPMENT.value: 12.0,
                SupplierType.WELLNESS.value: 14.0,
                SupplierType.FINANCIAL.value: 5.0,
                SupplierType.TECH_PROVIDER.value: 15.0,
                SupplierType.OTHER.value: 11.0
            }
        # Default volume discounts
        if not self.volume_discounts:
            self.volume_discounts = [
                {"monthly_volume_min": 10000, "discount_pct": 1.0},
                {"monthly_volume_min": 50000, "discount_pct": 2.0},
                {"monthly_volume_min": 100000, "discount_pct": 3.0},
                {"monthly_volume_min": 500000, "discount_pct": 5.0}
            ]
    
    def calculate_commission(self, amount: float, supplier_type: str, 
                           monthly_volume: float = 0, promo_code: str = None,
                           rate_override: Optional[float] = None) -> Dict:
        """Calculate commission for a transaction.

        ``rate_override`` is a locked supplier percent (e.g. 8.0 for 8%). When
        set it replaces the category base rate before volume/promo discounts.
        """
        # Base rate from category (or the supplier's locked percent).
        if rate_override is not None:
            base_rate = max(0.0, float(rate_override))
        else:
            base_rate = self.category_adjustments.get(supplier_type, self.base_commission_pct)
        
        # Apply volume discount
        volume_discount = 0
        for tier in sorted(self.volume_discounts, key=lambda x: x["monthly_volume_min"], reverse=True):
            if monthly_volume >= tier["monthly_volume_min"]:
                volume_discount = tier["discount_pct"]
                break
        
        # Apply promotional rate
        promo_discount = 0
        if promo_code:
            for promo in self.promotional_rates:
                if promo.get("code") == promo_code and promo.get("active"):
                    promo_discount = promo.get("discount_pct", 0)
                    break
        
        # Calculate final rate
        effective_rate = max(base_rate - volume_discount - promo_discount, 0)
        effective_rate = min(effective_rate, self.maximum_fee_pct)

        # Commission is charged against the supplier bid. It is never
        # added on top of that bid, and it cannot exceed the bid.
        gross = round(max(float(amount or 0.0), 0.0), 2)
        if gross <= 0:
            commission = 0.0
        else:
            commission = gross * (effective_rate / 100.0)
            commission = max(commission, self.minimum_fee)
            commission = min(round(commission, 2), gross)

        return {
            "amount": gross,
            "base_rate_pct": base_rate,
            "volume_discount_pct": volume_discount,
            "promo_discount_pct": promo_discount,
            "effective_rate_pct": effective_rate,
            "commission": round(commission, 2),
            "supplier_payout": round(gross - commission, 2)
        }
    
    def to_dict(self) -> Dict:
        return asdict(self)


@dataclass
class SupplyChainLedgerEntry:
    """Cryptographic ledger entry for supply chain transactions"""
    entry_id: str
    timestamp: str
    entry_type: str  # order, payment, settlement, refund, commission
    supplier_id: str
    customer_id: Optional[str] = None
    order_id: Optional[str] = None
    amount: float = 0.0
    commission: float = 0.0
    supplier_payout: float = 0.0
    currency: str = "USD"
    description: str = ""
    metadata: Dict = field(default_factory=dict)
    previous_hash: str = ""
    entry_hash: str = ""
    nft_token_id: Optional[str] = None
    verified: bool = True
    
    def calculate_hash(self, secret_key: str = "PHINS_SUPPLY_CHAIN_2026") -> str:
        """Generate cryptographic hash for ledger entry"""
        data = {
            "entry_id": self.entry_id,
            "timestamp": self.timestamp,
            "entry_type": self.entry_type,
            "supplier_id": self.supplier_id,
            "customer_id": self.customer_id,
            "order_id": self.order_id,
            "amount": self.amount,
            "commission": self.commission,
            "supplier_payout": self.supplier_payout,
            "previous_hash": self.previous_hash
        }
        message = json.dumps(data, sort_keys=True)
        return hmac.new(secret_key.encode(), message.encode(), hashlib.sha256).hexdigest()
    
    def verify_hash(self, secret_key: str = "PHINS_SUPPLY_CHAIN_2026") -> bool:
        """Verify entry hash integrity"""
        expected = self.calculate_hash(secret_key)
        return hmac.compare_digest(self.entry_hash, expected)
    
    def to_dict(self) -> Dict:
        return asdict(self)


@dataclass
class SupplierPnLReport:
    """Profit & Loss report for supplier"""
    supplier_id: str
    period_start: str
    period_end: str
    
    # Revenue
    gross_sales: float = 0.0
    refunds: float = 0.0
    net_sales: float = 0.0
    
    # Deductions
    platform_commission: float = 0.0
    payment_processing_fees: float = 0.0
    other_fees: float = 0.0
    total_deductions: float = 0.0
    
    # Payouts
    net_payout: float = 0.0
    pending_settlement: float = 0.0
    settled_amount: float = 0.0
    
    # Metrics
    total_orders: int = 0
    completed_orders: int = 0
    cancelled_orders: int = 0
    average_order_value: float = 0.0
    commission_rate_avg: float = 0.0
    
    # Performance
    delivery_on_time_pct: float = 100.0
    customer_rating_avg: float = 5.0
    dispute_rate_pct: float = 0.0
    
    generated_at: str = ""
    hash_signature: str = ""
    
    def __post_init__(self):
        if not self.generated_at:
            self.generated_at = datetime.now(timezone.utc).isoformat()
    
    def calculate_totals(self):
        """Recalculate derived fields"""
        self.net_sales = self.gross_sales - self.refunds
        self.total_deductions = self.platform_commission + self.payment_processing_fees + self.other_fees
        self.net_payout = self.net_sales - self.total_deductions
        if self.total_orders > 0:
            self.average_order_value = self.net_sales / self.total_orders
    
    def to_dict(self) -> Dict:
        return asdict(self)


# ============================================================================
# MAIN SERVICE CLASS
# ============================================================================

class SupplyChainEcosystemService:
    """
    Enterprise-grade supply chain ecosystem service.
    
    Manages:
    - Invitation-only B2B supplier registration
    - Global marketplace with location-based services
    - Adjustable commission/management fees
    - Health wallet and billing integration
    - Cryptographic ledger for data integrity
    - Supplier P&L and analytics
    """
    
    def __init__(self,
                 suppliers_store: Dict = None,
                 invitations_store: Dict = None,
                 offers_store: Dict = None,
                 orders_store: Dict = None,
                 ledger_store: Dict = None,
                 health_wallets: Dict = None,
                 billing_store: Dict = None,
                 nft_ledger: Dict = None,
                 transaction_ledger: Dict = None,
                 record_transaction_func = None,
                 secret_key: str = "PHINS_SUPPLY_CHAIN_2026"):
        """Initialize supply chain ecosystem service"""
        
        # Data stores
        self.suppliers = suppliers_store if suppliers_store is not None else {}
        self.invitations = invitations_store if invitations_store is not None else {}
        self.offers = offers_store if offers_store is not None else {}
        self.orders = orders_store if orders_store is not None else {}
        self.ledger = ledger_store if ledger_store is not None else {}
        self.health_wallets = health_wallets if health_wallets is not None else {}
        self.billing = billing_store if billing_store is not None else {}
        self.nft_ledger = nft_ledger if nft_ledger is not None else {}
        self.transaction_ledger = transaction_ledger if transaction_ledger is not None else {}
        self.record_transaction = record_transaction_func
        self.secret_key = secret_key
        
        # Fee schedule (adjustable)
        self.fee_schedule = FeeSchedule()
        self.default_expense_loading_pct = 0.15
        self.default_profit_margin_pct = 0.10
        self.default_discounted_rate_pct = 0.035
        
        # Settlement tracking
        self.pending_settlements: Dict[str, List] = {}  # supplier_id -> pending payouts
        self.settlement_history: List[Dict[str, Any]] = []
        self.connector_retry_queue: List[Dict[str, Any]] = []
        self.connector_audit_log: List[Dict[str, Any]] = []
        self.delivery_shipments: Dict[str, Dict[str, Any]] = {}
        self._settlement_lock = threading.RLock()
        
        # Ledger chain tracking
        self.ledger_chain: List[str] = []  # List of entry hashes in order

    @staticmethod
    def _safe_float(value: Any, default: float = 0.0) -> float:
        """Safely cast a value to float; NaN and the infinities are not a price or an amount."""
        if value is None:
            return default
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return default
        return number if math.isfinite(number) else default

    @staticmethod
    def _safe_int(value: Any, default: int = 0) -> int:
        """Safely cast a value to int."""
        if value is None:
            return default
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _safe_text(value: Any) -> Optional[str]:
        """Return a stripped text value or None."""
        text = str(value or "").strip()
        return text or None

    @staticmethod
    def _coerce_location(value: Any) -> Optional[Dict[str, Any]]:
        """Normalize a location payload into a predictable dict."""
        if not isinstance(value, dict):
            return None
        latitude = SupplyChainEcosystemService._safe_float(value.get("latitude"), None)
        longitude = SupplyChainEcosystemService._safe_float(value.get("longitude"), None)
        if latitude is None or longitude is None:
            return None
        return {
            "latitude": round(latitude, 6),
            "longitude": round(longitude, 6),
            "address": SupplyChainEcosystemService._safe_text(value.get("address")),
            "city": SupplyChainEcosystemService._safe_text(value.get("city")),
            "state": SupplyChainEcosystemService._safe_text(value.get("state")),
            "country": SupplyChainEcosystemService._safe_text(value.get("country")),
            "postal_code": SupplyChainEcosystemService._safe_text(value.get("postal_code")),
        }

    @staticmethod
    def _build_location_from_fields(payload: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Build a normalized location from flat payload fields."""
        payload = payload or {}
        return SupplyChainEcosystemService._coerce_location({
            "latitude": payload.get("latitude"),
            "longitude": payload.get("longitude"),
            "address": payload.get("address"),
            "city": payload.get("city"),
            "state": payload.get("state"),
            "country": payload.get("country"),
            "postal_code": payload.get("postal_code"),
        })

    @staticmethod
    def _distance_km(origin: Optional[Dict[str, Any]], destination: Optional[Dict[str, Any]]) -> Optional[float]:
        """Approximate geodesic distance using the haversine formula."""
        if not origin or not destination:
            return None
        lat1 = SupplyChainEcosystemService._safe_float(origin.get("latitude"), None)
        lon1 = SupplyChainEcosystemService._safe_float(origin.get("longitude"), None)
        lat2 = SupplyChainEcosystemService._safe_float(destination.get("latitude"), None)
        lon2 = SupplyChainEcosystemService._safe_float(destination.get("longitude"), None)
        if None in {lat1, lon1, lat2, lon2}:
            return None
        from math import asin, cos, radians, sin, sqrt

        radius_km = 6371.0
        d_lat = radians(lat2 - lat1)
        d_lon = radians(lon2 - lon1)
        a = (
            sin(d_lat / 2) ** 2
            + cos(radians(lat1)) * cos(radians(lat2)) * sin(d_lon / 2) ** 2
        )
        c = 2 * asin(min(1.0, sqrt(a)))
        return round(radius_km * c, 2)

    @staticmethod
    def _build_settlement_qr_image_url(payload: str) -> str:
        """Render a QR image through the already-allowed QR image provider."""
        return f"https://api.qrserver.com/v1/create-qr-code/?size=220x220&data={quote(payload, safe='')}"

    @staticmethod
    def _safe_public_origin(value: str) -> str:
        """Scheme + host for settlement links. Deploy PaaS hosts are refused."""
        text = str(value or "").strip()
        if not text or any(ch in text for ch in ("\r", "\n", " ")):
            return ""
        if "://" not in text:
            text = "https://" + text
        parts = urlsplit(text)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return ""
        if parts.username or parts.password:
            return ""
        host = str(parts.hostname or "").lower().rstrip(".")
        if not host:
            return ""
        if host.endswith(_BLOCKED_SETTLEMENT_HOST_SUFFIXES) or "railway" in host:
            return ""
        if host in _PUBLIC_SETTLEMENT_HOSTS:
            # Keep the canonical customer site; drop any custom port.
            return f"https://{host}"
        # Embedded pytest / local smoke only.
        if host in {"localhost", "127.0.0.1"} or host.endswith(".local"):
            port = f":{parts.port}" if parts.port else ""
            return f"{parts.scheme}://{host}{port}"
        return ""

    @classmethod
    def _get_public_base_url(cls) -> str:
        """Customer-facing origin for settlement QR codes and approval emails.

        Prefers ``BASE_URL`` / ``WEBHOOK_BASE_URL`` only when the host is a
        phins.ai name (or localhost under test). Railway and other deploy
        hosts are never emitted — fall back to ``https://www.phins.ai``.
        """
        for key in ("BASE_URL", "WEBHOOK_BASE_URL"):
            origin = cls._safe_public_origin(os.environ.get(key, ""))
            if origin:
                return origin
        if str(os.environ.get("PHINS_TEST_MODE", "")).strip().lower() in (
            "1", "true", "yes", "y",
        ):
            origin = cls._safe_public_origin(os.environ.get("TEST_BASE_URL", ""))
            if origin:
                return origin
        return _PUBLIC_SETTLEMENT_ORIGIN

    @classmethod
    def _build_settlement_approval_url(cls, order_id: str, qr_token: str) -> str:
        """Build a first-party approval page URL for customer settlement flows."""
        return (
            f"{cls._get_public_base_url()}/settlement-approval.html"
            f"?order_id={quote(order_id, safe='')}&token={quote(qr_token, safe='')}"
        )

    def _is_settlement_token_valid(self, order: Dict[str, Any], token: Optional[str]) -> bool:
        """Validate a public settlement token/code for an order."""
        provided = self._safe_text(token)
        if not provided:
            return False
        # Do not mint on validate — recover from stored URL, then compare.
        # Also accept a full prior approval URL by extracting its token=.
        artifacts = self._ensure_settlement_artifacts(order, mint=False)
        provided_token = self._token_from_approval_url(provided) or provided
        return provided in {
            artifacts["settlement_qr_token"],
            artifacts["settlement_code"],
            artifacts["settlement_qr_data"],
            artifacts["settlement_approval_url"],
        } or provided_token in {
            artifacts["settlement_qr_token"],
            artifacts["settlement_code"],
        }

    def _remove_pending_settlement_entry(self, supplier_id: Optional[str], order_id: str) -> None:
        """Ensure an order is not left in the supplier payout queue twice."""
        if not supplier_id:
            return
        with self._settlement_lock:
            pending = self.pending_settlements.get(supplier_id, [])
            filtered = [row for row in pending if row.get("order_id") != order_id]
            if filtered:
                self.pending_settlements[supplier_id] = filtered
            elif supplier_id in self.pending_settlements:
                self.pending_settlements.pop(supplier_id, None)

    def _append_settlement_message(
        self,
        order: Dict[str, Any],
        *,
        author_role: str,
        author_id: str,
        message_type: str,
        content: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Append an auditable settlement message to the order thread."""
        now = datetime.now(timezone.utc).isoformat()
        message = {
            "message_id": f"MSG-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4).upper()}",
            "created_at": now,
            "author_role": self._safe_text(author_role) or "system",
            "author_id": self._safe_text(author_id) or "system",
            "message_type": self._safe_text(message_type) or "note",
            "content": self._safe_text(content) or "",
            "metadata": metadata or {},
        }
        order.setdefault("settlement_messages", []).append(message)
        return message

    def _append_settlement_notification(
        self,
        order: Dict[str, Any],
        *,
        audience: str,
        recipient: str,
        subject: str,
        content: str,
        customer_id: Optional[str] = None,
        priority: str = "normal",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Record a settlement notification and best-effort send an in-app copy."""
        now = datetime.now(timezone.utc).isoformat()
        record = {
            "notification_id": f"NOTIF-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4).upper()}",
            "created_at": now,
            "audience": self._safe_text(audience) or "unknown",
            "recipient": self._safe_text(recipient) or "unknown",
            "subject": self._safe_text(subject) or "PHINS settlement update",
            "content": self._safe_text(content) or "",
            "metadata": metadata or {},
        }
        order.setdefault("settlement_notifications", []).append(record)

        try:
            from services.notification_service import (
                NotificationChannel,
                NotificationPriority,
                NotificationRequest,
                get_notification_service,
            )

            priority_value = NotificationPriority.HIGH if str(priority).strip().lower() == "high" else NotificationPriority.NORMAL
            result = get_notification_service().send(NotificationRequest(
                channel=NotificationChannel.IN_APP,
                recipient=record["recipient"],
                subject=record["subject"],
                content=record["content"],
                priority=priority_value,
                customer_id=customer_id,
                user_id=record["recipient"],
                metadata={
                    **(metadata or {}),
                    "order_id": order.get("id"),
                    "settlement_status": order.get("settlement_status"),
                    "audience": record["audience"],
                },
            ))
            record["delivery"] = result.to_dict()
        except Exception as exc:
            record["delivery_error"] = str(exc)

        return record

    def _notify_settlement_participants(
        self,
        order: Dict[str, Any],
        *,
        event_type: str,
        subject: str,
        content: str,
        actor: Optional[str] = None,
        priority: str = "normal",
        include_customer: bool = True,
        include_supplier: bool = True,
        include_admin: bool = True,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Broadcast a settlement event to the relevant in-app audiences."""
        payload = {
            "event_type": self._safe_text(event_type) or "settlement_update",
            "actor": self._safe_text(actor),
            **(metadata or {}),
        }
        customer_id = self._safe_text(order.get("customer_id"))
        supplier_id = self._safe_text(order.get("supplier_id"))
        if include_customer and customer_id:
            self._append_settlement_notification(
                order,
                audience="customer",
                recipient=customer_id,
                subject=subject,
                content=content,
                customer_id=customer_id,
                priority=priority,
                metadata=payload,
            )
        if include_supplier and supplier_id:
            self._append_settlement_notification(
                order,
                audience="supplier",
                recipient=f"supplier:{supplier_id}",
                subject=subject,
                content=content,
                priority=priority,
                metadata=payload,
            )
        if include_admin:
            self._append_settlement_notification(
                order,
                audience="admin",
                recipient="admin:settlements",
                subject=subject,
                content=content,
                priority=priority,
                metadata=payload,
            )

    def _build_settlement_snapshot(self, order: Dict[str, Any]) -> Dict[str, Any]:
        """Expose a safe settlement-centric view of an order."""
        # Read path: rewrite origin when a token is recoverable; never mint.
        artifacts = self._ensure_settlement_artifacts(order, mint=False)
        supplier = self.suppliers.get(order.get("supplier_id"), {}) if isinstance(order.get("supplier_id"), str) else {}
        settlement_request = order.get("settlement_request") if isinstance(order.get("settlement_request"), dict) else {}
        customer_approval = order.get("customer_approval") if isinstance(order.get("customer_approval"), dict) else {}
        delivery_validation = order.get("delivery_validation") if isinstance(order.get("delivery_validation"), dict) else {}
        settlement_dispute = order.get("settlement_dispute") if isinstance(order.get("settlement_dispute"), dict) else {}
        return {
            "order_id": order.get("id"),
            "supplier_id": order.get("supplier_id"),
            "supplier_name": supplier.get("company_name") or order.get("supplier_name") or order.get("supplier_id"),
            "customer_id": order.get("customer_id"),
            "customer_name": order.get("customer_name"),
            "item_name": order.get("item_name"),
            "order_type": order.get("order_type"),
            "currency": order.get("currency") or "USD",
            "status": order.get("status"),
            "settlement_status": order.get("settlement_status"),
            "settlement_phase": order.get("settlement_phase"),
            "amount": round(float(order.get("total_amount", 0) or 0), 2),
            "supplier_payout": round(float(order.get("supplier_payout", 0) or 0), 2),
            "settlement_code": artifacts["settlement_code"],
            "settlement_qr_image_url": artifacts["settlement_qr_image_url"],
            "settlement_approval_url": artifacts["settlement_approval_url"],
            "settlement_request": settlement_request,
            "customer_approval": customer_approval,
            "delivery_validation": delivery_validation,
            "settlement_dispute": settlement_dispute,
            "settlement_messages": list(order.get("settlement_messages") or []),
            "settlement_notifications": list(order.get("settlement_notifications") or []),
            "updated_date": order.get("updated_date"),
        }

    def _token_from_approval_url(self, value: Any) -> str:
        """Recover a settlement token from a stored approval URL query string."""
        text = self._safe_text(value)
        if not text or "token=" not in text:
            return ""
        try:
            query = urlsplit(text).query
            if not query and "?" in text:
                query = text.split("?", 1)[1].split("#", 1)[0]
            recovered = parse_qs(query).get("token") or []
            if recovered:
                return self._safe_text(recovered[0])
        except Exception:
            return ""
        return ""

    def _recover_settlement_token(self, order: Dict[str, Any]) -> str:
        """Prefer the stored token; else recover it from a prior approval URL."""
        token = self._safe_text(order.get("settlement_qr_token"))
        if token:
            return token
        for key in ("settlement_approval_url", "settlement_qr_data"):
            recovered = self._token_from_approval_url(order.get(key))
            if recovered:
                return recovered
        settlement_request = order.get("settlement_request")
        if isinstance(settlement_request, dict):
            for key in ("settlement_approval_url", "settlement_qr_data", "settlement_qr_token"):
                if key == "settlement_qr_token":
                    recovered = self._safe_text(settlement_request.get(key))
                else:
                    recovered = self._token_from_approval_url(settlement_request.get(key))
                if recovered:
                    return recovered
        return ""

    def _ensure_settlement_artifacts(
        self,
        order: Dict[str, Any],
        *,
        mint: bool = True,
    ) -> Dict[str, str]:
        """Ensure an order has a stable settlement code and QR assets.

        Token and code stay stable once minted. The approval URL and QR image
        are always rebuilt from the current public origin so a prior Railway
        (or other deploy-host) link is rewritten to ``phins.ai`` on the next
        read, request, or Show QR share. Dashboard reads pass ``mint=False``
        so a code-only row never receives a brand-new token on list.
        """
        order_id = str(order.get("id") or "").strip()
        qr_token = self._recover_settlement_token(order)
        if not qr_token:
            if not mint:
                return {
                    "settlement_qr_token": "",
                    "settlement_code": self._safe_text(order.get("settlement_code")),
                    "settlement_qr_data": self._safe_text(order.get("settlement_qr_data")),
                    "settlement_qr_image_url": self._safe_text(order.get("settlement_qr_image_url")),
                    "settlement_approval_url": self._safe_text(order.get("settlement_approval_url")),
                }
            qr_token = secrets.token_urlsafe(10)
        settlement_code = self._safe_text(order.get("settlement_code")) or f"SET-{qr_token[:8].upper()}"
        approval_url = self._build_settlement_approval_url(order_id, qr_token)
        qr_image_url = self._build_settlement_qr_image_url(approval_url)

        order["settlement_qr_token"] = qr_token
        order["settlement_code"] = settlement_code
        order["settlement_qr_data"] = approval_url
        order["settlement_qr_image_url"] = qr_image_url
        order["settlement_approval_url"] = approval_url

        settlement_request = order.get("settlement_request")
        if isinstance(settlement_request, dict):
            settlement_request["settlement_code"] = settlement_code
            settlement_request["settlement_qr_data"] = approval_url
            settlement_request["settlement_qr_image_url"] = qr_image_url
            settlement_request["settlement_approval_url"] = approval_url

        return {
            "settlement_qr_token": qr_token,
            "settlement_code": settlement_code,
            "settlement_qr_data": approval_url,
            "settlement_qr_image_url": qr_image_url,
            "settlement_approval_url": approval_url,
        }

    @staticmethod
    def _resolve_customer_contact(customer_id: str) -> Tuple[str, str]:
        """Resolve the customer's email and display name from the portal book."""
        cid = str(customer_id or "").strip()
        if not cid:
            return "", ""
        try:
            from web_portal import server as portal
            customer = getattr(portal, "CUSTOMERS", {}).get(cid) or {}
        except Exception:
            customer = {}
        if not isinstance(customer, dict):
            customer = {}
        email = str(customer.get("email") or "").strip()
        name = str(
            customer.get("name")
            or customer.get("full_name")
            or customer.get("display_name")
            or "PHINS Customer"
        ).strip()
        return email, name

    def _settlement_email_already_sent(
        self,
        order: Dict[str, Any],
        approval_url: str,
    ) -> bool:
        """True when a successful send already covered this approval link.

        Matches the full URL or the same ``token`` after a host rewrite
        (Railway → phins.ai), so Show QR does not re-mail the customer.
        """
        target = self._safe_text(approval_url)
        if not target:
            return False
        target_token = self._token_from_approval_url(target)
        log = order.get("settlement_email_log")
        if not isinstance(log, list):
            return False
        for row in log:
            if not isinstance(row, dict) or not row.get("sent"):
                continue
            prior = self._safe_text(row.get("approval_url"))
            if prior == target:
                return True
            if target_token and self._token_from_approval_url(prior) == target_token:
                return True
        return False

    def _email_customer_settlement_approval(
        self,
        order: Dict[str, Any],
        *,
        artifacts: Dict[str, str],
        actor: str = "supplier",
        force: bool = False,
    ) -> Dict[str, Any]:
        """Email the customer the Approve-or-dispute settlement document link.

        Repeat Show QR calls do not re-mail the same approval URL unless
        ``force=True`` (explicit resend).
        """
        customer_id = self._safe_text(order.get("customer_id"))
        email, name = self._resolve_customer_contact(customer_id)
        approval_url = artifacts.get("settlement_approval_url") or ""
        record: Dict[str, Any] = {
            "attempted_at": datetime.now(timezone.utc).isoformat(),
            "customer_id": customer_id,
            "recipient_present": bool(email),
            "approval_url": approval_url,
            "actor": self._safe_text(actor) or "supplier",
        }
        if not force and self._settlement_email_already_sent(order, approval_url):
            record["sent"] = False
            record["skipped"] = True
            record["error"] = "already_sent"
            order.setdefault("settlement_email_log", []).append(record)
            return record
        if not email:
            record["sent"] = False
            record["error"] = "customer_email_missing"
            order.setdefault("settlement_email_log", []).append(record)
            return record

        item_name = self._safe_text(order.get("item_name")) or self._safe_text(order.get("id")) or "your order"
        order_id = self._safe_text(order.get("id"))
        settlement_code = artifacts.get("settlement_code") or ""
        qr_image_url = artifacts.get("settlement_qr_image_url") or ""

        try:
            from services.notification_service import (
                NotificationChannel,
                NotificationPriority,
                NotificationRequest,
                TemplateEngine,
                deliver_notification,
                get_notification_service,
            )

            # TemplateEngine does not HTML-escape. Render plain and HTML
            # separately so the text body stays copy-pasteable while the HTML
            # body escapes name / item / URLs for attribute and text safety.
            plain_vars = {
                "name": name,
                "order_id": order_id,
                "item_name": item_name,
                "settlement_code": settlement_code,
                "approval_url": approval_url,
                "qr_image_url": qr_image_url,
            }
            html_vars = {
                key: html_escape(str(value), quote=True)
                for key, value in plain_vars.items()
            }
            tpl = (getattr(get_notification_service(), "_templates", {}) or {}).get(
                "settlement_approval"
            ) or {}
            subject = TemplateEngine.render(
                tpl.get("subject") or "Approve or dispute this PHINS settlement — {{ order_id }}",
                plain_vars,
            )
            body = TemplateEngine.render(tpl.get("body") or "{{ approval_url }}", plain_vars)
            html_body = None
            if tpl.get("html_body"):
                html_body = TemplateEngine.render(tpl["html_body"], html_vars)
            result = deliver_notification(NotificationRequest(
                channel=NotificationChannel.EMAIL,
                recipient=email,
                subject=subject,
                content=body,
                html_content=html_body,
                priority=NotificationPriority.HIGH,
                customer_id=customer_id,
                metadata={
                    "purpose": "settlement_approval",
                    "template": "settlement_approval",
                    "order_id": order_id,
                    "settlement_code": settlement_code,
                    "settlement_approval_url": approval_url,
                },
            ))
            record["sent"] = bool(getattr(result, "success", False))
            record["notification_id"] = str(getattr(result, "notification_id", "") or "")
            record["error_code"] = str(getattr(result, "error_code", "") or "") or None
            if not record["sent"]:
                record["error"] = record["error_code"] or "SEND_FAILED"
                logger.warning(
                    "settlement approval email was not delivered for %s (%s)",
                    order_id,
                    record["error"],
                )
        except Exception as exc:
            record["sent"] = False
            record["error"] = str(exc)
            logger.warning(
                "settlement approval email was not handed to the notification service for %s",
                order_id,
            )

        order.setdefault("settlement_email_log", []).append(record)
        self._append_settlement_notification(
            order,
            audience="customer",
            recipient=customer_id or email,
            subject=f"Approve or dispute PHINS settlement {order_id}",
            content=(
                f"Open the PHINS settlement page to approve or dispute {item_name}: {approval_url}"
            ),
            customer_id=customer_id,
            priority="high",
            metadata={
                "event_type": "settlement_approval_email",
                "settlement_approval_url": approval_url,
                "settlement_code": settlement_code,
                "email_sent": bool(record.get("sent")),
            },
        )
        return record

    @classmethod
    def _build_delivery_tracking_url(cls, order_id: str, token: str) -> str:
        """Customer-facing delivery tracking URL (always phins.ai in production)."""
        return (
            f"{cls._get_public_base_url()}/delivery-tracking.html"
            f"?order_id={quote(order_id, safe='')}&token={quote(token, safe='')}"
        )

    def _ensure_delivery_tracking_artifacts(self, order: Dict[str, Any]) -> Dict[str, str]:
        """Stable tracking token + phins.ai link for pre-dispatch customer notice."""
        order_id = str(order.get("id") or "").strip()
        token = self._safe_text(order.get("delivery_tracking_token"))
        if not token:
            token = self._token_from_approval_url(order.get("delivery_tracking_url")) or secrets.token_urlsafe(10)
        tracking_url = self._build_delivery_tracking_url(order_id, token)
        order["delivery_tracking_token"] = token
        order["delivery_tracking_url"] = tracking_url
        return {
            "delivery_tracking_token": token,
            "delivery_tracking_url": tracking_url,
        }

    def _location_summary_for_customer(self, order: Dict[str, Any]) -> Dict[str, Any]:
        """Safe destination summary for the customer tracking page / email."""
        plan = order.get("delivery_plan") if isinstance(order.get("delivery_plan"), dict) else {}
        requested = plan.get("requested_location") if isinstance(plan.get("requested_location"), dict) else {}
        if not requested:
            requested = self._coerce_location(order.get("delivery_location")) or {}
        if not requested:
            requested = self._build_location_from_fields(order.get("delivery_address")) or {}
        method = self._safe_text(order.get("delivery_method"))
        recommended = plan.get("recommended_method") if isinstance(plan.get("recommended_method"), dict) else {}
        if not method:
            method = self._safe_text(recommended.get("method"))
        addr = order.get("delivery_address") if isinstance(order.get("delivery_address"), dict) else {}
        city = self._safe_text(
            requested.get("city") or requested.get("locality") or addr.get("city")
        )
        region = self._safe_text(
            requested.get("region") or requested.get("state") or addr.get("state")
        )
        country = self._safe_text(
            requested.get("country") or requested.get("country_code") or addr.get("country")
        )
        has_coords = requested.get("latitude") is not None and requested.get("longitude") is not None
        return {
            "city": city,
            "region": region,
            "country": country,
            "label": ", ".join(part for part in (city, region, country) if part) or (
                "Destination on file" if has_coords or order.get("delivery_address") else "Destination pending"
            ),
            "has_coordinates": bool(has_coords),
            "distance_km": plan.get("distance_km"),
            "delivery_method": method or "courier_delivery",
            "delivery_method_label": self._safe_text(recommended.get("label")) or method or "Delivery",
            "eta_days": recommended.get("eta_days"),
            "estimated_delivery": order.get("estimated_delivery"),
            "service_radius_km": plan.get("service_radius_km"),
        }

    def _email_customer_delivery_dispatch(
        self,
        order: Dict[str, Any],
        *,
        artifacts: Dict[str, str],
        actor: str = "supplier",
    ) -> Dict[str, Any]:
        """Email the customer a tracking link before the delivery is dispatched."""
        customer_id = self._safe_text(order.get("customer_id"))
        email, name = self._resolve_customer_contact(customer_id)
        tracking_url = artifacts.get("delivery_tracking_url") or ""
        location = self._location_summary_for_customer(order)
        record: Dict[str, Any] = {
            "attempted_at": datetime.now(timezone.utc).isoformat(),
            "customer_id": customer_id,
            "recipient_present": bool(email),
            "tracking_url": tracking_url,
            "actor": self._safe_text(actor) or "supplier",
            "event": "pre_dispatch",
        }
        # Idempotent: one pre-dispatch notice per tracking URL.
        for row in order.get("delivery_email_log") or []:
            if (
                isinstance(row, dict)
                and row.get("sent")
                and self._safe_text(row.get("tracking_url")) == tracking_url
            ):
                record["sent"] = False
                record["skipped"] = True
                record["error"] = "already_sent"
                order.setdefault("delivery_email_log", []).append(record)
                return record
        if not email:
            record["sent"] = False
            record["error"] = "customer_email_missing"
            order.setdefault("delivery_email_log", []).append(record)
            return record

        order_id = self._safe_text(order.get("id"))
        item_name = self._safe_text(order.get("item_name")) or order_id or "your order"
        plain_vars = {
            "name": name,
            "order_id": order_id,
            "item_name": item_name,
            "tracking_url": tracking_url,
            "destination_label": location.get("label") or "Destination on file",
            "delivery_method": location.get("delivery_method_label") or "Delivery",
            "estimated_delivery": self._safe_text(location.get("estimated_delivery")) or "soon",
        }
        html_vars = {key: html_escape(str(value), quote=True) for key, value in plain_vars.items()}

        try:
            from services.notification_service import (
                NotificationChannel,
                NotificationPriority,
                NotificationRequest,
                TemplateEngine,
                deliver_notification,
                get_notification_service,
            )

            tpl = (getattr(get_notification_service(), "_templates", {}) or {}).get(
                "delivery_dispatch_notice"
            ) or {}
            subject = TemplateEngine.render(
                tpl.get("subject") or "Your PHINS delivery is preparing to dispatch — {{ order_id }}",
                plain_vars,
            )
            body = TemplateEngine.render(
                tpl.get("body") or "Track your delivery: {{ tracking_url }}",
                plain_vars,
            )
            html_body = None
            if tpl.get("html_body"):
                html_body = TemplateEngine.render(tpl["html_body"], html_vars)
            result = deliver_notification(NotificationRequest(
                channel=NotificationChannel.EMAIL,
                recipient=email,
                subject=subject,
                content=body,
                html_content=html_body,
                priority=NotificationPriority.HIGH,
                customer_id=customer_id,
                metadata={
                    "purpose": "delivery_dispatch_notice",
                    "template": "delivery_dispatch_notice",
                    "order_id": order_id,
                    "delivery_tracking_url": tracking_url,
                },
            ))
            record["sent"] = bool(getattr(result, "success", False))
            record["notification_id"] = getattr(result, "notification_id", None)
            if not record["sent"]:
                record["error"] = getattr(result, "error_code", None) or "send_failed"
        except Exception as exc:
            logger.exception("delivery dispatch email failed for %s", order_id)
            record["sent"] = False
            record["error"] = str(exc)[:200]

        order.setdefault("delivery_email_log", []).append(record)
        order.setdefault("settlement_notifications", []).append({
            "audience": "customer",
            "event_type": "delivery_dispatch_notice",
            "tracking_url": tracking_url,
            "email_sent": bool(record.get("sent")),
            "at": record["attempted_at"],
        })
        return record

    def notify_customer_before_dispatch(
        self,
        *,
        order_id: str,
        actor: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Send the customer a tracking link before courier dispatch leaves.

        Requires a destination on the delivery plan (coordinates or address).
        Safe to call again — repeats skip the email for the same tracking URL.
        """
        if order_id not in self.orders:
            raise ValueError(f"Order {order_id} not found")
        order = self.orders[order_id]
        status = str(order.get("status") or "").strip().lower()
        if status not in {
            OrderStatus.CONFIRMED.value,
            OrderStatus.PROCESSING.value,
            OrderStatus.IN_TRANSIT.value,
        }:
            raise ValueError("Pre-dispatch notice is only available after the order is confirmed")
        location = self._location_summary_for_customer(order)
        method = str(location.get("delivery_method") or "").strip().lower()
        needs_destination = method in {
            "courier_delivery",
            "same_day_priority",
            "on_site_visit",
        } or method.startswith("courier")
        if (
            needs_destination
            and not location.get("has_coordinates")
            and location.get("label") in {"", "Destination pending"}
        ):
            raise ValueError(
                "A delivery destination (address or coordinates) is required before dispatch"
            )
        artifacts = self._ensure_delivery_tracking_artifacts(order)
        email_result = self._email_customer_delivery_dispatch(
            order, artifacts=artifacts, actor=actor,
        )
        order["pre_dispatch_notified_at"] = datetime.now(timezone.utc).isoformat()
        order["updated_date"] = order["pre_dispatch_notified_at"]
        if data and data.get("notes"):
            order["delivery_notes"] = self._safe_text(data.get("notes")) or order.get("delivery_notes")
        self._record_ledger_entry(
            entry_type="delivery_pre_dispatch_notice",
            supplier_id=order.get("supplier_id"),
            customer_id=order.get("customer_id"),
            order_id=order_id,
            amount=order.get("total_amount", 0.0),
            commission=order.get("commission", 0.0),
            supplier_payout=order.get("supplier_payout", 0.0),
            description="Customer notified before delivery dispatch",
            metadata={
                "actor": actor,
                # Do not persist the live tokenised URL on the ledger.
                "tracking_notified": True,
                "email_sent": bool(email_result.get("sent")),
                "destination_label": location.get("label"),
            },
        )
        return {
            "success": True,
            "order_id": order_id,
            "delivery_tracking_url": artifacts["delivery_tracking_url"],
            "location": location,
            "customer_email": {
                "sent": bool(email_result.get("sent")),
                "skipped": bool(email_result.get("skipped")),
                "error": email_result.get("error"),
                "recipient_present": bool(email_result.get("recipient_present")),
            },
            "message": f"Pre-dispatch notice ready for order {order_id}",
        }

    @staticmethod
    def _safe_http_url(value: Any) -> str:
        """Allow only http(s) absolute URLs for public customer links."""
        text = str(value or "").strip()
        if not text or any(ch in text for ch in ("\r", "\n", " ")):
            return ""
        parts = urlsplit(text)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return ""
        if parts.username or parts.password:
            return ""
        return text

    def get_public_delivery_tracking(
        self,
        *,
        order_id: str,
        token: str,
    ) -> Dict[str, Any]:
        """Public read of delivery status for a customer holding the tracking token.

        Never mints a token on this unauthenticated path — a wrong or missing
        token must not invent a capability secret on the order.
        """
        # Same refusal for missing order and bad token — do not probe ids.
        order = self.orders.get(order_id)
        provided = self._safe_text(token)
        stored_token = self._safe_text((order or {}).get("delivery_tracking_token"))
        if not stored_token and order:
            stored_token = self._token_from_approval_url(order.get("delivery_tracking_url"))
        if not order or not provided or not stored_token or provided not in {
            stored_token,
            self._safe_text(order.get("delivery_tracking_url")),
        }:
            raise ValueError("Invalid tracking token")
        location = self._location_summary_for_customer(order)
        return {
            "success": True,
            "order_id": order_id,
            "item_name": order.get("item_name"),
            "status": order.get("status"),
            "settlement_status": order.get("settlement_status"),
            "delivery_method": location.get("delivery_method"),
            "delivery_method_label": location.get("delivery_method_label"),
            "destination": {
                "label": location.get("label"),
                "city": location.get("city"),
                "region": location.get("region"),
                "country": location.get("country"),
                "has_coordinates": location.get("has_coordinates"),
            },
            "estimated_delivery": order.get("estimated_delivery"),
            "actual_delivery": order.get("actual_delivery"),
            "tracking_number": order.get("tracking_number"),
            "carrier_tracking_url": self._safe_http_url(order.get("tracking_url")),
            "pre_dispatch_notified_at": order.get("pre_dispatch_notified_at"),
        }

    def _accrue_gmv_commission_for_order(self, order: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Accrue agent GMV commission when a marketplace order is completed."""
        customer_id = self._safe_text(order.get("customer_id"))
        order_id = self._safe_text(order.get("id"))
        base = self._safe_float(order.get("total_amount"), 0.0)
        if not customer_id or not order_id or base <= 0:
            return None
        try:
            from services import agent_ecosystem_service as agent_svc
            return agent_svc.accrue_commission(
                "customer",
                customer_id,
                base_amount=base,
                source_event_id=f"order:{order_id}",
                source_type="marketplace_order",
                basis="gmv",
            )
        except Exception:
            logger.exception("GMV commission accrual failed for order %s", order_id)
            return None

    def _validate_customer_settlement_approval(
        self,
        *,
        order: Dict[str, Any],
        actor: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Validate the customer-side approval that releases an order into settlement."""
        payload = data or {}
        artifacts = self._ensure_settlement_artifacts(order, mint=False)
        settlement_request = order.get("settlement_request") if isinstance(order.get("settlement_request"), dict) else {}
        requested_validation_type = str(
            payload.get("validation_type")
            or settlement_request.get("validation_type")
            or order.get("requested_validation_type")
            or "delivery_confirmation"
        ).strip().lower()

        provided_code = self._safe_text(
            payload.get("settlement_code")
            or payload.get("qr_token")
            or payload.get("settlement_qr_token")
            or payload.get("validation_code")
        )
        provided_pickup_code = self._safe_text(payload.get("pickup_code"))
        provided_service_pin = self._safe_text(payload.get("service_pin"))
        provided_photo = self._safe_text(payload.get("photo_url"))
        provided_recipient = self._safe_text(payload.get("recipient_name"))
        customer_acknowledged = bool(payload.get("customer_acknowledged", False))

        proof_location = (
            self._coerce_location(payload.get("delivery_location"))
            or self._coerce_location(payload.get("customer_location"))
            or self._build_location_from_fields(payload)
        )
        order_location = (
            self._coerce_location(order.get("delivery_location"))
            or self._build_location_from_fields(order.get("delivery_address"))
            or self._build_location_from_fields(order)
        )

        token_valid = bool(
            provided_code and (
                provided_code == artifacts["settlement_qr_token"]
                or provided_code == artifacts["settlement_code"]
                or provided_code == artifacts["settlement_qr_data"]
            )
        )

        requires_geo = requested_validation_type in {"pod_and_geo", "photo_and_geo", "geo_checkin", "qr_geo"}
        distance_km = self._distance_km(order_location, proof_location) if order_location and proof_location else None
        max_distance_km = 0.5 if requested_validation_type == "geo_checkin" else 1.5
        geo_valid = (order_location is None) or (
            proof_location is not None
            and distance_km is not None
            and distance_km <= max_distance_km
        )

        reasons: List[str] = []
        if requires_geo and not geo_valid:
            reasons.append("Customer approval location is outside the allowed validation radius")
        if requested_validation_type == "photo_and_geo" and not provided_photo:
            reasons.append("Photo proof is required for this settlement approval")

        fulfillment_kind = str(order.get("fulfillment_kind") or "").strip().lower() or (
            "service" if str(order.get("order_type") or "").strip().lower() == "service" else "delivery"
        )

        valid = False
        if requested_validation_type == "pickup_code":
            expected = self._safe_text(order.get("delivery_validation_code"))
            valid = bool((expected and provided_pickup_code and expected == provided_pickup_code) or token_valid)
            if not valid:
                reasons.append("Pickup code or PHINS settlement code is required")
        elif requested_validation_type == "digital_attestation":
            valid = bool(token_valid or customer_acknowledged or provided_service_pin)
            if not valid:
                reasons.append("Service approval requires customer acknowledgement, service PIN, or QR settlement code")
        elif requested_validation_type in {"pod_and_geo", "photo_and_geo", "geo_checkin", "qr_geo"}:
            valid = bool((token_valid or customer_acknowledged or provided_recipient) and geo_valid)
            if not valid and not reasons:
                reasons.append("Delivery approval requires QR confirmation or acknowledgement near the destination")
        else:
            valid = bool(token_valid or customer_acknowledged or provided_recipient or provided_service_pin)
            if not valid:
                reasons.append("Customer acknowledgement or PHINS settlement code is required")

        if fulfillment_kind == "service" and str(order.get("delivery_method") or "").strip().lower() == "on_site_visit":
            if order_location and not geo_valid:
                valid = False
                if "Customer approval location is outside the allowed validation radius" not in reasons:
                    reasons.append("On-site services require customer approval near the booked service location")

        if not valid:
            raise ValueError("; ".join(reasons) or "Settlement approval validation failed")

        proof = {
            "validation_type": requested_validation_type,
            "confirmed_by": self._safe_text(payload.get("confirmed_by")) or actor,
            "recipient_name": provided_recipient,
            "pickup_code": provided_pickup_code,
            "service_pin": provided_service_pin,
            "photo_url": provided_photo,
            "customer_acknowledged": customer_acknowledged,
            "notes": self._safe_text(payload.get("notes")),
            "delivery_location": proof_location,
            "settlement_code_validated": token_valid,
            "approval_target": fulfillment_kind,
        }
        if distance_km is not None:
            proof["distance_from_destination_km"] = distance_km
        return proof

    def _build_delivery_plan(
        self,
        *,
        supplier: Dict[str, Any],
        offer: Dict[str, Any],
        order_payload: Dict[str, Any],
        quantity: int,
    ) -> Dict[str, Any]:
        """Create location-aware delivery options and an AI-style recommended method."""
        supplier_location = self._build_location_from_fields(supplier)
        requested_location = self._coerce_location(order_payload.get("delivery_location"))
        if not requested_location:
            requested_location = self._build_location_from_fields(order_payload.get("delivery_address"))
        if not requested_location:
            requested_location = self._build_location_from_fields(order_payload)

        delivery_config = offer.get("delivery_config") if isinstance(offer.get("delivery_config"), dict) else {}
        item_type = str(offer.get("item_type") or "product").strip().lower()
        default_mode = str(delivery_config.get("mode") or ("on_site" if item_type == "service" else "delivery")).strip().lower()
        service_radius_km = max(
            1.0,
            self._safe_float(
                delivery_config.get("service_radius_km", supplier.get("service_radius_km", 50)),
                50.0,
            ),
        )
        distance_km = self._distance_km(supplier_location, requested_location)

        possible_methods: List[Dict[str, Any]] = []

        def add_method(method_id: str, label: str, *, available: bool, reason: Optional[str], eta_days: int, fee: float, validation_type: str) -> None:
            possible_methods.append({
                "method": method_id,
                "label": label,
                "available": available,
                "reason": reason,
                "eta_days": max(0, eta_days),
                "fee": round(max(0.0, fee), 2),
                "validation_type": validation_type,
            })

        base_eta = max(0, self._safe_int(delivery_config.get("eta_days"), 0))
        base_fee = round(max(0.0, self._safe_float(delivery_config.get("fee"), 0.0)), 2)

        if item_type == "service":
            on_site_available = (
                default_mode in {"on_site", "digital", "pickup", "delivery"}
                and (distance_km is None or distance_km <= service_radius_km)
            )
            add_method(
                "on_site_visit",
                "On-site visit",
                available=on_site_available,
                reason=None if on_site_available else f"Service address is outside supplier radius ({service_radius_km:.0f} km)",
                eta_days=max(0, base_eta),
                fee=base_fee,
                validation_type="geo_checkin",
            )
            add_method(
                "telehealth_video",
                "Telehealth / video session",
                available=True,
                reason=None,
                eta_days=0,
                fee=0.0,
                validation_type="digital_attestation",
            )
        else:
            delivery_available = distance_km is None or distance_km <= service_radius_km
            add_method(
                "courier_delivery",
                "Courier delivery",
                available=delivery_available,
                reason=None if delivery_available else f"Destination is outside supplier delivery radius ({service_radius_km:.0f} km)",
                eta_days=max(1, base_eta or 1),
                fee=base_fee,
                validation_type="pod_and_geo",
            )
            add_method(
                "pickup_counter",
                "Pickup / collection",
                available=True,
                reason=None,
                eta_days=0,
                fee=0.0,
                validation_type="pickup_code",
            )

        same_day_available = (
            distance_km is not None
            and distance_km <= min(service_radius_km, 15.0)
            and quantity <= 3
        )
        add_method(
            "same_day_priority",
            "Same-day priority",
            available=same_day_available,
            reason=None if same_day_available else "Available for nearby small orders only",
            eta_days=0,
            fee=round(base_fee + 12.0, 2),
            validation_type="photo_and_geo",
        )

        requested_method = str(
            order_payload.get("delivery_method")
            or order_payload.get("delivery_mode")
            or default_mode
        ).strip().lower()

        recommended = next((m for m in possible_methods if m["method"] == requested_method and m["available"]), None)
        if not recommended:
            if item_type == "service":
                preferred_order = ["on_site_visit", "telehealth_video", "same_day_priority"]
            else:
                preferred_order = ["courier_delivery", "same_day_priority", "pickup_counter"]
            for method_id in preferred_order:
                recommended = next((m for m in possible_methods if m["method"] == method_id and m["available"]), None)
                if recommended:
                    break
        if not recommended and possible_methods:
            recommended = possible_methods[0]

        recommended = dict(recommended or {})
        recommended["ai_reasoning"] = (
            f"Recommended {recommended.get('label', 'delivery method')} based on "
            f"{'distance ' + str(distance_km) + ' km, ' if distance_km is not None else ''}"
            f"{item_type} fulfillment constraints and supplier coverage."
        ) if recommended else "No viable delivery recommendation available."

        return {
            "supplier_location": supplier_location,
            "requested_location": requested_location,
            "distance_km": distance_km,
            "service_radius_km": round(service_radius_km, 2),
            "possible_methods": possible_methods,
            "recommended_method": recommended,
        }

    def recommend_delivery_options(
        self,
        *,
        supplier_id: str,
        offer_id: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Return location-aware delivery recommendations before checkout."""
        supplier = self.suppliers.get(supplier_id)
        if not supplier:
            raise ValueError(f"Supplier {supplier_id} not found")
        offer = self.offers.get(offer_id)
        if not offer:
            raise ValueError(f"Offer {offer_id} not found")
        if offer.get("supplier_id") != supplier_id:
            raise ValueError("Offer does not belong to requested supplier")

        payload = data or {}
        quantity = max(1, self._safe_int(payload.get("quantity"), 1))
        delivery_plan = self._build_delivery_plan(
            supplier=supplier,
            offer=offer,
            order_payload=payload,
            quantity=quantity,
        )
        return {
            "success": True,
            "supplier_id": supplier_id,
            "offer_id": offer_id,
            "delivery_plan": delivery_plan,
        }

    def validate_delivery_completion(
        self,
        *,
        order_id: str,
        actor: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Validate customer approval and release an order into settlement."""
        if order_id not in self.orders:
            raise ValueError(f"Order {order_id} not found")

        payload = data or {}
        order = self.orders[order_id]
        current_status = str(order.get("status") or "").strip().lower()
        if current_status not in {
            OrderStatus.CONFIRMED.value,
            OrderStatus.PROCESSING.value,
            OrderStatus.IN_TRANSIT.value,
            OrderStatus.DELIVERED.value,
        }:
            raise ValueError(f"Order {order_id} is not in a deliverable status")
        settlement_status = str(order.get("settlement_status") or "").strip().lower()
        if settlement_status not in {"awaiting_customer_approval", "customer_approved", "pending_admin_payout"}:
            raise ValueError("Supplier must request settlement approval before customer validation can release funds")

        proof = self._validate_customer_settlement_approval(order=order, actor=actor, data=payload)

        now = datetime.now(timezone.utc).isoformat()
        order["actual_delivery"] = now
        order["updated_date"] = now
        order["settlement_status"] = "customer_approved"
        order["settlement_phase"] = "ready_for_payout"
        order["customer_approval"] = {
            "approved": True,
            "approved_at": now,
            "approved_by": actor,
            "approval_target": proof.get("approval_target"),
            "proof": proof,
        }
        order["settlement_dispute"] = {}
        order["delivery_validation"] = {
            "validated": True,
            "validated_at": now,
            "validated_by": actor,
            "method": proof.get("validation_type"),
            "proof": proof,
        }
        if str(order.get("status") or "").strip().lower() != OrderStatus.DELIVERED.value:
            order["status"] = OrderStatus.DELIVERED.value

        self._append_settlement_message(
            order,
            author_role="customer",
            author_id=actor,
            message_type="approval",
            content=self._safe_text(payload.get("notes")) or "Customer approved the settlement request",
            metadata={
                "validation_type": proof.get("validation_type"),
                "settlement_code_validated": proof.get("settlement_code_validated"),
            },
        )
        self._notify_settlement_participants(
            order,
            event_type="settlement_approved",
            subject=f"Settlement approved for order {order_id}",
            content=(
                f"Customer approval was recorded for {order.get('item_name') or order_id}. "
                "The order has moved to pending admin payout."
            ),
            actor=actor,
            priority="normal",
            metadata={
                "validation_type": proof.get("validation_type"),
                "approval_target": proof.get("approval_target"),
            },
        )

        self._record_ledger_entry(
            entry_type="delivery_validated",
            supplier_id=order["supplier_id"],
            customer_id=order.get("customer_id"),
            order_id=order_id,
            amount=order.get("total_amount", 0.0),
            commission=order.get("commission", 0.0),
            supplier_payout=order.get("supplier_payout", 0.0),
            description=f"Delivery validated for order {order_id}",
            metadata={
                "validated_by": actor,
                "validation_type": proof.get("validation_type"),
                "proof_summary": {
                    "recipient_name": proof.get("recipient_name"),
                    "photo_url": proof.get("photo_url"),
                    "pickup_code": bool(proof.get("pickup_code")),
                    "customer_acknowledged": proof.get("customer_acknowledged"),
                },
            }
        )

        # Successful proof validation finalizes fulfillment and moves the order into settlement flow.
        completion_result = self.complete_order(order_id, completed_by=actor)
        completion_result.get("order", {}).setdefault("delivery_validation", order["delivery_validation"])

        return {
            "success": True,
            "order": completion_result.get("order", order),
            "validation": completion_result.get("order", order).get("delivery_validation", order["delivery_validation"]),
            "message": f"Delivery validated for order {order_id}",
        }

    def request_settlement_release(
        self,
        *,
        order_id: str,
        actor: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Supplier-side request that asks the customer to release settlement."""
        if order_id not in self.orders:
            raise ValueError(f"Order {order_id} not found")

        payload = data or {}
        order = self.orders[order_id]
        current_status = str(order.get("status") or "").strip().lower()
        if current_status in {OrderStatus.CANCELLED.value, OrderStatus.REFUNDED.value, OrderStatus.COMPLETED.value}:
            raise ValueError("Settlement cannot be requested for this order")
        if str(order.get("payment_status") or "").strip().lower() != "paid":
            raise ValueError("Settlement can only be requested after payment is secured")

        fulfillment_kind = str(order.get("fulfillment_kind") or "").strip().lower() or (
            "service" if str(order.get("order_type") or "").strip().lower() == "service" else "delivery"
        )
        allowed_statuses = {
            "service": {
                OrderStatus.CONFIRMED.value,
                OrderStatus.PROCESSING.value,
                OrderStatus.DELIVERED.value,
            },
            "delivery": {
                OrderStatus.PROCESSING.value,
                OrderStatus.IN_TRANSIT.value,
                OrderStatus.DELIVERED.value,
            },
        }
        if current_status not in allowed_statuses.get(fulfillment_kind, set()):
            raise ValueError(
                "Settlement can be requested only after supplier fulfillment has started"
            )

        artifacts = self._ensure_settlement_artifacts(order)
        now = datetime.now(timezone.utc).isoformat()
        validation_type = str(
            payload.get("validation_type")
            or (order.get("delivery_plan") or {}).get("recommended_method", {}).get("validation_type")
            or ("digital_attestation" if fulfillment_kind == "service" else "pod_and_geo")
        ).strip().lower()

        order["settlement_status"] = "awaiting_customer_approval"
        order["settlement_phase"] = "awaiting_customer_approval"
        order["requested_validation_type"] = validation_type
        order["settlement_request"] = {
            "requested": True,
            "requested_at": now,
            "requested_by": actor,
            "notes": self._safe_text(payload.get("notes")),
            "validation_type": validation_type,
            "fulfillment_kind": fulfillment_kind,
            "supplier_location": (
                self._coerce_location(payload.get("supplier_location"))
                or self._build_location_from_fields(payload)
                or self._build_location_from_fields(self.suppliers.get(order.get("supplier_id")))
            ),
            "settlement_code": artifacts["settlement_code"],
            "settlement_qr_data": artifacts["settlement_qr_data"],
            "settlement_qr_image_url": artifacts["settlement_qr_image_url"],
            "settlement_approval_url": artifacts["settlement_approval_url"],
        }
        order["updated_date"] = now
        order["settlement_dispute"] = {}
        self._append_settlement_message(
            order,
            author_role="supplier",
            author_id=actor,
            message_type="request",
            content=self._safe_text(payload.get("notes")) or "Supplier requested customer settlement approval",
            metadata={
                "validation_type": validation_type,
                "settlement_code": artifacts["settlement_code"],
            },
        )
        self._notify_settlement_participants(
            order,
            event_type="settlement_requested",
            subject=f"Customer approval requested for order {order_id}",
            content=(
                f"Supplier settlement approval is waiting for customer action on "
                f"{order.get('item_name') or order_id}. "
                f"Approve or dispute: {artifacts['settlement_approval_url']}"
            ),
            actor=actor,
            priority="normal",
            metadata={
                "validation_type": validation_type,
                "settlement_approval_url": artifacts["settlement_approval_url"],
            },
        )
        email_result = self._email_customer_settlement_approval(
            order,
            artifacts=artifacts,
            actor=actor,
        )

        self._record_ledger_entry(
            entry_type="settlement_requested",
            supplier_id=order["supplier_id"],
            customer_id=order.get("customer_id"),
            order_id=order_id,
            amount=order.get("total_amount", 0.0),
            commission=order.get("commission", 0.0),
            supplier_payout=order.get("supplier_payout", 0.0),
            description=f"Settlement requested for order {order_id}",
            metadata={
                "requested_by": actor,
                "validation_type": validation_type,
                "fulfillment_kind": fulfillment_kind,
                "settlement_code": artifacts["settlement_code"],
                "settlement_approval_url": artifacts["settlement_approval_url"],
                "customer_email_sent": bool(email_result.get("sent")),
            },
        )

        return self._settlement_share_payload(
            order,
            artifacts=artifacts,
            email_result=email_result,
            message=f"Customer approval requested for order {order_id}",
        )

    def _settlement_share_payload(
        self,
        order: Dict[str, Any],
        *,
        artifacts: Dict[str, str],
        email_result: Optional[Dict[str, Any]] = None,
        message: str = "",
    ) -> Dict[str, Any]:
        """Public share response: snapshot only, never the raw order or token field."""
        snapshot = self._build_settlement_snapshot(order)
        order_id = self._safe_text(order.get("id")) or snapshot.get("order_id")
        # UI expects order.id; keep a thin alias without exposing vaulted fields.
        public_order = {
            "id": order_id,
            "order_id": order_id,
            "settlement_code": artifacts.get("settlement_code"),
            "settlement_approval_url": artifacts.get("settlement_approval_url"),
            "settlement_qr_data": artifacts.get("settlement_qr_data"),
            "settlement_qr_image_url": artifacts.get("settlement_qr_image_url"),
            "settlement_status": snapshot.get("settlement_status"),
            "item_name": snapshot.get("item_name"),
            "customer_id": snapshot.get("customer_id"),
            "customer_name": snapshot.get("customer_name"),
        }
        return {
            "success": True,
            "order": public_order,
            "settlement": snapshot,
            "settlement_code": artifacts.get("settlement_code"),
            "settlement_qr_data": artifacts.get("settlement_qr_data"),
            "settlement_qr_image_url": artifacts.get("settlement_qr_image_url"),
            "settlement_approval_url": artifacts.get("settlement_approval_url"),
            "customer_email": email_result or {},
            "message": message,
        }

    def share_settlement_qr(
        self,
        *,
        order_id: str,
        actor: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Regenerate the PHINS QR / approval link and email it to the customer.

        Used by the supplier portal Show QR action during delivery approval.
        Token and code stay stable; the public URL is rewritten to phins.ai
        when a deploy-host link was previously stored. Does not start a
        settlement request — use ``request_settlement_release`` first.
        """
        if order_id not in self.orders:
            raise ValueError(f"Order {order_id} not found")

        payload = data or {}
        order = self.orders[order_id]
        settlement_status = str(order.get("settlement_status") or "").strip().lower()
        if settlement_status not in {"awaiting_customer_approval", "settlement_dispute"}:
            raise ValueError(
                "Settlement QR can be shared only while customer approval is pending. "
                "Request approval first."
            )

        artifacts = self._ensure_settlement_artifacts(order)
        order["updated_date"] = datetime.now(timezone.utc).isoformat()
        self._append_settlement_message(
            order,
            author_role="supplier",
            author_id=actor,
            message_type="qr_shared",
            content=self._safe_text(payload.get("notes"))
            or "Supplier shared the PHINS settlement QR with the customer",
            metadata={
                "settlement_code": artifacts["settlement_code"],
                "settlement_approval_url": artifacts["settlement_approval_url"],
            },
        )
        resend = bool(payload.get("resend_email") or payload.get("force_email"))
        email_result = self._email_customer_settlement_approval(
            order,
            artifacts=artifacts,
            actor=actor,
            force=resend,
        )
        return self._settlement_share_payload(
            order,
            artifacts=artifacts,
            email_result=email_result,
            message=f"Settlement QR ready for order {order_id}",
        )

    def approve_order_settlement(
        self,
        *,
        order_id: str,
        actor: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Customer-facing alias for settlement approval and validation."""
        return self.validate_delivery_completion(order_id=order_id, actor=actor, data=data)

    def dispute_order_settlement(
        self,
        *,
        order_id: str,
        actor: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Place a settlement request into dispute for admin resolution."""
        if order_id not in self.orders:
            raise ValueError(f"Order {order_id} not found")

        payload = data or {}
        order = self.orders[order_id]
        settlement_status = str(order.get("settlement_status") or "").strip().lower()
        if settlement_status not in {"awaiting_customer_approval", "settlement_dispute"}:
            raise ValueError("Only pending customer settlement approvals can be disputed")

        token = (
            payload.get("settlement_token")
            or payload.get("token")
            or payload.get("settlement_code")
            or payload.get("qr_token")
        )
        if token and not self._is_settlement_token_valid(order, token):
            raise ValueError("Invalid settlement token for this order")

        dispute_reason = self._safe_text(payload.get("reason")) or "Customer raised a settlement dispute"
        dispute_notes = self._safe_text(payload.get("notes"))
        dispute_category = self._safe_text(payload.get("category")) or "general"
        now = datetime.now(timezone.utc).isoformat()

        order["settlement_status"] = "settlement_dispute"
        order["settlement_phase"] = "awaiting_admin_resolution"
        order["updated_date"] = now
        order["settlement_dispute"] = {
            "open": True,
            "disputed_at": now,
            "disputed_by": actor,
            "reason": dispute_reason,
            "notes": dispute_notes,
            "category": dispute_category,
            "customer_requested_action": self._safe_text(payload.get("requested_action")) or "admin_review",
            "status": "open",
            "evidence": payload.get("evidence") if isinstance(payload.get("evidence"), list) else [],
            "admin_resolution": None,
        }
        self._remove_pending_settlement_entry(order.get("supplier_id"), order_id)

        self._append_settlement_message(
            order,
            author_role="customer",
            author_id=actor,
            message_type="dispute",
            content=dispute_notes or dispute_reason,
            metadata={
                "category": dispute_category,
                "requested_action": order["settlement_dispute"]["customer_requested_action"],
            },
        )
        self._notify_settlement_participants(
            order,
            event_type="settlement_disputed",
            subject=f"Settlement dispute opened for order {order_id}",
            content=(
                f"A customer dispute was submitted for {order.get('item_name') or order_id}. "
                "Admin review is required before payout can continue."
            ),
            actor=actor,
            priority="high",
            metadata={
                "category": dispute_category,
                "reason": dispute_reason,
            },
        )

        self._record_ledger_entry(
            entry_type="settlement_disputed",
            supplier_id=order["supplier_id"],
            customer_id=order.get("customer_id"),
            order_id=order_id,
            amount=order.get("total_amount", 0.0),
            commission=order.get("commission", 0.0),
            supplier_payout=order.get("supplier_payout", 0.0),
            description=f"Settlement disputed for order {order_id}",
            metadata={
                "disputed_by": actor,
                "reason": dispute_reason,
                "category": dispute_category,
            },
        )

        return {
            "success": True,
            "order": order,
            "dispute": order["settlement_dispute"],
            "message": f"Settlement dispute recorded for order {order_id}",
        }

    def resolve_settlement_dispute(
        self,
        *,
        order_id: str,
        actor: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Resolve a disputed settlement by approving or rejecting the dispute."""
        if order_id not in self.orders:
            raise ValueError(f"Order {order_id} not found")

        payload = data or {}
        order = self.orders[order_id]
        dispute = order.get("settlement_dispute") if isinstance(order.get("settlement_dispute"), dict) else {}
        if not dispute or not dispute.get("open"):
            raise ValueError("This order does not have an open settlement dispute")

        resolution = str(payload.get("resolution") or "").strip().lower()
        if resolution not in {"approve_settlement", "reject_settlement", "request_more_info"}:
            raise ValueError("resolution must be one of approve_settlement, reject_settlement, request_more_info")

        resolution_notes = self._safe_text(payload.get("notes"))
        now = datetime.now(timezone.utc).isoformat()
        dispute["open"] = resolution == "request_more_info"
        dispute["status"] = "awaiting_more_info" if resolution == "request_more_info" else "resolved"
        dispute["admin_resolution"] = {
            "resolution": resolution,
            "resolved_at": now,
            "resolved_by": actor,
            "notes": resolution_notes,
        }
        order["updated_date"] = now

        self._append_settlement_message(
            order,
            author_role="admin",
            author_id=actor,
            message_type="resolution",
            content=resolution_notes or f"Admin marked dispute as {resolution}",
            metadata={"resolution": resolution},
        )

        if resolution == "approve_settlement":
            order["settlement_status"] = "customer_approved"
            order["settlement_phase"] = "ready_for_payout"
            order["customer_approval"] = {
                "approved": True,
                "approved_at": now,
                "approved_by": actor,
                "approval_target": "admin_override",
                "proof": {
                    "validation_type": "admin_override",
                    "notes": resolution_notes,
                    "customer_acknowledged": False,
                },
            }
            result = self.complete_order(order_id, completed_by=actor)
            self._notify_settlement_participants(
                order,
                event_type="settlement_dispute_resolved",
                subject=f"Dispute resolved and payout resumed for order {order_id}",
                content=(
                    f"Admin resolved the settlement dispute for {order.get('item_name') or order_id} "
                    "and released the order back into payout flow."
                ),
                actor=actor,
                priority="normal",
                metadata={"resolution": resolution},
            )
            self._record_ledger_entry(
                entry_type="settlement_dispute_resolved",
                supplier_id=order["supplier_id"],
                customer_id=order.get("customer_id"),
                order_id=order_id,
                amount=order.get("total_amount", 0.0),
                commission=order.get("commission", 0.0),
                supplier_payout=order.get("supplier_payout", 0.0),
                description=f"Settlement dispute resolved with payout approval for order {order_id}",
                metadata={"resolved_by": actor, "resolution": resolution},
            )
            return {
                "success": True,
                "order": result.get("order", order),
                "dispute": dispute,
                "message": f"Settlement dispute resolved for order {order_id}",
            }

        if resolution == "reject_settlement":
            order["settlement_status"] = "settlement_rejected"
            order["settlement_phase"] = "closed_after_dispute"
            order["status"] = OrderStatus.DISPUTED.value
            self._notify_settlement_participants(
                order,
                event_type="settlement_dispute_rejected",
                subject=f"Settlement payout blocked for order {order_id}",
                content=(
                    f"Admin resolved the settlement dispute for {order.get('item_name') or order_id} "
                    "by rejecting the payout. Further manual action is required."
                ),
                actor=actor,
                priority="high",
                metadata={"resolution": resolution},
            )
            self._record_ledger_entry(
                entry_type="settlement_dispute_resolved",
                supplier_id=order["supplier_id"],
                customer_id=order.get("customer_id"),
                order_id=order_id,
                amount=order.get("total_amount", 0.0),
                commission=order.get("commission", 0.0),
                supplier_payout=order.get("supplier_payout", 0.0),
                description=f"Settlement dispute resolved with payout rejection for order {order_id}",
                metadata={"resolved_by": actor, "resolution": resolution},
            )
            return {
                "success": True,
                "order": order,
                "dispute": dispute,
                "message": f"Settlement dispute resolved for order {order_id}",
            }

        order["settlement_status"] = "settlement_dispute"
        order["settlement_phase"] = "awaiting_customer_response"
        self._notify_settlement_participants(
            order,
            event_type="settlement_dispute_more_info",
            subject=f"More information requested for order {order_id}",
            content=(
                f"Admin requested more information to resolve the settlement dispute for "
                f"{order.get('item_name') or order_id}."
            ),
            actor=actor,
            priority="high",
            metadata={"resolution": resolution},
        )
        return {
            "success": True,
            "order": order,
            "dispute": dispute,
            "message": f"Additional customer information requested for order {order_id}",
        }

    def add_settlement_message(
        self,
        *,
        order_id: str,
        actor_role: str,
        actor_id: str,
        content: str,
        message_type: str = "note",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Append a discussion message to an order's settlement thread."""
        if order_id not in self.orders:
            raise ValueError(f"Order {order_id} not found")
        if not self._safe_text(content):
            raise ValueError("content is required")

        order = self.orders[order_id]
        message = self._append_settlement_message(
            order,
            author_role=actor_role,
            author_id=actor_id,
            message_type=message_type,
            content=content,
            metadata=metadata,
        )
        order["updated_date"] = datetime.now(timezone.utc).isoformat()
        self._notify_settlement_participants(
            order,
            event_type="settlement_message",
            subject=f"New settlement message for order {order_id}",
            content=content,
            actor=actor_id,
            priority="normal",
            metadata={"message_type": message_type},
        )
        return {
            "success": True,
            "message": message,
            "order": order,
        }

    def get_settlement_thread(self, order_id: str) -> Dict[str, Any]:
        """Return the settlement thread/messages for a single order."""
        if order_id not in self.orders:
            raise ValueError(f"Order {order_id} not found")
        order = self.orders[order_id]
        return {
            "success": True,
            "thread": self._build_settlement_snapshot(order),
        }

    def get_public_settlement_detail(
        self,
        *,
        order_id: str,
        token: str,
    ) -> Dict[str, Any]:
        """Return settlement detail for a QR-scanned public approval page."""
        if order_id not in self.orders:
            raise ValueError(f"Order {order_id} not found")
        order = self.orders[order_id]
        if not self._is_settlement_token_valid(order, token):
            raise ValueError("Invalid settlement token for this order")
        return {
            "success": True,
            "settlement": self._build_settlement_snapshot(order),
        }

    def get_settlement_disputes(
        self,
        supplier_id: Optional[str] = None,
        *,
        status: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Return disputed settlement orders for admin or supplier review."""
        items: List[Dict[str, Any]] = []
        normalized_status = self._safe_text(status)
        for order in self.orders.values():
            if supplier_id and order.get("supplier_id") != supplier_id:
                continue
            dispute = order.get("settlement_dispute") if isinstance(order.get("settlement_dispute"), dict) else {}
            if not dispute:
                continue
            if normalized_status and str(dispute.get("status") or "").strip().lower() != normalized_status.lower():
                continue
            snapshot = self._build_settlement_snapshot(order)
            snapshot["dispute_status"] = dispute.get("status")
            items.append(snapshot)
        items.sort(
            key=lambda item: ((item.get("settlement_dispute") or {}).get("disputed_at") or item.get("updated_date") or ""),
            reverse=True,
        )
        return {
            "success": True,
            "items": items,
            "total": len(items),
        }

    def get_customer_pending_approvals(self, customer_id: str) -> Dict[str, Any]:
        """Return orders awaiting the customer's settlement approval."""
        items: List[Dict[str, Any]] = []
        for order in self.orders.values():
            if order.get("customer_id") != customer_id:
                continue
            if str(order.get("settlement_status") or "").strip().lower() != "awaiting_customer_approval":
                continue
            artifacts = self._ensure_settlement_artifacts(order, mint=False)
            settlement_request = order.get("settlement_request") if isinstance(order.get("settlement_request"), dict) else {}
            items.append({
                "order_id": order.get("id"),
                "supplier_id": order.get("supplier_id"),
                "customer_id": customer_id,
                "item_name": order.get("item_name"),
                "order_type": order.get("order_type"),
                "amount": round(float(order.get("total_amount", 0) or 0), 2),
                "supplier_payout": round(float(order.get("supplier_payout", 0) or 0), 2),
                "status": order.get("status"),
                "settlement_status": order.get("settlement_status"),
                "validation_type": settlement_request.get("validation_type"),
                "requested_at": settlement_request.get("requested_at"),
                "notes": settlement_request.get("notes"),
                "settlement_code": artifacts["settlement_code"],
                "settlement_qr_data": artifacts["settlement_qr_data"],
                "settlement_qr_image_url": artifacts["settlement_qr_image_url"],
                "settlement_approval_url": artifacts["settlement_approval_url"],
                "settlement_messages": list(order.get("settlement_messages") or []),
                "settlement_dispute": order.get("settlement_dispute") if isinstance(order.get("settlement_dispute"), dict) else {},
            })
        items.sort(key=lambda x: x.get("requested_at") or "", reverse=True)
        return {
            "success": True,
            "customer_id": customer_id,
            "items": items,
            "total": len(items),
        }

    def get_supplier_pending_releases(self, supplier_id: str) -> Dict[str, Any]:
        """Return supplier orders that are waiting for customer approval."""
        items: List[Dict[str, Any]] = []
        for order in self.orders.values():
            if order.get("supplier_id") != supplier_id:
                continue
            if str(order.get("settlement_status") or "").strip().lower() != "awaiting_customer_approval":
                continue
            artifacts = self._ensure_settlement_artifacts(order, mint=False)
            settlement_request = order.get("settlement_request") if isinstance(order.get("settlement_request"), dict) else {}
            items.append({
                "order_id": order.get("id"),
                "customer_id": order.get("customer_id"),
                "item_name": order.get("item_name"),
                "amount": round(float(order.get("supplier_payout", 0) or 0), 2),
                "requested_at": settlement_request.get("requested_at"),
                "validation_type": settlement_request.get("validation_type"),
                "settlement_code": artifacts["settlement_code"],
                "settlement_approval_url": artifacts["settlement_approval_url"],
                "settlement_qr_image_url": artifacts["settlement_qr_image_url"],
                "settlement_dispute": order.get("settlement_dispute") if isinstance(order.get("settlement_dispute"), dict) else {},
            })
        items.sort(key=lambda x: x.get("requested_at") or "", reverse=True)
        return {
            "success": True,
            "supplier_id": supplier_id,
            "items": items,
            "total": len(items),
        }

    @staticmethod
    def _normalize_percentage(value: Any, default_value: float) -> float:
        """
        Normalize percentages supplied as either decimal (0.1) or percent (10).
        """
        raw = default_value if value is None else SupplyChainEcosystemService._safe_float(value, default_value)
        if abs(raw) > 1:
            raw = raw / 100.0
        return raw

    def _build_pricing_plan(self, base_amount: float, overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Decompose a quoted catalog total into expense, profit, and discount.

        Supplier marketplace orders do not call this. A supplier bid is
        charged as bid minus commission, with no loading added on top.
        """
        payload = overrides or {}
        base = round(max(self._safe_float(base_amount, 0.0), 0.0), 2)

        expense_loading_pct = self._normalize_percentage(
            payload.get("expense_loading_pct"), self.default_expense_loading_pct
        )
        profit_margin_pct = self._normalize_percentage(
            payload.get("profit_margin_pct"), self.default_profit_margin_pct
        )
        discounted_rate_pct = self._normalize_percentage(
            payload.get("discounted_rate_pct"), self.default_discounted_rate_pct
        )

        expense_loading_amount = round(base * expense_loading_pct, 2)
        subtotal_before_profit = round(base + expense_loading_amount, 2)
        profit_margin_amount = round(subtotal_before_profit * profit_margin_pct, 2)
        gross_before_discount = round(subtotal_before_profit + profit_margin_amount, 2)
        discounted_rate_amount = round(gross_before_discount * discounted_rate_pct, 2)
        final_customer_amount = round(max(gross_before_discount - discounted_rate_amount, 0.0), 2)

        return {
            "base_amount": base,
            "expense_loading_pct": round(expense_loading_pct, 6),
            "expense_loading_amount": expense_loading_amount,
            "profit_margin_pct": round(profit_margin_pct, 6),
            "profit_margin_amount": profit_margin_amount,
            "discounted_rate_pct": round(discounted_rate_pct, 6),
            "discounted_rate_amount": discounted_rate_amount,
            "gross_before_discount": gross_before_discount,
            "final_customer_amount": final_customer_amount
        }

    @staticmethod
    def _normalize_payment_method(raw_method: Any) -> str:
        """Normalize payment method aliases into canonical values."""
        method = str(raw_method or "health_wallet").strip().lower()
        aliases = {
            "wallet": "health_wallet",
            "health": "health_wallet",
            "card": "credit_card",
            "credit": "credit_card",
            "debit": "debit_card",
            "bank": "bank_transfer",
            "ach": "bank_transfer"
        }
        return aliases.get(method, method)
    
    # =========================================================================
    # INVITATION MANAGEMENT
    # =========================================================================

    def _validated_commission_override(self, value: Any) -> Optional[float]:
        """An invitation's commission override in percent points, or None.

        A value the order pricer would not charge as written is refused here,
        so the invitation never promises a rate the supplier does not get.
        """
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        cap = float(self.fee_schedule.maximum_fee_pct)
        percent = _finite_number(value)
        if percent is None or percent <= 0.0 or percent > cap:
            raise ValueError(
                f"Commission override must be a percent above 0 and at most {cap:g} "
                "(the fee cap), for example 8 for 8%. Leave it empty for the category rate."
            )
        return percent

    def generate_invitation_code(self,
                                created_by: str,
                                supplier_type: str = None,
                                max_uses: int = 1,
                                expires_days: int = 30,
                                referrer_id: str = None,
                                commission_override: float = None,
                                notes: str = "") -> Dict[str, Any]:
        """
        Generate a new supplier invitation code.
        
        Args:
            created_by: Admin or referrer creating the code
            supplier_type: Restrict to specific supplier type (optional)
            max_uses: Maximum number of registrations allowed
            expires_days: Days until expiration
            referrer_id: If referred by existing supplier
            commission_override: Special commission rate for this invite,
                in percent points (8 is 8%). Empty is the category rate.
            notes: Internal notes
        
        Returns:
            Invitation details with code
        """
        commission_override = self._validated_commission_override(commission_override)

        # Generate unique code
        code = f"PHINS-SUP-{datetime.now().strftime('%Y%m')}-{secrets.token_hex(4).upper()}"
        
        # Ensure uniqueness
        while code in self.invitations:
            code = f"PHINS-SUP-{datetime.now().strftime('%Y%m')}-{secrets.token_hex(4).upper()}"
        
        now = datetime.now(timezone.utc)
        invitation = SupplierInvitation(
            code=code,
            created_at=now.isoformat(),
            created_by=created_by,
            supplier_type=supplier_type,
            expires_at=(now + timedelta(days=expires_days)).isoformat(),
            max_uses=max_uses,
            referrer_id=referrer_id,
            commission_override=commission_override,
            notes=notes
        )
        
        self.invitations[code] = invitation
        
        return {
            "success": True,
            "invitation": invitation.to_dict(),
            "message": f"Invitation code generated: {code}"
        }
    
    def validate_invitation_code(self, code: str) -> Dict[str, Any]:
        """
        Validate an invitation code for supplier registration.
        
        Returns:
            Validation result with invitation details if valid
        """
        invitation = self.invitations.get(code)
        
        if not invitation:
            return {
                "valid": False,
                "error": "Invalid invitation code"
            }
        
        # Convert to SupplierInvitation if it's a dict
        if isinstance(invitation, dict):
            invitation = SupplierInvitation(**invitation)
            self.invitations[code] = invitation
        
        if not invitation.is_valid():
            if invitation.status == "revoked":
                return {"valid": False, "error": "Invitation code has been revoked"}
            if invitation.used_count >= invitation.max_uses:
                return {"valid": False, "error": "Invitation code has reached maximum uses"}
            if datetime.fromisoformat(invitation.expires_at.replace('Z', '+00:00')) < datetime.now(timezone.utc):
                return {"valid": False, "error": "Invitation code has expired"}
            return {"valid": False, "error": "Invitation code is not valid"}
        
        return {
            "valid": True,
            "invitation": invitation.to_dict(),
            "supplier_type_restriction": invitation.supplier_type,
            "commission_override": invitation.commission_override,
            "referrer_id": invitation.referrer_id
        }
    
    def use_invitation_code(self, code: str, supplier_id: str) -> bool:
        """Mark invitation code as used by a supplier"""
        invitation = self.invitations.get(code)
        if not invitation:
            return False
        
        if isinstance(invitation, dict):
            invitation = SupplierInvitation(**invitation)
            self.invitations[code] = invitation
        
        invitation.used_count += 1
        invitation.used_by.append(supplier_id)
        
        if invitation.used_count >= invitation.max_uses:
            invitation.status = "used"
        
        return True
    
    def revoke_invitation(self, code: str, revoked_by: str, reason: str = "") -> Dict[str, Any]:
        """Revoke an invitation code"""
        invitation = self.invitations.get(code)
        if not invitation:
            return {"success": False, "error": "Invitation not found"}
        
        if isinstance(invitation, dict):
            invitation = SupplierInvitation(**invitation)
            self.invitations[code] = invitation
        
        invitation.status = "revoked"
        invitation.notes = f"{invitation.notes}\nRevoked by {revoked_by}: {reason}"
        
        return {"success": True, "message": f"Invitation {code} revoked"}
    
    def get_invitations(self, status: str = None, created_by: str = None) -> List[Dict]:
        """Get invitation codes with optional filtering"""
        invitations = []
        for code, inv in self.invitations.items():
            if isinstance(inv, dict):
                inv_dict = inv
            else:
                inv_dict = inv.to_dict()
            
            if status and inv_dict.get("status") != status:
                continue
            if created_by and inv_dict.get("created_by") != created_by:
                continue
            
            invitations.append(inv_dict)
        
        return sorted(invitations, key=lambda x: x.get("created_at", ""), reverse=True)
    
    # =========================================================================
    # SUPPLIER REGISTRATION (INVITATION-ONLY)
    # =========================================================================
    
    def register_supplier(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Register a new supplier with invitation code.
        
        Required fields:
        - invitation_code (required)
        - company_name (required)
        - contact_email (required)
        - contact_name (required)
        - supplier_type (required)
        - password (required)
        
        Optional fields:
        - business details, address, license, etc.
        
        Returns:
            Registration result with supplier ID
        """
        # Validate invitation code
        invitation_code = data.get("invitation_code")
        if not invitation_code:
            raise ValueError("Invitation code is required for registration")
        
        validation = self.validate_invitation_code(invitation_code)
        if not validation.get("valid"):
            raise ValueError(validation.get("error", "Invalid invitation code"))
        
        invitation_data = validation.get("invitation", {})
        
        # Check supplier type restriction
        supplier_type = data.get("supplier_type")
        if invitation_data.get("supplier_type") and invitation_data["supplier_type"] != supplier_type:
            raise ValueError(f"This invitation is restricted to {invitation_data['supplier_type']} suppliers")
        
        # Validate required fields
        required = ["company_name", "contact_email", "contact_name", "supplier_type", "password"]
        missing = [f for f in required if not data.get(f)]
        if missing:
            raise ValueError(f"Missing required fields: {', '.join(missing)}")
        
        # Check for duplicate email
        for sup in self.suppliers.values():
            if isinstance(sup, dict):
                email = sup.get("contact_email", "")
            else:
                email = getattr(sup, "contact_email", "")
            if email.lower() == data["contact_email"].lower():
                raise ValueError(f"Email {data['contact_email']} is already registered")
        
        # Generate supplier ID
        supplier_id = f"SUP-{datetime.now().strftime('%Y%m')}-{secrets.token_hex(4).upper()}"
        
        # Hash password
        salt = secrets.token_hex(32)
        password_hash = hashlib.sha256(f"{data['password']}{salt}".encode()).hexdigest()
        
        # The invitation override and the fee schedule are both percent points.
        commission_pct = _finite_number(invitation_data.get("commission_override"))
        if commission_pct is None or commission_pct <= 0.0:
            commission_pct = float(self.fee_schedule.category_adjustments.get(
                supplier_type, self.fee_schedule.base_commission_pct
            ))
        commission_rate = commission_rate_for_storage(commission_pct)
        
        now = datetime.now(timezone.utc)
        
        # Build supplier record
        supplier = {
            "id": supplier_id,
            "company_name": data["company_name"].strip(),
            "contact_email": data["contact_email"].strip().lower(),
            "contact_name": data["contact_name"].strip(),
            "contact_phone": data.get("contact_phone", "").strip() or None,
            "supplier_type": supplier_type,
            "category": self._get_category_for_type(supplier_type),
            "sub_category": data.get("sub_category"),
            "description": data.get("description", "").strip() or None,
            
            # Business details
            "business_registration_number": data.get("business_registration_number"),
            "tax_id": data.get("tax_id"),
            "license_number": data.get("license_number"),
            "license_expiry": data.get("license_expiry"),
            "insurance_certificate": data.get("insurance_certificate"),
            "insurance_expiry": data.get("insurance_expiry"),
            
            # Location
            "address": data.get("address"),
            "city": data.get("city"),
            "state": data.get("state"),
            "country": data.get("country", "United States"),
            "postal_code": data.get("postal_code"),
            "latitude": data.get("latitude"),
            "longitude": data.get("longitude"),
            "service_radius_km": data.get("service_radius_km", 50),
            
            # Website/contact
            "website": data.get("website"),
            
            # Services/Products
            "services_offered": json.dumps(data.get("services_offered", [])),
            "products_offered": json.dumps(data.get("products_offered", [])),
            "operating_hours": json.dumps(data.get("operating_hours", {})),
            
            # Authentication
            "password_hash": password_hash,
            "password_salt": salt,
            "portal_active": False,  # Activated after approval
            "last_login": None,
            
            # Invitation tracking
            "invitation_code": invitation_code,
            "referrer_id": invitation_data.get("referrer_id"),
            
            # Status
            "status": SupplierStatus.PENDING.value,
            "application_date": now.isoformat(),
            "review_date": None,
            "approval_date": None,
            "approved_by": None,
            "rejection_reason": None,
            
            # Commission and billing
            "commission_rate": commission_rate,
            "settlement_frequency": data.get("settlement_frequency", SettlementFrequency.WEEKLY.value),
            "bank_details": json.dumps(data.get("bank_details", {})) if data.get("bank_details") else None,
            "crypto_wallet": data.get("crypto_wallet"),
            
            # Performance metrics
            "total_orders": 0,
            "completed_orders": 0,
            "total_revenue": 0.0,
            "total_commission_paid": 0.0,
            "average_rating": 0.0,
            "total_reviews": 0,
            "dispute_count": 0,
            "on_time_delivery_rate": 100.0,
            
            # B2B/B2C stats
            "b2b_orders": 0,
            "b2c_orders": 0,
            "b2b_revenue": 0.0,
            "b2c_revenue": 0.0,
            
            # Timestamps
            "created_date": now.isoformat(),
            "updated_date": now.isoformat()
        }
        
        # Perform AI risk assessment
        ai_assessment = self._assess_supplier_risk(supplier)
        supplier["ai_risk_score"] = ai_assessment["risk_score"]
        supplier["ai_trust_score"] = ai_assessment["trust_score"]
        supplier["ai_recommendation"] = ai_assessment["recommendation"]
        supplier["ai_assessment_date"] = now.isoformat()
        supplier["ai_assessment_notes"] = json.dumps(ai_assessment["notes"])
        
        # Store supplier
        self.suppliers[supplier_id] = supplier
        
        # Mark invitation as used
        self.use_invitation_code(invitation_code, supplier_id)
        
        # Record on ledger
        self._record_ledger_entry(
            entry_type="supplier_registration",
            supplier_id=supplier_id,
            amount=0,
            description=f"Supplier registration: {supplier['company_name']}",
            metadata={
                "company_name": supplier["company_name"],
                "supplier_type": supplier_type,
                "invitation_code": invitation_code,
                "ai_recommendation": ai_assessment["recommendation"]
            }
        )
        
        return {
            "success": True,
            "supplier_id": supplier_id,
            "status": supplier["status"],
            "ai_recommendation": ai_assessment["recommendation"],
            "commission_rate": commission_rate,
            **self.supplier_commission_terms(supplier),
            "message": f"Application submitted successfully. ID: {supplier_id}"
        }
    
    def _get_category_for_type(self, supplier_type: str) -> str:
        """Get category for supplier type"""
        categories = {
            SupplierType.DOCTOR.value: "medical",
            SupplierType.LAWYER.value: "legal",
            SupplierType.PHARMACY.value: "medical",
            SupplierType.DELIVERY.value: "logistics",
            SupplierType.HOSPITAL.value: "medical",
            SupplierType.CLINIC.value: "medical",
            SupplierType.LABORATORY.value: "medical",
            SupplierType.EQUIPMENT.value: "medical",
            SupplierType.WELLNESS.value: "health",
            SupplierType.FINANCIAL.value: "financial",
            SupplierType.TECH_PROVIDER.value: "tech"
        }
        return categories.get(supplier_type, "other")
    
    def _assess_supplier_risk(self, supplier: Dict) -> Dict:
        """AI-powered risk assessment for supplier"""
        risk_factors = []
        trust_factors = []
        base_risk = 0.3
        base_trust = 0.7
        
        # Business info completeness
        info_fields = ["company_name", "contact_name", "contact_email", "address", "city", "country"]
        filled = sum(1 for f in info_fields if supplier.get(f))
        completeness = filled / len(info_fields)
        
        if completeness >= 0.9:
            trust_factors.append({"factor": "complete_business_info", "impact": 0.1})
            base_trust += 0.1
        elif completeness < 0.7:
            risk_factors.append({"factor": "incomplete_business_info", "impact": 0.15})
            base_risk += 0.15
        
        # License check for regulated industries
        regulated_types = [SupplierType.DOCTOR.value, SupplierType.PHARMACY.value, 
                          SupplierType.LAWYER.value, SupplierType.HOSPITAL.value]
        if supplier.get("supplier_type") in regulated_types:
            if supplier.get("license_number"):
                trust_factors.append({"factor": "license_provided", "impact": 0.15})
                base_trust += 0.15
            else:
                risk_factors.append({"factor": "missing_required_license", "impact": 0.25})
                base_risk += 0.25
        
        # Business registration
        if supplier.get("business_registration_number"):
            trust_factors.append({"factor": "business_registered", "impact": 0.1})
            base_trust += 0.1
        else:
            risk_factors.append({"factor": "no_registration", "impact": 0.1})
            base_risk += 0.1
        
        # Referral bonus
        if supplier.get("referrer_id"):
            trust_factors.append({"factor": "referred_by_partner", "impact": 0.05})
            base_trust += 0.05
        
        # Normalize scores
        risk_score = min(max(base_risk, 0), 1)
        trust_score = min(max(base_trust, 0), 1)
        
        # Determine recommendation
        if trust_score >= 0.8 and risk_score <= 0.3:
            recommendation = "approve"
        elif risk_score >= 0.6 or trust_score <= 0.4:
            recommendation = "reject"
        else:
            recommendation = "review"
        
        return {
            "risk_score": round(risk_score, 3),
            "trust_score": round(trust_score, 3),
            "recommendation": recommendation,
            "notes": {
                "risk_factors": risk_factors,
                "trust_factors": trust_factors,
                "completeness": completeness
            }
        }
    
    # =========================================================================
    # SUPPLIER APPROVAL WORKFLOW
    # =========================================================================
    
    def approve_supplier(self, supplier_id: str, approved_by: str, notes: str = "") -> Dict[str, Any]:
        """Approve a pending supplier application"""
        if supplier_id not in self.suppliers:
            raise ValueError(f"Supplier {supplier_id} not found")
        
        supplier = self.suppliers[supplier_id]
        if supplier["status"] not in [SupplierStatus.PENDING.value, SupplierStatus.UNDER_REVIEW.value]:
            raise ValueError(f"Supplier is already {supplier['status']}")
        
        now = datetime.now(timezone.utc)
        supplier["status"] = SupplierStatus.APPROVED.value
        supplier["approval_date"] = now.isoformat()
        supplier["approved_by"] = approved_by
        supplier["portal_active"] = True
        supplier["updated_date"] = now.isoformat()
        
        # Record on ledger
        self._record_ledger_entry(
            entry_type="supplier_approval",
            supplier_id=supplier_id,
            amount=0,
            description=f"Supplier approved: {supplier['company_name']}",
            metadata={"approved_by": approved_by, "notes": notes}
        )
        
        return {
            "success": True,
            "supplier_id": supplier_id,
            "status": SupplierStatus.APPROVED.value,
            "message": f"Supplier {supplier['company_name']} approved successfully"
        }
    
    def reject_supplier(self, supplier_id: str, rejected_by: str, reason: str) -> Dict[str, Any]:
        """Reject a supplier application"""
        if supplier_id not in self.suppliers:
            raise ValueError(f"Supplier {supplier_id} not found")
        
        if not reason:
            raise ValueError("Rejection reason is required")
        
        supplier = self.suppliers[supplier_id]
        if supplier["status"] not in [SupplierStatus.PENDING.value, SupplierStatus.UNDER_REVIEW.value]:
            raise ValueError(f"Supplier is already {supplier['status']}")
        
        now = datetime.now(timezone.utc)
        supplier["status"] = SupplierStatus.REJECTED.value
        supplier["rejection_reason"] = reason
        supplier["review_date"] = now.isoformat()
        supplier["portal_active"] = False
        supplier["updated_date"] = now.isoformat()
        
        # Record on ledger
        self._record_ledger_entry(
            entry_type="supplier_rejection",
            supplier_id=supplier_id,
            amount=0,
            description=f"Supplier rejected: {supplier['company_name']}",
            metadata={"rejected_by": rejected_by, "reason": reason}
        )
        
        return {
            "success": True,
            "supplier_id": supplier_id,
            "status": SupplierStatus.REJECTED.value,
            "message": f"Supplier {supplier['company_name']} rejected"
        }

    # =========================================================================
    # OFFER MANAGEMENT
    # =========================================================================

    def upsert_offer(self, supplier_id: str, data: Dict[str, Any], actor: str = "system") -> Dict[str, Any]:
        """
        Create or update a supplier offer with delivery/billing metadata.
        Only approved suppliers may publish offers to the marketplace.
        """
        supplier = self.suppliers.get(supplier_id)
        if not supplier:
            raise ValueError(f"Supplier {supplier_id} not found")
        if supplier.get("status") != SupplierStatus.APPROVED.value:
            raise ValueError("Only approved suppliers can publish offers")

        offer_id = str(data.get("id") or "").strip()
        if not offer_id:
            offer_id = f"OFF-{datetime.now().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3).upper()}"
        if offer_id in PLATFORM_CATALOG_OFFER_IDS:
            raise ValueError("This offer id is reserved for a platform catalog product")

        existing = self.offers.get(offer_id)
        if existing and existing.get("supplier_id") != supplier_id:
            raise ValueError("Offer belongs to a different supplier")

        name = str(data.get("name") or "").strip()
        category = str(data.get("category") or "").strip().lower()
        item_type = str(data.get("item_type") or "product").strip().lower()
        if item_type not in ("service", "product"):
            raise ValueError("item_type must be 'service' or 'product'")
        if not name:
            raise ValueError("Offer name is required")
        if not category:
            raise ValueError("Offer category is required")

        price = self._safe_float(data.get("price"), -1)
        if price < 0:
            raise ValueError("Offer price must be non-negative")

        wallet_compatible = data.get("wallet_compatible")
        if isinstance(wallet_compatible, str):
            try:
                wallet_compatible = json.loads(wallet_compatible)
            except Exception:
                wallet_compatible = []
        if not isinstance(wallet_compatible, list):
            wallet_compatible = []
        wallet_compatible = sorted({
            str(w).strip().lower()
            for w in wallet_compatible
            if str(w).strip()
        })
        if not wallet_compatible:
            wallet_compatible = ["health"]

        raw_delivery_config = data.get("delivery_config") if isinstance(data.get("delivery_config"), dict) else {}
        delivery_mode = str(
            raw_delivery_config.get("mode")
            or data.get("delivery_mode")
            or ("on_site" if item_type == "service" else "delivery")
        ).strip().lower()
        delivery_eta_days = max(
            0,
            self._safe_int(
                raw_delivery_config.get("eta_days", data.get("delivery_eta_days", data.get("delivery_days", 0))),
                0
            )
        )
        delivery_fee = round(
            max(0.0, self._safe_float(raw_delivery_config.get("fee", data.get("delivery_fee", 0.0)), 0.0)), 2
        )
        delivery_notes = str(raw_delivery_config.get("notes") or data.get("delivery_notes") or "").strip() or None

        raw_billing_config = data.get("billing_config") if isinstance(data.get("billing_config"), dict) else {}
        tax_rate_pct = self._normalize_percentage(
            raw_billing_config.get("tax_rate_pct", data.get("tax_rate_pct", data.get("tax_rate", 0.0))), 0.0
        )
        billing_cycle = str(raw_billing_config.get("billing_cycle") or data.get("billing_cycle") or "one_time").strip().lower()
        billing_terms = str(raw_billing_config.get("billing_terms") or data.get("billing_terms") or "").strip() or None
        invoice_supported = bool(raw_billing_config.get("invoice_supported", data.get("invoice_supported", True)))

        delivery_config = {
            "mode": delivery_mode,
            "eta_days": delivery_eta_days,
            "fee": delivery_fee,
            "notes": delivery_notes
        }
        billing_config = {
            "billing_cycle": billing_cycle,
            "billing_terms": billing_terms,
            "invoice_supported": invoice_supported,
            "tax_rate_pct": round(tax_rate_pct, 6)
        }

        now = datetime.now(timezone.utc).isoformat()
        created_date = (existing or {}).get("created_date") or (existing or {}).get("created_at") or now
        offer_approved_on = (existing or {}).get("offer_approved_on") or now
        offer_active = bool(data.get("active", True))

        # Media gallery handling (photos/videos uploaded via the supplier portal).
        # Preserve existing media unless the caller explicitly provides a new
        # list. This protects integrity for upsert payloads that omit `media`.
        existing_media = (existing or {}).get("media")
        if isinstance(existing_media, str):
            try:
                existing_media = json.loads(existing_media)
            except Exception:
                existing_media = []
        if not isinstance(existing_media, list):
            existing_media = []

        media_provided = "media" in data
        if media_provided:
            incoming_media = data.get("media")
            if isinstance(incoming_media, str):
                try:
                    incoming_media = json.loads(incoming_media)
                except Exception:
                    incoming_media = []
            if not isinstance(incoming_media, list):
                incoming_media = []
            # SECURITY: only accept media that was produced by this offer's
            # upload pipeline (served from /media-files/supplier-offers/<id>/).
            # This prevents attaching another offer's assets or arbitrary
            # external URLs that bypass the upload size/type/ownership checks.
            allowed_media_prefix = f"/media-files/supplier-offers/{offer_id}/"
            sanitized_media: list = []
            for item in incoming_media:
                if not isinstance(item, dict):
                    continue
                url = str(item.get("url") or "").strip()
                if not url or not url.startswith(allowed_media_prefix):
                    continue
                # Reject path traversal: a URL can satisfy the prefix yet still
                # contain ".." segments that escape the offer's media tree when
                # later resolved to a filesystem path during deletion.
                if ".." in url.split("/"):
                    continue
                media_type = str(item.get("type") or "image").strip().lower()
                if media_type not in ("image", "video"):
                    media_type = "image"
                sanitized_media.append({
                    "id": str(item.get("id") or "").strip() or None,
                    "type": media_type,
                    "url": url,
                    "filename": str(item.get("filename") or "").strip() or None,
                    "mime_type": str(item.get("mime_type") or "").strip() or None,
                    "size_bytes": self._safe_int(item.get("size_bytes"), 0),
                    "sha256": str(item.get("sha256") or "").strip() or None,
                    "alt_text": str(item.get("alt_text") or "").strip() or None,
                    "uploaded_at": str(item.get("uploaded_at") or "").strip() or None,
                    "uploaded_by": str(item.get("uploaded_by") or "").strip() or None,
                })
            media_list = sanitized_media
        else:
            media_list = existing_media

        # Primary image: explicit image_url wins, else first image in gallery,
        # else preserve existing.
        explicit_image = str(data.get("image_url") or "").strip() or None
        if explicit_image:
            image_url = explicit_image
        else:
            first_image = next(
                (m.get("url") for m in media_list if isinstance(m, dict) and m.get("type") == "image"),
                None,
            )
            # When the caller explicitly replaces the gallery, the primary image
            # must reflect the new media. Falling back to the prior image_url here
            # would leave it pointing at files no longer present in `media`.
            if media_provided:
                image_url = first_image
            else:
                image_url = first_image or (existing or {}).get("image_url")

        offer = {
            "id": offer_id,
            "supplier_id": supplier_id,
            "name": name,
            "description": str(data.get("description") or "").strip() or None,
            "item_type": item_type,
            "category": category,
            "sub_category": str(data.get("sub_category") or "").strip() or None,
            "price": round(price, 2),
            "currency": str(data.get("currency") or "USD").strip().upper(),
            "unit": str(data.get("unit") or "per_item").strip().lower(),
            "min_quantity": max(1, self._safe_int(data.get("min_quantity"), 1)),
            "max_quantity": (
                max(1, self._safe_int(data.get("max_quantity"), 0))
                if data.get("max_quantity") is not None and str(data.get("max_quantity")).strip() != ""
                else None
            ),
            "wallet_compatible": wallet_compatible,
            "active": offer_active,
            "featured": bool(data.get("featured", (existing or {}).get("featured", False))),
            "image_url": image_url,
            "media": media_list,
            "delivery_config": delivery_config,
            "billing_config": billing_config,
            "delivery_mode": delivery_mode,
            "delivery_eta_days": delivery_eta_days,
            "delivery_fee": delivery_fee,
            "billing_cycle": billing_cycle,
            "billing_terms": billing_terms,
            "invoice_supported": invoice_supported,
            "tax_rate_pct": round(tax_rate_pct, 6),
            "supplier_approved_on": supplier.get("approval_date"),
            "offer_status": "approved" if offer_active else "inactive",
            "offer_approved_on": offer_approved_on,
            "created_date": created_date,
            "updated_date": now,
            "created_at": created_date,
            "updated_at": now,
            "updated_by": actor,
            "total_orders": self._safe_int((existing or {}).get("total_orders"), 0),
            "total_revenue": round(self._safe_float((existing or {}).get("total_revenue"), 0.0), 2),
            "average_rating": self._safe_float((existing or {}).get("average_rating"), 0.0)
        }

        self.offers[offer_id] = offer

        media_count = len(media_list)
        media_image_count = sum(1 for m in media_list if isinstance(m, dict) and m.get("type") == "image")
        media_video_count = sum(1 for m in media_list if isinstance(m, dict) and m.get("type") == "video")

        self._record_ledger_entry(
            entry_type="offer_upsert",
            supplier_id=supplier_id,
            amount=offer["price"],
            description=f"Offer upsert: {offer['name']}",
            metadata={
                "offer_id": offer_id,
                "category": offer["category"],
                "item_type": offer["item_type"],
                "active": offer["active"],
                "delivery_mode": delivery_mode,
                "billing_cycle": billing_cycle,
                "updated_by": actor,
                "media_count": media_count,
                "media_image_count": media_image_count,
                "media_video_count": media_video_count,
            }
        )

        return {
            "success": True,
            "offer_id": offer_id,
            "offer": offer,
            "message": "Offer saved successfully"
        }

    def deactivate_offer(self, supplier_id: str, offer_id: str, actor: str = "system") -> Dict[str, Any]:
        """Soft deactivate an offer to preserve ledger and reporting integrity."""
        offer = self.offers.get(offer_id)
        if not offer:
            raise ValueError(f"Offer {offer_id} not found")
        if offer.get("supplier_id") != supplier_id:
            raise ValueError("Offer belongs to a different supplier")

        now = datetime.now(timezone.utc).isoformat()
        offer["active"] = False
        offer["offer_status"] = "inactive"
        offer["updated_date"] = now
        offer["updated_at"] = now
        offer["updated_by"] = actor

        self._record_ledger_entry(
            entry_type="offer_deactivate",
            supplier_id=supplier_id,
            amount=0.0,
            description=f"Offer deactivated: {offer.get('name', offer_id)}",
            metadata={"offer_id": offer_id, "updated_by": actor}
        )

        return {
            "success": True,
            "offer_id": offer_id,
            "message": "Offer deactivated successfully"
        }
    
    # =========================================================================
    # FEE SCHEDULE MANAGEMENT
    # =========================================================================
    
    def get_fee_schedule(self) -> Dict:
        """Get current fee schedule"""
        return self.fee_schedule.to_dict()
    
    def update_fee_schedule(self, updates: Dict, updated_by: str) -> Dict[str, Any]:
        """
        Update fee schedule (admin only).
        
        Updateable fields:
        - base_commission_pct: Default commission rate
        - category_adjustments: Dict of supplier_type -> commission %
        - volume_discounts: List of volume tier discounts
        - promotional_rates: List of promo codes

        Every rate is percent points (11 is 11%). The whole update is checked
        before any field is changed, so a refused update changes nothing.
        """
        if not isinstance(updates, dict):
            raise ValueError("Fee schedule update must be an object")
        staged: Dict[str, Any] = {}

        if "base_commission_pct" in updates:
            staged["base_commission_pct"] = _schedule_number(
                "base_commission_pct", updates["base_commission_pct"], 100.0)

        if "category_adjustments" in updates:
            categories = updates["category_adjustments"]
            if not isinstance(categories, dict):
                raise ValueError("category_adjustments must be an object of supplier type to percent")
            staged["category_adjustments"] = {
                str(supplier_type): _schedule_number(f"category_adjustments.{supplier_type}", rate, 100.0)
                for supplier_type, rate in categories.items()
            }

        if "volume_discounts" in updates:
            tiers = updates["volume_discounts"]
            if not isinstance(tiers, list) or not all(isinstance(tier, dict) for tier in tiers):
                raise ValueError("volume_discounts must be a list of tiers")
            staged["volume_discounts"] = [
                {
                    **tier,
                    "monthly_volume_min": _schedule_number(
                        "volume_discounts.monthly_volume_min", tier.get("monthly_volume_min")),
                    "discount_pct": _schedule_number(
                        "volume_discounts.discount_pct", tier.get("discount_pct"), 100.0),
                }
                for tier in tiers
            ]

        if "promotional_rates" in updates:
            promos = updates["promotional_rates"]
            if not isinstance(promos, list) or not all(isinstance(promo, dict) for promo in promos):
                raise ValueError("promotional_rates must be a list of promo codes")
            staged["promotional_rates"] = [
                {
                    **promo,
                    "discount_pct": _schedule_number(
                        "promotional_rates.discount_pct", promo.get("discount_pct", 0), 100.0),
                }
                for promo in promos
            ]

        if "minimum_fee" in updates:
            staged["minimum_fee"] = _schedule_number("minimum_fee", updates["minimum_fee"])

        if "maximum_fee_pct" in updates:
            staged["maximum_fee_pct"] = _schedule_number(
                "maximum_fee_pct", updates["maximum_fee_pct"], 100.0)

        for name, value in staged.items():
            if name == "category_adjustments":
                self.fee_schedule.category_adjustments.update(value)
            else:
                setattr(self.fee_schedule, name, value)

        # Record change
        self._record_ledger_entry(
            entry_type="fee_schedule_update",
            supplier_id="SYSTEM",
            amount=0,
            description="Fee schedule updated",
            metadata={"updates": updates, "updated_by": updated_by}
        )
        
        return {
            "success": True,
            "fee_schedule": self.fee_schedule.to_dict(),
            "message": "Fee schedule updated"
        }
    
    def calculate_order_fees(self, supplier_id: str, amount: float, 
                            promo_code: str = None) -> Dict:
        """Calculate fees for an order.

        Honours a supplier locked ``commission_rate`` when present (invitation
        / approval snapshot), read through ``commission_rate_percent`` so the
        supply-chain book and the legacy fraction rows are on one scale.
        """
        supplier = self.suppliers.get(supplier_id)
        if not supplier:
            raise ValueError(f"Supplier {supplier_id} not found")
        
        supplier_type = supplier.get("supplier_type", "other")
        created_raw = str(supplier.get("created_date") or supplier.get("application_date") or "")
        try:
            created_dt = datetime.fromisoformat(created_raw.replace('Z', '+00:00'))
        except Exception:
            created_dt = datetime.now(timezone.utc)
        if created_dt.tzinfo is None:
            created_dt = created_dt.replace(tzinfo=timezone.utc)
        now_dt = datetime.now(created_dt.tzinfo)
        days_active = max(1, (now_dt - created_dt).days)
        monthly_volume = self._safe_float(supplier.get("total_revenue"), 0.0) / max(1, days_active / 30)

        return self.fee_schedule.calculate_commission(
            amount=amount,
            supplier_type=supplier_type,
            monthly_volume=monthly_volume,
            promo_code=promo_code,
            rate_override=self._locked_commission_percent(supplier),
        )

    def _invitation_override_percent(self, supplier: Dict) -> Optional[float]:
        """The percent typed on the invitation this supplier registered with."""
        invitation = self.invitations.get(supplier.get("invitation_code") or "")
        supplier_id = supplier.get("id")
        if invitation is None and supplier_id:
            # A supplier reloaded from the database does not carry its code.
            for candidate in self.invitations.values():
                used_by = (candidate.get("used_by") if isinstance(candidate, dict)
                           else getattr(candidate, "used_by", None))
                if isinstance(used_by, (list, tuple)) and supplier_id in used_by:
                    invitation = candidate
                    break
        if invitation is None:
            return None
        if isinstance(invitation, dict):
            return _finite_number(invitation.get("commission_override"))
        return _finite_number(getattr(invitation, "commission_override", None))

    def _locked_commission_percent(self, supplier: Dict) -> Optional[float]:
        """The supplier's own commission lock in percent points, or None."""
        raw_rate = supplier.get("commission_rate")
        if raw_rate is None or str(raw_rate).strip() == "":
            raw_rate = supplier.get("commission_override")
        stored = _finite_number(raw_rate)
        if stored is not None and 0.0 < stored < 1.0:
            # Before sub-1% locks were stored as a fraction, registration
            # copied the invitation's percent as typed. The invitation is the
            # record of that unit: an equal stored value is that percent.
            typed = self._invitation_override_percent(supplier)
            if typed is not None and abs(typed - stored) < 1e-9:
                return round(stored, 6)
        return commission_rate_percent(raw_rate)

    def supplier_commission_terms(self, supplier: Dict) -> Dict[str, Any]:
        """The commission rate this supplier's orders start from, in percent points.

        It is the rate ``calculate_order_fees`` charges before a volume or
        promotional discount: the supplier's own lock when one is stored,
        else the fee schedule's rate for the supplier type, and never above
        the fee cap. Nothing is written.
        """
        locked = self._locked_commission_percent(supplier)
        if locked is not None:
            rate, source = locked, "supplier_lock"
        else:
            rate = _finite_number(self.fee_schedule.category_adjustments.get(
                supplier.get("supplier_type", "other"), self.fee_schedule.base_commission_pct
            )) or 0.0
            source = "fee_schedule"
        charged = min(max(rate, 0.0), float(self.fee_schedule.maximum_fee_pct))
        return {
            "commission_rate_pct": round(charged, 6),
            "commission_rate_source": source,
            "commission_rate_capped": charged < rate,
        }
    
    # =========================================================================
    # ORDER PROCESSING WITH HEALTH WALLET INTEGRATION
    # =========================================================================
    
    def create_order(self, customer_id: str, supplier_id: str, 
                    offer_id: str, data: Dict) -> Dict[str, Any]:
        """
        Create an order from customer to supplier.
        Integrates with health wallet for payment.
        
        Args:
            customer_id: Customer placing order
            supplier_id: Supplier fulfilling order
            offer_id: Product/service offer ID
            data: Order details (quantity, delivery_address, etc.)
        
        Returns:
            Order details with payment breakdown
        """
        # Get offer first so supplier can be inferred safely
        offer = self.offers.get(offer_id)
        if not offer:
            raise ValueError(f"Offer {offer_id} not found")
        if not offer.get("active", True):
            raise ValueError("This offer is no longer available")

        inferred_supplier_id = supplier_id or offer.get("supplier_id")
        if not inferred_supplier_id:
            raise ValueError("supplier_id is required")
        if offer.get("supplier_id") and offer.get("supplier_id") != inferred_supplier_id:
            raise ValueError("Offer does not belong to requested supplier")
        supplier_id = inferred_supplier_id

        # Validate supplier
        supplier = self.suppliers.get(supplier_id)
        if not supplier:
            raise ValueError(f"Supplier {supplier_id} not found")
        if supplier.get("status") != SupplierStatus.APPROVED.value:
            raise ValueError("Supplier is not active")

        # Validate quantity
        quantity = max(1, self._safe_int(data.get("quantity"), 1))
        min_qty = max(1, self._safe_int(offer.get("min_quantity"), 1))
        max_qty = self._safe_int(offer.get("max_quantity"), 0) if offer.get("max_quantity") is not None else 0
        if quantity < min_qty:
            raise ValueError(f"Minimum quantity is {min_qty}")
        if max_qty and quantity > max_qty:
            raise ValueError(f"Maximum quantity is {max_qty}")

        # The supplier bid is the customer price. Commission is charged
        # out of that bid. Expense loading and profit sit on the premium
        # kernel; they are not a markup on a marketplace offer. Client
        # loading, margin, and discount fields cannot raise the price.
        unit_price = round(max(self._safe_float(offer.get("price"), 0.0), 0.0), 2)
        base_amount = round(unit_price * quantity, 2)
        fee_calc = self.calculate_order_fees(supplier_id, base_amount, data.get("promo_code"))
        commission = round(min(max(self._safe_float(fee_calc.get("commission"), 0.0), 0.0), base_amount), 2)
        supplier_payout = round(base_amount - commission, 2)
        fee_calc["amount"] = base_amount
        fee_calc["commission"] = commission
        fee_calc["supplier_payout"] = supplier_payout
        pricing_plan = {
            "base_amount": base_amount,
            "expense_loading_pct": 0.0,
            "expense_loading_amount": 0.0,
            "profit_margin_pct": 0.0,
            "profit_margin_amount": 0.0,
            "discounted_rate_pct": 0.0,
            "discounted_rate_amount": 0.0,
            "gross_before_discount": base_amount,
            "final_customer_amount": base_amount,
            "commission": commission,
            "supplier_payout": supplier_payout,
            "price_source": "supplier_bid",
            "markup_applied": False,
        }
        total_amount = base_amount

        payment_method = self._normalize_payment_method(data.get("payment_method", "health_wallet"))
        wallet_deduction = 0.0
        external_payment_amount = 0.0
        external_payment_method = None
        out_of_pocket = total_amount
        payment_status = "pending"

        wallet_methods = {"health_wallet"}

        if payment_method in wallet_methods:
            wallet = self.health_wallets.get(customer_id, {})
            wallet_balance = self._safe_float(wallet.get("balance"), 0.0)
            wallet_deduction = round(min(total_amount, wallet_balance), 2)
            out_of_pocket = round(total_amount - wallet_deduction, 2)

            if out_of_pocket > 0:
                if bool(data.get("allow_credit_fallback", True)):
                    external_payment_method = self._normalize_payment_method(
                        data.get("fallback_payment_method", "credit_card")
                    )
                    if external_payment_method in wallet_methods:
                        external_payment_method = "credit_card"
                    external_payment_amount = out_of_pocket
                    payment_status = "paid"
                else:
                    payment_status = "partially_paid"
            else:
                payment_status = "paid"
        elif payment_method == "mixed":
            wallet = self.health_wallets.get(customer_id, {})
            wallet_balance = self._safe_float(wallet.get("balance"), 0.0)
            requested_wallet = self._safe_float(data.get("wallet_amount"), wallet_balance)
            wallet_deduction = round(min(requested_wallet, wallet_balance, total_amount), 2)
            out_of_pocket = round(total_amount - wallet_deduction, 2)
            if out_of_pocket > 0:
                external_payment_method = self._normalize_payment_method(
                    data.get("external_payment_method", "credit_card")
                )
                if external_payment_method in wallet_methods:
                    external_payment_method = "credit_card"
                external_payment_amount = out_of_pocket
            payment_status = "paid"
        else:
            # Direct external payment path (credit/debit/bank/etc.)
            external_payment_method = payment_method
            external_payment_amount = total_amount
            payment_status = "paid"
            out_of_pocket = total_amount

        # Determine B2B or B2C
        is_b2b = bool(data.get("is_b2b", False) or data.get("business_customer", False))

        # Generate order ID
        order_id = f"ORD-{datetime.now().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4).upper()}"
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()

        delivery_config = offer.get("delivery_config") if isinstance(offer.get("delivery_config"), dict) else {}
        billing_config = offer.get("billing_config") if isinstance(offer.get("billing_config"), dict) else {}
        delivery_plan = self._build_delivery_plan(
            supplier=supplier,
            offer=offer,
            order_payload=data,
            quantity=quantity,
        )
        recommended_method = delivery_plan.get("recommended_method") if isinstance(delivery_plan.get("recommended_method"), dict) else {}
        delivery_eta_days = self._safe_int(
            recommended_method.get("eta_days", delivery_config.get("eta_days")),
            0,
        )
        estimated_delivery = (now + timedelta(days=delivery_eta_days)).isoformat() if delivery_eta_days > 0 else None
        delivery_method = self._safe_text(
            data.get("delivery_method")
            or recommended_method.get("method")
            or delivery_config.get("mode")
        )
        delivery_validation_code = f"DLV-{secrets.token_hex(3).upper()}"

        order = {
            "id": order_id,
            "supplier_id": supplier_id,
            "customer_id": customer_id,
            "offer_id": offer_id,
            "order_type": offer.get("item_type", "service"),
            "item_name": offer.get("name"),
            "item_description": offer.get("description"),
            "quantity": quantity,
            "unit_price": unit_price,
            "base_amount": base_amount,
            "total_amount": total_amount,
            "pricing_plan": pricing_plan,
            "expense_loading_pct": pricing_plan["expense_loading_pct"],
            "expense_loading_amount": pricing_plan["expense_loading_amount"],
            "profit_margin_pct": pricing_plan["profit_margin_pct"],
            "profit_margin_amount": pricing_plan["profit_margin_amount"],
            "discounted_rate_pct": pricing_plan["discounted_rate_pct"],
            "discounted_rate_amount": pricing_plan["discounted_rate_amount"],
            "gross_before_discount": pricing_plan["gross_before_discount"],
            "commission": commission,
            "platform_fee": commission,
            "commission_rate_pct": fee_calc["effective_rate_pct"],
            "supplier_payout": supplier_payout,
            "payment_method": payment_method,
            "payment_status": payment_status,
            "payment_date": now_iso if payment_status == "paid" else None,
            "wallet_deduction": wallet_deduction,
            "out_of_pocket": out_of_pocket,
            "external_payment_method": external_payment_method,
            "external_payment_amount": external_payment_amount,
            "external_payment_reference": data.get("payment_reference"),
            "promo_code": data.get("promo_code"),
            "status": OrderStatus.PENDING.value,
            "delivery_address": data.get("delivery_address"),
            "delivery_notes": data.get("delivery_notes"),
            "delivery_config": delivery_config,
            "delivery_plan": delivery_plan,
            "delivery_method": delivery_method,
            "delivery_validation_code": delivery_validation_code,
            "billing_config": billing_config,
            "billing_terms": billing_config.get("billing_terms") or data.get("billing_terms"),
            "scheduled_date": data.get("scheduled_date"),
            "estimated_delivery": estimated_delivery,
            "supplier_approved_on": supplier.get("approval_date"),
            "offer_approved_on": offer.get("offer_approved_on"),
            "is_b2b": is_b2b,
            "business_name": data.get("business_name") if is_b2b else None,
            "created_date": now_iso,
            "updated_date": now_iso
        }

        # Deduct from health wallet if applicable
        if wallet_deduction > 0:
            if customer_id not in self.health_wallets:
                self.health_wallets[customer_id] = {"balance": 0.0, "transactions": []}
            self.health_wallets[customer_id]["balance"] = round(
                self._safe_float(self.health_wallets[customer_id].get("balance"), 0.0) - wallet_deduction, 2
            )
            self.health_wallets[customer_id]["transactions"] = self.health_wallets[customer_id].get("transactions", [])
            self.health_wallets[customer_id]["transactions"].append({
                "id": f"WAL-ORD-{order_id}",
                "type": "order_payment",
                "amount": -wallet_deduction,
                "order_id": order_id,
                "supplier_id": supplier_id,
                "payment_method": "health_wallet",
                "pricing_plan": pricing_plan,
                "timestamp": now_iso
            })

        # Customer-facing order seal. Cash is recorded by the marketplace
        # purchase (medical_purchase) or, when that receipt is absent, by the
        # marketplace_order transaction below. This token is the order record
        # and must not be added to money-in / money-out a second time.
        order_nft = self._mint_nft(
            owner_id=customer_id,
            transaction_type="supply_chain_order",
            transaction_id=order_id,
            amount=total_amount,
            description=f"Marketplace order {order_id}: {offer.get('name') or offer_id}",
            metadata={
                "supplier_id": supplier_id,
                "offer_id": offer_id,
                "order_id": order_id,
                "total_amount": total_amount,
                "commission": commission,
                "supplier_payout": supplier_payout,
                "wallet_deduction": wallet_deduction,
                "external_payment_amount": external_payment_amount,
                "payment_method": payment_method,
                "pricing_plan": pricing_plan,
                "is_b2b": is_b2b,
                "cash_event": False,
                "origin": "supply_chain",
            },
            token_prefix="NFT-ORD",
            created_at=now_iso,
            asset_type="order",
            asset_id=order_id,
        )
        nft_token_id = order_nft["token_id"]
        order["nft_token_id"] = nft_token_id

        # Store order
        self.orders[order_id] = order

        # Record on supply chain ledger
        self._record_ledger_entry(
            entry_type="order_created",
            supplier_id=supplier_id,
            customer_id=customer_id,
            order_id=order_id,
            amount=total_amount,
            commission=commission,
            supplier_payout=supplier_payout,
            description=f"Order created: {offer.get('name')}",
            metadata={
                "offer_id": offer_id,
                "quantity": quantity,
                "payment_method": payment_method,
                "is_b2b": is_b2b,
                "nft_token_id": nft_token_id
            }
        )
        self._record_ledger_entry(
            entry_type="order_pricing_plan",
            supplier_id=supplier_id,
            customer_id=customer_id,
            order_id=order_id,
            amount=base_amount,
            commission=commission,
            supplier_payout=supplier_payout,
            description=f"Pricing plan applied: {offer.get('name')}",
            metadata={
                "pricing_plan": pricing_plan,
                "wallet_deduction": wallet_deduction,
                "external_payment_amount": external_payment_amount
            }
        )
        if wallet_deduction > 0:
            self._record_ledger_entry(
                entry_type="wallet_payment",
                supplier_id=supplier_id,
                customer_id=customer_id,
                order_id=order_id,
                amount=wallet_deduction,
                description=f"Wallet payment for order {order_id}",
                metadata={"payment_method": "health_wallet"}
            )
        if external_payment_amount > 0:
            self._record_ledger_entry(
                entry_type="external_payment",
                supplier_id=supplier_id,
                customer_id=customer_id,
                order_id=order_id,
                amount=external_payment_amount,
                description=f"External payment for order {order_id}",
                metadata={"payment_method": external_payment_method}
            )

        # Record on main transaction ledger
        if self.record_transaction:
            try:
                self.record_transaction(
                    customer_id=customer_id,
                    tx_type="marketplace_order",
                    amount=total_amount,
                    description=f"Order {order_id} - {offer.get('name')}",
                    metadata={
                        "order_id": order_id,
                        "supplier_id": supplier_id,
                        "offer_id": offer_id,
                        "commission": commission,
                        "supplier_payout": supplier_payout,
                        "pricing_plan": pricing_plan,
                        "wallet_deduction": wallet_deduction,
                        "external_payment_amount": external_payment_amount,
                        "payment_method": payment_method
                    }
                )
            except Exception:
                pass

        return {
            "success": True,
            "order": order,
            "payment_breakdown": fee_calc,
            "pricing_plan": pricing_plan,
            "payment_summary": {
                "payment_method": payment_method,
                "wallet_deduction": wallet_deduction,
                "external_payment_method": external_payment_method,
                "external_payment_amount": external_payment_amount,
                "remaining_out_of_pocket": out_of_pocket,
                "payment_status": payment_status
            },
            "wallet_deduction": wallet_deduction,
            "out_of_pocket": out_of_pocket,
            "nft_token_id": nft_token_id,
            "message": f"Order {order_id} created successfully"
        }
    
    def complete_order(self, order_id: str, completed_by: str) -> Dict[str, Any]:
        """Mark order as completed and add to pending settlement"""
        if order_id not in self.orders:
            raise ValueError(f"Order {order_id} not found")
        
        order = self.orders[order_id]
        settlement_status = str(order.get("settlement_status") or "").strip().lower()
        # A paid stamp must finish fulfillment without re-opening Process Payout.
        already_settled = (
            settlement_status == "settled"
            or bool(str(order.get("settled_at") or "").strip())
            or order_id in self._settled_order_ids_from_books()
        )
        if order["status"] == OrderStatus.COMPLETED.value:
            raise ValueError("Order is already completed")
        if (
            not already_settled
            and bool(order.get("requires_customer_settlement_approval", True))
            and settlement_status not in {
                "customer_approved",
                "pending_admin_payout",
            }
        ):
            raise ValueError("Customer settlement approval is required before supplier payout can be released")
        
        now = datetime.now(timezone.utc)
        order["status"] = OrderStatus.COMPLETED.value
        order["completed_date"] = now.isoformat()
        order["updated_date"] = now.isoformat()
        if already_settled:
            order["settlement_status"] = "settled"
            order["settlement_phase"] = "paid_out"
            if not str(order.get("settled_at") or "").strip():
                order["settled_at"] = now.isoformat()
        else:
            order["settlement_status"] = "pending_admin_payout"
            order["settlement_phase"] = "awaiting_admin_payout"
        
        supplier_id = order["supplier_id"]
        supplier = self.suppliers.get(supplier_id)
        
        if supplier:
            # Update supplier metrics
            supplier["total_orders"] = supplier.get("total_orders", 0) + 1
            supplier["completed_orders"] = supplier.get("completed_orders", 0) + 1
            supplier["total_revenue"] = supplier.get("total_revenue", 0) + order["supplier_payout"]
            supplier["total_commission_paid"] = supplier.get("total_commission_paid", 0) + order["commission"]
            
            # Update B2B/B2C stats
            if order.get("is_b2b"):
                supplier["b2b_orders"] = supplier.get("b2b_orders", 0) + 1
                supplier["b2b_revenue"] = supplier.get("b2b_revenue", 0) + order["supplier_payout"]
            else:
                supplier["b2c_orders"] = supplier.get("b2c_orders", 0) + 1
                supplier["b2c_revenue"] = supplier.get("b2c_revenue", 0) + order["supplier_payout"]
            
            supplier["updated_date"] = now.isoformat()
            
            # Add to pending settlement (skip if sync already queued this order).
            # Hold the same lock as sync/process so a concurrent rebuild cannot
            # raise while iterating values() or append a duplicate row.
            # A settled payout is never queued again.
            if not already_settled:
                with self._settlement_lock:
                    queue = self.pending_settlements.setdefault(supplier_id, [])
                    if not any(str(item.get("order_id") or "") == order_id for item in queue):
                        queue.append({
                            "order_id": order_id,
                            "amount": order["supplier_payout"],
                            "completed_date": now.isoformat(),
                            "settlement_status": order.get("settlement_status"),
                            "customer_approved_at": ((order.get("customer_approval") or {}).get("approved_at")),
                        })

        if already_settled:
            self._remove_pending_settlement_entry(supplier_id, order_id)

        # Record on ledger
        self._record_ledger_entry(
            entry_type="order_completed",
            supplier_id=supplier_id,
            customer_id=order["customer_id"],
            order_id=order_id,
            amount=order["total_amount"],
            commission=order["commission"],
            supplier_payout=order["supplier_payout"],
            description=f"Order completed: {order['item_name']}",
            metadata={
                "completed_by": completed_by,
                "already_settled": already_settled,
            }
        )

        # Agent GMV affiliations accrue once when the marketplace order settles
        # into the admin payout queue (customer-approved / completed).
        gmv_commission = None
        if not already_settled:
            gmv_commission = self._accrue_gmv_commission_for_order(order)
            if gmv_commission:
                order["agent_gmv_commission_id"] = gmv_commission.get("id")
        
        return {
            "success": True,
            "order": order,
            "message": f"Order {order_id} completed",
            "agent_gmv_commission": gmv_commission,
            "already_settled": already_settled,
        }

    def update_order_status(
        self,
        order_id: str,
        status: str,
        updated_by: str,
        notes: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Update an order status with simple lifecycle validation."""
        if order_id not in self.orders:
            raise ValueError(f"Order {order_id} not found")

        normalized_status = str(status or "").strip().lower()
        if not normalized_status:
            raise ValueError("status is required")

        order = self.orders[order_id]
        current_status = str(order.get("status") or "").strip().lower()

        if current_status == normalized_status:
            return {
                "success": True,
                "order": order,
                "message": f"Order {order_id} already {normalized_status}"
            }

        # Completing an order should continue to flow through the settlement logic.
        if normalized_status == OrderStatus.COMPLETED.value:
            if current_status == OrderStatus.COMPLETED.value:
                return {
                    "success": True,
                    "order": order,
                    "message": f"Order {order_id} already {normalized_status}"
                }
            return self.complete_order(order_id, completed_by=updated_by)

        allowed_transitions = {
            OrderStatus.PENDING.value: {
                OrderStatus.CONFIRMED.value,
                OrderStatus.CANCELLED.value,
            },
            OrderStatus.CONFIRMED.value: {
                OrderStatus.PROCESSING.value,
                OrderStatus.CANCELLED.value,
            },
            OrderStatus.PROCESSING.value: {
                OrderStatus.IN_TRANSIT.value,
                OrderStatus.DELIVERED.value,
                OrderStatus.CANCELLED.value,
            },
            OrderStatus.IN_TRANSIT.value: {
                OrderStatus.DELIVERED.value,
                OrderStatus.CANCELLED.value,
            },
            OrderStatus.DELIVERED.value: {
                OrderStatus.COMPLETED.value,
            },
        }

        if normalized_status not in {
            OrderStatus.PENDING.value,
            OrderStatus.CONFIRMED.value,
            OrderStatus.PROCESSING.value,
            OrderStatus.IN_TRANSIT.value,
            OrderStatus.DELIVERED.value,
            OrderStatus.CANCELLED.value,
            OrderStatus.REFUNDED.value,
            OrderStatus.DISPUTED.value,
        }:
            raise ValueError(f"Unsupported order status: {normalized_status}")

        allowed_next = allowed_transitions.get(current_status, set())
        if normalized_status not in allowed_next:
            raise ValueError(
                f"Invalid status transition from {current_status or 'unknown'} to {normalized_status}"
            )

        dispatch_notice = None
        if (
            normalized_status == OrderStatus.IN_TRANSIT.value
            and current_status != OrderStatus.IN_TRANSIT.value
        ):
            # Customer must receive the tracking link before the delivery leaves.
            dispatch_notice = self.notify_customer_before_dispatch(
                order_id=order_id,
                actor=updated_by,
                data={"notes": notes} if notes else None,
            )

        now = datetime.now(timezone.utc).isoformat()
        order["status"] = normalized_status
        order["updated_date"] = now
        if normalized_status == OrderStatus.DELIVERED.value:
            order["actual_delivery"] = now
        elif normalized_status == OrderStatus.CANCELLED.value:
            order["cancelled_by"] = updated_by
            order["cancelled_date"] = now

        self._record_ledger_entry(
            entry_type="order_status_updated",
            supplier_id=order["supplier_id"],
            customer_id=order.get("customer_id"),
            order_id=order_id,
            amount=order.get("total_amount", 0.0),
            commission=order.get("commission", 0.0),
            supplier_payout=order.get("supplier_payout", 0.0),
            description=f"Order status updated to {normalized_status}",
            metadata={
                "updated_by": updated_by,
                "previous_status": current_status,
                "new_status": normalized_status,
                "notes": notes,
                "pre_dispatch_notified": bool(
                    dispatch_notice and dispatch_notice.get("success")
                ),
            }
        )

        result = {
            "success": True,
            "order": order,
            "message": f"Order {order_id} updated to {normalized_status}"
        }
        if dispatch_notice:
            result["pre_dispatch_notice"] = dispatch_notice
        return result
    
    # =========================================================================
    # SETTLEMENT AND PAYOUTS
    # =========================================================================

    def _settled_order_ids_from_books(self) -> set:
        """Order ids already paid on settlement_history or the supply-chain ledger.

        After a restart the in-memory payout queue and a missing
        ``settlement_status`` column must not treat a ledger-paid completed
        order as still Process-Payout-ready.
        """
        settled = set()
        for record in self.settlement_history or []:
            for order_id in (record.get("order_ids") or []):
                oid = str(order_id or "").strip()
                if oid:
                    settled.add(oid)
        for entry in (self.ledger or {}).values():
            if not isinstance(entry, dict):
                continue
            if str(entry.get("entry_type") or "").strip().lower() != "settlement":
                continue
            oid = str(entry.get("order_id") or "").strip()
            if oid:
                settled.add(oid)
            nested = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
            for source in (entry, nested):
                if not isinstance(source, dict):
                    continue
                for order_id in (source.get("order_ids") or []):
                    oid = str(order_id or "").strip()
                    if oid:
                        settled.add(oid)
        return settled

    @staticmethod
    def _stamp_order_settled(order: Dict[str, Any], *, settled_at: Optional[str] = None) -> None:
        """Mark an order paid without moving cash again."""
        order["settlement_status"] = "settled"
        order["settlement_phase"] = "paid_out"
        if not str(order.get("settled_at") or "").strip():
            order["settled_at"] = settled_at or datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _admin_payable_phase(
        order: Optional[Dict[str, Any]],
        *,
        settled_ids: Optional[set] = None,
    ) -> Optional[str]:
        """Return the admin-payable settlement phase, or None.

        Process Payout releases only ``pending_admin_payout`` (set by
        ``complete_order``) or legacy completed rows with no status.
        Bare ``customer_approved`` is pre-complete and must not be paid —
        paying it then retrying ``complete_order`` would re-queue cash.
        Rows already on the settlement ledger / history are never payable.
        """
        if not isinstance(order, dict):
            return None
        phase = str(order.get("settlement_status") or "").strip().lower()
        if phase == "settled" or str(order.get("settled_at") or "").strip():
            return None
        order_id = str(order.get("id") or "").strip()
        if settled_ids is not None and order_id and order_id in settled_ids:
            return None
        status = str(order.get("status") or "").strip().lower()
        if phase == "pending_admin_payout":
            return phase
        if not phase and status == "completed":
            return "pending_admin_payout"
        return None

    def _sync_pending_settlements_from_orders(self) -> None:
        """Re-queue admin-ready orders missing from the payout dict.

        Order status is durable; the in-memory payout queue can lag after a
        restart or peer complete. Restore only ``pending_admin_payout`` and
        legacy completed-without-status rows that are not already on the
        settlement book. Never queue bare ``customer_approved`` (still needs
        ``complete_order``), settled, or disputed cash. Holds
        ``_settlement_lock`` so concurrent get/process cannot append the same
        order twice.
        """
        with self._settlement_lock:
            settled_ids = self._settled_order_ids_from_books()

            def _stamp_legacy_payable(order: Dict[str, Any], phase: str) -> None:
                if not str(order.get("settlement_status") or "").strip():
                    order["settlement_status"] = phase
                    order["settlement_phase"] = order.get("settlement_phase") or phase

            def _recover_paid_stamp(order: Optional[Dict[str, Any]], order_id: str) -> None:
                if not isinstance(order, dict) or not order_id or order_id not in settled_ids:
                    return
                self._stamp_order_settled(order)

            # Drop stale / duplicate queue rows; keep one entry per order_id.
            for supplier_id, items in list(self.pending_settlements.items()):
                kept = []
                seen = set()
                for item in (items or []):
                    order_id = str(item.get("order_id") or "")
                    if not order_id or order_id in seen:
                        continue
                    order = self.orders.get(order_id)
                    phase = self._admin_payable_phase(order, settled_ids=settled_ids)
                    if phase is None:
                        _recover_paid_stamp(order, order_id)
                        continue
                    _stamp_legacy_payable(order, phase)
                    seen.add(order_id)
                    kept.append(item)
                if kept:
                    self.pending_settlements[supplier_id] = kept
                else:
                    self.pending_settlements.pop(supplier_id, None)

            queued = {
                str(item.get("order_id") or "")
                for items in self.pending_settlements.values()
                for item in (items or [])
            }
            for order in self.orders.values():
                order_id = str(order.get("id") or "").strip()
                phase = self._admin_payable_phase(order, settled_ids=settled_ids)
                if phase is None:
                    _recover_paid_stamp(order, order_id)
                    continue
                supplier_id = str(order.get("supplier_id") or "").strip()
                if not order_id or not supplier_id or order_id in queued:
                    continue
                # Stamp legacy completed rows so later reads match the portal.
                _stamp_legacy_payable(order, phase)
                self.pending_settlements.setdefault(supplier_id, []).append({
                    "order_id": order_id,
                    "amount": float(order.get("supplier_payout", 0) or 0),
                    "completed_date": order.get("completed_date") or order.get("updated_date"),
                    "settlement_status": phase,
                    "customer_approved_at": ((order.get("customer_approval") or {}).get("approved_at")),
                    "restored_from_order": True,
                })
                queued.add(order_id)

    def _awaiting_customer_orders(self, supplier_id: Optional[str] = None) -> List[Dict[str, Any]]:
        rows = []
        for order in self.orders.values():
            if str(order.get("settlement_status") or "").strip().lower() != "awaiting_customer_approval":
                continue
            if supplier_id and order.get("supplier_id") != supplier_id:
                continue
            rows.append(order)
        return rows

    def _settlement_row_for_supplier(self, supplier_id: str) -> Dict[str, Any]:
        pending = list(self.pending_settlements.get(supplier_id, []) or [])
        awaiting = self._awaiting_customer_orders(supplier_id)
        disputes = [
            o for o in self.orders.values()
            if o.get("supplier_id") == supplier_id
            and str(o.get("settlement_status") or "").strip().lower()
            in {"settlement_dispute", "settlement_rejected"}
        ]
        ready_amount = round(sum(float(p.get("amount", 0) or 0) for p in pending), 2)
        awaiting_amount = round(
            sum(float(o.get("supplier_payout", 0) or 0) for o in awaiting), 2,
        )
        return {
            "pending_orders": len(pending),
            "pending_amount": ready_amount,
            # Explicit aliases so admin UI can label ready vs awaiting clearly.
            "ready_for_payout_orders": len(pending),
            "ready_for_payout_amount": ready_amount,
            "awaiting_customer_approval_orders": len(awaiting),
            "awaiting_customer_approval_amount": awaiting_amount,
            "dispute_orders": len(disputes),
            "dispute_amount": round(
                sum(float(o.get("supplier_payout", 0) or 0) for o in disputes), 2,
            ),
        }
    
    def get_pending_settlements(self, supplier_id: str = None) -> Dict[str, Any]:
        """Get pending settlements for suppliers.

        ``pending_amount`` is cash ready for admin Process Payout only
        (``pending_admin_payout`` / legacy completed). Bare
        ``customer_approved`` stays off the payout queue until
        ``complete_order`` stamps it. Awaiting-customer amounts are separate
        so the approval queue is not confused with Process Payout.
        """
        with self._settlement_lock:
            self._sync_pending_settlements_from_orders()
            if supplier_id:
                row = self._settlement_row_for_supplier(supplier_id)
                awaiting_customer_approval = self._awaiting_customer_orders(supplier_id)
                pending = list(self.pending_settlements.get(supplier_id, []) or [])
                return {
                    "supplier_id": supplier_id,
                    **row,
                    "orders": pending,
                    "approval_required": [
                        {
                            "order_id": o.get("id"),
                            "item_name": o.get("item_name"),
                            "customer_id": o.get("customer_id"),
                            "customer_name": o.get("customer_name"),
                            "requested_at": (o.get("settlement_request") or {}).get("requested_at"),
                            "amount": round(float(o.get("supplier_payout", 0) or 0), 2),
                            "settlement_code": o.get("settlement_code"),
                        }
                        for o in awaiting_customer_approval
                    ],
                }

            # All suppliers with ready payout, awaiting customer, or open disputes.
            supplier_ids = set(self.pending_settlements.keys())
            settled_ids = self._settled_order_ids_from_books()
            for order in self.orders.values():
                sid = str(order.get("supplier_id") or "").strip()
                if not sid:
                    continue
                phase = str(order.get("settlement_status") or "").strip().lower()
                if phase in {
                    "awaiting_customer_approval",
                    "settlement_dispute",
                    "settlement_rejected",
                } or self._admin_payable_phase(
                    order, settled_ids=settled_ids
                ) is not None:
                    supplier_ids.add(sid)
            result = {}
            for sup_id in sorted(supplier_ids):
                result[sup_id] = self._settlement_row_for_supplier(sup_id)
            return result
    
    def process_settlement(self, supplier_id: str, processed_by: str) -> Dict[str, Any]:
        """Process settlement/payout for a supplier"""
        with self._settlement_lock:
            self._sync_pending_settlements_from_orders()
            pending = list(self.pending_settlements.get(supplier_id, []) or [])
            if not pending:
                return {"success": True, "message": "No pending settlements", "amount": 0}

            # Only release cash still admin-payable. Skip settled/disputed/
            # awaiting rows that may linger in a stale queue after a peer write.
            settled_ids = self._settled_order_ids_from_books()
            payable = []
            skipped = []
            for item in pending:
                order_id = str(item.get("order_id") or "")
                order = self.orders.get(order_id) if order_id else None
                if order is None or self._admin_payable_phase(
                    order, settled_ids=settled_ids
                ) is None:
                    if order is not None and order_id in settled_ids:
                        self._stamp_order_settled(order)
                    skipped.append(order_id)
                    continue
                payable.append(item)
            if not payable:
                self.pending_settlements[supplier_id] = []
                return {
                    "success": True,
                    "message": "No pending settlements",
                    "amount": 0,
                    "skipped_order_ids": [oid for oid in skipped if oid],
                }

            total_amount = sum(float(p.get("amount", 0) or 0) for p in payable)
            order_ids = [p["order_id"] for p in payable]

            now = datetime.now(timezone.utc)
            settlement_id = f"SET-{now.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4).upper()}"

            self.pending_settlements[supplier_id] = []
            for order_id in order_ids:
                order = self.orders.get(order_id)
                if not order:
                    continue
                self._stamp_order_settled(order, settled_at=now.isoformat())
                order["settled_by"] = processed_by
                order["updated_date"] = now.isoformat()

            settlement_record = {
                "settlement_id": settlement_id,
                "supplier_id": supplier_id,
                "amount": total_amount,
                "orders_settled": len(order_ids),
                "order_ids": order_ids,
                "processed_by": processed_by,
                "processed_at": now.isoformat(),
                "status": "processed",
                "skipped_order_ids": [oid for oid in skipped if oid],
            }
            self.settlement_history.append(settlement_record)

        self._record_ledger_entry(
            entry_type="settlement",
            supplier_id=supplier_id,
            amount=total_amount,
            supplier_payout=total_amount,
            description=f"Settlement processed: {len(order_ids)} orders",
            metadata={
                "settlement_id": settlement_id,
                "order_ids": order_ids,
                "processed_by": processed_by,
                "skipped_order_ids": settlement_record["skipped_order_ids"],
            }
        )
        # One durable row per order so a restart can fail closed on order_id
        # even when nested metadata is flattened differently across peers.
        for order_id in order_ids:
            order = self.orders.get(order_id) or {}
            self._record_ledger_entry(
                entry_type="settlement",
                supplier_id=supplier_id,
                order_id=order_id,
                amount=float(order.get("supplier_payout", 0) or 0),
                supplier_payout=float(order.get("supplier_payout", 0) or 0),
                description=f"Settlement line for {order_id}",
                metadata={
                    "settlement_id": settlement_id,
                    "order_ids": [order_id],
                    "processed_by": processed_by,
                    "batch": True,
                },
            )
        
        return {
            "success": True,
            "settlement_id": settlement_id,
            "supplier_id": supplier_id,
            "amount": total_amount,
            "orders_settled": len(order_ids),
            "order_ids": order_ids,
            "skipped_order_ids": settlement_record["skipped_order_ids"],
            "message": f"Settlement of ${total_amount:,.2f} processed"
        }

    def get_settlement_history(self, supplier_id: str = None, limit: int = 50) -> List[Dict[str, Any]]:
        """Return processed settlement history, optionally scoped to a supplier."""
        records = list(self.settlement_history)
        if supplier_id:
            records = [r for r in records if r.get("supplier_id") == supplier_id]
        records.sort(key=lambda x: x.get("processed_at", ""), reverse=True)
        return records[:max(1, limit)]

    def queue_connector_retry(
        self,
        supplier_id: str,
        connector_type: str,
        reason: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Queue an external connector retry for supplier sync/ops visibility."""
        now = datetime.now(timezone.utc).isoformat()
        retry_id = f"RETRY-{datetime.now().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4).upper()}"
        record = {
            "retry_id": retry_id,
            "supplier_id": supplier_id,
            "connector_type": connector_type,
            "reason": reason,
            "payload": payload or {},
            "status": "queued",
            "attempt_count": 0,
            "created_at": now,
            "updated_at": now,
        }
        self.connector_retry_queue.append(record)
        self.connector_audit_log.append({
            "event_id": f"AUD-{datetime.now().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3).upper()}",
            "supplier_id": supplier_id,
            "connector_type": connector_type,
            "event_type": "retry_queued",
            "reason": reason,
            "timestamp": now,
            "payload": payload or {},
        })
        return record

    def get_connector_retry_queue(self, supplier_id: str = None, limit: int = 100) -> List[Dict[str, Any]]:
        """Return queued connector retries."""
        items = list(self.connector_retry_queue)
        if supplier_id:
            items = [item for item in items if item.get("supplier_id") == supplier_id]
        items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return items[:max(1, limit)]

    def get_connector_audit_log(self, supplier_id: str = None, limit: int = 100) -> List[Dict[str, Any]]:
        """Return connector audit history."""
        items = list(self.connector_audit_log)
        if supplier_id:
            items = [item for item in items if item.get("supplier_id") == supplier_id]
        items.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
        return items[:max(1, limit)]

    def _resolve_delivery_provider(self, order: Dict[str, Any], payload: Optional[Dict[str, Any]] = None) -> Optional[str]:
        """Resolve the external delivery provider name for a shipment request."""
        payload = payload or {}
        requested = self._safe_text(payload.get("provider") or payload.get("carrier") or payload.get("connector"))
        if requested:
            return requested.lower()
        supplier = self.suppliers.get(order.get("supplier_id"), {})
        preferred = self._safe_text(
            payload.get("preferred_delivery_provider")
            or order.get("preferred_delivery_provider")
            or supplier.get("preferred_delivery_provider")
            or supplier.get("connector_mode")
        )
        return preferred.lower() if preferred else None

    def create_delivery_shipment(
        self,
        *,
        order_id: str,
        actor: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Create an external shipment via Wolt/UPS/FedEx style delivery connectors.

        Destination is stamped on the order and the customer is notified with a
        PHINS tracking link *before* the carrier is booked, so a notify failure
        never leaves an orphan shipment that a retry would double-book.
        """
        if order_id not in self.orders:
            raise ValueError(f"Order {order_id} not found")

        payload = data or {}
        order = self.orders[order_id]
        provider_name = self._resolve_delivery_provider(order, payload)
        if not provider_name:
            raise ValueError("provider is required")

        # Idempotent: an already-booked shipment is returned, not rebooked.
        # Best-effort notify — a status/destination refusal must not turn a
        # successful prior booking into a retry error (e.g. after delivered).
        existing_shipment_id = self._safe_text(order.get("shipment_id"))
        if existing_shipment_id and existing_shipment_id in self.delivery_shipments:
            existing = self.delivery_shipments[existing_shipment_id]
            try:
                dispatch_notice = self.notify_customer_before_dispatch(
                    order_id=order_id,
                    actor=actor,
                    data=payload,
                )
            except ValueError as exc:
                dispatch_notice = {
                    "success": False,
                    "skipped": True,
                    "error": str(exc),
                    "order_id": order_id,
                    "message": "Shipment already booked; pre-dispatch notice skipped",
                }
            return {
                "success": True,
                "provider": order.get("delivery_provider") or provider_name,
                "order": order,
                "shipment": existing,
                "pre_dispatch_notice": dispatch_notice,
                "idempotent": True,
            }

        shipping_address = (
            self._coerce_location(payload.get("delivery_location"))
            or self._coerce_location(payload.get("destination"))
            or self._coerce_location(order.get("delivery_location"))
            or self._build_location_from_fields(order.get("delivery_address"))
        )
        if not shipping_address:
            raise ValueError("A delivery location with latitude/longitude is required")

        # Refuse before mutating the order when status cannot accept pre-dispatch.
        status = str(order.get("status") or "").strip().lower()
        if status not in {
            OrderStatus.CONFIRMED.value,
            OrderStatus.PROCESSING.value,
            OrderStatus.IN_TRANSIT.value,
        }:
            raise ValueError("Pre-dispatch notice is only available after the order is confirmed")

        supplier = self.suppliers.get(order.get("supplier_id"))
        if not supplier:
            raise ValueError(f"Supplier {order.get('supplier_id')} not found")

        supplier_location = self._build_location_from_fields(supplier)
        if not supplier_location:
            raise ValueError("Supplier location must include latitude and longitude")

        # Snapshot so a failed notify does not leave a partial destination write.
        previous_location = order.get("delivery_location")
        previous_plan = (
            dict(order["delivery_plan"])
            if isinstance(order.get("delivery_plan"), dict)
            else order.get("delivery_plan")
        )
        previous_method = order.get("delivery_method")
        previous_updated = order.get("updated_date")

        order["delivery_location"] = shipping_address
        plan = dict(previous_plan) if isinstance(previous_plan, dict) else {}
        plan["requested_location"] = shipping_address
        order["delivery_plan"] = plan
        if payload.get("delivery_method"):
            order["delivery_method"] = self._safe_text(payload.get("delivery_method")) or order.get(
                "delivery_method"
            )
        order["updated_date"] = datetime.now(timezone.utc).isoformat()

        # Notify first — refuse before booking when destination blocks it.
        try:
            dispatch_notice = self.notify_customer_before_dispatch(
                order_id=order_id,
                actor=actor,
                data=payload,
            )
        except Exception:
            if previous_location is None:
                order.pop("delivery_location", None)
            else:
                order["delivery_location"] = previous_location
            if previous_plan is None:
                order.pop("delivery_plan", None)
            else:
                order["delivery_plan"] = previous_plan
            if previous_method is None:
                order.pop("delivery_method", None)
            else:
                order["delivery_method"] = previous_method
            if previous_updated is None:
                order.pop("updated_date", None)
            else:
                order["updated_date"] = previous_updated
            raise

        connector = create_delivery_provider_connector(provider_name)
        shipment_payload = {
            "order_id": order_id,
            "item_name": order.get("item_name"),
            "quantity": order.get("quantity"),
            "amount": order.get("total_amount"),
            "customer_id": order.get("customer_id"),
            "supplier_id": order.get("supplier_id"),
            "supplier_name": supplier.get("company_name"),
            "origin": supplier_location,
            "destination": shipping_address,
            "delivery_method": payload.get("delivery_method")
            or ((order.get("delivery_plan") or {}).get("recommended_method") or {}).get("method")
            or order.get("delivery_mode"),
        }

        try:
            shipment_result = connector.create_shipment(shipment_payload)
        except DeliveryProviderConnectorError as exc:
            retry = self.queue_connector_retry(
                supplier_id=order.get("supplier_id"),
                connector_type=provider_name,
                reason=str(exc),
                payload={"order_id": order_id, "provider": provider_name},
            )
            supplier["connector_status"] = "degraded"
            supplier["last_order_sync_at"] = datetime.now(timezone.utc).isoformat()
            self.connector_audit_log.append({
                "event_id": f"AUD-{datetime.now().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3).upper()}",
                "supplier_id": order.get("supplier_id"),
                "connector_type": provider_name,
                "event_type": "shipment_create_failed",
                "reason": str(exc),
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "payload": {"order_id": order_id, "retry_id": retry.get("retry_id")},
            })
            raise ValueError(str(exc)) from exc

        shipment = shipment_result.to_dict() if hasattr(shipment_result, "to_dict") else dict(shipment_result)
        if not shipment.get("success") or shipment.get("status") == "unconfigured":
            reason = shipment.get("error") or f"{provider_name} shipment creation failed"
            retry = self.queue_connector_retry(
                supplier_id=order.get("supplier_id"),
                connector_type=provider_name,
                reason=reason,
                payload={"order_id": order_id, "provider": provider_name},
            )
            supplier["connector_status"] = "degraded"
            supplier["last_order_sync_at"] = datetime.now(timezone.utc).isoformat()
            self.connector_audit_log.append({
                "event_id": f"AUD-{datetime.now().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3).upper()}",
                "supplier_id": order.get("supplier_id"),
                "connector_type": provider_name,
                "event_type": "shipment_create_failed",
                "reason": reason,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "payload": {"order_id": order_id, "retry_id": retry.get("retry_id")},
            })
            return {
                "success": False,
                "provider": provider_name,
                "order": order,
                "shipment": shipment,
                "retry": retry,
                "pre_dispatch_notice": dispatch_notice,
                "message": reason,
            }

        shipment_id = shipment.get("shipment_id")
        self.delivery_shipments[shipment_id] = shipment
        supplier["connector_mode"] = provider_name
        supplier["connector_status"] = "active"
        supplier["last_order_sync_at"] = datetime.now(timezone.utc).isoformat()

        order["delivery_provider"] = provider_name
        order["shipment_id"] = shipment_id
        order["tracking_number"] = shipment.get("tracking_number")
        order["tracking_url"] = shipment.get("tracking_url")
        order["delivery_status"] = shipment.get("status")
        order["delivery_provider_payload"] = shipment
        order["updated_date"] = datetime.now(timezone.utc).isoformat()
        if str(order.get("status") or "").strip().lower() == OrderStatus.PROCESSING.value:
            order["status"] = OrderStatus.IN_TRANSIT.value

        self.connector_audit_log.append({
            "event_id": f"AUD-{datetime.now().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3).upper()}",
            "supplier_id": order.get("supplier_id"),
            "connector_type": provider_name,
            "event_type": "shipment_created",
            "reason": "Delivery connector shipment created",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "payload": {
                "order_id": order_id,
                "shipment_id": shipment_id,
                "tracking_number": shipment.get("tracking_number"),
            },
        })

        self._record_ledger_entry(
            entry_type="delivery_shipment_created",
            supplier_id=order["supplier_id"],
            customer_id=order.get("customer_id"),
            order_id=order_id,
            amount=order.get("total_amount", 0.0),
            commission=order.get("commission", 0.0),
            supplier_payout=order.get("supplier_payout", 0.0),
            description=f"Delivery shipment created via {provider_name.upper()}",
            metadata={
                "provider": provider_name,
                "shipment_id": shipment_id,
                "tracking_number": shipment.get("tracking_number"),
                "created_by": actor,
            },
        )

        return {
            "success": True,
            "provider": provider_name,
            "order": order,
            "shipment": shipment,
            "pre_dispatch_notice": dispatch_notice,
        }

    def track_delivery_shipment(
        self,
        *,
        order_id: str,
        actor: str,
    ) -> Dict[str, Any]:
        """Return live tracking information for an externally connected delivery shipment."""
        if order_id not in self.orders:
            raise ValueError(f"Order {order_id} not found")

        order = self.orders[order_id]
        provider_name = self._safe_text(order.get("delivery_provider"))
        shipment_id = self._safe_text(order.get("shipment_id"))
        if not provider_name or not shipment_id:
            raise ValueError("Order does not have an external delivery shipment")

        connector = create_delivery_provider_connector(provider_name)
        try:
            tracking = connector.track_shipment(shipment_id)
        except DeliveryProviderConnectorError as exc:
            retry = self.queue_connector_retry(
                supplier_id=order.get("supplier_id"),
                connector_type=provider_name,
                reason=str(exc),
                payload={"order_id": order_id, "shipment_id": shipment_id},
            )
            self.connector_audit_log.append({
                "event_id": f"AUD-{datetime.now().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3).upper()}",
                "supplier_id": order.get("supplier_id"),
                "connector_type": provider_name,
                "event_type": "tracking_failed",
                "reason": str(exc),
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "payload": {"order_id": order_id, "retry_id": retry.get("retry_id")},
            })
            raise ValueError(str(exc)) from exc

        stored = self.delivery_shipments.get(shipment_id, {})
        stored.update(tracking)
        self.delivery_shipments[shipment_id] = stored
        order["delivery_status"] = tracking.get("status")
        order["tracking_url"] = tracking.get("tracking_url") or order.get("tracking_url")
        order["updated_date"] = datetime.now(timezone.utc).isoformat()

        self.connector_audit_log.append({
            "event_id": f"AUD-{datetime.now().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3).upper()}",
            "supplier_id": order.get("supplier_id"),
            "connector_type": provider_name,
            "event_type": "tracking_polled",
            "reason": "Delivery tracking refreshed",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "payload": {"order_id": order_id, "shipment_id": shipment_id, "status": tracking.get("status")},
        })

        return {
            "success": True,
            "order_id": order_id,
            "provider": provider_name,
            "shipment": stored,
        }
    
    # =========================================================================
    # SUPPLIER P&L AND REPORTS
    # =========================================================================
    
    def _order_reporting_date(self, order: Dict[str, Any]) -> str:
        """Resolve the most relevant lifecycle timestamp for reporting windows."""
        status = str(order.get("status") or "").strip().lower()
        if status == OrderStatus.COMPLETED.value:
            return (
                order.get("completed_date")
                or order.get("updated_date")
                or order.get("created_date")
                or ""
            )
        if status == OrderStatus.CANCELLED.value:
            return (
                order.get("cancelled_date")
                or order.get("updated_date")
                or order.get("created_date")
                or ""
            )
        if status == OrderStatus.REFUNDED.value:
            return (
                order.get("updated_date")
                or order.get("completed_date")
                or order.get("created_date")
                or ""
            )
        return order.get("updated_date") or order.get("created_date") or ""

    def generate_supplier_pnl(self, supplier_id: str, 
                             period_start: str = None,
                             period_end: str = None) -> Dict[str, Any]:
        """Generate P&L report for a supplier"""
        supplier = self.suppliers.get(supplier_id)
        if not supplier:
            raise ValueError(f"Supplier {supplier_id} not found")
        
        now = datetime.now(timezone.utc)
        if not period_end:
            period_end = now.isoformat()
        if not period_start:
            period_start = (now - timedelta(days=30)).isoformat()
        
        def in_reporting_period(order: Dict[str, Any]) -> bool:
            event_date = self._order_reporting_date(order)
            return period_start <= event_date <= period_end
        
        # Use lifecycle event dates so supplier settlements and P&L report on the same activity window.
        orders = [
            o for o in self.orders.values()
            if o.get("supplier_id") == supplier_id and in_reporting_period(o)
        ]
        
        # Calculate metrics
        completed = [o for o in orders if o.get("status") == OrderStatus.COMPLETED.value]
        cancelled = [o for o in orders if o.get("status") == OrderStatus.CANCELLED.value]
        refunded = [o for o in orders if o.get("status") == OrderStatus.REFUNDED.value]
        
        gross_sales = sum(o.get("total_amount", 0) for o in completed)
        refunds = sum(o.get("total_amount", 0) for o in refunded)
        commission = sum(o.get("commission", 0) for o in completed)
        processing_fees = sum(float(o.get("payment_processing_fee", 0) or 0) for o in completed)
        net_payout = (
            sum(float(o.get("supplier_payout", 0) or 0) for o in completed)
            - sum(float(o.get("supplier_payout", 0) or 0) for o in refunded)
        )
        pending_settlement = sum(float(p.get("amount", 0) or 0) for p in self.pending_settlements.get(supplier_id, []))
        awaiting_customer_approval = sum(
            float(o.get("supplier_payout", 0) or 0)
            for o in orders
            if str(o.get("settlement_status") or "").strip().lower() == "awaiting_customer_approval"
        )
        settled_amount = sum(
            float(record.get("amount", 0) or 0)
            for record in self.settlement_history
            if record.get("supplier_id") == supplier_id
        )
        
        report = SupplierPnLReport(
            supplier_id=supplier_id,
            period_start=period_start,
            period_end=period_end,
            gross_sales=gross_sales,
            refunds=refunds,
            platform_commission=commission,
            payment_processing_fees=processing_fees,
            net_payout=net_payout,
            pending_settlement=pending_settlement,
            settled_amount=settled_amount,
            total_orders=len(orders),
            completed_orders=len(completed),
            cancelled_orders=len(cancelled),
            customer_rating_avg=supplier.get("average_rating", 5.0),
            delivery_on_time_pct=supplier.get("on_time_delivery_rate", 100.0),
            dispute_rate_pct=(supplier.get("dispute_count", 0) / max(1, len(completed))) * 100
        )
        report.calculate_totals()
        report.payment_processing_fees = round(report.payment_processing_fees, 2)
        report.pending_settlement = round(report.pending_settlement, 2)
        report.settled_amount = round(report.settled_amount, 2)
        report.net_payout = round(net_payout, 2)
        report.other_fees = round(awaiting_customer_approval, 2)
        
        if len(completed) > 0:
            report.commission_rate_avg = commission / gross_sales * 100 if gross_sales > 0 else 0
        
        # Sign report
        report_data = json.dumps(report.to_dict(), sort_keys=True)
        report.hash_signature = hmac.new(
            self.secret_key.encode(),
            report_data.encode(),
            hashlib.sha256
        ).hexdigest()[:16]
        
        return {
            "success": True,
            "report": report.to_dict(),
            "supplier_name": supplier.get("company_name")
        }
    
    def get_supplier_statistics(self, supplier_id: str) -> Dict[str, Any]:
        """Get comprehensive statistics for a supplier"""
        supplier = self.suppliers.get(supplier_id)
        if not supplier:
            raise ValueError(f"Supplier {supplier_id} not found")
        
        # Get orders
        all_orders = [o for o in self.orders.values() if o.get("supplier_id") == supplier_id]
        
        # B2B vs B2C breakdown
        b2b_orders = [o for o in all_orders if o.get("is_b2b")]
        b2c_orders = [o for o in all_orders if not o.get("is_b2b")]
        
        # Time-based analysis (last 30 days)
        thirty_days_ago = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        recent_orders = [o for o in all_orders if self._order_reporting_date(o) >= thirty_days_ago]
        
        # Order status breakdown
        status_breakdown = {}
        for order in all_orders:
            status = order.get("status", "unknown")
            status_breakdown[status] = status_breakdown.get(status, 0) + 1
        
        # Revenue by month
        revenue_by_month = {}
        for order in all_orders:
            if order.get("status") == OrderStatus.COMPLETED.value:
                month = self._order_reporting_date(order)[:7]
                revenue_by_month[month] = revenue_by_month.get(month, 0) + order.get("supplier_payout", 0)
        
        return {
            "supplier_id": supplier_id,
            "company_name": supplier.get("company_name"),
            "supplier_type": supplier.get("supplier_type"),
            "status": supplier.get("status"),
            "commission_rate": supplier.get("commission_rate"),
            **self.supplier_commission_terms(supplier),
            
            # Totals
            "total_orders": len(all_orders),
            "total_revenue": supplier.get("total_revenue", 0),
            "total_commission_paid": supplier.get("total_commission_paid", 0),
            "net_earnings": supplier.get("total_revenue", 0) - supplier.get("total_commission_paid", 0),
            
            # B2B/B2C
            "b2b_orders": len(b2b_orders),
            "b2c_orders": len(b2c_orders),
            "b2b_revenue": supplier.get("b2b_revenue", 0),
            "b2c_revenue": supplier.get("b2c_revenue", 0),
            "b2b_pct": (len(b2b_orders) / max(1, len(all_orders))) * 100,
            
            # Recent activity
            "orders_last_30_days": len(recent_orders),
            "revenue_last_30_days": sum(o.get("supplier_payout", 0) for o in recent_orders 
                                       if o.get("status") == OrderStatus.COMPLETED.value),
            
            # Status breakdown
            "orders_by_status": status_breakdown,
            
            # Performance
            "average_rating": supplier.get("average_rating", 0),
            "total_reviews": supplier.get("total_reviews", 0),
            "on_time_delivery_rate": supplier.get("on_time_delivery_rate", 100),
            "dispute_count": supplier.get("dispute_count", 0),
            
            # Pending
            "pending_settlement": sum(p["amount"] for p in self.pending_settlements.get(supplier_id, [])),
            "awaiting_customer_approval": sum(
                float(o.get("supplier_payout", 0) or 0)
                for o in all_orders
                if str(o.get("settlement_status") or "").strip().lower() == "awaiting_customer_approval"
            ),
            
            # Revenue trend
            "revenue_by_month": revenue_by_month
        }
    
    # =========================================================================
    # PLATFORM-WIDE ANALYTICS
    # =========================================================================
    
    def get_platform_analytics(self) -> Dict[str, Any]:
        """Get platform-wide supply chain analytics"""
        suppliers = list(self.suppliers.values())
        orders = list(self.orders.values())
        
        # Supplier stats
        active_suppliers = [s for s in suppliers if s.get("status") == SupplierStatus.APPROVED.value]
        pending_suppliers = [s for s in suppliers if s.get("status") == SupplierStatus.PENDING.value]
        
        # Order stats
        completed_orders = [o for o in orders if o.get("status") == OrderStatus.COMPLETED.value]
        total_gmv = sum(o.get("total_amount", 0) for o in completed_orders)
        total_commission = sum(o.get("commission", 0) for o in completed_orders)
        total_payouts = sum(o.get("supplier_payout", 0) for o in completed_orders)
        
        # B2B vs B2C
        b2b_orders = [o for o in completed_orders if o.get("is_b2b")]
        b2c_orders = [o for o in completed_orders if not o.get("is_b2b")]
        
        # Supplier type breakdown
        by_type = {}
        for sup in suppliers:
            stype = sup.get("supplier_type", "other")
            if stype not in by_type:
                by_type[stype] = {"count": 0, "active": 0, "revenue": 0}
            by_type[stype]["count"] += 1
            if sup.get("status") == SupplierStatus.APPROVED.value:
                by_type[stype]["active"] += 1
            by_type[stype]["revenue"] += sup.get("total_revenue", 0)
        
        return {
            "suppliers": {
                "total": len(suppliers),
                "active": len(active_suppliers),
                "pending_approval": len(pending_suppliers),
                "by_type": by_type
            },
            "orders": {
                "total": len(orders),
                "completed": len(completed_orders),
                "gmv": total_gmv,
                "b2b_orders": len(b2b_orders),
                "b2c_orders": len(b2c_orders),
                "b2b_gmv": sum(o.get("total_amount", 0) for o in b2b_orders),
                "b2c_gmv": sum(o.get("total_amount", 0) for o in b2c_orders)
            },
            "financials": {
                "total_commission_earned": total_commission,
                "total_supplier_payouts": total_payouts,
                "average_commission_rate": (total_commission / total_gmv * 100) if total_gmv > 0 else 0,
                "pending_settlements": sum(
                    sum(p["amount"] for p in pending)
                    for pending in self.pending_settlements.values()
                )
            },
            "invitations": {
                "total_issued": len(self.invitations),
                "active": len([i for i in self.invitations.values() 
                              if (i.get("status") if isinstance(i, dict) else i.status) == "active"])
            },
            "ledger": {
                "total_entries": len(self.ledger),
                "chain_length": len(self.ledger_chain)
            }
        }
    
    # =========================================================================
    # LEDGER AND DATA INTEGRITY
    # =========================================================================
    
    def _mint_nft(
        self,
        *,
        owner_id: str,
        transaction_type: str,
        transaction_id: str,
        amount: float,
        description: str,
        metadata: Dict = None,
        token_prefix: str = "NFT",
        created_at: str = None,
        asset_type: str = None,
        asset_id: str = None,
    ) -> Dict[str, Any]:
        """Mint a verifiable PHINS-CHAIN token into the shared NFT ledger.

        ``asset_type`` / ``asset_id`` stay on the row for existing supply-chain
        readers and are outside the seal.
        """
        from services.nft_ledger import mint_token

        token_id = f"{token_prefix}-{secrets.token_hex(6).upper()}"
        token = mint_token(
            self.nft_ledger,
            owner_id=owner_id,
            transaction_type=transaction_type,
            transaction_id=transaction_id,
            amount=amount,
            description=description,
            metadata=metadata or {},
            token_id=token_id,
            created_at=created_at,
        )
        if asset_type:
            token["asset_type"] = asset_type
        if asset_id:
            token["asset_id"] = asset_id
        return token

    def _record_ledger_entry(self, entry_type: str, supplier_id: str,
                            customer_id: str = None, order_id: str = None,
                            amount: float = 0, commission: float = 0,
                            supplier_payout: float = 0, description: str = "",
                            metadata: Dict = None) -> SupplyChainLedgerEntry:
        """Record an entry on the supply chain ledger"""
        now = datetime.now(timezone.utc)
        entry_id = f"SCL-{now.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4).upper()}"
        
        # Get previous hash for chain
        previous_hash = self.ledger_chain[-1] if self.ledger_chain else "GENESIS"
        
        entry = SupplyChainLedgerEntry(
            entry_id=entry_id,
            timestamp=now.isoformat(),
            entry_type=entry_type,
            supplier_id=supplier_id,
            customer_id=customer_id,
            order_id=order_id,
            amount=amount,
            commission=commission,
            supplier_payout=supplier_payout,
            description=description,
            metadata=metadata or {},
            previous_hash=previous_hash
        )
        
        # Calculate and set hash
        entry.entry_hash = entry.calculate_hash(self.secret_key)
        
        # Platform seal for the supply-chain book. Not a customer cash event.
        platform_nft = self._mint_nft(
            owner_id="PHINS_PLATFORM",
            transaction_type="supply_chain_ledger",
            transaction_id=entry_id,
            amount=amount,
            description=description or f"Supply chain {entry_type}",
            metadata={
                "entry_type": entry_type,
                "supplier_id": supplier_id,
                "customer_id": customer_id,
                "order_id": order_id,
                "amount": amount,
                "hash": (entry.entry_hash or "")[:16],
                "cash_event": False,
                "origin": "supply_chain",
            },
            token_prefix="NFT-SCL",
            created_at=now.isoformat(),
            asset_type="ledger_entry",
            asset_id=entry_id,
        )
        nft_token_id = platform_nft["token_id"]
        entry.nft_token_id = nft_token_id
        
        # Store entry and update chain
        self.ledger[entry_id] = entry.to_dict()
        self.ledger_chain.append(entry.entry_hash)
        
        return entry
    
    def verify_ledger_integrity(self) -> Dict[str, Any]:
        """Verify integrity of the entire supply chain ledger"""
        issues = []
        valid_count = 0
        
        entries = sorted(self.ledger.values(), key=lambda x: x.get("timestamp", ""))
        
        for i, entry_dict in enumerate(entries):
            entry = SupplyChainLedgerEntry(**entry_dict)
            
            # Verify hash
            if not entry.verify_hash(self.secret_key):
                issues.append({
                    "entry_id": entry.entry_id,
                    "issue": "Hash verification failed",
                    "severity": "critical"
                })
            else:
                valid_count += 1
            
            # Verify chain continuity
            if i > 0:
                prev_entry = entries[i - 1]
                if entry.previous_hash != prev_entry.get("entry_hash"):
                    issues.append({
                        "entry_id": entry.entry_id,
                        "issue": "Chain continuity broken",
                        "severity": "critical"
                    })
        
        return {
            "total_entries": len(entries),
            "valid_entries": valid_count,
            "issues": issues,
            "integrity_score": (valid_count / max(1, len(entries))) * 100,
            "chain_length": len(self.ledger_chain),
            "verified_at": datetime.now(timezone.utc).isoformat()
        }
    
    def get_ledger_entries(self, supplier_id: str = None, entry_type: str = None,
                          limit: int = 100) -> List[Dict]:
        """Get ledger entries with optional filtering"""
        entries = list(self.ledger.values())
        
        if supplier_id:
            entries = [e for e in entries if e.get("supplier_id") == supplier_id]
        
        if entry_type:
            entries = [e for e in entries if e.get("entry_type") == entry_type]
        
        entries.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
        return entries[:limit]


# ============================================================================
# SERVICE INITIALIZATION
# ============================================================================

_supply_chain_service = None

def init_supply_chain_service(suppliers: Dict = None,
                             invitations: Dict = None,
                             offers: Dict = None,
                             orders: Dict = None,
                             ledger: Dict = None,
                             health_wallets: Dict = None,
                             billing: Dict = None,
                             nft_ledger: Dict = None,
                             transaction_ledger: Dict = None,
                             record_transaction_func = None) -> SupplyChainEcosystemService:
    """Initialize the supply chain ecosystem service"""
    global _supply_chain_service
    _supply_chain_service = SupplyChainEcosystemService(
        suppliers_store=suppliers,
        invitations_store=invitations,
        offers_store=offers,
        orders_store=orders,
        ledger_store=ledger,
        health_wallets=health_wallets,
        billing_store=billing,
        nft_ledger=nft_ledger,
        transaction_ledger=transaction_ledger,
        record_transaction_func=record_transaction_func
    )
    return _supply_chain_service

def get_supply_chain_service() -> SupplyChainEcosystemService:
    """Get the supply chain service instance"""
    return _supply_chain_service
