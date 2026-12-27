"""Shadow forward-test lane: simulated fills, fees, API. No live orders."""
from datetime import datetime, timezone
from decimal import Decimal

from fastapi.testclient import TestClient

from pivot.api import create_app
from pivot.service import Service
from pivot.shadow import ShadowLane, crypto_live_orders_allowed, crypto_shadow_enabled
from pivot.shadow_store import ShadowStore
from pivot.store import Store
from pivot.tests.test_execution import FakeBroker

NOW = datetime(2026, 4, 18, 16, 0, tzinfo=timezone.utc)  # Saturday


def quotes(symbol):
    prices = {'BTC/USD': ('94990', '95000'), 'ETH/USD': ('3490', '3500'), 'TQQQ': ('49.99', '50.01')}
    bid, ask = prices[symbol]
    return {'symbol': symbol, 'bp': bid, 'ap': ask, 'bs': '1', 'as': '1', 't': NOW.isoformat(),
            'source': 'alpaca_crypto_us'}


def lane(tmp_path):
    store = ShadowStore(tmp_path / 'shadow.sqlite3')
    return ShadowLane(store, quotes=quotes, account=lambda: {'equity': '93.41'}, now=lambda: NOW)


def test_shadow_defaults_keep_live_crypto_off(monkeypatch):
    monkeypatch.delenv('PIVOT_CRYPTO_PAUSED', raising=False)
    monkeypatch.delenv('PIVOT_CRYPTO_MODE', raising=False)
    monkeypatch.delenv('PIVOT_CRYPTO_SHADOW', raising=False)
    assert crypto_shadow_enabled() is True
    assert crypto_live_orders_allowed() is False


def test_shadow_entry_records_fill_slippage_and_crypto_fee(tmp_path, monkeypatch):
    monkeypatch.setenv('PIVOT_CAPITAL_MODE', 'time_share')
    shadow = lane(tmp_path)
    trade = shadow.enter(strategy='range_reversal', symbol='BTC/USD', expected='95000',
                         stop='94000', target='97000', source='crypto_shadow')
    assert trade['stage'] == 'open' and trade['live_order'] is False
    assert Decimal(trade['entry_fill']) == Decimal('95000')
    assert Decimal(trade['fee_rate']) == Decimal('0.0025')
    assert Decimal(trade['entry_fee']) > 0
    assert Decimal(trade['qty']) < Decimal(trade['gross_qty'])
    closed = shadow.exit(trade, reason='target', expected='97000')
    assert closed['stage'] == 'closed' and closed['live_order'] is False
    assert Decimal(closed['exit_fee']) > 0
    assert 'realized_pl' in closed


def test_shadow_skips_when_slippage_exceeds_cap(tmp_path, monkeypatch):
    monkeypatch.setenv('PIVOT_MAX_SLIPPAGE', '0.0001')
    shadow = lane(tmp_path)
    result = shadow.enter(strategy='research', symbol='BTC/USD', expected='90000', source='research')
    assert result['reason'] == 'max_slippage' and result['skipped'] is True
    assert shadow.store.active_trades() == []
    assert shadow.store.skips()[0]['reason'] == 'max_slippage'


def test_time_share_flattens_shadow_crypto_before_equity_window(tmp_path, monkeypatch):
    monkeypatch.setenv('PIVOT_CAPITAL_MODE', 'time_share')
    shadow = lane(tmp_path)
    shadow.enter(strategy='range_reversal', symbol='ETH/USD', expected='3500', source='crypto_shadow')
    assert shadow.store.active_trades()
    shadow.now = lambda: datetime(2026, 4, 15, 14, 25, tzinfo=timezone.utc)  # 10:25 ET Wednesday
    shadow.manage_crypto({})
    assert shadow.store.active_trades() == []
    assert shadow.store.history()[0]['exit_reason'] == 'time_share_handoff'


def test_shadow_api_is_read_only_and_reports_performance(tmp_path, monkeypatch):
    monkeypatch.delenv('PIVOT_CRYPTO_PAUSED', raising=False)
    broker = FakeBroker()
    service = Service(None, Store(tmp_path / 'state.db'), broker)
    service.shadow.quotes = quotes
    service.shadow.account = lambda: {'equity': '93.41'}
    service.shadow.now = lambda: NOW
    service.shadow.enter(strategy='research', symbol='BTC/USD', expected='95000', source='research')
    live_before = service.store.control()
    with TestClient(create_app(service, background=False)) as client:
        response = client.get('/api/shadow')
        mutate = client.post('/api/shadow', json={})
    assert response.status_code == 200
    body = response.json()
    assert body['lane'] == 'shadow' and body['live_orders'] is False
    assert body['performance']['open_trades'] == 1
    assert body['fee_model']['crypto_spot_per_side'] == '0.0025'
    assert mutate.status_code in (403, 405)
    assert service.store.control() == live_before
    assert broker.sent == []
