"""Same-Day Breakout engine against an in-memory broker. No network, no real orders."""
from copy import deepcopy
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN

import pytest

from pivot import breakout as sig
from pivot.breakout import ET, Bar5
from pivot.breakout_engine import BreakoutEngine, DepositTracker, goal_view
from pivot.broker import BrokerRejected
from pivot.deployment import DeploymentHold
from pivot.feeds import FeedError
from pivot.policy import POLICY_VERSION
from pivot.store import Store

DAY = date(2026, 4, 15)  # a Wednesday, full session
ACCOUNT = 'a' * 64


def et(hour, minute, second=0, day=DAY):
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=ET)


def index(hm):
    return sig.START_KEYS.index(hm)


class FakeBroker:
    """In-memory exchange for TQQQ/SQQQ. Market orders fill at ``prices``; stops rest and hold shares."""

    def __init__(self):
        self.at = et(9, 0)
        self.cash = Decimal('1000.00')
        self.last_equity = Decimal('1000.00')
        self.prices = {'TQQQ': Decimal('50.00'), 'SQQQ': Decimal('20.00')}
        self.held = {}          # symbol -> (qty, avg price)
        self.foreign_positions = []
        self.foreign_orders = []
        self.book = {}
        self.sent, self.canceled = [], []
        self.entry_mode = 'filled'      # filled | partial | pending | lost_unseen | lost_accepted | reject
        self.exit_reject = 0            # number of sell market orders to reject
        self.cancel_mode = 'immediate'  # immediate | slow
        self.on_submit = None
        self.account_overrides = {}
        self.fail_reads = False
        self.asset_overrides = {}

    # reads
    def equity(self):
        return self.cash + sum(q * self.prices[s] for s, (q, _) in self.held.items())

    def account(self):
        if self.fail_reads:
            raise FeedError('alpaca: connection unavailable')
        equity = self.equity()
        return {'account_ref': ACCOUNT, 'mode': 'live', 'status': 'ACTIVE', 'equity': str(equity),
                'last_equity': str(self.last_equity), 'cash': str(self.cash), 'buying_power': str(self.cash),
                'trading_blocked': False, 'account_blocked': False, 'trade_suspended_by_user': False,
                'multiplier': '1', 'daytrade_count': 0, 'pattern_day_trader': False, **self.account_overrides}

    def _reserved(self, symbol):
        return sum(Decimal(o['qty']) - Decimal(o['filled_qty']) for o in self.book.values()
                   if o['symbol'] == symbol and o['side'] == 'sell' and o['status'] in ('new', 'accepted', 'partially_filled', 'pending_cancel'))

    def positions(self):
        if self.fail_reads:
            raise FeedError('alpaca: connection unavailable')
        rows = [{'symbol': s, 'qty': str(q), 'qty_available': str(q - self._reserved(s)), 'side': 'long',
                 'avg_entry_price': str(p), 'current_price': str(self.prices[s]), 'market_value': str(q * self.prices[s]),
                 'unrealized_pl': str(q * (self.prices[s] - p)), 'unrealized_plpc': '0'} for s, (q, p) in self.held.items() if q > 0]
        return rows + deepcopy(self.foreign_positions)

    def orders(self):
        if self.fail_reads:
            raise FeedError('alpaca: connection unavailable')
        return [deepcopy(o) for o in self.book.values() if o['status'] not in ('filled', 'canceled', 'expired', 'rejected')] + deepcopy(self.foreign_orders)

    def clock(self):
        local = self.at.astimezone(ET)
        opens, closes = local.replace(hour=9, minute=30, second=0, microsecond=0), local.replace(hour=16, minute=0, second=0, microsecond=0)
        is_open = local.weekday() < 5 and opens <= local < closes
        next_open = opens if local < opens else opens + timedelta(days=1 if local.weekday() < 4 else 3)
        next_close = closes if local < closes else closes + timedelta(days=1 if local.weekday() < 4 else 3)
        return {'timestamp': self.at.isoformat(), 'is_open': is_open, 'next_open': next_open.isoformat(), 'next_close': next_close.isoformat()}

    def asset(self, symbol):
        return {'symbol': symbol, 'status': 'active', 'tradable': True, 'fractionable': True, **self.asset_overrides}

    def quote(self, symbol):
        price = self.prices[symbol]
        half = Decimal('0.01')
        return {'symbol': symbol, 't': self.at.isoformat(), 'bp': str(price - half), 'ap': str(price + half),
                'bs': 100, 'as': 100}

    def lookup(self, client_id):
        order = self.book.get(client_id)
        if order and order['status'] == 'pending_cancel':
            order['status'] = 'canceled'
            return deepcopy({**order, 'status': 'pending_cancel'})
        return deepcopy(order)

    # fills
    def _fill(self, order, qty, price):
        qty, symbol = Decimal(qty), order['symbol']
        held, avg = self.held.get(symbol, (Decimal('0'), Decimal('0')))
        if order['side'] == 'buy':
            self.cash -= qty * price
            new = held + qty
            self.held[symbol] = (new, ((held * avg) + qty * price) / new)
        else:
            self.cash += qty * price
            self.held[symbol] = (held - qty, avg)
        total = Decimal(order['filled_qty']) + qty
        order['filled_qty'] = str(total)
        order['filled_avg_price'] = str(price)
        order['filled_at'] = self.at.isoformat()
        whole = Decimal(order['qty']) if order.get('qty') is not None else Decimal(order['_qty'])
        order['status'] = 'filled' if total >= whole else 'partially_filled'

    def trigger_stop(self, client_id, price=None):
        order = self.book[client_id]
        price = Decimal(price or order['stop_price'])
        self.prices[order['symbol']] = price
        self._fill(order, Decimal(order['qty']) - Decimal(order['filled_qty']), price)

    def submit(self, payload):
        if self.on_submit:
            self.on_submit(payload)
        self.sent.append(deepcopy(payload))
        cid, symbol = payload['client_order_id'], payload['symbol']
        entry = cid.endswith('-entry')
        if entry and self.entry_mode == 'reject':
            raise BrokerRejected('Broker rejected the order (HTTP 403)', status=403, code=40310000)
        if entry and self.entry_mode == 'lost_unseen':
            raise FeedError('Broker response uncertain')
        if payload['side'] == 'sell' and payload['type'] == 'market' and self.exit_reject:
            self.exit_reject -= 1
            raise BrokerRejected('Broker rejected the order (HTTP 422)', status=422)
        if payload['side'] == 'sell':
            held = self.held.get(symbol, (Decimal('0'), 0))[0] - self._reserved(symbol)
            if Decimal(payload['qty']) > held:
                raise BrokerRejected('insufficient qty available for order (held for orders)', status=403, code=40310000)
        price = self.prices[symbol]
        order = {**payload, 'id': 'id-' + cid, 'status': 'new', 'filled_qty': '0', 'filled_avg_price': None,
                 'order_class': 'simple', 'filled_at': None}
        if 'notional' in payload:
            order['qty'] = None
            order['_qty'] = str((Decimal(payload['notional']) / price).quantize(Decimal('.000000001'), rounding=ROUND_DOWN))
        self.book[cid] = order
        if payload['type'] == 'market':
            qty = Decimal(order['qty'] or order['_qty'])
            if entry and self.entry_mode == 'partial':
                self._fill(order, (qty / 2).quantize(Decimal('.000000001')), price)
            elif entry and self.entry_mode == 'pending':
                pass
            else:
                self._fill(order, qty, price)
        if entry and self.entry_mode == 'lost_accepted':
            raise FeedError('Broker response uncertain')
        return self._public(order)

    @staticmethod
    def _public(order):
        return {k: v for k, v in deepcopy(order).items() if not k.startswith('_')}

    def cancel(self, order_id):
        self.canceled.append(order_id)
        order = next(o for o in self.book.values() if o['id'] == order_id)
        if order['status'] in ('filled', 'canceled'):
            return
        order['status'] = 'pending_cancel' if self.cancel_mode == 'slow' else 'canceled'


