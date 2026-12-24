#!/usr/bin/env python3
"""
Comprehensive test suite for Monthly Billing Projection Service.

Tests:
- Customer billing ledger tracking
- Future payment projections
- Prepaid premium discounts
- Risk vs savings allocation
- Data integrity validation
- Hash chain verification

PHINS - Most Advanced AI BI Insurance Platform
"""

import sys
import os
import json
from datetime import datetime, timedelta
from decimal import Decimal

# Add parent directory to path for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from services.monthly_billing_projection_service import (
    MonthlyBillingProjectionService,
    BillingLedgerEntry,
    CustomerBillingProjection,
    PaymentFrequency,
    PrepaidDiscountTier,
    ProjectionEntryStatus,
    PREPAID_DISCOUNT_RATES,
    init_billing_projection_service,
    get_billing_projection_service
)


class TestBillingLedgerEntry:
    """Test cases for BillingLedgerEntry dataclass"""
    
    def test_entry_creation_with_allocation(self):
        """Test ledger entry creation with risk/savings allocation"""
        entry = BillingLedgerEntry(
            entry_id="LEDGER-001",
            customer_id="CUST001",
            customer_email="test@phins.ai",
            policy_id="POL001",
            entry_type="projected",
            payment_period="2026-02",
            due_date="2026-02-01",
            base_amount=Decimal("250.00"),
            risk_percentage=Decimal("75"),
            savings_percentage=Decimal("25")
        )
        
        # Verify allocation calculated correctly
        assert entry.risk_amount == Decimal("187.50")
        assert entry.savings_amount == Decimal("62.50")
        assert entry.final_amount == Decimal("250.00")
    
    def test_entry_with_discount(self):
        """Test ledger entry with prepaid discount applied"""
        entry = BillingLedgerEntry(
            entry_id="LEDGER-002",
            customer_id="CUST001",
            customer_email="test@phins.ai",
            policy_id="POL001",
            entry_type="projected",
            payment_period="2026-Q1",
            due_date="2026-01-01",
            base_amount=Decimal("750.00"),  # 3 months
            discount_rate=Decimal("2.00"),  # 2% quarterly discount
            risk_percentage=Decimal("75"),
            savings_percentage=Decimal("25")
        )
        
        # Verify discount applied
        assert entry.discount_amount == Decimal("15.00")  # 2% of 750
        assert entry.final_amount == Decimal("735.00")  # 750 - 15
        
        # Risk/savings calculated on final (discounted) amount
        assert entry.risk_amount == Decimal("551.25")  # 75% of 735
        assert entry.savings_amount == Decimal("183.75")  # 25% of 735
    
    def test_savings_breakdown_calculation(self):
        """Test savings breakdown into wallet/investment/algo"""
        entry = BillingLedgerEntry(
            entry_id="LEDGER-003",
            customer_id="CUST001",
            customer_email="test@phins.ai",
            policy_id="POL001",
            entry_type="projected",
            payment_period="2026-02",
            due_date="2026-02-01",
            base_amount=Decimal("1000.00"),
            risk_percentage=Decimal("75"),
            savings_percentage=Decimal("25")
        )
        
        # Savings = 25% of 1000 = 250
        entry.calculate_savings_breakdown(
            wallet_pct=Decimal("15"),
            investment_pct=Decimal("60"),
            algo_pct=Decimal("25")
        )
        
        assert entry.wallet_amount == Decimal("37.50")  # 15% of 250
        assert entry.investment_amount == Decimal("150.00")  # 60% of 250
        assert entry.algo_trading_amount == Decimal("62.50")  # 25% of 250
        
        # Total should equal savings_amount
        total = entry.wallet_amount + entry.investment_amount + entry.algo_trading_amount
        assert total == entry.savings_amount
    
    def test_hash_generation(self):
        """Test hash generation for ledger integrity"""
        entry1 = BillingLedgerEntry(
            entry_id="LEDGER-001",
            customer_id="CUST001",
            customer_email="test@phins.ai",
            policy_id="POL001",
            entry_type="projected",
            payment_period="2026-02",
            due_date="2026-02-01",
            base_amount=Decimal("250.00"),
            previous_hash=None
        )
        
        hash1 = entry1.generate_hash()
        assert len(hash1) == 32
        
        # Same entry should produce same hash
        hash1_again = entry1.generate_hash()
        assert hash1 == hash1_again
        
        # Different entry should produce different hash
        entry2 = BillingLedgerEntry(
            entry_id="LEDGER-002",
            customer_id="CUST001",
            customer_email="test@phins.ai",
            policy_id="POL001",
            entry_type="projected",
            payment_period="2026-03",
            due_date="2026-03-01",
            base_amount=Decimal("250.00"),
            previous_hash=hash1
        )
        
        hash2 = entry2.generate_hash()
        assert hash2 != hash1
    
    def test_to_dict(self):
        """Test conversion to dictionary"""
        entry = BillingLedgerEntry(
            entry_id="LEDGER-001",
            customer_id="CUST001",
            customer_email="test@phins.ai",
            policy_id="POL001",
            entry_type="historical",
            payment_period="2026-01",
            due_date="2026-01-15",
            payment_date="2026-01-14",
            base_amount=Decimal("250.00"),
            amount_paid=Decimal("250.00"),
            status=ProjectionEntryStatus.PAID
        )
        
        d = entry.to_dict()
        
        assert d['entry_id'] == "LEDGER-001"
        assert d['customer_email'] == "test@phins.ai"
        assert d['base_amount'] == 250.00
        assert d['status'] == 'paid'
        assert 'risk_amount' in d
        assert 'savings_amount' in d


