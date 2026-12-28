"""Shadow / forward-test lane: live quotes, simulated fills, no broker orders.

Candidate strategies (crypto range reversal, research, TradingView alerts) record
entries, exits, fills, slippage and fees here. Crypto spot fees are 0.25% per side.
This lane never submits live orders and never writes the Live money switch.
"""
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from hashlib import sha256
from hmac import compare_digest, new as hmac_new
import json
import os
import re

from . import capital, feature_flags, guardrails
from .shadow_store import ShadowStore

CRYPTO_FEE = Decimal('0.0025')
EQUITY_FEE = Decimal('0')
SHADOW_SYMBOLS = ('BTC/USD', 'ETH/USD')
WEBHOOK_SECRET_ENV = 'PIVOT_TRADINGVIEW_WEBHOOK_SECRET'
WEBHOOK_HMAC_ENV = 'PIVOT_TRADINGVIEW_HMAC_SECRET'
CRYPTO_SHADOW_ENV = 'PIVOT_CRYPTO_SHADOW'
CRYPTO_MODE_ENV = 'PIVOT_CRYPTO_MODE'
MAX_WEBHOOK_BYTES = 8192
TICKER_ALIASES = {
    'BTCUSD': 'BTC/USD', 'BTC/USD': 'BTC/USD', 'BITSTAMP:BTCUSD': 'BTC/USD',
    'COINBASE:BTCUSD': 'BTC/USD', 'ETHUSD': 'ETH/USD', 'ETH/USD': 'ETH/USD',
    'COINBASE:ETHUSD': 'ETH/USD', 'TQQQ': 'TQQQ', 'SQQQ': 'SQQQ', 'QQQ': 'QQQ',
}


def crypto_shadow_enabled():
    raw = os.environ.get(CRYPTO_SHADOW_ENV)
    if raw is None or str(raw).strip() == '':
        return True
    return str(raw).strip().lower() not in ('0', 'false', 'no', 'off')


def crypto_live_orders_allowed():
    """Live crypto orders need an explicit unpause AND PIVOT_CRYPTO_MODE=live."""
    if feature_flags.crypto_paused() is not False:
        return False
    raw = os.environ.get(CRYPTO_MODE_ENV)
    return isinstance(raw, str) and raw.strip().lower() == 'live'


def _decimal(value):
    result = Decimal(str(value))
    if not result.is_finite() or result <= 0:
        raise ValueError('Invalid shadow amount')
    return result


def _iso(now=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc).isoformat()


def fee_rate(symbol):
    return CRYPTO_FEE if capital.is_crypto_symbol(symbol) else EQUITY_FEE