class FakeBars:
    """Calendar and QQQ bars: 20 prior flat sessions (sigma 0.4%, prev close 100) and a scripted today."""

    def __init__(self, broker):
        self.broker = broker
        self.today = [100.0] * 78
        self.missing = set()
        self.fail = False
        self.half_days = set()
        self.calls = 0

    def calendar(self, start, end):
        cal, day = {}, start.astimezone(ET).date()
        while day <= end.astimezone(ET).date():
            if day.weekday() < 5:
                close = 13 if day in self.half_days else 16
                cal[day.isoformat()] = {'open': datetime(day.year, day.month, day.day, 9, 30, tzinfo=ET),
                                        'close': datetime(day.year, day.month, day.day, close, 0, tzinfo=ET)}
            day += timedelta(days=1)
        return cal

    def bars(self, start, end, calendar, feed):
        self.calls += 1
        if self.fail:
            raise FeedError('stocks: connection unavailable')
        output = []
        for day, row in calendar.items():
            d = date.fromisoformat(day)
            if d == self.broker.at.astimezone(ET).date():
                o = 100.0
                for k, (hm, c) in enumerate(zip(sig.START_KEYS, self.today)):
                    bar = Bar5(datetime(d.year, d.month, d.day, hm // 100, hm % 100, tzinfo=ET), o,
                               max(o, c) + 0.01, min(o, c) - 0.01, c, 1000.0)
                    o = c
                    if bar.end <= end and k not in self.missing:
                        output.append(bar)
            else:
                for hm in sig.START_KEYS:
                    if datetime(d.year, d.month, d.day, hm // 100, hm % 100, tzinfo=ET) >= row['close']:
                        continue
                    c = 100.4 if hm != 1555 and not (row['close'].hour == 13 and hm == 1255) else 100.0
                    output.append(Bar5(datetime(d.year, d.month, d.day, hm // 100, hm % 100, tzinfo=ET), 100.0, 100.41, 99.99, c, 1000.0))
        return [b for b in output if start <= b.start and b.end <= end]


class Gate:
    def __init__(self):
        self.hold = False

    @contextmanager
    def admit(self):
        if self.hold:
            raise DeploymentHold()
        yield


@pytest.fixture
def rig(tmp_path):
    broker = FakeBroker()
    store = Store(tmp_path / 'audit.sqlite3')
    store.set_control(True, POLICY_VERSION, ACCOUNT)
    bars = FakeBars(broker)
    engine = BreakoutEngine(broker, store, bars, now=lambda: broker.at,
                            config={'schedule': 'reference', 'shorts_enabled': True, 'live_feed': 'iex', 'history_feed': 'sip'})
    engine.entry_gate = Gate()

    class Rig:
        pass
    r = Rig()
    r.broker, r.store, r.bars, r.engine, r.path = broker, store, bars, engine, tmp_path / 'audit.sqlite3'

    def at(hour, minute, second=0, day=DAY):
        broker.at = et(hour, minute, second, day)
        engine.tick()
        return engine
    r.at = at

    def restart():
        r.engine = BreakoutEngine(broker, store, bars, now=lambda: broker.at, config=dict(engine.config))
        r.engine.entry_gate = Gate()
        return r.engine
    r.restart = restart
    r.at = lambda hour, minute, second=0, day=DAY: (setattr(broker, 'at', et(hour, minute, second, day)), r.engine.tick(), r.engine)[2]
    return r


def breakout_up(r, hm=1025):
    r.bars.today[index(hm)] = 100.6
    for k in range(index(hm) + 1, 78):
        r.bars.today[k] = 100.6


def fade(r, hm):
    for k in range(index(hm), 78):
        r.bars.today[k] = 100.0


def entries(broker):
    return [p for p in broker.sent if p['client_order_id'].endswith('-entry')]


def market_sells(broker):
    return [p for p in broker.sent if p['side'] == 'sell' and p['type'] == 'market']


def stops(broker):
    return [p for p in broker.sent if p['type'] == 'stop']


# ------------------------------------------------------------------ normal day
def test_normal_day_entry_stop_exit_and_durable_decision_before_order(rig):
    seen = []
    rig.broker.on_submit = lambda payload: seen.append(
        (payload['client_order_id'], rig.engine.bstore.decision(f'{DAY}T1030')))
    breakout_up(rig)
    rig.at(9, 45)
    rig.at(10, 30, 5)
    entry = entries(rig.broker)
    assert len(entry) == 1
    assert entry[0] == {'symbol': 'TQQQ', 'side': 'buy', 'type': 'market', 'time_in_force': 'day', 'extended_hours': False,
                        'notional': '999.95', 'client_order_id': f'sdb-{DAY}T1030-L-entry'}
    decision = seen[0][1]
    assert decision is not None and decision['action'] == 'enter_long', 'decision saved before the POST'
    assert decision['ub'] == pytest.approx(100.4) and decision['close'] == 100.6 and decision['live'] is True
    trade = rig.engine.bstore.active_trade()
    assert trade['stage'] == 'holding' and trade['symbol'] == 'TQQQ'
    stop = stops(rig.broker)[0]
    assert stop['stop_price'] == '46.00' and Decimal(stop['qty']) == Decimal(trade['filled_qty']) and stop['side'] == 'sell'
    assert rig.engine.phase() == 'holding'
    # 11:30 the breakout fades: stop canceled first, then the whole position is sold.
    fade(rig, 1125)
    rig.broker.prices['TQQQ'] = Decimal('51.00')
    rig.at(11, 30, 5)
    assert rig.broker.canceled == ['id-' + stop['client_order_id']]
    sell = market_sells(rig.broker)
    assert len(sell) == 1 and Decimal(sell[0]['qty']) == Decimal(trade['filled_qty'])
    finished = rig.engine.bstore.trade(trade['id'])
    assert finished['stage'] == 'finished' and finished['reason'] == 'signal_exit'
    assert Decimal(finished['realized_pl']) == (Decimal('51') - Decimal('50')) * Decimal(trade['filled_qty'])
    assert rig.engine.phase() == 'idle' and rig.broker.held['TQQQ'][0] == 0
    decisions = rig.engine.bstore.decisions_for_day(DAY.isoformat())
    assert [d['action'] for d in decisions] == ['enter_long', 'exit']
    assert decisions[0]['outcome']['result'] == 'submitted'


def test_same_day_re_entry_uses_fresh_buying_power(rig):
    breakout_up(rig)
    rig.at(10, 30, 5)
    rig.broker.prices['TQQQ'] = Decimal('52.00')
    fade(rig, 1125)
    rig.at(11, 30, 5)
    breakout_up(rig, 1225)
    rig.at(12, 30, 5)
    sent = entries(rig.broker)
    assert [p['client_order_id'] for p in sent] == [f'sdb-{DAY}T1030-L-entry', f'sdb-{DAY}T1230-L-entry']
    first_qty = Decimal(rig.engine.bstore.trade(f'sdb-{DAY}T1030-L')['filled_qty'])
    assert Decimal(sent[1]['notional']) == (Decimal('1000') + first_qty * 2 - Decimal('0.05')).quantize(Decimal('0.01'), rounding=ROUND_DOWN)
    assert rig.engine.bstore.active_trade()['id'] == f'sdb-{DAY}T1230-L'


def test_holding_signal_keeps_position_without_new_orders(rig):
    breakout_up(rig)
    rig.at(10, 30, 5)
    sent = len(rig.broker.sent)
    rig.at(11, 30, 5)  # still above the band: hold
    assert len(rig.broker.sent) == sent
    assert rig.engine.bstore.decision(f'{DAY}T1130')['action'] == 'hold'


# ------------------------------------------------------------------ 15:55 flatten and overnight
def test_1555_flatten_runs_without_market_data_and_ends_the_day(rig):
    breakout_up(rig)
    rig.at(10, 30, 5)
    rig.bars.fail = True  # the signal path is broken; the flatten must not care
    rig.at(15, 54, 50)
    assert not market_sells(rig.broker)
    rig.at(15, 55, 1)
    assert len(market_sells(rig.broker)) == 1
    trade = rig.engine.bstore.trade(f'sdb-{DAY}T1030-L')
    assert trade['stage'] == 'finished' and trade['reason'] == 'flatten_1555'
    assert rig.engine.phase() == 'done_for_day'


def test_restart_between_1555_and_close_flattens_immediately(rig):
    breakout_up(rig)
    rig.at(10, 30, 5)
    rig.restart()
    rig.at(15, 57)
    assert rig.engine.bstore.trade(f'sdb-{DAY}T1030-L')['reason'] == 'flatten_1555'


def test_unrecorded_overnight_position_is_adopted_and_sold_at_the_open(rig):
    rig.broker.held['TQQQ'] = (Decimal('3'), Decimal('48'))
    rig.at(8, 0)
    trade = rig.engine.bstore.active_trade()
    assert trade['adopted'] and trade['overnight'] and not market_sells(rig.broker)
    assert any(i['kind'] == 'adopted_position' for i in rig.engine.bstore.incidents_for_day(DAY.isoformat()))
    rig.at(9, 30, 2)
    assert market_sells(rig.broker)[0]['qty'] == '3'
    assert rig.engine.bstore.trade(trade['id'])['reason'] == 'overnight_flatten'


def test_recorded_trade_left_overnight_is_sold_at_next_open(rig):
    breakout_up(rig)
    rig.at(10, 30, 5)
    rig.restart()  # worker was down through the close
    nxt = DAY + timedelta(days=1)
    rig.at(9, 0, day=nxt)
    assert not market_sells(rig.broker)
    rig.at(9, 30, 3, day=nxt)
    assert rig.engine.bstore.trade(f'sdb-{DAY}T1030-L')['reason'] == 'overnight_flatten'


# ------------------------------------------------------------------ restart and lost requests
def test_restart_mid_trade_reattaches_and_replaces_a_missing_stop(rig):
    breakout_up(rig)
    rig.at(10, 30, 5)
    stop_cid = stops(rig.broker)[0]['client_order_id']
    rig.broker.book[stop_cid]['status'] = 'expired'  # protection vanished while we were down
    rig.restart()
    rig.at(10, 45)
    assert len(entries(rig.broker)) == 1, 'never re-sends the entry'
    assert len(stops(rig.broker)) == 2 and stops(rig.broker)[1]['client_order_id'].endswith('-stop2')
    assert rig.engine.bstore.active_trade()['stage'] == 'holding'


def test_restart_with_prepared_but_unclaimed_entry_never_submits_it(rig):
    breakout_up(rig)
    rig.broker.at = et(10, 30, 5)
    trade = {'id': 'sdb-x', 'day': DAY.isoformat(), 'symbol': 'TQQQ', 'side': 'long', 'stage': 'entering',
             'account_ref': ACCOUNT, 'amount': '10', 'ops': {'entry': {'state': 'prepared', 'payload': {
                 'symbol': 'TQQQ', 'side': 'buy', 'type': 'market', 'time_in_force': 'day', 'extended_hours': False,
                 'notional': '10.00', 'client_order_id': 'sdb-x-entry'}}}}
    assert rig.engine.bstore.reserve_trade(trade)
    rig.restart()
    rig.engine.tick()
    assert rig.engine.bstore.trade('sdb-x')['reason'] == 'entry_expired_unsent'
    assert not any(p['client_order_id'] == 'sdb-x-entry' for p in rig.broker.sent)


def test_lost_post_that_never_reached_the_broker_resolves_without_a_second_post(rig):
    rig.broker.entry_mode = 'lost_unseen'
    breakout_up(rig)
    rig.at(10, 30, 5)
    trade = rig.engine.bstore.active_trade()
    assert trade['stage'] == 'entering' and trade['ops']['entry']['state'] == 'attempted'
    rig.at(10, 30, 40)   # 35 s unresolved: durable incident
    rig.at(10, 31, 10)   # 65 s of 404s with no exposure: proven never sent
    assert len(entries(rig.broker)) == 1
    finished = rig.engine.bstore.trade(trade['id'])
    assert finished['stage'] == 'finished' and finished['reason'] == 'entry_not_found'
    kinds = {i['kind'] for i in rig.engine.bstore.incidents_for_day(DAY.isoformat())}
    assert {'order_not_found', 'order_state_unknown'} <= kinds
    # Incident today: a later signal is not taken.
    rig.broker.entry_mode = 'filled'
    rig.at(11, 30, 5)
    assert len(entries(rig.broker)) == 1
    assert 'incident_today' in rig.engine.bstore.decision(f'{DAY}T1130')['outcome']['blockers'][0]


def test_lost_post_that_reached_the_broker_is_adopted_by_lookup(rig):
    rig.broker.entry_mode = 'lost_accepted'
    breakout_up(rig)
    rig.at(10, 30, 5)
    # The POST raised, but the lookup by client order ID finds the filled order: no second POST.
    trade = rig.engine.bstore.active_trade()
    assert trade['stage'] == 'holding' and trade['ops']['entry']['last_seen']['status'] == 'filled'
    rig.at(10, 30, 15)
    assert len(entries(rig.broker)) == 1 and len(stops(rig.broker)) == 1


# ------------------------------------------------------------------ partial, rejected, stop handling
def test_partial_fill_cancels_remainder_holds_filled_shares_and_stops_new_entries(rig):
    rig.broker.entry_mode = 'partial'
    breakout_up(rig)
    rig.at(10, 30, 5)
    assert rig.engine.bstore.active_trade()['stage'] == 'entering'
    rig.at(10, 31, 0)
    trade = rig.engine.bstore.active_trade()
    assert rig.broker.canceled and trade['stage'] == 'holding'
    assert Decimal(trade['filled_qty']) == Decimal(rig.broker.held['TQQQ'][0])
    assert Decimal(stops(rig.broker)[0]['qty']) == Decimal(trade['filled_qty'])
    assert any(i['kind'] == 'partial_fill' for i in rig.engine.bstore.incidents_for_day(DAY.isoformat()))
    fade(rig, 1125)
    rig.at(11, 30, 5)
    assert rig.engine.bstore.trade(trade['id'])['stage'] == 'finished'
    breakout_up(rig, 1225)
    rig.at(12, 30, 5)
    assert len(entries(rig.broker)) == 1, 'no new entries after an incident'


def test_rejected_entry_finishes_and_blocks_the_day(rig):
    rig.broker.entry_mode = 'reject'
    breakout_up(rig)
    rig.at(10, 30, 5)
    trade = rig.engine.bstore.trade(f'sdb-{DAY}T1030-L')
    assert trade['stage'] == 'finished' and trade['reason'] == 'entry_rejected'
    assert trade['ops']['entry']['last_seen']['reason'] == 'HTTP 403, Alpaca error code 40310000'
    assert rig.engine.bstore.active_trade() is None
    rig.broker.entry_mode = 'filled'
    rig.at(11, 30, 5)
    assert len(entries(rig.broker)) == 1


def test_stop_holding_shares_is_canceled_and_confirmed_before_the_sell(rig):
    rig.broker.cancel_mode = 'slow'
    breakout_up(rig)
    rig.at(10, 30, 5)
    fade(rig, 1125)
    rig.at(11, 30, 5)
    # The cancel is pending: no sell yet (it would fail with shares held for the stop).
    assert rig.broker.canceled and not market_sells(rig.broker)
    rig.at(11, 30, 10)
    assert len(market_sells(rig.broker)) == 1
    assert rig.engine.bstore.trade(f'sdb-{DAY}T1030-L')['stage'] == 'finished'


def test_catastrophic_stop_filled_by_broker_finishes_the_trade(rig):
    breakout_up(rig)
    rig.at(10, 30, 5)
    rig.broker.trigger_stop(stops(rig.broker)[0]['client_order_id'])
    rig.at(10, 40)
    trade = rig.engine.bstore.trade(f'sdb-{DAY}T1030-L')
    assert trade['stage'] == 'finished' and trade['reason'] == 'catastrophic_stop'
    assert Decimal(trade['realized_pl']) == (Decimal('46') - Decimal('50')) * Decimal(trade['filled_qty'])
    assert not market_sells(rig.broker), 'never sells shares the stop already sold'


def test_rejected_sell_replaces_the_stop_and_retries(rig):
    breakout_up(rig)
    rig.at(10, 30, 5)
    rig.broker.exit_reject = 1
    fade(rig, 1125)
    rig.at(11, 30, 5)
    trade = rig.engine.bstore.active_trade()
    assert trade['stage'] == 'holding' and len(stops(rig.broker)) == 2, 'protection restored after the rejected sell'
    rig.at(11, 30, 25)
    assert rig.engine.bstore.trade(trade['id'])['stage'] == 'finished'
    assert any(i['kind'] == 'exit_rejected' for i in rig.engine.bstore.incidents_for_day(DAY.isoformat()))


# ------------------------------------------------------------------ flips (long <-> short)
def test_flip_long_to_short_sells_tqqq_then_buys_sqqq_with_fresh_buying_power(rig):
    breakout_up(rig)
    rig.at(10, 30, 5)
    long_trade = rig.engine.bstore.active_trade()
    for k in range(index(1125), 78):
        rig.bars.today[k] = 99.0
    rig.broker.prices['TQQQ'] = Decimal('49.00')
    rig.at(11, 30, 5)
    assert rig.engine.bstore.trade(long_trade['id'])['reason'] == 'signal_flip'
    short = rig.engine.bstore.active_trade()
    assert short['symbol'] == 'SQQQ' and short['side'] == 'short' and short['stage'] == 'holding'
    buys = entries(rig.broker)
    assert buys[1]['symbol'] == 'SQQQ' and buys[1]['client_order_id'] == f'sdb-{DAY}T1130-S-entry'
    expected = (Decimal('1000') - Decimal(long_trade['filled_qty']) * Decimal('1') - Decimal('0.05'))
    assert Decimal(buys[1]['notional']) == expected.quantize(Decimal('0.01'), rounding=ROUND_DOWN)
    order = [p['client_order_id'].rsplit('-', 1)[1] for p in rig.broker.sent]
    assert order == ['entry', 'stop1', 'exit1', 'entry', 'stop1']
    assert stops(rig.broker)[1]['symbol'] == 'SQQQ' and stops(rig.broker)[1]['stop_price'] == '18.40'
    assert rig.broker.held['TQQQ'][0] == 0


def test_short_entry_exit_and_shorts_switch(rig):
    for k in range(index(1025), 78):
        rig.bars.today[k] = 99.4
    rig.at(10, 30, 5)
    assert rig.engine.bstore.active_trade()['symbol'] == 'SQQQ'
    for k in range(index(1125), 78):
        rig.bars.today[k] = 100.0
    rig.at(11, 30, 5)
    assert rig.engine.bstore.trade(f'sdb-{DAY}T1030-S')['reason'] == 'signal_exit'


def test_shorts_disabled_takes_no_sqqq(rig):
    rig.engine.config['shorts_enabled'] = False
    for k in range(index(1025), 78):
        rig.bars.today[k] = 99.4
    rig.at(10, 30, 5)
    assert not rig.broker.sent and rig.engine.bstore.decision(f'{DAY}T1030')['action'] == 'none'


# ------------------------------------------------------------------ account hygiene and risk stops
def test_foreign_position_or_order_blocks_entries_and_alerts(rig):
    rig.broker.foreign_positions = [{'symbol': 'AAPL', 'qty': '1', 'side': 'long'}]
    breakout_up(rig)
    rig.at(10, 30, 5)
    assert not rig.broker.sent
    decision = rig.engine.bstore.decision(f'{DAY}T1030')
    assert decision['action'] == 'enter_long' and 'foreign_exposure' in decision['outcome']['blockers']
    assert any(i['kind'] == 'foreign_exposure' for i in rig.engine.bstore.incidents_for_day(DAY.isoformat()))
    assert any(e['kind'] == 'breakout_incident' for e in rig.store.events())


def test_foreign_open_order_blocks_entries(rig):
    rig.broker.foreign_orders = [{'id': 'x', 'symbol': 'TQQQ', 'side': 'buy', 'client_order_id': 'manual-1', 'status': 'new'}]
    breakout_up(rig)
    rig.at(10, 30, 5)
    assert not rig.broker.sent


def test_daily_loss_stop_blocks_further_entries(rig):
    breakout_up(rig)
    rig.at(10, 30, 5)
    rig.broker.trigger_stop(stops(rig.broker)[0]['client_order_id'], price='45.00')  # -10% on ~$1000
    rig.at(10, 40)
    breakout_up(rig, 1125)
    rig.at(11, 30, 5)
    assert len(entries(rig.broker)) == 1
    assert 'daily_loss_stop' in rig.engine.bstore.decision(f'{DAY}T1130')['outcome']['blockers']


def test_live_off_takes_no_entries_but_still_flattens(rig):
    breakout_up(rig)
    rig.at(10, 30, 5)
    rig.store.set_control(False)
    fade(rig, 1125)
    breakout_up(rig, 1225)
    rig.at(12, 30, 5)
    assert rig.engine.bstore.active_trade()['id'] == f'sdb-{DAY}T1030-L'
    rig.at(15, 55, 2)
    assert rig.engine.bstore.trade(f'sdb-{DAY}T1030-L')['reason'] == 'flatten_1555'
    rig.engine.bstore.decisions_for_day(DAY.isoformat())
    assert len(entries(rig.broker)) == 1


def test_live_off_records_blocked_signal(rig):
    rig.store.set_control(False)
    breakout_up(rig)
    rig.at(10, 30, 5)
    assert not rig.broker.sent
    assert rig.engine.bstore.decision(f'{DAY}T1030')['outcome']['blockers'] == ['live_off']


def test_saved_account_identity_must_match(rig):
    rig.store.set_control(True, POLICY_VERSION, 'b' * 64)
    breakout_up(rig)
    rig.at(10, 30, 5)
    assert not rig.broker.sent
    assert 'account_identity_mismatch' in rig.engine.bstore.decision(f'{DAY}T1030')['outcome']['blockers']


def test_deployment_hold_blocks_entry(rig):
    rig.engine.entry_gate.hold = True
    breakout_up(rig)
    rig.at(10, 30, 5)
    assert not rig.broker.sent and rig.engine.bstore.active_trade() is None


def test_pattern_day_trader_flag_blocks_entries(rig):
    rig.broker.account_overrides = {'pattern_day_trader': True}
    breakout_up(rig)
    rig.at(10, 30, 5)
    assert not rig.broker.sent


# ------------------------------------------------------------------ data quality and timing
def test_stale_or_missing_decision_bar_skips_after_two_minutes(rig):
    breakout_up(rig)
    rig.bars.missing = {index(1025)}
    rig.at(10, 30, 5)
    assert rig.engine.bstore.decision(f'{DAY}T1030') is None, 'keeps waiting inside the window'
    rig.at(10, 31, 58)
    decision = rig.engine.bstore.decision(f'{DAY}T1030')
    assert decision['action'] == 'skip' and 'missing' in decision['reason']
    assert not rig.broker.sent


def test_market_data_outage_skips_and_logs(rig):
    breakout_up(rig)
    rig.bars.fail = True
    rig.at(10, 30, 5)
    rig.at(10, 31, 59)
    assert rig.engine.bstore.decision(f'{DAY}T1030')['action'] == 'skip'
    assert not rig.broker.sent


def test_worker_down_at_decision_time_records_missed_and_does_not_trade_late(rig):
    breakout_up(rig)
    rig.at(10, 33)
    decision = rig.engine.bstore.decision(f'{DAY}T1030')
    assert decision['action'] == 'skip' and decision['reason'].startswith('missed')
    assert not rig.broker.sent


def test_half_day_never_trades(rig):
    rig.bars.half_days = {DAY}
    breakout_up(rig)
    rig.at(10, 30, 5)
    decision = rig.engine.bstore.decision(f'{DAY}T1030')
    assert decision['action'] == 'skip' and 'early-close' in decision['reason']
    assert not rig.broker.sent


def test_fewer_than_fourteen_prior_sessions_never_trades(rig):
    original = rig.bars.calendar
    rig.bars.calendar = lambda start, end: dict(list(original(start, end).items())[-10:])
    breakout_up(rig)
    rig.at(10, 30, 5)
    rig.at(10, 31, 59)
    assert rig.engine.bstore.decision(f'{DAY}T1030')['action'] == 'skip'
    assert not rig.broker.sent


def test_broker_outage_keeps_worker_healthy_and_sends_nothing(rig):
    rig.broker.fail_reads = True
    breakout_up(rig)
    rig.at(10, 30, 5)
    assert not rig.broker.sent and rig.engine.last_error


def test_broker_read_failure_records_time_and_clears_after_the_next_success(rig):
    """A post-close blip must not leave the outage banner up after later reads succeed."""
    from pivot.breakout_engine import BROKER_UNAVAILABLE_MESSAGE, NO_OPEN_TRADE_MESSAGE

    rig.at(9, 45)
    failed_at = et(16, 1, 5)
    rig.broker.at = failed_at
    rig.broker.fail_reads = True
    rig.engine.tick()
    assert rig.engine.message == BROKER_UNAVAILABLE_MESSAGE
    assert rig.engine.last_error
    assert rig.engine.last_broker_read_failure_at == failed_at.isoformat()
    failed = rig.engine.snapshot()
    assert failed['message'] == BROKER_UNAVAILABLE_MESSAGE
    assert failed['last_error'] == rig.engine.last_error
    assert failed['last_broker_read_failure_at'] == failed_at.isoformat()
    assert not rig.broker.sent

    recovered_at = et(16, 2, 10)
    rig.broker.at = recovered_at
    rig.broker.fail_reads = False
    rig.engine.tick()
    assert rig.engine.message == NO_OPEN_TRADE_MESSAGE
    assert 'Broker unavailable' not in rig.engine.message
    assert rig.engine.last_error is None
    assert rig.engine.last_broker_read_failure_at == failed_at.isoformat()
    recovered = rig.engine.snapshot()
    assert recovered['message'] == NO_OPEN_TRADE_MESSAGE
    assert recovered['last_error'] is None
    assert recovered['last_broker_read_failure_at'] == failed_at.isoformat()
    assert recovered['phase'] == 'market_closed'
    assert not rig.broker.sent


def test_broker_read_recovery_while_holding_clears_the_outage_banner(rig):
    from pivot.breakout_engine import BROKER_UNAVAILABLE_MESSAGE

    breakout_up(rig)
    rig.at(10, 30, 5)
    trade = rig.engine.bstore.active_trade()
    assert trade['stage'] == 'holding'
    sent_before = list(rig.broker.sent)

    failed_at = et(10, 31)
    rig.broker.at = failed_at
    rig.broker.fail_reads = True
    rig.engine.tick()
    assert rig.engine.message == BROKER_UNAVAILABLE_MESSAGE
    assert rig.engine.last_broker_read_failure_at == failed_at.isoformat()
    assert rig.broker.sent == sent_before

    rig.broker.fail_reads = False
    rig.at(10, 31, 5)
    assert 'Broker unavailable' not in rig.engine.message
    assert rig.engine.last_error is None
    assert rig.engine.last_broker_read_failure_at == failed_at.isoformat()
    assert rig.engine.bstore.active_trade()['stage'] == 'holding'
    assert rig.broker.sent == sent_before


def test_snapshot_reports_levels_trades_goal_and_makes_no_broker_call(rig):
    breakout_up(rig)
    rig.at(10, 30, 5)
    rig.broker.fail_reads = True
    view = rig.engine.snapshot()
    assert view['phase'] == 'holding' and view['trade']['symbol'] == 'TQQQ'
    assert view['levels']['latest']['ub'] == pytest.approx(100.4)
    assert view['decision_times_et'] == ['10:30', '11:30', '12:30', '13:30', '14:30', '15:30']
    assert view['next_decision_at'].startswith(f'{DAY}T11:30')
    assert view['goal']['target'] == '1000.00' and view['goal']['net_deposits_since_start'] is None
    assert view['equity']['start_equity'] == '100.00' and view['equity']['start_date'] == '2026-04-02'
    assert view['trades_today'][0]['id'] == f'sdb-{DAY}T1030-L'


def test_goal_tracker_uses_deposits_when_known(rig):
    class Feeds:
        def get(self, provider, path, params=None):
            assert path == '/v2/account/activities' and params['activity_types'] == 'CSD,CSW'
            return [{'id': '1', 'activity_type': 'CSD', 'net_amount': '200'},
                    {'id': '2', 'activity_type': 'CSW', 'net_amount': '-50'}]
    tracker = DepositTracker(Feeds())
    assert tracker.refresh() == Decimal('150.00')
    goal = goal_view({'equity': '400'}, rig.engine.bstore, tracker)
    assert goal['net_deposits_since_start'] == '150.00' and goal['trading_pnl_since_start'] == '150.00'
    assert goal['progress_pct'] == '40.0'


def test_goal_tracker_does_not_count_the_starting_deposit_twice(rig):
    class Feeds:
        def get(self, provider, path, params=None):
            return [{'id': '1', 'activity_type': 'CSD', 'net_amount': '100', 'date': '2026-04-02'},
                    {'id': '2', 'activity_type': 'CSD', 'net_amount': '25', 'date': '2026-12-11'}]
    tracker = DepositTracker(Feeds())
    assert tracker.refresh() == Decimal('25.00')
    goal = goal_view({'equity': '116.62'}, rig.engine.bstore, tracker)
    assert goal['trading_pnl_since_start'] == '-8.38'


def test_deposit_tracker_failure_leaves_value_unknown():
    class Feeds:
        def get(self, *args, **kwargs):
            raise FeedError('alpaca: HTTP 500')
    assert DepositTracker(Feeds()).refresh() is None


def test_startup_cancels_orphaned_own_orders_and_journals(rig, capsys):
    rig.broker.book['sdb-old-stop1'] = {'id': 'id-old', 'client_order_id': 'sdb-old-stop1', 'symbol': 'TQQQ', 'side': 'sell',
                                        'type': 'stop', 'qty': '1', 'filled_qty': '0', 'status': 'new'}
    rig.at(9, 40)
    assert rig.broker.canceled == ['id-old']
    out = capsys.readouterr().out
    assert '"event":"startup_reconciliation"' in out and '"event":"order_cancel"' in out


def test_every_order_and_decision_is_logged_as_json(rig, capsys):
    import json
    breakout_up(rig)
    rig.at(10, 30, 5)
    events = [json.loads(line)['event'] for line in capsys.readouterr().out.splitlines() if line.startswith('{')]
    assert {'decision', 'order_submit', 'order_update', 'entry_filled'} <= set(events)


# ------------------------------------------------------------------ 5.1 fixes
def test_missing_previous_close_is_retried_and_never_costs_the_day(rig):
    breakout_up(rig)
    real = rig.bars.bars
    late = {'on': True}

    def bars(start, end, calendar, feed):
        rows = real(start, end, calendar, feed)
        if late['on'] and feed == 'sip':
            last = max(b.start for b in rows)
            rows = [b for b in rows if b.start != last]
        return rows
    rig.bars.bars = bars
    rig.at(9, 45)
    rig.at(10, 30, 5)
    assert rig.engine.bstore.decision(f'{DAY}T1030') is None, 'still inside the window: wait, do not record a skip'
    assert entries(rig.broker) == []
    late['on'] = False
    rig.at(10, 31, 20)
    assert rig.engine.bstore.decision(f'{DAY}T1030')['action'] == 'enter_long'
    assert len(entries(rig.broker)) == 1


def test_yesterdays_trade_message_does_not_linger(rig):
    breakout_up(rig)
    rig.at(10, 30, 5)
    fade(rig, 1125)
    rig.at(11, 30, 5)
    assert 'trade finished' in rig.engine.message
    rig.at(9, 45, day=DAY + timedelta(days=1))
    assert rig.engine.message == 'No open trade. Waiting for the next decision time.'


def test_recovered_broker_failure_still_resets_on_the_next_day(rig):
    from pivot.breakout_engine import NO_OPEN_TRADE_MESSAGE

    rig.at(9, 45)
    rig.broker.at = et(16, 1, 5)
    rig.broker.fail_reads = True
    rig.engine.tick()
    rig.broker.fail_reads = False
    rig.broker.at = et(16, 2, 10)
    rig.engine.tick()
    assert rig.engine.message == NO_OPEN_TRADE_MESSAGE
    failed_at = rig.engine.last_broker_read_failure_at
    rig.at(9, 45, day=DAY + timedelta(days=1))
    assert rig.engine.message == NO_OPEN_TRADE_MESSAGE
    assert rig.engine.last_error is None
    assert rig.engine.last_broker_read_failure_at == failed_at


def test_view_shows_the_next_bands_and_recent_trades(rig):
    breakout_up(rig)
    rig.at(10, 30, 5)
    fade(rig, 1125)
    rig.at(11, 30, 5)
    view = rig.engine.snapshot()
    assert view['next_decision_at'] == view['next_levels']['at'] and 'T12:30' in view['next_decision_at']
    assert view['next_levels']['ub'] == pytest.approx(100.4) and view['next_levels']['lb'] == pytest.approx(99.6)
    assert [t['reason'] for t in view['recent_trades']] == ['signal_exit'] and view['recent_trades'][0]['day'] == DAY.isoformat()