class TestMonthlyBillingProjectionService:
    """Test cases for MonthlyBillingProjectionService"""
    
    @pytest.fixture
    def sample_customers(self):
        """Sample customers data"""
        return {
            'CUST001': {
                'id': 'CUST001',
                'name': 'Efrat Cohen',
                'first_name': 'Efrat',
                'last_name': 'Cohen',
                'email': 'efrat@phins.ai',
                'phone': '555-1234'
            },
            'CUST002': {
                'id': 'CUST002',
                'name': 'David Levi',
                'first_name': 'David',
                'last_name': 'Levi',
                'email': 'david@phins.ai',
                'phone': '555-5678'
            }
        }
    
    @pytest.fixture
    def sample_policies(self):
        """Sample policies data"""
        return {
            'POL001': {
                'id': 'POL001',
                'customer_id': 'CUST001',
                'type': 'health',
                'status': 'active',
                'monthly_premium': 250.00,
                'annual_premium': 3000.00,
                'start_date': '2026-01-01T00:00:00',
                'billing': json.dumps({
                    'payment_frequency': 'monthly',
                    'risk_percentage': 75,
                    'savings_percentage': 25
                })
            },
            'POL002': {
                'id': 'POL002',
                'customer_id': 'CUST001',
                'type': 'life',
                'status': 'active',
                'monthly_premium': 150.00,
                'annual_premium': 1800.00,
                'start_date': '2026-01-01T00:00:00',
                'billing': json.dumps({
                    'payment_frequency': 'quarterly',
                    'risk_percentage': 80,
                    'savings_percentage': 20
                })
            },
            'POL003': {
                'id': 'POL003',
                'customer_id': 'CUST002',
                'type': 'auto',
                'status': 'active',
                'monthly_premium': 100.00,
                'annual_premium': 1200.00,
                'start_date': '2026-01-01T00:00:00'
            }
        }
    
    @pytest.fixture
    def sample_billing(self):
        """Sample billing data - historical bills"""
        return {
            'BILL001': {
                'id': 'BILL001',
                'policy_id': 'POL001',
                'customer_id': 'CUST001',
                'amount': 250.00,
                'amount_paid': 250.00,
                'status': 'paid',
                'due_date': '2026-01-15',
                'paid_date': '2026-01-14',
                'premium_allocation': json.dumps({
                    'risk_percentage': 75,
                    'savings_percentage': 25
                })
            },
            'BILL002': {
                'id': 'BILL002',
                'policy_id': 'POL001',
                'customer_id': 'CUST001',
                'amount': 250.00,
                'amount_paid': 250.00,
                'status': 'paid',
                'due_date': '2026-02-15',
                'paid_date': '2026-02-10'
            },
            'BILL003': {
                'id': 'BILL003',
                'policy_id': 'POL001',
                'customer_id': 'CUST001',
                'amount': 250.00,
                'amount_paid': 0.00,
                'status': 'outstanding',
                'due_date': '2026-03-15'
            }
        }
    
    @pytest.fixture
    def service(self, sample_customers, sample_policies, sample_billing):
        """Create service instance with sample data"""
        return MonthlyBillingProjectionService(
            customers=sample_customers,
            policies=sample_policies,
            billing=sample_billing,
            claims={},
            health_wallets={},
            investment_accounts={}
        )
    
    def test_get_customer_projection_by_id(self, service):
        """Test getting projection by customer ID"""
        projections = service.get_customer_billing_projection(
            customer_id='CUST001',
            projection_months=6
        )
        
        assert len(projections) == 2  # Two policies for CUST001
        
        # Find the health policy projection
        health_proj = next(p for p in projections if p.policy_type == 'health')
        
        assert health_proj.customer_email == 'efrat@phins.ai'
        assert health_proj.customer_name == 'Efrat Cohen'
        assert health_proj.monthly_premium == Decimal('250.00')
        assert health_proj.risk_percentage == Decimal('75')
        assert health_proj.savings_percentage == Decimal('25')
        
        # Should have historical entries from billing data
        assert len(health_proj.historical_entries) > 0
        
        # Should have projected entries for 6 months
        assert len(health_proj.projected_entries) > 0
    
    def test_get_customer_projection_by_email(self, service):
        """Test getting projection by customer email"""
        projections = service.get_customer_billing_projection(
            customer_email='efrat@phins.ai',
            projection_months=12
        )
        
        assert len(projections) == 2  # Two policies
        assert all(p.customer_email == 'efrat@phins.ai' for p in projections)
    
    def test_projection_includes_historical_payments(self, service):
        """Test that projections include historical payments"""
        projections = service.get_customer_billing_projection(
            customer_id='CUST001',
            policy_id='POL001'
        )
        
        assert len(projections) == 1
        proj = projections[0]
        
        # Should have 3 historical entries (BILL001, BILL002, BILL003)
        assert len(proj.historical_entries) == 3
        
        # Check paid entries
        paid_entries = [e for e in proj.historical_entries if e.status == ProjectionEntryStatus.PAID]
        assert len(paid_entries) == 2
        
        # Check outstanding entry
        outstanding = [e for e in proj.historical_entries if e.status == ProjectionEntryStatus.DUE]
        assert len(outstanding) == 1
    
    def test_policy_projection_does_not_mix_other_policy_bills(self, service):
        """Historical entries must remain policy-scoped for integrity."""
        projections = service.get_customer_billing_projection(
            customer_id='CUST001',
            policy_id='POL002'
        )
        
        assert len(projections) == 1
        proj = projections[0]
        
        # Sample billing data only has POL001 bills.
        assert len(proj.historical_entries) == 0
    
    def test_projection_totals_calculation(self, service):
        """Test that projection totals are calculated correctly"""
        projections = service.get_customer_billing_projection(
            customer_id='CUST001',
            policy_id='POL001',
            projection_months=6
        )
        
        proj = projections[0]
        
        # Total billed should include historical
        assert proj.total_billed > 0
        
        # Total paid should match paid bills
        assert proj.total_paid == Decimal('500.00')  # BILL001 + BILL002
        
        # Total outstanding should be the unpaid amount
        assert proj.total_outstanding == Decimal('250.00')  # BILL003
        
        # Risk/savings allocation totals
        assert proj.total_risk_allocated > 0
        assert proj.total_savings_allocated > 0
    
    def test_prepaid_discount_quarterly(self, service):
        """Test prepaid discount calculation for quarterly"""
        result = service.apply_prepaid_discount(
            customer_id='CUST001',
            policy_id='POL001',
            prepaid_months=3
        )
        
        assert 'calculation' in result
        assert result['discount_tier'] == 'quarterly'
        assert result['discount_rate_pct'] == 2.0
        
        # 3 months at $250 = $750, 2% discount = $15
        assert result['calculation']['base_amount'] == 750.00
        assert result['calculation']['discount_amount'] == 15.00
        assert result['calculation']['final_amount'] == 735.00
    
    def test_prepaid_discount_semi_annual(self, service):
        """Test prepaid discount calculation for semi-annual"""
        result = service.apply_prepaid_discount(
            customer_id='CUST001',
            policy_id='POL001',
            prepaid_months=6
        )
        
        assert result['discount_tier'] == 'semi_annual'
        assert result['discount_rate_pct'] == 4.0
        
        # 6 months at $250 = $1500, 4% discount = $60
        assert result['calculation']['base_amount'] == 1500.00
        assert result['calculation']['discount_amount'] == 60.00
        assert result['calculation']['final_amount'] == 1440.00
    
    def test_prepaid_discount_annual(self, service):
        """Test prepaid discount calculation for annual"""
        result = service.apply_prepaid_discount(
            customer_id='CUST001',
            policy_id='POL001',
            prepaid_months=12
        )
        
        assert result['discount_tier'] == 'annual'
        assert result['discount_rate_pct'] == 6.0
        
        # 12 months at $250 = $3000, 6% discount = $180
        assert result['calculation']['base_amount'] == 3000.00
        assert result['calculation']['discount_amount'] == 180.00
        assert result['calculation']['final_amount'] == 2820.00
    
    def test_data_integrity_validation_passes(self, service):
        """Test data integrity validation passes for valid data"""
        result = service.validate_billing_integrity(customer_id='CUST001')
        
        assert result['validation_result'] == 'passed'
        assert result['bills_validated'] > 0
    
    def test_data_integrity_detects_duplicate_ids(self):
        """Test that validation detects duplicate bill IDs"""
        billing_with_dupe = {
            'BILL001': {
                'id': 'BILL001',
                'customer_id': 'CUST001',
                'amount': 250.00
            },
            'BILL001_DUPE': {
                'id': 'BILL001',  # Duplicate ID!
                'customer_id': 'CUST001',
                'amount': 300.00
            }
        }
        
        service = MonthlyBillingProjectionService(
            customers={'CUST001': {'id': 'CUST001', 'email': 'test@phins.ai'}},
            policies={},
            billing=billing_with_dupe
        )
        
        result = service.validate_billing_integrity(customer_id='CUST001')
        
        # Should detect duplicate
        duplicate_issues = [i for i in result['issues'] if i['type'] == 'duplicate_bill_id']
        assert len(duplicate_issues) > 0
    
    def test_data_integrity_detects_overpayment(self):
        """Test that validation detects overpayment"""
        billing = {
            'BILL001': {
                'id': 'BILL001',
                'customer_id': 'CUST001',
                'amount': 250.00,
                'amount_paid': 300.00,  # Overpayment!
                'status': 'paid'
            }
        }
        
        service = MonthlyBillingProjectionService(
            customers={'CUST001': {'id': 'CUST001', 'email': 'test@phins.ai'}},
            policies={},
            billing=billing
        )
        
        result = service.validate_billing_integrity(customer_id='CUST001')
        
        overpayment_issues = [i for i in result['issues'] if i['type'] == 'overpayment']
        assert len(overpayment_issues) > 0
    
    def test_ledger_hash_chain_integrity(self, service):
        """Test that ledger hash chain is maintained"""
        projections = service.get_customer_billing_projection(
            customer_id='CUST001',
            policy_id='POL001'
        )
        
        proj = projections[0]
        
        # Integrity should be verified
        assert proj.integrity_verified is True
        assert proj.ledger_hash is not None
        assert len(proj.ledger_hash) == 32
        
        # Check hash chain
        all_entries = proj.historical_entries + proj.projected_entries
        
        for i, entry in enumerate(all_entries):
            if i == 0:
                assert entry.previous_hash is None
            else:
                assert entry.previous_hash == all_entries[i-1].ledger_hash
    
    def test_customer_billing_summary(self, service):
        """Test getting billing summary"""
        summary = service.get_customer_billing_summary(customer_id='CUST001')
        
        assert 'summary' in summary
        assert summary['customer_email'] == 'efrat@phins.ai'
        assert summary['summary']['total_policies'] == 2
        assert summary['summary']['total_bills'] >= 3
        assert summary['summary']['total_paid'] >= 500.00
        
        assert 'allocation_breakdown' in summary
        assert 'policies' in summary
    
    def test_payment_frequency_detection(self, service):
        """Test payment frequency is detected from policy"""
        projections = service.get_customer_billing_projection(
            customer_id='CUST001'
        )
        
        # Find monthly and quarterly policies
        monthly_proj = next(p for p in projections if p.policy_type == 'health')
        quarterly_proj = next(p for p in projections if p.policy_type == 'life')
        
        assert monthly_proj.payment_frequency == PaymentFrequency.MONTHLY
        assert quarterly_proj.payment_frequency == PaymentFrequency.QUARTERLY
        
        # Quarterly should have discount tier
        assert quarterly_proj.prepaid_tier == PrepaidDiscountTier.QUARTERLY
        assert quarterly_proj.prepaid_discount_rate == Decimal('2.00')
    
    def test_payment_frequency_detection_supports_frequency_key(self, sample_customers):
        """Policies using billing.frequency should map correctly."""
        policies = {
            'POLFREQ': {
                'id': 'POLFREQ',
                'customer_id': 'CUST001',
                'type': 'health',
                'status': 'active',
                'monthly_premium': 100.00,
                'annual_premium': 1200.00,
                'start_date': '2026-01-01T00:00:00',
                'billing': {
                    'frequency': 'quarterly',
                    'risk_percentage': 75,
                    'savings_percentage': 25
                }
            }
        }
        service = MonthlyBillingProjectionService(
            customers=sample_customers,
            policies=policies,
            billing={}
        )
        
        projections = service.get_customer_billing_projection(
            customer_id='CUST001',
            policy_id='POLFREQ'
        )
        
        assert len(projections) == 1
        assert projections[0].payment_frequency == PaymentFrequency.QUARTERLY
    
    def test_projection_to_dict(self, service):
        """Test projection conversion to dictionary"""
        projections = service.get_customer_billing_projection(
            customer_id='CUST001',
            policy_id='POL001'
        )
        
        proj_dict = projections[0].to_dict()
        
        assert 'customer_id' in proj_dict
        assert 'customer_email' in proj_dict
        assert 'policy_id' in proj_dict
        assert 'summary' in proj_dict
        assert 'historical_payments' in proj_dict
        assert 'future_projections' in proj_dict
        assert 'ledger_hash' in proj_dict
        assert 'integrity_verified' in proj_dict
    
    def test_risk_savings_allocation_in_projections(self, service):
        """Test that risk/savings allocation is included in projections"""
        projections = service.get_customer_billing_projection(
            customer_id='CUST001',
            policy_id='POL001',
            projection_months=3
        )
        
        proj = projections[0]
        
        # Check projected entries have allocation
        for entry in proj.projected_entries:
            assert entry.risk_amount > 0
            assert entry.savings_amount > 0
            assert entry.risk_amount + entry.savings_amount == entry.final_amount
            
            # Check savings breakdown
            assert entry.wallet_amount >= 0
            assert entry.investment_amount >= 0
            assert entry.algo_trading_amount >= 0


