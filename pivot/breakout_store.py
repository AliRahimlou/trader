"""Durable ledger for the Same-Day Breakout engine.

Own tables inside the existing audit database. Nothing here reads or writes the
saved Live switch, settings, strategy selection or authorization generation, so
the deployment permission fingerprint is unchanged by this engine.
"""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = (
    'CREATE TABLE IF NOT EXISTS breakout_decisions ('
    ' id TEXT PRIMARY KEY, day TEXT NOT NULL, at TEXT NOT NULL, body TEXT NOT NULL);'
    'CREATE INDEX IF NOT EXISTS breakout_decisions_day ON breakout_decisions(day);'
    'CREATE TABLE IF NOT EXISTS breakout_trades ('
    ' id TEXT PRIMARY KEY, day TEXT NOT NULL, finished INTEGER NOT NULL, body TEXT NOT NULL);'
    'CREATE UNIQUE INDEX IF NOT EXISTS breakout_one_active_trade ON breakout_trades(finished) WHERE finished=0;'
    'CREATE INDEX IF NOT EXISTS breakout_trades_day ON breakout_trades(day);'
    'CREATE TABLE IF NOT EXISTS breakout_incidents ('
    ' id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, day TEXT NOT NULL, at TEXT NOT NULL,'
    ' kind TEXT NOT NULL, body TEXT NOT NULL);'
    'CREATE INDEX IF NOT EXISTS breakout_incidents_day ON breakout_incidents(day);'
)


def _now():
    return datetime.now(timezone.utc).isoformat()


