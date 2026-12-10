"""Pure Same-Day Breakout signal functions, including exact parity with the reference backtest."""
import random
from datetime import date, datetime, timedelta

import pytest

from pivot import breakout as sig
from pivot.breakout import ET, Bar5, Session


# ---------------------------------------------------------------- the reference, verbatim
def make_reference(D):
    trades = []

    def trade(e, x, pos, L):
        trades.append((pos, e, x))
        return (pos, e, x)

    def rule_noise(i, L, shorts):   # D = list of (date, bars) full sessions; bars=(hm_start,o,h,l,c,v)
        if i < 15: return []
        d, b = D[i]; op = b[0][1]; pc = D[i-1][1][-1][4]
        sig_ = {}
        for k in range(i-14, i):
            bb = D[k][1]; o0 = bb[0][1]
            for hm, o, h, l, c, v in bb: sig_.setdefault(hm, []).append(abs(c/o0-1))
        ub0 = max(op, pc); lb0 = min(op, pc); pos = 0; e = 0; out = []; pv = vv = 0; act = 0
        for j, (hm, o, h, l, c, v) in enumerate(b):
            if act is not None and act != pos:
                if pos: out.append(trade(e, o, pos, L))
                pos = act; e = o
            act = None
            if hm >= 1555:
                if pos: out.append(trade(e, o, pos, L)); pos = 0
                break
            tp = (h+l+c)/3; pv += tp*v; vv += v; vw = pv/vv
            s = sum(sig_.get(hm, [0]))/max(1, len(sig_.get(hm, [1])))
            ub = ub0*(1+s); lb = lb0*(1-s)
            if (hm+5) % 100 in (0, 30) and hm >= 955:
                if c > ub: act = 1
                elif shorts and c < lb: act = -1
                elif pos > 0 and c < max(ub, vw): act = 0
                elif pos < 0 and c > min(lb, vw): act = 0
        if pos: out.append(trade(e, b[-1][4], pos, L))
        return out
    return rule_noise


# ---------------------------------------------------------------- synthetic data
def synthetic_days(count=70, seed=7):
    rng = random.Random(seed)
    day, price, out = date(2026, 1, 5), 400.0, []
    while len(out) < count:
        if day.weekday() < 5:
            drift = rng.choice([0, 0, 0, 0.0009, -0.0009, 0.0018, -0.0018])
            price *= 1 + rng.gauss(0, 0.004)
            bars, o = [], price
            # Some days reverse mid-session so flips and same-day re-entries occur.
            reverse_at = rng.choice([None, None, 1100, 1200, 1300])
            for hm in sig.START_KEYS:
                if reverse_at and hm == reverse_at:
                    drift = -2 * drift if drift else rng.choice([0.002, -0.002])
                c = o * (1 + rng.gauss(drift, 0.0015))
                h = max(o, c) * (1 + abs(rng.gauss(0, 0.0006)))
                l = min(o, c) * (1 - abs(rng.gauss(0, 0.0006)))
                bars.append((hm, o, h, l, c, float(rng.randint(1000, 90000))))
                o = c * (1 + rng.gauss(0, 0.0002))
            price = bars[-1][4]
            out.append((day, bars))
        day += timedelta(days=1)
    return out


