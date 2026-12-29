"""Render the polling example's expressions with fixed HA responses and clocks."""
from datetime import UTC, datetime, timedelta, timezone
from itertools import pairwise
from pathlib import Path

import pytest
import yaml
from jinja2 import StrictUndefined
from jinja2.nativetypes import NativeEnvironment

from conftest import ROOT


class HALoader(yaml.SafeLoader):
    pass


HALoader.add_constructor('!secret', lambda loader, node: ('!secret', loader.construct_scalar(node)))
PACKAGE = yaml.load(Path(ROOT, 'ha/poll.yaml').read_text(), Loader=HALoader)
TEMPLATE = PACKAGE['template'][0]
ENV = NativeEnvironment(undefined=StrictUndefined)
FULL = range(150, -1, -15)


@pytest.mark.parametrize('command', ['roofcast_forecast', 'roofcast_statistics'])
def test_both_endpoints_use_the_poll_secret(command):
    assert PACKAGE['rest_command'][command]['headers']['Authorization'] == ('!secret', 'roofcast_auth')


def render(expr, ctx):
    return ENV.from_string(expr).render(ctx) if isinstance(expr, str) else expr


def context(hour, minute, status, content, platform='time_pattern'):
    utc = datetime(2026, 6, 1, hour, minute, tzinfo=UTC)
    ctx = dict(utcnow=lambda: utc, now=lambda: utc.astimezone(timezone(timedelta(hours=2))), timedelta=timedelta,
               as_timestamp=lambda value, default=0: datetime.fromisoformat(str(value)).timestamp() if value else default,
               forecast={'status': status, 'content': content}, trigger={'platform': platform})
    for key, value in TEMPLATE['actions'][1]['variables'].items():
        ctx[key] = render(value, ctx)
    return ctx


@pytest.mark.parametrize('hour,minute,status,needs_history,platform,boundaries', [
    (8, 15, 200, True, 'time_pattern', FULL),
    (8, 15, 200, False, 'time_pattern', [2, 0]),
    (8, 20, 200, False, 'event', FULL),
    (1, 15, 200, False, 'time_pattern', FULL),
    (8, 20, 503, True, 'time_pattern', FULL),
    (8, 20, 503, False, 'time_pattern', []),
    (8, 20, 200, False, 'time_pattern', []),
    (1, 15, 401, False, 'time_pattern', []),
])
def test_history_batches(hour, minute, status, needs_history, platform, boundaries):
    ctx = context(hour, minute, status, {'needs_history': needs_history}, platform)
    upload = TEMPLATE['actions'][2]
    assert render(upload['if'], ctx) is bool(boundaries)
    if not boundaries:
        return
    for key, value in upload['then'][0]['variables'].items():
        ctx[key] = render(value, ctx)
    repeat = upload['then'][1]['repeat']
    data = next(step['data'] for step in repeat['sequence'] if step.get('action') == 'recorder.get_statistics')
    assert render(repeat['count'], ctx) == len(boundaries) - 1
    for index, (start, end) in enumerate(pairwise(boundaries), 1):
        ctx['repeat'] = {'index': index}
        assert render(data['start_time'], ctx) == ctx['utcnow']() - timedelta(days=start)
        assert render(data['end_time'], ctx) == ctx['utcnow']() - timedelta(days=end)


def test_fresh_forecast_spans_local_midnight():
    daily = {f'2026-06-0{day}': {'p50': day * 10} for day in (1, 2, 3)}
    attrs = {'generated_at': '2026-06-01T21:52:00Z', 'models_ok': 3, 'daily': daily}
    ctx = context(22, 0, 200, {'today': {'attributes': attrs}})
    assert all(render(sensor['availability'], ctx) for sensor in TEMPLATE['sensor'])
    assert [render(sensor['state'], ctx) for sensor in TEMPLATE['sensor']] == [20, 30]
