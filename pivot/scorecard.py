"""Daily scorecard: what the Same-Day Breakout engine did against what its rules say it should have done.

Read-only reporting. After each close it replays the day with the live engine's
own signal functions on the full-market (SIP) five-minute bars, prices the
replayed trades on the actual TQQQ/SQQQ bars, and compares them with the saved
decisions and trades. It runs on the reporting thread and writes to its own
database file, so nothing here can place, change or delay an order.

A day is graded:
    good     every decision was made, and the trades match the rules;
    check    the bot followed its rules, but its live prices led to a different
             trade than the full-market prices, or a fill was unusually far from
             the expected price;
    problem  a decision was missed, a trade was missed or added against the
             bot's own recorded signal, an incident was recorded, or a position
             was still open at the end of the day;
    off      Live money was off for a decision that would have traded;
    closed   an early-close day, when the engine does not trade;
    no_data  the market data never became complete, so the day cannot be graded.

Results are before fees. A replay is an estimate, not a promise of future returns.
"""
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import logging
import sqlite3
from pathlib import Path

from . import breakout as signal
from .breakout_engine import STOP_FRACTION as ENGINE_STOP

logger = logging.getLogger(__name__)

VERSION = 1
STOP_FRACTION = float(ENGINE_STOP)
LARGE_SLIP = 0.0015               # one side this far from the expected price is worth a look
COST_ASSUMPTION = 0.0003          # per side, the backtest's base case
EXPECTED_WIN_RATE = 0.45          # the backtest's long-run share of winning trades
JUDGE_AFTER_TRADES = 30
AVAILABLE_AFTER = timedelta(minutes=20)  # the free full-market feed is 15 minutes delayed
RETRY = timedelta(minutes=15)
GIVE_UP_AFTER = timedelta(days=5)  # a day whose market data never completes is shown as not scored
HISTORY_DAYS = 45                 # calendar days that always contain 14 full sessions
MAX_DAYS_PER_RUN = 60


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float('inf') else None


def wanted(close, ub, lb):
    """The holding the rules ask for at a decision. Between the bands is flat (see the strategy review)."""
    if close is None or ub is None or lb is None:
        return None
    return 'long' if close > ub else 'short' if close < lb else 'flat'


def _clock(hm):
    return f'{hm // 100:02d}:{hm % 100:02d}'


def replay_trades(session, etf, prev_close, history):
    """The rules' trades for one full session, priced on the ETF bars, with the 8% safety stop applied.

    ``etf`` maps symbol -> {start HHMM: Bar5}. Returns None when a needed bar is missing.
    """
    trades = []
    for trade in signal.simulate_session(session, prev_close=prev_close, history=history):
        symbol = signal.SYMBOLS[trade['side']]
        bars = etf.get(symbol) or {}
        held = [bars.get(hm) for hm in signal.START_KEYS if trade['entry_hm'] <= hm < trade['exit_hm']]
        last = bars.get(trade['exit_hm'])
        if not held or last is None or any(bar is None for bar in held):
            return None
        entry, exit_price, exit_hm, reason = held[0].open, last.open, trade['exit_hm'], trade['exit_reason']
        stop = entry * STOP_FRACTION
        for bar in held:
            if bar.low <= stop:
                exit_price, exit_hm, reason = min(bar.open, stop), bar.hm, 'catastrophic_stop'
                break
        trades.append({'symbol': symbol, 'side': trade['side'], 'entry_hm': trade['entry_hm'], 'exit_hm': exit_hm,
                       'entry_price': entry, 'exit_price': exit_price, 'reason': reason, 'return': exit_price / entry - 1})
    return trades


def _decisions(session, prev_close, history, saved):
    """Each scheduled decision: what the bot saw and wanted against the full-market replay."""
    rows = signal.levels(session.bars, session.bars[0].open, prev_close, signal.sigma_profile(history))
    replay = {row['hm']: row for row in rows}
    output = []
    for hm in signal.schedule(signal.DEFAULT_SCHEDULE):
        end = signal.end_of(hm)
        live = saved.get(f'{session.day}T{end:04d}')
        made = bool(live and live.get('action') != 'skip')
        full = replay[hm]
        live_want = wanted(_number(live.get('close')), _number(live.get('ub')), _number(live.get('lb'))) if made else None
        full_want = wanted(full['close'], full['ub'], full['lb'])
        output.append({'time': _clock(end), 'hm': end, 'made': made, 'live_on': bool(live and live.get('live')),
                       'action': live.get('action') if live else None,
                       'reason': (live.get('reason') if live else 'no decision was recorded'),
                       'live': {'close': _number(live.get('close')), 'ub': _number(live.get('ub')), 'lb': _number(live.get('lb')),
                                'wanted': live_want} if made else None,
                       'replay': {'close': full['close'], 'ub': round(full['ub'], 4), 'lb': round(full['lb'], 4), 'wanted': full_want},
                       'agree': made and live_want == full_want})
    return output


