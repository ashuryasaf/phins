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
from typing import Callable, Dict, List, Any, Mapping, Optional, Tuple
import contextlib
import random
import hashlib
import threading

from services.agent_helpers import is_finite_number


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
        if not is_finite_number(amount):
            return {'success': False, 'error': 'Amount must be a number'}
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
                        # One stored step: a snapshot of the savings accounts
                        # does not hold the cash taken from one account and
                        # not yet from the next.
                        with getattr(self.portfolio_service, 'book_lock', None) or contextlib.nullcontext():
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
        if not is_finite_number(amount):
            return {'success': False, 'error': 'Amount must be a number'}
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
        side = str(order_data.get('side') or 'buy').strip().lower()
        if side not in ('buy', 'sell'):
            raise ValueError(f"Order {order_id} is neither a buy nor a sell ({side}). Nothing was recorded.")
        quantity = order_data.get('quantity', 0)
        price = order_data.get('price', 0)
        total_value = quantity * price
        # The row keeps what the order list holds for this order. A status the
        # caller sent is not kept: after a restart the row is the only record.
        service = self.algo_trading_service
        orders = getattr(service, 'orders', None) if service is not None else None
        held = orders.get(order_id) if isinstance(orders, Mapping) else None
        if held is not None:
            # The list holds this id. A row is written for it only as the
            # order the list holds, and only when the list says it was executed.
            held_status = str(_trail_order_field(held, 'status') or '').strip().lower()
            if held_status != 'executed':
                raise ValueError(
                    f"Order {order_id} was not executed ({held_status or 'no status'}). Nothing was recorded."
                )
            if not _trail_same_order(held, side, symbol, quantity):
                raise ValueError(
                    f"Order {order_id} on the order list is a different order. Nothing was recorded."
                )
        stamp = algo_order_stamp(orders, order_id, side, symbol, quantity)

        # One order, one balance row: the check and the write are one step, so
        # a second request for the same order finds the first one's row. The
        # customer's algo lock is the one a transfer to this balance holds, so
        # a deposit waits for the row and the move and does not read between them.
        from services.savings_pipeline_service import algo_credit_lock
        with algo_credit_lock(customer_id), _ALGO_RECORD_LOCK:
            if self.algo_trade_rows(order_id):
                raise AlgoOrderAlreadyRecorded(
                    f"Order {order_id} already has its balance row. Nothing was recorded."
                )

            balance_updated = customer_id in self.algo_trading_balances
            balance = self.algo_trading_balances[customer_id] if balance_updated else {}
            moves: List[Tuple[str, Any]] = []
            if balance_updated:
                if side == 'buy':
                    # Move from available to positions
                    moves = [('available', -total_value), ('in_positions', total_value)]
                else:  # sell
                    # Move from positions back to available (with P&L)
                    pnl = order_data.get('pnl', 0)
                    moves = [('in_positions', -total_value), ('available', total_value + pnl),
                             ('total_pnl', pnl)]
            # A balance record this order cannot move is refused here, while
            # nothing has been written.
            for field, _amount in moves:
                held = balance[field]
                if isinstance(held, bool) or not isinstance(held, (int, float)):
                    raise TypeError(
                        f"The algo balance field {field} is not a number. Nothing was recorded."
                    )

            # The row is written first and the balance moves after it, so a
            # row that could not be written leaves nothing to take back.
            try:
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
                        'pnl': order_data.get('pnl', 0),
                        'balance_updated': balance_updated,
                        **stamp,
                    }
                )
            except Exception:
                # A row that reached the ledger before the writer failed says
                # the balance moved, so it is moved. With no row it is not.
                if self.algo_trade_rows(order_id):
                    self._move_algo_balance(customer_id, balance, moves)
                raise
            self._move_algo_balance(customer_id, balance, moves)

        return {
            'success': True,
            'order_id': order_id,
            'transaction': tx,
            'nft_token_id': tx.get('nft_token_id')
        }

    def _move_algo_balance(self, customer_id: str, balance: Dict[str, Any],
                           moves: List[Tuple[str, Any]]) -> None:
        """Add an order's moves to the customer's algo balance as it is now.

        Writing the row can replace the customer's record in the map, so the
        moves go onto the record the map holds, not the one read before.
        """
        if not moves:
            return
        live = self.algo_trading_balances.get(customer_id)
        if not isinstance(live, dict):
            live = balance
            self.algo_trading_balances[customer_id] = live
        for field, amount in moves:
            held = live.get(field)
            if isinstance(held, bool) or not isinstance(held, (int, float)):
                held = 0
            live[field] = held + amount

    def algo_trade_rows(self, order_id: Any) -> List[str]:
        """Ids of the balance rows (``algo_trade_buy`` / ``algo_trade_sell``)
        the ledger holds for this order id."""
        wanted = str(order_id or '')
        if not wanted:
            return []
        found = []
        for tx_id, row in list(self.transaction_ledger.items()):
            if not isinstance(row, dict) or _trail_row_type(row) not in ALGO_TRADE_ROW_TYPES:
                continue
            metadata = row.get('metadata')
            if isinstance(metadata, dict) and str(metadata.get('order_id') or '') == wanted:
                found.append(str(row.get('id') or tx_id))
        return found

    def record_listed_algo_order(self, customer_id: str, order_id: Any,
                                 account_owner: Optional[Callable[[Any], Any]] = None) -> Dict[str, Any]:
        """Write the balance row for an executed order that does not have one.

        The caller names the order; every figure is read from the order list
        this process holds. An order that is not on the list, or that was
        placed on an account the customer does not hold, is answered the same
        way, so the reply does not say whether another customer's order exists.
        """
        service = self.algo_trading_service
        orders = getattr(service, 'orders', None) if service is not None else None
        if not isinstance(orders, Mapping):
            raise AlgoOrderListUnavailable("The order list is unavailable. Nothing was recorded.")
        order = orders.get(order_id) if isinstance(order_id, str) and order_id else None
        if order is not None:
            account_id = _trail_order_field(order, 'account_id')
            owned = bool(account_id) and str(account_id) == str(customer_id)
            if not owned and account_id and account_owner is not None:
                holder = account_owner(account_id)
                owned = bool(holder) and str(holder) == str(customer_id)
            if not owned:
                order = None
        if order is None:
            raise AlgoOrderNotListed(
                f"Order {order_id} is not on the order list for this customer. Nothing was recorded."
            )
        return self.record_algo_trade(
            customer_id,
            {name: _trail_order_field(order, name) for name in _ALGO_LISTED_ORDER_FIELDS},
        )
    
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

    def algo_order_trail(self, **filters) -> Dict[str, Any]:
        """Read the trail algo orders left on the books. See ``algo_order_trail``."""
        service = self.algo_trading_service
        return algo_order_trail(
            self.transaction_ledger,
            self.nft_ledger,
            self.algo_trading_balances,
            getattr(service, 'orders', None) if service is not None else None,
            **filters,
        )