class TestPrepaidDiscountTiers:
    """Test prepaid discount tier calculations"""
    
    def test_discount_rates(self):
        """Test that discount rates are correctly defined"""
        assert PREPAID_DISCOUNT_RATES[PrepaidDiscountTier.NONE] == Decimal('0.00')
        assert PREPAID_DISCOUNT_RATES[PrepaidDiscountTier.QUARTERLY] == Decimal('2.00')
        assert PREPAID_DISCOUNT_RATES[PrepaidDiscountTier.SEMI_ANNUAL] == Decimal('4.00')
        assert PREPAID_DISCOUNT_RATES[PrepaidDiscountTier.ANNUAL] == Decimal('6.00')
    
    def test_minimal_discount_rate(self):
        """Test that discounts are minimal to protect revenue"""
        # Verify quarterly discount is small (2%)
        quarterly_discount = PREPAID_DISCOUNT_RATES[PrepaidDiscountTier.QUARTERLY]
        assert quarterly_discount <= Decimal('5.00')  # Max 5%
        
        # Verify annual discount is reasonable (6%)
        annual_discount = PREPAID_DISCOUNT_RATES[PrepaidDiscountTier.ANNUAL]
        assert annual_discount <= Decimal('10.00')  # Max 10%


class TestServiceInitialization:
    """Test service initialization and singleton behavior"""
    
    def test_init_billing_projection_service(self):
        """Test service initialization function"""
        service = init_billing_projection_service(
            customers={'CUST001': {'id': 'CUST001', 'email': 'test@phins.ai'}},
            policies={},
            billing={}
        )
        
        assert service is not None
        assert isinstance(service, MonthlyBillingProjectionService)
    
    def test_get_billing_projection_service(self):
        """Test getting singleton instance"""
        # Initialize first
        init_billing_projection_service(
            customers={'CUST001': {'id': 'CUST001', 'email': 'test@phins.ai'}},
            policies={},
            billing={}
        )
        
        service = get_billing_projection_service()
        assert service is not None


