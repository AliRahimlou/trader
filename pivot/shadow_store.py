"""SQLite ledger for the shadow / forward-test lane. Never talks to a broker."""
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import json
import sqlite3

RETENTION = 5000


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


class ShadowStore:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS shadow_trades (
                    id TEXT PRIMARY KEY, strategy TEXT NOT NULL, symbol TEXT NOT NULL,
                    stage TEXT NOT NULL, opened_at TEXT NOT NULL, closed_at TEXT,
                    body TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS shadow_trades_stage ON shadow_trades(stage, opened_at);
                CREATE TABLE IF NOT EXISTS shadow_events (
                    id INTEGER PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS shadow_skips (
                    id INTEGER PRIMARY KEY, at TEXT NOT NULL, body TEXT NOT NULL);
            ''')

    def connect(self):
        return sqlite3.connect(self.path, timeout=5)

    def save_trade(self, trade):
        body = deepcopy(trade)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute(
                'INSERT INTO shadow_trades(id,strategy,symbol,stage,opened_at,closed_at,body) '
                'VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET stage=excluded.stage, '
                'closed_at=excluded.closed_at, body=excluded.body',
                (body['id'], body['strategy'], body['symbol'], body['stage'], body['opened_at'],
                 body.get('closed_at'), _json(body)))
            db.execute('DELETE FROM shadow_trades WHERE id IN (SELECT id FROM shadow_trades '
                       'ORDER BY opened_at DESC, id DESC LIMIT -1 OFFSET ?)', (RETENTION,))
        return body

    def trade(self, identity):
        with self.connect() as db:
            row = db.execute('SELECT body FROM shadow_trades WHERE id=?', (identity,)).fetchone()
        return json.loads(row[0]) if row else None

    def active_trades(self, strategy=None, symbol=None):
        query = "SELECT body FROM shadow_trades WHERE stage='open'"
        args = []
        if strategy:
            query += ' AND strategy=?'
            args.append(strategy)
        if symbol:
            query += ' AND symbol=?'
            args.append(symbol)
        query += ' ORDER BY opened_at'
        with self.connect() as db:
            return [json.loads(row[0]) for row in db.execute(query, args)]

    def history(self, limit=50, strategy=None):
        limit = max(1, min(int(limit), 200))
        query = 'SELECT body FROM shadow_trades'
        args = []
        if strategy:
            query += ' WHERE strategy=?'
            args.append(strategy)
        query += ' ORDER BY opened_at DESC LIMIT ?'
        args.append(limit)
        with self.connect() as db:
            return [json.loads(row[0]) for row in db.execute(query, args)]

    def event(self, kind, body, at=None):
        at = at or datetime.now(timezone.utc).isoformat()
        with self.connect() as db:
            db.execute('INSERT INTO shadow_events(at,kind,body) VALUES(?,?,?)', (at, kind, _json(body)))
            db.execute('DELETE FROM shadow_events WHERE id IN (SELECT id FROM shadow_events '
                       'ORDER BY id DESC LIMIT -1 OFFSET ?)', (RETENTION,))

    def skip(self, body, at=None):
        at = at or datetime.now(timezone.utc).isoformat()
        with self.connect() as db:
            db.execute('INSERT INTO shadow_skips(at,body) VALUES(?,?)', (at, _json(body)))
            db.execute('DELETE FROM shadow_skips WHERE id IN (SELECT id FROM shadow_skips '
                       'ORDER BY id DESC LIMIT -1 OFFSET ?)', (RETENTION,))
        self.event('skip', body, at=at)

    def skips(self, limit=50):
        limit = max(1, min(int(limit), 200))
        with self.connect() as db:
            return [{'at': at, **json.loads(body)} for at, body in
                    db.execute('SELECT at, body FROM shadow_skips ORDER BY id DESC LIMIT ?', (limit,))]

    def events(self, limit=50):
        limit = max(1, min(int(limit), 200))
        with self.connect() as db:
            return [{'id': identity, 'at': at, 'kind': kind, 'detail': json.loads(body)}
                    for identity, at, kind, body in
                    db.execute('SELECT id, at, kind, body FROM shadow_events ORDER BY id DESC LIMIT ?', (limit,))]
