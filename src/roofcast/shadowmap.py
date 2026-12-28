"""Optional shadow map: what part of the direct sun reaches each array, for every sun position seen so far.

Per array: actual = kd * diffuse + T(azimuth, elevation) * beam, learned nightly on the mean of the day-ahead weather models.
T is a local average around each sun position. Each weather model then gets its own level, from its own past forecasts. At
sun positions hardly seen before (every spring, with 150 days of history) the result goes back to the normal forecast.
The normal forecast is always computed too. Both are archived before the fact, and `decide` compares them on those records.
"""
from __future__ import annotations

import json
import os

import numpy as np
import pandas as pd

WIDTH_AZ, WIDTH_EL = 5.0, 3.0                # width of the local average, degrees
RIDGE = 0.02                                 # x kWp^2: weight of the array's mean against the local hours
T_MAX = 1.3
HALF_LIFE = 60.0                             # days: trees grow, leaves fall
KEEP_HALF_LIVES = 5                          # older hours weigh under 3 %, and memory grows with the square of the hours
MIN_HOURS = 150                              # fewer usable hours than this: the array keeps its normal forecast
DEAD = 0.03                                  # an hour below this share of what the map expects there is a fault or snow
FLAT = 0.05                                  # x kWp: below it, equal hours are a coarse sensor, not a stuck one
LEVEL_RANGE = (0.3, 1.5)                     # level of a model outside this: the array keeps its normal forecast
MAX_AGE_DAYS = 3
SCORE_DAYS, RECENT_DAYS, MIN_SCORE_DAYS = 28, 7, 14
START_BELOW, STOP_RECENT = 0.97, 1.10        # map error / normal error: take over below, give back above


# ---------------------------------------------------------------- the map of one array
def transmission(e: dict, az, el) -> tuple[np.ndarray, np.ndarray]:
    """(share of the direct beam that reaches the array, how well that is known from 0 to 1) at each sun position."""
    az, el = np.asarray(az, float)[:, None], np.asarray(el, float)[:, None]
    # wrapped: south of the equator the midday sun crosses north, 359 -> 0
    da = (az - e['az'] + 180) % 360 - 180
    # high in the sky a degree of azimuth is a small move; below 40 deg of elevation nothing changes
    da = da * np.minimum(1, np.cos(np.radians(el)) / np.cos(np.radians(40)))
    w = np.exp(-.5 * (da / WIDTH_AZ) ** 2 - .5 * ((el - e['el']) / WIDTH_EL) ** 2) * e['w']
    ridge, seen = e['ridge'], w @ e['b'] ** 2
    return np.clip((w @ (e['b'] * e['r']) + ridge * e['t0']) / (seen + ridge), 0, T_MAX), seen / (seen + ridge)


def output(e: dict, az, el, b, d) -> np.ndarray:
    return transmission(e, az, el)[0] * np.asarray(b, float) + e['kd'] * np.asarray(d, float)


def flat(y: np.ndarray, above: float) -> np.ndarray:
    """Hours in a run of 3 or more identical values: a stuck sensor, or output held at a limit."""
    run = pd.Series(y).groupby((pd.Series(y) != pd.Series(y).shift()).cumsum()).transform('size').values
    return (run >= 3) & (y > above)


def fit(b, d, y, az, el, age, kwp: float, half: float = HALF_LIFE, ridge: float = RIDGE, robust: bool = True) -> dict | None:
    """b, d: modelled direct and diffuse kWh of consecutive hours; y: measured, NaN when unusable; age in days."""
    from scipy.optimize import nnls              # comes with pvlib; only loaded when the map is used
    b, d, y, az, el, age = (np.asarray(v, float) for v in (b, d, y, az, el, age))
    ok = np.isfinite(b + d + y) & (el > 0) & (b + d > 0.003 * kwp)
    if robust:
        ok &= ~flat(y, FLAT * kwp)
    for _ in range(10):                      # each pass can uncover faults the previous one hid; 2 or 3 are usual
        if ok.sum() < MIN_HOURS:
            return None
        w = 0.5 ** (age[ok] / half)
        (t0, kd), _ = nnls(np.c_[b[ok], d[ok]] * np.sqrt(w)[:, None], y[ok] * np.sqrt(w))
        e = {'t0': t0, 'kd': kd, 'ridge': ridge * kwp ** 2, 'az': az[ok], 'el': el[ok], 'b': b[ok], 'r': y[ok] - kd * d[ok], 'w': w, 'ok': ok}
        if robust:
            # Relative to the map itself: a position that is always dark has a low expectation and stays in.
            want = output(e, az[ok], el[ok], b[ok], d[ok])
            keep = ok.copy()
            keep[ok] = ~((y[ok] < DEAD * want) & (want > 0.02 * kwp))
            ok = keep
        if len(e['b']) == ok.sum():
            break
    return e