class TestEdgeCases:
    """Test edge cases and error handling"""
    
    def test_empty_billing_data(self):
        """Test with no billing data"""
        service = MonthlyBillingProjectionService(
            customers={'CUST001': {'id': 'CUST001', 'email': 'test@phins.ai'}},
            policies={
                'POL001': {
                    'id': 'POL001',
                    'customer_id': 'CUST001',
                    'monthly_premium': 100.00,
                    'status': 'active',
                    'start_date': '2026-01-01'
                }
            },
            billing={}
        )
        
        projections = service.get_customer_billing_projection(
            customer_id='CUST001'
        )
        
        assert len(projections) == 1
        assert len(projections[0].historical_entries) == 0
        assert len(projections[0].projected_entries) > 0
    
    def test_customer_not_found(self):
        """Test with non-existent customer"""
        service = MonthlyBillingProjectionService(
            customers={},
            policies={},
            billing={}
        )
        
        projections = service.get_customer_billing_projection(
            customer_id='NONEXISTENT'
        )
        
        assert projections == []
    
    def test_customer_with_no_policies(self):
        """Test customer with no policies"""
        service = MonthlyBillingProjectionService(
            customers={'CUST001': {'id': 'CUST001', 'email': 'test@phins.ai'}},
            policies={},  # No policies
            billing={}
        )
        
        projections = service.get_customer_billing_projection(
            customer_id='CUST001'
        )
        
        assert projections == []
    
    def test_policy_with_zero_premium(self):
        """Test policy with zero premium"""
        service = MonthlyBillingProjectionService(
            customers={'CUST001': {'id': 'CUST001', 'email': 'test@phins.ai'}},
            policies={
                'POL001': {
                    'id': 'POL001',
                    'customer_id': 'CUST001',
                    'monthly_premium': 0,  # Zero premium
                    'annual_premium': 0,
                    'status': 'active',
                    'start_date': '2026-01-01'
                }
            },
            billing={}
        )
        
        projections = service.get_customer_billing_projection(
            customer_id='CUST001'
        )
        
        assert len(projections) == 1
        # Projections should handle zero premium gracefully
        for entry in projections[0].projected_entries:
            assert entry.base_amount == Decimal('0')
    
    def test_invalid_policy_id_for_prepaid(self):
        """Test prepaid discount with invalid policy ID"""
        service = MonthlyBillingProjectionService(
            customers={'CUST001': {'id': 'CUST001', 'email': 'test@phins.ai'}},
            policies={},
            billing={}
        )
        
        result = service.apply_prepaid_discount(
            customer_id='CUST001',
            policy_id='INVALID',
            prepaid_months=3
        )
        
        assert 'error' in result


