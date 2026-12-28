"""A made-up roof under made-up clouds: the truth is known, so the map can be checked against it."""
import json
import sqlite3

import numpy as np
import pandas as pd
import pytest

from roofcast import engine as E
from roofcast import shadowmap as S
from roofcast.config import Array, ConfigError, Face, parse
from roofcast.engine import Engine

from conftest import FakeHA, clear_sky_weather

NOW = pd.Timestamp('2026-10-24T18:05Z')
DAYS = 90


def blocked(el, az):
    """A building east of the roof: it takes 80 % of the direct sun below 25 degrees, between azimuth 90 and 150."""
    return np.where((az > 90) & (az < 150) & (el < 25), 0.2, 1.0)


def world(eng, now=NOW, seed=1):
    """(real sky, measured kWh per array) up to `now` and 4 days beyond."""
    g = np.random.default_rng(seed)
    start = now.normalize() - pd.Timedelta(days=DAYS)
    w = clear_sky_weather(eng.cfg, start, (DAYS + 5) * 24)
    day = np.repeat(g.uniform(0.1, 1.0, DAYS + 5), 24)
    c = np.clip(day + g.normal(0, 0.12, len(w)), 0.02, 1)
    w['direct_normal_irradiance'] *= c ** 2
    w['diffuse_radiation'] *= 1 + 0.8 * (1 - c)
    zen = eng.loc.get_solarposition(w.index + pd.Timedelta(minutes=30)).apparent_zenith.values
    w['shortwave_radiation'] = w.direct_normal_irradiance * np.cos(np.radians(zen)).clip(0) + w.diffuse_radiation
    p = S.parts(eng, w)
    y = {a.name: 0.9 * (p[a.name + '_b'] * blocked(p.el, p.saz) + p[a.name + '_d']) for a in eng.cfg.arrays}
    return w, pd.DataFrame(y)


class Resp:
    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data


