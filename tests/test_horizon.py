import numpy as np
import pandas as pd

from roofcast.engine import Engine, hmask

from conftest import FakeHA, clear_sky_weather

FULL_CUT = {'step': 5, 'bins': {str(z): [90.0, 0.0] for z in range(0, 360, 5)}}


def test_hmask_bins():
    m = {'step': 5, 'bins': {'180': [20.0, 0.3]}}
    saz = pd.Series([181.0, 181.0, 90.0])
    el = pd.Series([10.0, 30.0, 10.0])
    assert list(hmask(m, saz, el)) == [0.3, 1.0, 1.0]       # below h in its bin / above h / bin without mask
    assert hmask(None, saz, el) == 1.0


def test_mask_cuts_direct_only(cfg):
    eng = Engine(cfg, ha=FakeHA())
    w = clear_sky_weather(cfg, '2026-06-21', 24)
    free = eng.pv(w, horizon={})
    cut = eng.pv(w, horizon={'south': FULL_CUT})
    assert cut.south.sum() < free.south.sum()
    assert np.allclose(cut.west, free.west)                 # other arrays untouched
    diffuse_only = w.assign(direct_normal_irradiance=0.0, shortwave_radiation=w.diffuse_radiation)
    assert np.allclose(eng.pv(diffuse_only, horizon={}).south, eng.pv(diffuse_only, horizon={'south': FULL_CUT}).south)
    assert cut.south.sum() > 0                              # diffuse still produces behind the obstacle


def test_mask_ignored_for_multi_face_arrays(cfg):
    from roofcast.config import Face
    cfg.arrays[1].faces.append(Face(90, 30, 2.0))
    eng = Engine(cfg, ha=FakeHA())
    w = clear_sky_weather(cfg, '2026-06-21', 24)
    assert np.allclose(eng.pv(w, horizon={}).west, eng.pv(w, horizon={'west': FULL_CUT}).west)


def test_horizon_learns_a_synthetic_obstacle(cfg, monkeypatch, capsys):
    """Clear-sky history where the west array loses 80 % of its beam below 20 deg, azimuth 250-290: a mask appears there."""
    import json

    from roofcast import horizon

    eng = Engine(cfg, ha=FakeHA())
    now = pd.Timestamp('2026-06-30T12:00Z')
    monkeypatch.setattr(pd.Timestamp, 'now', classmethod(lambda cls, tz=None: now.tz_convert(tz) if tz else now))
    w = clear_sky_weather(cfg, '2026-05-25', 40 * 24)
    parts = horizon.parts(eng, w)
    blocked = (parts.saz >= 250) & (parts.saz < 290) & (parts.el < 20)
    west = (parts.west_d + parts.west_b.where(~blocked, parts.west_b * 0.2)) * 0.95
    stats = {'sensor.inverter_pv1_power': (parts.south_b + parts.south_d) * 1000, 'sensor.inverter_pv2_power': west * 1000}
    eng._ha = FakeHA(stats)
    monkeypatch.setattr(eng, 'fetch_prev_runs', lambda m, lead, s, e: w)
    cfg.history_days = 30
    assert horizon.main(eng, write=True) == 0
    hz = json.load(open(eng.hz_path))
    assert hz['clear_days'] >= 15 and hz['reference'] == 'south'
    assert hz['south']['bins'] == {}
    bins = hz['west']['bins']
    assert bins and all(240 <= int(z) < 295 for z in bins)   # mask only where the obstacle is
    assert all(v[1] < 0.5 for v in bins.values())


def two_faces(cfg, shaded=True):
    """One measured input with an east and a south-west face; only the east face can be marked as shaded."""
    from roofcast.config import Array, Face
    cfg.arrays = [Array('roof', [Face(90, 35, 4.0, shaded=shaded), Face(225, 35, 4.0)], ['sensor.inverter_pv1_power'])]
    return cfg


def one_face(cfg, i):
    """The same roof with only face i, as a plain single-face array."""
    from dataclasses import replace
    return Engine(replace(cfg, arrays=[replace(cfg.arrays[0], faces=[cfg.arrays[0].faces[i]])]), ha=FakeHA())


def test_mask_applies_to_shaded_faces_only(cfg):
    eng = Engine(two_faces(cfg), ha=FakeHA())
    w = clear_sky_weather(cfg, '2026-06-21', 24)
    east, sw = one_face(cfg, 0), one_face(cfg, 1)
    hz = {'roof': FULL_CUT}
    assert east.pv(w, horizon=hz).roof.sum() < east.pv(w, horizon={}).roof.sum()
    assert np.allclose(eng.pv(w, horizon=hz).roof, east.pv(w, horizon=hz).roof + sw.pv(w, horizon={}).roof)


def test_horizon_learns_an_obstacle_on_one_face(cfg, monkeypatch):
    """One input, two faces: the east face loses 80 % of its beam below 20 deg, azimuth 60-100. The mask appears there."""
    import json

    from roofcast import horizon

    eng = Engine(two_faces(cfg), ha=FakeHA())
    now = pd.Timestamp('2026-06-30T12:00Z')
    monkeypatch.setattr(pd.Timestamp, 'now', classmethod(lambda cls, tz=None: now.tz_convert(tz) if tz else now))
    w = clear_sky_weather(cfg, '2026-05-25', 40 * 24)
    p = horizon.parts(eng, w)
    east, sw = horizon.parts(one_face(cfg, 0), w), one_face(cfg, 1).pv(w, horizon={})
    assert np.allclose(p.roof_b, east.roof_b)                       # only the shaded face's beam can be cut
    assert np.allclose(p.roof_d, east.roof_d + sw.roof)             # the rest includes the other face's beam
    blocked = (p.saz >= 60) & (p.saz < 100) & (p.el < 20)
    y = (p.roof_d + p.roof_b.where(~blocked, p.roof_b * 0.2)) * 0.95
    eng._ha = FakeHA({'sensor.inverter_pv1_power': y * 1000})
    monkeypatch.setattr(eng, 'fetch_prev_runs', lambda m, lead, s, e: w)
    cfg.history_days = 30
    assert horizon.main(eng, write=True) == 0
    hz = json.load(open(eng.hz_path))
    assert hz['clear_days'] >= 15 and hz['reference'] == 'roof'
    assert abs(hz['roof']['k'] - 0.95) < 0.01
    bins = hz['roof']['bins']
    assert bins and all(50 <= int(z) < 105 for z in bins)           # mask only where the obstacle is
    assert all(v[1] < 0.5 for v in bins.values())
    masked = eng.pv(w, horizon=hz).roof
    assert np.allclose(masked, one_face(cfg, 0).pv(w, horizon=hz).roof + sw.roof)
    assert abs(masked - y / 0.95).sum() < 0.25 * abs(eng.pv(w, horizon={}).roof - y / 0.95).sum()


def test_horizon_needs_a_face_to_learn_on(cfg):
    import pytest

    from roofcast import horizon

    eng = Engine(two_faces(cfg, shaded=False), ha=FakeHA())
    w = clear_sky_weather(cfg, '2026-06-01', 48)
    with pytest.raises(ValueError, match='shaded'):
        horizon.derive(eng, pd.DataFrame({'roof': 1.0, 'ok': True}, index=w.index), w)
