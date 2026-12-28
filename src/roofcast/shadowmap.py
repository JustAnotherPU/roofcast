"""Optional shadow map: what part of the direct sun reaches each array, for every sun position seen so far.

Per array: actual = kd * diffuse + T(azimuth, elevation) * beam, learned nightly on satellite weather (what the sky really
did), so forecast errors do not end up in the map. T is a local average around each sun position; where little was seen it
goes back to the array's mean. Each weather model then gets its own level, from its own past forecasts.
The normal forecast is always computed too. Both are archived before the fact, and `decide` compares them on those records.
"""
from __future__ import annotations

import json
import os

import numpy as np
import pandas as pd
from scipy.optimize import nnls

SATELLITE_URL = 'https://satellite-api.open-meteo.com/v1/archive'
SATELLITE_MODEL = 'satellite_radiation_seamless'
RAD = ['shortwave_radiation', 'direct_normal_irradiance', 'diffuse_radiation']
WIDTH_AZ, WIDTH_EL = 5.0, 3.0                # width of the local average, degrees
RIDGE = 0.02                                 # x kWp^2: weight of the array's mean against the local hours
T_MAX = 1.3
HALF_LIFE = 60.0                             # days: trees grow, leaves fall
MIN_HOURS = 150                              # fewer usable hours than this: the array keeps its normal forecast
DEAD = 0.1                                   # an hour below this share of what the map expects there is a fault or snow
LEVEL_RANGE = (0.3, 1.5)                     # level of a model outside this: the array keeps its normal forecast
MAX_AGE_DAYS = 3
SCORE_DAYS, RECENT_DAYS, MIN_SCORE_DAYS = 28, 7, 14
START_BELOW, STOP_RECENT = 0.97, 1.10        # map error / normal error: take over below, give back above


# ---------------------------------------------------------------- the map of one array
def transmission(e: dict, az, el) -> np.ndarray:
    """Share of the direct beam that reaches the array at each sun position."""
    az, el = np.asarray(az, float)[:, None], np.asarray(el, float)[:, None]
    # wrapped: south of the equator the midday sun crosses north, 359 -> 0
    da = (az - e['az'] + 180) % 360 - 180
    # high in the sky a degree of azimuth is a small move; below 40 deg of elevation nothing changes
    da = da * np.minimum(1, np.cos(np.radians(el)) / np.cos(np.radians(40)))
    w = np.exp(-.5 * (da / WIDTH_AZ) ** 2 - .5 * ((el - e['el']) / WIDTH_EL) ** 2) * e['w']
    ridge = e['ridge']
    return np.clip((w @ (e['b'] * e['r']) + ridge * e['t0']) / (w @ e['b'] ** 2 + ridge), 0, T_MAX)


def output(e: dict, az, el, b, d) -> np.ndarray:
    return transmission(e, az, el) * np.asarray(b, float) + e['kd'] * np.asarray(d, float)


def flat(y: np.ndarray) -> np.ndarray:
    """Hours in a run of 3 or more identical non-zero values: a stuck sensor, or output held at a limit."""
    run = pd.Series(y).groupby((pd.Series(y) != pd.Series(y).shift()).cumsum()).transform('size').values
    return (run >= 3) & (y > 0)


def fit(b, d, y, az, el, age, kwp: float, half: float = HALF_LIFE, ridge: float = RIDGE, robust: bool = True) -> dict | None:
    """b, d: modelled direct and diffuse kWh of consecutive hours; y: measured, NaN when unusable; age in days."""
    b, d, y, az, el, age = (np.asarray(v, float) for v in (b, d, y, az, el, age))
    ok = np.isfinite(b + d + y) & (el > 0) & (b + d > 0.003 * kwp)
    if robust:
        ok &= ~flat(y)
    for _ in range(10):                      # each pass can uncover faults the previous one hid; 2 or 3 are usual
        if ok.sum() < MIN_HOURS:
            return None
        w = 0.5 ** (age[ok] / half)
        (t0, kd), _ = nnls(np.c_[b[ok], d[ok]] * np.sqrt(w)[:, None], y[ok] * np.sqrt(w))
        e = {'t0': t0, 'kd': kd, 'ridge': ridge * kwp ** 2, 'az': az[ok], 'el': el[ok], 'b': b[ok], 'r': y[ok] - kd * d[ok], 'w': w, 'ok': ok}
        if robust:
            # Relative to the map itself: a position that is always dark has a low expectation and stays in.
            seen = np.isfinite(b + d + y)
            want = np.where(seen, output(e, az, el, np.where(seen, b, 0), np.where(seen, d, 0)), 0)
            dead = ok & (y < DEAD * want) & (want > 0.02 * kwp)
            ok = ok & ~dead
        if len(e['b']) == ok.sum():
            break
    return e


