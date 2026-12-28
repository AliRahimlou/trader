"""Same-Day Breakout execution: a restart-safe state machine on the existing broker adapter.

Phases: idle -> entry_pending -> holding -> exit_pending -> idle ... -> done_for_day.
The phase is derived from one durable trade row (stage entering/holding/exiting),
so a restart resumes exactly where the last committed write left it.

Safety rules carried over from the Socrates lifecycle (pivot/execution.py):
- every decision is saved before any order; client order IDs derive from the
  decision ID, and each POST is durably claimed (prepared -> attempted) first;
- an uncertain POST is looked up by client order ID, never re-sent; a lookup that
  keeps returning 404 for 60 s with no matching exposure resolves as never-sent;
- any incident (unknown order state, partial fill, rejection, reconciliation
  mismatch, foreign exposure, daily loss stop) stops NEW entries for the day and
  is saved, logged and alerted; exits and the 15:55 flatten keep running;
- a resting broker-side catastrophic sell stop (fill x 0.92) protects every
  position; it is canceled and confirmed canceled before any software sell, so
  shares are never "held for orders" when the sell is sent;
- nothing is held overnight: any TQQQ/SQQQ position found after 15:55 or in a
  later session is sold at the next open market moment.
"""
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
import json
import logging
import os
import sys
from threading import Lock

from . import breakout as signal
from . import capital, guardrails
from .breakout_store import BreakoutStore
from .broker import BREAKOUT_SYMBOLS, BrokerRejected
from .crypto_markets import ALIASES
from .deployment import DeploymentHold
from .feeds import FeedError
from .models import timestamp
from .policy import POLICY_VERSION
from .sizing import decimal

ENGINE = 'same-day-breakout'
ENGINE_VERSION = 'same-day-breakout-v1'
CLIENT_PREFIX = 'sdb-'
OUR_SYMBOLS = frozenset(signal.SYMBOLS.values())
assert OUR_SYMBOLS == BREAKOUT_SYMBOLS
TERMINAL = frozenset({'filled', 'canceled', 'expired', 'rejected', 'not_found'})
STOP_FRACTION = Decimal('0.92')
DAILY_LOSS_FRACTION = Decimal('0.08')
BUYING_POWER_BUFFER = Decimal('0.05')
MINIMUM_NOTIONAL = Decimal('1')
DECISION_DEADLINE_SECONDS = 120   # decide within two minutes of the bar close, or skip
PUBLICATION_GRACE_SECONDS = 3     # first bar read a few seconds after the close
FLATTEN_SECONDS = 300             # 15:55 on a full day (5 minutes before the broker close)
CONFIRM_SECONDS = 30
NOT_FOUND_SECONDS = 60
CANCEL_RETRY_SECONDS = 10
EXIT_RETRY_SECONDS = 15
IDLE_READ_SECONDS = 60
HISTORY_RETRY_SECONDS = 60
HISTORY_CALENDAR_DAYS = 45
START_DATE = '2026-04-02'
START_EQUITY = Decimal('100.00')
GOAL_DOLLARS = Decimal('1000.00')
QUANTITY_PLACES = 9
RECENT_TRADES = 10
BROKER_UNAVAILABLE_MESSAGE = 'Broker unavailable; retrying. No orders are sent without fresh broker state.'
NO_OPEN_TRADE_MESSAGE = 'No open trade. Waiting for the next decision time.'

_journal = logging.getLogger('pivot.breakout.journal')


class _StdoutHandler(logging.Handler):
    """Writes to the CURRENT sys.stdout so `docker logs` shows one JSON object per line."""
    def emit(self, record):
        try:
            sys.stdout.write(self.format(record) + '\n')
            sys.stdout.flush()
        except Exception:
            pass


if not _journal.handlers:
    _handler = _StdoutHandler()
    _handler.setFormatter(logging.Formatter('%(message)s'))
    _journal.addHandler(_handler)
    _journal.setLevel(logging.INFO)
    _journal.propagate = False


def journal(event, **fields):
    """One-line JSON trail on stdout. Never raises into trading."""
    try:
        _journal.info(json.dumps({'at': datetime.now(timezone.utc).isoformat(), 'engine': ENGINE, 'event': event,
                                  **fields}, default=str, separators=(',', ':'), sort_keys=True))
    except Exception:
        pass


class Waiting(ValueError):
    """Expected, recoverable wait. The worker cycle stays healthy."""


def elapsed(at, now):
    return (now - timestamp(at)).total_seconds()


def cents_down(value):
    return decimal(value).quantize(Decimal('0.01'), rounding=ROUND_DOWN)


def qty_text(value):
    return format(decimal(value).quantize(Decimal(1).scaleb(-QUANTITY_PLACES), rounding=ROUND_DOWN).normalize(), 'f')


def stop_price_for(entry_price):
    price = decimal(entry_price) * STOP_FRACTION
    quantum = Decimal('0.01') if price >= 1 else Decimal('0.0001')
    return format(price.quantize(quantum, rounding=ROUND_DOWN), 'f')


def entry_notional(account):
    """Buying power - $0.05, capped at account equity so the purchase is never margin (1x)."""
    power = decimal(account.get('buying_power'))
    equity = decimal(account.get('equity'))
    if power <= 0 or equity <= 0:
        raise Waiting('Buying power is unavailable')
    return cents_down(min(power, equity) - BUYING_POWER_BUFFER)


def config_from_env(env=None, feeds=None):
    env = os.environ if env is None else env
    name = env.get('PIVOT_BREAKOUT_SCHEDULE', signal.DEFAULT_SCHEDULE)
    signal.schedule(name)  # validates
    shorts = str(env.get('PIVOT_BREAKOUT_SHORTS', '1')).strip().lower() not in ('0', 'false', 'no', 'off')
    live_feed = (env.get('PIVOT_BREAKOUT_LIVE_FEED') or getattr(feeds, 'feed', None) or 'iex').lower()
    history_feed = (env.get('PIVOT_BREAKOUT_HISTORY_FEED') or 'sip').lower()
    if live_feed not in ('iex', 'sip') or history_feed not in ('iex', 'sip'):
        raise ValueError('Unsupported breakout bar feed')
    return {'schedule': name, 'shorts_enabled': shorts, 'live_feed': live_feed, 'history_feed': history_feed}


class AlpacaBars:
    """QQQ five-minute bars and the exchange calendar through the read-only feeds."""
    def __init__(self, feeds):
        self.feeds = feeds

    def calendar(self, start, end):
        return self.feeds.stock_calendar(start, end)

    def bars(self, start, end, calendar, feed):
        result = self.feeds.stock_bars([signal.SIGNAL_SYMBOL], 5, start, end, calendar, feed=feed)
        return [signal.Bar5(bar.end - timedelta(minutes=5), bar.open, bar.high, bar.low, bar.close, bar.volume)
                for bar in result.get(signal.SIGNAL_SYMBOL, [])]


