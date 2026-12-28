"""Crypto and Same-Day Breakout sharing one account in time-share mode. No network, no real orders."""
from decimal import Decimal

import pytest

from pivot.portfolio import Portfolio
from pivot.shadow import ShadowLane
from pivot.shadow_store import ShadowStore
from pivot.tests.test_breakout_engine import ACCOUNT, DAY, breakout_up, entries, rig  # noqa: F401 (fixture)
from pivot.tests.test_crypto_execution import NOW, signal

CRYPTO_POSITION = {'symbol': 'BTC/USD', 'qty': '0.0003', 'qty_available': '0', 'side': 'long'}
CRYPTO_STOP = {'id': 'c1', 'symbol': 'BTC/USD', 'side': 'sell', 'client_order_id': 'cr-' + 'a' * 24 + '-stop', 'status': 'new'}


def crypto_trade(**changes):
    return {'id': 'crypto-1', 'account_ref': ACCOUNT, 'symbol': 'BTC/USD', 'stage': 'open', 'direction': 'long',
            'amount': '15', 'ops': {'stop': {'state': 'attempted', 'payload': {
                'client_order_id': CRYPTO_STOP['client_order_id']}}}, **changes}


@pytest.fixture
def shared(rig, monkeypatch):  # noqa: F811
    monkeypatch.setenv('PIVOT_CAPITAL_MODE', 'time_share')
    rig.crypto = [crypto_trade()]
    portfolio = Portfolio(rig.store)
    portfolio.register('range_reversal', lambda: list(rig.crypto))
    rig.engine.portfolio = portfolio
    rig.broker.foreign_positions = [dict(CRYPTO_POSITION)]
    rig.broker.foreign_orders = [dict(CRYPTO_STOP)]
    return rig


def close_crypto(r):
    r.crypto.clear()
    r.broker.foreign_positions, r.broker.foreign_orders = [], []


def incidents(r):
    return [i['kind'] for i in r.engine.bstore.incidents_for_day(DAY.isoformat())]


def test_crypto_held_overnight_does_not_cost_the_stock_engine_its_day(shared):
    breakout_up(shared)
    shared.at(5, 0)
    shared.at(9, 45)
    assert incidents(shared) == []
    close_crypto(shared)  # the 10:20 handoff
    shared.at(10, 25)
    shared.at(10, 30, 5)
    assert len(entries(shared.broker)) == 1


def test_stock_entry_still_waits_while_crypto_is_held(shared):
    breakout_up(shared)
    shared.at(9, 45)
    shared.at(10, 30, 5)
    assert not shared.broker.sent
    blockers = shared.engine.bstore.decision(f'{DAY}T1030')['outcome']['blockers']
    assert 'crypto_handoff' in blockers and 'account_not_flat' in blockers
    assert incidents(shared) == []


def test_crypto_trade_closing_between_broker_and_ledger_reads_is_not_foreign(shared):
    real = shared.broker.orders

    def orders():
        rows = real()
        shared.crypto.clear()  # the crypto worker records its exit just after our position read
        return rows
    shared.broker.orders = orders
    shared.at(9, 45)
    assert incidents(shared) == []


@pytest.mark.parametrize('change', ['no_trade', 'other_account', 'manual_order', 'other_symbol', 'ledger_down'])
def test_crypto_the_app_cannot_prove_it_owns_is_still_foreign(shared, change):
    if change == 'no_trade':
        shared.crypto.clear()
    elif change == 'other_account':
        shared.crypto[:] = [crypto_trade(account_ref='b' * 64)]
    elif change == 'manual_order':
        shared.broker.foreign_orders[0]['client_order_id'] = 'manual-1'
    elif change == 'other_symbol':
        shared.broker.foreign_positions.append({**CRYPTO_POSITION, 'symbol': 'ETH/USD'})
    else:
        shared.crypto[:] = ['unreadable']
    shared.at(9, 45)
    assert incidents(shared) == ['foreign_exposure']


# ------------------------------------------------------------------ paper lane
def paper(tmp_path, at=NOW):
    quote = {'bp': '94.99', 'ap': '95', 'bs': '1', 'as': '1'}
    return ShadowLane(ShadowStore(tmp_path / 'shadow.sqlite3'), quotes=lambda s: quote,
                      account=lambda: {'equity': '93.41'}, now=lambda: at)


def test_paper_lane_trades_a_real_analyzer_signal(tmp_path, monkeypatch):
    monkeypatch.setenv('PIVOT_CRYPTO_SHADOW', '1')
    analysis = signal('BTC/USD')
    assert analysis['signal_ready'] is True and analysis['current_event']['direction'] == 'long'
    lane = paper(tmp_path)
    lane.manage_crypto({'BTC/USD': analysis})
    trade, = lane.store.active_trades()
    assert trade['live_order'] is False
    assert Decimal(trade['target']) == Decimal(str(analysis['current_event']['target']))


def test_paper_lane_never_replays_a_finished_event(tmp_path, monkeypatch):
    monkeypatch.setenv('PIVOT_CRYPTO_SHADOW', '1')
    analysis, lane = signal('BTC/USD'), paper(tmp_path)
    lane.manage_crypto({'BTC/USD': analysis})
    closed = lane.exit(lane.store.active_trades()[0], reason='stop')
    lane.manage_crypto({'BTC/USD': analysis})
    assert lane.store.active_trades() == []
    assert lane.store.history()[0]['closed_at'] == closed['closed_at']


def test_paper_lane_ignores_short_setups(tmp_path, monkeypatch):
    monkeypatch.setenv('PIVOT_CRYPTO_SHADOW', '1')
    lane = paper(tmp_path)
    lane.manage_crypto({'BTC/USD': signal('BTC/USD', short=True)})
    assert lane.store.active_trades() == []