def _live_trade(trade):
    qty, entry, exit_price = (_number(trade.get(k)) for k in ('filled_qty', 'entry_price', 'exit_price'))
    return {'id': trade.get('id'), 'entered_at': trade.get('entry_filled_at') or trade.get('created_at'),
            'completed_at': trade.get('completed_at'), 'qty': qty, 'entry_price': entry, 'exit_price': exit_price,
            'pnl': _number(trade.get('realized_pl')), 'reason': trade.get('reason'), 'finished': trade.get('stage') == 'finished'}


def _entry_hm(trade):
    """HHMM of the decision that opened the trade; None for an adopted position."""
    identity = trade.get('decision_id')
    try:
        return int(str(identity).rsplit('T', 1)[1]) if identity else None
    except (IndexError, ValueError):
        return None


def _filled(trade):
    return (_number(trade.get('filled_qty')) or 0) > 0


def score_day(day, session, etf, prev_close, history, decisions, trades, incidents, equity, now=None):
    """Grade one session. Returns None when the market data needed for a full session is not there yet."""
    now = now or datetime.now(timezone.utc)
    trades = [t for t in trades if _filled(t)]
    base = {'version': VERSION, 'day': day, 'computed_at': now.isoformat(), 'incidents': len(incidents)}
    live_pnl = sum(_number(t.get('realized_pl')) or 0 for t in trades)
    if not session.full:
        problem = bool(trades or incidents)
        return {**base, 'grade': 'problem' if problem else 'closed', 'decisions': [], 'trades': [
                    {'status': 'extra', 'symbol': t.get('symbol'), 'side': t.get('side'), 'live': _live_trade(t), 'replay': None}
                    for t in trades], 'live_pnl': round(live_pnl, 4), 'expected_pnl': 0.0,
                'notes': ['The engine traded on an early-close day.' if trades else 'An incident was recorded.'] if problem
                         else ['Early-close day: the engine does not trade.']}
    if not session.complete or prev_close is None or not history:
        return None
    replayed = replay_trades(session, etf, prev_close, history)
    if replayed is None:
        return None
    rows = _decisions(session, prev_close, history, {d['id']: d for d in decisions})
    by_hm = {row['hm']: row for row in rows}
    notes, flags, matched = [], Counter(), []

    missed = [row['time'] for row in rows if not row['made']]
    if missed:
        flags['problem'] += 1
        notes.append(f'No decision at {", ".join(missed)} ET.')
    if incidents:
        flags['problem'] += 1
        kinds = sorted({str(i.get('kind') or 'unknown').replace('_', ' ') for i in incidents})
        notes.append(f'Incident recorded: {", ".join(kinds)}.')
    if any(t.get('stage') != 'finished' for t in trades):
        flags['problem'] += 1
        notes.append('A trade was still open when the day was scored.')

    remaining = list(replayed)
    for trade in trades:
        live, hm = _live_trade(trade), _entry_hm(trade)
        twin = next((r for r in remaining if r['entry_hm'] == hm and r['side'] == trade.get('side')), None)
        row = {'symbol': trade.get('symbol'), 'side': trade.get('side'), 'time': _clock(hm) if hm else None, 'live': live}
        if twin is None:
            decision = by_hm.get(hm)
            feed = bool(decision and decision['made'] and not decision['agree'])
            matched.append({**row, 'status': 'extra', 'cause': 'price_feed' if feed else 'unexplained', 'replay': None, 'expected_pnl': 0.0})
            flags['check' if feed else 'problem'] += 1
            notes.append(f'{trade.get("symbol")} was bought at {_clock(hm) if hm else "an unknown time"} ET, but the full-market replay did not buy.'
                         + (' The bot’s live prices were on the other side of the line.' if feed else ''))
            continue
        remaining.remove(twin)
        cost = (live['qty'] or 0) * (live['entry_price'] or 0)
        same_exit = live['reason'] == twin['reason'] or {live['reason'], twin['reason']} <= {'signal', 'signal_exit', 'signal_flip'}
        entry_slip = live['entry_price'] / twin['entry_price'] - 1 if live['entry_price'] else None
        exit_slip = 1 - live['exit_price'] / twin['exit_price'] if live['exit_price'] and same_exit else None
        matched.append({**row, 'status': 'matched', 'cause': None, 'replay': twin, 'expected_pnl': round(cost * twin['return'], 4),
                        'entry_slip': entry_slip, 'exit_slip': exit_slip, 'same_exit': same_exit})
        if live['finished'] and not same_exit:
            flags['check'] += 1
            notes.append(f'{trade.get("symbol")} was sold for a different reason than in the replay '
                         f'({str(live["reason"]).replace("_", " ")} instead of {str(twin["reason"]).replace("_", " ")}).')
        for label, slip in (('bought', entry_slip), ('sold', exit_slip)):
            if slip is not None and slip > LARGE_SLIP:
                flags['check'] += 1
                notes.append(f'{trade.get("symbol")} was {label} {slip * 100:.2f}% worse than expected.')
    for twin in remaining:
        decision = by_hm.get(twin['entry_hm'])
        made, agree = bool(decision and decision['made']), bool(decision and decision['agree'])
        cause = ('no_decision' if not made else 'live_off' if not decision['live_on'] else 'price_feed' if not agree else 'unexplained')
        matched.append({'status': 'missed', 'cause': cause, 'symbol': twin['symbol'], 'side': twin['side'],
                        'time': _clock(twin['entry_hm']), 'live': None, 'replay': twin,
                        'expected_pnl': round((equity or 0) * twin['return'], 4)})
        flags[{'price_feed': 'check', 'live_off': 'off'}.get(cause, 'problem')] += 1
        notes.append(f'The replay bought {twin["symbol"]} at {_clock(twin["entry_hm"])} ET and the bot did not: '
                     + {'no_decision': 'it made no decision then.', 'live_off': 'Live money was off.',
                        'price_feed': 'its live prices were on the other side of the line.',
                        'unexplained': 'its own signal said to buy.'}[cause])
    matched.sort(key=lambda row: row.get('time') or '')
    grade = next((g for g in ('problem', 'off', 'check') if flags[g]), 'good')
    if not notes:
        notes.append('Every decision was made and every trade matched the rules.' if matched
                     else 'Every decision was made. The rules called for no trade.')
    return {**base, 'grade': grade, 'decisions': rows, 'trades': matched, 'live_pnl': round(live_pnl, 4),
            'expected_pnl': round(sum(row['expected_pnl'] for row in matched), 4), 'notes': notes}


