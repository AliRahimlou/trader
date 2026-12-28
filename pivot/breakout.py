"""Same-Day Breakout: pure signal functions. No I/O, no clock, no broker.

QQQ five-minute bars, regular session only, keyed by bar START time (the bar
that starts 10:25 closes at 10:30). For each full session:

    open        = the 09:30 bar's open
    prev_close  = the previous regular session's last close
    sigma[t]    = mean over the previous 14 full sessions of |close_t / session_open - 1|
    UB[t]       = max(open, prev_close) * (1 + sigma[t])
    LB[t]       = min(open, prev_close) * (1 - sigma[t])
    VWAP[t]     = sum(((h + l + c) / 3) * v) / sum(v) over the session's bars so far

At each decision bar, in this order (the reference function with shorts=True):
    close > UB                          -> target LONG  (buy TQQQ)
    close < LB (and shorts enabled)     -> target SHORT (buy SQQQ, never a short sale)
    long  and close < max(UB, VWAP)     -> target FLAT
    short and close > min(LB, VWAP)     -> target FLAT
    otherwise                           -> keep the current holding
Anything held at 15:55 is sold. Nothing is held overnight.

Decision schedule. The reference backtest selects decision bars with
``(hm + 5) % 100 in (0, 30) and hm >= 955`` on integer HHMM start keys. Because
0955 + 5 is 960, not 1000, that expression is only true for bars starting at
HH:25, so the backtested system decides at the closes of 10:30, 11:30 ... 15:30.
``SCHEDULES['reference']`` reproduces that exactly and is the default, so live
trading matches the evidence. ``SCHEDULES['half_hourly']`` (10:00, 10:30 ...
15:30, as the build prompt words it) is available but has not been backtested.
"""
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from math import isfinite
from zoneinfo import ZoneInfo

ET = ZoneInfo('America/New_York')
BAR_MINUTES = 5
LOOKBACK_SESSIONS = 14
FULL_OPEN, FULL_CLOSE = time(9, 30), time(16, 0)
FULL_SESSION_BARS = 78
FLATTEN_HM = 1555
SIGNAL_SYMBOL = 'QQQ'
LONG_SYMBOL, SHORT_SYMBOL = 'TQQQ', 'SQQQ'
SYMBOLS = {'long': LONG_SYMBOL, 'short': SHORT_SYMBOL}


def _start_keys():
    keys, at = [], datetime(2000, 1, 1, 9, 30)
    while at.time() < FULL_CLOSE:
        keys.append(at.hour * 100 + at.minute)
        at += timedelta(minutes=BAR_MINUTES)
    return tuple(keys)


START_KEYS = _start_keys()  # 930, 935, ... 1555 (78 bars)
SCHEDULES = {
    # Exactly the bars the reference expression selects: starts 10:25 ... 15:25.
    'reference': tuple(hm for hm in START_KEYS if (hm + 5) % 100 in (0, 30) and hm >= 955 and hm < FLATTEN_HM),
    # Every half hour from the 10:00 close to the 15:30 close (starts 09:55, 10:25 ... 15:25).
    'half_hourly': tuple(hm for hm in START_KEYS if hm >= 955 and hm < FLATTEN_HM and hm % 100 in (25, 55)),
}
DEFAULT_SCHEDULE = 'reference'


def early_close(day):
    """True on the scheduled 13:00 New York closes: July 3, the Friday after Thanksgiving, December 24.

    Offline tools have no exchange calendar. After-hours prints fill the
    13:00-16:00 bars on these days, so bar counts alone make them look like full
    sessions. The live engine uses the broker calendar and never needs this.
    When the holiday falls on a weekend the day before it is either a full
    holiday (no bars at all) or an ordinary session.
    """
    weekday = day.weekday()
    if day.month == 7 and day.day == 3:
        return weekday <= 3       # July 4 is Tuesday to Friday
    if day.month == 12 and day.day == 24:
        return weekday <= 3       # Christmas is Tuesday to Friday
    return day.month == 11 and weekday == 4 and 23 <= day.day <= 29


def hm_of(at):
    """Integer HHMM of an aware datetime in New York time."""
    local = at.astimezone(ET)
    return local.hour * 100 + local.minute