ALGO_TRADE_ROW_TYPES = ('algo_trade_buy', 'algo_trade_sell')
# What the recorder reads of an order when the figures come from the order list.
_ALGO_LISTED_ORDER_FIELDS = (
    'order_id', 'status', 'symbol', 'side', 'quantity', 'price', 'strategy',
    'bot_id', 'signal_id', 'stop_loss', 'take_profit', 'pnl',
)
_ALGO_RECORD_LOCK = threading.RLock()


class AlgoOrderAlreadyRecorded(ValueError):
    """The ledger already holds the balance row for this order."""


class AlgoOrderNotListed(ValueError):
    """The order list does not hold this order for this customer."""


class AlgoOrderListUnavailable(RuntimeError):
    """There is no order list to read the order from."""


ALGO_ORDER_ROW_TYPES = ALGO_TRADE_ROW_TYPES + ('algo_manual_trade',)
# ``failed_order``: the order list, or the status a sealed row kept from it,
# says the order was not executed. ``filled``: one of the two says it was.
# ``unconfirmed``: neither is there, so nothing is said about it either way.
ALGO_ORDER_TRAIL_CLASSES = ('failed_order', 'filled', 'unconfirmed')
ALGO_ORDER_TRAIL_MAX_PAGE_SIZE = 200
ALGO_ORDER_TRAIL_BASIS = (
    "An order is confirmed from the order list this server process holds, or "
    "from the order status its ledger row kept from that list when the row was "
    "written. The row's status counts only while its seal verifies and covers "
    "it. The order list is not stored, and a row written before rows kept the "
    "status has none, so such an order placed before the last restart is "
    "unconfirmed. Nothing is inferred for it. A balance move is counted only "
    "when the row records that the algo balance was moved. This report reads "
    "the books and changes no row, seal, or balance."
)
# What a ledger row keeps of its order: the status and the savings account as
# the order list held them when the row was written.
ALGO_ORDER_STAMP_SOURCE = 'order_list'
ALGO_ORDER_STAMP_FIELDS = ('order_status', 'account_id', 'order_status_source', 'order_executed_at')