def unscored(day, trades, incidents, now):
    trades = [t for t in trades if _filled(t)]
    return {'version': VERSION, 'day': day, 'computed_at': now.isoformat(), 'incidents': len(incidents), 'grade': 'no_data',
            'decisions': [], 'trades': [{'status': 'unscored', 'symbol': t.get('symbol'), 'side': t.get('side'),
                                         'live': _live_trade(t), 'replay': None} for t in trades],
            'live_pnl': round(sum(_number(t.get('realized_pl')) or 0 for t in trades), 4), 'expected_pnl': 0.0,
            'notes': ['Complete market data was never available, so this day could not be compared.']}


def summarize(cards):
    """Totals across scored days, oldest first."""
    scored = [c for c in cards if c['grade'] not in ('closed', 'no_data')]
    live = [t for c in cards for t in c['trades'] if t['live'] and t['live']['finished'] and t['live']['pnl'] is not None]
    slips = [t[key] for c in cards for t in c['trades'] for key in ('entry_slip', 'exit_slip') if t.get(key) is not None]
    decisions = [d for c in scored for d in c['decisions']]
    wins = sum(t['live']['pnl'] > 0 for t in live)
    trades = len(live)
    # Dollars are compared only over days that could be graded on both sides.
    graded = [c for c in cards if c['grade'] != 'no_data']
    return {'days': len(scored), 'from': cards[0]['day'] if cards else None, 'to': cards[-1]['day'] if cards else None,
            'grades': dict(Counter(c['grade'] for c in cards)),
            'trades': trades, 'wins': wins, 'win_rate': wins / trades if trades else None,
            'expected_win_rate': EXPECTED_WIN_RATE,
            'live_pnl': round(sum(c['live_pnl'] for c in graded), 2), 'expected_pnl': round(sum(c['expected_pnl'] for c in cards), 2),
            'average_slip': sum(slips) / len(slips) if slips else None, 'cost_assumption': COST_ASSUMPTION,
            'decisions_made': sum(d['made'] for d in decisions), 'decisions_expected': len(decisions),
            'decisions_agree': sum(d['agree'] for d in decisions),
            'judge_after_trades': JUDGE_AFTER_TRADES, 'enough_trades': trades >= JUDGE_AFTER_TRADES}


