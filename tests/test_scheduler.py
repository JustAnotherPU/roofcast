import datetime as dt
import json
import os
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from roofcast import poll

from conftest import ROOT


@pytest.mark.parametrize('mode,calibration,learn_status,expected', [
    ('poll', 'missing', 0, 'check listen wait learn run'),
    ('poll', 'corrupt', 0, 'check listen wait learn run'),
    ('poll', 'missing', 1, 'check listen wait learn'),
    ('poll', 'fresh', 0, 'check listen run'),
    ('poll', 'stale', 1, 'check listen learn run'),
    ('push', 'missing', 0, 'check learn'),
])
def test_scheduler_startup(cfg, monkeypatch, mode, calibration, learn_status, expected):
    """Run the real listener startup and scheduler through to the first timer tick, without sockets or subprocesses."""
    monkeypatch.syspath_prepend(ROOT)  # the Docker entry point is not part of the installed package
    from deploy.docker import scheduler

    cfg.ha_mode = mode
    cal = Path(cfg.path('calibration.json'))
    if calibration == 'corrupt':
        cal.write_text('{')
    elif calibration != 'missing':
        cal.write_text(json.dumps({'models': {}, 'quantiles': {'p10': 0.6, 'p25': 0.8, 'p50': 1, 'p90': 1.2}}))
        if calibration == 'stale':
            os.utime(cal, (0, 0))

    calls = []

    def command(name):
        calls.append(name)
        return learn_status if name == 'learn' else 0

    def upload(days_ago):
        start = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0) - dt.timedelta(days=days_ago)
        row = {'start': start.isoformat(), 'end': (start + dt.timedelta(hours=1)).isoformat(), 'mean': 100}
        poll.PollStore(cfg).ingest({'statistics': {e: [row] for a in cfg.arrays for e in a.entities}})

    def wait(seconds):
        assert calls == ['check', 'listen']
        calls.append('wait')
        upload(1)

    if mode == 'poll':
        cfg.poll_token_env = 'POLL_SECRET'
        monkeypatch.setenv('POLL_SECRET', 'secret')
        upload(7)  # an older batch alone must not trigger the first learn
    monkeypatch.setattr(poll, 'ThreadingHTTPServer', Mock())
    monkeypatch.setattr(poll, 'threading', Mock())
    poll.threading.Thread.return_value.start.side_effect = lambda: calls.append('listen')
    monkeypatch.setattr(poll, 'time', Mock(sleep=wait))
    monkeypatch.setattr(scheduler, 'signal', Mock())
    monkeypatch.setattr(scheduler.sys, 'argv', ['scheduler.py'])
    monkeypatch.setattr(scheduler, 'load', lambda path: cfg)
    monkeypatch.setattr(scheduler, 'roofcast', command)
    monkeypatch.setattr(scheduler, 'time', Mock(time=time.time, sleep=Mock(side_effect=StopIteration)))
    with pytest.raises(StopIteration):
        scheduler.main()
    assert calls == expected.split()
    assert poll.ThreadingHTTPServer.call_count == (1 if mode == 'poll' else 0)


def test_cold_start_without_recent_pv_is_bounded(cfg, monkeypatch, capsys):
    cfg.ha_mode = 'poll'
    cfg.poll_token_env = 'POLL_SECRET'
    monkeypatch.setenv('POLL_SECRET', 'secret')
    monkeypatch.setattr(poll, 'ThreadingHTTPServer', Mock())
    monkeypatch.setattr(poll, 'threading', Mock())
    monkeypatch.setattr(poll, 'time', Mock())
    monkeypatch.setattr(poll.PollStore, 'has_recent_pv', lambda self: False)
    assert poll.serve(cfg) is False
    assert sum(call.args[0] for call in poll.time.sleep.call_args_list) == 30 * 60
    assert 'no recent PV' in capsys.readouterr().out
