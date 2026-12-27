"""Production startup must schedule the live crypto execution loop when enabled.

No credentials, network or real orders. Threads are faked so start() can be
inspected without contacting Alpaca.
"""
from pivot.broker import AlpacaBroker
from pivot.crypto_execution import POLICY_VERSION as CRYPTO_POLICY
from pivot.feeds import ReadOnlyFeeds
from pivot.policy import POLICY_VERSION
from pivot.service import Service
from pivot.store import Store


class FakeThread:
    def __init__(self, **kwargs):
        self.name = kwargs['name']
        self.target = kwargs.get('target')
        self.args = kwargs.get('args') or ()
        self.started = False

    def start(self):
        self.started = True

    def is_alive(self):
        return self.started

    def join(self, timeout):
        pass


def _service(tmp_path, monkeypatch):
    monkeypatch.setattr('pivot.service.Thread', FakeThread)
    monkeypatch.setattr('pivot.range_watch.RangeWatch.start', lambda self, event: None)
    feeds = ReadOnlyFeeds({})
    return Service(feeds, Store(tmp_path / 'state.db'), broker=AlpacaBroker(feeds))


def _enable_live_crypto(monkeypatch):
    monkeypatch.setenv('PIVOT_CRYPTO_PAUSED', '0')
    monkeypatch.setenv('PIVOT_CRYPTO_MODE', 'live')


def _loop_names(app):
    return {thread.name for thread in app.threads}


def test_enabled_crypto_schedules_live_execution_loop_on_startup(tmp_path, monkeypatch):
    _enable_live_crypto(monkeypatch)
    app = _service(tmp_path, monkeypatch)
    app.crypto_store.configure({
        'enabled': True, 'policy': CRYPTO_POLICY, 'account_ref': 'fake-account-only',
        'symbols': ['BTC/USD', 'ETH/USD'], 'target_dollars': '5.00',
    })
    assert app.crypto_executor is not None
    assert app.crypto_executor.message == 'Crypto live trading is off.'
    assert app.crypto_executor.last_at is None
    app.start()
    names = _loop_names(app)
    assert 'pivot-crypto_execution' in names
    assert {'pivot-account', 'pivot-breakout'} <= names
    crypto_thread = next(thread for thread in app.threads if thread.name == 'pivot-crypto_execution')
    assert crypto_thread.args[0] == 'crypto_execution'
    assert crypto_thread.args[1] == app.refresh_crypto_execution
    assert crypto_thread.args[2] == 10
    registered = {row['name'] for row in app.worker_health()['workers']}
    assert registered == {'account', 'breakout', 'crypto_execution'}
    app.stop()


def test_enabled_crypto_startup_tick_leaves_the_constructor_status(tmp_path, monkeypatch):
    """The scheduled loop must actually run; otherwise status stays at the startup line."""
    _enable_live_crypto(monkeypatch)
    app = _service(tmp_path, monkeypatch)
    app.start()
    crypto_thread = next(thread for thread in app.threads if thread.name == 'pivot-crypto_execution')
    crypto_thread.args[1]()
    view = app.crypto_executor.snapshot()
    assert view['at'] is not None
    assert view['message'] != 'Crypto live trading is off.'
    # Saved crypto permission is still off, so the tick records a check and places nothing.
    assert view['live_enabled'] is False
    review = app.crypto_store.decision_review(app.crypto_executor.now())
    assert review['checks_recorded'] >= 1
    app.stop()


def test_paused_crypto_does_not_schedule_live_execution_loop(tmp_path, monkeypatch):
    monkeypatch.delenv('PIVOT_CRYPTO_PAUSED', raising=False)
    monkeypatch.delenv('PIVOT_CRYPTO_MODE', raising=False)
    app = _service(tmp_path, monkeypatch)
    app.start()
    names = _loop_names(app)
    assert 'pivot-crypto_execution' not in names
    assert {'pivot-account', 'pivot-breakout'} <= names
    registered = {row['name'] for row in app.worker_health()['workers']}
    assert registered == {'account', 'breakout'}
    assert app.crypto_executor.snapshot()['at'] is None
    app.stop()


def test_unpaused_shadow_mode_does_not_schedule_live_execution_loop(tmp_path, monkeypatch):
    monkeypatch.setenv('PIVOT_CRYPTO_PAUSED', '0')
    monkeypatch.delenv('PIVOT_CRYPTO_MODE', raising=False)
    app = _service(tmp_path, monkeypatch)
    app.start()
    assert 'pivot-crypto_execution' not in _loop_names(app)
    registered = {row['name'] for row in app.worker_health()['workers']}
    assert 'crypto_execution' not in registered
    app.stop()


def test_policy_review_still_gates_crypto_entries_when_the_loop_runs(tmp_path, monkeypatch):
    _enable_live_crypto(monkeypatch)
    app = _service(tmp_path, monkeypatch)
    app.store.set_control(True, POLICY_VERSION, 'fake-account-only')
    app.crypto_store.configure({
        'enabled': True, 'policy': 'range-spot-execution-v1', 'account_ref': 'fake-account-only',
    })
    app.start()
    assert 'pivot-crypto_execution' in _loop_names(app)
    crypto_thread = next(thread for thread in app.threads if thread.name == 'pivot-crypto_execution')
    crypto_thread.args[1]()
    view = app.snapshot()['crypto_execution']
    assert view['live_enabled'] is False
    assert view['review_required'] is True
    app.stop()
