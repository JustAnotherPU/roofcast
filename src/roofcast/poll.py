"""HA initiates both requests. Only use on a private Docker network or publish to loopback."""
from __future__ import annotations

import datetime as dt
import hmac
import json
import math
import os
import sqlite3
import tempfile
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pandas as pd

from .config import Config

MAX_UPLOAD = 2 * 1024 * 1024


class InvalidStatistics(ValueError):
    """A validation message safe to log without including the uploaded data."""


class PollStore:
    """Exchange hourly means and complete forecast snapshots between the scheduler and CLI processes."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.db = cfg.path('statistics.db')
        self.forecast = Path(cfg.path('forecast.json'))
        self.pv = {e for a in cfg.arrays for e in a.entities}
        self.allowed = self.pv | {e for e in (cfg.grid_entity, cfg.soc_entity) if e}
        self.today = None
        self.waiting_for_pv = False
        with closing(sqlite3.connect(self.db)) as db:
            db.execute('create table if not exists means (entity text, hour integer, value real, primary key(entity, hour))')

    def ingest(self, payload: dict) -> int:
        """Accept HA recorder.get_statistics responses in overlapping batches. Reject a bad batch as a whole."""
        data = payload.get('statistics') if isinstance(payload, dict) else None
        if not isinstance(data, dict) or not data or not data.keys() <= self.allowed:
            raise InvalidStatistics('expected non-empty statistics with IDs from arrays or curtailment')
        now = dt.datetime.now(dt.timezone.utc).timestamp()
        cutoff = now - (self.cfg.history_days + 1) * 86400
        rows = []
        for entity, series in data.items():
            if not isinstance(series, list):
                raise InvalidStatistics('expected a list per statistic ID')
            for item in series:
                try:
                    start = dt.datetime.fromisoformat(item['start'])
                    end = dt.datetime.fromisoformat(item['end'])
                except (KeyError, ValueError, TypeError):
                    raise InvalidStatistics('each measurement needs ISO start and end times') from None
                if (start.tzinfo is None or end.tzinfo is None or start.timestamp() % 3600
                        or end.timestamp() - start.timestamp() != 3600 or start.timestamp() > now):
                    raise InvalidStatistics('expected UTC-aligned hourly statistics with an offset, not in the future')
                value = item.get('mean')
                if value is None or start.timestamp() < cutoff:
                    continue
                if type(value) not in (int, float) or not math.isfinite(value):
                    raise InvalidStatistics('expected a finite numeric mean')
                rows.append((entity, int(start.timestamp()), value))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executemany('insert or replace into means values (?, ?, ?)', rows)
            db.execute('delete from means where hour < ?', (cutoff,))
        return len(rows)

    def statistics(self, ids: list[str], start: str) -> dict[str, pd.Series]:
        result = {}
        with closing(sqlite3.connect(self.db)) as db:
            for entity in ids:
                rows = db.execute('select hour, value from means where entity=? and hour>=? order by hour',
                                  (entity, pd.Timestamp(start).timestamp())).fetchall()
                if rows:
                    hours, values = zip(*rows)
                    result[entity] = pd.Series(values, index=pd.to_datetime(hours, unit='s', utc=True), dtype=float)
        return result

    def has_recent_pv(self, *, timeout: float = 5) -> bool:
        start = dt.datetime.now(dt.timezone.utc).timestamp() - 2 * 86400
        placeholders = ','.join('?' for _ in self.pv)
        with closing(sqlite3.connect(self.db, timeout=timeout)) as db:
            row = db.execute(f'select 1 from means where entity in ({placeholders}) and hour >= ? limit 1',
                             (*self.pv, start)).fetchone()
        return row is not None

    def set_state(self, entity: str, state, attrs: dict) -> None:
        entry = {'state': state, 'attributes': attrs}
        if entity == self.cfg.sensor_today:
            self.today = entry
            return
        if entity != self.cfg.sensor_tomorrow or self.today is None:
            raise ValueError('incomplete forecast')
        # A reader must never see a mix of two runs, even if the second write fails.
        body = json.dumps({'today': self.today, 'tomorrow': entry}, allow_nan=False)
        out = tempfile.NamedTemporaryFile('w', dir=self.forecast.parent, delete=False)
        try:
            with out:
                out.write(body)
                out.flush()
                os.fsync(out.fileno())
            os.replace(out.name, self.forecast)
        finally:
            Path(out.name).unlink(missing_ok=True)
        self.today = None


def handler(store):
    token = store.cfg.poll_token()

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def authorized(self):
            supplied = self.headers.get('Authorization', '')
            if supplied.isascii() and hmac.compare_digest(supplied, f'Bearer {token}'):
                return True
            self.reply(401, b'{"error":"bearer token required"}')
            return False

        def reply(self, status, body):
            self.send_response(status)
            if status == 401:
                self.send_header('WWW-Authenticate', 'Bearer')
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self.authorized():
                return
            if self.path != '/forecast':
                return self.send_error(404)
            if store.waiting_for_pv:
                # A partially restored data directory may still contain an old forecast.
                return self.reply(503, b'{"error":"waiting for PV measurements","needs_history":true}')
            # Keep the snapshot readable within HA's five-second timeout during a concurrent upload.
            try:
                needs_history = not store.has_recent_pv(timeout=1)
            except sqlite3.OperationalError as e:
                self.log_error('cannot check statistics: %s', e)
                needs_history = False  # Defer the backfill decision to the next poll.
            try:
                data = json.loads(store.forecast.read_bytes())
            except (FileNotFoundError, ValueError):
                body = {'error': 'waiting for first forecast', 'needs_history': needs_history}
                return self.reply(503, json.dumps(body).encode())
            # A saved calibration and forecast can outlive statistics.db.
            data['needs_history'] = needs_history
            self.reply(200, json.dumps(data).encode())

        def do_POST(self):
            if not self.authorized():
                return
            if self.path != '/statistics':
                return self.send_error(404)
            if self.headers.get_content_type() != 'application/json':
                return self.send_error(415)
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= MAX_UPLOAD:
                    return self.send_error(413)
                count = store.ingest(json.loads(self.rfile.read(size)))
            except InvalidStatistics as e:
                self.log_error('rejected /statistics: %s', e)
                return self.reply(400, json.dumps({'error': str(e)}).encode())
            except sqlite3.OperationalError as e:
                self.log_error('cannot store /statistics: %s', e)
                return self.reply(503, b'{"error":"statistics store unavailable"}')
            except (ValueError, OverflowError, RecursionError):
                self.log_error('rejected /statistics: invalid JSON, length or number')
                return self.reply(400, b'{"error":"invalid hourly statistics"}')
            self.reply(200, json.dumps({'accepted': count}).encode())
    return Handler


def serve(cfg: Config) -> bool:
    """Start the listener and return whether a usable calibration was already on disk."""
    from .engine import Engine

    store = PollStore(cfg)
    calibrated = Engine(cfg).load_cal() is not None
    store.waiting_for_pv = not calibrated
    server = ThreadingHTTPServer(('0.0.0.0', 8080), handler(store))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print('poll mode: listening on port 8080, authentication: bearer token', flush=True)
    if calibrated:
        return True
    print('waiting for recent PV measurements before the first calibration', flush=True)
    # A first import may arrive in batches, oldest first. Wait for the recent hours.
    for _ in range(30 * 60 // 5):
        if store.has_recent_pv():
            break
        time.sleep(5)
    else:
        print('no recent PV after 30 minutes, continuing with available history. Check HA statistic IDs.', flush=True)
    store.waiting_for_pv = False
    return False