class BreakoutStore:
    def __init__(self, path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript(SCHEMA)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.execute('PRAGMA busy_timeout=10000')
        return db

    # Decisions: written once, before any order. Only the outcome is appended later.
    def record_decision(self, decision):
        body = json.dumps(decision, sort_keys=True, allow_nan=False)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT body FROM breakout_decisions WHERE id=?', (decision['id'],)).fetchone()
            if row is not None:
                return json.loads(row[0]), False
            db.execute('INSERT INTO breakout_decisions VALUES(?,?,?,?)',
                       (decision['id'], decision['day'], decision.get('decided_at') or _now(), body))
        return decision, True

    def set_decision_outcome(self, identity, outcome):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT body FROM breakout_decisions WHERE id=?', (identity,)).fetchone()
            if row is None:
                raise KeyError('Unknown decision')
            decision = json.loads(row[0])
            decision.setdefault('outcomes', []).append({**outcome, 'at': outcome.get('at') or _now()})
            decision['outcome'] = decision['outcomes'][-1]
            db.execute('UPDATE breakout_decisions SET body=? WHERE id=?',
                       (json.dumps(decision, sort_keys=True, allow_nan=False), identity))
        return decision

    def decision(self, identity):
        with self.connect() as db:
            row = db.execute('SELECT body FROM breakout_decisions WHERE id=?', (identity,)).fetchone()
        return json.loads(row[0]) if row else None

    def decisions_for_day(self, day):
        with self.connect() as db:
            rows = db.execute('SELECT body FROM breakout_decisions WHERE day=? ORDER BY id', (day,)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def latest_decision(self):
        with self.connect() as db:
            row = db.execute('SELECT body FROM breakout_decisions ORDER BY at DESC, id DESC LIMIT 1').fetchone()
        return json.loads(row[0]) if row else None

    def first_evaluated_day(self):
        """The first day with a decision made from market bars (not only 'missed' records)."""
        with self.connect() as db:
            row = db.execute("SELECT MIN(day) FROM breakout_decisions WHERE json_extract(body,'$.bars_used')>0").fetchone()
        return row[0] if row else None

    # Trades: one active row at most (unique partial index), restart-safe.
    def active_trade(self):
        with self.connect() as db:
            row = db.execute('SELECT body FROM breakout_trades WHERE finished=0').fetchone()
        return json.loads(row[0]) if row else None

    def active_trades(self):
        """Portfolio/deployment hook: a list, empty when flat."""
        trade = self.active_trade()
        return [trade] if trade else []

    def trade(self, identity):
        with self.connect() as db:
            row = db.execute('SELECT body FROM breakout_trades WHERE id=?', (identity,)).fetchone()
        return json.loads(row[0]) if row else None

    def trades_for_day(self, day):
        with self.connect() as db:
            rows = db.execute('SELECT body FROM breakout_trades WHERE day=? ORDER BY rowid', (day,)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def finished_trades(self, since_day=None):
        with self.connect() as db:
            rows = db.execute('SELECT body FROM breakout_trades WHERE finished=1 AND day>=? ORDER BY rowid',
                              (since_day or '0000-00-00',)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def equity_before(self, day):
        """Account equity at the latest entry on or before ``day`` (else the first after it), for reports."""
        with self.connect() as db:
            row = (db.execute("SELECT json_extract(body,'$.equity_at_entry') FROM breakout_trades WHERE day<=? "
                              "AND json_extract(body,'$.equity_at_entry') IS NOT NULL ORDER BY rowid DESC LIMIT 1", (day,)).fetchone()
                   or db.execute("SELECT json_extract(body,'$.equity_at_entry') FROM breakout_trades WHERE day>? "
                                 "AND json_extract(body,'$.equity_at_entry') IS NOT NULL ORDER BY rowid LIMIT 1", (day,)).fetchone())
        try:
            return float(row[0]) if row else None
        except (TypeError, ValueError):
            return None

    def reserve_trade(self, trade):
        """Insert a new active trade. False if any trade is active or this ID was ever used."""
        try:
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                if db.execute('SELECT 1 FROM breakout_trades WHERE id=? OR finished=0', (trade['id'],)).fetchone():
                    return False
                db.execute('INSERT INTO breakout_trades VALUES(?,?,0,?)',
                           (trade['id'], trade['day'], json.dumps(trade, sort_keys=True)))
            return True
        except sqlite3.IntegrityError:
            return False

    def save_trade(self, trade, finished=False):
        with self.connect() as db:
            db.execute('UPDATE breakout_trades SET body=?,finished=? WHERE id=?',
                       (json.dumps(trade, sort_keys=True), int(finished), trade['id']))

    def claim_operation(self, trade_id, name, at=None):
        """Durably move one operation prepared -> attempted BEFORE its single POST."""
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT finished,body FROM breakout_trades WHERE id=?', (trade_id,)).fetchone()
            if row is None or row[0] != 0:
                return False
            trade = json.loads(row[1])
            op = trade.get('ops', {}).get(name)
            if not op or op.get('state') != 'prepared':
                return False
            op['state'] = 'attempted'
            op['attempted_at'] = at or _now()
            db.execute('UPDATE breakout_trades SET body=? WHERE id=?', (json.dumps(trade, sort_keys=True), trade_id))
            return op['attempted_at']

    # Incidents: durable, de-duplicated by key; any incident today blocks new entries today.
    def open_incident(self, key, day, kind, body, at=None):
        try:
            with self.connect() as db:
                db.execute('INSERT INTO breakout_incidents(key,day,at,kind,body) VALUES(?,?,?,?,?)',
                           (key, day, at or _now(), kind, json.dumps(body, sort_keys=True, default=str)))
            return True
        except sqlite3.IntegrityError:
            return False

    def incidents_for_day(self, day):
        with self.connect() as db:
            rows = db.execute('SELECT key,day,at,kind,body FROM breakout_incidents WHERE day=? ORDER BY id', (day,)).fetchall()
        return [{'key': key, 'day': d, 'at': at, 'kind': kind, 'detail': json.loads(body)} for key, d, at, kind, body in rows]

    def recent_incidents(self, limit=20):
        with self.connect() as db:
            rows = db.execute('SELECT key,day,at,kind,body FROM breakout_incidents ORDER BY id DESC LIMIT ?', (limit,)).fetchall()
        return [{'key': key, 'day': d, 'at': at, 'kind': kind, 'detail': json.loads(body)} for key, d, at, kind, body in rows]