def _trail_number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float('inf') else None


def _trail_order_field(order: Any, name: str) -> Any:
    value = order.get(name) if isinstance(order, dict) else getattr(order, name, None)
    return getattr(value, 'value', value)


def _trail_row_type(row: Dict[str, Any]) -> str:
    return str(row.get('type') or '').strip().lower()


def _trail_recorded_side(row: Dict[str, Any], metadata: Dict[str, Any]) -> str:
    """The side as the row has it, unchanged."""
    side = metadata.get('side')
    return str(side) if side else str(row.get('type') or '').rsplit('_', 1)[-1]


def _trail_same_order(order: Any, side: Any, symbol: Any, quantity: Any) -> bool:
    """True when the order on the list is the one these figures describe."""
    quantity = _trail_number(quantity)
    held_quantity = _trail_number(_trail_order_field(order, 'quantity'))
    return (
        str(_trail_order_field(order, 'side') or '').strip().lower() == str(side or '').strip().lower()
        and str(_trail_order_field(order, 'symbol') or '') == str(symbol or '')
        and (
            quantity is None or held_quantity is None
            or abs(quantity - held_quantity) <= 1e-9 * max(1.0, abs(held_quantity))
        )
    )


def algo_order_stamp(orders: Any, order_id: Any, side: Any, symbol: Any, quantity: Any = None) -> Dict[str, Any]:
    """The order's status and savings account as the order list holds them,
    for the ledger row written for it. Empty when the list does not hold this
    order, so a row never keeps a status the list did not give."""
    if not isinstance(orders, Mapping) or not order_id:
        return {}
    order = orders.get(order_id)
    if order is None or not _trail_same_order(order, side, symbol, quantity):
        return {}
    status = str(_trail_order_field(order, 'status') or '').strip().lower()
    if not status:
        return {}
    return {
        'order_status': status,
        'account_id': _trail_order_field(order, 'account_id'),
        'order_status_source': ALGO_ORDER_STAMP_SOURCE,
        'order_executed_at': _trail_order_field(order, 'executed_at') or None,
    }


def _trail_seal(row: Dict[str, Any], nft_ledger: Any) -> Dict[str, Any]:
    from services.nft_ledger import verify_token

    token_id = row.get('nft_token_id')
    token = nft_ledger.get(token_id) if token_id and nft_ledger is not None else None
    if token is None:
        return {'token_id': token_id, 'present': False, 'valid': False, 'reason': 'missing'}
    verdict = verify_token(token)
    valid = bool(verdict.get('valid'))
    reason = verdict.get('reason')
    if valid and str(token.get('transaction_id') or '') != str(row.get('id') or ''):
        valid, reason = False, 'seals_another_row'
    return {'token_id': token_id, 'present': True, 'valid': valid, 'reason': reason}


