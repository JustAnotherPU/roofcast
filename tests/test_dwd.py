"""Offline replay of a native DWD MTG response from Open-Meteo (Nicosia city centre, 19 Dec 2026)."""
import json
import runpy
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest
import requests

from roofcast import dwd, nowcast
from roofcast.engine import Engine

NOW = pd.Timestamp('2026-12-19T10:47Z')
ISSUE = int(NOW.timestamp())
HOUR = int(NOW.floor('h').timestamp())


@pytest.fixture
def response():
    return json.loads((Path(__file__).parent / 'fixtures/dwd_nicosia.json').read_text())


def test_native_observation_time_is_interval_end(response):
    h = response['hourly']
    assert dwd.observation(h, NOW) == (pd.Timestamp('2026-12-19T10:20Z'), 538, 513)  # followed by nulls
    assert dwd.observation(h, pd.Timestamp('2026-12-19T08:42Z'))[1:] == (429, 483)
    assert dwd.observation(h, NOW + pd.Timedelta(minutes=14)) is None
    assert dwd.observation(h, NOW - pd.Timedelta(hours=3)) is None


@pytest.mark.parametrize('ghi,clear', [(None, None), (0, 0), (20, 25), (-1, 200), (5000, 200)])
def test_bad_or_dark_observation(ghi, clear):
    hourly = {'time': ['2026-12-19T10:20'], 'shortwave_radiation': [ghi], 'shortwave_radiation_clear_sky': [clear]}
    assert dwd.observation(hourly, NOW) is None


def test_persistence_uses_one_clear_sky_model_and_bounds_enhancement():
    loc = Mock()
    loc.get_clearsky.side_effect = lambda times: pd.DataFrame({'ghi': [100] + [300] * 18}, index=times)
    obs = pd.Timestamp('2026-12-19T10:20Z')
    assert list(dwd.persistence(loc, NOW, obs, 50, 120)) == [150] * 3
    assert loc.get_clearsky.call_args.args[0][0] == obs - pd.Timedelta(minutes=5)
    assert list(dwd.persistence(loc, NOW, obs, 250, 120)) == [360] * 3


def test_dwd_schedule_preserves_all_three_leads_over_hour_boundary():
    deploy = Path(__file__).parents[1] / 'deploy'
    jobs = runpy.run_path(str(deploy / 'docker/scheduler.py'))
    assert jobs['DWD_MIN'] == {2, 17, 32, 47}
    assert {m + 5 for m in jobs['DWD_MIN']} == jobs['RUN_MIN']
    assert '*:02,17,32,47:00' in (deploy / 'systemd/roofcast-dwd.timer').read_text()


@pytest.fixture
def site(cfg, monkeypatch, response):
    cfg.latitude, cfg.longitude = 35.17, 33.38
    cfg.dwd_enabled = True
    ha = Mock()
    ha.hour_means.return_value = {x.entities[0]: 1000 for x in cfg.arrays}  # 2 kW actual vs 4 kW forecast
    eng = Engine(cfg, ha=ha)
    monkeypatch.setattr(eng, 'now', lambda: NOW)
    reply = Mock()
    reply.json.return_value = response
    monkeypatch.setattr(dwd, 'om_get', Mock(return_value=reply))
    with closing(eng.db()) as c, c:
        # The previous hour was subsequently revised down. Only the pre-hour forecast is eligible.
        c.executemany('insert into out(issue,target,p50) values(?,?,?)',
                      [(HOUR - 4000, HOUR - 3600, 4), (HOUR - 100, HOUR - 3600, 2)])
        for lead in (1, 2, 3):
            t = HOUR + 3600 * lead
            c.execute("insert into nwp(issue,provider,target,ghi) values(?,'removed',?,1)", (ISSUE - 900, t))
            for issue, p50, ghi in [(ISSUE - 300, 4, 600), (ISSUE + 60, 2, 50)]:
                c.execute('insert into out(issue,target,p50) values(?,?,?)', (issue, t, p50))
                c.execute('insert into nwp(issue,provider,target,ghi) values(?,?,?,?)', (issue, 'model', t, ghi))
    return eng


def test_recorded_feed_archives_three_full_hours_with_as_of_baselines(site):
    assert dwd.main(site) == 0
    url, params = dwd.om_get.call_args.args
    assert url == 'https://satellite-api.open-meteo.com/v1/archive'
    assert params['models'] == 'dwd_sis_europe_africa_v4' and params['temporal_resolution'] == 'native'
    assert params['hourly'] == 'shortwave_radiation,shortwave_radiation_clear_sky'
    assert (params['past_hours'], params['forecast_hours'], params['timezone']) == (2, 1, 'UTC')
    assert 'apikey' not in params
    assert site.ha.hour_means.call_args.args[0] == pd.Timestamp('2026-12-19T09:00Z')
    with closing(site.db()) as c:
        rows = c.execute('select issue,provider,target,kw,kw10 from ext order by target,provider').fetchall()
    assert len(rows) == 6
    for lead, (gated, raw) in enumerate(zip(rows[::2], rows[1::2]), 1):
        assert gated[:3] == (ISSUE, 'dwd', HOUR + lead * 3600)
        assert raw[:3] == (ISSUE, 'dwd_raw', gated[2])
        assert gated[4] == raw[4] == 4
        assert 0 < gated[3] == raw[3] < 4
    assert rows[0][3] > rows[2][3] > rows[4][3]  # declining afternoon clear-sky GHI


@pytest.mark.parametrize('watts', [None, 2000, 3000])
def test_gap_small_miss_or_disagreement_keeps_p50(site, watts):
    site.ha.hour_means.return_value = None if watts is None else {a.entities[0]: watts for a in site.cfg.arrays}
    assert dwd.main(site) == 0
    with closing(site.db()) as c:
        assert c.execute("select count(*) from ext where provider='dwd' and kw=kw10").fetchone()[0] == 3
        assert c.execute("select count(*) from ext where provider='dwd_raw' and kw<kw10").fetchone()[0] == 3


def test_unavailable_feed_leaves_archive_alone(site, capsys):
    dwd.om_get.side_effect = requests.Timeout('sensitive URL')
    assert dwd.main(site) == 1
    assert 'sensitive URL' not in capsys.readouterr().out
    with closing(site.db()) as c:
        assert c.execute('select count(*) from ext').fetchone()[0] == 0


def test_night_skips_network(site, monkeypatch):
    monkeypatch.setattr(site, 'now', lambda: pd.Timestamp('2026-12-19T22:42Z'))
    assert dwd.main(site) == 0
    dwd.om_get.assert_not_called()


def test_score_pairs_each_provider_with_its_own_original_p50(cfg):
    eng = Engine(cfg)
    assert 'nothing to score' in nowcast.score(eng.db_path, 'dwd')
    with closing(eng.db()) as c, c:
        t = HOUR + 3600
        c.execute('insert into actual(hour,total) values(?,?)', (t, 2))
        for provider, gated, raw in [('knmi', 4, 5), ('dwd', 2, 1)]:
            c.executemany('insert into ext values(?,?,?,?,?,?)',
                          [(ISSUE, provider, t, gated, 4, None), (ISSUE, provider + '_raw', t, raw, 4, None)])
    assert 'forecast 100.0%  DWD rule 0.0%  DWD raw 50.0%' in nowcast.score(eng.db_path, 'dwd')
    assert 'KNMI rule 100.0%  KNMI raw 150.0%' in nowcast.score(eng.db_path, 'knmi')
