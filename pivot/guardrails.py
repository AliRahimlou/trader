"""Execution guardrails: max-slippage skip and optional close-on-Live-off flatten.

Both settings are read from the environment at call time. Close-on-stop is off
unless the owner explicitly opts in. Neither setting writes the Live switch.
"""
from decimal import Decimal, InvalidOperation
import os

MAX_SLIPPAGE_ENV = 'PIVOT_MAX_SLIPPAGE'
CLOSE_ON_LIVE_OFF_ENV = 'PIVOT_CLOSE_ON_LIVE_OFF'
DEFAULT_MAX_SLIPPAGE = Decimal('0.003')  # 0.30% quote/expected-fill drift
_ON = ('1', 'true', 'yes', 'on')


def _decimal(value):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError('Invalid slippage amount') from None
    if not result.is_finite():
        raise ValueError('Invalid slippage amount')
    return result


def max_slippage():
    """Fractional cap. Unrecognized or negative values keep the default; 0 disables."""
    raw = os.environ.get(MAX_SLIPPAGE_ENV)
    if raw is None or str(raw).strip() == '':
        return DEFAULT_MAX_SLIPPAGE
    try:
        value = _decimal(str(raw).strip())
    except ValueError:
        return DEFAULT_MAX_SLIPPAGE
    if value < 0:
        return DEFAULT_MAX_SLIPPAGE
    return value


def close_on_live_off():
    """Off unless the owner explicitly opts in. Documented as an optional flatten."""
    raw = os.environ.get(CLOSE_ON_LIVE_OFF_ENV)
    return isinstance(raw, str) and raw.strip().lower() in _ON


def quote_prices(quote):
    bid = _decimal(quote.get('bp', quote.get('bid')))
    ask = _decimal(quote.get('ap', quote.get('ask')))
    if bid <= 0 or ask <= 0 or bid > ask:
        raise ValueError('Quote is not executable')
    return bid, ask


def expected_fill(quote, side):
    bid, ask = quote_prices(quote)
    return ask if side == 'buy' else bid


def slippage_fraction(expected, live, side):
    expected, live = _decimal(expected), _decimal(live)
    if expected <= 0 or live <= 0:
        raise ValueError('Slippage prices must be positive')
    if side == 'buy':
        return (live - expected) / expected
    return (expected - live) / expected


def exceeds_max_slippage(expected, live, side, cap=None):
    cap = max_slippage() if cap is None else _decimal(cap)
    if cap == 0:
        return False
    return slippage_fraction(expected, live, side) > cap


def check_entry_slippage(quote, expected, side, cap=None):
    """Return (ok, detail). A missing or stale quote fails closed when the cap is on."""
    cap = max_slippage() if cap is None else _decimal(cap)
    if cap == 0:
        return True, {'skipped': False, 'cap': '0', 'reason': 'max_slippage_disabled'}
    try:
        live = expected_fill(quote, side)
        drift = slippage_fraction(expected, live, side)
    except (ValueError, KeyError, TypeError, AttributeError):
        return False, {'skipped': True, 'cap': str(cap), 'reason': 'quote_unavailable'}
    detail = {'skipped': drift > cap, 'cap': str(cap), 'expected': str(_decimal(expected)),
              'live': str(live), 'drift': str(drift), 'side': side,
              'reason': 'max_slippage' if drift > cap else 'within_cap'}
    return drift <= cap, detail


def describe():
    return {
        'max_slippage': str(max_slippage()),
        'close_on_live_off': close_on_live_off(),
        'close_on_live_off_default': False,
        'close_on_live_off_note': (
            'Optional. Off unless PIVOT_CLOSE_ON_LIVE_OFF=1. When enabled, turning Live '
            'money Off flattens open positions. Existing 15:55 ET breakout exits still run '
            'when the setting is off.'
        ),
    }