class TestProjectionRouteEmptyState:
    """`/api/billing/projections` for a customer who has no policy yet."""

    BASE_URL = os.environ.get('TEST_BASE_URL') or f"http://127.0.0.1:{os.environ.get('TEST_PORT', '8000')}"
    URL = BASE_URL + '/api/billing/projections'

    @pytest.fixture
    def portal(self):
        import web_portal.server as portal
        portal.CUSTOMERS['CUST-PROJ-EMPTY'] = {
            'id': 'CUST-PROJ-EMPTY', 'name': 'Noa Empty', 'email': 'noa.empty@example.com'}
        marked = getattr(portal, '_TEST_PORTS_INITIALIZED', None)
        if isinstance(marked, set):
            marked.add(int(os.environ.get('TEST_PORT', '8000')))
        return portal

    @staticmethod
    def _session(portal, role, username, customer_id=None):
        token = f'phins_projection-{role}-{customer_id or "staff"}'
        # Stamped as a login is, so the session holds after an earlier test's crisis drop.
        portal.SESSIONS[token] = portal._stamp_session_payload(
            {'username': username, 'role': role, 'customer_id': customer_id,
             'expires': '2099-01-01T00:00:00'})
        if role == 'customer':
            portal.USERS[username] = {**portal.hash_password('does-not-matter'), 'role': 'customer',
                                      'name': 'Noa Empty', 'customer_id': customer_id}
        return {'Authorization': f'Bearer {token}'}

    def test_resolve_customer_id_tells_on_record_from_unknown(self):
        service = MonthlyBillingProjectionService(
            customers={'CUST001': {'id': 'CUST001', 'email': 'Test@phins.ai'}}, policies={}, billing={})
        assert service.resolve_customer_id('CUST001') == 'CUST001'
        assert service.resolve_customer_id(None, 'test@PHINS.ai') == 'CUST001'
        assert service.resolve_customer_id('CUST404') is None
        assert service.resolve_customer_id(None, 'nobody@phins.ai') is None
        assert service.resolve_customer_id() is None
        assert service.get_customer_billing_projection(customer_id='CUST001') == []
        assert service.get_customer_billing_projection(customer_id='CUST404') == []

    def test_a_customer_with_no_policy_gets_an_empty_schedule(self, portal):
        import requests
        headers = self._session(portal, 'customer', 'noa.empty@example.com', 'CUST-PROJ-EMPTY')
        response = requests.get(self.URL, headers=headers, params={'customer_id': 'CUST-PROJ-EMPTY', 'months': 6})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body['success'] is True
        assert body['projections'] == [] and body['total_policies'] == 0
        assert body['projection_months'] == 6

        posted = requests.post(self.URL, headers=headers, json={'months': 6})
        assert posted.status_code == 200, posted.text
        assert posted.json()['projections'] == []

    def test_a_customer_asking_for_another_customer_still_reads_only_their_own(self, portal):
        import requests
        portal.CUSTOMERS['CUST-PROJ-OTHER'] = {'id': 'CUST-PROJ-OTHER', 'email': 'other@example.com'}
        portal.POLICIES['POL-PROJ-OTHER'] = {
            'id': 'POL-PROJ-OTHER', 'customer_id': 'CUST-PROJ-OTHER', 'status': 'active',
            'monthly_premium': 120.0, 'annual_premium': 1440.0, 'start_date': '2026-01-01'}
        try:
            headers = self._session(portal, 'customer', 'noa.empty@example.com', 'CUST-PROJ-EMPTY')
            response = requests.get(self.URL, headers=headers, params={'customer_id': 'CUST-PROJ-OTHER'})
            assert response.status_code == 200, response.text
            assert response.json()['projections'] == []
            assert 'POL-PROJ-OTHER' not in response.text
        finally:
            portal.POLICIES.pop('POL-PROJ-OTHER', None)
            portal.CUSTOMERS.pop('CUST-PROJ-OTHER', None)

    def test_an_unknown_customer_or_policy_is_still_not_found(self, portal):
        import requests
        admin = self._session(portal, 'admin', 'projection-admin')
        missing = requests.get(self.URL, headers=admin, params={'customer_id': 'CUST-PROJ-NOBODY'})
        assert missing.status_code == 404 and 'error' in missing.json()
        by_email = requests.get(self.URL, headers=admin, params={'customer_email': 'nobody@example.com'})
        assert by_email.status_code == 404 and 'error' in by_email.json()
        policy = requests.get(self.URL, headers=admin,
                              params={'customer_id': 'CUST-PROJ-EMPTY', 'policy_id': 'POL-PROJ-NOPE'})
        assert policy.status_code == 404 and 'error' in policy.json()
        assert requests.get(self.URL, headers=admin).status_code == 400

        customer = self._session(portal, 'customer', 'noa.empty@example.com', 'CUST-PROJ-EMPTY')
        own_policy = requests.get(self.URL, headers=customer, params={'policy_id': 'POL-PROJ-NOPE'})
        assert own_policy.status_code == 404 and 'error' in own_policy.json()

    @pytest.mark.parametrize('role', ['admin', 'accountant'])
    def test_only_the_customer_can_tell_their_empty_schedule_from_an_unknown_customer(self, portal, role):
        """Staff who read a customer's book get the same 404 for a customer on record with no policy and for nobody."""
        import requests
        headers = self._session(portal, role, f'projection-{role}')
        for method, by in (('get', 'params'), ('post', 'json')):
            call = getattr(requests, method)
            on_record = call(self.URL, headers=headers, **{by: {'customer_id': 'CUST-PROJ-EMPTY'}})
            unknown = call(self.URL, headers=headers, **{by: {'customer_id': 'CUST-PROJ-NOBODY'}})
            assert on_record.status_code == unknown.status_code == 404, (method, on_record.text)
            assert set(on_record.json()) == set(unknown.json())
            by_email = call(self.URL, headers=headers, **{by: {'customer_email': 'noa.empty@example.com'}})
            assert by_email.status_code == 404, (method, by_email.text)

    @pytest.mark.parametrize('role', ['agent', 'supplier'])
    def test_an_agent_or_supplier_cannot_read_another_customers_schedule(self, portal, role):
        import requests
        headers = self._session(portal, role, f'projection-{role}')
        for method, by in (('get', 'params'), ('post', 'json')):
            call = getattr(requests, method)
            refused = call(self.URL, headers=headers, **{by: {'customer_id': 'CUST-PROJ-EMPTY'}})
            assert refused.status_code == 403, (method, refused.text)

    def test_a_caller_with_no_session_cannot_tell_a_customer_on_record_from_an_unknown_one(self, portal):
        import requests
        on_record = requests.get(self.URL, params={'customer_email': 'noa.empty@example.com'})
        unknown = requests.get(self.URL, params={'customer_email': 'nobody@example.com'})
        assert on_record.status_code == unknown.status_code == 404
        assert set(on_record.json()) == set(unknown.json())


