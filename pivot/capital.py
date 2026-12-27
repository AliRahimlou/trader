"""Dual-asset capital coordination: time-share (default) and budget-split.

Equities (Same-Day Breakout) keep priority during the US equity window.
Crypto may use capital overnight and on weekends in time-share mode, and must
flatten before the 10:30 ET equity window so the breakout engine is not starved.
Budget-split mode assigns explicit percentages so both engines can run together.

This module never places orders and never writes the Live money switch.
"""
from datetime import datetime, time, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo
import os

NY = ZoneInfo('America/New_York')
EQUITY_WINDOW_START = time(10, 30)
EQUITY_WINDOW_END = time(15, 55)
CRYPTO_HANDOFF = time(10, 20)  # Flatten crypto before the equity window opens.
MODE_ENV = 'PIVOT_CAPITAL_MODE'
EQUITY_PCT_ENV = 'PIVOT_EQUITY_BUDGET_PCT'
CRYPTO_PCT_ENV = 'PIVOT_CRYPTO_BUDGET_PCT'
TIME_SHARE = 'time_share'
BUDGET_SPLIT = 'budget_split'
DEFAULT_EQUITY_PCT = Decimal('70')
DEFAULT_CRYPTO_PCT = Decimal('30')
CRYPTO_SYMBOLS = frozenset({'BTC/USD', 'ETH/USD', 'BTCUSD', 'ETHUSD'})


def _decimal(value):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError('Invalid capital amount') from None
    if not result.is_finite():
        raise ValueError('Invalid capital amount')
    return result


def _pct(name, default):
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == '':
        return default
    try:
        value = _decimal(str(raw).strip())
    except ValueError:
        return default
    if value < 0 or value > 100:
        return default
    return value


def capital_mode():
    raw = os.environ.get(MODE_ENV)
    if not isinstance(raw, str):
        return TIME_SHARE
    value = raw.strip().lower().replace('-', '_')
    return BUDGET_SPLIT if value == BUDGET_SPLIT else TIME_SHARE


def budget_percentages():
    equity = _pct(EQUITY_PCT_ENV, DEFAULT_EQUITY_PCT)
    crypto = _pct(CRYPTO_PCT_ENV, DEFAULT_CRYPTO_PCT)
    total = equity + crypto
    if total <= 0:
        return DEFAULT_EQUITY_PCT, DEFAULT_CRYPTO_PCT
    if total > 100:
        scale = Decimal('100') / total
        equity, crypto = equity * scale, crypto * scale
    return equity, crypto


def _ny(now):
    if now is None:
        now = datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(NY)


def is_weekend(now=None):
    return _ny(now).weekday() >= 5


def equity_priority_window(now=None):
    """Weekday 10:30–15:55 ET: Same-Day Breakout owns the account in time-share mode."""
    local = _ny(now)
    if local.weekday() >= 5:
        return False
    clock = local.time()
    return EQUITY_WINDOW_START <= clock < EQUITY_WINDOW_END


def crypto_handoff_window(now=None):
    """Weekday 10:20–10:30 ET: crypto must be flat so equities can enter at 10:30."""
    local = _ny(now)
    if local.weekday() >= 5:
        return False
    clock = local.time()
    return CRYPTO_HANDOFF <= clock < EQUITY_WINDOW_START


def crypto_must_flatten(now=None, mode=None):
    mode = capital_mode() if mode is None else mode
    if mode != TIME_SHARE:
        return False
    return equity_priority_window(now) or crypto_handoff_window(now)


def family_may_enter(family, now=None, mode=None):
    mode = capital_mode() if mode is None else mode
    if family in ('breakout', 'socrates'):
        if mode == BUDGET_SPLIT:
            return budget_percentages()[0] > 0
        return True
    if family == 'range_reversal':
        if mode == BUDGET_SPLIT:
            return budget_percentages()[1] > 0
        return not crypto_must_flatten(now, mode)
    return False


def engine_budget(family, equity, mode=None):
    """Dollar cap for one engine. Time-share gives the active window the full equity."""
    equity = max(Decimal('0'), _decimal(equity))
    mode = capital_mode() if mode is None else mode
    if mode != BUDGET_SPLIT:
        return equity
    equity_pct, crypto_pct = budget_percentages()
    pct = equity_pct if family in ('breakout', 'socrates') else crypto_pct if family == 'range_reversal' else Decimal('0')
    return (equity * pct / Decimal('100')).quantize(Decimal('0.01'))


def describe(now=None):
    mode = capital_mode()
    equity_pct, crypto_pct = budget_percentages()
    return {
        'mode': mode,
        'equity_window': '10:30-15:55 America/New_York',
        'crypto_handoff': '10:20 America/New_York',
        'equity_priority': equity_priority_window(now),
        'crypto_may_enter': family_may_enter('range_reversal', now, mode),
        'crypto_must_flatten': crypto_must_flatten(now, mode),
        'equity_budget_pct': str(equity_pct),
        'crypto_budget_pct': str(crypto_pct),
        'weekend': is_weekend(now),
    }


def is_crypto_symbol(symbol):
    if not isinstance(symbol, str):
        return False
    return symbol.replace('/', '') in {'BTCUSD', 'ETHUSD'} or symbol in CRYPTO_SYMBOLS
