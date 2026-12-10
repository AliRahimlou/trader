"""Offline Same-Day Breakout backtest from a JSON file of five-minute bars.

Usage:
    python -m research.breakout_backtest bars.json [--cost 0.0003] [--schedule reference|half_hourly]
                                                   [--no-shorts] [--trades out.csv]

Input JSON (either form):
    {"QQQ": [{"t": "2026-01-05T14:30:00Z", "o": .., "h": .., "l": .., "c": .., "v": ..}, ...],
     "TQQQ": [...], "SQQQ": [...]}                        # TQQQ/SQQQ optional
    {"bars": {"QQQ": [...], "TQQQ": [...], "SQQQ": [...]}}  # Alpaca /v2/stocks/bars shape

``t`` is the bar START time (Alpaca convention). Signals use QQQ through
``pivot.breakout`` (the same functions the live engine uses). Fills are at the
next bar's open, exactly like the reference backtest: with TQQQ/SQQQ bars
present, the ETF's own open at that bar time is used; without them a 3x / -3x
QQQ approximation is used and reported as such. Each trade uses the whole
equity; ``cost`` is charged per side as a fraction of notional.

Sessions: only full regular sessions (78 bars from 09:30 to 15:55 starts) with no
missing bar are kept, so half days and gappy days are skipped. As in the
reference, ``prev_close`` is the previous KEPT session's last close and the first
15 kept sessions are warm-up. (Live trading uses the previous calendar
session's close; the two differ only after a skipped session.)

This is research tooling: synthetic or historical results are not a promise of
future returns.
"""
import argparse
import csv
import json
import sys
from collections import defaultdict
from datetime import datetime, time
from math import isfinite

from pivot import breakout as sig

WARMUP = 15  # the reference returns no trades for i < 15


def _bar(row):
    start = datetime.fromisoformat(str(row['t']).replace('Z', '+00:00'))
    return sig.Bar5(start, float(row['o']), float(row['h']), float(row['l']), float(row['c']), float(row.get('v', 0)))


def load(path_or_data):
    data = path_or_data
    if not isinstance(data, dict):
        with open(path_or_data) as source:
            data = json.load(source)
    bars = data.get('bars', data)
    if 'QQQ' not in bars:
        raise ValueError('The file must contain QQQ bars')
    return {symbol: [_bar(row) for row in rows] for symbol, rows in bars.items() if symbol in ('QQQ', 'TQQQ', 'SQQQ')}


def full_sessions(bars):
    """Full, gap-free regular sessions in date order (half days and gappy days dropped)."""
    by_day = defaultdict(list)
    for bar in bars:
        local = bar.start.astimezone(sig.ET)
        if time(9, 30) <= local.time() < time(16, 0):
            by_day[local.date()].append(bar)
    sessions, skipped = [], []
    for day in sorted(by_day):
        open_ = datetime.combine(day, time(9, 30), sig.ET)
        session = sig.Session(day.isoformat(), open_, datetime.combine(day, time(16, 0), sig.ET),
                              tuple(sorted(by_day[day], key=lambda b: b.start)))
        (sessions if session.complete else skipped).append(session)
    return sessions, [s.day for s in skipped]