def _trail_row_stamp(
    row: Dict[str, Any], metadata: Dict[str, Any], nft_ledger: Any, seal: Dict[str, Any],
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """The order status a row kept, and why it does not count when it does not.

    It counts only when it came from the order list and the row's seal, which
    covers the metadata, verifies and was minted for this row as it reads now.
    """
    from services.nft_ledger import canonical_amount, canonical_metadata

    if metadata.get('order_status') is None and metadata.get('order_status_source') is None:
        return None, None
    if metadata.get('order_status_source') != ALGO_ORDER_STAMP_SOURCE or not metadata.get('order_status'):
        return None, 'status_not_from_order_list'
    # ``ok`` is the current seal. An older seal does not cover the metadata.
    if not seal.get('valid') or seal.get('reason') != 'ok':
        return None, 'status_not_sealed'
    token = nft_ledger.get(seal.get('token_id'))
    try:
        same_amount = canonical_amount(token.get('amount')) == canonical_amount(row.get('amount'))
    except Exception:
        same_amount = False
    if (
        canonical_metadata(token.get('metadata')) != canonical_metadata(metadata)
        or str(token.get('owner_id') or '') != str(row.get('customer_id') or '')
        or str(token.get('transaction_type') or '') != str(row.get('type') or '')
        or not same_amount
    ):
        return None, 'status_not_sealed'
    return {
        'order_status': str(metadata.get('order_status')).strip().lower(),
        'account_id': metadata.get('account_id'),
        'order_executed_at': metadata.get('order_executed_at'),
    }, None


def algo_order_trail(
    transactions: Any,
    nft_ledger: Any,
    balances: Any,
    orders: Any,
    *,
    customer_id: Optional[str] = None,
    row_class: Optional[str] = None,
    page: int = 1,
    page_size: int = 50,
) -> Dict[str, Any]:
    """List the ledger rows each algo order left and what they moved on the
    algo balance, classed by the order list on hand or, when the list does
    not hold the order, by the status its sealed row kept. Writes nothing."""
    if row_class and row_class not in ALGO_ORDER_TRAIL_CLASSES:
        raise ValueError('class must be one of: ' + ', '.join(ALGO_ORDER_TRAIL_CLASSES))
    page = max(1, int(page))
    page_size = max(1, min(ALGO_ORDER_TRAIL_MAX_PAGE_SIZE, int(page_size)))
    wanted_customer = str(customer_id).strip() if customer_id else ''
    orders_on_hand = dict(orders) if orders is not None else {}

    grouped: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for row in list((transactions or {}).values()):
        if not isinstance(row, dict) or _trail_row_type(row) not in ALGO_ORDER_ROW_TYPES:
            continue
        owner = str(row.get('customer_id') or '')
        if wanted_customer and owner != wanted_customer:
            continue
        metadata = row.get('metadata') if isinstance(row.get('metadata'), dict) else {}
        order_id = str(metadata.get('order_id') or '')
        # A row with no order id stands alone under its own ledger id.
        key = (owner, order_id or 'row:' + str(row.get('id') or ''))
        entry = grouped.setdefault(key, {'customer_id': owner, 'order_id': order_id, 'rows': []})
        entry['rows'].append((row, metadata))

    items: List[Dict[str, Any]] = []
    for entry in grouped.values():
        entry['rows'].sort(key=lambda pair: str(pair[0].get('timestamp') or ''))
        trade_rows = [pair for pair in entry['rows'] if _trail_row_type(pair[0]) in ALGO_TRADE_ROW_TYPES]
        lead_row, lead_meta = (trade_rows or entry['rows'])[0]
        side = _trail_recorded_side(lead_row, lead_meta).strip().lower()
        symbol = lead_meta.get('symbol')
        flags: List[str] = []

        def _flag(name: str) -> None:
            if name not in flags:
                flags.append(name)

        move = {'available': 0.0, 'in_positions': 0.0, 'total_pnl': 0.0}
        # The same for rows that do not record whether the balance was moved.
        unrecorded = {'available': 0.0, 'in_positions': 0.0, 'total_pnl': 0.0}
        unrecorded_rows = 0
        moved_by_row: Dict[str, Optional[bool]] = {}
        value_total = 0.0
        pnl_total = 0.0
        for row, metadata in trade_rows:
            value = _trail_number(metadata.get('total_value'))
            if value is None:
                value = _trail_number(row.get('amount'))
            if value is None:
                _flag('unreadable_amount')
                continue
            pnl = _trail_number(metadata.get('pnl')) or 0.0
            recorded_side = _trail_recorded_side(row, metadata)
            if recorded_side != recorded_side.strip().lower():
                _flag('side_not_lowercase')
            value_total += value
            pnl_total += pnl
            applied = metadata.get('balance_updated')
            applied = applied if isinstance(applied, bool) else None
            moved_by_row[str(row.get('id') or '')] = applied
            if applied is False:
                _flag('balance_not_updated')
                continue
            target = move
            if applied is None:
                # A row from before rows kept this. Whether the customer had an
                # algo balance to move at the time is not on the books.
                _flag('balance_move_not_recorded')
                unrecorded_rows += 1
                target = unrecorded
            # The move ``record_algo_trade`` made for the row. A row whose side
            # is not lowercase was written when only the exact side ``buy``
            # was a buy, so it moved the balance as a sale.
            if recorded_side == 'buy':
                target['available'] -= value
                target['in_positions'] += value
            else:
                target['available'] += value + pnl
                target['in_positions'] -= value
                target['total_pnl'] += pnl
        if not trade_rows:
            _flag('no_trade_row')
        elif len(trade_rows) > 1:
            _flag('repeated_trade_row')

        rows_out = []
        stamps: List[Dict[str, Any]] = []
        stamp_problem: Optional[str] = None
        for row, metadata in entry['rows']:
            seal = _trail_seal(row, nft_ledger)
            if not seal['valid']:
                _flag('broken_seal')
            stamp, problem = _trail_row_stamp(row, metadata, nft_ledger, seal)
            if stamp is not None:
                stamps.append(stamp)
            elif problem and stamp_problem is None:
                stamp_problem = problem
            out_row = {
                'tx_id': row.get('id'),
                'type': row.get('type'),
                'amount': row.get('amount'),
                'timestamp': row.get('timestamp'),
                'sequence_no': row.get('sequence_no'),
                'seal': seal,
                'order_status': stamp['order_status'] if stamp is not None else None,
            }
            if _trail_row_type(row) in ALGO_TRADE_ROW_TYPES:
                out_row['balance_updated'] = moved_by_row.get(str(row.get('id') or ''))
            rows_out.append(out_row)

        order = orders_on_hand.get(entry['order_id']) if entry['order_id'] else None
        evidence: Dict[str, Any] = {'order_on_hand': False, 'reason': 'order_not_on_hand'}
        order_class = 'unconfirmed'
        if not entry['order_id']:
            evidence['reason'] = 'no_order_id'
        elif order is not None:
            if not _trail_same_order(order, side, symbol, lead_meta.get('quantity')):
                # The id is on the list for a different order. It proves nothing here.
                evidence['reason'] = 'order_on_hand_differs'
            else:
                status = str(_trail_order_field(order, 'status') or '').strip().lower()
                order_class = 'filled' if status == 'executed' else 'failed_order'
                evidence = {
                    'order_on_hand': True,
                    'reason': 'order_on_hand',
                    'order_status': status,
                    'failure_reason': _trail_order_field(order, 'failure_reason') or '',
                    'account_id': _trail_order_field(order, 'account_id'),
                }
                if stamp_problem:
                    _flag(stamp_problem)
                if any(stamp['order_status'] != status for stamp in stamps):
                    _flag('row_status_differs_from_order_list')
        elif stamp_problem:
            evidence['reason'] = stamp_problem
        elif stamps:
            kept = {(stamp['order_status'], str(stamp['account_id'] or '')) for stamp in stamps}
            if len(kept) != 1:
                evidence['reason'] = 'row_statuses_differ'
            else:
                status = stamps[0]['order_status']
                order_class = 'filled' if status == 'executed' else 'failed_order'
                evidence = {
                    'order_on_hand': False,
                    'reason': 'row_status',
                    'order_status': status,
                    'account_id': stamps[0]['account_id'],
                    'order_executed_at': stamps[0]['order_executed_at'],
                }

        items.append({
            'order_id': entry['order_id'] or None,
            'customer_id': entry['customer_id'],
            'class': order_class,
            'side': side,
            'symbol': symbol,
            'quantity': lead_meta.get('quantity'),
            'price': lead_meta.get('price'),
            'value': round(value_total, 2),
            'pnl': round(pnl_total, 2),
            'recorded_at': lead_row.get('timestamp'),
            'rows': rows_out,
            'balance_move': {name: round(amount, 2) for name, amount in move.items()},
            'move_not_recorded': dict(
                {name: round(amount, 2) for name, amount in unrecorded.items()}, rows=unrecorded_rows,
            ),
            'evidence': evidence,
            'flags': flags,
        })

    items.sort(key=lambda item: (str(item['recorded_at'] or ''), str(item['order_id'] or '')), reverse=True)

    def _blank() -> Dict[str, Any]:
        return {
            'orders': 0, 'rows': 0, 'value': 0.0, 'available': 0.0, 'in_positions': 0.0, 'total_pnl': 0.0,
            'move_not_recorded': {'rows': 0, 'available': 0.0, 'in_positions': 0.0, 'total_pnl': 0.0},
        }

    totals = {name: _blank() for name in ALGO_ORDER_TRAIL_CLASSES}
    per_customer: Dict[str, Dict[str, Dict[str, float]]] = {}
    broken_seals = 0
    for item in items:
        book = per_customer.setdefault(
            item['customer_id'], {name: _blank() for name in ALGO_ORDER_TRAIL_CLASSES}
        )
        for bucket in (totals[item['class']], book[item['class']]):
            bucket['orders'] += 1
            bucket['rows'] += len(item['rows'])
            bucket['value'] += item['value']
            for name, amount in item['balance_move'].items():
                bucket[name] += amount
            for name, amount in item['move_not_recorded'].items():
                bucket['move_not_recorded'][name] += amount
        broken_seals += sum(1 for row in item['rows'] if not row['seal']['valid'])

    def _rounded(bucket: Dict[str, Any]) -> Dict[str, Any]:
        return {
            name: (_rounded(amount) if isinstance(amount, dict)
                   else amount if name in ('orders', 'rows') else round(amount, 2))
            for name, amount in bucket.items()
        }

    customers = []
    for owner in sorted(per_customer):
        book = per_customer[owner]
        stored_row = (balances or {}).get(owner)
        stored = None
        without_failed = None
        if_rows_moved = None
        if isinstance(stored_row, dict):
            stored = {
                name: _trail_number(stored_row.get(name)) for name in ('available', 'in_positions', 'total_pnl')
            }
            failed = book['failed_order']
            open_move = failed['move_not_recorded']
            if failed['rows'] and None not in stored.values():
                # Arithmetic only. The stored balance is not changed.
                if not open_move['rows']:
                    without_failed = {name: round(stored[name] - failed[name], 2) for name in stored}
                else:
                    # A row leaves open whether it moved the balance, so this
                    # is the figure on the condition that it did.
                    if_rows_moved = {
                        name: round(stored[name] - failed[name] - open_move[name], 2) for name in stored
                    }
        customers.append({
            'customer_id': owner,
            'stored_balance': stored,
            'available_below_zero': bool(stored and stored['available'] is not None and stored['available'] < 0),
            'moved': {name: _rounded(book[name]) for name in ALGO_ORDER_TRAIL_CLASSES},
            'without_failed_orders': without_failed,
            'without_failed_orders_if_rows_moved': if_rows_moved,
        })

    listed = [item for item in items if not row_class or item['class'] == row_class]
    start = (page - 1) * page_size
    created = sorted(
        str(_trail_order_field(order, 'created_at') or '') for order in orders_on_hand.values()
    )
    created = [stamp for stamp in created if stamp]
    # An order that was not executed is on the list and has no row here.
    held_by_status: Dict[str, int] = {}
    for order in orders_on_hand.values():
        status = str(_trail_order_field(order, 'status') or 'unknown').strip().lower()
        held_by_status[status] = held_by_status.get(status, 0) + 1
    return {
        'read_only': True,
        'generated_at': datetime.now().isoformat(),
        'filters': {'customer_id': wanted_customer or None, 'class': row_class or None},
        'evidence': {
            'order_list_available': orders is not None,
            'orders_on_hand': len(orders_on_hand),
            'orders_on_hand_by_status': dict(sorted(held_by_status.items())),
            'earliest_order_on_hand': created[0] if created else None,
            'basis': ALGO_ORDER_TRAIL_BASIS,
        },
        'summary': {
            'orders': len(items),
            'rows': sum(len(item['rows']) for item in items),
            'customers': len(per_customer),
            'broken_seals': broken_seals,
            'rows_move_not_recorded': sum(totals[name]['move_not_recorded']['rows'] for name in totals),
            'by_class': {name: _rounded(totals[name]) for name in ALGO_ORDER_TRAIL_CLASSES},
        },
        'customers': customers,
        'items': listed[start:start + page_size],
        'page': page,
        'page_size': page_size,
        'total': len(listed),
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