class BreakoutEngine:
    def __init__(self, broker, store, bars=None, *, now=None, config=None, expected_account_mode='live'):
        self.broker, self.store = broker, store
        self.bars = bars
        self.bstore = BreakoutStore(store.path)
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.config = {**config_from_env(feeds=getattr(bars, 'feeds', None)), **(config or {})}
        self.expected_account_mode = expected_account_mode
        self.entry_gate = None
        self.revision = None
        self.lock = Lock()
        self.reconciled = False
        self.reads = None
        self.message = 'Starting: reconciling with the broker.'
        self.last_error = None
        self.last_broker_read_failure_at = None
        self.last_tick_at = None
        self.blockers = []
        self.portfolio = None
        self._calendar = None          # (ET day, {day: {'open','close'}})
        self._history = {}             # ET day -> {'sessions','sigma','prev_close','history','error'}
        self._history_attempt = None
        self._today_bars = None        # (ET day, [Bar5], fetched_at)
        self._decided = (None, set())  # (ET day, {decision ids})
        self._phase = None
        self._message_day = None       # ET day the current message was last known to belong to

    # ------------------------------------------------------------------ helpers
    def _day(self, now):
        return now.astimezone(signal.ET).date().isoformat()

    def live(self):
        control = self.store.control()
        return control.get('enabled') is True and control.get('policy') == POLICY_VERSION

    def _incident(self, now, kind, key=None, **detail):
        day = self._day(now)
        key = f'{day}:{kind}:{key or ""}'
        body = {'kind': kind, 'day': day, **detail}
        if self.bstore.open_incident(key, day, kind, body, at=now.isoformat()):
            journal('incident', kind=kind, **detail)
            try:
                self.store.event('breakout_incident', body)
            except Exception:
                pass
        return body

    def _clock(self, reads):
        clock = reads.get('clock') or {}
        if type(clock.get('is_open')) is not bool:
            raise Waiting('Broker clock is unavailable')
        return clock

    def _market_open(self, reads, now):
        clock = self._clock(reads)
        return clock['is_open'] is True and -5 <= elapsed(clock['timestamp'], now) <= 60

    def _seconds_to_close(self, reads, now):
        return (timestamp(self._clock(reads)['next_close']) - now).total_seconds()

    def _flatten_due(self, reads, now):
        return self._market_open(reads, now) and self._seconds_to_close(reads, now) <= FLATTEN_SECONDS

    @staticmethod
    def _position(reads, symbol):
        return next((p for p in reads.get('positions') or [] if p.get('symbol') == symbol), None)

    def _crypto_owned(self):
        """Instruments and client order ids of the crypto engine's own unfinished trades.

        Read from its durable ledger. An unreadable ledger proves nothing, so the
        exposure then counts as foreign.
        """
        if self.portfolio is None:
            return set()
        try:
            return {(kind, trade['account_ref'], value) for trade in self.portfolio.active_trades()
                    if trade['family_id'] == 'range_reversal'
                    for kind, value in [('symbol', trade['symbol'])] + [
                        ('order', op['payload']['client_order_id']) for op in trade['ops'].values()]}
        except Exception:
            return set()

    def _read_broker(self):
        # A crypto trade can finish between the broker read and the ledger read.
        # Ownership seen on either side of the read explains what the broker showed.
        owned = self._crypto_owned()
        reads = {'account': self.broker.account(), 'positions': self.broker.positions(),
                 'orders': self.broker.orders(), 'clock': self.broker.clock()}
        if (not isinstance(reads['account'], dict) or not isinstance(reads['positions'], list)
                or not isinstance(reads['orders'], list) or not isinstance(reads['clock'], dict)):
            raise FeedError('Broker state is invalid')
        reads['crypto_owned'] = owned | self._crypto_owned()
        reads['at'] = self.now().isoformat()
        self.reads = deepcopy(reads)
        return reads

    def _refresh_positions(self, reads):
        reads['positions'] = self.broker.positions()
        reads['orders'] = self.broker.orders()
        self.reads = deepcopy(reads)
        return reads

    # ------------------------------------------------------------------ tick
    def tick(self):
        if not self.lock.acquire(blocking=False):
            return
        try:
            self._tick()
        finally:
            self.lock.release()

    def _tick(self):
        now = self.now()
        self.last_tick_at = now.isoformat()
        active = self.bstore.active_trade()
        if self._idle_throttled(active, now):
            return
        try:
            reads = self._read_broker()
        except FeedError as exc:
            self.last_error = str(exc)
            self.last_broker_read_failure_at = now.isoformat()
            self.message = BROKER_UNAVAILABLE_MESSAGE
            self._message_day = self._day(now)
            journal('broker_read_failed', error=str(exc))
            return
        self.last_error = None
        self._clear_broker_unavailable_message()
        if not self.reconciled:
            self._startup(reads, now)
            self.reconciled = True
        self._hygiene(reads, now)
        try:
            trade = active or self._adopt(reads, now)
            if trade is not None:
                self._manage(trade, reads, now)
        except (Waiting, FeedError, DeploymentHold) as exc:
            self.message = str(exc)
        self._settle_message(now)
        try:
            self._decision_cycle(reads, now)
        except (Waiting, FeedError, DeploymentHold) as exc:
            self.message = str(exc)
        self._note_phase(now)

    def _clear_broker_unavailable_message(self):
        """A successful broker read ends the outage banner. The last failure time stays for audit."""
        if self.message != BROKER_UNAVAILABLE_MESSAGE:
            return
        trade = self.bstore.active_trade()
        if trade is None:
            self.message = NO_OPEN_TRADE_MESSAGE
        else:
            self.message = f'Managing the open {trade["symbol"]} trade.'

    def _settle_message(self, now):
        """A finished trade or a one-off wait is news for that day only, not a standing status."""
        day = self._day(now)
        if self._message_day is not None and self._message_day != day and self.bstore.active_trade() is None:
            self.message = NO_OPEN_TRADE_MESSAGE
        self._message_day = day

    def _idle_throttled(self, active, now):
        """Flat with the market closed: one broker read a minute is enough."""
        if active is not None or not self.reconciled or not self.reads:
            return False
        clock = self.reads.get('clock') or {}
        try:
            if clock.get('is_open') is True:
                return False
            if (timestamp(clock['next_open']) - now).total_seconds() <= 120:
                return False
            return elapsed(self.reads['at'], now) < IDLE_READ_SECONDS
        except (KeyError, TypeError, ValueError):
            return False

    def phase(self, now=None):
        now = now or self.now()
        trade = self.bstore.active_trade()
        if trade:
            return {'entering': 'entry_pending', 'holding': 'holding', 'exiting': 'exit_pending'}.get(trade['stage'], trade['stage'])
        try:
            if self.reads and self._flatten_due(self.reads, now):
                return 'done_for_day'
            if self.reads and not self._market_open(self.reads, now):
                return 'market_closed'
        except (Waiting, KeyError, TypeError, ValueError):
            pass
        return 'idle'

    def _note_phase(self, now):
        phase = self.phase(now)
        if phase != self._phase:
            journal('phase', phase=phase, previous=self._phase)
            self._phase = phase

    # ------------------------------------------------------------------ startup and hygiene
    def _startup(self, reads, now):
        trade = self.bstore.active_trade()
        positions = [{k: p.get(k) for k in ('symbol', 'qty', 'qty_available', 'avg_entry_price')} for p in reads['positions']]
        orders = [{k: o.get(k) for k in ('symbol', 'side', 'type', 'status', 'qty', 'client_order_id')} for o in reads['orders']]
        journal('startup_reconciliation', active_trade=trade and {k: trade.get(k) for k in ('id', 'stage', 'symbol', 'side')},
                positions=positions, orders=orders, clock=reads['clock'], live=self.live(),
                schedule=self.config['schedule'], shorts_enabled=self.config['shorts_enabled'])
        # Our own orders no live trade refers to (e.g. a stop left by a crash) are canceled.
        ours = set()
        if trade:
            ours = {op['payload']['client_order_id'] for op in trade.get('ops', {}).values()}
        for order in reads['orders']:
            cid = order.get('client_order_id') or ''
            if cid.startswith(CLIENT_PREFIX) and cid not in ours and order.get('id'):
                try:
                    self.broker.cancel(order['id'])
                    journal('order_cancel', reason='orphan_own_order', client_order_id=cid, symbol=order.get('symbol'))
                except FeedError:
                    journal('order_cancel_failed', reason='orphan_own_order', client_order_id=cid)
        if trade is None and any(p.get('symbol') in OUR_SYMBOLS for p in reads['positions']):
            journal('startup_unrecorded_position', symbols=[p['symbol'] for p in reads['positions'] if p.get('symbol') in OUR_SYMBOLS])

    def _hygiene(self, reads, now):
        """The account must hold nothing except this engine's one TQQQ or SQQQ position.

        Budget-split mode may also hold crypto symbols. In time-share the crypto
        engine's own recorded position is expected overnight and until its 10:20 ET
        handoff: it blocks entries while it is held, but it is not an incident, which
        would block the whole day. Any other crypto is foreign exposure.
        """
        blockers = []
        trade = self.bstore.active_trade()
        ours = {op['payload']['client_order_id'] for op in (trade or {}).get('ops', {}).values()}
        allow_crypto = capital.capital_mode() == capital.BUDGET_SPLIT
        owned = reads.get('crypto_owned') or set()
        account_ref = reads['account'].get('account_ref')
        handoff = [row for row in reads['positions'] if ('symbol', account_ref, ALIASES.get(row.get('symbol'), row.get('symbol'))) in owned]
        handoff += [row for row in reads['orders'] if ('order', account_ref, row.get('client_order_id')) in owned]
        if handoff and not allow_crypto:
            blockers.append('crypto_handoff')
        foreign_positions = sorted({p.get('symbol') or '?' for p in reads['positions']
                                    if p.get('symbol') not in OUR_SYMBOLS and p not in handoff
                                    and not (allow_crypto and capital.is_crypto_symbol(p.get('symbol')))})
        held = sorted({p['symbol'] for p in reads['positions'] if p.get('symbol') in OUR_SYMBOLS})
        foreign_orders = sorted({o.get('symbol') or '?' for o in reads['orders']
                                 if o not in handoff and not (o.get('client_order_id') or '').startswith(CLIENT_PREFIX)
                                 and not (allow_crypto and capital.is_crypto_symbol(o.get('symbol')))})
        if foreign_positions or foreign_orders:
            blockers.append('foreign_exposure')
            self._incident(now, 'foreign_exposure', key=','.join(foreign_positions + foreign_orders),
                           positions=foreign_positions, orders=foreign_orders)
        if len(held) > 1 or (trade and held and held != [trade['symbol']]):
            blockers.append('unexpected_position')
            self._incident(now, 'reconciliation_mismatch', key='symbols:' + ','.join(held), held=held,
                           trade_symbol=trade and trade['symbol'])
        stray = [o for o in reads['orders'] if (o.get('client_order_id') or '').startswith(CLIENT_PREFIX)
                 and o.get('client_order_id') not in ours]
        if stray:
            blockers.append('unexplained_own_order')
        self.blockers = blockers
        return blockers

    def _adopt(self, reads, now):
        """Re-attach to a TQQQ/SQQQ position with no saved trade: protect it, manage it, block entries."""
        held = [p for p in reads['positions'] if p.get('symbol') in OUR_SYMBOLS]
        if not held:
            return None
        position = held[0]
        qty = decimal(position['qty'])
        if qty <= 0:
            self._incident(now, 'reconciliation_mismatch', key='negative:' + position['symbol'], symbol=position['symbol'], qty=str(qty))
            return None
        market_open = self._market_open(reads, now)
        day = self._day(now)
        side = 'long' if position['symbol'] == signal.LONG_SYMBOL else 'short'
        trade = {'id': f'{CLIENT_PREFIX}adopt-{day}-{now.astimezone(signal.ET).strftime("%H%M%S")}', 'engine': ENGINE,
                 'day': day, 'symbol': position['symbol'], 'side': side, 'stage': 'holding', 'adopted': True,
                 'overnight': not market_open, 'created_at': now.isoformat(),
                 'account_ref': reads['account'].get('account_ref') or 'unknown',
                 'filled_qty': str(qty), 'entry_price': str(decimal(position.get('avg_entry_price') or '0')),
                 'amount': str(cents_down(qty * decimal(position.get('avg_entry_price') or '0'))) if position.get('avg_entry_price') else '0',
                 'ops': {}, 'stop_count': 0, 'exit_count': 0}
        if not self.bstore.reserve_trade(trade):
            return self.bstore.active_trade()
        self._incident(now, 'adopted_position', key=position['symbol'], symbol=position['symbol'], qty=str(qty),
                       overnight=trade['overnight'])
        journal('position_adopted', trade_id=trade['id'], symbol=trade['symbol'], qty=str(qty), overnight=trade['overnight'])
        return trade

    # ------------------------------------------------------------------ order operations
    def _prepare(self, trade, name, payload):
        if payload.get('symbol') not in BREAKOUT_SYMBOLS or payload.get('side') not in ('buy', 'sell'):
            raise ValueError('Only TQQQ and SQQQ buys and sells are allowed')
        payload = {**payload, 'client_order_id': f'{trade["id"]}-{name}', 'time_in_force': 'day', 'extended_hours': False}
        trade['ops'][name] = {'state': 'prepared', 'payload': payload, 'prepared_at': self.now().isoformat()}
        self.bstore.save_trade(trade)
        return payload

    def _submit(self, trade, name):
        """Durable claim, then exactly one POST. Returns order evidence, or None when uncertain."""
        op = trade['ops'][name]
        attempted = self.bstore.claim_operation(trade['id'], name, self.now().isoformat())
        if not attempted:
            raise Waiting('Order state changed; reconciling before any further submission')
        op.update(state='attempted', attempted_at=attempted)
        payload = op['payload']
        journal('order_submit', trade_id=trade['id'], operation=name, **{k: payload.get(k) for k in (
            'client_order_id', 'symbol', 'side', 'type', 'qty', 'notional', 'stop_price')})
        try:
            order = self.broker.submit(payload)
        except BrokerRejected as exc:
            op['last_seen'] = {'status': 'rejected', 'filled_qty': '0', 'client_order_id': payload['client_order_id'],
                               'symbol': payload['symbol'], 'side': payload['side'], 'evidence': 'http_rejection',
                               'reason': exc.detail()}
            op['state'] = 'rejected'
            self.bstore.save_trade(trade)
            journal('order_rejected', trade_id=trade['id'], operation=name, reason=exc.detail())
            return op['last_seen']
        except FeedError:
            self.bstore.save_trade(trade)
            journal('order_uncertain', trade_id=trade['id'], operation=name, client_order_id=payload['client_order_id'])
            return None
        return self._accept(trade, name, order)

    def _lookup(self, trade, name, *, force=False):
        op = trade['ops'][name]
        seen = op.get('last_seen') or {}
        if op['state'] == 'prepared':
            return None
        if op['state'] == 'rejected' or (seen.get('status') in TERMINAL and not force):
            return seen
        try:
            order = self.broker.lookup(op['payload']['client_order_id'])
        except FeedError:
            return None
        if not order:
            return self._never_reached(trade, name)
        return self._accept(trade, name, order)

    def _accept(self, trade, name, order):
        from .execution import Executor
        op = trade['ops'][name]
        previous = op.get('last_seen') or {}
        if previous.get('evidence') == 'not_found_at_broker':
            previous = {}
            journal('order_late_arrival', trade_id=trade['id'], operation=name)
        try:
            Executor._validate_order_payload(order, op['payload'], previous)
        except (ValueError, KeyError, TypeError, ArithmeticError):
            self._incident(self.now(), 'reconciliation_mismatch', key=f'{trade["id"]}-{name}', trade_id=trade['id'],
                           operation=name, detail='Broker order does not match its saved request')
            raise Waiting('A broker order does not match its saved request; new entries are stopped and the order is reconciled without another submission')
        evidence = {k: order.get(k) for k in ('id', 'client_order_id', 'symbol', 'side', 'status', 'qty', 'notional', 'type',
                                              'stop_price', 'filled_qty', 'filled_avg_price', 'filled_at', 'updated_at')}
        if evidence != previous:
            op['last_seen'] = evidence
            op.pop('not_found_since', None)
            self.bstore.save_trade(trade)
            if (evidence.get('status'), evidence.get('filled_qty')) != (previous.get('status'), previous.get('filled_qty')):
                journal('order_update', trade_id=trade['id'], operation=name, status=evidence.get('status'),
                        filled_qty=evidence.get('filled_qty'), filled_avg_price=evidence.get('filled_avg_price'),
                        symbol=evidence.get('symbol'), side=evidence.get('side'))
        return evidence

    def _never_reached(self, trade, name):
        """A claimed POST with no broker order: proven never-sent only after 60 s of 404s and no exposure."""
        op = trade['ops'][name]
        now = self.now()
        if not op.get('not_found_since'):
            op['not_found_since'] = now.isoformat()
            self.bstore.save_trade(trade)
            return None
        if elapsed(op['not_found_since'], now) < NOT_FOUND_SECONDS:
            return None
        payload = op['payload']
        try:
            orders, positions = self.broker.orders(), self.broker.positions()
        except FeedError:
            return None
        if any(o.get('client_order_id') == payload['client_order_id'] for o in orders):
            return None
        if name == 'entry' and any(p.get('symbol') == trade['symbol'] for p in positions):
            return None  # Exposure exists: the entry may have arrived. Keep reconciling.
        op['last_seen'] = {'status': 'not_found', 'filled_qty': '0', 'client_order_id': payload['client_order_id'],
                           'symbol': payload['symbol'], 'side': payload['side'], 'evidence': 'not_found_at_broker',
                           'confirmed_at': now.isoformat()}
        self.bstore.save_trade(trade)
        self._incident(now, 'order_not_found', key=payload['client_order_id'], trade_id=trade['id'], operation=name)
        return deepcopy(op['last_seen'])

    def _cancel(self, trade, name, order):
        op = trade['ops'][name]
        now = self.now()
        last = op.get('cancel_requested_at')
        if last and elapsed(last, now) < CANCEL_RETRY_SECONDS:
            return
        if not order.get('id'):
            return
        try:
            self.broker.cancel(order['id'])
        except FeedError:
            pass
        op['cancel_requested_at'] = now.isoformat()
        op.setdefault('first_cancel_at', now.isoformat())
        self.bstore.save_trade(trade)
        journal('order_cancel', trade_id=trade['id'], operation=name, client_order_id=op['payload']['client_order_id'])

    def _exited_qty(self, trade):
        total = Decimal('0')
        for name, op in trade['ops'].items():
            if name != 'entry':
                total += decimal((op.get('last_seen') or {}).get('filled_qty') or '0')
        return total

    # ------------------------------------------------------------------ management
    def _manage(self, trade, reads, now):
        for _ in range(4):  # entering -> holding -> exiting -> finished within one tick when the broker is quick
            stage = trade['stage']
            if stage == 'entering':
                self._manage_entry(trade, reads, now)
            elif stage == 'holding':
                self._manage_holding(trade, reads, now)
            elif stage == 'exiting':
                self._manage_exit(trade, reads, now)
            if trade['stage'] == stage or trade['stage'] == 'finished':
                break
        if trade['stage'] == 'finished' and trade.get('then_enter'):
            self._flip_entry(trade, reads, now)

    def _manage_entry(self, trade, reads, now):
        op = trade['ops']['entry']
        if op['state'] == 'prepared':
            # The process stopped between saving the intent and claiming it: no POST happened.
            self._finish(trade, 'entry_expired_unsent', now)
            return
        order = self._lookup(trade, 'entry')
        if order is None:
            self.message = 'Entry order state is uncertain; looking it up by its client order ID. Nothing is re-sent.'
            if elapsed(op['attempted_at'], now) > CONFIRM_SECONDS:
                self._incident(now, 'order_state_unknown', key=op['payload']['client_order_id'], trade_id=trade['id'])
            return
        status, filled = order.get('status'), decimal(order.get('filled_qty') or '0')
        if status == 'filled':
            self._to_holding(trade, order, now)
        elif status in TERMINAL:
            if filled > 0:
                self._incident(now, 'partial_fill', key=trade['id'], trade_id=trade['id'], filled_qty=str(filled))
                self._to_holding(trade, order, now)
            else:
                if status == 'rejected':
                    self._incident(now, 'order_rejected', key=trade['id'], trade_id=trade['id'], operation='entry',
                                   reason=order.get('reason'))
                self._finish(trade, 'entry_' + status, now)
        else:
            age = elapsed(op['attempted_at'], now)
            if (filled > 0 and age > CONFIRM_SECONDS) or age > 2 * CONFIRM_SECONDS or self._flatten_due(reads, now):
                if filled > 0:
                    self._incident(now, 'partial_fill', key=trade['id'], trade_id=trade['id'], filled_qty=str(filled))
                else:
                    self._incident(now, 'order_state_unknown', key=trade['id'] + '-unfilled', trade_id=trade['id'], status=status)
                self._cancel(trade, 'entry', order)
                after = self._lookup(trade, 'entry', force=True)
                if after is not None and after.get('status') in TERMINAL:
                    self._manage_entry(trade, reads, now)
                    return
            self.message = f'Entry order {status}; waiting for the broker.'

    def _to_holding(self, trade, order, now):
        trade.update(stage='holding', filled_qty=str(decimal(order['filled_qty'])),
                     entry_price=str(decimal(order['filled_avg_price'])), entry_filled_at=order.get('filled_at') or now.isoformat())
        self.bstore.save_trade(trade)
        journal('entry_filled', trade_id=trade['id'], symbol=trade['symbol'], qty=trade['filled_qty'], price=trade['entry_price'])
        try:
            self.store.event('breakout_entry_filled', {'symbol': trade['symbol'], 'qty': trade['filled_qty'], 'price': trade['entry_price']})
        except Exception:
            pass

    def _stop_state(self, trade):
        name = trade.get('stop_op')
        if not name:
            return None, None
        return name, self._lookup(trade, name)

    def _manage_holding(self, trade, reads, now):
        symbol = trade['symbol']
        stop_name, stop = self._stop_state(trade)
        position = self._position(reads, symbol)
        held = decimal(position['qty']) if position else Decimal('0')
        expected = decimal(trade['filled_qty']) - self._exited_qty(trade)
        if stop and stop.get('status') in ('filled', 'partially_filled'):
            journal('catastrophic_stop_filled', trade_id=trade['id'], status=stop['status'], filled_qty=stop.get('filled_qty'))
            if expected <= 0 and position is None:
                self._finish(trade, 'catastrophic_stop', now)
                return
            self._start_exit(trade, 'catastrophic_stop', now)
            return
        if held != expected:
            if position is None:
                trade.setdefault('position_missing_since', now.isoformat())
                self.bstore.save_trade(trade)
                if elapsed(trade['position_missing_since'], now) > CONFIRM_SECONDS:
                    self._incident(now, 'reconciliation_mismatch', key=trade['id'] + '-missing', trade_id=trade['id'],
                                   expected=str(expected), held='0')
                    if stop_name and stop and stop.get('status') not in TERMINAL:
                        self._cancel(trade, stop_name, stop)
                        return
                    self._finish(trade, 'position_closed_outside_app', now)
                return
            self._incident(now, 'reconciliation_mismatch', key=f'{trade["id"]}-qty-{held}', trade_id=trade['id'],
                           expected=str(expected), held=str(held))
        elif trade.pop('position_missing_since', None):
            self.bstore.save_trade(trade)
        reason = self._exit_due(trade, reads, now)
        if reason:
            self._start_exit(trade, reason, now)
            return
        if position is None or not self._market_open(reads, now):
            return
        if stop is None and stop_name:
            return  # Stop state uncertain; never place a competing stop.
        if stop is None or stop.get('status') in TERMINAL:
            if stop is not None and stop.get('status') == 'rejected':
                self._incident(now, 'protection_failed', key=f'{trade["id"]}-{stop_name}', trade_id=trade['id'])
                self._start_exit(trade, 'protection_failed', now)
                return
            self._place_stop(trade, held, now)
        self.message = f'Holding {held} {symbol}; protective stop resting at the broker.'

    def _place_stop(self, trade, qty, now):
        n = int(trade.get('stop_count', 0)) + 1
        name = f'stop{n}'
        trade.update(stop_count=n, stop_op=name)
        price = stop_price_for(trade['entry_price'])
        self._prepare(trade, name, {'symbol': trade['symbol'], 'side': 'sell', 'type': 'stop',
                                    'qty': qty_text(qty), 'stop_price': price})
        order = self._submit(trade, name)
        if order and order.get('status') == 'rejected':
            self._incident(now, 'protection_failed', key=f'{trade["id"]}-{name}', trade_id=trade['id'], reason=order.get('reason'))
            self._start_exit(trade, 'protection_failed', now)

    def _exit_due(self, trade, reads, now):
        if not self._market_open(reads, now):
            return None
        if guardrails.close_on_live_off() and not self.live():
            return 'live_off_flatten'
        if self._seconds_to_close(reads, now) <= FLATTEN_SECONDS:
            return 'flatten_1555'
        if trade.get('overnight') or trade['day'] != self._day(now):
            return 'overnight_flatten'
        request = trade.get('exit_request')
        if request and (not trade.get('exit_retry_after') or now >= timestamp(trade['exit_retry_after'])):
            return request['reason']
        return None

    def _start_exit(self, trade, reason, now):
        trade['stage'] = 'exiting'
        trade.setdefault('exit_reason', reason)
        trade.setdefault('exit_started_at', now.isoformat())
        self.bstore.save_trade(trade)
        journal('exit_started', trade_id=trade['id'], symbol=trade['symbol'], reason=trade['exit_reason'])

    def _manage_exit(self, trade, reads, now):
        symbol = trade['symbol']
        if not self._market_open(reads, now):
            self.message = f'Waiting for the market to open to sell {symbol}.'
            return
        # 1. The resting stop must be confirmed terminal before a software sell (no "held for orders").
        stop_name, stop = self._stop_state(trade)
        if stop_name:
            if stop is None:
                if elapsed(trade['exit_started_at'], now) > CONFIRM_SECONDS:
                    self._incident(now, 'order_state_unknown', key=f'{trade["id"]}-{stop_name}', trade_id=trade['id'])
                raise Waiting('Protective stop state is uncertain; the sale waits so it cannot double-sell.')
            if stop.get('status') not in TERMINAL:
                self._cancel(trade, stop_name, stop)
                stop = self._lookup(trade, stop_name, force=True)
                if stop is None or stop.get('status') not in TERMINAL:
                    first = trade['ops'][stop_name].get('first_cancel_at')
                    if first and elapsed(first, now) > CONFIRM_SECONDS:
                        self._incident(now, 'stop_cancel_unconfirmed', key=f'{trade["id"]}-{stop_name}', trade_id=trade['id'])
                    self.message = 'Canceling the protective stop before selling.'
                    return
        # 2. An outstanding sell.
        exit_name = trade.get('exit_op')
        if exit_name:
            order = self._lookup(trade, exit_name)
            if order is None:
                if elapsed(trade['ops'][exit_name]['attempted_at'], now) > CONFIRM_SECONDS:
                    self._incident(now, 'order_state_unknown', key=f'{trade["id"]}-{exit_name}', trade_id=trade['id'])
                self.message = 'Sell order state is uncertain; looking it up. Nothing is re-sent.'
                return
            status = order.get('status')
            if status == 'rejected':
                self._exit_rejected(trade, exit_name, order, now)
                return
            if status not in TERMINAL:
                if elapsed(trade['ops'][exit_name]['attempted_at'], now) > CONFIRM_SECONDS:
                    self._incident(now, 'exit_unconfirmed', key=f'{trade["id"]}-{exit_name}', trade_id=trade['id'], status=status)
                self.message = f'Sell order {status}; waiting for the fill.'
                return
            trade['exit_op'] = None
            self.bstore.save_trade(trade)
        # 3. Sell whatever is actually held, in full.
        reads = self._refresh_positions(reads)
        position = self._position(reads, symbol)
        if position is None or decimal(position['qty']) == 0:
            self._finish(trade, trade.get('exit_reason') or 'exit', now)
            return
        held = decimal(position['qty'])
        owned = decimal(trade['filled_qty']) - self._exited_qty(trade)
        if owned <= 0:
            # Our fills already cover the whole position (e.g. the stop filled and the
            # position view lags). Selling again could open a short: never do it.
            self._incident(now, 'reconciliation_mismatch', key=f'{trade["id"]}-oversold', trade_id=trade['id'],
                           held=str(held), owned=str(owned))
            self._finish(trade, trade.get('exit_reason') or 'exit', now)
            return
        qty = min(held, owned)
        available = decimal(position['qty_available']) if position.get('qty_available') not in (None, '') else held
        if available < qty:
            holders = [o for o in reads['orders'] if o.get('symbol') == symbol]
            if any(not (o.get('client_order_id') or '').startswith(CLIENT_PREFIX) for o in holders):
                self._incident(now, 'foreign_exposure', key=f'held-{symbol}', symbol=symbol)
            self.message = f'{symbol} shares are still held for an order; waiting before selling.'
            return
        n = int(trade.get('exit_count', 0)) + 1
        name = f'exit{n}'
        trade.update(exit_count=n, exit_op=name)
        self._prepare(trade, name, {'symbol': symbol, 'side': 'sell', 'type': 'market', 'qty': qty_text(qty)})
        order = self._submit(trade, name)
        if order and order.get('status') == 'rejected':
            self._exit_rejected(trade, name, order, now)
        elif order and order.get('status') == 'filled':
            reads = self._refresh_positions(reads)
            if self._position(reads, symbol) is None:
                trade['exit_op'] = None
                self._finish(trade, trade.get('exit_reason') or 'exit', now)

    def _exit_rejected(self, trade, name, order, now):
        """A refused sell: record it, go back to holding so the stop is re-placed, retry shortly."""
        self._incident(now, 'exit_rejected', key=f'{trade["id"]}-{name}', trade_id=trade['id'], reason=order.get('reason'))
        trade.update(stage='holding', exit_op=None, exit_retry_after=(now + timedelta(seconds=EXIT_RETRY_SECONDS)).isoformat(),
                     exit_request=trade.get('exit_request') or {'reason': trade.get('exit_reason')})
        trade.pop('exit_started_at', None)
        trade.pop('exit_reason', None)
        self.bstore.save_trade(trade)

    def _finish(self, trade, reason, now):
        entry_price = decimal(trade.get('entry_price') or '0')
        proceeds, sold = Decimal('0'), Decimal('0')
        for name, op in trade['ops'].items():
            if name == 'entry':
                continue
            seen = op.get('last_seen') or {}
            qty = decimal(seen.get('filled_qty') or '0')
            if qty > 0:
                proceeds += qty * decimal(seen.get('filled_avg_price') or '0')
                sold += qty
        pnl = (proceeds - sold * entry_price) if sold > 0 else Decimal('0')
        trade.update(stage='finished', reason=reason, completed_at=now.isoformat(),
                     exit_qty=str(sold), exit_price=str((proceeds / sold).quantize(Decimal('0.0001'))) if sold > 0 else None,
                     realized_pl=str(pnl.quantize(Decimal('0.0001'))))
        self.bstore.save_trade(trade, finished=True)
        journal('trade_finished', trade_id=trade['id'], symbol=trade['symbol'], reason=reason,
                realized_pl=trade['realized_pl'], exit_price=trade['exit_price'], qty=str(sold))
        try:
            self.store.event('breakout_trade_finished', {'symbol': trade['symbol'], 'reason': reason, 'realized_pl': trade['realized_pl']})
        except Exception:
            pass
        if trade.get('decision_id') and reason.startswith('entry_'):
            try:
                self.bstore.set_decision_outcome(trade['decision_id'], {'result': reason, 'trade_id': trade['id']})
            except KeyError:
                pass
        self.message = f'{trade["symbol"]} trade finished: {reason}.'

    # ------------------------------------------------------------------ entries
    def realized_today(self, day):
        return sum((decimal(t.get('realized_pl') or '0') for t in self.bstore.trades_for_day(day)
                    if t.get('stage') == 'finished'), Decimal('0'))

    def entry_blockers(self, reads, now, *, side, decision=None):
        """Every reason a new entry may not be sent right now (empty list = allowed)."""
        reasons = []
        control = self.store.control()
        account = reads['account']
        if not (control.get('enabled') is True and control.get('policy') == POLICY_VERSION):
            reasons.append('live_off')
        elif account.get('account_ref') != control.get('account_ref'):
            reasons.append('account_identity_mismatch')
        if account.get('mode') != self.expected_account_mode:
            reasons.append('account_mode')
        if account.get('status') != 'ACTIVE' or any(account.get(k) is not False for k in
                                                     ('trading_blocked', 'account_blocked', 'trade_suspended_by_user')):
            reasons.append('account_not_ready')
        try:
            if account.get('pattern_day_trader') is True and decimal(account.get('equity')) < 25000:
                reasons.append('pattern_day_trader_flag')
        except ValueError:
            reasons.append('account_not_ready')
        if side == 'short' and not self.config['shorts_enabled']:
            reasons.append('shorts_disabled')
        if self.bstore.active_trade() is not None:
            reasons.append('trade_active')
        allow_crypto = capital.capital_mode() == capital.BUDGET_SPLIT
        blocking_positions = [p for p in reads['positions']
                              if not (allow_crypto and capital.is_crypto_symbol(p.get('symbol')))]
        blocking_orders = [o for o in reads['orders']
                           if not (allow_crypto and (capital.is_crypto_symbol(o.get('symbol'))
                                                     or str(o.get('client_order_id') or '').startswith('cr-')))]
        if blocking_positions or blocking_orders:
            reasons.append('account_not_flat')
        if not capital.family_may_enter('breakout', now):
            reasons.append('capital_budget')
        reasons.extend(b for b in self.blockers if b not in reasons)
        day = self._day(now)
        incidents = self.bstore.incidents_for_day(day)
        if incidents:
            reasons.append('incident_today:' + incidents[-1]['kind'])
        try:
            start = decimal(account.get('last_equity'))
            if start > 0 and self.realized_today(day) <= -DAILY_LOSS_FRACTION * start:
                reasons.append('daily_loss_stop')
                self._incident(now, 'daily_loss_stop', realized=str(self.realized_today(day)), start_equity=str(start))
        except ValueError:
            reasons.append('start_equity_unavailable')
        try:
            if not self._market_open(reads, now):
                reasons.append('market_closed')
            elif self._seconds_to_close(reads, now) <= FLATTEN_SECONDS:
                reasons.append('after_entry_cutoff')
        except (Waiting, KeyError, TypeError, ValueError):
            reasons.append('clock_unavailable')
        if decision is not None and elapsed(decision['bar_end'], now) > DECISION_DEADLINE_SECONDS:
            reasons.append('decision_stale')
        return reasons

    def _assert_entry_slippage(self, symbol):
        """Skip the entry when the live quote has drifted past the configured cap."""
        quote_fn = getattr(self.broker, 'breakout_quote', None) or getattr(self.broker, 'quote', None)
        if not callable(quote_fn):
            if guardrails.max_slippage() == 0:
                return
            journal('entry_skipped', skip_reason='max_slippage', detail='quote_unavailable', symbol=symbol)
            raise Waiting('Skipped: live quote unavailable for the max-slippage check')
        try:
            quote = quote_fn(symbol)
            bid = decimal(quote.get('bp', quote.get('bid')))
            ask = decimal(quote.get('ap', quote.get('ask')))
            mid = (bid + ask) / 2
        except Exception:
            journal('entry_skipped', skip_reason='max_slippage', detail='quote_unavailable', symbol=symbol)
            raise Waiting('Skipped: live quote unavailable for the max-slippage check') from None
        ok, detail = guardrails.check_entry_slippage(quote, mid, 'buy')
        if not ok:
            journal('entry_skipped', skip_reason='max_slippage', symbol=symbol,
                    **{k: v for k, v in detail.items() if k != 'reason'})
            raise Waiting('Skipped: live quote drift exceeds the max-slippage cap')

    def flatten_for_live_off(self):
        """Optional close-on-stop: flatten the open breakout trade after Live is turned off."""
        if not guardrails.close_on_live_off():
            return None
        trade = self.bstore.active_trade()
        if trade is None:
            return None
        now = self.now()
        reads = self._read_broker()
        trade['exit_request'] = {'reason': 'live_off_flatten'}
        self.bstore.save_trade(trade)
        self._manage(trade, reads, now)
        journal('live_off_flatten', trade_id=trade['id'], symbol=trade['symbol'])
        return trade

    def _enter(self, decision, side, reads, now):
        blockers = self.entry_blockers(reads, now, side=side, decision=decision)
        if blockers:
            self.bstore.set_decision_outcome(decision['id'], {'result': 'blocked', 'blockers': blockers})
            journal('entry_blocked', decision_id=decision['id'], side=side, blockers=blockers)
            self.message = 'Entry signal not taken: ' + ', '.join(blockers)
            return None
        symbol = signal.SYMBOLS[side]
        try:
            with self.entry_gate.admit() if self.entry_gate else nullcontext():
                # Fresh reads immediately before sizing: never a cached or fixed amount.
                account = self.broker.account()
                positions, orders = self.broker.positions(), self.broker.orders()
                fresh = {**reads, 'account': account, 'positions': positions, 'orders': orders}
                again = self.entry_blockers(fresh, self.now(), side=side, decision=decision)
                if again:
                    raise Waiting('Entry gates changed: ' + ', '.join(again))
                asset = self.broker.asset(symbol)
                if (not isinstance(asset, dict) or asset.get('symbol') != symbol or asset.get('status') != 'active'
                        or asset.get('tradable') is not True or asset.get('fractionable') is not True):
                    raise Waiting(f'{symbol} is not tradable/fractionable at the broker')
                notional = entry_notional(account)
                if capital.capital_mode() == capital.BUDGET_SPLIT:
                    cap = capital.engine_budget('breakout', account.get('equity'))
                    notional = min(notional, cents_down(cap - BUYING_POWER_BUFFER) if cap > BUYING_POWER_BUFFER else Decimal('0'))
                if notional < MINIMUM_NOTIONAL:
                    raise Waiting('Buying power is below the $1 minimum order')
                self._assert_entry_slippage(symbol)
                trade = {'id': f'{CLIENT_PREFIX}{decision["id"]}-{side[0].upper()}', 'engine': ENGINE,
                         'day': decision['day'], 'decision_id': decision['id'], 'symbol': symbol, 'side': side,
                         'direction': 'long', 'stage': 'entering', 'created_at': now.isoformat(),
                         'account_ref': account.get('account_ref'), 'amount': str(notional), 'notional': str(notional),
                         'buying_power': str(account.get('buying_power')), 'equity_at_entry': str(account.get('equity')),
                         'ops': {}, 'stop_count': 0, 'exit_count': 0}
                trade['ops']['entry'] = {'state': 'prepared', 'prepared_at': now.isoformat(), 'payload': {
                    'symbol': symbol, 'side': 'buy', 'type': 'market', 'time_in_force': 'day', 'extended_hours': False,
                    'notional': format(notional, 'f'), 'client_order_id': f'{trade["id"]}-entry'}}
                if not self.bstore.reserve_trade(trade):
                    raise Waiting('This decision already has a trade, or another trade is active')
                if not self.live():
                    self._finish(trade, 'entry_expired_unsent', now)
                    raise Waiting('Live money turned off before submission')
                order = self._submit(trade, 'entry')
        except (Waiting, DeploymentHold, FeedError) as exc:
            self.bstore.set_decision_outcome(decision['id'], {'result': 'blocked', 'blockers': [str(exc)]})
            journal('entry_blocked', decision_id=decision['id'], side=side, blockers=[str(exc)])
            self.message = str(exc)
            return None
        self.bstore.set_decision_outcome(decision['id'], {'result': 'submitted', 'trade_id': trade['id'],
                                                          'notional': trade['notional'], 'symbol': symbol})
        if order is not None and order.get('status') == 'rejected':
            self._incident(now, 'order_rejected', key=trade['id'], trade_id=trade['id'], operation='entry', reason=order.get('reason'))
            self._finish(trade, 'entry_rejected', now)
            return trade
        self._manage(trade, self._refresh_positions(reads), now)
        return trade

    def _flip_entry(self, finished, reads, now):
        """After a flip's sell completes, buy the other ETF with fresh buying power."""
        side = finished.pop('then_enter')
        self.bstore.save_trade(finished, finished=True)
        decision = self.bstore.decision(finished.get('exit_request', {}).get('decision_id') or '')
        if decision is None:
            return
        self._enter(decision, side, self._refresh_positions(reads), self.now())

    # ------------------------------------------------------------------ market data and decisions
    def _calendar_for(self, now):
        day = self._day(now)
        if self._calendar and self._calendar[0] == day:
            return self._calendar[1]
        if self.bars is None:
            raise Waiting('Market data is not configured')
        calendar = self.bars.calendar(now - timedelta(days=HISTORY_CALENDAR_DAYS), now)
        self._calendar = (day, calendar)
        return calendar

    def _history_for(self, day, calendar, now):
        cached = self._history.get(day)
        if cached and not cached.get('error'):
            return cached
        if self._history_attempt and elapsed(self._history_attempt, now) < HISTORY_RETRY_SECONDS and cached:
            return cached
        self._history_attempt = now.isoformat()
        prior = {d: v for d, v in calendar.items() if d < day}
        result = {'error': None, 'sessions': None, 'history': None, 'sigma': None, 'prev_close': None}
        try:
            if len(prior) < signal.LOOKBACK_SESSIONS + 1:
                raise Waiting('Not enough prior sessions in the calendar')
            first, last = prior[min(prior)], prior[max(prior)]
            bars = self.bars.bars(first['open'], last['close'], prior, self.config['history_feed'])
            sessions = signal.assemble_sessions(bars, prior)
            history = signal.sigma_history(sessions, day)
            result.update(sessions=sessions, history=history,
                          sigma=signal.sigma_profile(history) if history else None,
                          prev_close=signal.previous_close(sessions, day))
            if history is None:
                result['error'] = f'fewer than {signal.LOOKBACK_SESSIONS} prior full sessions with complete bars'
            elif result['prev_close'] is None:
                # Never cached as good: one late closing bar must not cost the whole day.
                result['error'] = 'the previous session closing bar is missing'
            journal('history_loaded', day=day, sessions=len([s for s in sessions if s.complete]),
                    sigma_days=[s.day for s in history] if history else [], prev_close=result['prev_close'],
                    feed=self.config['history_feed'])
        except (Waiting, FeedError, ValueError) as exc:
            result['error'] = str(exc)
            journal('history_unavailable', day=day, error=str(exc))
        self._history = {day: result}
        return result

    def _session_today(self, now):
        calendar = self._calendar_for(now)
        day = self._day(now)
        if day not in calendar:
            return None, calendar
        row = calendar[day]
        return signal.Session(day, row['open'], row['close'], ()), calendar

    def _decision_ids(self, day):
        if self._decided[0] != day:
            self._decided = (day, {d['id'] for d in self.bstore.decisions_for_day(day)})
        return self._decided[1]

    def _due(self, session, now):
        """The decision to make now, plus decisions whose 2-minute window passed unrecorded."""
        decided = self._decision_ids(session.day)
        due, missed = None, []
        for hm in signal.schedule(self.config['schedule']):
            end_hm = signal.end_of(hm)
            bar_end = session.open.astimezone(signal.ET).replace(hour=end_hm // 100, minute=end_hm % 100)
            identity = f'{session.day}T{end_hm:04d}'
            if identity in decided or (now - bar_end).total_seconds() < PUBLICATION_GRACE_SECONDS:
                continue
            if (now - bar_end).total_seconds() > DECISION_DEADLINE_SECONDS:
                missed.append((identity, hm, bar_end))
            else:
                due = (identity, hm, bar_end)
        return due, missed

    def _record(self, decision):
        saved, created = self.bstore.record_decision(decision)
        self._decision_ids(decision['day']).add(decision['id'])
        if created:
            journal('decision', **{k: decision.get(k) for k in (
                'id', 'action', 'reason', 'position', 'close', 'ub', 'lb', 'vwap', 'sigma', 'open', 'prev_close',
                'bars_used', 'live', 'feed', 'schedule')})
        return saved, created

    def _decision_cycle(self, reads, now):
        session, calendar = self._session_today(now)
        if session is None:
            return
        due, missed = self._due(session, now)
        for identity, hm, bar_end in missed:
            self._record({'id': identity, 'day': session.day, 'decided_at': now.isoformat(), 'decision_hm': hm,
                          'bar_end': bar_end.isoformat(), 'action': 'skip', 'live': self.live(),
                          'reason': 'missed: no completed decision within 2 minutes of the bar close (worker down or data late)'})
        if not session.full:
            if due:
                self._record({'id': due[0], 'day': session.day, 'decided_at': now.isoformat(), 'decision_hm': due[1],
                              'bar_end': due[2].isoformat(), 'action': 'skip', 'live': self.live(),
                              'reason': 'early-close session: no trading on half days'})
            return
        if due is None:
            if session.open <= now < session.close:
                self._history_for(session.day, calendar, now)  # prefetch for the first decision
            return
        identity, hm, bar_end = due
        history = self._history_for(session.day, calendar, now)
        bars = []
        data_error = None
        try:
            bars = self.bars.bars(session.open, now, {session.day: {'open': session.open, 'close': session.close}},
                                  self.config['live_feed'])
            self._today_bars = (session.day, bars, now.isoformat())
        except FeedError as exc:
            data_error = str(exc)
        today = signal.Session(session.day, session.open, session.close,
                               tuple(b for b in bars if b.end <= now))
        trade = self.bstore.active_trade()
        position = trade['side'] if trade else 'flat'
        result = signal.decide(position, today, prev_close=history.get('prev_close'), history=history.get('history'),
                               decision_hm=hm, schedule_name=self.config['schedule'], shorts=self.config['shorts_enabled'])
        if result['action'] == 'skip':
            if ((now - bar_end).total_seconds() <= DECISION_DEADLINE_SECONDS - 5
                    and (data_error or history.get('error') or 'bars' in (result['reason'] or ''))):
                self.message = 'Waiting for the completed decision bar.'
                return  # Retry on the next tick inside the two-minute window.
            if data_error:
                result['reason'] = f'{result["reason"]} ({data_error})'
            if history.get('error'):
                result['reason'] = f'{result["reason"]} (history: {history["error"]})'
        decision = {**result, 'id': identity, 'day': session.day, 'decided_at': now.isoformat(),
                    'bar_end': bar_end.isoformat(), 'live': self.live(), 'feed': self.config['live_feed'],
                    'history_feed': self.config['history_feed'], 'trade_id': trade and trade['id']}
        decision, created = self._record(decision)
        if not created:
            return
        action = decision['action']
        if action in ('enter_long', 'enter_short'):
            self._enter(decision, action.split('_')[1], reads, now)
        elif action in ('exit', 'flip_to_long', 'flip_to_short') and trade is not None:
            request = {'reason': 'signal_exit' if action == 'exit' else 'signal_flip', 'decision_id': decision['id']}
            trade['exit_request'] = request
            if action.startswith('flip_to_'):
                trade['then_enter'] = action.split('_')[-1]
            self.bstore.save_trade(trade)
            self.bstore.set_decision_outcome(decision['id'], {'result': 'exit_requested', 'trade_id': trade['id']})
            self._manage(trade, reads, now)

    # ------------------------------------------------------------------ read-only views
    def snapshot(self, account=None, goal_source=None):
        """Durable records plus cached reads; never calls the broker."""
        now = self.now()
        day = self._day(now)
        trade = self.bstore.active_trade()
        trades = self.bstore.trades_for_day(day)
        decisions = self.bstore.decisions_for_day(day)
        reads = deepcopy(self.reads) or {}
        account = account or reads.get('account') or {}
        realized = self.realized_today(day)
        levels = None
        history = self._history.get(day) or {}
        if self._today_bars and self._today_bars[0] == day and history.get('sigma') and history.get('prev_close'):
            bars = self._today_bars[1]
            if bars:
                rows = signal.levels(bars, bars[0].open, history['prev_close'], history['sigma'])
                levels = {'open': bars[0].open, 'prev_close': history['prev_close'], 'latest': rows[-1],
                          'bars': len(rows), 'fetched_at': self._today_bars[2]}
        position = next(({k: p.get(k) for k in ('symbol', 'qty', 'avg_entry_price', 'current_price', 'market_value',
                                                 'unrealized_pl', 'unrealized_plpc')}
                         for p in reads.get('positions') or [] if p.get('symbol') in OUR_SYMBOLS), None)
        schedule_hms = signal.schedule(self.config['schedule'])
        next_decision, next_levels = None, None
        try:
            session = self._calendar[1].get(day) if self._calendar and self._calendar[0] == day else None
            if session:
                for hm in schedule_hms:
                    end_hm = signal.end_of(hm)
                    at = session['open'].astimezone(signal.ET).replace(hour=end_hm // 100, minute=end_hm % 100)
                    if at > now:
                        next_decision = at.isoformat()
                        sigma = (history.get('sigma') or {}).get(hm)
                        if levels and sigma is not None:
                            next_levels = {'at': next_decision,
                                           'ub': max(levels['open'], levels['prev_close']) * (1 + sigma),
                                           'lb': min(levels['open'], levels['prev_close']) * (1 - sigma)}
                        break
        except (AttributeError, TypeError, ValueError):
            next_decision, next_levels = None, None
        finished = self.bstore.finished_trades()[-RECENT_TRADES:][::-1]
        return {'engine': ENGINE, 'policy': ENGINE_VERSION, 'phase': self.phase(now), 'live': self.live(),
                'message': self.message, 'last_error': self.last_error,
                'last_broker_read_failure_at': self.last_broker_read_failure_at, 'last_tick_at': self.last_tick_at,
                'day': day, 'config': deepcopy(self.config),
                'decision_times_et': [f'{signal.end_of(hm) // 100:02d}:{signal.end_of(hm) % 100:02d}' for hm in schedule_hms],
                'next_decision_at': next_decision, 'next_levels': next_levels, 'levels': levels,
                'history': {'sigma_days': [s.day for s in history['history']] if history.get('history') else [],
                            'prev_close': history.get('prev_close'), 'error': history.get('error')},
                'last_decision': decisions[-1] if decisions else self.bstore.latest_decision(),
                'decisions_today': decisions,
                'entries_blocked_by': sorted(set(self.blockers) | ({'incident_today'} if self.bstore.incidents_for_day(day) else set())),
                'position': position,
                'trade': trade and {k: trade.get(k) for k in ('id', 'symbol', 'side', 'stage', 'filled_qty', 'entry_price',
                                                               'notional', 'stop_op', 'exit_reason', 'adopted', 'decision_id')},
                'trades_today': [{k: t.get(k) for k in ('id', 'symbol', 'side', 'stage', 'filled_qty', 'entry_price',
                                                        'exit_price', 'realized_pl', 'reason', 'created_at', 'completed_at')}
                                 for t in trades],
                'recent_trades': [{k: t.get(k) for k in ('id', 'day', 'symbol', 'side', 'filled_qty', 'entry_price', 'exit_price',
                                                         'realized_pl', 'reason', 'created_at', 'completed_at')}
                                  for t in finished if decimal(t.get('filled_qty') or '0') > 0],
                'pnl_today': {'realized': str(realized),
                              'unrealized': position.get('unrealized_pl') if position else None},
                'incidents_today': self.bstore.incidents_for_day(day),
                'equity': equity_since_start(account),
                'goal': goal_view(account, self.bstore, goal_source)}


def equity_since_start(account):
    try:
        equity = decimal(account.get('equity'))
    except (ValueError, TypeError):
        return {'start_date': START_DATE, 'start_equity': str(START_EQUITY), 'equity': None, 'change': None, 'change_pct': None}
    change = equity - START_EQUITY
    return {'start_date': START_DATE, 'start_equity': str(START_EQUITY), 'equity': str(equity),
            'change': str(change.quantize(Decimal('0.01'))),
            'change_pct': str((change / START_EQUITY * 100).quantize(Decimal('0.01'))),
            'note': 'Includes deposits and withdrawals; see goal.trading_pnl_since_start for trading results.'}


def goal_view(account, bstore, source=None):
    """Read-only progress toward $1,000. Never consulted by any trading decision."""
    try:
        equity = decimal(account.get('equity'))
    except (ValueError, TypeError):
        equity = None
    deposits = source.net_deposits() if source is not None else None
    engine_pnl = sum((decimal(t.get('realized_pl') or '0') for t in bstore.finished_trades(START_DATE)), Decimal('0'))
    if equity is not None and deposits is not None:
        trading = equity - START_EQUITY - decimal(deposits)
        basis = 'equity - $100 start - net deposits'
    else:
        trading, basis = engine_pnl, 'Same-Day Breakout realized trades only (deposits unavailable)'
    return {'target': str(GOAL_DOLLARS), 'equity': str(equity) if equity is not None else None,
            'progress_pct': str(max(Decimal('0'), min(Decimal('100'), equity / GOAL_DOLLARS * 100)).quantize(Decimal('0.1'))) if equity is not None else None,
            'net_deposits_since_start': str(deposits) if deposits is not None else None,
            'trading_pnl_since_start': str(trading.quantize(Decimal('0.01'))),
            'engine_realized_pnl_since_start': str(engine_pnl.quantize(Decimal('0.01'))),
            'start_date': START_DATE, 'start_equity': str(START_EQUITY), 'basis': basis}


class DepositTracker:
    """Net cash deposits (CSD) minus withdrawals (CSW) after the start date, from broker activities.

    Off the trading path: refreshed by the reporting thread at most hourly and read
    only by the goal view. Any failure leaves the value unknown (None).
    """
    REFRESH_SECONDS = 3600

    def __init__(self, feeds, start_date=START_DATE):
        self.feeds, self.start_date = feeds, start_date
        self._value, self._at, self._attempt = None, None, None
        self.lock = Lock()

    def net_deposits(self):
        with self.lock:
            return self._value

    def refresh(self, now=None):
        now = now or datetime.now(timezone.utc)
        with self.lock:
            if self._attempt and (now - self._attempt).total_seconds() < self.REFRESH_SECONDS:
                return self._value
            self._attempt = now
        total, token = Decimal('0'), None
        try:
            for _ in range(50):
                params = {'activity_types': 'CSD,CSW', 'after': f'{self.start_date}T23:59:59Z', 'direction': 'asc', 'page_size': 100}
                if token:
                    params['page_token'] = token
                page = self.feeds.get('alpaca', '/v2/account/activities', params)
                if not isinstance(page, list):
                    raise ValueError('Invalid activities page')
                for row in page:
                    if row.get('activity_type') not in ('CSD', 'CSW') or row.get('status', 'executed') != 'executed':
                        continue
                    # Non-trade activities carry only a date; the broker's 'after' filter can still
                    # return the start day itself. The start-day deposit is the $100 start equity.
                    day = str(row.get('date') or row.get('transaction_time') or '')[:10]
                    if day and day <= self.start_date:
                        continue
                    total += decimal(row.get('net_amount'))
                if len(page) < 100:
                    break
                token = page[-1].get('id')
            else:
                raise ValueError('Too many activity pages')
        except Exception:
            return self._value
        with self.lock:
            self._value, self._at = total.quantize(Decimal('0.01')), now
        return self._value
