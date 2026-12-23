"""The offline breakout backtest on synthetic bars (mechanics only, not market results)."""
import json
import random
from datetime import date, datetime, timedelta, timezone

import pytest

from pivot import breakout as sig
from research import breakout_backtest as bt


def synthetic(days=40, seed=3, etf=True, half_day=None, gap_day=None):
    rng = random.Random(seed)
    rows = {'QQQ': [], 'TQQQ': [], 'SQQQ': []}
    day, price, made = date(2026, 1, 5), 400.0, 0
    while made < days:
        if day.weekday() < 5:
            drift = rng.choice([0, 0, 0.0015, -0.0015])
            o = price
            tq, sq = 50.0, 20.0
            for hm in sig.START_KEYS:
                if day == half_day and hm >= 1300:
                    break
                c = o * (1 + rng.gauss(drift, 0.0015))
                start = datetime(day.year, day.month, day.day, hm // 100, hm % 100, tzinfo=sig.ET).astimezone(timezone.utc)
                if not (day == gap_day and hm == 1100):
                    rows['QQQ'].append({'t': start.isoformat().replace('+00:00', 'Z'), 'o': o, 'h': max(o, c) * 1.0005,
                                        'l': min(o, c) * 0.9995, 'c': c, 'v': rng.randint(1000, 9000)})
                r = c / o - 1
                tq_c, sq_c = tq * (1 + 3 * r), sq * (1 - 3 * r)
                for symbol, a, b in (('TQQQ', tq, tq_c), ('SQQQ', sq, sq_c)):
                    rows[symbol].append({'t': start.isoformat(), 'o': a, 'h': max(a, b) * 1.0005, 'l': min(a, b) * 0.9995, 'c': b, 'v': 10})
                tq, sq, o = tq_c, sq_c, c
            price = o
            made += 1
        day += timedelta(days=1)
    if not etf:
        rows.pop('TQQQ'), rows.pop('SQQQ')
    return rows


def test_backtest_matches_the_live_signal_functions_and_reports_statistics():
    data = synthetic()
    result = bt.run(data, cost=0.0003)
    assert result['sessions_used'] == 25 and result['trades_count'] == len(result['trades']) > 0
    assert not result['etf_prices_approximated'] and result['trades_missing_etf_prices'] == 0
    sessions, _ = bt.full_sessions(bt.load(data)['QQQ'])
    expected = []
    for i in range(15, len(sessions)):
        expected += [(t['side'], t['entry_hm'], t['exit_hm']) for t in sig.simulate_session(
            sessions[i], prev_close=sessions[i - 1].bars[-1].close, history=sessions[i - 14:i])]
    assert [(t['side'], t['entry_hm'], t['exit_hm']) for t in result['trades']] == expected
    multiple = 1.0
    for trade in result['trades']:
        assert trade['net'] == pytest.approx((trade['exit'] / trade['entry']) * (1 - 0.0003) / (1 + 0.0003) - 1)
        multiple *= 1 + trade['net']
    assert result['final_multiple'] == pytest.approx(multiple)
    assert -1 < result['max_drawdown'] <= 0 and 0 <= result['win_rate'] <= 1


def test_costs_reduce_returns_and_shorts_switch():
    data = synthetic(seed=9)
    cheap, dear = bt.run(data, cost=0.0003), bt.run(data, cost=0.0006)
    assert dear['final_multiple'] < cheap['final_multiple']
    longs = bt.run(data, shorts=False)
    assert all(t['side'] == 'long' for t in longs['trades'])


def test_half_days_and_gappy_days_are_skipped():
    half, gap = date(2026, 1, 20), date(2026, 1, 22)
    result = bt.run(synthetic(half_day=half, gap_day=gap))
    assert half.isoformat() in result['sessions_skipped'] and gap.isoformat() in result['sessions_skipped']
    assert all(t['day'] not in (half.isoformat(), gap.isoformat()) for t in result['trades'])


def test_without_etf_prices_uses_a_labeled_3x_approximation(tmp_path, capsys):
    data = synthetic(etf=False)
    result = bt.run(data)
    assert result['etf_prices_approximated'] is True
    path = tmp_path / 'bars.json'
    path.write_text(json.dumps({'bars': data}))
    bt.main([str(path), '--trades', str(tmp_path / 'trades.csv'), '--schedule', 'half_hourly'])
    report = json.loads(capsys.readouterr().out)
    assert report['schedule'] == 'half_hourly' and 'trades' not in report
    assert (tmp_path / 'trades.csv').read_text().startswith('day,')


def test_requires_qqq():
    with pytest.raises(ValueError):
        bt.load({'TQQQ': []})


def test_after_hours_prints_do_not_turn_a_half_day_into_a_full_session():
    # 2026-11-27 closed at 13:00, but extended-hours trading fills every bar to 16:00.
    rows, half = [], date(2026, 11, 27)
    for day in (date(2026, 11, 25), half, date(2026, 11, 30)):
        for hm in sig.START_KEYS:
            start = datetime(day.year, day.month, day.day, hm // 100, hm % 100, tzinfo=sig.ET).astimezone(timezone.utc)
            close = 105.0 if day == half and hm >= 1300 else 101.0
            rows.append({'t': start.isoformat(), 'o': close, 'h': close, 'l': close, 'c': close, 'v': 10})
    kept, skipped = bt.full_sessions(bt.load({'QQQ': rows})['QQQ'])
    assert skipped == [half.isoformat()] and [s.day for s in kept] == ['2026-11-25', '2026-11-30']
    every = bt.all_sessions(bt.load({'QQQ': rows})['QQQ'])
    assert every[1].complete and not every[1].full
    assert sig.previous_close(every, '2026-11-30') == 101.0, 'the 12:55 bar is the close, not the after-hours print'


@pytest.mark.parametrize('day,expected', [
    ('2019-07-03', True), ('2020-07-02', False), ('2021-07-02', False), ('2023-07-03', True), ('2025-07-03', True),
    ('2026-07-02', False), ('2024-11-29', True), ('2026-11-27', True), ('2026-11-20', False),
    ('2024-12-24', True), ('2026-12-24', True), ('2022-12-23', False), ('2026-12-23', False)])
def test_early_closes(day, expected):
    assert sig.early_close(date.fromisoformat(day)) is expected
