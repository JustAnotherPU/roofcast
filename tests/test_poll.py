import datetime as dt
import io
import json
import socket
from http import HTTPStatus
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest
import yaml

from roofcast import cli, poll
from roofcast.config import ConfigError, parse
from roofcast.engine import Engine
from roofcast.poll import MAX_UPLOAD, PollStore, handler

from conftest import ROOT, clear_sky_weather


@pytest.fixture
def store(cfg, monkeypatch):
    cfg.ha_mode = 'poll'
    cfg.poll_token_env = 'POLL_SECRET'
    monkeypatch.setenv('POLL_SECRET', 'secret')
    monkeypatch.delenv('HA_TOKEN', raising=False)
    return Engine(cfg).ha


def observation(entity='sensor.inverter_pv1_power', value=123):
    start = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0) - dt.timedelta(hours=3)
    return {'statistics': {entity: [{'start': start.isoformat(), 'end': (start + dt.timedelta(hours=1)).isoformat(),
                                     'mean': value}]}}


def test_history_is_persistent_and_idempotent(store):
    assert isinstance(store, PollStore)
    assert store.ingest(observation()) == 1
    assert store.ingest(observation(value=456)) == 1
    assert store.ingest(observation(value=None)) == 0
    stats = PollStore(store.cfg).statistics(['sensor.inverter_pv1_power'], '2020-01-01T00:00:00Z')
    values = stats['sensor.inverter_pv1_power']
    assert values.tolist() == [456]
    assert str(values.index.tz) == 'UTC'
    assert not store.statistics(list(stats), dt.datetime.now(dt.timezone.utc).isoformat())


def test_complete_forecast_only(store):
    store.set_state(store.cfg.sensor_today, 1, {'detailedForecast': [1]})
    assert not store.forecast.exists()
    store.set_state(store.cfg.sensor_tomorrow, 2, {})
    store.set_state(store.cfg.sensor_today, 3, {})
    with pytest.raises(ValueError):
        store.set_state(store.cfg.sensor_tomorrow, float('nan'), {})
    assert json.loads(store.forecast.read_bytes()) == {
        'today': {'state': 1, 'attributes': {'detailedForecast': [1]}},
        'tomorrow': {'state': 2, 'attributes': {}}}


def request(store, method, path, body=b'', mime='application/json', size=None, auth='Bearer secret'):
    authorization = f'Authorization: {auth}\r\n' if auth else ''

    class Connection:
        response = io.BytesIO()

        def makefile(self, *args):
            return io.BytesIO(f'{method} {path} HTTP/1.0\r\n{authorization}Content-Type: {mime}\r\n'
                              f'Content-Length: {len(body) if size is None else size}\r\n\r\n'.encode() + body)

        def settimeout(self, timeout):
            pass

        def sendall(self, data):
            self.response.write(data)

    conn = Connection()
    handler(store)(conn, ('127.0.0.1', 123), None)
    headers, data = conn.response.getvalue().split(b'\r\n\r\n', 1)
    return HTTPStatus(int(headers.split()[1])), data


def test_http(store):
    status, body = request(store, 'GET', '/forecast')
    assert status == 503 and json.loads(body)['needs_history'] is True
    assert request(store, 'GET', '/statistics')[0] == 404
    assert request(store, 'GET', '/../config.yaml')[0] == 404
    assert request(store, 'POST', '/forecast')[0] == 404
    assert request(store, 'POST', '/statistics', mime='text/plain')[0] == 415
    assert request(store, 'POST', '/statistics', size=MAX_UPLOAD + 1)[0] == 413
    assert request(store, 'POST', '/statistics', b'bad')[0] == 400
    assert request(store, 'POST', '/statistics', json.dumps(observation()).encode())[0] == 200
    status, body = request(store, 'GET', '/forecast')
    assert status == 503 and json.loads(body)['needs_history'] is False
    store.set_state(store.cfg.sensor_today, 10, {})
    store.set_state(store.cfg.sensor_tomorrow, 20, {})
    status, body = request(store, 'GET', '/forecast')
    assert status == 200 and json.loads(body) == {**json.loads(store.forecast.read_bytes()), 'needs_history': False}


def test_restored_calibration_and_snapshot_without_history(store):
    cal = {'models': {}, 'quantiles': {'p10': 0.6, 'p25': 0.8, 'p50': 1, 'p90': 1.2}}
    Path(store.cfg.path('calibration.json')).write_text(json.dumps(cal))
    assert Engine(store.cfg).load_cal() == cal
    store.set_state(store.cfg.sensor_today, 1, {})
    store.set_state(store.cfg.sensor_tomorrow, 2, {})
    status, body = request(store, 'GET', '/forecast')
    assert status == 200 and json.loads(body)['needs_history'] is True
    store.ingest(observation())
    assert json.loads(request(store, 'GET', '/forecast')[1])['needs_history'] is False


