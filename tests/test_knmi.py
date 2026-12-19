from contextlib import closing
from unittest.mock import Mock

import numpy as np
import pandas as pd

from roofcast import knmi
from roofcast.engine import Engine


def test_rule_needs_a_big_miss_and_agreement():
    assert knmi.rule(0.7, 0.6)            # panels 30 % under forecast, KNMI also lower: use KNMI
    assert not knmi.rule(0.7, 1.3)        # KNMI disagrees with what the panels just did
    assert not knmi.rule(0.9, 0.6)        # last hour within 20 %: keep the forecast
    assert knmi.rule(1.4, 1.5) and not knmi.rule(np.nan, 1.5)


def test_grid_index():
    assert knmi.grid_index(35.0, -11.0) == (0, 0)
    assert knmi.grid_index(52.37, 4.90) == (347, 318)


def test_knmi_uses_full_hours_after_file_availability(cfg, monkeypatch):
    eng = Engine(cfg, ha=Mock())
    eng.ha.hour_means.return_value = {x.entities[0]: 1000 for x in cfg.arrays}
    now = pd.Timestamp('2026-10-24T10:42Z')
    monkeypatch.setattr(eng, 'now', lambda: now)
    monkeypatch.setenv(cfg.knmi_key_env, 'offline-test')
    session = Mock(headers={})
    session.get.return_value.json.side_effect = [
        {'files': [{'filename': 'prefix__x__20261024T100000', 'created': '2026-10-24T10:25Z'}]},
        {'temporaryDownloadUrl': 'https://example.invalid'}]
    monkeypatch.setattr(knmi.requests, 'Session', lambda: session)
    monkeypatch.setattr(knmi.requests, 'get', Mock(return_value=Mock(content=b'')))
    monkeypatch.setattr(knmi, 'ghi_15min', lambda *args: pd.Series(300.0, index=range(15, 241, 15)))
    hour = int(now.floor('h').timestamp())
    with closing(eng.db()) as c, c:
        for lead in range(-1, 4):
            t = hour + lead * 3600
            c.execute('insert into out(issue,target,p50) values(?,?,4)', (hour - 4000, t))
            c.execute("insert into nwp(issue,provider,target,ghi) values(?,'model',?,600)", (hour - 4000, t))
    assert knmi.main(eng) == 0
    with closing(eng.db()) as c:
        rows = c.execute("select target,kw,kw10 from ext where provider='knmi' order by target").fetchall()
    assert rows == [(hour + lead * 3600, 2, 4) for lead in (1, 2, 3)]