class ScorecardStore:
    """One JSON body per scored day, in a file separate from the trading ledger."""
    def __init__(self, path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS scorecards (day TEXT PRIMARY KEY, version INTEGER NOT NULL, body TEXT NOT NULL)')

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def save(self, card):
        with self.connect() as db:
            db.execute('INSERT INTO scorecards VALUES(?,?,?) ON CONFLICT(day) DO UPDATE SET version=excluded.version, body=excluded.body',
                       (card['day'], card['version'], json.dumps(card, sort_keys=True, allow_nan=False)))

    def scored_days(self):
        with self.connect() as db:
            return {row[0] for row in db.execute('SELECT day FROM scorecards WHERE version=?', (VERSION,))}

    def cards(self):
        with self.connect() as db:
            rows = db.execute('SELECT body FROM scorecards WHERE version=? ORDER BY day', (VERSION,)).fetchall()
        return [json.loads(row[0]) for row in rows]


class Scorecard:
    def __init__(self, bstore, feeds, path):
        self.bstore, self.feeds = bstore, feeds
        self.store = ScorecardStore(path)
        self._attempt = None
        self.error = None

    def first_day(self):
        """The first day the engine actually read the market; an install after hours is not a missed day."""
        return self.bstore.first_evaluated_day()

    def _bars(self, symbols, start, end, calendar):
        rows = self.feeds.stock_bars(symbols, 5, start, end, calendar, required=False, feed='sip')
        return {symbol: [signal.Bar5(b.end - timedelta(minutes=5), b.open, b.high, b.low, b.close, b.volume)
                         for b in rows.get(symbol, [])] for symbol in symbols}

    def refresh(self, now=None):
        """Score every finished session not scored yet. Returns the days added."""
        now = now or datetime.now(timezone.utc)
        if self._attempt is not None and now - self._attempt < RETRY:
            return []
        first = self.first_day()
        if first is None:
            return []
        self._attempt = now
        began = datetime.fromisoformat(first).replace(tzinfo=signal.ET)
        calendar = self.feeds.stock_calendar(began - timedelta(days=HISTORY_DAYS), now)
        done = self.store.scored_days()
        due = [day for day, row in calendar.items()
               if day >= first and day not in done and now >= row['close'] + AVAILABLE_AFTER][:MAX_DAYS_PER_RUN]
        if not due:
            self.error = None
            return []
        # Only the history the due days need, so an ordinary evening is one small read.
        since = max(min(calendar), (datetime.fromisoformat(due[0]) - timedelta(days=HISTORY_DAYS)).date().isoformat())
        window = {day: row for day, row in calendar.items() if since <= day <= due[-1]}
        end = calendar[due[-1]]['close']
        qqq = self._bars([signal.SIGNAL_SYMBOL], window[min(window)]['open'], end, window)[signal.SIGNAL_SYMBOL]
        etf_window = {day: calendar[day] for day in due}
        etf_rows = self._bars(sorted(signal.SYMBOLS.values()), calendar[due[0]]['open'], end, etf_window)
        etf = {}
        for symbol, bars in etf_rows.items():
            for bar in bars:
                etf.setdefault(bar.start.astimezone(signal.ET).date().isoformat(), {}).setdefault(symbol, {})[bar.hm] = bar
        sessions = signal.assemble_sessions(qqq, window)
        added, waiting = [], []
        for session in sessions:
            if session.day not in due:
                continue
            card = score_day(session.day, session, etf.get(session.day, {}), signal.previous_close(sessions, session.day),
                             signal.sigma_history(sessions, session.day), self.bstore.decisions_for_day(session.day),
                             self.bstore.trades_for_day(session.day), self.bstore.incidents_for_day(session.day),
                             self.bstore.equity_before(session.day), now)
            if card is None and now >= session.close + GIVE_UP_AFTER:
                card = unscored(session.day, self.bstore.trades_for_day(session.day), self.bstore.incidents_for_day(session.day), now)
            if card is None:
                waiting.append(session.day)
                continue
            self.store.save(card)
            added.append(session.day)
        self.error = f'Waiting for complete market data for {", ".join(waiting)}.' if waiting else None
        return added

    def view(self, days=30):
        """Saved results only; opening the page makes no market or broker call."""
        cards = self.store.cards()
        return {'status': 'available' if cards else 'waiting', 'version': VERSION, 'error': self.error,
                'summary': summarize(cards), 'days': cards[-days:][::-1]}