def test_cached_forecast_cannot_block_a_new_import(store):
    store.set_state(store.cfg.sensor_today, 1, {})
    store.set_state(store.cfg.sensor_tomorrow, 2, {})
    store.waiting_for_pv = True
    status, body = request(store, 'GET', '/forecast')
    assert status == 503 and json.loads(body)['needs_history'] is True


@pytest.mark.parametrize('bad', [observation('sensor.other'), observation(value=float('inf')),
                                 observation(value='NaN'), observation(value=True), {}, []])
def test_reject_bad_payloads(store, bad):
    assert request(store, 'POST', '/statistics', json.dumps(bad).encode())[0] == 400


def test_missing_and_null_means_do_not_reject_other_rows(store):
    data = observation()
    rows = data['statistics']['sensor.inverter_pv1_power']
    rows.extend([{'start': rows[0]['start'], 'end': rows[0]['end']}, {**rows[0], 'mean': None}])
    status, body = request(store, 'POST', '/statistics', json.dumps(data).encode())
    assert status == 200 and json.loads(body)['accepted'] == 1


@pytest.mark.parametrize('bad', [
    {'start': '2020-01-01T10:00', 'end': '2020-01-01T11:00'},
    {'start': '2020-01-01T10:30Z', 'end': '2020-01-01T11:30Z'},
    {'start': '2020-01-01T10:00Z', 'end': '2020-01-01T12:00Z'},
    {'start': 'bad', 'end': None}, {'mean': 2}, None,
])
def test_invalid_row_rejects_whole_batch(store, bad):
    data = observation()
    data['statistics']['sensor.inverter_pv1_power'].append(bad)
    assert request(store, 'POST', '/statistics', json.dumps(data).encode())[0] == 400
    assert not store.statistics(list(store.pv), '2020-01-01T00:00:00Z')


def test_listener_requires_a_token_even_with_a_manually_built_config(store):
    store.cfg.poll_token_env = None
    with pytest.raises(ConfigError, match='poll_token'):
        handler(store)


def test_bearer_token_protects_both_routes(store):
    for auth in (None, 'Bearer wrong', 'Basic secret'):
        assert request(store, 'GET', '/forecast', auth=auth)[0] == 401
        assert request(store, 'POST', '/statistics', json.dumps(observation()).encode(), auth=auth)[0] == 401
    assert not store.statistics(list(store.pv), '2020-01-01T00:00:00Z')
    assert request(store, 'GET', '/forecast', auth='Bearer secret')[0] == 503
    assert request(store, 'POST', '/statistics', json.dumps(observation()).encode(), auth='Bearer secret')[0] == 200


def test_forecast_does_not_wait_for_another_connection(store):
    """Exercise the listener offline, without binding a port or making a network connection."""
    store.set_state(store.cfg.sensor_today, 10, {})
    store.set_state(store.cfg.sensor_tomorrow, 20, {})
    with poll.ThreadingHTTPServer(('127.0.0.1', 0), handler(store), bind_and_activate=False) as server:
        idle, first = socket.socketpair()
        client, second = socket.socketpair()
        with idle, client:
            server.process_request(first, ('127.0.0.1', 1))
            server.process_request(second, ('127.0.0.1', 2))
            client.settimeout(2)
            client.sendall(b'GET /forecast HTTP/1.0\r\nAuthorization: Bearer secret\r\n\r\n')
            with client.makefile('rb') as response:
                assert response.read().split()[1] == b'200'


def test_busy_statistics_store_preserves_snapshot_and_defers_backfill(store, monkeypatch):
    busy = Mock(side_effect=poll.sqlite3.OperationalError('database is locked'))
    monkeypatch.setattr(store, 'has_recent_pv', busy)
    status, body = request(store, 'GET', '/forecast')
    assert status == 503 and json.loads(body)['needs_history'] is False
    store.set_state(store.cfg.sensor_today, 10, {})
    store.set_state(store.cfg.sensor_tomorrow, 20, {})
    status, body = request(store, 'GET', '/forecast')
    assert status == 200 and json.loads(body) == {**json.loads(store.forecast.read_bytes()), 'needs_history': False}


def test_busy_statistics_store_returns_service_unavailable(store, monkeypatch):
    monkeypatch.setattr(store, 'ingest', Mock(side_effect=poll.sqlite3.OperationalError('database is locked')))
    status, body = request(store, 'POST', '/statistics', json.dumps(observation()).encode())
    assert status == 503
    assert b'database is locked' not in body


@pytest.mark.parametrize('operation', ['fsync', 'replace'])
def test_failed_forecast_write_keeps_previous_snapshot_and_cleans_up(store, monkeypatch, operation):
    store.forecast.write_bytes(b'old')
    before = set(store.forecast.parent.iterdir())
    monkeypatch.setattr(poll.os, operation, Mock(side_effect=OSError('disk error')))
    store.set_state(store.cfg.sensor_today, 1, {})
    with pytest.raises(OSError):
        store.set_state(store.cfg.sensor_tomorrow, 2, {})
    assert store.forecast.read_bytes() == b'old'
    assert set(store.forecast.parent.iterdir()) == before


