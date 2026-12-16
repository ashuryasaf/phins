"""
PHINS Unified Balance Service
==============================
Central service for managing customer balances across all systems:
- Health Wallet
- Investment Account (Savings Portfolio)
- Algo Trading Account
- Policy Premiums

All transactions are documented on:
- Transaction Ledger (master record)
- NFT Ledger (blockchain-ready immutable record)

This service provides:
- Unified balance view across all accounts
- Fund transfers between accounts
- Transaction recording on all ledgers
- Balance validation and reconciliation
"""

from datetime import datetime
from typing import Dict, List, Any, Optional, Tuple
import random
import hashlib


class UnifiedBalanceService:
    """
    Central balance management connecting all PHINS financial systems.
    """
    
    def __init__(self, 
                 health_wallets: Dict,
                 investment_accounts: Dict,
                 transaction_ledger: Dict,
                 nft_ledger: Dict,
                 record_transaction_func,
                 generate_nft_token_func,
                 portfolio_service=None,
                 algo_trading_service=None):
        """
        Initialize with references to all data stores and services.
        
        Args:
            health_wallets: HEALTH_WALLETS dictionary from server
            investment_accounts: INVESTMENT_ACCOUNTS dictionary from server
            transaction_ledger: TRANSACTION_LEDGER dictionary from server
            nft_ledger: NFT_LEDGER dictionary from server
            record_transaction_func: Function to record transactions
            generate_nft_token_func: Function to generate NFT tokens
            portfolio_service: Investment portfolio service instance
            algo_trading_service: Algo trading service instance
        """
        self.health_wallets = health_wallets
        self.investment_accounts = investment_accounts
        self.transaction_ledger = transaction_ledger
        self.nft_ledger = nft_ledger
        self.record_transaction = record_transaction_func
        self.generate_nft_token = generate_nft_token_func
        self.portfolio_service = portfolio_service
        self.algo_trading_service = algo_trading_service
        
        # Algo trading balances (dedicated trading capital)
        self.algo_trading_balances: Dict[str, Dict[str, Any]] = {}
    
    def get_unified_balance(self, customer_id: str) -> Dict[str, Any]:
        """
        Get complete balance view across all systems for a customer.
        
        Returns:
            Dictionary with balances from all systems:
            - health_wallet: Health wallet balance and details
            - investment_account: Investment/savings balance
            - algo_trading: Algo trading dedicated balance
            - portfolio: Investment portfolio value
            - total_assets: Sum of all liquid assets
        """
        result = {
            'customer_id': customer_id,
            'timestamp': datetime.now().isoformat(),
            'balances': {},
            'total_assets': 0.0
        }
        
        # 1. Health Wallet Balance
        wallet = self.health_wallets.get(customer_id, {})
        wallet_balance = float(wallet.get('balance', 0))
        result['balances']['health_wallet'] = {
            'balance': wallet_balance,
            'monthly_deposit': wallet.get('monthly_deposit', 0),
            'available': wallet_balance,
            'transactions_count': len(wallet.get('transactions', []))
        }
        result['total_assets'] += wallet_balance
        
        # 2. Investment Account (Savings) Balance
        inv_account = self.investment_accounts.get(customer_id, {})
        from services.savings_pipeline_service import investment_books
        books = investment_books(inv_account)
        investment_position = books['position']
        result['balances']['investment_account'] = {
            'total_balance': investment_position,
            'unallocated_cash': books['cash'] if books['unallocated_cash'] else None,
            'index_balance': inv_account.get('index_balance', 0),
            'bonds_balance': inv_account.get('bonds_balance', 0),
            'crypto_balance': inv_account.get('crypto_balance', 0),
            'deposits_count': len(inv_account.get('deposits', []))
        }
        result['total_assets'] += investment_position
        
        # 3. Algo Trading Balance
        algo_balance = self.algo_trading_balances.get(customer_id, {})
        algo_total = float(algo_balance.get('available', 0)) + float(algo_balance.get('in_positions', 0))
        result['balances']['algo_trading'] = {
            'available': algo_balance.get('available', 0),
            'in_positions': algo_balance.get('in_positions', 0),
            'total': algo_total,
            'active_bots': algo_balance.get('active_bots', 0),
            'total_pnl': algo_balance.get('total_pnl', 0)
        }
        result['total_assets'] += algo_total
        
        # 4. Portfolio Value (from portfolio service)
        if self.portfolio_service:
            try:
                accounts = self.portfolio_service.get_customer_accounts(customer_id)
                if accounts:
                    portfolio_value = 0
                    for acc in accounts:
                        summary = self.portfolio_service.get_portfolio_summary(acc.account_id)
                        portfolio_value += summary.get('total_value', 0)
                    result['balances']['portfolio'] = {
                        'total_value': portfolio_value,
                        'accounts_count': len(accounts)
                    }
                    # Note: Portfolio value may overlap with investment_account
            except Exception:
                result['balances']['portfolio'] = {'total_value': 0, 'accounts_count': 0}
        
        # Summary
        result['summary'] = {
            'total_liquid_assets': result['total_assets'],
            'health_wallet_pct': (wallet_balance / result['total_assets'] * 100) if result['total_assets'] > 0 else 0,
            'investment_pct': (investment_position / result['total_assets'] * 100) if result['total_assets'] > 0 else 0,
            'algo_trading_pct': (algo_total / result['total_assets'] * 100) if result['total_assets'] > 0 else 0
        }
        
        return result
    
    def transfer_to_algo_trading(self, customer_id: str, amount: float, 
                                   source: str = 'investment_account',
                                   bot_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Transfer funds to algo trading account from another account.
        
        Args:
            customer_id: Customer ID
            amount: Amount to transfer
            source: Source account ('health_wallet', 'investment_account')
            bot_id: Optional bot to allocate funds to
            
        Returns:
            Transfer result with transaction details and NFT token
        """
        if source == 'health_wallet':
            wallet = self.health_wallets.get(customer_id)
            if not isinstance(wallet, dict):
                return {'success': False, 'error': 'Health wallet not found'}
            book = wallet
        elif source == 'investment_account':
            inv_acc = self.investment_accounts.get(customer_id)
            if not isinstance(inv_acc, dict):
                return {'success': False, 'error': 'Investment account not found'}
            book = inv_acc
        else:
            return {'success': False, 'error': f'Invalid source: {source}'}

        from services.savings_pipeline_service import (
            account_book_lock,
            algo_credit_lock,
            apply_investment_withdrawal,
            investment_books,
            named_row_lock,
            _restore_investment_transfer,
            _snapshot_investment_transfer,
        )

        # A savings withdraw pays portfolio cash under the savings-account
        # lock. Hold that lock across the investment debit and the portfolio
        # publish, or the withdraw pays the pre-transfer cash.
        savings_locks = []
        portfolio_accounts = []
        if source == 'investment_account' and self.portfolio_service is not None:
            try:
                portfolio_accounts = list(
                    self.portfolio_service.get_customer_accounts(customer_id) or []
                )
            except Exception:
                portfolio_accounts = []
            for portfolio_account in sorted(
                portfolio_accounts,
                key=lambda item: str(getattr(item, 'account_id', '')),
            ):
                savings_id = getattr(portfolio_account, 'account_id', None)
                if not savings_id:
                    continue
                savings_lock = named_row_lock(f"savings:{savings_id}")
                if savings_lock not in savings_locks:
                    savings_locks.append(savings_lock)
        acquired_savings = 0
        try:
            for savings_lock in savings_locks:
                savings_lock.acquire()
                acquired_savings += 1

            # Same row lock as the portfolio deposit path. The check, the
            # withdrawal, the seal, and the algo credit stay inside it.
            with account_book_lock(book):
                wallet_reserved = False
                if source == 'health_wallet':
                    source_balance = float(book.get('balance', 0) or 0)
                    if source_balance + 1e-9 < float(amount):
                        return {'success': False, 'error': 'Insufficient health wallet balance'}
                    # Reserve the cash before the seal. A bill that waits on this
                    # row then sees the reduced balance and cannot spend it too.
                    book['balance'] = round(source_balance - float(amount), 2)
                    wallet_reserved = True
                else:
                    source_balance = investment_books(book)['position']
                    if float(amount) > source_balance + 1e-9:
                        return {
                            'success': False,
                            'error': 'Insufficient investment balance',
                            'available_balance': source_balance,
                        }

                transfer_id = f"TRF-{datetime.now().strftime('%Y%m%d%H%M%S')}-{random.randint(1000, 9999)}"
                prior = None
                portfolio_cash_taken = 0.0
                if source != 'health_wallet':
                    prior = _snapshot_investment_transfer(book)
                    moved = apply_investment_withdrawal(book, amount)
                    applied = round(float(moved.get('applied') or 0), 2)
                    if applied <= 0:
                        _restore_investment_transfer(book, prior)
                        return {
                            'success': False,
                            'error': 'Insufficient investment balance',
                            'available_balance': investment_books(book)['position'],
                        }
                    amount = applied
                    portfolio_cash_taken = round(float(moved.get('cash_taken') or 0), 2)
                    source_balance = investment_books(book)['position'] + amount

                with algo_credit_lock(customer_id):
                    bucket = self.algo_trading_balances.get(customer_id)
                    if not isinstance(bucket, dict):
                        bucket = {
                            'available': 0.0,
                            'in_positions': 0.0,
                            'total_pnl': 0.0,
                            'active_bots': 0,
                            'transfers': [],
                            'created_at': datetime.now().isoformat()
                        }
                        self.algo_trading_balances[customer_id] = bucket
                    algo_after = round(
                        float(bucket.get('available', 0) or 0) + amount,
                        2,
                    )
                    try:
                        tx = self.record_transaction(
                            customer_id=customer_id,
                            tx_type='algo_trading_deposit',
                            amount=amount,
                            description=f'Transfer ${amount:.2f} from {source} to Algo Trading',
                            metadata={
                                'transfer_id': transfer_id,
                                'source': source,
                                'source_balance_before': source_balance,
                                'source_balance_after': source_balance - amount,
                                'algo_balance_after': algo_after,
                                'bot_id': bot_id
                            }
                        )
                    except Exception:
                        if wallet_reserved:
                            book['balance'] = round(
                                float(book.get('balance', 0) or 0) + amount, 2,
                            )
                        if prior is not None:
                            _restore_investment_transfer(book, prior)
                        raise

                    if source == 'health_wallet':
                        # The reservation already left. A credit that arrived
                        # during the seal stays on the row.
                        book.setdefault('transactions', []).append({
                            'id': transfer_id,
                            'type': 'transfer_out',
                            'amount': -amount,
                            'description': 'Transfer to Algo Trading',
                            'timestamp': datetime.now().isoformat()
                        })
                        reported_source = round(float(book.get('balance', 0) or 0), 2)
                    else:
                        reported_source = round(source_balance - amount, 2)

                    # The seal can replace this customer's algo row. Credit the
                    # row now in the map, not the dict captured before the call.
                    live_bucket = self.algo_trading_balances.get(customer_id)
                    if not isinstance(live_bucket, dict):
                        live_bucket = bucket
                        self.algo_trading_balances[customer_id] = live_bucket
                    live_bucket['available'] = round(
                        float(live_bucket.get('available', 0) or 0) + amount,
                        2,
                    )
                    live_bucket.setdefault('transfers', []).append({
                        'id': transfer_id,
                        'type': 'deposit',
                        'source': source,
                        'amount': amount,
                        'bot_id': bot_id,
                        'timestamp': datetime.now().isoformat()
                    })
                    # Peel only the cash that left the row. The row's balance
                    # on an older book is the whole position, and copying it
                    # onto the first savings account would make those holdings
                    # withdrawable while the other accounts keep their cash.
                    if source == 'investment_account' and portfolio_cash_taken > 0:
                        left = portfolio_cash_taken
                        for portfolio_account in portfolio_accounts:
                            if left <= 0:
                                break
                            live_cash = round(
                                float(getattr(portfolio_account, 'balance', 0) or 0), 2,
                            )
                            spend = min(live_cash, left)
                            if spend > 0:
                                portfolio_account.balance = round(live_cash - spend, 2)
                                left = round(left - spend, 2)
        finally:
            for savings_lock in reversed(savings_locks[:acquired_savings]):
                savings_lock.release()

        return {
            'success': True,
            'transfer_id': transfer_id,
            'amount': amount,
            'source': source,
            'new_algo_balance': self.algo_trading_balances[customer_id]['available'],
            'new_source_balance': reported_source,
            'transaction': tx,
            'nft_token_id': tx.get('nft_token_id')
        }
    
    def withdraw_from_algo_trading(self, customer_id: str, amount: float,
                                     destination: str = 'investment_account') -> Dict[str, Any]:
        """
        Withdraw funds from algo trading to another account.
        
        Args:
            customer_id: Customer ID
            amount: Amount to withdraw
            destination: Destination account ('health_wallet', 'investment_account')
            
        Returns:
            Withdrawal result with transaction details
        """
        algo_balance = self.algo_trading_balances.get(customer_id)
        if not algo_balance:
            return {'success': False, 'error': 'Algo trading account not found'}
        
        if algo_balance.get('available', 0) < amount:
            return {'success': False, 'error': 'Insufficient available balance (funds may be in positions)'}
        
        # Validate destination
        if destination == 'health_wallet':
            if customer_id not in self.health_wallets:
                self.health_wallets[customer_id] = {'balance': 0, 'transactions': []}
        elif destination == 'investment_account':
            if customer_id not in self.investment_accounts:
                self.investment_accounts[customer_id] = {'balance': 0, 'deposits': []}
        else:
            return {'success': False, 'error': f'Invalid destination: {destination}'}
        
        # Perform withdrawal
        withdrawal_id = f"WDR-{datetime.now().strftime('%Y%m%d%H%M%S')}-{random.randint(1000, 9999)}"
        
        # Deduct from algo trading
        self.algo_trading_balances[customer_id]['available'] -= amount
        self.algo_trading_balances[customer_id]['transfers'].append({
            'id': withdrawal_id,
            'type': 'withdrawal',
            'destination': destination,
            'amount': -amount,
            'timestamp': datetime.now().isoformat()
        })
        
        # Add to destination
        if destination == 'health_wallet':
            from services.savings_pipeline_service import credit_account_balance
            credited = credit_account_balance(
                self.health_wallets[customer_id], amount,
            )
            self.health_wallets[customer_id].setdefault('transactions', []).append({
                'id': withdrawal_id,
                'type': 'transfer_in',
                'amount': amount,
                'description': 'Transfer from Algo Trading',
                'timestamp': datetime.now().isoformat()
            })
            new_dest_balance = credited if credited is not None else round(
                float(self.health_wallets[customer_id].get('balance', 0) or 0), 2,
            )
        else:
            # Add to the live row under the same lock an invest holds.
            # A captured balance plus this amount would put back cash the
            # invest already reserved. Savings locks come first so the new
            # cash can be mirrored without inverting that order.
            from services.savings_pipeline_service import (
                credit_account_balance,
                named_row_lock,
            )
            row = self.investment_accounts[customer_id]
            portfolio_accounts = []
            if self.portfolio_service is not None:
                try:
                    portfolio_accounts = list(
                        self.portfolio_service.get_customer_accounts(customer_id) or []
                    )
                except Exception:
                    portfolio_accounts = []
            savings_locks = []
            ordered_accounts = []
            for portfolio_account in sorted(
                portfolio_accounts,
                key=lambda item: str(getattr(item, 'account_id', '')),
            ):
                savings_id = getattr(portfolio_account, 'account_id', None)
                if not savings_id:
                    continue
                savings_lock = named_row_lock(f"savings:{savings_id}")
                if savings_lock not in savings_locks:
                    savings_locks.append(savings_lock)
                    ordered_accounts.append(portfolio_account)
            acquired_savings = 0
            try:
                for savings_lock in savings_locks:
                    savings_lock.acquire()
                    acquired_savings += 1
                credited = credit_account_balance(row, amount)
                if ordered_accounts and credited is not None:
                    target = ordered_accounts[0]
                    target.balance = round(
                        float(getattr(target, 'balance', 0) or 0) + float(amount),
                        2,
                    )
            finally:
                for savings_lock in reversed(savings_locks[:acquired_savings]):
                    savings_lock.release()
            row.setdefault('deposits', []).append({
                'id': withdrawal_id,
                'type': 'algo_trading_withdrawal',
                'amount': amount,
                'timestamp': datetime.now().isoformat()
            })
            new_dest_balance = credited if credited is not None else round(
                float(row.get('balance', 0) or 0), 2,
            )
        
        # Record transaction
        tx = self.record_transaction(
            customer_id=customer_id,
            tx_type='algo_trading_withdrawal',
            amount=amount,
            description=f'Withdraw ${amount:.2f} from Algo Trading to {destination}',
            metadata={
                'withdrawal_id': withdrawal_id,
                'destination': destination,
                'algo_balance_after': self.algo_trading_balances[customer_id]['available'],
                'dest_balance_after': new_dest_balance
            }
        )
        
        return {
            'success': True,
            'withdrawal_id': withdrawal_id,
            'amount': amount,
            'destination': destination,
            'new_algo_balance': self.algo_trading_balances[customer_id]['available'],
            'new_destination_balance': new_dest_balance,
            'transaction': tx,
            'nft_token_id': tx.get('nft_token_id')
        }
    
    def record_algo_trade(self, customer_id: str, order_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Record an algo trading trade on all ledgers.
        
        Args:
            customer_id: Customer ID
            order_data: Order details from algo trading service
            
        Returns:
            Transaction and NFT token details
        """
        order_id = order_data.get('order_id', f"ORD-{random.randint(10000, 99999)}")
        # An order that says it was not executed moved nothing, so nothing is
        # recorded for it. An order with no status is recorded as before.
        status = order_data.get('status')
        status = getattr(status, 'value', status)
        if status is not None and str(status).strip().lower() != 'executed':
            raise ValueError(f"Order {order_id} was not executed ({status}). Nothing was recorded.")
        symbol = order_data.get('symbol', 'UNKNOWN')
        side = order_data.get('side', 'buy')
        quantity = order_data.get('quantity', 0)
        price = order_data.get('price', 0)
        total_value = quantity * price
        
        # Update algo trading balance
        if customer_id in self.algo_trading_balances:
            if side == 'buy':
                # Move from available to positions
                self.algo_trading_balances[customer_id]['available'] -= total_value
                self.algo_trading_balances[customer_id]['in_positions'] += total_value
            else:  # sell
                # Move from positions back to available (with P&L)
                pnl = order_data.get('pnl', 0)
                self.algo_trading_balances[customer_id]['in_positions'] -= total_value
                self.algo_trading_balances[customer_id]['available'] += total_value + pnl
                self.algo_trading_balances[customer_id]['total_pnl'] += pnl
        
        # Record transaction
        tx = self.record_transaction(
            customer_id=customer_id,
            tx_type=f'algo_trade_{side}',
            amount=total_value,
            description=f'{side.upper()} {quantity:.6f} {symbol} @ ${price:.2f}',
            metadata={
                'order_id': order_id,
                'symbol': symbol,
                'side': side,
                'quantity': quantity,
                'price': price,
                'total_value': total_value,
                'strategy': order_data.get('strategy'),
                'bot_id': order_data.get('bot_id'),
                'signal_id': order_data.get('signal_id'),
                'stop_loss': order_data.get('stop_loss'),
                'take_profit': order_data.get('take_profit'),
                'pnl': order_data.get('pnl', 0)
            }
        )
        
        return {
            'success': True,
            'order_id': order_id,
            'transaction': tx,
            'nft_token_id': tx.get('nft_token_id')
        }
    
    def get_algo_trading_balance(self, customer_id: str) -> Dict[str, Any]:
        """Get algo trading balance for a customer."""
        balance = self.algo_trading_balances.get(customer_id, {
            'available': 0,
            'in_positions': 0,
            'total_pnl': 0,
            'active_bots': 0,
            'transfers': []
        })
        
        # Count active bots if algo service available
        if self.algo_trading_service:
            active_bots = sum(
                1 for bot in self.algo_trading_service.bots.values()
                if bot.account_id == customer_id and bot.is_active
            )
            balance['active_bots'] = active_bots
        
        return balance
    
    def get_all_transactions(self, customer_id: str, limit: int = 100) -> List[Dict[str, Any]]:
        """
        Get all transactions across all systems for a customer.
        
        Args:
            customer_id: Customer ID
            limit: Max transactions to return
            
        Returns:
            List of transactions sorted by timestamp (newest first)
        """
        transactions = []
        
        # Get from transaction ledger
        for tx in self.transaction_ledger.values():
            if tx.get('customer_id') == customer_id:
                transactions.append(tx)
        
        # Sort by timestamp descending
        transactions.sort(key=lambda x: x.get('timestamp', ''), reverse=True)
        
        return transactions[:limit]
    
    def get_all_nft_tokens(self, customer_id: str, limit: int = 100) -> List[Dict[str, Any]]:
        """
        Get all NFT tokens for a customer across all systems.
        
        Args:
            customer_id: Customer ID
            limit: Max tokens to return
            
        Returns:
            List of NFT tokens sorted by creation time (newest first)
        """
        tokens = []
        
        for nft in self.nft_ledger.values():
            if nft.get('owner_id') == customer_id:
                tokens.append(nft)
        
        # Sort by created_at descending
        tokens.sort(key=lambda x: x.get('created_at', ''), reverse=True)
        
        return tokens[:limit]
    
    def reconcile_balances(self, customer_id: str, auto_correct: bool = False) -> Dict[str, Any]:
        """
        Reconcile all balances for a customer against transaction ledger.
        
        This method ensures data integrity by validating that:
        - Total deposits = Sum of all balances + withdrawals
        - All transaction types are properly accounted for
        
        Args:
            customer_id: Customer ID to reconcile
            auto_correct: If True, attempt to fix discrepancies
        
        Returns:
            Reconciliation report showing any discrepancies
        """
        # Calculate expected balances from transactions
        expected = {
            'health_wallet': 0,
            'investment_account': 0,
            'algo_trading': 0,
            'cash_balance': 0
        }
        
        # Comprehensive transaction type mapping
        deposit_types = {
            'wallet_deposit': 'health_wallet',
            'health_wallet_deposit': 'health_wallet',
            'investment_deposit': 'investment_account',
            'pipeline_deposit': 'investment_account',  # Pipeline deposits go to investment
            'savings_deposit': 'investment_account',
            'premium_allocation': 'investment_account',
            'algo_trading_deposit': 'algo_trading',
            'algo_deposit': 'algo_trading',
            'card_payment': 'investment_account',
            'credit_card_deposit': 'investment_account',
            'bank_transfer': 'investment_account',
        }
        
        withdrawal_types = {
            'wallet_withdrawal': 'health_wallet',
            'health_wallet_withdrawal': 'health_wallet',
            'medical_purchase': 'health_wallet',
            'claim_payment': 'health_wallet',
            'investment_withdrawal': 'investment_account',
            'algo_trading_withdrawal': 'algo_trading',
            'withdrawal': 'investment_account',
        }
        
        # Internal transfer types (move between accounts)
        transfer_types = {
            'pipeline_allocation': True,
            'internal_transfer': True,
            'allocation_manual': True,
            'allocation_increase_cover': True,
            'allocation_add_policy': True,
        }
        
        total_deposits = 0.0
        total_withdrawals = 0.0
        
        for tx in self.transaction_ledger.values():
            if tx.get('customer_id') != customer_id:
                continue
            
            tx_type = tx.get('type', tx.get('tx_type', '')).lower()
            amount = float(tx.get('amount', 0) or 0)
            
            # Check deposit types
            for dep_type, dest_account in deposit_types.items():
                if dep_type in tx_type:
                    expected[dest_account] += abs(amount)
                    total_deposits += abs(amount)
                    break
            
            # Check withdrawal types
            for wd_type, source_account in withdrawal_types.items():
                if wd_type in tx_type:
                    expected[source_account] -= abs(amount)
                    total_withdrawals += abs(amount)
                    break
            
            # Check transfer types (internal movement)
            for tf_type in transfer_types:
                if tf_type in tx_type:
                    # These are internal, extract from/to from metadata
                    metadata = tx.get('metadata', {})
                    from_acc = metadata.get('from_account', '').lower()
                    to_acc = metadata.get('to_account', '').lower()
                    
                    # Map account names
                    acc_map = {
                        'wallet': 'health_wallet',
                        'health_wallet': 'health_wallet',
                        'investment': 'investment_account',
                        'investment_account': 'investment_account',
                        'algo': 'algo_trading',
                        'algo_trading': 'algo_trading',
                        'cash_balance': 'cash_balance',
                        'cash': 'cash_balance',
                    }
                    
                    from_mapped = acc_map.get(from_acc)
                    to_mapped = acc_map.get(to_acc)
                    
                    if from_mapped and from_mapped in expected:
                        expected[from_mapped] -= abs(amount)
                    if to_mapped and to_mapped in expected:
                        expected[to_mapped] += abs(amount)
                    break
        
        # Get actual balances
        actual = {
            'health_wallet': float(self.health_wallets.get(customer_id, {}).get('balance', 0) or 0),
            'investment_account': float(self.investment_accounts.get(customer_id, {}).get('balance', 0) or 0),
            'algo_trading': float(self.algo_trading_balances.get(customer_id, {}).get('available', 0) or 0) +
                          float(self.algo_trading_balances.get(customer_id, {}).get('in_positions', 0) or 0),
            'cash_balance': 0  # Cash balance from pipeline if available
        }
        
        # Calculate discrepancies
        discrepancies = {}
        for account, expected_bal in expected.items():
            actual_bal = actual.get(account, 0)
            if abs(expected_bal - actual_bal) > 0.01:
                discrepancies[account] = {
                    'expected': expected_bal,
                    'actual': actual_bal,
                    'difference': actual_bal - expected_bal
                }
        
        # Auto-correct if requested
        corrections = []
        if auto_correct and discrepancies:
            for account, disc in list(discrepancies.items()):
                diff = disc['difference']
                if abs(diff) > 0.01:
                    # Correct the discrepancy
                    if account == 'health_wallet' and customer_id in self.health_wallets:
                        self.health_wallets[customer_id]['balance'] = disc['expected']
                        corrections.append({'account': account, 'corrected_to': disc['expected']})
                    elif account == 'investment_account' and customer_id in self.investment_accounts:
                        self.investment_accounts[customer_id]['balance'] = disc['expected']
                        corrections.append({'account': account, 'corrected_to': disc['expected']})
                    elif account == 'algo_trading' and customer_id in self.algo_trading_balances:
                        # Adjust available balance
                        in_pos = self.algo_trading_balances[customer_id].get('in_positions', 0)
                        self.algo_trading_balances[customer_id]['available'] = disc['expected'] - in_pos
                        corrections.append({'account': account, 'corrected_to': disc['expected']})
            
            # Record correction transaction
            if corrections and self.record_transaction:
                self.record_transaction(
                    customer_id=customer_id,
                    tx_type='balance_reconciliation',
                    amount=0,
                    description='Auto-reconciliation of balances',
                    metadata={
                        'corrections': corrections,
                        'discrepancies_before': discrepancies
                    }
                )
            
            # Re-fetch actual balances
            actual = {
                'health_wallet': float(self.health_wallets.get(customer_id, {}).get('balance', 0) or 0),
                'investment_account': float(self.investment_accounts.get(customer_id, {}).get('balance', 0) or 0),
                'algo_trading': float(self.algo_trading_balances.get(customer_id, {}).get('available', 0) or 0) +
                              float(self.algo_trading_balances.get(customer_id, {}).get('in_positions', 0) or 0),
                'cash_balance': 0
            }
            
            # Recalculate discrepancies
            discrepancies = {}
            for account, expected_bal in expected.items():
                actual_bal = actual.get(account, 0)
                if abs(expected_bal - actual_bal) > 0.01:
                    discrepancies[account] = {
                        'expected': expected_bal,
                        'actual': actual_bal,
                        'difference': actual_bal - expected_bal
                    }
        
        # Calculate total integrity
        total_actual = sum(actual.values())
        total_expected = total_deposits - total_withdrawals
        
        return {
            'customer_id': customer_id,
            'timestamp': datetime.now().isoformat(),
            'expected_balances': expected,
            'actual_balances': actual,
            'discrepancies': discrepancies,
            'is_reconciled': len(discrepancies) == 0,
            'total_deposits': total_deposits,
            'total_withdrawals': total_withdrawals,
            'total_expected': total_expected,
            'total_actual': total_actual,
            'corrections_applied': corrections,
            'integrity_valid': abs(total_actual - total_expected) < 1.00  # Allow $1 tolerance
        }


# Singleton instance
_unified_balance_service: Optional[UnifiedBalanceService] = None


def get_unified_balance_service(**kwargs) -> UnifiedBalanceService:
    """Get singleton instance of unified balance service."""
    global _unified_balance_service
    if _unified_balance_service is None:
        _unified_balance_service = UnifiedBalanceService(**kwargs)
    return _unified_balance_service


def init_unified_balance_service(health_wallets, investment_accounts, transaction_ledger,
                                   nft_ledger, record_transaction_func, generate_nft_token_func,
                                   portfolio_service=None, algo_trading_service=None):
    """Initialize the unified balance service with all dependencies."""
    global _unified_balance_service
    _unified_balance_service = UnifiedBalanceService(
        health_wallets=health_wallets,
        investment_accounts=investment_accounts,
        transaction_ledger=transaction_ledger,
        nft_ledger=nft_ledger,
        record_transaction_func=record_transaction_func,
        generate_nft_token_func=generate_nft_token_func,
        portfolio_service=portfolio_service,
        algo_trading_service=algo_trading_service
    )
    return _unified_balance_service
