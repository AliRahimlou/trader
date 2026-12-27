"""TradingView webhook auth and shadow-only routing. No live orders."""
from datetime import datetime, timezone
from hashlib import sha256
from hmac import new as hmac_new
import json

from fastapi.testclient import TestClient

from pivot.api import create_app
from pivot.service import Service
from pivot.store import Store
from pivot.tests.test_execution import FakeBroker

NOW = datetime(2026, 4, 18, 16, 0, tzinfo=timezone.utc)


def quotes(symbol):
    return {'symbol': symbol, 'bp': '99.9', 'ap': '100.1', 'bs': '1', 'as': '1',
            't': NOW.isoformat(), 'source': 'alpaca_crypto_us'}


def make_service(tmp_path):
    broker = FakeBroker()
    service = Service(None, Store(tmp_path / 'state.db'), broker)
    service.shadow.quotes = lambda symbol: quotes('BTC/USD' if 'BTC' in symbol or symbol == 'BTC/USD' else symbol)
    service.shadow.account = lambda: {'equity': '93.41'}
    service.shadow.now = lambda: NOW
    return service, broker


def test_unconfigured_webhook_is_rejected(tmp_path, monkeypatch):
    monkeypatch.delenv('PIVOT_TRADINGVIEW_WEBHOOK_SECRET', raising=False)
    monkeypatch.delenv('PIVOT_TRADINGVIEW_HMAC_SECRET', raising=False)
    service, broker = make_service(tmp_path)
    with TestClient(create_app(service, background=False)) as client:
        response = client.post('/api/webhooks/tradingview', json={'ticker': 'BTCUSD', 'action': 'buy'})
    assert response.status_code == 503
    assert service.shadow.store.active_trades() == [] and broker.sent == []


def test_unauthenticated_webhook_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv('PIVOT_TRADINGVIEW_WEBHOOK_SECRET', 'correct-horse')
    service, broker = make_service(tmp_path)
    with TestClient(create_app(service, background=False)) as client:
        missing = client.post('/api/webhooks/tradingview', json={'ticker': 'BTCUSD', 'action': 'buy'})
        wrong = client.post('/api/webhooks/tradingview',
                            json={'ticker': 'BTCUSD', 'action': 'buy', 'secret': 'wrong'})
    assert missing.status_code == 401 and wrong.status_code == 401
    assert service.shadow.store.active_trades() == [] and broker.sent == []


def test_shared_secret_routes_alert_into_shadow_lane_only(tmp_path, monkeypatch):
    monkeypatch.setenv('PIVOT_TRADINGVIEW_WEBHOOK_SECRET', 'correct-horse')
    service, broker = make_service(tmp_path)
    live_before = service.store.control()
    with TestClient(create_app(service, background=False)) as client:
        response = client.post('/api/webhooks/tradingview', json={
            'ticker': 'BTCUSD', 'action': 'buy', 'price': '100', 'secret': 'correct-horse',
            'strategy': 'tv-btc'})
        listed = client.get('/api/shadow')
    assert response.status_code == 200
    body = response.json()
    assert body['accepted'] is True and body['lane'] == 'shadow' and body['live_orders'] is False
    assert listed.json()['open_trades'][0]['source'] == 'tradingview'
    assert listed.json()['open_trades'][0]['live_order'] is False
    assert service.store.control() == live_before and broker.sent == []


def test_hmac_signature_is_accepted_and_mismatch_rejected(tmp_path, monkeypatch):
    monkeypatch.delenv('PIVOT_TRADINGVIEW_WEBHOOK_SECRET', raising=False)
    monkeypatch.setenv('PIVOT_TRADINGVIEW_HMAC_SECRET', 'hmac-secret')
    service, broker = make_service(tmp_path)
    payload = {'ticker': 'ETHUSD', 'action': 'buy', 'price': '100'}
    raw = json.dumps(payload).encode()
    signature = hmac_new(b'hmac-secret', raw, 'sha256').hexdigest()
    with TestClient(create_app(service, background=False)) as client:
        bad = client.post('/api/webhooks/tradingview', content=raw,
                          headers={'Content-Type': 'application/json', 'X-Pivot-Signature': '00' * 32})
        good = client.post('/api/webhooks/tradingview', content=raw,
                           headers={'Content-Type': 'application/json', 'X-Pivot-Signature': signature})
    assert bad.status_code == 401
    assert good.status_code == 200 and good.json()['auth'] == 'hmac'
    assert service.shadow.store.active_trades()[0]['symbol'] == 'ETH/USD'
    assert broker.sent == []