# ---------------------------------------------------------------- nightly learning
def parts(eng, df: pd.DataFrame) -> pd.DataFrame:
    """Direct (_b) and other (_d) kWh per array, with no mask: the map learns the shading itself."""
    full, rest = eng.pv(df, horizon={}), eng.pv(df, horizon={}, beam=0.0)
    out = {'el': full.el, 'saz': full.saz}
    for a in eng.cfg.arrays:
        out[a.name + '_b'], out[a.name + '_d'] = full[a.name] - rest[a.name], rest[a.name]
    return pd.DataFrame(out)


def satellite(eng, start: str, end: str) -> pd.DataFrame:
    from .engine import om_frame, om_get
    f = os.path.join(eng.cache, f'satellite_{start}_{end}.json')
    if not os.path.exists(f):
        r = om_get(SATELLITE_URL, dict(latitude=eng.cfg.latitude, longitude=eng.cfg.longitude, hourly=','.join(RAD),
                                       models=SATELLITE_MODEL, start_date=start, end_date=end, timezone='UTC'), timeout=180)
        with open(f, 'w') as fh:
            json.dump(r.json(), fh)
    with open(f) as fh:
        s = om_frame(json.load(fh)['hourly'], model='satellite')[RAD]
    if s.shortwave_radiation.notna().sum() == 0:
        raise ValueError('no satellite data at this location')
    return s


def learn(eng, a: pd.DataFrame, start: str, end: str) -> dict:
    """a: measured hours as Engine.learn() left them (ok / okb already exclude curtailment, outages and clipping)."""
    from .engine import quantiles_from_ratios
    sat = satellite(eng, start, end).reindex(a.index)
    past = {}
    for m in eng.cfg.models:
        for lead in (0, 1):
            try:
                past[f'{m}|{lead}'] = eng.fetch_prev_runs(m, lead, start, end).reindex(a.index).interpolate(limit=2)
            except Exception:
                pass                                     # already logged by Engine.learn()
    air = pd.concat(list(past.values())).groupby(level=0).mean()
    sky = parts(eng, air.assign(**{c: sat[c] for c in RAD}))
    age = ((a.index[-1] - a.index) / pd.Timedelta(days=1)).values
    maps = {}
    for x in eng.cfg.arrays:
        y = a[x.name].where(a.okb & eng.active(x, a.index)).values
        e = fit(sky[x.name + '_b'], sky[x.name + '_d'], y, sky.saz, sky.el, age, x.kwp)
        if e is not None:
            maps[x.name] = e
    if not maps:
        raise ValueError(f'no array has {MIN_HOURS} usable hours yet')
    level, day_ahead = {}, {}
    for key, w in past.items():
        p = parts(eng, w)
        level[key] = {}
        tot = pd.Series(0.0, index=a.index)
        for n, e in maps.items():
            k = e['ok']
            f = output(e, p.saz[k], p.el[k], p[n + '_b'][k], p[n + '_d'][k])
            g = np.isfinite(f)
            y = a[n].values[k]
            if (e['w'][g] * f[g]).sum() <= 0:
                continue
            v = float((e['w'][g] * y[g]).sum() / (e['w'][g] * f[g]).sum())
            if LEVEL_RANGE[0] < v < LEVEL_RANGE[1]:
                level[key][n] = v
                tot += v * output(e, p.saz, p.el, p[n + '_b'], p[n + '_d'])
        if key.endswith('|1') and len(level[key]) == len(eng.cfg.arrays):
            day_ahead[key] = tot
    q = pd.Series(dtype=float)
    if day_ahead:
        E = pd.DataFrame(day_ahead).mean(axis=1).clip(upper=eng.cfg.ac_limit_kw)
        ok = a.ok & E.notna()
        d = pd.DataFrame({'f': E[ok], 'y': a.total[ok]}).groupby(a.index[ok].tz_convert(eng.tz).date).sum()
        d = d[d.f > eng.min_day_kwh]
        q = d.y / d.f
    return {'generated': eng.now().isoformat(), 'level': level, 'quantiles': quantiles_from_ratios(q),
            'arrays': {n: {k: (np.round(v, 5).tolist() if isinstance(v, np.ndarray) else float(v)) for k, v in e.items() if k != 'ok'}
                       for n, e in maps.items()}}


