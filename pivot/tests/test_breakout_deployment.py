"""The 5.0 engine keeps the updater contract: same permission fingerprint, no review, trades block swaps."""
import importlib.util
import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from pivot.api import Hosting, create_app
from pivot.deployment import EntryGate, PROTOCOL, SESSION_ENTRY_PROTOCOL, _deployment_permission
from pivot.policy import POLICY_VERSION
from pivot.service import Service
from pivot.store import Store
from pivot.tests.test_breakout_engine import ACCOUNT, DAY, FakeBars, FakeBroker, et

REVISION, CANDIDATE = 'a' * 40, 'b' * 40
spec = importlib.util.spec_from_file_location('updater', Path(__file__).resolve().parents[2] / 'deploy' / 'update_from_github.py')
updater = importlib.util.module_from_spec(spec)
spec.loader.exec_module(updater)


def production_like_store(path):
    """The saved state of the 4.6.1 release: Live on under its policy, a $15 purchase target."""
    from pivot.crypto_store import CryptoStore
    store = Store(path)
    CryptoStore(path)  # 4.x services always created the crypto permission row
    store.set_control(True, POLICY_VERSION, ACCOUNT)
    store.save({'sizing_mode': 'target', 'target_dollars': '15.00'})
    return store


def service_for(tmp_path, broker):
    store = production_like_store(tmp_path / 'audit.sqlite3')
    service = Service(None, store, broker=broker)
    service.breakout.now = lambda: broker.at
    service.executor.now = lambda: broker.at
    return service, store


def test_protocol_constants_are_unchanged():
    assert PROTOCOL == 'entry-gate-v1' and SESSION_ENTRY_PROTOCOL == 'ny-session-two-v1'
    assert updater.SESSION_ENTRY_PROTOCOL == SESSION_ENTRY_PROTOCOL
    assert POLICY_VERSION == 'nasdaq-qqq-execution-v8-socrates-4-6', 'saved Live acceptance key carried forward'


def test_new_engine_never_changes_the_permission_fingerprint(tmp_path):
    broker = FakeBroker()
    broker.at = et(10, 30, 5)
    store = production_like_store(tmp_path / 'audit.sqlite3')
    before = _deployment_permission(store)
    service = Service(None, store, broker=broker)
    service.breakout.now = lambda: broker.at
    service.breakout.bars = FakeBars(broker)
    service.breakout.bars.today[sig_index(1025):] = [100.6] * (78 - sig_index(1025))
    service.refresh_breakout()          # startup reconciliation, decision, entry, stop
    assert service.breakout.bstore.active_trade()['stage'] == 'holding'
    broker.at = et(15, 55, 2)
    service.refresh_breakout()          # flatten
    service.refresh_account()
    service.snapshot()
    assert service.breakout.bstore.active_trade() is None
    assert _deployment_permission(store) == before


def test_readiness_reports_live_without_review_and_holds_swaps_during_a_trade(tmp_path):
    broker = FakeBroker()
    broker.at = et(10, 30, 5)
    service, store = service_for(tmp_path, broker)
    lock = tmp_path / 'deployment.lock'
    app = create_app(service, background=False, hosting=Hosting(revision=REVISION), deployment_lock=lock)
    with TestClient(app) as client:
        health = client.get('/api/health').json()
        assert health['deployment_protocol'] == 'entry-gate-v1' and health['session_entry_protocol'] == 'ny-session-two-v1'
        assert health['live_enabled'] is True and health['legacy_loaded'] is False
        flat = client.get('/api/deployment-readiness').json()
        assert flat['ok'] is True and flat['review_required'] is False and flat['live_enabled'] is True
        assert flat['saved_live_enabled'] is True and flat['active_trade'] is False and flat['positions_count'] == 0
        # The engine opens a TQQQ trade: the updater must wait.
        rig_bars = FakeBars(broker)
        service.breakout.bars = rig_bars
        rig_bars.today[sig_index(1025):] = [100.6] * (78 - sig_index(1025))
        service.breakout.entry_gate = None
        service.refresh_breakout()
        assert service.breakout.bstore.active_trade()['stage'] == 'holding'
        busy = client.get('/api/deployment-readiness').json()
        assert busy['active_trade'] is True and busy['positions_count'] == 1 and busy['orders_count'] == 1
        assert busy['permission_token'] == flat['permission_token']
        hold = {'version': 'entry-hold-v1', 'id': 'c' * 32, 'previous_revision': REVISION, 'candidate_revision': CANDIDATE,
                'created_at': '2026-04-15T14:00:00+00:00', 'permission_token': None, 'legacy_bootstrap': False}
        allowed, reason = updater.readiness_allowed({**busy, 'gate': {'configured': True, 'locked': True, 'hold_present': True,
                                                                     'hold_valid': True, 'hold_id': hold['id']}},
                                                    REVISION, hold, et(10, 0), et(10, 30, 10))
        assert not allowed and 'Waiting for all positions' in reason
        view = client.get('/api/breakout').json()
        assert view['phase'] == 'holding' and view['trade']['symbol'] == 'TQQQ'
        snapshot = client.get('/api/snapshot').json()
        assert snapshot['breakout']['phase'] == 'holding' and snapshot['review_required'] is False