def end_of(start_hm):
    """HHMM at which the bar starting at ``start_hm`` closes."""
    at = datetime(2000, 1, 1, start_hm // 100, start_hm % 100) + timedelta(minutes=BAR_MINUTES)
    return at.hour * 100 + at.minute


def schedule(name):
    if name not in SCHEDULES:
        raise ValueError('Unknown decision schedule')
    return SCHEDULES[name]


@dataclass(frozen=True)
class Bar5:
    """One five-minute bar keyed by its START time (aware)."""
    start: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float

    def __post_init__(self):
        if self.start.tzinfo is None or self.start.utcoffset() is None:
            raise ValueError('Bar start must include a timezone')
        values = (self.open, self.high, self.low, self.close, self.volume)
        if not all(isinstance(v, (int, float)) and isfinite(v) for v in values) or self.volume < 0:
            raise ValueError('Invalid bar values')
        if not 0 < self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high:
            raise ValueError('Invalid OHLC ordering')

    @property
    def hm(self):
        return hm_of(self.start)

    @property
    def end(self):
        return self.start + timedelta(minutes=BAR_MINUTES)


@dataclass(frozen=True)
class Session:
    day: str
    open: datetime
    close: datetime
    bars: tuple

    @property
    def full(self):
        """A full regular session: 09:30-16:00 New York. Early closes are not full."""
        return self.open.astimezone(ET).time() == FULL_OPEN and self.close.astimezone(ET).time() == FULL_CLOSE

    def expected_starts(self, until=None):
        starts, at = [], self.open
        while at < self.close and (until is None or at < until):
            starts.append(at)
            at += timedelta(minutes=BAR_MINUTES)
        return starts

    @property
    def complete(self):
        """Every five-minute bar from the open to the close is present, nothing extra."""
        return [b.start for b in self.bars] == self.expected_starts()

    def prefix_complete(self, count):
        """The first ``count`` bars are exactly the first ``count`` expected starts."""
        return (len(self.bars) >= count
                and [b.start for b in self.bars[:count]] == self.expected_starts()[:count])


def assemble_sessions(bars, calendar):
    """Group bars into calendar sessions; bars outside a session or misaligned are dropped.

    ``calendar`` maps 'YYYY-MM-DD' to {'open': aware datetime, 'close': aware datetime}.
    Bars must be unique per start time. Returns sessions in date order (every
    calendar day is returned, even with no bars, so completeness is explicit).
    """
    by_day = {day: [] for day in calendar}
    seen = set()
    for bar in sorted(bars, key=lambda b: b.start):
        if bar.start in seen:
            raise ValueError('Duplicate bar start')
        seen.add(bar.start)
        day = bar.start.astimezone(ET).date().isoformat()
        session = calendar.get(day)
        if session is None or not session['open'] <= bar.start < session['close']:
            continue
        if (bar.start - session['open']).total_seconds() % (BAR_MINUTES * 60):
            continue
        by_day[day].append(bar)
    return [Session(day, calendar[day]['open'], calendar[day]['close'], tuple(by_day[day]))
            for day in sorted(calendar)]


def sigma_history(sessions, before_day, lookback=LOOKBACK_SESSIONS):
    """The last ``lookback`` full, complete sessions strictly before ``before_day``."""
    usable = [s for s in sessions if s.day < before_day and s.full and s.complete]
    return usable[-lookback:] if len(usable) >= lookback else None


def sigma_profile(history):
    """hm -> mean |close / session open - 1| over the history (the reference's ``sig``)."""
    values = {}
    for session in history:
        first_open = session.bars[0].open
        for bar in session.bars:
            values.setdefault(bar.hm, []).append(abs(bar.close / first_open - 1))
    return {hm: sum(v) / max(1, len(v)) for hm, v in values.items()}


def previous_close(sessions, day):
    """Last close of the previous calendar session, if its closing bar is present."""
    earlier = [s for s in sessions if s.day < day]
    if not earlier:
        return None
    previous = earlier[-1]
    if not previous.bars or previous.bars[-1].end != previous.close:
        return None
    return previous.bars[-1].close


def levels(bars, open_price, prev_close, sigma):
    """Per-bar UB, LB, VWAP and sigma for the session's bars so far (no decision)."""
    output, pv, vv = [], 0.0, 0.0
    ub0, lb0 = max(open_price, prev_close), min(open_price, prev_close)
    for bar in bars:
        pv += (bar.high + bar.low + bar.close) / 3 * bar.volume
        vv += bar.volume
        s = sigma.get(bar.hm)
        output.append({'hm': bar.hm, 'start': bar.start.isoformat(), 'end': bar.end.isoformat(), 'close': bar.close,
                       'vwap': pv / vv if vv > 0 else None, 'sigma': s,
                       'ub': ub0 * (1 + s) if s is not None else None,
                       'lb': lb0 * (1 - s) if s is not None else None})
    return output


def target(position, close, ub, lb, vwap, shorts=True):
    """The reference's ``act`` at a decision bar: 'long', 'short', 'flat' or None (keep)."""
    if close > ub:
        return 'long'
    if shorts and close < lb:
        return 'short'
    if position == 'long' and close < max(ub, vwap):
        return 'flat'
    if position == 'short' and close > min(lb, vwap):
        return 'flat'
    return None


def action_for(position, wanted):
    """Translate (current position, target) into an engine action."""
    if wanted is None or wanted == position:
        return 'hold' if position != 'flat' else 'none'
    if wanted == 'flat':
        return 'exit'
    if position == 'flat':
        return 'enter_' + wanted
    return 'flip_to_' + wanted


def decide(position, session, *, prev_close, history, decision_hm, schedule_name=DEFAULT_SCHEDULE, shorts=True):
    """One decision at the close of the bar starting ``decision_hm``.

    ``session`` holds today's bars so far (completed bars only). Returns a dict
    with ``action`` in {'enter_long', 'enter_short', 'exit', 'flip_to_long',
    'flip_to_short', 'hold', 'none', 'skip'} and every input used, so the record
    alone can reproduce the decision. Missing or incomplete data -> 'skip'.
    """
    if position not in ('flat', 'long', 'short'):
        raise ValueError('Unknown position state')
    record = {'position': position, 'decision_hm': decision_hm, 'decision_end_hm': end_of(decision_hm),
              'schedule': schedule_name, 'shorts_enabled': bool(shorts), 'day': session.day,
              'open': None, 'prev_close': prev_close, 'close': None, 'sigma': None, 'ub': None, 'lb': None,
              'vwap': None, 'bars_used': 0, 'history_days': [s.day for s in history] if history else [],
              'target': None, 'action': 'skip', 'reason': None}

    def skip(reason):
        record.update(action='skip', reason=reason)
        return record

    if decision_hm not in schedule(schedule_name):
        return skip('not a decision bar for this schedule')
    if not session.full:
        return skip('not a full regular session (early close or irregular hours)')
    if history is None or len(history) < LOOKBACK_SESSIONS:
        return skip(f'fewer than {LOOKBACK_SESSIONS} prior full sessions with complete bars')
    if prev_close is None:
        return skip('previous session close is unavailable')
    index = START_KEYS.index(decision_hm)
    count = index + 1
    if not session.prefix_complete(count):
        return skip('bars from the open through the decision bar are missing or incomplete')
    bars = session.bars[:count]
    sigma = sigma_profile(history)
    if decision_hm not in sigma:
        return skip('sigma history lacks this bar time')
    rows = levels(bars, bars[0].open, prev_close, sigma)
    last = rows[-1]
    if last['vwap'] is None:
        return skip('no volume yet; VWAP undefined')
    wanted = target(position, last['close'], last['ub'], last['lb'], last['vwap'], shorts)
    record.update(open=bars[0].open, close=last['close'], sigma=last['sigma'], ub=last['ub'], lb=last['lb'],
                  vwap=last['vwap'], bars_used=count, bar_start=last['start'], bar_end=last['end'],
                  target=wanted, action=action_for(position, wanted),
                  reason={'long': 'close above upper band', 'short': 'close below lower band',
                          'flat': 'breakout faded (close back inside VWAP/band)', None: 'no change'}[wanted])
    return record


def simulate_session(session, *, prev_close, history, schedule_name=DEFAULT_SCHEDULE, shorts=True):
    """Backtest one session with the reference's timing, using ``decide`` for every decision.

    A target set at a decision bar is applied at the NEXT bar's open; at the
    15:55 bar anything held is closed at that bar's open. Returns trades as
    dicts with side, entry/exit bar start HHMM and QQQ prices.
    """
    trades, position, entry, entry_hm, pending = [], 'flat', None, None, None
    decision_bars = set(schedule(schedule_name))
    bars = session.bars
    for j, bar in enumerate(bars):
        if pending is not None and pending != position:
            if position != 'flat':
                trades.append({'side': position, 'entry_hm': entry_hm, 'exit_hm': bar.hm,
                               'entry': entry, 'exit': bar.open, 'exit_reason': 'signal'})
            position, entry, entry_hm = pending, bar.open, bar.hm
            if position == 'flat':
                entry = entry_hm = None
        pending = None
        if bar.hm >= FLATTEN_HM:
            if position != 'flat':
                trades.append({'side': position, 'entry_hm': entry_hm, 'exit_hm': bar.hm,
                               'entry': entry, 'exit': bar.open, 'exit_reason': 'flatten_1555'})
                position = 'flat'
            break
        if bar.hm in decision_bars:
            partial = Session(session.day, session.open, session.close, bars[:j + 1])
            result = decide(position, partial, prev_close=prev_close, history=history,
                            decision_hm=bar.hm, schedule_name=schedule_name, shorts=shorts)
            if result['action'] != 'skip':
                pending = result['target']
    if position != 'flat':
        trades.append({'side': position, 'entry_hm': entry_hm, 'exit_hm': bars[-1].hm,
                       'entry': entry, 'exit': bars[-1].close, 'exit_reason': 'session_end'})
    return trades