class TestProjectionRoutesAreClosed:
    """Projection, summary, integrity, prepaid discount, and next-due stay on the named customer or staff."""

    BASE_URL = os.environ.get('TEST_BASE_URL') or f"http://127.0.0.1:{os.environ.get('TEST_PORT', '8000')}"

    @pytest.fixture
    def books(self):
        import web_portal.server as portal
        owner, other = 'CUST-PROJ-GATE-1', 'CUST-PROJ-GATE-2'
        policy, other_policy = 'POL-PROJ-GATE-1', 'POL-PROJ-GATE-2'
        bill, other_bill = 'BILL-PROJ-GATE-1', 'BILL-PROJ-GATE-2'
        for customer_id, policy_id, bill_id, email in (
            (owner, policy, bill, 'owner.gate@example.com'),
            (other, other_policy, other_bill, 'other.gate@example.com'),
        ):
            portal.CUSTOMERS[customer_id] = {'id': customer_id, 'name': customer_id, 'email': email}
            portal.POLICIES[policy_id] = {
                'id': policy_id, 'customer_id': customer_id, 'status': 'active',
                'monthly_premium': 120.0, 'annual_premium': 1440.0, 'start_date': '2026-01-01'}
            portal.BILLING[bill_id] = {
                'id': bill_id, 'bill_id': bill_id, 'policy_id': policy_id, 'customer_id': customer_id,
                'amount_due': 120.0, 'amount_paid': 0.0, 'status': 'outstanding',
                'due_date': '2026-12-01T00:00:00'}
        marked = getattr(portal, '_TEST_PORTS_INITIALIZED', None)
        if isinstance(marked, set):
            marked.add(int(os.environ.get('TEST_PORT', '8000')))
        tokens = {}
        for name, role, customer_id in (
            ('owner', 'customer', owner),
            ('other', 'customer', other),
            ('agent', 'agent', None),
            ('admin', 'admin', None),
            ('accountant', 'accountant', None),
        ):
            token = f'phins_proj_gate_{name}'
            portal.SESSIONS[token] = portal._stamp_session_payload(
                {'username': token, 'role': role, 'customer_id': customer_id,
                 'expires': '2099-01-01T00:00:00'})
            portal.USERS[token] = {**portal.hash_password('does-not-matter'), 'role': role,
                                   'customer_id': customer_id}
            tokens[name] = {'Authorization': f'Bearer {token}'}
        try:
            yield portal, owner, other, policy, tokens
        finally:
            for token in [f'phins_proj_gate_{name}' for name in tokens]:
                portal.SESSIONS.pop(token, None)
                portal.USERS.pop(token, None)
            for key in (bill, other_bill):
                portal.BILLING.pop(key, None)
            for key in (policy, other_policy):
                portal.POLICIES.pop(key, None)
            for key in (owner, other):
                portal.CUSTOMERS.pop(key, None)

    def _call(self, method, path, headers=None, payload=None):
        import requests
        url = self.BASE_URL + path
        if method == 'get':
            response = requests.get(url, headers=headers or {})
        else:
            response = requests.post(url, headers=headers or {}, json=payload or {})
        try:
            body = response.json()
        except ValueError:
            body = {'error': response.text}
        return response.status_code, body

    def test_named_projection_reads_stay_on_the_customer_or_staff(self, books):
        portal, owner, other, policy, tokens = books
        reads = (
            ('get', f'/api/billing/projections?customer_id={owner}'),
            ('post', '/api/billing/projections'),
            ('get', f'/api/billing/projections/summary?customer_id={owner}'),
            ('get', f'/api/billing/projections/integrity?customer_id={owner}'),
            ('post', '/api/billing/projections/integrity'),
            ('post', '/api/billing/projections/prepaid-discount'),
        )
        post_bodies = {
            '/api/billing/projections': {'customer_id': owner},
            '/api/billing/projections/integrity': {'customer_id': owner},
            '/api/billing/projections/prepaid-discount': {
                'customer_id': owner, 'policy_id': policy, 'prepaid_months': 3},
        }
        for method, path in reads:
            route = path.split('?')[0]
            payload = post_bodies.get(route)
            status, body = self._call(method, path, headers=tokens['other'], payload=payload)
            assert status in (200, 403), (path, status, body)
            if status == 200:
                text = json.dumps(body)
                assert owner not in text and policy not in text, (path, body)
            status, body = self._call(method, path, headers=tokens['agent'], payload=payload)
            assert status == 403, (path, status, body)
            status, body = self._call(method, path, headers=tokens['owner'], payload=payload)
            assert status == 200, (path, status, body)
            status, body = self._call(method, path, headers=tokens['accountant'], payload=payload)
            assert status == 200, (path, status, body)

        status, body = self._call('get', '/api/billing/next-due', headers=tokens['owner'])
        assert status == 200 and body['next_due']['customer_id'] == owner, body
        status, body = self._call('get', '/api/billing/next-due', headers=tokens['other'])
        assert status == 200 and (body['next_due'] or {}).get('customer_id') in (None, other), body
        status, body = self._call('get', '/api/billing/next-due', headers=tokens['agent'])
        assert status == 403, body
        status, body = self._call('get', '/api/billing/next-due', headers=tokens['admin'])
        assert status == 200 and body['next_due'], body

        status, body = self._call('get', '/api/billing/projections/integrity', headers=tokens['owner'])
        assert status == 200, body
        status, body = self._call('get', '/api/billing/projections/integrity', headers=tokens['agent'])
        assert status == 403, body
        status, body = self._call('get', '/api/billing/projections/integrity', headers=tokens['accountant'])
        assert status == 200, body

    def test_unsigned_projection_reads_are_refused_outside_test_mode(self, books, monkeypatch):
        portal, owner, other, policy, tokens = books
        monkeypatch.setattr(portal, 'PHINS_TEST_MODE', False)
        for method, path, payload in (
            ('get', f'/api/billing/projections?customer_id={owner}', None),
            ('get', f'/api/billing/projections?customer_email=owner.gate@example.com', None),
            ('post', '/api/billing/projections', {'customer_id': owner}),
            ('get', f'/api/billing/projections/summary?customer_id={owner}', None),
            ('get', f'/api/billing/projections/integrity?customer_id={owner}', None),
            ('get', '/api/billing/projections/integrity', None),
            ('post', '/api/billing/projections/integrity', {'customer_id': owner}),
            ('post', '/api/billing/projections/prepaid-discount',
             {'customer_id': owner, 'policy_id': policy, 'prepaid_months': 3}),
            ('get', '/api/billing/next-due', None),
        ):
            status, body = self._call(method, path, payload=payload)
            assert status == 401, (path, status, body)