def run(data, *, cost=0.0003, schedule_name=sig.DEFAULT_SCHEDULE, shorts=True):
    series = load(data)
    sessions, skipped = full_sessions(series['QQQ'])
    etf = {symbol: {b.start: b for b in series.get(symbol, [])} for symbol in ('TQQQ', 'SQQQ')}
    approximated = not etf['TQQQ'] or (shorts and not etf['SQQQ'])
    trades, missing_prices = [], 0
    for i in range(WARMUP, len(sessions)):
        session = sessions[i]
        for trade in sig.simulate_session(session, prev_close=sessions[i - 1].bars[-1].close,
                                          history=sessions[i - 14:i], schedule_name=schedule_name, shorts=shorts):
            symbol = sig.SYMBOLS[trade['side']]
            entry_at = datetime.combine(datetime.fromisoformat(session.day).date(),
                                        time(trade['entry_hm'] // 100, trade['entry_hm'] % 100), sig.ET)
            exit_at = datetime.combine(datetime.fromisoformat(session.day).date(),
                                       time(trade['exit_hm'] // 100, trade['exit_hm'] % 100), sig.ET)
            if etf[symbol]:
                entry_bar, exit_bar = etf[symbol].get(entry_at), etf[symbol].get(exit_at)
                if entry_bar is None or exit_bar is None:
                    missing_prices += 1
                    continue
                entry_price = entry_bar.open
                exit_price = exit_bar.close if trade['exit_reason'] == 'session_end' else exit_bar.open
                gross = exit_price / entry_price - 1
            else:
                entry_price, exit_price = trade['entry'], trade['exit']
                gross = (3 if trade['side'] == 'long' else -3) * (exit_price / entry_price - 1)
            net = (1 + gross) * (1 - cost) / (1 + cost) - 1
            trades.append({'day': session.day, 'side': trade['side'], 'symbol': symbol, 'entry_hm': trade['entry_hm'],
                           'exit_hm': trade['exit_hm'], 'entry': entry_price, 'exit': exit_price,
                           'gross': gross, 'net': net, 'exit_reason': trade['exit_reason']})
    result = statistics(trades, sessions[WARMUP:] if len(sessions) > WARMUP else [])
    result.update(schedule=schedule_name, shorts_enabled=shorts, cost_per_side=cost, sessions_used=max(0, len(sessions) - WARMUP),
                  sessions_skipped=skipped, trades_missing_etf_prices=missing_prices, etf_prices_approximated=approximated,
                  trades=trades)
    return result


def statistics(trades, sessions):
    equity, peak, worst = 1.0, 1.0, 0.0
    by_year = defaultdict(lambda: 1.0)
    for trade in trades:
        equity *= 1 + trade['net']
        by_year[trade['day'][:4]] *= 1 + trade['net']
        peak = max(peak, equity)
        worst = min(worst, equity / peak - 1)
    if sessions:
        first = datetime.fromisoformat(sessions[0].day)
        last = datetime.fromisoformat(sessions[-1].day)
        years = max((last - first).days, 1) / 365.25
    else:
        years = 0
    wins = [t['net'] for t in trades if t['net'] > 0]
    losses = [t['net'] for t in trades if t['net'] <= 0]
    cagr = equity ** (1 / years) - 1 if years and equity > 0 else None
    return {'final_multiple': equity, 'total_return': equity - 1, 'cagr': cagr if cagr is None or isfinite(cagr) else None,
            'max_drawdown': worst, 'trades_count': len(trades), 'years': years,
            'trades_per_year': len(trades) / years if years else None,
            'win_rate': len(wins) / len(trades) if trades else None,
            'average_win': sum(wins) / len(wins) if wins else None,
            'average_loss': sum(losses) / len(losses) if losses else None,
            'by_year': {year: value - 1 for year, value in sorted(by_year.items())}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('bars')
    parser.add_argument('--cost', type=float, default=0.0003, help='cost per side as a fraction (0.0003 = 0.03%%)')
    parser.add_argument('--schedule', choices=sorted(sig.SCHEDULES), default=sig.DEFAULT_SCHEDULE)
    parser.add_argument('--no-shorts', action='store_true')
    parser.add_argument('--trades', help='write the trade list to this CSV file')
    args = parser.parse_args(argv)
    result = run(args.bars, cost=args.cost, schedule_name=args.schedule, shorts=not args.no_shorts)
    trades = result.pop('trades')
    if args.trades:
        with open(args.trades, 'w', newline='') as target:
            writer = csv.DictWriter(target, fieldnames=list(trades[0]) if trades else ['day'])
            writer.writeheader()
            writer.writerows(trades)
    json.dump(result, sys.stdout, indent=2, default=str)
    print()


if __name__ == '__main__':
    main()