def sig_index(hm):
    from pivot.breakout import START_KEYS
    return START_KEYS.index(hm)


def test_entry_hold_blocks_new_entries_but_not_the_flatten(tmp_path):
    broker = FakeBroker()
    broker.at = et(10, 30, 5)
    service, store = service_for(tmp_path, broker)
    engine = service.breakout
    engine.bars = FakeBars(broker)
    engine.bars.today[sig_index(1025):] = [100.6] * (78 - sig_index(1025))
    gate = EntryGate(tmp_path / 'deployment.lock')
    engine.entry_gate = gate
    hold = {'version': 'entry-hold-v1', 'id': 'c' * 32, 'previous_revision': REVISION, 'candidate_revision': CANDIDATE,
            'created_at': '2026-04-15T14:00:00+00:00', 'permission_token': None, 'legacy_bootstrap': False}
    gate.hold_path.write_text(json.dumps(hold))
    engine.tick()
    assert broker.sent == [] and engine.bstore.active_trade() is None
    decision = engine.bstore.decision(f'{DAY}T1030')
    assert decision['outcome']['result'] == 'blocked' and 'update is holding' in decision['outcome']['blockers'][0]
    # Released hold: a position opened later is still flattened while a new hold is in place.
    gate.hold_path.unlink()
    engine.bars.today[sig_index(1125):] = [100.6] * (78 - sig_index(1125))
    broker.at = et(11, 30, 5)
    engine.tick()
    assert engine.bstore.active_trade() is not None
    gate.hold_path.write_text(json.dumps(hold))
    broker.at = et(15, 55, 3)
    engine.tick()
    assert engine.bstore.active_trade() is None and any(p['side'] == 'sell' and p['type'] == 'market' for p in broker.sent)
    assert store.control()['enabled'] is True, 'a hold never changes saved permission'


def test_health_ready_requires_the_breakout_worker(tmp_path):
    broker = FakeBroker()
    service, _ = service_for(tmp_path, broker)
    names = {row['name'] for row in service.worker_health()['workers']}
    assert names == {'account', 'breakout'}
    for name in names:
        service.workers.begin(name)
        service.workers.finish(name)
    assert service.workers.snapshot()['ready'] is True


def test_the_live_card_follows_the_breakout_trade(tmp_path):
    broker = FakeBroker()
    broker.at = et(10, 30, 5)
    service, _ = service_for(tmp_path, broker)
    service.breakout.bars = bars = FakeBars(broker)
    service.breakout.entry_gate = None
    bars.today[sig_index(1025):] = [100.6] * (78 - sig_index(1025))
    service.refresh_breakout()
    broker.prices['TQQQ'] = Decimal('51.00')
    broker.at = et(10, 31)
    service.refresh_breakout()
    service.breakout.now = lambda: et(10, 31)
    view = service.live_trade()
    live = view['live_trade']
    assert view['live_trade_error'] is None and live['engine'] == 'breakout' and live['symbol'] == 'TQQQ' and live['stage'] == 'open'
    assert live['pnl']['percent'] == '2.00' and live['stop']['price'] == '46.00' and live['stop']['order']['working']
    assert live['rule'] == {'at': f'{DAY}T11:30:00-04:00', 'line': '100.40', 'side': 'long'} and live['target'] is None
    bars.today[sig_index(1125):] = [100.0] * (78 - sig_index(1125))
    broker.at = et(11, 30, 5)
    service.breakout.now = lambda: broker.at
    service.refresh_breakout()
    view = service.live_trade()
    assert view['live_trade'] is None and view['last_trade']['symbol'] == 'TQQQ' and view['last_trade']['percent'] == '2.00'
    assert view['last_trade']['exit_reason'] == 'QQQ moved back inside its normal range'