def make(cfg, monkeypatch, now=NOW, spoil=None):
    cfg.models = cfg.models[:3]
    cfg.history_days = DAYS - 2
    cfg.shadow_map = True
    eng = Engine(cfg, ha=FakeHA())
    monkeypatch.setattr(eng, 'now', lambda: now)
    w, y = world(eng, now)
    eng.truth = y.copy()
    if spoil:
        spoil(y)
    past = y[y.index < now.floor('h')]
    eng.ha.stats = {a.entities[0]: past[a.name] * 1000 for a in cfg.arrays}

    def om_get(url, params, **k):
        h = {'time': [(t + pd.Timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M') for t in w.index]}
        g = np.random.default_rng(sum(map(ord, params['models'])))             # each model misses in its own way, the same on every call
        err = np.repeat(g.uniform(0.8, 1.2, DAYS + 5), 24)
        for v in params['hourly'].split(','):
            base = v.split('_previous_day')[0]
            h[v] = (w[base] * (err if base in E.VARS[:3] else 1)).tolist()
        return Resp({'hourly': h})
    monkeypatch.setattr(E, 'om_get', om_get)
    return eng


def error(eng, name='south'):
    """Error of the learned map on the real sky of the coming days, against the undisturbed truth, in %."""
    s = S.load(eng.map_path, eng.now())
    w, _ = world(eng, eng.now())
    p = S.parts(eng, w)
    f = S.output(s['arrays'][name], p.saz, p.el, p[name + '_b'], p[name + '_d'])
    m = (p.index >= eng.now().normalize()) & (p.el > 0).values
    return float(np.abs(f - eng.truth[name])[m].sum() / eng.truth[name][m].sum() * 100)


def days(y, first, last):
    d = (NOW.normalize() - y.index.normalize()) / pd.Timedelta(days=1)
    return (d >= first) & (d <= last)


def test_the_map_finds_the_obstacle(cfg, monkeypatch):
    eng = make(cfg, monkeypatch)
    assert eng.learn() == 0
    e = S.load(eng.map_path, NOW)['arrays']['south']
    dark, light = S.transmission(e, [120, 200], [14, 24])[0] / 0.9
    assert dark < 0.35 and light == pytest.approx(1, abs=0.05)
    assert error(eng) < 6


@pytest.mark.parametrize('first,last,value', [(1, 3, 0.0), (1, 6, 0.0), (8, 10, 0.004)], ids=['3 days at zero', 'a week of snow', '3 days near zero'])
def test_false_zeros_do_not_darken_the_map(cfg, monkeypatch, first, last, value):
    def spoil(y):
        y.loc[days(y, first, last), :] = value
    eng = make(cfg, monkeypatch, spoil=spoil)
    monkeypatch.setattr(eng, 'dead_hour_kwh', 1e9)                    # the outage filter of learn() sees nothing: the map copes alone
    assert eng.learn() == 0
    assert error(eng) < 7


def test_one_dead_array_does_not_darken_its_map(cfg, monkeypatch):
    """The outage filter looks at the total, so one input at zero while the other works goes past it."""
    def spoil(y):
        y.loc[days(y, 1, 4), 'south'] = 0.0
    eng = make(cfg, monkeypatch, spoil=spoil)
    assert eng.learn() == 0
    assert error(eng) < 7


def test_stuck_sensor_is_left_out(cfg, monkeypatch):
    def spoil(y):
        m = days(y, 1, 8)
        y.loc[m, 'south'] = np.where((y.index[m].hour >= 6) & (y.index[m].hour < 17), 4.0, 0.0)
    eng = make(cfg, monkeypatch, spoil=spoil)
    assert eng.learn() == 0
    assert error(eng) < 7


def test_always_dark_position_is_not_a_fault():
    """A position that never gets sun must stay in the map as dark, not be thrown out as an outage."""
    g = np.random.default_rng(0)
    n = 600
    az, el = np.tile([100.0, 180.0], n // 2), np.full(n, 15.0)
    b, d = g.uniform(0.5, 2, n), np.full(n, 0.05)
    e = S.fit(b, d, b * (az > 150) + d, az, el, np.arange(n) / 10, 4.0)
    assert S.transmission(e, [100], [15])[0][0] < 0.1 and e['ok'].all()


def test_kept_hours_match_the_map_however_many_passes():
    g = np.random.default_rng(3)
    n = 900
    for zeros in (0.1, 0.4, 0.6, 0.75):
        b = g.uniform(0.2, 3, n)
        y = b * np.where(g.random(n) < zeros, g.choice([0, 0.03, 0.06], n), 1)
        e = S.fit(b, 0.1 * b, y, g.uniform(150, 200, n), g.uniform(10, 30, n), np.arange(n) / 10, 4.0)
        assert all(len(e[k]) == e['ok'].sum() for k in ('az', 'el', 'b', 'r', 'w'))


def test_no_history_keeps_the_normal_forecast(cfg, monkeypatch):
    monkeypatch.setattr(S, 'MIN_HOURS', 10_000)
    eng = make(cfg, monkeypatch)
    assert eng.learn() == 0 and eng.load_cal()                        # calibration unharmed
    assert S.load(eng.map_path, NOW) is None
    assert eng.run() == 0
    assert eng.ha.states['sensor.pv_forecast_today'][1]['shadow_map'] == {'enabled': True, 'published': False}


def test_unseen_sun_position_keeps_the_normal_forecast(cfg, monkeypatch):
    """Learned from late July to October: at noon the December sun is 12 degrees lower than anything seen."""
    eng = make(cfg, monkeypatch)
    eng.learn()
    s = S.load(eng.map_path, NOW)
    for day, same in (('2026-12-21', True), ('2026-10-25', False)):
        df = clear_sky_weather(cfg, day + ' 12:00', 1)
        normal = {n: pd.Series(1.0, index=df.index) for n in ('south', 'west')}
        v = S.member(eng, s, cfg.models[0], df, np.ones(1, bool), normal)['south'].iloc[0]
        assert (abs(v - 1) < 0.1) == same, (day, v)


def test_very_dark_position_and_coarse_sensor_stay_in():
    g = np.random.default_rng(0)
    n = 800
    az, el = np.tile([100.0, 180.0], n // 2), np.full(n, 15.0)
    b = g.uniform(0.5, 2, n)
    y = b * np.where(az > 150, 1, 0.05)
    e = S.fit(b, np.zeros(n), y, az, el, np.arange(n) / 10, 4.0)
    assert e['ok'].mean() > 0.99 and S.transmission(e, [100], [15])[0] < 0.1
    low = np.round(g.uniform(0, 0.15, n), 1)                          # 0.1 kWh steps on 4 kWp
    assert not S.flat(low, S.FLAT * 4.0).any()


def test_the_database_is_free_while_the_map_is_learned(cfg, monkeypatch):
    eng = make(cfg, monkeypatch)
    learn, seen = S.learn, []

    def slow(*a):
        c = sqlite3.connect(eng.db_path, timeout=0)
        c.execute("insert into ext values(1, 'x', 1, 0, 0, 0)")
        c.commit()
        seen.append(c.execute('select count(*) from actual').fetchone()[0])
        return learn(*a)
    monkeypatch.setattr(S, 'learn', slow)
    assert eng.learn() == 0 and seen[0] > 1000 and S.load(eng.map_path, NOW)


def test_missing_weather_is_unknown_not_dark(cfg, monkeypatch):
    """One of three models has no data for a month: neither the map nor that model's level may move."""
    def levels(gap):
        eng = make(cfg, monkeypatch)
        fetch, m = eng.fetch_prev_runs, cfg.models[0]

        def holed(model, lead, start, end):
            w = fetch(model, lead, start, end)
            if gap and model == m:
                w.loc[days(w, 5, 35), E.VARS] = np.nan
            return w
        monkeypatch.setattr(eng, 'fetch_prev_runs', holed)
        assert eng.learn() == 0
        s = S.load(eng.map_path, NOW)
        return s['level'][f'{m}|1']['south'], s['arrays']['south']['b'].sum(), error(eng)
    (g0, b0, e0), (g1, b1, e1) = levels(False), levels(True)
    assert g1 == pytest.approx(g0, rel=0.05) and b1 == pytest.approx(b0, rel=0.05) and e1 < 8


def test_new_array_keeps_its_normal_forecast(cfg, monkeypatch):
    cfg.arrays[1].since = NOW.normalize() - pd.Timedelta(days=6)
    eng = make(cfg, monkeypatch)
    assert eng.learn() == 0
    s = S.load(eng.map_path, NOW)
    assert set(s['arrays']) == {'south'}
    df = clear_sky_weather(cfg, '2026-10-25', 24)
    normal = {'south': pd.Series(1.0, index=df.index), 'west': pd.Series(2.0, index=df.index)}
    out = S.member(eng, s, cfg.models[0], df, np.zeros(24, bool), normal)
    assert (out['west'] == 2.0).all() and (out['south'] != 1.0).any()


def test_two_faces_on_one_input(cfg, monkeypatch):
    cfg.arrays = [Array('south', [Face(90, 30, 3.0), Face(270, 30, 3.0)], ['sensor.inverter_pv1_power'])]
    eng = make(cfg, monkeypatch)
    assert eng.learn() == 0
    assert error(eng) < 8


def test_south_of_the_equator(cfg, monkeypatch):
    """The midday sun is in the north there: azimuth jumps from 359 to 0 in the middle of the day."""
    cfg.latitude, cfg.longitude, cfg.timezone = -33.9, 18.4, 'Africa/Johannesburg'
    for a in cfg.arrays:
        a.faces[0].azimuth = (180 - a.faces[0].azimuth) % 360
    eng = make(cfg, monkeypatch)
    assert eng.learn() == 0
    assert error(eng) < 6
    e = S.load(eng.map_path, NOW)['arrays']['south']
    a, b = S.transmission(e, [359.9, 0.1], [50, 50])[0]
    assert a == pytest.approx(b, abs=0.01)


# ---------------------------------------------------------------- the switch
def table(map_err, normal_err, n=28):
    """n days of 10 kWh over 5 hours; errors per hour as a share, one value or one per day (oldest first)."""
    rows = []
    for i in range(n):
        for h in range(5):
            m, o = (x[i] if np.ndim(x) else x for x in (map_err, normal_err))
            rows.append({'target': i * 86400 + h * 3600, 'raw': 2.0, 'map': 2 * (1 + m), 'normal': 2 * (1 + o), 'y': 2.0,
                         'day': pd.Timestamp('2026-10-01') + pd.Timedelta(days=i), 'age': n - i})
    return pd.DataFrame(rows)


def test_decision():
    assert not S.decide(pd.DataFrame(), False)['use']
    assert not S.decide(table(0.1, 0.3, n=13), False)['use']                         # too early
    assert S.decide(table(0.1, 0.3, n=14), False)['use']
    assert not S.decide(table(0.295, 0.3), False)['use']                             # no clear lead: does not start
    assert S.decide(table(0.295, 0.3), True)['use']                                  # but keeps going
    assert not S.decide(table(0.31, 0.3), True)['use']
    late = np.r_[np.full(21, 0.05), np.full(7, 0.5)]
    assert not S.decide(table(late, 0.3), True)['use']                               # better over a month, bad this week


def test_scored_reads_only_what_was_archived_the_evening_before(cfg, monkeypatch):
    eng = make(cfg, monkeypatch)
    c = eng.db()
    d = pd.Timestamp('2026-10-22', tz=cfg.timezone)
    hours = pd.date_range(d.tz_convert('UTC'), periods=24, freq='h')
    for issue, v in ((d - pd.Timedelta(hours=4), 1.0), (d - pd.Timedelta(hours=2), 5.0), (d + pd.Timedelta(hours=9), 9.0)):
        c.executemany('insert into trial values(?,?,?,?,?)', [(int(issue.timestamp()), int(t.timestamp()), v, v, v) for t in hours])
    t = S.scored(eng, c, pd.DataFrame({'total': 1.0, 'ok': True}, index=hours))
    assert len(t) == 24 and (t['map'] == 1.0).all()


def published(eng):
    return eng.ha.states['sensor.pv_forecast_tomorrow']


def test_publishes_only_when_allowed_and_better(cfg, monkeypatch):
    eng = make(cfg, monkeypatch)
    eng.learn()
    eng.run()
    normal = published(eng)
    assert normal[1]['shadow_map']['published'] is False
    c = sqlite3.connect(eng.db_path)
    n, same = c.execute('select count(*), sum(abs(t.normal - o.p50) < 1e-9) from trial t join out o using(issue, target)').fetchone()
    assert n > 48 and same == n                                                      # both are on record, normal = what was published
    s = json.load(open(eng.map_path))
    s['decision'] = {'use': True, 'days': 28}
    json.dump(s, open(eng.map_path, 'w'))
    eng.run()
    assert published(eng)[0] == normal[0]                                            # publish: false still rules
    cfg.shadow_map_publish = True
    eng.run()
    st, at = published(eng)
    assert at['shadow_map']['published'] is True and st != normal[0] and at['p10'] <= st <= at['p90']
    want = c.execute('select sum(abs(t.map - o.p50)) from trial t join out o using(issue, target)').fetchone()[0]
    assert want == pytest.approx(0, abs=1e-9)
    monkeypatch.setattr(S, 'member', lambda *a: 1 / 0)                               # any fault: back to normal
    assert eng.run() == 0 and published(eng)[0] == normal[0] and published(eng)[1]['shadow_map']['published'] is False


@pytest.mark.parametrize('text', ['', '{', '[]', '{"arrays": {}}', '{"arrays": {"south": {}}, "generated": "2026-10-24T01:00Z"}', 'null'])
def test_unreadable_map_is_ignored(cfg, monkeypatch, text):
    eng = make(cfg, monkeypatch)
    open(eng.map_path, 'w').write(text)
    assert S.load(eng.map_path, NOW) is None
    assert eng.run() == 0


def test_old_map_is_ignored(cfg, monkeypatch):
    eng = make(cfg, monkeypatch)
    eng.learn()
    assert S.load(eng.map_path, NOW) and S.load(eng.map_path, NOW + pd.Timedelta(days=4)) is None


def test_config():
    raw = {'location': {'latitude': 1, 'longitude': 1, 'timezone': 'UTC'}, 'inverter_ac_limit_kw': 5,
           'arrays': [{'name': 'a', 'azimuth': 1, 'tilt': 1, 'kwp': 1, 'actual_entity': 'sensor.a'}]}
    assert parse(raw).shadow_map is False and parse(raw).shadow_map_publish is False
    c = parse({**raw, 'shadow_map': {'enabled': True}})
    assert c.shadow_map and not c.shadow_map_publish
    for bad in (True, {'enabled': 'yes'}, {'publish': 1}):
        with pytest.raises(ConfigError, match='shadow_map'):
            parse({**raw, 'shadow_map': bad})
