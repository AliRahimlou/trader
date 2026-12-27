"""Max-slippage skip and optional close-on-Live-off flatten. Fake brokers only."""
from decimal import Decimal

from pivot import guardrails
from pivot.tests.test_breakout_engine import DAY, FakeBroker, breakout_up, entries, et, rig  # noqa: F401


def test_max_slippage_default_and_zero_disables(monkeypatch):
    monkeypatch.delenv('PIVOT_MAX_SLIPPAGE', raising=False)
    assert guardrails.max_slippage() == Decimal('0.003')
    monkeypatch.setenv('PIVOT_MAX_SLIPPAGE', '0')
    assert guardrails.max_slippage() == 0
    ok, detail = guardrails.check_entry_slippage({'bp': '10', 'ap': '11'}, '10', 'buy')
    assert ok is True and detail['reason'] == 'max_slippage_disabled'


def test_slippage_cap_detects_buy_drift(monkeypatch):
    monkeypatch.setenv('PIVOT_MAX_SLIPPAGE', '0.003')
    ok, detail = guardrails.check_entry_slippage({'bp': '100', 'ap': '100.10'}, '100', 'buy')
    assert ok is True
    ok, detail = guardrails.check_entry_slippage({'bp': '100', 'ap': '101'}, '100', 'buy')
    assert ok is False and detail['reason'] == 'max_slippage'


def test_close_on_live_off_defaults_off(monkeypatch):
    monkeypatch.delenv('PIVOT_CLOSE_ON_LIVE_OFF', raising=False)
    assert guardrails.close_on_live_off() is False
    monkeypatch.setenv('PIVOT_CLOSE_ON_LIVE_OFF', '1')
    assert guardrails.close_on_live_off() is True
    assert 'Optional' in guardrails.describe()['close_on_live_off_note']


def test_breakout_skips_entry_when_quote_drift_exceeds_cap(rig, monkeypatch):
    monkeypatch.setenv('PIVOT_MAX_SLIPPAGE', '0.0001')
    original = rig.broker.quote
    def wide(symbol):
        quote = original(symbol)
        quote['ap'] = str(Decimal(quote['bp']) + Decimal('5'))
        return quote
    rig.broker.quote = wide
    breakout_up(rig)
    rig.at(10, 30, 5)
    assert entries(rig.broker) == []
    decision = rig.engine.bstore.decision(f'{DAY}T1030')
    assert decision['outcome']['result'] == 'blocked'
    assert any('max-slippage' in str(item) or 'quote' in str(item) for item in decision['outcome']['blockers'])


def test_live_off_does_not_flatten_unless_opted_in(rig, monkeypatch):
    monkeypatch.delenv('PIVOT_CLOSE_ON_LIVE_OFF', raising=False)
    breakout_up(rig)
    rig.at(10, 30, 5)
    assert rig.engine.bstore.active_trade()['stage'] == 'holding'
    rig.store.set_control(False)
    rig.at(10, 40)
    assert rig.engine.bstore.active_trade()['stage'] == 'holding'


def test_close_on_live_off_flattens_when_opted_in(rig, monkeypatch):
    monkeypatch.setenv('PIVOT_CLOSE_ON_LIVE_OFF', '1')
    breakout_up(rig)
    rig.at(10, 30, 5)
    trade_id = rig.engine.bstore.active_trade()['id']
    rig.store.set_control(False)
    rig.engine.flatten_for_live_off()
    rig.at(10, 31)
    finished = rig.engine.bstore.trade(trade_id)
    assert finished['stage'] == 'finished'
    assert finished['reason'] == 'live_off_flatten'
    assert rig.broker.held.get('TQQQ', (Decimal('0'), 0))[0] == 0