# ---------------------------------------------------------------- nightly learning
def parts(eng, df: pd.DataFrame) -> pd.DataFrame:
    """Direct (_b) and other (_d) kWh per array, with no mask: the map learns the shading itself."""
    full, rest = eng.pv(df, horizon={}), eng.pv(df, horizon={}, beam=0.0)
    out = {'el': full.el, 'saz': full.saz}
    for a in eng.cfg.arrays:
        # pv() gives 0 where the weather is missing: that is unknown, not dark
        out[a.name + '_b'] = (full[a.name] - rest[a.name]).where(full.has_nwp)
        out[a.name + '_d'] = rest[a.name].where(full.has_nwp)
    return pd.DataFrame(out)


def learn(eng, a: pd.DataFrame, start: str, end: str) -> dict:
    """a: measured hours as Engine.learn() left them (ok / okb already exclude curtailment, outages and clipping)."""
    a = a[a.index >= a.index[-1] - pd.Timedelta(days=KEEP_HALF_LIVES * HALF_LIFE)]
    past = {}
    for m in eng.cfg.models:
        for lead in (0, 1):
            try:
                past[f'{m}|{lead}'] = parts(eng, eng.fetch_prev_runs(m, lead, start, end).reindex(a.index).interpolate(limit=2))
            except Exception:
                pass                                     # already logged by Engine.learn()
    # Learned on the mean of the day-ahead models. Satellite weather was tried on one roof: the same over 114 days
    # (better with the sun low, worse in September), and it is not available everywhere.
    sky = pd.concat([p for key, p in past.items() if key.endswith('|1')]).groupby(level=0).mean()
    age = ((a.index[-1] - a.index) / pd.Timedelta(days=1)).values
    maps = {}
    for x in eng.cfg.arrays:
        y = a[x.name].where(a.okb & eng.active(x, a.index)).values
        e = fit(sky[x.name + '_b'], sky[x.name + '_d'], y, sky.saz, sky.el, age, x.kwp)
        if e is not None:
            maps[x.name] = e
    if not maps:
        raise ValueError(f'no array has {MIN_HOURS} usable hours yet')
    level = {}
    for key, p in past.items():
        level[key] = {}
        for n, e in maps.items():
            k = e['ok']
            f = output(e, p.saz[k], p.el[k], p[n + '_b'][k], p[n + '_d'][k])
            g = np.isfinite(f)
            if (e['w'][g] * f[g]).sum() <= 0:
                continue
            v = float((e['w'][g] * a[n].values[k][g]).sum() / (e['w'][g] * f[g]).sum())
            if LEVEL_RANGE[0] < v < LEVEL_RANGE[1]:
                level[key][n] = v
    return {'generated': eng.now().isoformat(), 'level': level,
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
        float(s['k'])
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
            e = s['arrays'][x.name]
            f = pd.Series(output(e, p.saz, p.el, p[x.name + '_b'], p[x.name + '_d']), index=df.index)
            known = transmission(e, p.saz, p.el)[1]
            for lead, sel in ((0, lead0), (1, ~lead0)):
                g = (s['level'].get(f'{model}|{lead}') or s['level'].get(f'{model}|{1 - lead}') or {}).get(x.name)
                if g:
                    v[sel] = (known * f * g + (1 - known) * v)[sel].fillna(v[sel])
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