class TestBillingListAndAutoPayReportsAreClosed:
    """GET /api/billing and auto-pay reports stay on the named customer or staff."""

    BASE_URL = os.environ.get('TEST_BASE_URL') or f"http://127.0.0.1:{os.environ.get('TEST_PORT', '8000')}"

    @pytest.fixture
    def books(self):
        import web_portal.server as portal
        owner, other = 'CUST-BILL-LIST-1', 'CUST-BILL-LIST-2'
        policy, other_policy = 'POL-BILL-LIST-1', 'POL-BILL-LIST-2'
        bill, other_bill = 'BILL-BILL-LIST-1', 'BILL-BILL-LIST-2'
        report_id = 'APR-BILL-LIST-1'
        for customer_id, policy_id, bill_id in (
            (owner, policy, bill),
            (other, other_policy, other_bill),
        ):
            portal.CUSTOMERS[customer_id] = {
                'id': customer_id, 'name': customer_id, 'email': f'{customer_id.lower()}@example.com'}
            portal.POLICIES[policy_id] = {
                'id': policy_id, 'customer_id': customer_id, 'status': 'active',
                'monthly_premium': 120.0, 'annual_premium': 1440.0}
            portal.BILLING[bill_id] = {
                'id': bill_id, 'bill_id': bill_id, 'policy_id': policy_id, 'customer_id': customer_id,
                'amount_due': 120.0, 'amount_paid': 0.0, 'status': 'outstanding',
                'due_date': '2026-12-01T00:00:00'}
        portal.AUTO_PAY_RUN_REPORTS[report_id] = {
            'report_id': report_id,
            'executed_at': '2026-12-01T06:15:00',
            'payments': [
                {'customer_id': owner, 'policy_id': policy, 'amount': 120.0},
                {'customer_id': other, 'policy_id': other_policy, 'amount': 80.0},
            ],
            'failed': [],
            'notifications': [],
            'policy_updates': [],
            'processed': 2,
            'failed_count': 0,
            'total_amount': 200.0,
        }
        marked = getattr(portal, '_TEST_PORTS_INITIALIZED', None)
        if isinstance(marked, set):
            marked.add(int(os.environ.get('TEST_PORT', '8000')))
        tokens = {}
        for name, role, customer_id in (
            ('owner', 'customer', owner),
            ('other', 'customer', other),
            ('agent', 'agent', None),
            ('agent_owner', 'agent', owner),
            ('supplier', 'supplier', None),
            ('claims', 'claims_adjuster', None),
            ('admin', 'admin', None),
            ('accountant', 'accountant', None),
            ('underwriter', 'underwriter', None),
        ):
            token = f'phins_bill_list_{name}'
            portal.SESSIONS[token] = portal._stamp_session_payload(
                {'username': token, 'role': role, 'customer_id': customer_id,
                 'expires': '2099-01-01T00:00:00'})
            portal.USERS[token] = {**portal.hash_password('does-not-matter'), 'role': role,
                                   'customer_id': customer_id}
            tokens[name] = {'Authorization': f'Bearer {token}'}
        try:
            yield portal, owner, other, bill, other_bill, report_id, tokens
        finally:
            for token in [f'phins_bill_list_{name}' for name in tokens]:
                portal.SESSIONS.pop(token, None)
                portal.USERS.pop(token, None)
            portal.AUTO_PAY_RUN_REPORTS.pop(report_id, None)
            for key in (bill, other_bill):
                portal.BILLING.pop(key, None)
            for key in (policy, other_policy):
                portal.POLICIES.pop(key, None)
            for key in (owner, other):
                portal.CUSTOMERS.pop(key, None)

    def _get(self, path, headers=None):
        import requests
        response = requests.get(self.BASE_URL + path, headers=headers or {})
        try:
            body = response.json()
        except ValueError:
            body = {'error': response.text}
        return response.status_code, body

    def test_named_billing_list_stays_on_the_customer_or_staff(self, books):
        portal, owner, other, bill, other_bill, report_id, tokens = books
        status, body = self._get(f'/api/billing?customer_id={owner}', headers=tokens['owner'])
        assert status == 200, body
        assert {row['id'] for row in body['bills']} == {bill}

        status, body = self._get(f'/api/billing?customer_id={owner}', headers=tokens['other'])
        assert status == 403, body

        status, body = self._get(f'/api/billing?customer_id={owner}', headers=tokens['agent'])
        assert status == 403, body
        status, body = self._get(f'/api/billing?customer_id={owner}', headers=tokens['supplier'])
        assert status == 403, body
        status, body = self._get(f'/api/billing?customer_id={other}', headers=tokens['agent_owner'])
        assert status == 403, body
        status, body = self._get('/api/billing', headers=tokens['agent_owner'])
        assert status == 200, body
        assert {row['id'] for row in body['bills']} == {bill}

        status, body = self._get(f'/api/billing?customer_id={owner}', headers=tokens['claims'])
        assert status == 200, body
        assert {row['id'] for row in body['bills']} == {bill}
        status, body = self._get('/api/billing', headers=tokens['accountant'])
        assert status == 200, body
        ids = {row['id'] for row in body['bills']}
        assert bill in ids and other_bill in ids
        status, body = self._get('/api/billing', headers=tokens['claims'])
        assert status == 403, body

    def test_named_autopay_reports_stay_on_the_customer_or_staff(self, books):
        portal, owner, other, bill, other_bill, report_id, tokens = books
        status, body = self._get('/api/billing/auto-pay/reports', headers=tokens['owner'])
        assert status == 200, body
        payments = [p for item in body['items'] for p in item.get('payments', [])]
        assert payments and all(p['customer_id'] == owner for p in payments)

        status, body = self._get(
            f'/api/billing/auto-pay/reports?customer_id={owner}', headers=tokens['other'])
        assert status == 403, body
        status, body = self._get(
            f'/api/billing/auto-pay/reports?customer_id={owner}', headers=tokens['agent'])
        assert status == 403, body
        status, body = self._get(
            f'/api/billing/auto-pay/reports?customer_id={owner}', headers=tokens['supplier'])
        assert status == 403, body
        status, body = self._get(
            f'/api/billing/auto-pay/reports?customer_id={other}', headers=tokens['agent_owner'])
        assert status == 403, body

        status, body = self._get(
            f'/api/billing/auto-pay/reports?customer_id={owner}', headers=tokens['claims'])
        assert status == 200, body
        payments = [p for item in body['items'] for p in item.get('payments', [])]
        assert payments and all(p['customer_id'] == owner for p in payments)

        status, body = self._get('/api/billing/auto-pay/reports', headers=tokens['accountant'])
        assert status == 200, body
        payments = [p for item in body['items'] for p in item.get('payments', [])]
        assert {p['customer_id'] for p in payments} >= {owner, other}

        status, body = self._get('/api/billing/auto-pay/reports', headers=tokens['claims'])
        assert status == 403, body

    def test_unsigned_billing_list_and_reports_are_refused_outside_test_mode(self, books, monkeypatch):
        portal, owner, other, bill, other_bill, report_id, tokens = books
        monkeypatch.setattr(portal, 'PHINS_TEST_MODE', False)
        for path in (
            '/api/billing',
            f'/api/billing?customer_id={owner}',
            '/api/billing/auto-pay/reports',
            f'/api/billing/auto-pay/reports?customer_id={owner}',
        ):
            status, body = self._get(path)
            assert status == 401, (path, status, body)


