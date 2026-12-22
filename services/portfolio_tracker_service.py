"""
PHINS Portfolio Tracker Service
================================
Real-time portfolio tracking with P&L monitoring for investments and algo trading.

Features:
- Real-time P&L tracking for all positions
- Margin % calculation for trades
- Long/short term capital gains tracking
- Portfolio-level performance metrics
- Algo trading as a sub-portfolio within investments
- Cash balance management for trading
- NFT ledger integration for all transactions

This is the AI/BI backbone for healthcare fund management.
"""

import math
import random
import hashlib
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any, Tuple
from dataclasses import dataclass, field, asdict
from enum import Enum
import json

from services.agent_helpers import is_finite_number
from services.market_data_service import no_live_price, quote_stamp


class PositionType(str, Enum):
    """Position type for tax purposes"""
    LONG = "long"   # Held > 1 year
    SHORT = "short"  # Held < 1 year


class TradeType(str, Enum):
    """Type of trade"""
    BUY = "buy"
    SELL = "sell"
    TRANSFER_IN = "transfer_in"
    TRANSFER_OUT = "transfer_out"


class PortfolioType(str, Enum):
    """Portfolio types"""
    INVESTMENT = "investment"
    ALGO_TRADING = "algo_trading"
    HEALTH_WALLET = "health_wallet"
    COMBINED = "combined"


@dataclass
class Position:
    """Individual position in portfolio"""
    position_id: str
    customer_id: str
    symbol: str
    name: str
    quantity: float
    avg_cost: float
    current_price: float
    portfolio_type: PortfolioType
    
    # Trade info
    buy_date: str
    last_update: str
    
    # P&L tracking
    unrealized_pnl: float = 0.0
    unrealized_pnl_pct: float = 0.0
    realized_pnl: float = 0.0
    
    # Tax tracking
    holding_period_days: int = 0
    position_type: PositionType = PositionType.SHORT
    
    # Algo trading specific
    bot_id: Optional[str] = None
    strategy: Optional[str] = None
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None

    # Where current_price comes from: 'live' is a dated live quote read now,
    # 'held' is the price of the last trade or the last live read.
    price_status: str = 'held'
    price_source: Optional[str] = None
    price_date: Optional[str] = None
    
    def __post_init__(self):
        self.calculate_pnl()
    
    @property
    def market_value(self) -> float:
        return self.quantity * self.current_price
    
    @property
    def cost_basis(self) -> float:
        return self.quantity * self.avg_cost
    
    def calculate_pnl(self):
        """Calculate P&L and holding period"""
        # Unrealized P&L
        self.unrealized_pnl = self.market_value - self.cost_basis
        self.unrealized_pnl_pct = (self.unrealized_pnl / self.cost_basis * 100) if self.cost_basis > 0 else 0
        
        # Holding period
        try:
            buy_dt = datetime.fromisoformat(self.buy_date.replace('Z', '+00:00'))
            self.holding_period_days = (datetime.now() - buy_dt.replace(tzinfo=None)).days
            self.position_type = PositionType.LONG if self.holding_period_days >= 365 else PositionType.SHORT
        except:
            self.holding_period_days = 0
            self.position_type = PositionType.SHORT
    
    def to_dict(self) -> Dict:
        return asdict(self)


@dataclass
class Trade:
    """Individual trade record"""
    trade_id: str
    customer_id: str
    symbol: str
    trade_type: TradeType
    quantity: float
    price: float
    amount: float  # USD value
    portfolio_type: PortfolioType
    timestamp: str
    
    # P&L for sell trades
    realized_pnl: float = 0.0
    realized_pnl_pct: float = 0.0
    margin_pct: float = 0.0
    
    # Source/destination for transfers
    source: Optional[str] = None
    destination: Optional[str] = None
    
    # NFT tracking
    nft_token_id: Optional[str] = None
    ledger_tx_id: Optional[str] = None
    
    # Algo trading specific
    bot_id: Optional[str] = None
    strategy: Optional[str] = None
    signal_id: Optional[str] = None

    # The quote a buy or sell was priced from
    price_source: Optional[str] = None
    price_date: Optional[str] = None
    price_time: Optional[str] = None
    price_read_at: Optional[str] = None
    
    def to_dict(self) -> Dict:
        d = asdict(self)
        d['trade_type'] = self.trade_type.value
        d['portfolio_type'] = self.portfolio_type.value
        return d


