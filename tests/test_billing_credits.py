"""
PHINS Billing Credits Service Tests
===================================
Comprehensive tests for billing credit management, notifications, and ledger reporting.
"""

import pytest
from decimal import Decimal
from datetime import datetime, timedelta, timezone


class TestBillingCreditService:
    """Tests for the BillingCreditService"""
    
    @pytest.fixture
    def billing_data(self):
        """Sample billing data"""
        return {
            'BILL-001': {
                'bill_id': 'BILL-001',
                'customer_id': 'CUST-001',
                'policy_id': 'POL-001',
                'amount': 150.00,
                'amount_due': 150.00,
                'amount_paid': 0.0,
                'status': 'outstanding',
                'due_date': (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(),
                'created_date': datetime.now(timezone.utc).isoformat()
            },
            'BILL-002': {
                'bill_id': 'BILL-002',
                'customer_id': 'CUST-001',
                'policy_id': 'POL-001',
                'amount': 150.00,
                'amount_due': 150.00,
                'amount_paid': 200.00,  # Overpayment!
                'status': 'paid',
                'due_date': (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(),
                'created_date': (datetime.now(timezone.utc) - timedelta(days=60)).isoformat()
            },
            'BILL-003': {
                'bill_id': 'BILL-003',
                'customer_id': 'CUST-002',
                'policy_id': 'POL-002',
                'amount': 200.00,
                'amount_due': 200.00,
                'amount_paid': 0.0,
                'status': 'overdue',
                'due_date': (datetime.now(timezone.utc) - timedelta(days=10)).isoformat(),
                'created_date': (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
            }
        }
    
    @pytest.fixture
    def policies_data(self):
        """Sample policies data"""
        return {
            'POL-001': {
                'policy_id': 'POL-001',
                'customer_id': 'CUST-001',
                'type': 'Life Insurance',
                'coverage_amount': 500000,
                'monthly_premium': 150.00,
                'status': 'ACTIVE'
            },
            'POL-002': {
                'policy_id': 'POL-002',
                'customer_id': 'CUST-002',
                'type': 'Health Insurance',
                'coverage_amount': 100000,
                'monthly_premium': 200.00,
                'status': 'ACTIVE'
            }
        }
    
    @pytest.fixture
    def customers_data(self):
        """Sample customers data"""
        return {
            'CUST-001': {
                'customer_id': 'CUST-001',
                'name': 'John Doe',
                'email': 'john.doe@example.com',
                'phone': '+1234567890'
            },
            'CUST-002': {
                'customer_id': 'CUST-002',
                'name': 'Jane Smith',
                'email': 'jane.smith@example.com',
                'phone': '+0987654321'
            }
        }
    
    @pytest.fixture
    def health_wallets(self):
        """Sample health wallets"""
        return {
            'CUST-001': {
                'customer_id': 'CUST-001',
                'balance': 1000.00,
                'monthly_deposit': 100.00,
                'transactions': []
            }
        }
    
    @pytest.fixture
    def credit_service(self, billing_data, policies_data, customers_data, health_wallets):
        """Create billing credit service instance"""
        from services.billing_credit_service import BillingCreditService, reset_billing_credit_service
        
        # Reset singleton for clean test
        reset_billing_credit_service()
        
        return BillingCreditService(
            billing_data=billing_data,
            policies_data=policies_data,
            customers_data=customers_data,
            health_wallets=health_wallets
        )
    
    # ========== CREDIT CREATION TESTS ==========
    
    def test_create_credit(self, credit_service):
        """Test creating a billing credit"""
        from services.billing_credit_service import CreditType
        
        credit = credit_service.create_credit(
            customer_id='CUST-001',
            amount=50.00,
            credit_type=CreditType.OVERPAYMENT,
            reason='Overpayment on bill BILL-002',
            source_bill_id='BILL-002'
        )
        
        assert credit is not None
        assert credit.credit_id.startswith('CREDIT-')
        assert credit.customer_id == 'CUST-001'
        assert float(credit.amount) == 50.00
        assert float(credit.remaining_amount) == 50.00
        assert credit.credit_type == CreditType.OVERPAYMENT
        assert credit.source_bill_id == 'BILL-002'
    
    def test_get_customer_credit_balance(self, credit_service):
        """Test getting customer credit balance"""
        from services.billing_credit_service import CreditType
        
        # Create some credits
        credit_service.create_credit('CUST-001', 50.00, CreditType.OVERPAYMENT, 'Test 1')
        credit_service.create_credit('CUST-001', 25.00, CreditType.REFUND, 'Test 2')
        
        balance = credit_service.get_customer_credit_balance('CUST-001')
        
        assert balance['customer_id'] == 'CUST-001'
        assert balance['total_credit_balance'] == 75.00
        assert balance['active_credits_count'] == 2
        assert balance['can_withdraw'] == True
        assert balance['can_transfer_to_wallet'] == True
    
    # ========== CREDIT WITHDRAWAL TESTS ==========
    
    def test_withdraw_credit(self, credit_service):
        """Test withdrawing credit"""
        from services.billing_credit_service import CreditType
        
        # Create credit
        credit_service.create_credit('CUST-001', 100.00, CreditType.OVERPAYMENT, 'Test')
        
        # Withdraw
        result = credit_service.withdraw_credit(
            customer_id='CUST-001',
            amount=50.00,
            withdrawal_method='bank_transfer'
        )
        
        assert result['success'] == True
        assert result['amount'] == 50.00
        assert result['withdrawal_id'].startswith('WDRW-')
        assert result['new_balance'] == 50.00
    
    def test_withdraw_insufficient_balance(self, credit_service):
        """Test withdrawal with insufficient balance"""
        from services.billing_credit_service import CreditType
        
        credit_service.create_credit('CUST-001', 50.00, CreditType.OVERPAYMENT, 'Test')
        
        result = credit_service.withdraw_credit(
            customer_id='CUST-001',
            amount=100.00
        )
        
        assert result['success'] == False
        assert 'Insufficient' in result['error']
    
    # ========== WALLET TRANSFER TESTS ==========
    
    def test_transfer_to_wallet(self, credit_service, health_wallets):
        """Test transferring credit to health wallet"""
        from services.billing_credit_service import CreditType
        
        initial_wallet_balance = health_wallets['CUST-001']['balance']
        
        credit_service.create_credit('CUST-001', 100.00, CreditType.OVERPAYMENT, 'Test')
        
        result = credit_service.transfer_to_wallet(
            customer_id='CUST-001',
            amount=75.00,
            wallet_type='health_wallet'
        )
        
        assert result['success'] == True
        assert result['amount'] == 75.00
        assert result['transfer_id'].startswith('TRFR-')
        assert result['new_credit_balance'] == 25.00
        assert result['new_wallet_balance'] == initial_wallet_balance + 75.00
    
    def test_transfer_creates_wallet_if_not_exists(self, credit_service, health_wallets):
        """Test transfer creates wallet for new customer"""
        from services.billing_credit_service import CreditType
        
        # CUST-002 has no wallet
        assert 'CUST-002' not in health_wallets
        
        credit_service.create_credit('CUST-002', 50.00, CreditType.REFUND, 'Test')
        
        result = credit_service.transfer_to_wallet(
            customer_id='CUST-002',
            amount=50.00,
            wallet_type='health_wallet'
        )
        
        assert result['success'] == True
        assert 'CUST-002' in health_wallets
        assert health_wallets['CUST-002']['balance'] == 50.00
    
    # ========== APPLY TO BILL TESTS ==========
    
    def test_apply_to_bill(self, credit_service, billing_data):
        """Test applying credit to a bill"""
        from services.billing_credit_service import CreditType
        
        credit_service.create_credit('CUST-001', 100.00, CreditType.OVERPAYMENT, 'Test')
        
        result = credit_service.apply_to_bill(
            customer_id='CUST-001',
            bill_id='BILL-001',
            amount=100.00
        )
        
        assert result['success'] == True
        assert result['amount_applied'] == 100.00
        assert result['bill_status'] == 'partial'
        assert result['bill_remaining'] == 50.00  # 150 - 100
    
    def test_apply_full_credit_pays_bill(self, credit_service, billing_data):
        """Test applying enough credit pays bill in full"""
        from services.billing_credit_service import CreditType
        
        credit_service.create_credit('CUST-001', 200.00, CreditType.OVERPAYMENT, 'Test')
        
        result = credit_service.apply_to_bill(
            customer_id='CUST-001',
            bill_id='BILL-001'  # amount_due = 150
        )
        
        assert result['success'] == True
        assert result['amount_applied'] == 150.00  # Capped at bill amount
        assert result['bill_status'] == 'paid'
        assert result['bill_remaining'] == 0.00
        assert result['new_credit_balance'] == 50.00  # 200 - 150
    
    # ========== BILLING VALIDATION TESTS ==========
    
    @staticmethod
    def _book(service, billing_data, health_wallets):
        import copy

        return copy.deepcopy((
            {key: credit.to_dict() for key, credit in service._credits.items()},
            service._credit_transactions, dict(billing_data), dict(health_wallets)))

    def test_an_amount_that_is_not_a_positive_number_spends_nothing(self, credit_service, billing_data,
                                                                     health_wallets):
        """A negative withdrawal used to answer success and enter a transaction for it."""
        from services.billing_credit_service import CreditType

        credit_service.create_credit('CUST-001', 100.00, CreditType.OVERPAYMENT, 'Credit')
        stores = []
        credit_service.store_book = lambda: stores.append(1) or True
        before = self._book(credit_service, billing_data, health_wallets)

        for amount in (-5, -0.01, 0, 0.004, float('nan'), float('inf'), float('-inf'), 'ten', '', None, True,
                       [5], 1e400, '1e999999'):
            for result in (
                credit_service.withdraw_credit('CUST-001', amount),
                credit_service.transfer_to_wallet('CUST-001', amount),
            ):
                assert result == {'success': False, 'error': 'Amount must be a positive number'}, amount
            if amount is not None:
                result = credit_service.apply_to_bill('CUST-001', 'BILL-001', amount)
                assert result == {'success': False, 'error': 'Amount must be a positive number'}, amount
        assert self._book(credit_service, billing_data, health_wallets) == before and stores == []

        # With no amount named, the bill takes what it is owed.
        assert credit_service.apply_to_bill('CUST-001', 'BILL-001', None)['amount_applied'] == 100.00

    def test_a_credit_is_not_taken_when_no_wallet_is_credited(self, credit_service, billing_data, health_wallets):
        """A wallet type with no wallet behind it used to take the credit and credit nothing."""
        from services.billing_credit_service import CreditType

        for customer in ('CUST-001', 'CUST-002', 'CUST-003', 'CUST-004'):
            credit_service.create_credit(customer, 100.00, CreditType.OVERPAYMENT, 'Credit')
        health_wallets['CUST-002'] = 'not a wallet'
        health_wallets['CUST-003'] = {'customer_id': 'CUST-003', 'balance': float('nan'), 'transactions': []}
        health_wallets['CUST-004'] = {'customer_id': 'CUST-004', 'balance': 'forty', 'transactions': []}
        stores = []
        credit_service.store_book = lambda: stores.append(1) or True
        before = self._book(credit_service, billing_data, health_wallets)

        for wallet_type in ('investment_wallet', 'savings', '', None):
            assert credit_service.transfer_to_wallet('CUST-001', 30.00, wallet_type) == {
                'success': False, 'error': 'Credit can be transferred to the health wallet only'}
        assert credit_service.transfer_to_wallet('CUST-002', 30.00) == {
            'success': False, 'error': 'The health wallet cannot be read'}
        for customer in ('CUST-003', 'CUST-004'):
            assert credit_service.transfer_to_wallet(customer, 30.00) == {
                'success': False, 'error': 'The health wallet could not be credited'}
        # More than the credit held opens no wallet.
        assert credit_service.transfer_to_wallet('CUST-005', 30.00)['error'] == 'Insufficient credit balance'

        after = self._book(credit_service, billing_data, health_wallets)
        assert repr(after) == repr(before) and stores == []
        assert [credit_service.get_customer_credit_balance(customer)['total_credit_balance']
                for customer in ('CUST-001', 'CUST-002', 'CUST-003', 'CUST-004')] == [100.0] * 4

        # The health wallet takes it: the wallet and the credit move by the same amount.
        moved = credit_service.transfer_to_wallet('CUST-001', 30.00)
        assert (moved['success'], moved['new_wallet_balance'], moved['new_credit_balance']) == (True, 1030.0, 70.0)
        assert health_wallets['CUST-001']['transactions'][-1]['previous_balance'] == 1000.0
        assert health_wallets['CUST-001']['transactions'][-1]['balance_after'] == 1030.0
        assert stores == [1]

    def test_credit_is_applied_to_the_bill_as_it_is_stored_under_the_bill_lock(self, credit_service, billing_data):
        """The bill was read with no lock, so a payment stored meanwhile was written over."""
        import threading
        from services.billing_credit_service import CreditType
        from services.savings_pipeline_service import named_row_lock

        credit_service.create_credit('CUST-001', 200.00, CreditType.OVERPAYMENT, 'Credit')
        results = []

        def apply(bill_id):
            results.append(credit_service.apply_to_bill('CUST-001', bill_id))

        # A payment holds the bill; the credit waits for it.
        with named_row_lock('bill:BILL-001'):
            waiting = threading.Thread(target=apply, args=('BILL-001',))
            waiting.start()
            waiting.join(0.5)
            assert waiting.is_alive() and results == []
            billing_data['BILL-001'].update(amount_paid=100.00, status='partial')
        waiting.join(20)
        assert (results[0]['success'], results[0]['amount_applied'], results[0]['bill_status']) == (True, 50.0, 'paid')
        assert billing_data['BILL-001']['amount_paid'] == 150.00
        assert credit_service.get_customer_credit_balance('CUST-001')['total_credit_balance'] == 150.0

        # A bill deleted while the credit waited is not put back, and no credit is spent on it.
        billing_data['BILL-004'] = dict(billing_data['BILL-003'], bill_id='BILL-004', customer_id='CUST-001')
        with named_row_lock('bill:BILL-004'):
            waiting = threading.Thread(target=apply, args=('BILL-004',))
            waiting.start()
            waiting.join(0.5)
            assert waiting.is_alive()
            del billing_data['BILL-004']
        waiting.join(20)
        assert results[1] == {'success': False, 'error': 'Bill not found'}
        assert 'BILL-004' not in billing_data
        assert credit_service.get_customer_credit_balance('CUST-001')['total_credit_balance'] == 150.0

    def test_validate_detects_overpayment(self, credit_service):
        """Test billing validation detects overpayment"""
        result = credit_service.validate_customer_billing(
            customer_id='CUST-001',
            auto_create_credits=True
        )
        
        # BILL-002 has overpayment of 50 (paid 200 for 150 due)
        assert float(result.overbilled_amount) == 50.00
        assert len(result.credits_detected) >= 1
        assert result.warnings  # Should have warning about overpayment
    
    def test_validate_no_auto_create(self, credit_service):
        """Test validation without auto-creating credits"""
        result = credit_service.validate_customer_billing(
            customer_id='CUST-001',
            auto_create_credits=False
        )
        
        # Check balance - no credits should be created
        balance = credit_service.get_customer_credit_balance('CUST-001')
        assert balance['active_credits_count'] == 0

    def test_credit_issue_keeps_a_later_bill_update_and_uses_its_amount(self):
        """A snapshot write must not put back the bill as it was before a payment."""
        from services.billing_credit_service import BillingCreditService, CreditType

        class SnapshotBilling(dict):
            def get(self, key, default=None):
                row = dict.get(self, key, default)
                return dict(row) if isinstance(row, dict) else row

            def __getitem__(self, key):
                return dict(dict.__getitem__(self, key))

            def items(self):
                return [(key, dict(row)) for key, row in dict.items(self)]

        billing = SnapshotBilling({
            'BILL-RACE': {
                'bill_id': 'BILL-RACE',
                'customer_id': 'CUST-001',
                'amount': 10.00,
                'amount_due': 10.00,
                'amount_paid': 25.00,
                'status': 'paid',
            }
        })
        service = BillingCreditService(billing_data=billing)
        service._notify_credit_available = lambda *args, **kwargs: None
        stale = billing.get('BILL-RACE')
        billing['BILL-RACE'] = dict(stale, amount_paid=40.00, correction='kept')

        issued = service._issue_bill_credit(
            'CUST-001', 'BILL-RACE', stale, CreditType.OVERPAYMENT, Decimal('15.00'),
            reason='Overpayment detected on bill BILL-RACE',
        )

        stored = dict.__getitem__(billing, 'BILL-RACE')
        assert float(issued) == 30.00
        assert stored['amount_paid'] == 40.00
        assert stored['correction'] == 'kept'
        assert stored['credit_issued'] == {'overpayment': 30.00}

    def test_credit_issue_does_not_restore_a_deleted_bill(self):
        from services.billing_credit_service import BillingCreditService, CreditType

        billing = {
            'BILL-GONE': {
                'bill_id': 'BILL-GONE',
                'customer_id': 'CUST-001',
                'amount': 10.00,
                'amount_due': 10.00,
                'amount_paid': 25.00,
                'status': 'paid',
            }
        }
        service = BillingCreditService(billing_data=billing)
        snapshot = dict(billing['BILL-GONE'])
        del billing['BILL-GONE']

        issued = service._issue_bill_credit(
            'CUST-001', 'BILL-GONE', snapshot, CreditType.OVERPAYMENT, Decimal('15.00'),
            reason='Overpayment detected on bill BILL-GONE',
        )

        assert issued == 0
        assert 'BILL-GONE' not in billing
        assert service._credits == {}

    def test_covered_credit_is_stamped_on_the_bill(self, credit_service, billing_data):
        from services.billing_credit_service import CreditType

        credit_service._notify_credit_available = lambda *args, **kwargs: None
        credit_service.create_credit(
            'CUST-001', 50.00, CreditType.OVERPAYMENT, 'Issued before the bill carried a stamp',
            source_bill_id='BILL-002',
        )
        billing_data['BILL-002'].pop('credit_issued', None)

        result = credit_service.validate_customer_billing('CUST-001', auto_create_credits=True)

        assert result.credits_detected[0]['issued'] == 0.0
        assert billing_data['BILL-002']['credit_issued'] == {'overpayment': 50.00}
        credit_service._credits.clear()
        credit_service._customer_credits.clear()
        again = credit_service.validate_customer_billing('CUST-001', auto_create_credits=True)
        assert again.credits_detected[0]['issued'] == 0.0
        assert credit_service._credits == {}

    def test_failed_validation_notice_does_not_treat_every_zero_as_already_issued(self):
        from pathlib import Path

        source = Path(__file__).resolve().parents[1] / 'web_portal' / 'static' / 'billing.js'
        text = source.read_text()
        assert "no credit was issued" in text
        assert "The credit for these was already issued." in text
        assert "c.issued ?? c.amount" not in text
    
    # ========== NOTIFICATION TESTS ==========
    
    def test_check_outstanding_bills_notification(self, credit_service):
        """Test outstanding bills notification check"""
        results = credit_service.check_and_notify_outstanding_bills('CUST-001')
        
        # CUST-001 has BILL-001 which is outstanding
        assert len(results) >= 1
        # Should have at least one notification result
        assert any(r.notification_type.value in ['outstanding_bill', 'bill_overdue'] for r in results)
    
    def test_check_overdue_bills_notification(self, credit_service):
        """Test overdue bills notification check"""
        results = credit_service.check_and_notify_outstanding_bills('CUST-002')
        
        # CUST-002 has BILL-003 which is overdue
        assert len(results) >= 1
        # Should have overdue notification
        overdue_results = [r for r in results if r.notification_type.value == 'bill_overdue']
        assert len(overdue_results) >= 1
    
    # ========== LEDGER REPORT TESTS ==========
    
    def test_get_billing_ledger_report(self, credit_service):
        """Test billing ledger report generation"""
        from services.billing_credit_service import CreditType
        
        # Create some credits
        credit_service.create_credit('CUST-001', 100.00, CreditType.OVERPAYMENT, 'Test')
        
        report = credit_service.get_billing_ledger_report(
            customer_id='CUST-001',
            include_credits=True,
            include_transactions=True,
            refresh=True
        )
        
        assert 'generated_at' in report
        assert report['customer_id'] == 'CUST-001'
        assert 'summary' in report
        assert 'bills' in report
        assert 'credits' in report
        assert 'integrity' in report
        
        # Check summary calculations
        summary = report['summary']
        assert summary['total_billed'] > 0
        # 100.00 manual credit + 50.00 auto-detected overpayment on BILL-002 (refresh=True)
        assert summary['total_credits'] == 150.00
    
    def test_ledger_report_includes_credits(self, credit_service):
        """Test ledger report includes credit details"""
        from services.billing_credit_service import CreditType
        
        credit_service.create_credit('CUST-001', 75.00, CreditType.REFUND, 'Test refund')
        
        report = credit_service.get_billing_ledger_report(
            customer_id='CUST-001',
            include_credits=True
        )
        
        assert len(report['credits']) >= 1
        assert any(c.get('remaining_amount', 0) == 75.0 for c in report['credits'])
    
    # ========== STORED BOOK TESTS ==========

    @staticmethod
    def _as_stored(sections):
        """The sections as the database copy holds them: JSON with its keys sorted."""
        import json

        return json.loads(json.dumps(sections, sort_keys=True))

    def _spent_book(self, credit_service):
        """Three credits for one customer and one for another, with a withdrawal, a transfer and a bill paid."""
        from services.billing_credit_service import CreditType

        credit_service._notify_credit_available = lambda *args, **kwargs: None
        made = [
            credit_service.create_credit('CUST-001', 40.10, CreditType.OVERPAYMENT, 'First',
                                         source_bill_id='BILL-002', source_policy_id='POL-001'),
            credit_service.create_credit('CUST-001', 25.00, CreditType.LOYALTY, 'Second', description='REW-1'),
            credit_service.create_credit('CUST-002', 9.99, CreditType.BILLING_ERROR, 'Theirs'),
            credit_service.create_credit('CUST-001', 60.00, CreditType.REFUND, 'Third'),
        ]
        assert credit_service.withdraw_credit('CUST-001', 10.05)['success']
        assert credit_service.transfer_to_wallet('CUST-001', 30.05)['success']
        assert credit_service.apply_to_bill('CUST-001', 'BILL-001', 20.00)['success']
        return made

    def test_the_credit_book_comes_back_as_it_was_stored(self, credit_service, billing_data, policies_data,
                                                         customers_data):
        """Credits, what is left on each, and every transaction survive a restart."""
        from services.billing_credit_service import (
            BillingCreditService, CREDIT_RECORD_FORMAT, CREDIT_SECTION,
            CREDIT_TRANSACTION_RECORD_FORMAT, CREDIT_TRANSACTION_SECTION, CreditStatus,
        )

        made = self._spent_book(credit_service)
        sections = credit_service.export_book_records()
        assert set(sections) == {CREDIT_SECTION, CREDIT_TRANSACTION_SECTION}
        assert set(sections[CREDIT_SECTION]) == {credit.credit_id for credit in made}
        assert {entry['format'] for entry in sections[CREDIT_SECTION].values()} == {CREDIT_RECORD_FORMAT}
        assert {entry['format'] for entry in sections[CREDIT_TRANSACTION_SECTION].values()} == {
            CREDIT_TRANSACTION_RECORD_FORMAT}
        # What is stored is the amount to the cent, as text.
        first = sections[CREDIT_SECTION][made[0].credit_id]['record']
        assert (first['amount'], first['remaining_amount'], first['status']) == ('40.10', '0.00', 'transferred')
        assert (first['source_bill_id'], first['source_policy_id']) == ('BILL-002', 'POL-001')
        # An unchanged book is exported with the same seals.
        assert credit_service.export_book_records() == sections

        restarted = BillingCreditService(
            billing_data=billing_data, policies_data=policies_data, customers_data=customers_data,
            health_wallets={},
        )
        report = restarted.restore_book_records(self._as_stored(sections))
        assert report == {
            'credits': {'restored': 4, 'kept_live': 0, 'withheld': {}},
            'transactions': {'restored': 7, 'kept_live': 0, 'withheld': {}},
        }
        assert restarted.withheld_credits == {} and restarted.withheld_transactions == {}

        # The same credits in the order they were issued, value for value.
        assert list(restarted._credits) == list(credit_service._credits)
        assert restarted._customer_credits == credit_service._customer_credits
        for credit_id, credit in credit_service._credits.items():
            assert restarted._credits[credit_id] == credit
            assert restarted._credits[credit_id] is not credit
        assert restarted._credit_transactions == credit_service._credit_transactions
        assert [credit.status for credit in restarted._credits.values()] == [
            CreditStatus.TRANSFERRED, CreditStatus.ACTIVE, CreditStatus.ACTIVE, CreditStatus.ACTIVE]
        for customer_id in ('CUST-001', 'CUST-002'):
            assert (restarted.get_customer_credit_balance(customer_id)
                    == credit_service.get_customer_credit_balance(customer_id))
        assert restarted.get_customer_credit_balance('CUST-001')['total_credit_balance'] == 65.00
        # Stored again, it is the same document.
        assert restarted.export_book_records() == sections

        # The oldest credit with anything left is spent first, as before the restart.
        assert restarted.withdraw_credit('CUST-001', 6.00)['success']
        assert [str(credit.remaining_amount) for credit in restarted._credits.values()] == [
            '0.00', '0.00', '9.99', '59.00']
        # A second restore of the same sections changes nothing that is on the book.
        again = restarted.restore_book_records(self._as_stored(sections))
        assert again['credits'] == {'restored': 0, 'kept_live': 4, 'withheld': {}}
        assert again['transactions'] == {'restored': 0, 'kept_live': 7, 'withheld': {}}
        assert str(restarted._credits[made[3].credit_id].remaining_amount) == '59.00'

    def test_a_stored_credit_that_fails_its_check_is_not_spendable_and_is_kept_as_read(self, credit_service,
                                                                                      billing_data):
        import copy
        from services.billing_credit_service import (
            BillingCreditService, CREDIT_RECORD_FORMAT, CREDIT_SECTION, CREDIT_TRANSACTION_SECTION,
        )
        from services.investment_portfolio_service import seal_book_record

        made = self._spent_book(credit_service)
        sections = self._as_stored(credit_service.export_book_records())
        credits, transactions = sections[CREDIT_SECTION], sections[CREDIT_TRANSACTION_SECTION]
        edited, moved, negative, reformatted = (credit.credit_id for credit in made)
        # Edited while the server was down: more is left than the seal says.
        credits[edited]['record']['remaining_amount'] = '4000.00'
        # Filed under another credit's id.
        credits['CREDIT-SOMEWHERE-ELSE'] = credits.pop(moved)
        # Sealed again by whoever edited it, but not an amount a credit can have.
        record = dict(credits[negative]['record'], remaining_amount='-5.00')
        credits[negative] = seal_book_record(CREDIT_RECORD_FORMAT, record)
        credits[reformatted] = seal_book_record('phins-billing-credit/9', credits[reformatted]['record'])
        edited_tx = sorted(transactions)[0]
        transactions[edited_tx]['record']['amount'] = 1.0
        as_read = copy.deepcopy(sections)

        restarted = BillingCreditService(billing_data=billing_data)
        report = restarted.restore_book_records(sections)
        assert report['credits'] == {'restored': 0, 'kept_live': 0, 'withheld': {
            edited: 'checksum_mismatch', 'CREDIT-SOMEWHERE-ELSE': 'stored_under_another_id',
            negative: 'does_not_restore_to_the_stored_record:ValueError', reformatted: 'unknown_format'}}
        assert report['transactions']['withheld'] == {edited_tx: 'checksum_mismatch'}
        assert report['transactions']['restored'] == 6

        # Nothing that failed is on the book, so none of it can be spent.
        assert restarted._credits == {} and restarted._customer_credits == {}
        for customer_id in ('CUST-001', 'CUST-002'):
            assert restarted.get_customer_credit_balance(customer_id)['total_credit_balance'] == 0
        assert restarted.withdraw_credit('CUST-001', 1.00)['success'] is False
        assert edited_tx not in {row['id'] for row in restarted._credit_transactions}
        # The next save writes every record back as it was read.
        assert restarted.export_book_records() == as_read
        assert restarted.withheld_credits[edited] == {
            'stored': as_read[CREDIT_SECTION][edited], 'reason': 'checksum_mismatch'}

        # While a credit record cannot be read, a bill is not credited: the record may be that bill's credit.
        found = restarted.validate_customer_billing('CUST-001', auto_create_credits=True)
        assert found.is_valid is False and found.credits_detected[0]['issued'] == 0.0
        assert 'the credit book holds a record that cannot be read; no credit was issued' in found.errors[-1]
        assert restarted._credits == {} and 'credit_issued' not in billing_data['BILL-002']

        # A section that is not a set of records is kept whole, and a snapshot with none changes nothing.
        odd = BillingCreditService()
        assert odd.restore_book_records({CREDIT_SECTION: ['not', 'records']})['credits'] == {
            'restored': 0, 'kept_live': 0, 'withheld': {'*': 'not_a_sealed_record'}}
        assert odd.export_book_records() == {CREDIT_SECTION: {'*': ['not', 'records']},
                                             CREDIT_TRANSACTION_SECTION: {}}
        for nothing in (None, {}, [], 'text'):
            assert BillingCreditService().restore_book_records(nothing) == {
                'credits': {'restored': 0, 'kept_live': 0, 'withheld': {}},
                'transactions': {'restored': 0, 'kept_live': 0, 'withheld': {}}}

    def test_a_credit_on_the_book_is_kept_over_the_stored_one(self, credit_service):
        from services.billing_credit_service import CREDIT_SECTION, CreditType

        credit_service._notify_credit_available = lambda *args, **kwargs: None
        credit = credit_service.create_credit('CUST-001', 50.00, CreditType.OVERPAYMENT, 'Kept')
        stored = self._as_stored(credit_service.export_book_records())
        assert credit_service.withdraw_credit('CUST-001', 20.00)['success']

        report = credit_service.restore_book_records(stored)

        assert report['credits'] == {'restored': 0, 'kept_live': 1, 'withheld': {}}
        assert str(credit_service._credits[credit.credit_id].remaining_amount) == '30.00'
        assert [row['action'] for row in credit_service._credit_transactions] == ['create', 'withdraw']
        assert credit_service.export_book_records()[CREDIT_SECTION][credit.credit_id]['record'][
            'remaining_amount'] == '30.00'

    def test_a_resealed_credit_that_does_not_restore_to_the_same_values_is_withheld(self, credit_service,
                                                                                    billing_data):
        """A seal made after an edit is not enough: the record has to restore to the values it holds."""
        import copy
        from services.billing_credit_service import (
            BillingCreditService, CREDIT_RECORD_FORMAT, CREDIT_SECTION, CreditType,
            restore_billing_credit,
        )
        from services.investment_portfolio_service import seal_book_record

        credit_service._notify_credit_available = lambda *args, **kwargs: None
        credit = credit_service.create_credit('CUST-001', 20.00, CreditType.REFUND, 'Refund')
        stored = self._as_stored(credit_service.export_book_records())[CREDIT_SECTION][credit.credit_id]
        record = stored['record']

        def resealed(**changes):
            return seal_book_record(CREDIT_RECORD_FORMAT, dict(record, **changes))

        # More left than was issued, an amount that is not stored text, and a field the credit does not hold.
        over = resealed(remaining_amount='40.00')
        numbered = resealed(amount=20.0)
        extra = resealed(note='added after the seal')
        with pytest.raises(ValueError, match='more is left'):
            restore_billing_credit(over['record'])
        with pytest.raises(ValueError, match='not a stored amount'):
            restore_billing_credit(numbered['record'])
        with pytest.raises(ValueError, match='does not restore'):
            restore_billing_credit(extra['record'])

        for entry in (over, numbered, extra):
            restarted = BillingCreditService(billing_data=billing_data)
            report = restarted.restore_book_records({CREDIT_SECTION: {credit.credit_id: entry}})
            assert report['credits'] == {
                'restored': 0, 'kept_live': 0,
                'withheld': {credit.credit_id: 'does_not_restore_to_the_stored_record:ValueError'}}
            assert credit.credit_id not in restarted._credits
            assert restarted.get_customer_credit_balance('CUST-001')['total_credit_balance'] == 0
            assert restarted.withdraw_credit('CUST-001', 1.00)['success'] is False
            assert restarted.export_book_records()[CREDIT_SECTION][credit.credit_id] == copy.deepcopy(entry)

    def test_a_transaction_with_no_id_of_its_own_fails_the_export(self, credit_service):
        from services.billing_credit_service import CreditType

        credit_service._notify_credit_available = lambda *args, **kwargs: None
        credit_service.create_credit('CUST-001', 50.00, CreditType.OVERPAYMENT, 'Kept')
        credit_service._credit_transactions.append(dict(credit_service._credit_transactions[0]))
        with pytest.raises(ValueError, match='no id of its own'):
            credit_service.export_book_records()
        credit_service._credit_transactions[-1] = {'action': 'withdraw', 'customer_id': 'CUST-001'}
        with pytest.raises(ValueError, match='no id of its own'):
            credit_service.export_book_records()

    def test_every_change_is_stored_with_no_lock_held(self, credit_service):
        """The save reads the book under its lock, so the book is stored after the lock is released."""
        import threading
        from services.billing_credit_service import CreditType
        from services.savings_pipeline_service import account_book_lock, named_row_lock

        credit_service._notify_credit_available = lambda *args, **kwargs: None
        seen = []

        def store():
            free = []

            def take():
                for lock in (credit_service._lock, named_row_lock('bill:BILL-001'),
                             named_row_lock('bill:BILL-002'),
                             account_book_lock(credit_service._health_wallets['CUST-001'])):
                    held = lock.acquire(timeout=5)
                    free.append(held)
                    if held:
                        lock.release()

            other = threading.Thread(target=take)
            other.start()
            other.join(20)
            seen.append((free, [row['action'] for row in credit_service._credit_transactions]))
            return True

        credit_service.store_book = store
        credit_service.create_credit('CUST-001', 80.00, CreditType.OVERPAYMENT, 'Stored')
        assert credit_service.withdraw_credit('CUST-001', 10.00)['success']
        assert credit_service.transfer_to_wallet('CUST-001', 10.00)['success']
        assert credit_service.apply_to_bill('CUST-001', 'BILL-001', 10.00)['success']
        credit_service.validate_customer_billing('CUST-001', auto_create_credits=True)
        # A spend that is refused changes nothing, so nothing is stored.
        assert credit_service.withdraw_credit('CUST-001', 10_000.00)['success'] is False

        # The credit lock is free for every store. A transfer keeps the wallet
        # row, and an apply keeps the bill, until that store has finished.
        assert [free for free, _actions in seen] == [
            [True, True, True, True],
            [True, True, True, True],
            [True, True, True, False],
            [True, False, True, True],
            [True, True, True, True],
        ]
        assert [actions[-1] for _free, actions in seen] == [
            'create', 'withdraw', 'transfer_to_wallet', 'apply_to_bill', 'create']

    def test_the_credit_lock_is_not_held_while_waiting_for_a_bill_or_a_wallet(self, credit_service,
                                                                              health_wallets):
        """A bill or a wallet row is locked before the credit book, never after it.

        A payment holds its bill (or a wallet row) while it saves, and the
        save reads the credit book under the credit lock. A spend that held
        the credit lock while it waited for that bill or wallet would stop
        both.
        """
        import threading
        from services.billing_credit_service import CreditType
        from services.savings_pipeline_service import account_book_lock, named_row_lock

        credit_service._notify_credit_available = lambda *args, **kwargs: None
        credit_service.create_credit('CUST-001', 80.00, CreditType.OVERPAYMENT, 'Credit')
        waits = (
            (named_row_lock('bill:BILL-001'), lambda: credit_service.apply_to_bill('CUST-001', 'BILL-001', 10.00)),
            (named_row_lock('bill:BILL-002'),
             lambda: credit_service.validate_customer_billing('CUST-001', auto_create_credits=True)),
            (account_book_lock(health_wallets['CUST-001']),
             lambda: credit_service.transfer_to_wallet('CUST-001', 10.00)),
        )
        for held, spend in waits:
            done = []
            with held:
                waiting = threading.Thread(target=lambda: done.append(spend()))
                waiting.start()
                waiting.join(0.5)
                assert waiting.is_alive() and done == []
                # The save's read of the book goes through.
                assert credit_service._lock.acquire(timeout=5)
                credit_service._lock.release()
            waiting.join(20)
            assert len(done) == 1

    def test_a_bill_is_marked_under_its_lock(self, policies_data, customers_data):
        import threading
        from services.billing_credit_service import BillingCreditService
        from services.savings_pipeline_service import named_row_lock

        marks = []

        class Billing(dict):
            def __setitem__(self, key, row):
                if isinstance(row, dict) and row.get('credit_issued'):
                    free = []
                    lock = named_row_lock(f'bill:{key}')

                    def take():
                        free.append(lock.acquire(timeout=0.5))
                        if free[0]:
                            lock.release()

                    other = threading.Thread(target=take)
                    other.start()
                    other.join(20)
                    marks.append((key, free[0]))
                dict.__setitem__(self, key, row)

        billing = Billing({'BILL-LOCKED': {
            'bill_id': 'BILL-LOCKED', 'customer_id': 'CUST-001', 'policy_id': 'POL-001', 'amount': 150.00,
            'amount_due': 150.00, 'amount_paid': 175.00, 'status': 'paid'}})
        service = BillingCreditService(
            billing_data=billing, policies_data=policies_data, customers_data=customers_data, health_wallets={})
        service._notify_credit_available = lambda *args, **kwargs: None
        service.validate_customer_billing('CUST-001', auto_create_credits=True)

        assert billing['BILL-LOCKED']['credit_issued'] == {'overpayment': 25.0}
        assert marks == [('BILL-LOCKED', False)]

    def test_a_bill_is_marked_only_after_its_credit_is_stored(self, credit_service, billing_data):
        """Marked first, a bill whose credit was then lost said credited for good."""
        from services.billing_credit_service import CreditType

        events = []
        stored = {'ok': False}

        def store():
            events.append(('store', len(credit_service._credits),
                           billing_data['BILL-002'].get('credit_issued')))
            return stored['ok']

        credit_service.store_book = store
        credit_service.on_bill_credited = lambda: events.append(('marked',))
        credit_service._notify_credit_available = lambda customer_id, credit: events.append(
            ('told', float(credit.amount), billing_data['BILL-002'].get('credit_issued')))

        # The book is not stored: the credit is on it, the bill is not marked.
        found = credit_service.validate_customer_billing('CUST-001', auto_create_credits=True)
        assert found.credits_detected[0]['issued'] == 50.0
        assert 'credit_issued' not in billing_data['BILL-002']
        assert events == [('store', 1, None), ('told', 50.0, None)]
        # The next check counts the credit on the book and issues nothing. Still not stored, still not marked.
        found = credit_service.validate_customer_billing('CUST-001', auto_create_credits=True)
        assert found.credits_detected[0]['issued'] == 0.0 and len(credit_service._credits) == 1
        assert 'credit_issued' not in billing_data['BILL-002'] and events[2:] == [('store', 1, None)]

        # Once the book is stored the bill is marked, and the customer is not told a second time.
        stored['ok'] = True
        found = credit_service.validate_customer_billing('CUST-001', auto_create_credits=True)
        assert found.credits_detected[0]['issued'] == 0.0 and len(credit_service._credits) == 1
        assert billing_data['BILL-002']['credit_issued'] == {'overpayment': 50.0}
        assert events[3:] == [('store', 1, None), ('marked',)]
        # A marked bill is not stored or marked again.
        credit_service.validate_customer_billing('CUST-001', auto_create_credits=True)
        assert len(events) == 5

        # Stored at once: the credit is on the book when it is stored, the mark follows, then the customer is told.
        del events[:]
        billing_data['BILL-002']['amount_paid'] = 230.00
        found = credit_service.validate_customer_billing('CUST-001', auto_create_credits=True)
        assert found.credits_detected[0]['issued'] == 30.0
        assert events == [('store', 2, {'overpayment': 50.0}), ('marked',),
                          ('told', 30.0, {'overpayment': 80.0})]

        # A store that raises is a store that did not happen.
        def broken():
            raise OSError('disk full')

        credit_service.store_book = broken
        billing_data['BILL-002']['amount_paid'] = 240.00
        found = credit_service.validate_customer_billing('CUST-001', auto_create_credits=True)
        assert found.credits_detected[0]['issued'] == 10.0 and len(credit_service._credits) == 3
        assert billing_data['BILL-002']['credit_issued'] == {'overpayment': 80.0}
        assert credit_service.create_credit('CUST-001', 5.00, CreditType.LOYALTY, 'Still issued').credit_id

    def test_a_spend_that_is_not_stored_is_put_back(self, credit_service, billing_data, health_wallets):
        """A failed store used to leave the bill paid and the credit spent only in memory."""
        from services.billing_credit_service import CreditType, NOT_STORED

        credit_service._notify_credit_available = lambda *args, **kwargs: None
        credit_service.create_credit('CUST-001', 40.00, CreditType.OVERPAYMENT, 'Spend')
        credit_service.store_book = lambda: False
        before_credit = credit_service.get_customer_credit_balance('CUST-001')['total_credit_balance']
        before_bill = dict(billing_data['BILL-001'])
        before_wallet = dict(health_wallets['CUST-001'])
        before_wallet['transactions'] = list(health_wallets['CUST-001']['transactions'])
        before_tx = list(credit_service._credit_transactions)

        withdrawn = credit_service.withdraw_credit('CUST-001', 5.00)
        transferred = credit_service.transfer_to_wallet('CUST-001', 5.00)
        applied = credit_service.apply_to_bill('CUST-001', 'BILL-001', 5.00)

        assert withdrawn == {'success': False, 'error': NOT_STORED}
        assert transferred == {'success': False, 'error': NOT_STORED}
        assert applied == {'success': False, 'error': NOT_STORED}
        assert credit_service.get_customer_credit_balance('CUST-001')['total_credit_balance'] == before_credit
        assert billing_data['BILL-001'] == before_bill
        assert health_wallets['CUST-001']['balance'] == before_wallet['balance']
        assert health_wallets['CUST-001']['transactions'] == before_wallet['transactions']
        assert credit_service._credit_transactions == before_tx

        credit_service.store_book = lambda: True
        assert credit_service.apply_to_bill('CUST-001', 'BILL-001', 5.00)['success']
        assert billing_data['BILL-001']['amount_paid'] == 5.00
        assert credit_service.get_customer_credit_balance('CUST-001')['total_credit_balance'] == before_credit - 5.00

    def test_a_reset_drops_only_that_customers_credits(self, credit_service):
        """A reset used to leave the credits, and a restart loaded them again."""
        from services.billing_credit_service import CreditType

        credit_service._notify_credit_available = lambda *args, **kwargs: None
        mine = credit_service.create_credit('CUST-001', 20.00, CreditType.OVERPAYMENT, 'Mine')
        theirs = credit_service.create_credit('CUST-002', 7.00, CreditType.REFUND, 'Theirs')
        credit_service.withdraw_credit('CUST-001', 4.00)

        dropped = credit_service.drop_customer_credits('CUST-001')
        assert dropped['removed_credits'] == 1
        assert dropped['removed_transactions'] == 2
        assert credit_service.get_customer_credit_balance('CUST-001')['total_credit_balance'] == 0.0
        assert mine.credit_id not in credit_service._credits
        assert credit_service.get_customer_credit_balance('CUST-002')['total_credit_balance'] == 7.0
        assert theirs.credit_id in credit_service._credits
        assert all(row.get('customer_id') != 'CUST-001' for row in credit_service._credit_transactions)

        credit_service.put_back_customer_credits(dropped)
        assert credit_service.get_customer_credit_balance('CUST-001')['total_credit_balance'] == 16.0
        assert credit_service.get_customer_credit_balance('CUST-002')['total_credit_balance'] == 7.0

    def test_a_stamped_bill_whose_credit_is_gone_is_restored_once(self, credit_service, billing_data):
        """The stamp stayed after the book was lost, and the check issued nothing."""
        from services.billing_credit_service import CreditType

        credit_service._notify_credit_available = lambda *args, **kwargs: None
        billing_data['BILL-002']['credit_issued'] = {'overpayment': 50.0}
        preview = credit_service.stamped_credits_missing_from_book([])
        assert preview['restorable'] == 1
        assert preview['items'][0]['missing'] == 50.0

        restored = credit_service.restore_missing_stamped_credits([])
        assert len(restored['restored']) == 1
        assert credit_service.get_customer_credit_balance('CUST-001')['total_credit_balance'] == 50.0
        again = credit_service.restore_missing_stamped_credits([])
        assert again['restored'] == []
        assert credit_service.get_customer_credit_balance('CUST-001')['total_credit_balance'] == 50.0

        credit_service._credits.clear()
        credit_service._customer_credits.clear()
        credit_service._credit_transactions.clear()
        blocked = credit_service.stamped_credits_missing_from_book([
            {'customer_id': 'CUST-001', 'tx_type': 'credit_applied', 'amount': 10},
        ])
        assert blocked['restorable'] == 0 and blocked['blocked'] == 1
        assert credit_service.restore_missing_stamped_credits([
            {'customer_id': 'CUST-001', 'type': 'credit_applied', 'amount': 10},
        ])['restored'] == []
        assert credit_service.get_customer_credit_balance('CUST-001')['total_credit_balance'] == 0.0
        assert CreditType.OVERPAYMENT.value == 'overpayment'


class TestBillingCreditIntegration:
    """Integration tests for billing credits with other services"""
    
    def test_credit_workflow_end_to_end(self):
        """Test complete credit workflow from detection to use"""
        from services.billing_credit_service import (
            BillingCreditService,
            CreditType,
            reset_billing_credit_service
        )
        
        reset_billing_credit_service()
        
        # Setup data
        billing = {
            'BILL-001': {
                'bill_id': 'BILL-001',
                'customer_id': 'CUST-001',
                'policy_id': 'POL-001',
                'amount': 100.00,
                'amount_due': 100.00,
                'amount_paid': 150.00,  # Overpaid by 50
                'status': 'paid',
                'due_date': datetime.now(timezone.utc).isoformat()
            },
            'BILL-002': {
                'bill_id': 'BILL-002',
                'customer_id': 'CUST-001',
                'policy_id': 'POL-001',
                'amount': 100.00,
                'amount_due': 100.00,
                'amount_paid': 0.0,
                'status': 'outstanding',
                'due_date': (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
            }
        }
        
        wallets = {
            'CUST-001': {
                'customer_id': 'CUST-001',
                'balance': 500.00,
                'transactions': []
            }
        }
        
        service = BillingCreditService(
            billing_data=billing,
            health_wallets=wallets
        )
        
        # Step 1: Validate and detect overpayment
        validation = service.validate_customer_billing('CUST-001', auto_create_credits=True)
        assert float(validation.overbilled_amount) == 50.00
        
        # Step 2: Check credit balance
        balance = service.get_customer_credit_balance('CUST-001')
        assert balance['total_credit_balance'] == 50.00
        
        # Step 3: Apply credit to outstanding bill
        result = service.apply_to_bill('CUST-001', 'BILL-002', amount=50.00)
        assert result['success'] == True
        assert result['bill_remaining'] == 50.00  # 100 - 50
        
        # Step 4: Verify credit balance is now 0
        balance = service.get_customer_credit_balance('CUST-001')
        assert balance['total_credit_balance'] == 0.0
        
        # Step 5: Check ledger report
        report = service.get_billing_ledger_report('CUST-001')
        assert report['summary']['total_outstanding'] == 50.00  # Remaining on BILL-002


if __name__ == '__main__':
    pytest.main([__file__, '-v'])