class TestBillingValidateCard:
    """POST /api/billing/validate-card uses the module-level SecurityValidator."""

    BASE_URL = os.environ.get('TEST_BASE_URL') or f"http://127.0.0.1:{os.environ.get('TEST_PORT', '8000')}"
    VALID_VISA = '4532015112830366'

    @pytest.fixture
    def session(self):
        import web_portal.server as portal
        token = 'phins_validate_card_owner'
        portal.SESSIONS[token] = portal._stamp_session_payload(
            {'username': token, 'role': 'customer', 'customer_id': 'CUST-VALIDATE-CARD-1',
             'expires': '2099-01-01T00:00:00'})
        portal.USERS[token] = {**portal.hash_password('does-not-matter'), 'role': 'customer',
                               'customer_id': 'CUST-VALIDATE-CARD-1'}
        marked = getattr(portal, '_TEST_PORTS_INITIALIZED', None)
        if isinstance(marked, set):
            marked.add(int(os.environ.get('TEST_PORT', '8000')))
        try:
            yield portal, {'Authorization': f'Bearer {token}'}
        finally:
            portal.SESSIONS.pop(token, None)
            portal.USERS.pop(token, None)

    def _post(self, payload, headers=None):
        import requests
        response = requests.post(
            self.BASE_URL + '/api/billing/validate-card',
            json=payload,
            headers=headers or {},
        )
        try:
            body = response.json()
        except ValueError:
            body = {'error': response.text}
        return response.status_code, body

    def test_signed_validate_card_returns_masked_result(self, session):
        portal, headers = session
        status, body = self._post(
            {'card_number': self.VALID_VISA, 'card_type': 'visa'}, headers=headers)
        assert status == 200, body
        assert body.get('valid') is True, body
        assert body.get('card_type') == 'visa', body
        masked = str(body.get('card_number_masked') or '')
        assert self.VALID_VISA not in json.dumps(body)
        assert masked.endswith(self.VALID_VISA[-4:])
        assert 'SecurityValidator' not in json.dumps(body)

        status, body = self._post({'card_number': '1234567890123456'}, headers=headers)
        assert status == 200, body
        assert body.get('valid') is False, body
        assert body.get('errors'), body
        assert '1234567890123456' not in json.dumps(body)

    def test_unsigned_validate_card_is_refused_outside_test_mode(self, session, monkeypatch):
        portal, headers = session
        monkeypatch.setattr(portal, 'PHINS_TEST_MODE', False)
        status, body = self._post({'card_number': self.VALID_VISA})
        assert status == 401, body
        assert self.VALID_VISA not in json.dumps(body)

        status, body = self._post({'card_number': self.VALID_VISA}, headers=headers)
        assert status == 200, body
        assert body.get('valid') is True, body
        assert self.VALID_VISA not in json.dumps(body)


def main():
    """Run tests"""
    pytest.main([__file__, '-v', '--tb=short'])


if __name__ == '__main__':
    main()