@dataclass
class PortfolioSummary:
    """Portfolio summary with P&L"""
    customer_id: str
    portfolio_type: PortfolioType
    timestamp: str
    
    # Balances
    cash_balance: float = 0.0
    invested_value: float = 0.0
    market_value: float = 0.0
    total_value: float = 0.0
    
    # P&L
    unrealized_pnl: float = 0.0
    unrealized_pnl_pct: float = 0.0
    realized_pnl: float = 0.0
    total_pnl: float = 0.0
    
    # Performance
    day_change: float = 0.0
    day_change_pct: float = 0.0
    week_change: float = 0.0
    month_change: float = 0.0
    year_change: float = 0.0
    
    # Positions
    total_positions: int = 0
    winning_positions: int = 0
    losing_positions: int = 0
    
    # Tax info
    short_term_gains: float = 0.0
    long_term_gains: float = 0.0
    
    def to_dict(self) -> Dict:
        d = asdict(self)
        d['portfolio_type'] = self.portfolio_type.value
        return d


class PortfolioTrackerService:
    """
    Comprehensive portfolio tracking with real-time P&L monitoring.
    Integrates investment and algo trading portfolios.
    """
    
    # Display names. A price is never taken from here: it comes from quote_source.
    ASSET_NAMES = {
        'BTC': 'Bitcoin',
        'ETH': 'Ethereum',
        'SPY': 'S&P 500 ETF',
        'QQQ': 'Nasdaq 100 ETF',
        'AAPL': 'Apple Inc',
        'MSFT': 'Microsoft',
        'GOOGL': 'Alphabet',
        'BND': 'Bond ETF',
        'GLD': 'Gold ETF',
        'VTI': 'Total Stock Market',
        'SOL': 'Solana',
        'LINK': 'Chainlink',
    }
    
    def __init__(self, 
                 health_wallets: Dict = None,
                 investment_accounts: Dict = None,
                 transaction_ledger: Dict = None,
                 nft_ledger: Dict = None,
                 record_transaction_func=None,
                 generate_nft_token_func=None,
                 quote_source=None):
        """Initialize with data store references.

        ``quote_source`` takes a list of symbols and returns, per symbol, the
        dated live quote a trade is priced from (``MarketDataService.trade_quotes``).
        Without it no trade is priced and positions keep their last price.
        """
        # NOTE: Use 'if X is None' instead of 'X or {}' to preserve empty dict references
        self.health_wallets = health_wallets if health_wallets is not None else {}
        self.investment_accounts = investment_accounts if investment_accounts is not None else {}
        self.transaction_ledger = transaction_ledger if transaction_ledger is not None else {}
        self.nft_ledger = nft_ledger if nft_ledger is not None else {}
        self.record_transaction = record_transaction_func
        self.generate_nft_token = generate_nft_token_func
        self.quote_source = quote_source
        
        # Portfolio data
        self.positions: Dict[str, Dict[str, Position]] = {}  # customer_id -> position_id -> Position
        self.trades: Dict[str, List[Trade]] = {}  # customer_id -> trades
        self.algo_balances: Dict[str, Dict] = {}  # customer_id -> algo trading balance
        self.cash_balances: Dict[str, float] = {}  # customer_id -> cash available for trading

    def live_quotes(self, symbols: List[str]) -> Dict[str, Dict]:
        """The dated live quote for each symbol, or the reason there is none. Nothing is made up."""
        wanted = []
        for symbol in symbols:
            name = str(symbol or '').strip().upper()
            if name and name not in wanted:
                wanted.append(name)
        found: Dict[str, Dict] = {}
        if wanted and self.quote_source is not None:
            try:
                found = self.quote_source(wanted) or {}
            except Exception:
                found = {}
        quotes = {}
        for name in wanted:
            quote = found.get(name) if isinstance(found, dict) else None
            if not isinstance(quote, dict):
                quote = {'ok': False, 'symbol': name, 'reason': 'no_quote'}
            quotes[name] = quote
        return quotes

    def get_market_price(self, symbol: str) -> Dict:
        """The dated live quote for a symbol. ``price`` is ``None`` when there is none."""
        name = str(symbol or '').strip().upper()
        quote = self.live_quotes([name]).get(name) or {'ok': False, 'symbol': name, 'reason': 'no_quote'}
        market = {
            'symbol': name,
            'name': self.ASSET_NAMES.get(name, name),
            'price': quote.get('price') if quote.get('ok') else None,
            'status': 'live' if quote.get('ok') else 'unavailable',
            'timestamp': datetime.now().isoformat(),
        }
        if quote.get('ok'):
            market.update(quote_stamp(quote))
        else:
            market['reason'] = quote.get('reason') or 'no_quote'
        return market

    def _mark(self, positions: List[Position]) -> None:
        """Mark positions to their live quotes. A position with no live quote keeps the price it has."""
        quotes = self.live_quotes([pos.symbol for pos in positions])
        for pos in positions:
            quote = quotes.get(str(pos.symbol or '').strip().upper()) or {}
            if quote.get('ok'):
                pos.current_price = quote['price']
                pos.price_status = 'live'
                pos.price_source = quote.get('source')
                pos.price_date = quote.get('date')
                pos.last_update = datetime.now().isoformat()
            else:
                pos.price_status = 'held'
            pos.calculate_pnl()
    
    def get_cash_balance(self, customer_id: str) -> float:
        """Get cash balance available for trading"""
        # Cash balance = Health Wallet + Investment Cash + Algo Cash
        wallet_bal = self.health_wallets.get(customer_id, {}).get('balance', 0)
        inv_bal = self.investment_accounts.get(customer_id, {}).get('balance', 0)
        algo_bal = self.algo_balances.get(customer_id, {}).get('available', 0)
        
        # Return combined or just trading cash
        return self.cash_balances.get(customer_id, inv_bal + algo_bal)
    
    def deposit_to_algo(self, customer_id: str, amount: float, source: str = 'investment',
                        debit_source: bool = True,
                        source_balance_after: Optional[float] = None) -> Dict:
        """Deposit funds to algo trading from source account.

        ``debit_source`` is false when the caller settles the investment row
        itself. The tracker often is that row, so a second debit here would
        spend the same money twice. ``source_balance_after`` is the position
        left on that row. A flagged ``balance`` is only the unallocated cash,
        so it is not used as the post-transfer total.
        """
        if not is_finite_number(amount):
            return {'success': False, 'error': 'Amount must be a number'}
        # The books move only after the ledger call returns, so a failed
        # seal does not leave a credit behind. A debiting call holds the
        # source row lock across the check, the seal, and the credit.
        if source == 'investment' and not debit_source:
            book = None
        elif source == 'investment':
            if customer_id not in self.investment_accounts:
                self.investment_accounts[customer_id] = {
                    'balance': 0,
                    'deposits': [],
                    'created_at': datetime.now().isoformat()
                }
            book = self.investment_accounts[customer_id]
        elif source == 'health_wallet':
            if customer_id not in self.health_wallets:
                self.health_wallets[customer_id] = {
                    'balance': 0,
                    'transactions': [],
                    'created_at': datetime.now().isoformat()
                }
            book = self.health_wallets[customer_id]
        else:
            return {'success': False, 'error': f'Invalid source account: {source}'}

        def _perform() -> Dict:
            if source == 'investment' and not debit_source:
                if source_balance_after is not None:
                    source_balance = round(float(source_balance_after), 2)
                else:
                    inv_acc = self.investment_accounts.get(customer_id) or {}
                    source_balance = inv_acc.get('balance', 0)
            elif source == 'investment':
                current_balance = float(book.get('balance', 0) or 0)
                if current_balance < amount:
                    return {
                        'success': False,
                        'error': (
                            f'Insufficient investment balance. '
                            f'Available: ${current_balance:.2f}, Requested: ${amount:.2f}'
                        ),
                    }
                source_balance = current_balance - amount
            else:
                current_balance = float(book.get('balance', 0) or 0)
                if current_balance < amount:
                    return {
                        'success': False,
                        'error': (
                            f'Insufficient wallet balance. '
                            f'Available: ${current_balance:.2f}, Requested: ${amount:.2f}'
                        ),
                    }
                source_balance = current_balance - amount
                if debit_source:
                    # Reserve the wallet before the seal so a concurrent bill
                    # cannot spend the same cash and still leave this credit.
                    book['balance'] = round(current_balance - amount, 2)
                    source_balance = book['balance']

            trade = Trade(
                trade_id=f"TRD-{datetime.now().strftime('%Y%m%d%H%M%S')}-{random.randint(1000, 9999)}",
                customer_id=customer_id,
                symbol='CASH',
                trade_type=TradeType.TRANSFER_IN,
                quantity=amount,
                price=1.0,
                amount=amount,
                portfolio_type=PortfolioType.ALGO_TRADING,
                timestamp=datetime.now().isoformat(),
                source=source,
                destination='algo_trading'
            )

            from services.savings_pipeline_service import algo_credit_lock
            with algo_credit_lock(customer_id):
                if customer_id not in self.algo_balances:
                    self.algo_balances[customer_id] = {
                        'available': 0, 'in_positions': 0, 'total_pnl': 0,
                    }
                bucket = self.algo_balances[customer_id]
                algo_after = round(float(bucket.get('available', 0) or 0) + amount, 2)
                tx = {}
                try:
                    if self.record_transaction:
                        tx = self.record_transaction(
                            customer_id=customer_id,
                            tx_type='algo_trading_deposit',
                            amount=amount,
                            description=f'Transfer ${amount:.2f} from {source} to Algo Trading',
                            metadata={
                                'trade_id': trade.trade_id,
                                'source': source,
                                'source_balance_after': source_balance,
                                'algo_balance_after': algo_after
                            }
                        ) or {}
                        if not isinstance(tx, dict):
                            tx = {}
                except Exception:
                    if source == 'health_wallet' and debit_source and book is not None:
                        book['balance'] = round(
                            float(book.get('balance', 0) or 0) + amount, 2,
                        )
                    raise

                if debit_source and book is not None and source != 'health_wallet':
                    book['balance'] = round(float(book.get('balance', 0) or 0) - amount, 2)
                    source_balance = book['balance']
                elif source == 'health_wallet' and debit_source and book is not None:
                    source_balance = round(float(book.get('balance', 0) or 0), 2)
                live_bucket = self.algo_balances.get(customer_id)
                if not isinstance(live_bucket, dict):
                    live_bucket = bucket
                    self.algo_balances[customer_id] = live_bucket
                live_bucket['available'] = round(
                    float(live_bucket.get('available', 0) or 0) + amount,
                    2,
                )
            trade.nft_token_id = tx.get('nft_token_id')
            trade.ledger_tx_id = tx.get('id')

            if customer_id not in self.trades:
                self.trades[customer_id] = []
            self.trades[customer_id].append(trade)

            return {
                'success': True,
                'trade_id': trade.trade_id,
                'amount': amount,
                'algo_balance': self.algo_balances[customer_id]['available'],
                'source_balance': source_balance,
                'nft_token_id': trade.nft_token_id,
                'ledger_tx_id': trade.ledger_tx_id
            }

        if book is None:
            return _perform()
        from services.savings_pipeline_service import account_book_lock
        with account_book_lock(book):
            return _perform()
    
    def execute_trade(self, customer_id: str, symbol: str, trade_type: TradeType, 
                      amount: float, portfolio_type: PortfolioType = PortfolioType.ALGO_TRADING,
                      bot_id: str = None, strategy: str = None) -> Dict:
        """Execute a buy or sell trade with P&L tracking.

        The trade is priced from a dated live quote. With none it is refused
        and nothing is written.
        """
        if trade_type not in (TradeType.BUY, TradeType.SELL):
            return {'success': False, 'error': 'Invalid trade type'}
        if not is_finite_number(amount):
            return {'success': False, 'error': 'Amount must be a number'}

        # Initialize customer data if needed
        if customer_id not in self.positions:
            self.positions[customer_id] = {}
        if customer_id not in self.trades:
            self.trades[customer_id] = []
        if customer_id not in self.algo_balances:
            self.algo_balances[customer_id] = {'available': 0, 'in_positions': 0, 'total_pnl': 0}

        position_id = f"POS-{customer_id}-{symbol}-{portfolio_type.value}"

        def uncovered() -> Optional[Dict]:
            """Why the books cannot cover this trade, or ``None`` when they can."""
            if trade_type == TradeType.BUY:
                if portfolio_type == PortfolioType.ALGO_TRADING:
                    if self.algo_balances[customer_id]['available'] < amount:
                        return {'success': False, 'error': 'Insufficient algo trading balance'}
                elif self.investment_accounts.get(customer_id, {}).get('balance', 0) < amount:
                    return {'success': False, 'error': 'Insufficient investment balance'}
            elif position_id not in self.positions.get(customer_id, {}):
                return {'success': False, 'error': f'No position found for {symbol}'}
            return None

        # What can be refused without a price is refused before one is read.
        refusal = uncovered()
        if refusal:
            return refusal

        quote = self.live_quotes([symbol]).get(str(symbol or '').strip().upper()) or {}
        if not quote.get('ok'):
            return no_live_price(quote, symbol)
        price = quote['price']
        quantity = amount / price
        market_name = self.ASSET_NAMES.get(str(symbol or '').upper(), symbol)

        # The quote was read with no lock held, so another trade may have
        # moved these books meanwhile. The cover is checked again and the
        # books are changed under the customer's locks, taken in the order a
        # transfer to the algo balance takes them.
        from contextlib import ExitStack
        from services.savings_pipeline_service import account_book_lock, algo_credit_lock
        with ExitStack() as held:
            investment_row = self.investment_accounts.get(customer_id)
            if portfolio_type != PortfolioType.ALGO_TRADING and isinstance(investment_row, dict):
                held.enter_context(account_book_lock(investment_row))
            held.enter_context(algo_credit_lock(customer_id))
            refusal = uncovered()
            if refusal:
                return refusal

            if trade_type == TradeType.BUY:
                if portfolio_type == PortfolioType.ALGO_TRADING:
                    self.algo_balances[customer_id]['available'] -= amount
                    self.algo_balances[customer_id]['in_positions'] += amount
                else:
                    self.investment_accounts[customer_id]['balance'] -= amount
            
                # Create or update position
                if position_id in self.positions[customer_id]:
                    # Average into existing position
                    pos = self.positions[customer_id][position_id]
                    total_cost = pos.cost_basis + amount
                    total_qty = pos.quantity + quantity
                    pos.avg_cost = total_cost / total_qty
                    pos.quantity = total_qty
                    pos.current_price = price
                    pos.last_update = datetime.now().isoformat()
                    pos.calculate_pnl()
                else:
                    # New position
                    pos = Position(
                        position_id=position_id,
                        customer_id=customer_id,
                        symbol=symbol,
                        name=market_name,
                        quantity=quantity,
                        avg_cost=price,
                        current_price=price,
                        portfolio_type=portfolio_type,
                        buy_date=datetime.now().isoformat(),
                        last_update=datetime.now().isoformat(),
                        bot_id=bot_id,
                        strategy=strategy
                    )
                    self.positions[customer_id][position_id] = pos
            
                realized_pnl = 0
                margin_pct = 0
            
            else:
                pos = self.positions[customer_id][position_id]
                if pos.quantity < quantity:
                    return {'success': False, 'error': f'Insufficient quantity. Have {pos.quantity}, need {quantity}'}
            
                # Calculate P&L
                sell_value = quantity * price
                cost_basis = quantity * pos.avg_cost
                realized_pnl = sell_value - cost_basis
                margin_pct = (realized_pnl / cost_basis * 100) if cost_basis > 0 else 0
            
                # Update position
                pos.quantity -= quantity
                pos.realized_pnl += realized_pnl
                pos.current_price = price
                pos.last_update = datetime.now().isoformat()
                pos.calculate_pnl()
            
                # Update balance
                if portfolio_type == PortfolioType.ALGO_TRADING:
                    self.algo_balances[customer_id]['available'] += sell_value
                    self.algo_balances[customer_id]['in_positions'] -= cost_basis
                    self.algo_balances[customer_id]['total_pnl'] += realized_pnl
                else:
                    self.investment_accounts[customer_id]['balance'] = \
                        self.investment_accounts.get(customer_id, {}).get('balance', 0) + sell_value
            
                # Remove position if fully sold
                if pos.quantity <= 0:
                    del self.positions[customer_id][position_id]

        pos.price_status = 'live'
        pos.price_source = quote.get('source')
        pos.price_date = quote.get('date')
        stamp = quote_stamp(quote)
        
        # Record trade
        trade = Trade(
            trade_id=f"TRD-{datetime.now().strftime('%Y%m%d%H%M%S')}-{random.randint(1000, 9999)}",
            customer_id=customer_id,
            symbol=symbol,
            trade_type=trade_type,
            quantity=quantity,
            price=price,
            amount=amount,
            portfolio_type=portfolio_type,
            timestamp=datetime.now().isoformat(),
            realized_pnl=realized_pnl if trade_type == TradeType.SELL else 0,
            margin_pct=margin_pct if trade_type == TradeType.SELL else 0,
            bot_id=bot_id,
            strategy=strategy,
            **stamp,
        )
        
        # Record on ledger
        if self.record_transaction:
            tx = self.record_transaction(
                customer_id=customer_id,
                tx_type=f'{portfolio_type.value}_{trade_type.value}',
                amount=amount,
                description=f'{trade_type.value.upper()} {quantity:.6f} {symbol} @ ${price:.2f}',
                metadata={
                    'trade_id': trade.trade_id,
                    'symbol': symbol,
                    'quantity': quantity,
                    'price': price,
                    'realized_pnl': realized_pnl,
                    'margin_pct': margin_pct,
                    'portfolio_type': portfolio_type.value,
                    'bot_id': bot_id,
                    'strategy': strategy,
                    **stamp,
                }
            )
            trade.nft_token_id = tx.get('nft_token_id')
            trade.ledger_tx_id = tx.get('id')
        
        self.trades[customer_id].append(trade)
        
        return {
            'success': True,
            'trade': trade.to_dict(),
            'price': price,
            **stamp,
            'realized_pnl': realized_pnl,
            'margin_pct': margin_pct,
            'position': self.positions[customer_id].get(position_id).to_dict() if position_id in self.positions.get(customer_id, {}) else None,
            'nft_token_id': trade.nft_token_id
        }
    
    def get_position(self, customer_id: str, symbol: str, portfolio_type: PortfolioType) -> Optional[Dict]:
        """Get a specific position"""
        position_id = f"POS-{customer_id}-{symbol}-{portfolio_type.value}"
        pos = self.positions.get(customer_id, {}).get(position_id)
        if pos:
            self._mark([pos])
            return pos.to_dict()
        return None
    
    def get_all_positions(self, customer_id: str, portfolio_type: PortfolioType = None) -> List[Dict]:
        """Get all positions for a customer"""
        held = [
            pos for pos in self.positions.get(customer_id, {}).values()
            if not portfolio_type or pos.portfolio_type == portfolio_type
        ]
        self._mark(held)
        return [pos.to_dict() for pos in held]
    
    def get_portfolio_summary(self, customer_id: str, 
                               portfolio_type: PortfolioType = PortfolioType.COMBINED) -> PortfolioSummary:
        """Get comprehensive portfolio summary with P&L"""
        
        # Get positions
        positions = self.get_all_positions(customer_id, 
            portfolio_type if portfolio_type != PortfolioType.COMBINED else None)
        
        # Calculate totals
        market_value = sum(p['quantity'] * p['current_price'] for p in positions)
        cost_basis = sum(p['quantity'] * p['avg_cost'] for p in positions)
        unrealized_pnl = market_value - cost_basis
        unrealized_pnl_pct = (unrealized_pnl / cost_basis * 100) if cost_basis > 0 else 0
        
        # Realized P&L from trades
        realized_pnl = sum(t.realized_pnl for t in self.trades.get(customer_id, []))
        
        # Cash balance
        if portfolio_type == PortfolioType.ALGO_TRADING:
            cash = self.algo_balances.get(customer_id, {}).get('available', 0)
        elif portfolio_type == PortfolioType.INVESTMENT:
            cash = self.investment_accounts.get(customer_id, {}).get('balance', 0)
        else:
            cash = (self.algo_balances.get(customer_id, {}).get('available', 0) +
                   self.investment_accounts.get(customer_id, {}).get('balance', 0))
        
        # Position counts
        winning = sum(1 for p in positions if p['unrealized_pnl'] > 0)
        losing = sum(1 for p in positions if p['unrealized_pnl'] < 0)
        
        # Tax tracking
        short_term = sum(p['unrealized_pnl'] for p in positions if p['position_type'] == 'short')
        long_term = sum(p['unrealized_pnl'] for p in positions if p['position_type'] == 'long')
        
        summary = PortfolioSummary(
            customer_id=customer_id,
            portfolio_type=portfolio_type,
            timestamp=datetime.now().isoformat(),
            cash_balance=cash,
            invested_value=cost_basis,
            market_value=market_value,
            total_value=cash + market_value,
            unrealized_pnl=unrealized_pnl,
            unrealized_pnl_pct=unrealized_pnl_pct,
            realized_pnl=realized_pnl,
            total_pnl=unrealized_pnl + realized_pnl,
            total_positions=len(positions),
            winning_positions=winning,
            losing_positions=losing,
            short_term_gains=short_term,
            long_term_gains=long_term
        )
        
        return summary
    
    def get_trade_history(self, customer_id: str, limit: int = 50, 
                          portfolio_type: PortfolioType = None) -> List[Dict]:
        """Get trade history with P&L"""
        trades = self.trades.get(customer_id, [])
        
        if portfolio_type:
            trades = [t for t in trades if t.portfolio_type == portfolio_type]
        
        # Sort by timestamp descending
        trades = sorted(trades, key=lambda t: t.timestamp, reverse=True)
        
        return [t.to_dict() for t in trades[:limit]]
    
    def get_pnl_summary(self, customer_id: str, period: str = 'day') -> Dict:
        """Get P&L summary for a period"""
        now = datetime.now()
        
        if period == 'day':
            start = now - timedelta(days=1)
        elif period == 'week':
            start = now - timedelta(weeks=1)
        elif period == 'month':
            start = now - timedelta(days=30)
        elif period == 'year':
            start = now - timedelta(days=365)
        else:
            start = datetime.min
        
        trades = self.trades.get(customer_id, [])
        period_trades = [t for t in trades if datetime.fromisoformat(t.timestamp) >= start]
        
        buy_volume = sum(t.amount for t in period_trades if t.trade_type == TradeType.BUY)
        sell_volume = sum(t.amount for t in period_trades if t.trade_type == TradeType.SELL)
        realized_pnl = sum(t.realized_pnl for t in period_trades)
        
        return {
            'period': period,
            'start_date': start.isoformat(),
            'end_date': now.isoformat(),
            'total_trades': len(period_trades),
            'buy_volume': buy_volume,
            'sell_volume': sell_volume,
            'realized_pnl': realized_pnl,
            'avg_margin_pct': (sum(t.margin_pct for t in period_trades if t.margin_pct) / 
                              len([t for t in period_trades if t.margin_pct]) 
                              if any(t.margin_pct for t in period_trades) else 0)
        }
    
    def get_algo_portfolio(self, customer_id: str) -> Dict:
        """Get algo trading portfolio as sub-portfolio of investments"""
        algo_positions = self.get_all_positions(customer_id, PortfolioType.ALGO_TRADING)
        algo_summary = self.get_portfolio_summary(customer_id, PortfolioType.ALGO_TRADING)
        algo_trades = self.get_trade_history(customer_id, 20, PortfolioType.ALGO_TRADING)
        
        return {
            'portfolio_type': 'algo_trading',
            'summary': algo_summary.to_dict(),
            'positions': algo_positions,
            'recent_trades': algo_trades,
            'balance': self.algo_balances.get(customer_id, {'available': 0, 'in_positions': 0, 'total_pnl': 0}),
            'is_sub_portfolio_of': 'investment'
        }
    
    def get_unified_portfolio(self, customer_id: str) -> Dict:
        """Get unified view of all portfolios"""
        
        # Investment portfolio
        inv_positions = self.get_all_positions(customer_id, PortfolioType.INVESTMENT)
        inv_summary = self.get_portfolio_summary(customer_id, PortfolioType.INVESTMENT)
        
        # Algo trading as sub-portfolio
        algo_portfolio = self.get_algo_portfolio(customer_id)
        
        # Combined summary
        combined_summary = self.get_portfolio_summary(customer_id, PortfolioType.COMBINED)
        
        # Cash balances
        wallet_balance = self.health_wallets.get(customer_id, {}).get('balance', 0)
        inv_cash = self.investment_accounts.get(customer_id, {}).get('balance', 0)
        algo_cash = self.algo_balances.get(customer_id, {}).get('available', 0)
        
        return {
            'customer_id': customer_id,
            'timestamp': datetime.now().isoformat(),
            'combined_summary': combined_summary.to_dict(),
            'cash_balances': {
                'health_wallet': wallet_balance,
                'investment_cash': inv_cash,
                'algo_trading_cash': algo_cash,
                'total_cash': wallet_balance + inv_cash + algo_cash,
                'available_for_trading': inv_cash + algo_cash
            },
            'portfolios': {
                'investment': {
                    'summary': inv_summary.to_dict(),
                    'positions': inv_positions,
                    'includes_algo_trading': True
                },
                'algo_trading': algo_portfolio
            },
            'pnl_summary': {
                'day': self.get_pnl_summary(customer_id, 'day'),
                'week': self.get_pnl_summary(customer_id, 'week'),
                'month': self.get_pnl_summary(customer_id, 'month')
            }
        }


# Singleton instance
_portfolio_tracker: Optional[PortfolioTrackerService] = None


def get_portfolio_tracker(**kwargs) -> PortfolioTrackerService:
    """Get or create portfolio tracker instance"""
    global _portfolio_tracker
    if _portfolio_tracker is None:
        _portfolio_tracker = PortfolioTrackerService(**kwargs)
    return _portfolio_tracker


def init_portfolio_tracker(health_wallets, investment_accounts, transaction_ledger,
                           nft_ledger, record_transaction_func, generate_nft_token_func,
                           quote_source=None):
    """Initialize portfolio tracker with dependencies"""
    global _portfolio_tracker
    _portfolio_tracker = PortfolioTrackerService(
        health_wallets=health_wallets,
        investment_accounts=investment_accounts,
        transaction_ledger=transaction_ledger,
        nft_ledger=nft_ledger,
        record_transaction_func=record_transaction_func,
        generate_nft_token_func=generate_nft_token_func,
        quote_source=quote_source,
    )
    return _portfolio_tracker