def test_posted_measurements_calibrate_and_publish_across_runs(store, monkeypatch):
    cfg = store.cfg
    cfg.models = cfg.models[:1]
    now = pd.Timestamp('2026-10-24T10:05Z')
    monkeypatch.setattr(Engine, 'now', lambda self: now)
    monkeypatch.setattr(poll, 'dt', Mock(wraps=dt))
    poll.dt.datetime.now.return_value = now
    weather = clear_sky_weather(cfg, '2026-09-25', 34 * 24)
    monkeypatch.setattr(Engine, 'fetch_prev_runs', lambda *args: weather)
    engine = Engine(cfg)
    pv = engine.pv(weather.iloc[:28 * 24])
    stats = {a.entities[0]: [{'start': t.isoformat(), 'end': (t + pd.Timedelta(hours=1)).isoformat(), 'mean': kw * 900}
                             for t, kw in pv[a.name].items()] for a in cfg.arrays}  # 90% yield, measured in W
    status, body = request(store, 'POST', '/statistics', json.dumps({'statistics': stats}).encode())
    assert status == 200 and json.loads(body)['accepted'] == 28 * 24 * len(cfg.arrays)
    assert engine.learn() == 0
    cal = json.loads(Path(engine.cal_path).read_bytes())
    assert cal['n_hours'] == 28 * 24
    assert cal['models'][f'{cfg.models[0]}|1']['south']['g'] == pytest.approx(0.9)
    forecast = weather.iloc[28 * 24:]
    hourly = {'time': (forecast.index + pd.Timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M').tolist(),
              **forecast.to_dict('list')}
    response = Mock()
    response.json.return_value = {'hourly': hourly}
    monkeypatch.setattr('roofcast.engine.om_get', lambda *args, **kwargs: response)
    assert Engine(cfg).run() == 0
    status, body = request(store, 'GET', '/forecast')
    report = json.loads(body)
    assert status == 200 and report['today']['attributes']['calibration_hours'] == 28 * 24
    assert report['today']['state'] > 0 and report['tomorrow']['state'] > 0


@pytest.fixture
def poll_config():
    raw = yaml.safe_load(Path(ROOT, 'roofcast.example.yaml').read_text())
    raw['home_assistant'] = {'mode': 'poll', 'poll_token_env': 'POLL_SECRET'}
    return raw


@pytest.mark.parametrize('section,message', [
    ({'knmi': {'enabled': True}}, 'poll mode'),
    ({'compare': {'solcast_entities': ['sensor.other']}}, 'poll mode'),
    ({'publish': {'today': 'sensor.same', 'tomorrow': 'sensor.same'}}, 'distinct'),
    ({'home_assistant': {'mode': 'typo'}}, 'home_assistant.mode'),
    ({'home_assistant': {'mode': 'poll'}}, 'poll_token_env.*poll_token_file'),
    ({'home_assistant': {'mode': 'poll', 'poll_token_env': ''}}, 'poll_token_env'),
    ({'home_assistant': {'mode': 'poll', 'poll_token_file': None}}, 'poll_token_file'),
    ({'home_assistant': {'mode': 'poll', 'poll_token_file': 'token', 'poll_token_env': 'TOKEN'}}, 'either'),
])
def test_invalid_poll_config(poll_config, section, message):
    with pytest.raises(ConfigError, match=message):
        parse({**poll_config, **section})


def test_check_requires_only_the_configured_poll_token(poll_config, tmp_path, monkeypatch):
    config = tmp_path / 'config.yaml'
    config.write_text(yaml.safe_dump(poll_config))
    monkeypatch.delenv('HA_TOKEN', raising=False)
    monkeypatch.delenv('POLL_SECRET', raising=False)
    assert cli.main(['-c', str(config), 'check']) == 2
    monkeypatch.setenv('POLL_SECRET', '   ')
    assert cli.main(['-c', str(config), 'check']) == 2
    monkeypatch.setenv('POLL_SECRET', 'secret')
    assert cli.main(['-c', str(config), 'check']) == 0


def test_mounted_secret_fails_closed(poll_config, tmp_path):
    secret = tmp_path / 'token'
    poll_config['home_assistant'] = {'mode': 'poll', 'poll_token_file': str(secret)}
    cfg = parse(poll_config)
    with pytest.raises(ConfigError):
        cfg.poll_token()
    secret.write_text('   ')
    with pytest.raises(ConfigError):
        cfg.poll_token()
    secret.write_text('secret\n')
    assert cfg.poll_token() == 'secret'