def to_session(day, rows):
    open_ = datetime(day.year, day.month, day.day, 9, 30, tzinfo=ET)
    bars = tuple(Bar5(datetime(day.year, day.month, day.day, hm // 100, hm % 100, tzinfo=ET), o, h, l, c, v)
                 for hm, o, h, l, c, v in rows)
    return Session(day.isoformat(), open_, open_.replace(hour=16, minute=0), bars)


def ours(D, schedule_name='reference', shorts=True):
    sessions = [to_session(d, rows) for d, rows in D]
    result = []
    for i in range(15, len(sessions)):
        trades = sig.simulate_session(sessions[i], prev_close=sessions[i - 1].bars[-1].close,
                                      history=sessions[i - 14:i], schedule_name=schedule_name, shorts=shorts)
        result.extend((i, t) for t in trades)
    return result


def reference_trades(D, shorts):
    rule = make_reference(D)
    result = []
    for i in range(len(D)):
        opens = {row[1]: row[0] for row in D[i][1]}
        for pos, e, x in rule(i, 3, shorts):
            exit_hm = opens.get(x, D[i][1][-1][0])
            result.append((i, {'side': 'long' if pos > 0 else 'short', 'entry_hm': opens[e], 'exit_hm': exit_hm,
                               'entry': e, 'exit': x}))
    return result


@pytest.mark.parametrize('shorts', [True, False])
@pytest.mark.parametrize('seed', [7, 11, 2026])
def test_exact_parity_with_reference_backtest(shorts, seed):
    D = synthetic_days(70, seed)
    expected = reference_trades(D, shorts)
    actual = [(i, {k: t[k] for k in ('side', 'entry_hm', 'exit_hm', 'entry', 'exit')}) for i, t in ours(D, shorts=shorts)]
    assert len(expected) >= 10, 'synthetic data must produce trades'
    if shorts:
        assert any(t['side'] == 'short' for _, t in expected) and any(t['side'] == 'long' for _, t in expected)
        # Same-day re-entries occur (two trades in one session).
        pairs = [(a, b) for (ia, a), (ib, b) in zip(expected, expected[1:]) if ia == ib]
        assert pairs, 'dataset should exercise same-day re-entry'
    assert actual == expected


def test_reference_schedule_is_what_the_reference_expression_selects():
    # (hm + 5) % 100 on HHMM integers: 0955 + 5 = 960, so only HH:25 bars qualify.
    assert sig.SCHEDULES['reference'] == (1025, 1125, 1225, 1325, 1425, 1525)
    assert sig.SCHEDULES['half_hourly'] == (955, 1025, 1055, 1125, 1155, 1225, 1255, 1325, 1355, 1425, 1455, 1525)
    assert sig.DEFAULT_SCHEDULE == 'reference'
    assert [sig.end_of(hm) for hm in sig.SCHEDULES['reference']] == [1030, 1130, 1230, 1330, 1430, 1530]
    assert len(sig.START_KEYS) == sig.FULL_SESSION_BARS == 78


def test_half_hourly_schedule_decides_at_ten_and_diverges_from_reference():
    D = synthetic_days(70, 7)
    half = ours(D, 'half_hourly')
    assert any(t['entry_hm'] == 1000 for _, t in half) or any(t['exit_hm'] in (1000, 1100) for _, t in half)
    assert [t for _, t in half] != [t for _, t in ours(D, 'reference')]


# ---------------------------------------------------------------- helpers for unit tests
def flat_history(n=14, start=date(2026, 3, 2), move=0.004):
    """n full sessions whose every bar closes `move` above that session's open (sigma == move)."""
    sessions, day = [], start
    while len(sessions) < n:
        if day.weekday() < 5:
            rows = [(hm, 100.0, 100.0 * (1 + move) + 0.01, 99.9, 100.0 * (1 + move), 1000.0) for hm in sig.START_KEYS]
            sessions.append(to_session(day, rows))
        day += timedelta(days=1)
    return sessions


def today(prices, day=date(2026, 4, 1), volume=1000.0, open_=100.0):
    """A session whose bar k closes at prices[k] (opens at the previous close)."""
    rows, o = [], open_
    for hm, c in zip(sig.START_KEYS, prices):
        rows.append((hm, o, max(o, c) + 0.01, min(o, c) - 0.01, c, volume))
        o = c
    return to_session(day, rows)


def index(hm):
    return sig.START_KEYS.index(hm)


def test_levels_ub_lb_vwap_and_sigma():
    history = flat_history()
    sigma = sig.sigma_profile(history)
    assert sigma[1025] == pytest.approx(0.004)
    s = today([100.0] * 78)
    rows = sig.levels(s.bars, 100.0, 99.0, sigma)
    assert rows[0]['ub'] == pytest.approx(100.0 * 1.004) and rows[0]['lb'] == pytest.approx(99.0 * 0.996)
    tp = (s.bars[0].high + s.bars[0].low + s.bars[0].close) / 3
    assert rows[0]['vwap'] == pytest.approx(tp)


def decide_at(prices, hm, position='flat', prev_close=100.0, shorts=True, history=None, schedule_name='reference'):
    s = today(prices)
    return sig.decide(position, s, prev_close=prev_close, history=history if history is not None else flat_history(),
                      decision_hm=hm, schedule_name=schedule_name, shorts=shorts)


def test_enter_long_on_close_above_upper_band():
    prices = [100.0] * index(1025) + [100.6]
    result = decide_at(prices, 1025)
    assert result['action'] == 'enter_long' and result['target'] == 'long'
    assert result['ub'] == pytest.approx(100.4) and result['close'] == 100.6 and result['bars_used'] == index(1025) + 1
    assert result['bar_end'].endswith('10:30:00-04:00')


def test_enter_short_on_close_below_lower_band_and_shorts_switch():
    prices = [100.0] * index(1025) + [99.4]
    assert decide_at(prices, 1025)['action'] == 'enter_short'
    assert decide_at(prices, 1025, shorts=False)['action'] == 'none'


def test_exit_long_when_close_falls_below_max_ub_vwap_and_hold_above():
    prices = [100.0] * index(1025) + [100.2]
    assert decide_at(prices, 1025, position='long')['action'] == 'exit'
    assert decide_at([100.0] * index(1025) + [100.6], 1025, position='long')['action'] == 'hold'


def test_exit_short_and_flips():
    inside = [100.0] * index(1025) + [100.1]
    assert decide_at(inside, 1025, position='short')['action'] == 'exit'
    assert decide_at([100.0] * index(1025) + [100.6], 1025, position='short')['action'] == 'flip_to_long'
    assert decide_at([100.0] * index(1025) + [99.4], 1025, position='long')['action'] == 'flip_to_short'
    assert decide_at([100.0] * index(1025) + [99.4], 1025, position='short')['action'] == 'hold'


def test_no_decision_off_schedule_or_on_half_days():
    prices = [100.0] * 50
    assert decide_at(prices, 1030)['action'] == 'skip'
    s = today([100.0] * index(1025) + [100.6])
    half = Session(s.day, s.open, s.open.replace(hour=13, minute=0), s.bars)
    result = sig.decide('flat', half, prev_close=100.0, history=flat_history(), decision_hm=1025)
    assert result['action'] == 'skip' and 'full regular session' in result['reason']


def test_missing_bars_and_incomplete_data_skip():
    s = today([100.0] * index(1025) + [100.6])
    gap = Session(s.day, s.open, s.close, s.bars[:10] + s.bars[11:])
    assert sig.decide('flat', gap, prev_close=100.0, history=flat_history(), decision_hm=1025)['action'] == 'skip'
    early = Session(s.day, s.open, s.close, s.bars[:index(1025)])  # decision bar not completed yet
    result = sig.decide('flat', early, prev_close=100.0, history=flat_history(), decision_hm=1025)
    assert result['action'] == 'skip' and 'incomplete' in result['reason']


def test_fewer_than_fourteen_prior_sessions_means_no_trading():
    prices = [100.0] * index(1025) + [100.6]
    result = decide_at(prices, 1025, history=flat_history(13))
    assert result['action'] == 'skip' and 'fewer than 14' in result['reason']
    assert sig.sigma_history(flat_history(13), '2026-04-01') is None
    assert len(sig.sigma_history(flat_history(20), '2026-04-01')) == 14


def test_prev_close_required():
    result = decide_at([100.0] * index(1025) + [100.6], 1025, prev_close=None)
    assert result['action'] == 'skip' and 'previous session close' in result['reason']


def test_zero_volume_has_no_vwap_and_skips():
    s = today([100.0] * index(1025) + [100.6])
    zero = Session(s.day, s.open, s.close, tuple(Bar5(b.start, b.open, b.high, b.low, b.close, 0.0) for b in s.bars))
    assert sig.decide('flat', zero, prev_close=100.0, history=flat_history(), decision_hm=1025)['action'] == 'skip'


def test_assemble_sessions_marks_half_days_and_gaps_and_drops_outside_bars():
    full = to_session(date(2026, 4, 1), [(hm, 100, 101, 99, 100, 10) for hm in sig.START_KEYS])
    half_day = date(2026, 11, 27)
    half_rows = [(hm, 100, 101, 99, 100, 10) for hm in sig.START_KEYS if hm < 1300]
    half = to_session(half_day, half_rows)
    calendar = {full.day: {'open': full.open, 'close': full.close},
                half.day: {'open': half.open, 'close': half.open.replace(hour=13, minute=0)}}
    extra = Bar5(full.open.replace(hour=16, minute=5), 100, 101, 99, 100, 1)       # after the close
    misaligned = Bar5(full.open.replace(minute=32), 100, 101, 99, 100, 1)          # not on the 5-minute grid
    sessions = sig.assemble_sessions(list(full.bars[:-1]) + list(half.bars) + [extra, misaligned], calendar)
    by_day = {s.day: s for s in sessions}
    assert by_day[full.day].full and not by_day[full.day].complete  # last bar missing
    assert not by_day[half.day].full and by_day[half.day].complete
    with pytest.raises(ValueError):
        sig.assemble_sessions([full.bars[0], full.bars[0]], calendar)


def test_previous_close_needs_the_closing_bar():
    a = to_session(date(2026, 3, 30), [(hm, 100, 101, 99, 100 + hm / 10000, 10) for hm in sig.START_KEYS])
    b = to_session(date(2026, 3, 31), [(hm, 100, 101, 99, 100, 10) for hm in sig.START_KEYS][:-1])
    assert sig.previous_close([a], '2026-03-31') == pytest.approx(100.1555)
    assert sig.previous_close([a, b], '2026-04-01') is None


def test_simulation_flattens_at_1555_and_re_enters_after_exit():
    history = flat_history()
    prices = [100.0] * 78
    prices[index(1025)] = 100.6   # 10:30: enter long (fills at the 10:30 bar open)
    prices[index(1125)] = 100.0   # 11:30: back inside -> exit
    prices[index(1225)] = 100.7   # 12:30: re-enter long
    for k in range(index(1225) + 1, 78):
        prices[k] = 100.8         # stays above the band to the end
    trades = sig.simulate_session(today(prices), prev_close=100.0, history=history)
    assert [(t['side'], t['entry_hm'], t['exit_hm'], t['exit_reason']) for t in trades] == [
        ('long', 1030, 1130, 'signal'), ('long', 1230, 1555, 'flatten_1555')]


def test_simulation_flips_long_to_short_at_one_bar_open():
    prices = [100.0] * 78
    prices[index(1025)] = 100.6   # 10:30 -> long
    for k in range(index(1025) + 1, index(1125)):
        prices[k] = 100.6
    prices[index(1125)] = 99.0    # 11:30 -> below the lower band: flip to short at the 11:30 open
    for k in range(index(1125) + 1, 78):
        prices[k] = 99.0
    trades = sig.simulate_session(today(prices), prev_close=100.0, history=flat_history())
    assert [(t['side'], t['entry_hm'], t['exit_hm']) for t in trades] == [('long', 1030, 1130), ('short', 1130, 1555)]
    assert sig.simulate_session(today(prices), prev_close=100.0, history=flat_history(), shorts=False)[0]['exit_hm'] == 1130


def test_bar_completeness_uses_only_bars_through_the_decision_bar():
    prices = [100.0] * index(1025) + [100.6] + [90.0] * 5
    result = decide_at(prices, 1025)
    assert result['action'] == 'enter_long' and result['bars_used'] == index(1025) + 1


def test_bar_validation():
    with pytest.raises(ValueError):
        Bar5(datetime(2026, 4, 1, 9, 30), 1, 1, 1, 1, 1)  # naive
    with pytest.raises(ValueError):
        Bar5(datetime(2026, 4, 1, 9, 30, tzinfo=ET), 1, 0.5, 1, 1, 1)  # high < open
    with pytest.raises(ValueError):
        sig.decide('sideways', today([100.0]), prev_close=1, history=None, decision_hm=1025)
