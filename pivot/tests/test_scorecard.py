"""Daily scorecard: replay, grading, storage and API. No network, no broker."""
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from pivot import breakout as sig
from pivot.api import create_app
from pivot.breakout import ET, Bar5
from pivot.breakout_store import BreakoutStore
from pivot.models import Bar
from pivot.scorecard import RETRY, Scorecard, score_day, summarize
from pivot.service import Service
from pivot.store import Store
from pivot.tests.test_breakout_engine import FakeBroker, breakout_up, fade, rig  # noqa: F401

DAY = date(2026, 4, 15)


def when(day, hm):
    return datetime(day.year, day.month, day.day, hm // 100, hm % 100, tzinfo=ET)


def bars(day, closes, low=None):
    """78 bars whose opens continue the previous close."""
    output, opened = [], closes[0]
    for hm, close in zip(sig.START_KEYS, closes):
        output.append(Bar5(when(day, hm), opened, max(opened, close), min(opened, close, (low or {}).get(hm, close)), close, 1000.0))
        opened = close
    return tuple(output)


def path(changes, start=100.0):
    """A close per bar: ``changes`` maps bar start HHMM -> the new price from that bar on."""
    output, price = [], start
    for hm in sig.START_KEYS:
        price = changes.get(hm, price)
        output.append(price)
    return output


QQQ = path({1025: 100.6, 1125: 100.0})                    # above the band at 10:30, back inside at 11:30
SESSION = sig.Session(DAY.isoformat(), when(DAY, 930), when(DAY, 1600), bars(DAY, QQQ))
# Fourteen quiet days that each closed 0.4% from the open: bands at 100.4 / 99.6.
HISTORY = tuple(sig.Session(f'2026-03-{n + 1:02d}', when(date(2026, 3, n + 1), 930), when(date(2026, 3, n + 1), 1600),
                            tuple(Bar5(b.start, 100.0, 100.4, 100.0, 100.4, 1.0) for b in bars(date(2026, 3, n + 1), path({}))))
                for n in range(14))
ETF = {'TQQQ': {b.hm: b for b in bars(DAY, path({1025: 50.0, 1125: 51.0}, 49.0))},
       'SQQQ': {b.hm: b for b in bars(DAY, path({}, 20.0))}}


def decision(end, close, action='none', **extra):
    return {'id': f'{DAY}T{end:04d}', 'day': DAY.isoformat(), 'action': action, 'close': close, 'ub': 100.4, 'lb': 99.6,
            'live': True, 'reason': 'x', 'bars_used': 12, **extra}


def decisions(**changes):
    rows = {1030: decision(1030, 100.6, 'enter_long'), 1130: decision(1130, 100.0, 'exit')}
    rows.update({end: decision(end, 100.0) for end in (1230, 1330, 1430, 1530)})
    rows.update({int(k[1:]): v for k, v in changes.items()})
    return [row for row in rows.values() if row is not None]


def trade(**extra):
    return {'id': f'sdb-{DAY}T1030-L', 'day': DAY.isoformat(), 'decision_id': f'{DAY}T1030', 'symbol': 'TQQQ', 'side': 'long',
            'stage': 'finished', 'reason': 'signal_exit', 'filled_qty': '2', 'entry_price': '50.01', 'exit_price': '50.99',
            'realized_pl': '1.96', 'created_at': when(DAY, 1030).isoformat(), 'completed_at': when(DAY, 1130).isoformat(), **extra}


def score(decided=None, trades=None, incidents=(), session=SESSION, etf=ETF):
    return score_day(DAY.isoformat(), session, etf, 100.0, HISTORY, decisions() if decided is None else decided,
                     [trade()] if trades is None else trades, list(incidents), 100.0)


def test_a_day_that_followed_the_rules():
    card = score()
    assert card['grade'] == 'good' and card['notes'] == ['Every decision was made and every trade matched the rules.']
    row = card['trades'][0]
    assert row['status'] == 'matched' and row['time'] == '10:30' and row['replay']['reason'] == 'signal'
    assert row['replay']['entry_price'] == 50.0 and row['replay']['exit_price'] == 51.0
    assert row['entry_slip'] == pytest.approx(0.0002) and row['exit_slip'] == pytest.approx(1 - 50.99 / 51)
    assert card['live_pnl'] == 1.96 and card['expected_pnl'] == pytest.approx(100.02 * 0.02, abs=1e-4)
    assert len(card['decisions']) == 6 and all(d['agree'] for d in card['decisions'])


def test_a_quiet_day_is_good_too():
    session = sig.Session(SESSION.day, SESSION.open, SESSION.close, bars(DAY, path({})))
    card = score(decisions(t1030=decision(1030, 100.0), t1130=decision(1130, 100.0)), [], session=session)
    assert card['grade'] == 'good' and card['expected_pnl'] == 0 and 'no trade' in card['notes'][0]


def test_missed_decision_and_the_trade_it_cost():
    card = score(decisions(t1030=decision(1030, None, 'skip', ub=None, lb=None)), [])
    assert card['grade'] == 'problem' and card['notes'][0] == 'No decision at 10:30 ET.'
    assert card['trades'][0]['status'] == 'missed' and card['trades'][0]['cause'] == 'no_decision'
    assert card['expected_pnl'] == pytest.approx(2.0) and card['live_pnl'] == 0


def test_live_prices_on_the_other_side_of_the_line_are_not_called_a_bug():
    missed = score(decisions(t1030=decision(1030, 100.39)), [])
    assert missed['grade'] == 'check' and missed['trades'][0]['cause'] == 'price_feed'
    session = sig.Session(SESSION.day, SESSION.open, SESSION.close, bars(DAY, path({})))
    extra = score(session=session)
    assert extra['grade'] == 'check' and extra['trades'][0]['status'] == 'extra' and extra['trades'][0]['cause'] == 'price_feed'


def test_ignoring_its_own_signal_is_a_problem_and_live_off_is_not():
    ignored = score(decisions(), [])
    assert ignored['grade'] == 'problem' and ignored['trades'][0]['cause'] == 'unexplained'
    off = score(decisions(t1030=decision(1030, 100.6, 'enter_long', live=False)), [])
    assert off['grade'] == 'off' and off['trades'][0]['cause'] == 'live_off'


def test_incident_large_slip_and_open_trade():
    assert score(incidents=[{'kind': 'exit_rejected'}])['notes'] == ['Incident recorded: exit rejected.']
    slip = score(trades=[trade(entry_price='50.20')])
    assert slip['grade'] == 'check' and 'bought 0.40% worse' in slip['notes'][0]
    held = score(trades=[trade(stage='holding', reason=None, exit_price=None, realized_pl=None)])
    assert held['grade'] == 'problem' and 'still open' in held['notes'][0]


def test_the_safety_stop_is_part_of_the_replay():
    low = {**ETF, 'TQQQ': {b.hm: b for b in bars(DAY, path({1025: 50.0, 1125: 51.0}, 49.0), low={1100: 45.0})}}
    card = score(etf=low, trades=[trade(reason='catastrophic_stop', exit_price='45.95', realized_pl='-8.12')])
    row = card['trades'][0]
    assert row['replay']['reason'] == 'catastrophic_stop' and row['replay']['exit_price'] == pytest.approx(46.0)
    assert row['same_exit'] and card['grade'] == 'good'


def test_incomplete_market_data_is_never_graded():
    gap = {**ETF, 'TQQQ': {hm: b for hm, b in ETF['TQQQ'].items() if hm != 1100}}
    assert score(etf=gap) is None
    short = sig.Session(SESSION.day, SESSION.open, SESSION.close, SESSION.bars[:-1])
    assert score(session=short) is None


def test_half_days_are_closed_unless_something_happened():
    half = sig.Session(SESSION.day, SESSION.open, when(DAY, 1300), SESSION.bars[:42])
    assert score([], [], session=half)['grade'] == 'closed'
    assert score([], session=half)['grade'] == 'problem'


def test_summary_counts_real_trades_and_warns_about_small_samples():
    total = summarize([score(), score(decisions(t1030=decision(1030, None, 'skip')), [])])
    assert total['trades'] == 1 and total['wins'] == 1 and total['days'] == 2 and not total['enough_trades']
    assert total['decisions_made'] == 11 and total['decisions_expected'] == 12
    assert total['live_pnl'] == 1.96 and total['expected_pnl'] == pytest.approx(4.0, abs=0.01)
    assert summarize([])['win_rate'] is None


class Feeds:
    """Calendar and bars for DAY and enough quiet sessions before it."""
    def __init__(self, drop=False):
        self.calls, self.drop, self.fail = [], drop, False

    def stock_calendar(self, start, end):
        days = [DAY - timedelta(days=n) for n in range(60, -3, -1)]
        return {d.isoformat(): {'open': when(d, 930), 'close': when(d, 1600)} for d in days
                if d.weekday() < 5 and start.date() <= d <= end.date()}

    def stock_bars(self, symbols, minutes, start, end, sessions=None, *, required=True, feed=None):
        assert minutes == 5 and feed == 'sip' and required is False
        self.calls.append(tuple(symbols))
        if self.fail:
            raise RuntimeError('feed down')
        output = {}
        for symbol in symbols:
            for name in sessions:
                d = date.fromisoformat(name)
                if symbol == 'QQQ':
                    rows = SESSION.bars if d == DAY else [Bar5(when(d, hm), 100.0, 100.4, 100.0, 100.4 if hm != 1555 else 100.0, 1.0)
                                                          for hm in sig.START_KEYS]
                else:
                    rows = [b for hm, b in ETF[symbol].items() if not (self.drop and hm == 1100)] if d == DAY else []
                output.setdefault(symbol, []).extend(
                    Bar(b.start + timedelta(minutes=5), 5, b.open, b.high, b.low, b.close, b.volume) for b in rows)
        return output


@pytest.fixture
def card(tmp_path):
    store = BreakoutStore(tmp_path / 'audit.sqlite3')
    store.record_decision({'id': '2026-04-14T1530', 'day': '2026-04-14', 'action': 'skip', 'reason': 'installed in the evening'})
    for row in decisions():
        store.record_decision(row)
    store.reserve_trade({**trade(stage='entering'), 'equity_at_entry': '100'})
    store.save_trade(trade(equity_at_entry='100'), finished=True)
    return Scorecard(store, Feeds(), tmp_path / 'card.sqlite3')


def test_refresh_waits_for_the_delayed_feed_then_scores_once(card):
    assert card.first_day() == DAY.isoformat(), 'an evening install is not a missed trading day'
    assert card.refresh(when(DAY, 1610)) == [] and card.feeds.calls == [], 'full-market bars are 15 minutes late'
    assert card.refresh(when(DAY, 1621)) == [], 'at most one attempt per retry window'
    assert card.refresh(when(DAY, 1610) + RETRY) == [DAY.isoformat()]
    view = card.view()
    assert view['status'] == 'available' and view['days'][0]['decisions'][0]['agree'] and view['error'] is None
    calls = len(card.feeds.calls)
    assert card.refresh(when(DAY, 1800)) == [] and len(card.feeds.calls) == calls, 'nothing new, nothing fetched'


def test_missing_bars_are_retried_and_finally_marked_unscored(card):
    card.feeds.drop = True
    assert card.refresh(when(DAY, 1700)) == [] and DAY.isoformat() in card.error and card.view()['status'] == 'waiting'
    late = when(DAY, 1700) + timedelta(days=6)
    card.feeds.stock_calendar = lambda start, end, real=card.feeds.stock_calendar: {
        k: v for k, v in real(start, end).items() if k <= DAY.isoformat()}
    assert card.refresh(late) == [DAY.isoformat()]
    assert card.view()['days'][0]['grade'] == 'no_data' and card.view()['summary']['days'] == 0


def test_scorecard_route_returns_200_before_any_day_is_scored(tmp_path):
    feeds = Feeds()
    broker = FakeBroker()
    service = Service(feeds, Store(tmp_path / 'service.sqlite3'), broker=broker)
    with TestClient(create_app(service, background=False)) as client:
        response = client.get('/api/scorecard')
        assert response.status_code == 200
        body = response.json()
        assert body['status'] == 'waiting' and body['days'] == [] and body['server_at']
        assert client.post('/api/scorecard').status_code in (403, 405)
    assert broker.sent == [] and broker.canceled == []


def test_service_isolates_failures_and_serves_saved_results_only(tmp_path):
    feeds = Feeds()
    broker = FakeBroker()
    service = Service(feeds, Store(tmp_path / 'service.sqlite3'), broker=broker)
    for row in decisions():
        service.breakout.bstore.record_decision(row)
    with TestClient(create_app(service, background=False)) as client:
        waiting = client.get('/api/scorecard')
        assert waiting.status_code == 200 and waiting.json()['status'] == 'waiting'
        feeds.fail = True
        service.refresh_scorecard(when(DAY, 1700))
        failed = client.get('/api/scorecard')
        assert failed.status_code == 200
        body = failed.json()
        assert body['status'] == 'waiting' and 'trying again' in body['error'], 'the failure is shown, not raised'
        feeds.fail = False
        service.refresh_scorecard(when(DAY, 1700) + RETRY)
        calls = len(feeds.calls)
        scored = client.get('/api/scorecard')
        assert scored.status_code == 200
        body = scored.json()
        assert body['days'][0]['day'] == DAY.isoformat() and body['server_at'] and len(feeds.calls) == calls
        assert client.get('/api/scorecard?days=0').status_code == 422
    assert broker.sent == [] and broker.canceled == []


def test_scorecard_failure_does_not_stop_the_breakout_worker(rig, tmp_path):  # noqa: F811
    """A scoring error stays on the reporting path; the engine can still tick."""
    service = Service(Feeds(), Store(tmp_path / 'service.sqlite3'), broker=rig.broker)
    service.breakout = rig.engine
    service.scorecard.refresh = lambda now=None: (_ for _ in ()).throw(RuntimeError('scorecard down'))
    service.refresh_scorecard(when(DAY, 1700))
    assert service.scorecard.error == 'The latest day could not be scored; trying again soon.'
    breakout_up(rig)
    rig.at(10, 30, 5)
    assert rig.engine.bstore.decision(f'{DAY}T1030')['action'] == 'enter_long'
    assert service.breakout is rig.engine


def test_scoring_the_engines_own_ledger(rig, tmp_path):  # noqa: F811
    """The real engine trades a day; the scorecard reads that ledger and agrees."""
    breakout_up(rig)
    for hour in range(10, 16):
        if hour == 11:
            fade(rig, 1125)
            rig.broker.prices['TQQQ'] = 51
        rig.at(hour, 30, 5)
    card = Scorecard(rig.engine.bstore, Feeds(), tmp_path / 'card.sqlite3')
    assert card.refresh(when(DAY, 1700)) == [DAY.isoformat()]
    day = card.view()['days'][0]
    assert day['grade'] == 'good', day['notes']
    assert day['trades'][0]['status'] == 'matched' and day['live_pnl'] == pytest.approx(day['expected_pnl'], abs=0.02)
