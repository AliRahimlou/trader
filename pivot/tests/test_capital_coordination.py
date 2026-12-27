"""Time-share and budget-split capital coordination. No network or live orders."""
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from pivot import capital
from pivot.portfolio import Portfolio
from pivot.store import Store

ET = ZoneInfo('America/New_York')


def ny(year, month, day, hour, minute):
    return datetime(year, month, day, hour, minute, tzinfo=ET)


def test_default_mode_is_time_share(monkeypatch):
    monkeypatch.delenv('PIVOT_CAPITAL_MODE', raising=False)
    assert capital.capital_mode() == 'time_share'
    snap = capital.describe(ny(2026, 4, 15, 11, 0))
    assert snap['mode'] == 'time_share' and snap['equity_priority'] is True
    assert snap['crypto_may_enter'] is False and snap['crypto_must_flatten'] is True


def test_time_share_gives_crypto_nights_and_weekends(monkeypatch):
    monkeypatch.setenv('PIVOT_CAPITAL_MODE', 'time_share')
    overnight = ny(2026, 4, 15, 21, 0)
    weekend = ny(2026, 4, 18, 12, 0)  # Saturday
    handoff = ny(2026, 4, 15, 10, 25)
    equity = ny(2026, 4, 15, 10, 30)
    after = ny(2026, 4, 15, 15, 55)
    assert capital.family_may_enter('range_reversal', overnight) is True
    assert capital.family_may_enter('range_reversal', weekend) is True
    assert capital.crypto_must_flatten(handoff) is True
    assert capital.family_may_enter('range_reversal', handoff) is False
    assert capital.family_may_enter('range_reversal', equity) is False
    assert capital.family_may_enter('breakout', equity) is True
    assert capital.family_may_enter('range_reversal', after) is True
    assert capital.crypto_must_flatten(after) is False


def test_budget_split_allows_concurrent_engines_with_caps(monkeypatch):
    monkeypatch.setenv('PIVOT_CAPITAL_MODE', 'budget_split')
    monkeypatch.setenv('PIVOT_EQUITY_BUDGET_PCT', '70')
    monkeypatch.setenv('PIVOT_CRYPTO_BUDGET_PCT', '30')
    noon = ny(2026, 4, 15, 12, 0)
    assert capital.family_may_enter('breakout', noon) is True
    assert capital.family_may_enter('range_reversal', noon) is True
    assert capital.crypto_must_flatten(noon) is False
    assert capital.engine_budget('breakout', '93.41') == Decimal('65.39')
    assert capital.engine_budget('range_reversal', '93.41') == Decimal('28.02')


def test_engine_available_respects_split_and_time_share(tmp_path, monkeypatch):
    store = Store(tmp_path / 'state.db')
    portfolio = Portfolio(store)
    portfolio.register('range_reversal', lambda: [])
    monkeypatch.setenv('PIVOT_CAPITAL_MODE', 'budget_split')
    monkeypatch.setenv('PIVOT_EQUITY_BUDGET_PCT', '60')
    monkeypatch.setenv('PIVOT_CRYPTO_BUDGET_PCT', '40')
    with portfolio.admit():
        assert portfolio.engine_available('breakout', 'acct', '93.41', '93.41') == '56.05'
        assert portfolio.engine_available('range_reversal', 'acct', '93.41', '93.41') == '37.36'
    monkeypatch.setenv('PIVOT_CAPITAL_MODE', 'time_share')
    with portfolio.admit():
        # Wall-clock independent: pass buying power through; flatten gate is family_may_enter.
        shared = portfolio.available('acct', '93.41')
        assert shared == '93.41'


def test_small_account_time_share_does_not_split_the_full_equity(monkeypatch):
    monkeypatch.setenv('PIVOT_CAPITAL_MODE', 'time_share')
    assert capital.engine_budget('breakout', '93.41') == Decimal('93.41')
    assert capital.engine_budget('range_reversal', '93.41') == Decimal('93.41')