# ---------------------------------------------------------------- the forecast of one weather model
def load(path: str, now: pd.Timestamp) -> dict | None:
    """The learned map, or None when there is none, it is too old or it can't be read."""
    try:
        with open(path) as fh:
            s = json.load(fh)
        if not s.get('arrays') or now - pd.Timestamp(s['generated']) > pd.Timedelta(days=MAX_AGE_DAYS):
            return None
        for e in s['arrays'].values():
            for k in ('az', 'el', 'b', 'r', 'w'):
                e[k] = np.asarray(e[k], float)
                if not np.isfinite(e[k]).all():
                    return None
        float(s['quantiles']['p50'])
        return s
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def member(eng, s: dict, model: str, df: pd.DataFrame, lead0, normal: dict) -> dict:
    """{array: kWh per hour}. `normal` is the normal forecast per array, kept wherever the map has nothing to say."""
    p = parts(eng, df)
    out = {}
    for x in eng.cfg.arrays:
        v = normal[x.name].copy()
        if x.name in s['arrays']:
            f = pd.Series(output(s['arrays'][x.name], p.saz, p.el, p[x.name + '_b'], p[x.name + '_d']), index=df.index)
            f = f.where(p.el > 0, 0.0) if f.notna().any() else f
            for lead, sel in ((0, lead0), (1, ~lead0)):
                g = (s['level'].get(f'{model}|{lead}') or s['level'].get(f'{model}|{1 - lead}') or {}).get(x.name)
                if g:
                    v[sel] = (f * g)[sel].fillna(v[sel])
        out[x.name] = v
    return out


# ---------------------------------------------------------------- normal or map: decided on what was archived beforehand
SCHEMA = '''create table if not exists trial(issue integer, target integer, raw real, map real, normal real,
                                           primary key(issue, target));'''


def scored(eng, c, a: pd.DataFrame, days: int = SCORE_DAYS) -> pd.DataFrame:
    """Hours of the last `days` days with their day-ahead forecasts (last issue before 21:00 the day before, at most 6 h
    older) and the measured value. Nothing is recomputed, so tonight's map cannot flatter itself."""
    iss = pd.read_sql('select distinct issue from trial', c).issue
    today = eng.now().tz_convert(eng.tz).normalize()
    ok = a[a.ok]
    rows = []
    for d, y in ok.total.groupby(ok.index.tz_convert(eng.tz).normalize()):
        cut = (d - pd.Timedelta(hours=3)).timestamp()
        before = iss[iss <= cut]
        if d >= today or d < today - pd.DateOffset(days=days) or before.empty or cut - before.max() > 6 * 3600:
            continue
        f = pd.read_sql('select target, raw, map, normal from trial where issue = ?', c, params=(int(before.max()),))
        f['y'] = f.target.map({int(t.timestamp()): v for t, v in y.items()})
        rows.append(f.dropna().assign(day=d.date(), age=(today.date() - d.date()).days))
    t = pd.concat(rows) if rows else pd.DataFrame(columns=['target', 'raw', 'map', 'normal', 'y', 'day', 'age'])
    return t[t.groupby('day').normal.transform('sum') > eng.min_day_kwh] if len(t) else t


def decide(t: pd.DataFrame, was_on: bool) -> dict:
    """Is the map the better forecast? It takes over after two weeks and a clear lead, and gives back faster than it takes."""
    n = int(t.day.nunique()) if len(t) else 0
    res = {'use': False, 'days': n}
    if not n:
        return res

    def err(x):
        return float((x['map'] - x.y).abs().sum()), float((x.normal - x.y).abs().sum())
    m, o = err(t)
    rm, ro = err(t[t.age <= RECENT_DAYS])
    if t.y.sum() > 0:
        res.update({'map_error_pct': round(m / t.y.sum() * 100, 1), 'normal_error_pct': round(o / t.y.sum() * 100, 1)})
    if n >= MIN_SCORE_DAYS:
        res['use'] = bool(m <= (1.0 if was_on else START_BELOW) * o and rm <= STOP_RECENT * ro)
    return res