def canonical_ticker(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('Alert ticker is required')
    key = value.strip().upper().replace(' ', '')
    if key in TICKER_ALIASES:
        return TICKER_ALIASES[key]
    if re.fullmatch(r'[A-Z]{1,10}', key):
        return key
    raise ValueError('Unsupported alert ticker')


def webhook_configured():
    secret = os.environ.get(WEBHOOK_SECRET_ENV)
    hmac_secret = os.environ.get(WEBHOOK_HMAC_ENV)
    return (isinstance(secret, str) and bool(secret.strip())
            or isinstance(hmac_secret, str) and bool(hmac_secret.strip()))


def _header(headers, name):
    if headers is None:
        return None
    if hasattr(headers, 'get'):
        return headers.get(name) or headers.get(name.lower()) or headers.get(name.upper())
    return None


def authenticate_webhook(headers, body, query=None):
    """Accept a shared secret or HMAC. Unconfigured or unmatched requests fail closed."""
    if not webhook_configured():
        return False, 'webhook_unconfigured'
    raw = body if isinstance(body, (bytes, bytearray)) else (
        body.encode() if isinstance(body, str) else b'')
    hmac_secret = os.environ.get(WEBHOOK_HMAC_ENV)
    signature = _header(headers, 'X-Pivot-Signature') or _header(headers, 'X-Signature')
    if isinstance(hmac_secret, str) and hmac_secret.strip() and isinstance(signature, str) and signature.strip():
        expected = hmac_new(hmac_secret.strip().encode(), raw, 'sha256').hexdigest()
        offered = signature.strip().lower().removeprefix('sha256=')
        if compare_digest(expected, offered):
            return True, 'hmac'
        return False, 'hmac_mismatch'
    secret = os.environ.get(WEBHOOK_SECRET_ENV)
    if not (isinstance(secret, str) and secret.strip()):
        return False, 'webhook_unconfigured'
    offered = (_header(headers, 'X-Pivot-Webhook-Secret')
               or _header(headers, 'X-Webhook-Secret'))
    if not offered and isinstance(query, dict):
        offered = query.get('secret')
    if not offered and raw:
        try:
            payload = json.loads(raw.decode() or '{}')
        except (ValueError, UnicodeDecodeError):
            payload = None
        if isinstance(payload, dict):
            offered = payload.get('secret') or payload.get('passphrase')
    if isinstance(offered, str) and compare_digest(secret.strip(), offered.strip()):
        return True, 'shared_secret'
    return False, 'unauthenticated'


class ShadowLane:
    def __init__(self, store, *, quotes=None, account=None, now=None):
        self.store = store if isinstance(store, ShadowStore) else ShadowStore(store)
        self.quotes = quotes
        self.account = account
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.message = 'Shadow lane ready. Simulated fills only; live orders are never sent.'

    def quote(self, symbol):
        if not callable(self.quotes):
            raise ValueError('Shadow quotes are unavailable')
        quote = self.quotes(symbol)
        if not isinstance(quote, dict):
            raise ValueError('Shadow quotes are unavailable')
        return quote

    def _equity(self):
        if not callable(self.account):
            return Decimal('93.41')
        try:
            account = self.account() or {}
            return _decimal(account.get('equity') or account.get('buying_power') or '0')
        except Exception:
            return Decimal('0')

    def record_skip(self, **detail):
        self.store.skip(detail, at=_iso(self.now()))
        return detail

    def enter(self, *, strategy, symbol, side='buy', expected=None, qty=None, notional=None,
              stop=None, target=None, source='shadow', identity=None, extra=None):
        now = self.now()
        symbol = canonical_ticker(symbol) if '/' not in str(symbol) else symbol
        if self.store.active_trades(strategy=strategy, symbol=symbol):
            return self.record_skip(strategy=strategy, symbol=symbol, reason='already_open', source=source)
        try:
            quote = self.quote(symbol)
            live = guardrails.expected_fill(quote, side)
        except Exception:
            return self.record_skip(strategy=strategy, symbol=symbol, reason='quote_unavailable', source=source)
        reference = _decimal(expected) if expected is not None else live
        ok, slip = guardrails.check_entry_slippage(quote, reference, side)
        if not ok:
            return self.record_skip(strategy=strategy, symbol=symbol, source=source, **slip)
        equity = self._equity()
        family = 'range_reversal' if capital.is_crypto_symbol(symbol) else 'breakout'
        budget = capital.engine_budget(family, equity)
        if notional is None:
            notional = budget
        try:
            requested = _decimal(notional)
        except Exception:
            return self.record_skip(strategy=strategy, symbol=symbol, reason='size_unavailable', source=source)
        notional = min(requested, budget) if budget > 0 else requested
        if notional <= 0:
            return self.record_skip(strategy=strategy, symbol=symbol, reason='size_unavailable', source=source)
        if qty is None:
            qty = (notional / live).quantize(Decimal('0.000000001'), rounding=ROUND_DOWN)
        else:
            qty = _decimal(qty)
        if qty <= 0:
            return self.record_skip(strategy=strategy, symbol=symbol, reason='size_unavailable', source=source)
        rate = fee_rate(symbol)
        fee = (qty * live * rate).quantize(Decimal('0.00000001'))
        fill_qty = qty * (1 - rate) if side == 'buy' and capital.is_crypto_symbol(symbol) else qty
        trade_id = identity or sha256(f'{strategy}|{symbol}|{_iso(now)}|{source}'.encode()).hexdigest()[:24]
        trade = {
            'id': trade_id, 'strategy': strategy, 'symbol': symbol, 'side': side, 'stage': 'open',
            'source': source, 'opened_at': _iso(now), 'qty': str(fill_qty), 'gross_qty': str(qty),
            'entry_expected': str(reference), 'entry_quote': str(live),
            'entry_fill': str(live), 'entry_fee': str(fee), 'entry_slippage': slip.get('drift', '0'),
            'notional': str(notional), 'stop': None if stop is None else str(stop),
            'target': None if target is None else str(target), 'fee_rate': str(rate),
            'live_order': False, **(extra or {}),
        }
        self.store.save_trade(trade)
        self.store.event('entry', {'trade_id': trade_id, 'symbol': symbol, 'fill': str(live),
                                   'fee': str(fee), 'strategy': strategy, 'source': source}, at=_iso(now))
        return trade

    def exit(self, trade, *, reason, expected=None):
        now = self.now()
        side = 'sell' if trade.get('side') == 'buy' else 'buy'
        try:
            quote = self.quote(trade['symbol'])
            live = guardrails.expected_fill(quote, side)
        except Exception:
            self.record_skip(strategy=trade['strategy'], symbol=trade['symbol'], reason='exit_quote_unavailable',
                             trade_id=trade['id'])
            return trade
        qty = _decimal(trade['qty'])
        rate = fee_rate(trade['symbol'])
        fee = (qty * live * rate).quantize(Decimal('0.00000001'))
        proceeds = qty * live - fee
        cost = _decimal(trade['gross_qty']) * _decimal(trade['entry_fill']) + _decimal(trade['entry_fee'])
        pnl = proceeds - cost
        reference = _decimal(expected) if expected is not None else live
        try:
            drift = str(guardrails.slippage_fraction(reference, live, side))
        except ValueError:
            drift = '0'
        closed = {**trade, 'stage': 'closed', 'closed_at': _iso(now), 'exit_reason': reason,
                  'exit_expected': str(reference), 'exit_fill': str(live), 'exit_fee': str(fee),
                  'exit_slippage': drift, 'realized_pl': str(pnl), 'live_order': False}
        self.store.save_trade(closed)
        self.store.event('exit', {'trade_id': trade['id'], 'reason': reason, 'fill': str(live),
                                  'fee': str(fee), 'realized_pl': str(pnl)}, at=_iso(now))
        return closed

    def flatten_crypto(self, reason='time_share_handoff'):
        closed = []
        for trade in self.store.active_trades():
            if capital.is_crypto_symbol(trade['symbol']):
                closed.append(self.exit(trade, reason=reason))
        return closed

    def manage_crypto(self, analyses=None):
        """Drive BTC/ETH shadow trades from live range-reversal analyses and quotes."""
        now = self.now()
        if not crypto_shadow_enabled():
            self.message = 'Crypto shadow lane is disabled.'
            return []
        if capital.crypto_must_flatten(now):
            closed = self.flatten_crypto('time_share_handoff')
            self.message = 'Crypto shadow positions flattened before the equity window.'
            return closed
        results = []
        analyses = analyses or {}
        for trade in list(self.store.active_trades(strategy='range_reversal')):
            try:
                quote = self.quote(trade['symbol'])
                bid, _ask = guardrails.quote_prices(quote)
            except Exception:
                continue
            stop = trade.get('stop')
            target = trade.get('target')
            if stop and bid <= _decimal(stop):
                results.append(self.exit(trade, reason='stop', expected=stop))
            elif target and bid >= _decimal(target):
                results.append(self.exit(trade, reason='target', expected=target))
        if not capital.family_may_enter('range_reversal', now):
            self.message = 'Crypto shadow entries wait: equities own the 10:30-15:55 ET window.'
            return results
        for symbol in SHADOW_SYMBOLS:
            analysis = analyses.get(symbol) or {}
            event = analysis.get('current_event') if isinstance(analysis, dict) else None
            if not (isinstance(event, dict) and event.get('direction') == 'long' and analysis.get('signal_ready')):
                continue
            identity = 'shadow-' + str(event.get('event_id') or symbol)
            if self.store.trade(identity):
                continue  # One paper trade per setup: a finished one is never reopened or overwritten.
            trade = self.enter(strategy='range_reversal', symbol=symbol, expected=event.get('entry'),
                               stop=event.get('stop'), target=event.get('target'), source='crypto_shadow',
                               identity=identity)
            results.append(trade)
        self.message = 'Crypto shadow lane watching BTC/USD and ETH/USD. No live crypto orders.'
        return results

    def ingest_webhook(self, payload):
        if not isinstance(payload, dict):
            raise ValueError('Webhook payload must be a JSON object')
        action = str(payload.get('action') or payload.get('side') or payload.get('order') or '').strip().lower()
        ticker = payload.get('ticker') or payload.get('symbol') or payload.get('pair')
        symbol = canonical_ticker(ticker)
        strategy = str(payload.get('strategy') or payload.get('strategy_id') or 'tradingview')[:80]
        price = payload.get('price') or payload.get('close') or payload.get('expected')
        if action in ('buy', 'long', 'enter', 'entry'):
            return self.enter(strategy=strategy, symbol=symbol, side='buy', expected=price,
                              source='tradingview', extra={'alert': {k: payload[k] for k in payload
                                                                    if k not in ('secret', 'passphrase')}})
        if action in ('sell', 'close', 'exit', 'flat'):
            open_trades = [row for row in self.store.active_trades(strategy=strategy) if row['symbol'] == symbol]
            if not open_trades:
                open_trades = [row for row in self.store.active_trades() if row['symbol'] == symbol]
            if not open_trades:
                return self.record_skip(strategy=strategy, symbol=symbol, reason='no_open_shadow_trade',
                                        source='tradingview')
            return self.exit(open_trades[0], reason='webhook_exit', expected=price)
        raise ValueError('Webhook action must be buy/long or sell/close')

    def performance(self):
        closed = [row for row in self.store.history(200) if row.get('stage') == 'closed']
        pnl = sum((_decimal_or_zero(row.get('realized_pl')) for row in closed), Decimal('0'))
        fees = sum((_decimal_or_zero(row.get('entry_fee')) + _decimal_or_zero(row.get('exit_fee'))
                    for row in closed), Decimal('0'))
        wins = sum(1 for row in closed if _decimal_or_zero(row.get('realized_pl')) > 0)
        return {'closed_trades': len(closed), 'wins': wins, 'net_pnl': str(pnl), 'fees': str(fees),
                'open_trades': len(self.store.active_trades())}

    def snapshot(self, limit=50):
        return {
            'lane': 'shadow',
            'live_orders': False,
            'crypto_shadow': crypto_shadow_enabled(),
            'crypto_live_orders_allowed': crypto_live_orders_allowed(),
            'message': self.message,
            'capital': capital.describe(self.now()),
            'guardrails': guardrails.describe(),
            'webhook_configured': webhook_configured(),
            'open_trades': self.store.active_trades(),
            'trades': self.store.history(limit),
            'skips': self.store.skips(limit),
            'events': self.store.events(limit),
            'performance': self.performance(),
            'fee_model': {'crypto_spot_per_side': str(CRYPTO_FEE), 'equity_per_side': str(EQUITY_FEE)},
            'comparison_note': ('Forward-test shadow results for comparison against backtests. '
                                'Fills are simulated from live quotes; no broker orders are sent.'),
        }


def _decimal_or_zero(value):
    try:
        result = Decimal(str(value or '0'))
        return result if result.is_finite() else Decimal('0')
    except Exception:
        return Decimal('0')
