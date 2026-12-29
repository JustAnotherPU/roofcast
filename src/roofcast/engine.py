"""Multi-model PV forecast, calibrated on the system's own production.

Pipeline:
  NWP models (Open-Meteo)  ->  pvlib per array (Perez transposition, IAM, Faiman cell temperature, horizon mask)
  ->  per-array calibration learned every night (level + azimuth x elevation shape, per model and per lead day)
  ->  ensemble mean  ->  rolling level factor k  ->  P10/P25/P50/P90  ->  Home Assistant sensors (Solcast format).
Every forecast that is produced is archived in SQLite, so accuracy can be measured later on what was really published.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import time

import numpy as np
import pandas as pd
import pvlib
import requests

from . import shadowmap
from .config import Array, Config

VARS = ['shortwave_radiation', 'direct_normal_irradiance', 'diffuse_radiation', 'temperature_2m', 'cloud_cover', 'wind_speed_10m']
FORECAST_URL = 'https://api.open-meteo.com/v1/forecast'
PREVIOUS_RUNS_URL = 'https://previous-runs-api.open-meteo.com/v1/forecast'
AZ_BIN, EL_BIN = 15, 6                       # shape bins: 15 deg of solar azimuth x 6 deg of elevation
# Rolling level factor: k = weighted median of the daily actual / day-ahead ensemble, last 28 days, half-life 14 days, bounded.
LEVEL_DAYS, LEVEL_HALF, LEVEL_MIN, LEVEL_BOUNDS = 28, 14.0, 10, (0.85, 1.10)
# Used until enough clear days exist to learn the spread (cold start). P50 stays the ensemble mean.
DEFAULT_QUANTILES = {'p10': 0.55, 'p25': 0.8, 'p50': 1.0, 'p90': 1.25}
MIN_QUANTILE_DAYS = 5
COVERAGE_DAYS, MIN_COVERAGE_DAYS = 60, 7     # band coverage: window, and fewer scored days than this = no percentages
BAND_EPS_KWH = 0.01                          # a band narrower than this (clipped at the AC limit) is not scored
NEW_ARRAY_BOUNDS = (0.1, 1.5)
NWP_KEEP_DAYS = 35                           # > LEVEL_DAYS + 3 days of margin used by level_day_ahead
CLIP_SHARE = 0.7                             # forecast hour >= this share of curtailment.clip_limit_kw may clip


def log(*a):
    print(dt.datetime.now().strftime('%F %T'), *a, flush=True)


# ---------------------------------------------------------------- date helpers (DST safe)
def local_days(now: pd.Timestamp, tz: str, n: int = 4) -> list[pd.Timestamp]:
    """Local midnights of today, tomorrow, ... as tz-aware timestamps.
    DateOffset(days=1) moves the calendar day; Timedelta(days=1) would add 24 h and land at 23:00 or 01:00 on DST days."""
    today = now.tz_convert(tz).normalize()
    return [today + pd.DateOffset(days=i) for i in range(n)]


def level_factor(y, f, age, bounds=LEVEL_BOUNDS, half=LEVEL_HALF, mn=LEVEL_MIN):
    """(bounded k, raw k); 1.0 below `mn` days. k is the median of the daily actual / forecast ratios, weighted by
    forecast * 0.5 ** (age / half-life): the k that minimises the weighted absolute error. One badly missed day therefore
    does not drag the level of the next two weeks, as it did with sum(w * actual) / sum(w * forecast).
    `f` MUST be the raw forecast (before k). Measured on the published forecast, k only sees its own residual and drifts
    back to 1 (see tests/test_level.py)."""
    y, f, age = np.asarray(y, float), np.asarray(f, float), np.asarray(age, float)
    y, f, age = y[f > 0], f[f > 0], age[f > 0]
    if len(y) < mn:
        return 1.0, 1.0
    ratio, w = y / f, f * 0.5 ** (age / half)
    o = np.argsort(ratio, kind='stable')
    cum = np.cumsum(w[o])
    raw = float(ratio[o][np.searchsorted(cum, cum[-1] / 2)])
    return min(max(raw, bounds[0]), bounds[1]), raw


def quantiles_from_ratios(r: pd.Series) -> dict:
    """Daily actual / forecast ratios -> fixed multipliers. The empirical levels (5/17/50/95 %) differ from the labels;
    they are kept from the original tuning, the reason was not recorded. Re-check band coverage before changing them."""
    r = r.replace([np.inf, -np.inf], np.nan).dropna()
    if len(r) < MIN_QUANTILE_DAYS:
        return {**DEFAULT_QUANTILES, 'n_days': int(len(r)), 'fallback': True}
    return {'p10': float(r.quantile(0.05)), 'p25': float(r.quantile(0.17)), 'p50': float(r.quantile(0.5)),
            'p90': float(r.quantile(0.95)), 'n_days': int(len(r)), 'fallback': False}


def detailed_forecast(Q: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp, tz: str) -> list[dict]:
    """Hourly kW quantiles -> Solcast-style 30-min list (keys kept as Solcast names so EMHASS and cards read it unchanged)."""
    rows = []
    sel = Q[(Q.index >= start.tz_convert('UTC')) & (Q.index < end.tz_convert('UTC'))]
    for t, r in sel.iterrows():
        for half in (0, 30):
            rows.append({'period_start': (t + pd.Timedelta(minutes=half)).tz_convert(tz).isoformat(),
                         'pv_estimate': round(float(r.p50), 4), 'pv_estimate10': round(float(r.p10), 4),
                         'pv_estimate25': round(float(r.p25), 4), 'pv_estimate90': round(float(r.p90), 4)})
    return rows


def om_frame(hourly: dict, suffix: str = '', model: str = '') -> pd.DataFrame:
    t = pd.to_datetime(hourly['time'], utc=True)
    df = pd.DataFrame({v: hourly.get(v + suffix) if hourly.get(v + suffix) is not None else hourly.get(v) for v in VARS}, index=t).astype(float)
    # Open-Meteo radiation is the mean of the PRECEDING hour: re-index it by the start of that hour.
    df.index = df.index - pd.Timedelta(hours=1)
    # Nothing at the ground can exceed the irradiance at the top of the atmosphere (about 1320-1410 W/m2), yet Open-Meteo
    # has served far more (5419 W/m2 in one previous-runs hour). An hour more than 10 % above it is treated as missing.
    rad = ['shortwave_radiation', 'direct_normal_irradiance', 'diffuse_radiation']
    bad = df[rad].gt(1.1 * pvlib.irradiance.get_extra_radiation(df.index), axis=0).any(axis=1)
    if bad.any():
        log(f'{model or "Open-Meteo"}{suffix}:', int(bad.sum()), 'hour(s) with irradiance above the top of the atmosphere left out,',
            'first at', df.index[bad][0].isoformat())
        df.loc[bad, rad] = np.nan
    return df


def om_get(url: str, params: dict, tries: int = 3, timeout: int = 60):
    """Open-Meteo sometimes answers 429/5xx in bursts: those, 408, timeouts and connection errors are retried after 20 s,
    then 40 s. Any other 4xx (a 400 for a model with no data here) fails at once, since a retry gets the same answer.
    Errors carry Open-Meteo's reason, not the request URL, which holds the site's coordinates."""
    for i in range(tries):
        last = i == tries - 1
        try:
            r = requests.get(url, params=params, timeout=timeout)
        except (requests.ConnectionError, requests.Timeout) as e:
            if last:
                raise type(e)(re.sub(r'\?[^\s)\'"]*', '', str(e))) from None
            time.sleep(20 * (i + 1))
            continue
        if r.ok:
            return r
        if (r.status_code in (408, 425, 429) or r.status_code >= 500) and not last:
            time.sleep(20 * (i + 1))
            continue
        try:
            reason = r.json().get('reason')
        except (ValueError, AttributeError):
            reason = None
        raise requests.HTTPError(f'HTTP {r.status_code}: {reason or r.reason or "no reason given"}', response=r)


def binkey(o: pd.DataFrame) -> pd.Series:
    return ((o.saz // AZ_BIN) * AZ_BIN).astype(int).astype(str) + '_' + ((o.el.clip(lower=0) // EL_BIN) * EL_BIN).astype(int).astype(str)


def hmask(mask: dict | None, saz: pd.Series, el: pd.Series):
    """Share of the direct beam kept (0-1) when the sun is below the learned horizon of its azimuth bin; 1 elsewhere."""
    if not mask or not mask.get('bins'):
        return 1.0
    key = ((saz // mask['step']) * mask['step']).astype(int).astype(str)
    h = key.map({k: v[0] for k, v in mask['bins'].items()}).astype(float).fillna(-90)
    f = key.map({k: v[1] for k, v in mask['bins'].items()}).astype(float).fillna(1.0)
    return f.where(el < h, 1.0)


def load_horizon(path: str) -> dict:
    try:
        hz = json.load(open(path)) if os.path.exists(path) else {}
    except Exception as e:  # never block run/learn on a bad mask file
        log('horizon.json unreadable, no mask:', e)
        hz = {}
    return {k: v for k, v in (hz if isinstance(hz, dict) else {}).items()
            if isinstance(v, dict) and isinstance(v.get('bins'), dict) and v.get('step')}


def write_json(path: str, data: dict) -> None:
    """Written next to it, then renamed over it: a run reading it meanwhile, or a crash halfway, never sees half a file."""
    tmp = f'{path}.{os.getpid()}.tmp'
    try:
        with open(tmp, 'w') as fh:
            json.dump(data, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


class Engine:
    def __init__(self, cfg: Config, ha=None):
        self.cfg = cfg
        self.tz = cfg.timezone
        self.loc = pvlib.location.Location(cfg.latitude, cfg.longitude, 'UTC', cfg.altitude)
        self.db_path = cfg.path('roofcast.db')
        self.cal_path = cfg.path('calibration.json')
        self.hz_path = cfg.path('horizon.json')
        self.map_path = cfg.path('shadowmap.json')
        self.cache = cfg.path('cache')
        os.makedirs(self.cache, exist_ok=True)
        self.horizon = load_horizon(self.hz_path) if cfg.horizon_mask else {}
        self._ha = ha
        k = cfg.total_kwp
        # Absolute kWh thresholds of the original code, scaled to the system size.
        self.min_day_kwh = 0.2 * k           # days with a smaller forecast say nothing about the level
        self.dead_hour_kwh = 0.03 * k        # forecast above this while the inverter reports ~0 = outage, not weather

    @property
    def ha(self):
        if self._ha is None:
            if self.cfg.ha_mode == 'poll':
                from .poll import PollStore
                self._ha = PollStore(self.cfg)
            else:
                from .ha import HomeAssistant
                self._ha = HomeAssistant(self.cfg.ha_url, self.cfg.ha_token())
        return self._ha

    def now(self) -> pd.Timestamp:
        return pd.Timestamp.now(tz='UTC')

    # ------------------------------------------------------------ storage
    def db(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.db_path, timeout=60)
        c.execute('pragma journal_mode=wal')      # reads no longer wait for a writer; two writers still take turns
        c.executescript('''
        create table if not exists nwp(issue integer, provider text, target integer, lead_h real, ghi real, dni real, dhi real,
                                       t2m real, cc real, wind real, pv real, primary key(issue, provider, target));
        create table if not exists out(issue integer, target integer, p10 real, p25 real, p50 real, p90 real, members integer,
                                       primary key(issue, target));
        create table if not exists ext(issue integer, provider text, target integer, kw real, kw10 real, kw90 real,
                                       primary key(issue, provider, target));
        create table if not exists actual(hour integer primary key, total real, soc real, grid real);
        create table if not exists quality(day text, provider text, lead text, fc_kwh real, real_kwh real,
                                           primary key(day, provider, lead));''' + shadowmap.SCHEMA)
        return c

    # ------------------------------------------------------------ PV physics
    def pv(self, df: pd.DataFrame, horizon: dict | None = None, beam: float = 1.0) -> pd.DataFrame:
        """kWh per hour for each array, before calibration. Hours before an array's `since` are 0 (array not installed).
        `beam` scales the direct part: beam=0 leaves the diffuse and reflected light, on every face."""
        horizon = self.horizon if horizon is None else horizon
        idx = df.index
        mid = idx + pd.Timedelta(minutes=30)
        sp = self.loc.get_solarposition(mid)
        sp.index = idx
        ext = pvlib.irradiance.get_extra_radiation(mid)
        ext.index = idx
        am = pvlib.atmosphere.get_relative_airmass(sp.apparent_zenith)
        out = {}
        for a in self.cfg.arrays:
            # a mask learned on a multi-face array cannot be split per face: only single-face arrays get one
            mask = horizon.get(a.name) if len(a.faces) == 1 else None
            tot = pd.Series(0.0, index=idx)
            for f in a.faces:
                poa = pvlib.irradiance.get_total_irradiance(
                    f.tilt, f.azimuth, sp.apparent_zenith, sp.azimuth,
                    df.direct_normal_irradiance.clip(lower=0), df.shortwave_radiation.clip(lower=0), df.diffuse_radiation.clip(lower=0),
                    dni_extra=ext, model='perez', airmass=am)
                iam = pvlib.iam.physical(pvlib.irradiance.aoi(f.tilt, f.azimuth, sp.apparent_zenith, sp.azimuth)).fillna(0)
                # The horizon mask only cuts the DIRECT beam; diffuse light still reaches a shaded panel.
                eff = beam * poa.poa_direct * iam * hmask(mask, sp.azimuth, 90 - sp.apparent_zenith) + poa.poa_diffuse
                tc = pvlib.temperature.faiman(poa.poa_global, df.temperature_2m, df.wind_speed_10m.fillna(7) / 3.6)
                tot = tot + (f.kwp * eff / 1000 * (1 - 0.0029 * (tc - 25))).clip(lower=0).fillna(0)
            out[a.name] = tot.where(self.active(a, idx), 0.0)
        o = pd.DataFrame(out)
        o['el'] = 90 - sp.apparent_zenith
        o['saz'] = sp.azimuth
        o['has_nwp'] = df.shortwave_radiation.notna()
        return o

    @staticmethod
    def active(a: Array, idx) -> pd.Series:
        return pd.Series(True if a.since is None else idx >= a.since, index=idx)

    def apply_cal(self, F: pd.DataFrame, kb: pd.Series, ent: dict | None, a: Array) -> pd.Series:
        e = (ent or {}).get(a.name)
        if not e:  # no calibration yet (cold start): plain pvlib times the starting efficiency
            return F[a.name] * self.cfg.start_efficiency
        return F[a.name] * kb.map(e['shape']).fillna(1.0) * e['g']

    # ------------------------------------------------------------ measured production
    def actuals(self) -> pd.DataFrame:
        cfg = self.cfg
        start = (self.now() - pd.Timedelta(days=cfg.history_days)).isoformat()
        cols = sorted({e for a in cfg.arrays for e in a.entities})
        extra = [x for x in (cfg.soc_entity, cfg.grid_entity) if x]
        s = self.ha.statistics(cols + extra, start)
        if not any(x in s for x in cols):
            raise ValueError('no long-term statistics for any actual_entity (state_class: measurement missing?)')
        for x in extra:
            if x not in s:
                log('no statistics for', x, '(curtailment filter), every hour is treated as not curtailed')
        a = pd.DataFrame({x: s[x] * cfg.power_factor for x in cols if x in s})
        for x in cols:
            if x not in a:
                log('no statistics for', x, '(state_class: measurement missing?), its hours are excluded')
                a[x] = np.nan
        for arr in cfg.arrays:
            v = sum(a[x] for x in arr.entities)
            a[arr.name] = v.where(self.active(arr, a.index), 0.0)   # 0 before `since`, not NaN: older hours stay usable
        a['soc'] = s.get(cfg.soc_entity) if cfg.soc_entity else np.nan
        a['grid'] = s.get(cfg.grid_entity) if cfg.grid_entity else np.nan
        a = a[[x.name for x in cfg.arrays] + ['soc', 'grid']].copy()
        a['total'] = sum(a[x.name] for x in cfg.arrays)
        ok = pd.Series(True, index=a.index)
        if cfg.soc_entity and cfg.grid_entity:
            # battery full and nothing exported: the inverter may be throttling PV, so these hours do not show the potential
            ok &= ~((a.soc >= cfg.soc_full_pct) & (a.grid > cfg.export_threshold_w))
        loc_day = a.index.tz_convert(self.tz).date
        for arr in cfg.arrays:
            if arr.since is not None:   # the day of commissioning is half old wiring, half new: drop it entirely
                ok &= loc_day != arr.since.tz_convert(self.tz).date()
        a['okb'] = ok                     # per-array base: only that array needs to be measured
        a['ok'] = ok & a.total.notna()    # ok = every array measured
        try:
            c = self.db()
            inv = self.invalid_hours(c, {int(t.timestamp()): v for t, v in a.total.items()})
            c.close()
            if inv:
                m = np.array([int(t.timestamp()) in inv for t in a.index])
                a.loc[m, ['ok', 'okb']] = False
        except Exception as e:
            log('invalid-hours filter failed:', e)
        return a

    def invalid_hours(self, c, total: dict) -> set:
        """Hours with no usable measurement: inverter at ~0 while the ensemble expected real production, or an impossible value.
        `total` maps hour start (unix, UTC) to kWh. Forecast = mean of the models, last issue before the hour.
        Known limit: a snow day (production ~0) is also classed invalid, so it is left out of the quality stats."""
        e = dict(c.execute('''select n.target, avg(n.pv) from nwp n join
            (select target, max(issue) i from nwp where issue <= target group by target) m on m.target = n.target and m.i = n.issue
            group by n.target''').fetchall())
        return {h for h, v in total.items() if v is not None and v == v
                and ((v < 0.02 and (e.get(h) or 0) > self.dead_hour_kwh) or v > self.cfg.pv_cap_kw)}

    # ------------------------------------------------------------ nightly learning
    def fetch_prev_runs(self, model: str, lead: int, start: str, end: str) -> pd.DataFrame:
        f = os.path.join(self.cache, f'{model}_d{lead}_{start}_{end}.json')
        if not os.path.exists(f):
            r = om_get(PREVIOUS_RUNS_URL, dict(latitude=self.cfg.latitude, longitude=self.cfg.longitude,
                                               hourly=','.join(f'{v}_previous_day{lead}' for v in VARS), models=model,
                                               start_date=start, end_date=end, timezone='UTC'), timeout=180)
            with open(f, 'w') as fh:
                json.dump(r.json(), fh)
        with open(f) as fh:
            return om_frame(json.load(fh)['hourly'], f'_previous_day{lead}', model)

    def fit_model(self, F: pd.DataFrame, a: pd.DataFrame) -> dict:
        """Calibration of one model x lead: {array: {'g': level, 'shape': {bin: factor}}}."""
        cfg = self.cfg
        ok = a.ok & (F.el > 0) & F.has_nwp      # hours with no forecast would add y > 0 with x = 0 and inflate the level
        kb = binkey(F)
        ent = {}
        after = {x.name: self.active(x, a.index) for x in cfg.arrays}
        usable = {x.name: a.okb & a[x.name].notna() & after[x.name] & (F.el > 0) & F.has_nwp & (F[x.name] > 0) for x in cfg.arrays}
        new = {x.name for x in cfg.arrays if x.since is not None and usable[x.name].sum() < cfg.new_array_level_only_hours}
        for x in [x for x in cfg.arrays if x.name not in new]:
            okk = ok & after[x.name]
            y, xs = a[x.name][okk], F[x.name][okk]
            if xs.sum() < 5 * x.kwp:
                raise ValueError(f'empty forecast for {x.name}')        # guard: no calibration from too little data
            g = float(y.sum() / xs.sum())
            if not 0.3 < g < 1.5:
                raise ValueError(f'level {g:.2f} out of bounds for {x.name} (wrong power_unit or entity?)')
            d = pd.DataFrame({'b': kb[okk], 'y': y, 'x': xs}).groupby('b').sum()
            shrink = 0.8 * x.kwp                                         # pseudo-kWh pulling sparse bins back to the level
            shape = ((d.y + shrink * g) / (d.x + shrink)).clip(0, 1.5) / g
            ent[x.name] = {'g': g, 'shape': {k: round(float(v), 4) for k, v in shape.items()}}
        # A freshly added array: level only (no shape) until it has enough hours, starting efficiency before that.
        # Capped at the largest established array's level (kept from the original after an audit of this case).
        main = max((x for x in cfg.arrays if x.name in ent), key=lambda x: x.kwp, default=None)
        hi = min(ent[main.name]['g'], NEW_ARRAY_BOUNDS[1]) if main else NEW_ARRAY_BOUNDS[1]
        for x in [x for x in cfg.arrays if x.name in new]:
            m = usable[x.name]
            n = int(m.sum())
            xs = F[x.name][m].sum()
            if n < cfg.new_array_min_hours or xs <= 0:
                g = cfg.start_efficiency
            else:
                g = float(a[x.name][m].sum() / xs)
                if not NEW_ARRAY_BOUNDS[0] <= g <= hi:   # clamp, never reset: a dead new inverter must show up as low
                    log('learn', x.name, f'level {g:.2f} clamped')
                    g = min(max(g, NEW_ARRAY_BOUNDS[0]), hi)
            ent[x.name] = {'g': g, 'shape': {}, 'hours': n}
        return ent

    def learn(self) -> int:
        cfg = self.cfg
        raw = self.actuals()
        today = self.now().tz_convert(self.tz).normalize()
        end = (today - pd.DateOffset(days=1)).date().isoformat()
        start = (today - pd.DateOffset(days=cfg.history_days)).date().isoformat()
        # only hours that have an archived forecast: learning in the daytime would otherwise add y > 0 with x = 0
        stop = min(today.tz_convert('UTC'), pd.Timestamp(end, tz='UTC') + pd.Timedelta(days=1))
        a = raw[(raw.index < stop) & (raw.index >= pd.Timestamp(start, tz='UTC'))].copy()
        for f in os.listdir(self.cache):     # yesterday's cache is replaced
            if end not in f:
                os.remove(os.path.join(self.cache, f))
        prev = self.load_cal() or {}
        cal = {'generated': self.now().isoformat(), 'models': {}}
        days = np.array(a.index.tz_convert(self.tz).date)
        # The outage filter in actuals() reads the live archive, which a fresh install does not have yet. Apply the same
        # rule with the day-ahead previous runs, or hours at ~0 before the panels were installed (or with the inverter
        # down) enter learning and pull P10/P25 to zero.
        ref = []
        for m in cfg.models:
            try:
                F = self.pv(self.fetch_prev_runs(m, 1, start, end).reindex(a.index).interpolate(limit=2))
                ref.append(sum(F[x.name] for x in cfg.arrays).where(F.has_nwp))   # a model with no data is not a 0 forecast
            except Exception:
                pass                                                     # the model loop below logs the failure
        ref = [r for r in ref if r.notna().any()]                        # empty frames count as no forecast
        if ref:
            dead = (a.total < 0.02) & (pd.concat(ref, axis=1).mean(axis=1) > self.dead_hour_kwh)
            a.loc[dead, ['ok', 'okb']] = False
            if dead.any():
                log('learn:', int(dead.sum()), 'hours at ~0 while the forecast expected production, left out')
        if ref and cfg.clip_limit_kw:
            # Hours that may clip do not show what the roof could do. Chosen on the forecast (raw pvlib x start_efficiency):
            # g is fitted as actual given forecast, so selecting on the forecast leaves it unbiased as long as the forecast
            # is roughly calibrated, while selecting on the measured value pulls it low (on a roof that never clips:
            # 0.89 vs 0.90 dropping the top 20 % on the forecast, 0.79 dropping them on the measured value).
            # Opt-in: on a hybrid that charges the battery above the AC rating, hours at the AC limit are real production.
            near = pd.concat(ref, axis=1).mean(axis=1) * cfg.start_efficiency >= CLIP_SHARE * cfg.clip_limit_kw
            a.loc[near, ['ok', 'okb']] = False
            if near.any():
                log('learn:', int(near.sum()), 'hours forecast near the clipping limit, left out')
        elif cfg.clip_limit_kw:
            log('learn: no day-ahead forecast for the clipping filter, clipped hours stay in learning tonight')
        cal['n_hours'] = int(a.ok.sum())
        ens = {}
        for m in cfg.models:
            for lead in (0, 1):
                try:
                    F = self.pv(self.fetch_prev_runs(m, lead, start, end).reindex(a.index).interpolate(limit=2))
                    ent = self.fit_model(F, a)
                except Exception as e:
                    log('learn', m, lead, 'failed:', e)
                    if f'{m}|{lead}' in (prev.get('models') or {}):     # keep last night's entry rather than none
                        cal['models'][f'{m}|{lead}'] = prev['models'][f'{m}|{lead}']
                    continue
                cal['models'][f'{m}|{lead}'] = ent
                if lead == 1:
                    kb = binkey(F)
                    ens[m] = sum(self.apply_cal(F, kb, ent, x) for x in cfg.arrays)
        if not ens:
            # nothing fitted tonight (API down, wrong unit, no history): never write an empty or stale-only
            # calibration, and fail so systemd retries
            log('learn: no model could be fitted, calibration.json not written')
            return 1
        # quantiles: daily actual / day-ahead ensemble ratio
        if ens:
            E = pd.DataFrame(ens).mean(axis=1).clip(upper=cfg.ac_limit_kw)     # clipped after the mean, like run()'s P50
            ok = a.ok.reindex(E.index).fillna(False).astype(bool)
            dd = pd.DataFrame({'f': E[ok].groupby(days[ok.values]).sum(), 'y': a.total[ok].groupby(days[ok.values]).sum()})
            dd = dd[dd.f > self.min_day_kwh]
            r = dd.y / dd.f
        else:
            r = pd.Series(dtype=float)
        cal['quantiles'] = quantiles_from_ratios(r)
        c = self.db()
        # Level k is measured OUT OF SAMPLE on the archived raw day-ahead members (table nwp), not on the ensemble
        # recomputed with tonight's calibration: that one fits the past by construction and saw ~0.97 while the
        # published day-ahead was still biased by +8 to +17 % during an autumn drift.
        try:
            t = self.level_day_ahead(c, a)
        except Exception as e:
            log('level factor failed, k = 1:', e)
            t = pd.DataFrame(columns=['y', 'f'])
        k, raw_k = level_factor(t.y, t.f, [(today.date() - d).days for d in t.index])
        cal['level'] = {'k': round(k, 4), 'raw': round(raw_k, 4), 'days': int(len(t)), 'half_life_days': LEVEL_HALF,
                        'source': 'archived day-ahead members (out of sample)'}
        try:
            cal['coverage'] = self.band_coverage(c, a)
        except Exception as e:      # a diagnostic: never block the calibration
            log('band coverage failed:', e)
        write_json(self.cal_path, cal)
        log('calibration:', len(cal['models']), 'model x lead,', cal['quantiles'], 'k =', cal['level']['k'])
        c.executemany('insert or replace into actual(hour, total, soc, grid) values(?,?,?,?)',
                      [(int(t.timestamp()), _f(r.total), _f(r.soc), _f(r.grid)) for t, r in raw.iterrows()])
        # Keep the archive bounded. k reads issues from the last LEVEL_DAYS + 3 days; invalid_hours only needs the
        # short-lead rows (last issue before each target); quality reads table out, not nwp.
        cut = int((self.now() - pd.Timedelta(days=NWP_KEEP_DAYS)).timestamp())
        c.execute('delete from nwp where issue < ? and lead_h > 1', (cut,))
        c.execute('delete from trial where issue < ?', (cut,))
        c.commit()
        self.quality(c)
        if cfg.shadow_map:              # after the commit: it takes a while, and a run() meanwhile needs the database
            try:
                self.learn_map(c, a, start, end)
            except Exception as e:      # never block the normal calibration
                log('shadow map: not learned tonight:', e)
        c.close()
        return 0

    def learn_map(self, c, a: pd.DataFrame, start: str, end: str) -> None:
        """Tonight's map, its own level k, and whether it may replace the normal forecast (shadowmap.decide)."""
        old = shadowmap.load(self.map_path, self.now()) or {}
        s = shadowmap.learn(self, a, start, end)
        t = shadowmap.scored(self, c, a)
        d = t.groupby('day')[['raw', 'y']].sum()
        k, raw_k = level_factor(d.y, d.raw, [(self.now().tz_convert(self.tz).date() - x).days for x in d.index])
        s['k'] = round(k, 4)
        s['decision'] = shadowmap.decide(t, bool((old.get('decision') or {}).get('use')))
        write_json(self.map_path, s)
        log('shadow map:', len(s['arrays']), 'of', len(self.cfg.arrays), 'arrays, k =', s['k'], s['decision'])

    def level_day_ahead(self, c, a: pd.DataFrame, days: int = LEVEL_DAYS) -> pd.DataFrame:
        """Per local day: y = actual, f = mean of the raw archived members (before k) of the last issue before 21:00 the
        day before (at most 6 h older, at least min(4, models configured, models archived in the window) models), on ok
        hours only."""
        ok = a[a.ok]
        loc = ok.index.tz_convert(self.tz)
        today = self.now().tz_convert(self.tz).date()
        since = int((self.now() - pd.Timedelta(days=days + 3)).timestamp())
        iss = pd.read_sql('select distinct issue from nwp where issue >= ?', c, params=(since,)).issue
        # a model that never answers here is never archived: counting the configured list instead would keep k at 1
        live = c.execute('select count(distinct provider) from nwp where issue >= ?', (since,)).fetchone()[0]
        need = max(1, min(4, len(self.cfg.models), live))
        rows = []
        for d, yh in ok.total.groupby(loc.normalize()):
            cut = (d - pd.Timedelta(hours=3)).timestamp()
            I = iss[iss <= cut]
            if d.date() >= today or I.empty or cut - I.max() > 6 * 3600:
                continue
            n = pd.read_sql(f"select provider, pv from nwp where issue = ? and target in ({','.join('?' * len(yh))})", c,
                            params=(int(I.max()), *[int(t.timestamp()) for t in yh.index]))
            if n.provider.nunique() < need:
                continue
            rows.append((d.date(), float(yh.sum()), float(n.groupby('provider').pv.sum().mean())))
        t = pd.DataFrame(rows, columns=['day', 'y', 'f']).set_index('day')
        return t[t.f > self.min_day_kwh].tail(days)

    def band_coverage(self, c, a: pd.DataFrame, days: int = COVERAGE_DAYS) -> dict:
        """How often the actual fell outside the published day-ahead band (table out, last issue before 21:00 the day
        before, at most 6 h older), per daylight hour and per day, on the ok hours of the last `days` days. It reads
        what was published, so it describes the band and changes nothing in it."""
        days = min(days, self.cfg.history_days)
        ok = a[a.ok & a.total.notna()]
        loc = ok.index.tz_convert(self.tz)
        today = self.now().tz_convert(self.tz).normalize()
        since = int((today - pd.DateOffset(days=days + 2)).timestamp())
        iss = pd.read_sql('select distinct issue from out where issue >= ?', c, params=(since,)).issue
        hours, per_day = [], []
        for d, yh in ok.total.groupby(loc.normalize()):
            cut = (d - pd.Timedelta(hours=3)).timestamp()
            I = iss[iss <= cut]
            if d >= today or d < today - pd.DateOffset(days=days) or I.empty or cut - I.max() > 6 * 3600:
                continue
            o = pd.read_sql(f"select target, p10, p50, p90 from out where issue = ? and target in ({','.join('?' * len(yh))})",
                            c, params=(int(I.max()), *[int(t.timestamp()) for t in yh.index]))
            o['y'] = o.target.map({int(t.timestamp()): v for t, v in yh.items()})
            o = o[o.p50 > self.dead_hour_kwh]                    # daylight hours only: at night everything is 0
            day = o[['p10', 'p90', 'y']].sum()
            if o.p50.sum() <= self.min_day_kwh or day.p90 - day.p10 <= BAND_EPS_KWH:
                continue
            hours.append(o[o.p90 - o.p10 > BAND_EPS_KWH])        # clipped hours: P10 = P90 = limit, nothing to score
            per_day.append(day)
        res = {'window_days': days, 'days': len(per_day), 'hours': int(sum(len(h) for h in hours))}
        if len(per_day) < MIN_COVERAGE_DAYS:
            return res
        H, D = pd.concat(hours), pd.DataFrame(per_day)

        def pct(m):
            return round(float(m.mean() * 100), 1)
        res.update({'hours_below_p10_pct': pct(H.y < H.p10), 'hours_above_p90_pct': pct(H.y > H.p90),
                    'days_below_p10_pct': pct(D.y < D.p10), 'days_above_p90_pct': pct(D.y > D.p90)})
        return res

    # ------------------------------------------------------------ quality tracking
    def quality(self, c) -> None:
        """Day-ahead (last issue before 21:00 the day before) forecast vs actual, per provider."""
        act = pd.read_sql('select hour, total from actual', c)
        inv = self.invalid_hours(c, dict(zip(act.hour, act.total)))
        act = act[~act.hour.isin(inv)].dropna()                     # the same hours are removed from actual AND forecasts
        act['day'] = pd.to_datetime(act.hour, unit='s', utc=True).dt.tz_convert(self.tz).dt.date.astype(str)
        real = act.groupby('day').total.sum()
        today = self.now().tz_convert(self.tz).date().isoformat()
        srcs = [('ensemble', 'select issue, target, p50 kw from out')]
        srcs += [(p, f"select issue, target, kw from ext where provider = '{p}'") for p in ('solcast', 'open_meteo')]
        rows = []
        for prov, sql in srcs:
            f = pd.read_sql(sql, c)
            f = f[~(f.target // 3600 * 3600).isin(inv)]
            if f.empty:
                continue
            f['day'] = pd.to_datetime(f.target, unit='s', utc=True).dt.tz_convert(self.tz).dt.date.astype(str)
            f['iss'] = pd.to_datetime(f.issue, unit='s', utc=True).dt.tz_convert(self.tz)
            for day in f.day.unique():
                if day not in real.index or day >= today:
                    continue
                cut = pd.Timestamp(day, tz=self.tz) - pd.Timedelta(hours=3)
                g = f[(f.day == day) & (f.iss <= cut)]
                if g.empty:
                    continue
                g = g[g.issue == g.issue.max()]
                ts = sorted(g.target.unique())
                # real step of each source (Open-Meteo integration 15 min, Solcast 30 min, this engine 1 h)
                step = float(pd.Series(ts).diff().median()) / 3600 if len(ts) > 2 else 1.0
                rows.append((day, prov, 'day_ahead', float(g.kw.sum() * step), float(real[day])))
        c.executemany('insert or replace into quality values(?,?,?,?,?)', rows)    # one short write transaction
        c.commit()

    @staticmethod
    def quality_summary(c) -> dict:
        q = pd.read_sql("select * from quality where lead = 'day_ahead'", c)
        out = {}
        for prov, g in q.groupby('provider'):
            g = g.sort_values('day')
            for n in (7, 30):
                h = g.tail(n)
                e = h.fc_kwh - h.real_kwh
                out[f'{prov}_wmape_{n}d'] = round(float(e.abs().sum() / max(h.real_kwh.sum(), 1) * 100), 1)
                out[f'{prov}_bias_{n}d'] = round(float(e.sum() / max(h.real_kwh.sum(), 1) * 100), 1)
            out[f'{prov}_days'] = int(len(g))
        return out

    # ------------------------------------------------------------ forecast run (every 15 min)
    def load_cal(self) -> dict | None:
        """calibration.json, or None when there is none or its content can't be used (cut short, edited by hand).
        Other read errors (permissions, I/O) still raise: the file may be fine, so it is not relearned over."""
        try:
            with open(self.cal_path) as fh:
                cal = json.load(fh)
        except FileNotFoundError:
            return None
        except ValueError as e:
            log('calibration.json unreadable, ignored:', e)
            return None
        usable = (isinstance(cal, dict) and isinstance(cal.get('models'), dict) and isinstance(cal.get('quantiles'), dict)
                  and all(isinstance(cal['quantiles'].get(k), (int, float)) for k in ('p10', 'p25', 'p50', 'p90'))
                  and isinstance(cal.get('level') or {}, dict))
        if not usable:      # these are read by run() without a fallback
            log('calibration.json lacks models, quantiles or level, ignored')
            return None
        return cal

    def run(self) -> int:
        cfg = self.cfg
        cal = self.load_cal()
        if cal is None:      # missing or unusable: learn first, as on a fresh install
            try:
                self.learn()
            except Exception as e:
                log('first learn failed, publishing uncalibrated:', e)
            cal = self.load_cal() or {'models': {}, 'quantiles': quantiles_from_ratios(pd.Series(dtype=float)),
                                      'generated': None, 'n_hours': 0}
        now = self.now()
        issue = int(now.timestamp())
        d0, d1, d2, d3 = local_days(now, self.tz)
        c = self.db()
        members, status, per_array = {}, {}, {x.name: {} for x in cfg.arrays}
        smap = shadowmap.load(self.map_path, now) if cfg.shadow_map else None
        map_members, map_per_array = {}, {x.name: {} for x in cfg.arrays}
        calibrated = bool(cal['models'])
        for m in cfg.models:
            if calibrated and not any(f'{m}|{lead}' in cal['models'] for lead in (0, 1)):
                # mixing an uncalibrated member into a calibrated ensemble biases it; cold start (no models) is the exception
                status[m] = 'no calibration'
                continue
            try:
                r = om_get(FORECAST_URL, dict(latitude=cfg.latitude, longitude=cfg.longitude, hourly=','.join(VARS), models=m,
                                              past_days=1, forecast_days=4, timezone='UTC'))
                df = om_frame(r.json()['hourly'], model=m).dropna(subset=['shortwave_radiation'])
                if df.empty:
                    raise ValueError('empty response')
                F = self.pv(df)
                kb = binkey(F)
                lead0 = F.index.tz_convert(self.tz).normalize() <= d0
                tot = pd.Series(0.0, index=F.index)
                for x in cfg.arrays:
                    p = pd.Series(0.0, index=F.index)
                    for lead, sel in ((0, lead0), (1, ~lead0)):
                        ent = cal['models'].get(f'{m}|{lead}') or cal['models'].get(f'{m}|{1 - lead}')
                        p[sel] = self.apply_cal(F, kb, ent, x)[sel]
                    per_array[x.name][m] = p
                    tot = tot + p
                members[m] = tot          # clipped only after k: clip(mean x k), not clip(mean(clip)) x k
                if smap:
                    try:
                        per = shadowmap.member(self, smap, m, df, lead0, {n: v[m] for n, v in per_array.items()})
                        for n, p in per.items():
                            map_per_array[n][m] = p
                        map_members[m] = sum(per.values())
                    except Exception as e:
                        log('shadow map:', m, 'failed:', e)
                status[m] = 'ok'
                # archived RAW: before k and before the AC clip, so level k can be measured without feedback
                c.executemany('insert or replace into nwp values(?,?,?,?,?,?,?,?,?,?,?)',
                              [(issue, m, int(t.timestamp()), (t - now).total_seconds() / 3600, _f(x.shortwave_radiation),
                                _f(x.direct_normal_irradiance), _f(x.diffuse_radiation), _f(x.temperature_2m), _f(x.cloud_cover),
                                _f(x.wind_speed_10m), float(tot[t])) for t, x in df.iterrows() if t >= now - pd.Timedelta(hours=2)])
            except Exception as e:
                status[m] = f'failed: {str(e)[:60]}'
                log(m, 'failed:', e)
        if not members:
            log('no model available, nothing published')
            c.close()
            return 1
        K = float((cal.get('level') or {}).get('k', 1.0))
        if not LEVEL_BOUNDS[0] <= K <= LEVEL_BOUNDS[1]:
            K = 1.0                                                   # corrupt calibration file: no correction
        M = pd.DataFrame(members)
        n = M.notna().sum(axis=1)
        q = cal['quantiles']

        def bands(mean, k, q):
            base = mean * k / max(q['p50'], 0.5)                         # bands from the unclipped expectation
            return pd.DataFrame({p: (base * q[p]).clip(upper=cfg.ac_limit_kw) for p in ('p10', 'p25', 'p50', 'p90')})
        Q = bands(M.mean(axis=1, skipna=True), K, q)
        map_info = {'enabled': cfg.shadow_map, 'published': False, **((smap or {}).get('decision') or {})}
        if map_members and set(map_members) == set(members):             # same weather models on both sides, or no comparison
            try:
                raw = pd.DataFrame(map_members).mean(axis=1, skipna=True)
                QM = bands(raw, min(max(float(smap['k']), LEVEL_BOUNDS[0]), LEVEL_BOUNDS[1]), q)
                c.executemany('insert or replace into trial values(?,?,?,?,?)',
                              [(issue, int(t.timestamp()), _f(raw[t]), _f(QM.p50[t]), _f(Q.p50[t])) for t in Q.index if t >= now.floor('h')])
                if cfg.shadow_map_publish and map_info.get('use') and QM.notna().equals(Q.notna()):
                    Q, per_array = QM, map_per_array
                    map_info['published'] = True
            except Exception as e:
                log('shadow map failed, normal forecast published:', e)
        fut = Q[Q.index >= now.floor('h') - pd.Timedelta(hours=1)]
        c.executemany('insert or replace into out values(?,?,?,?,?,?,?)',
                      [(issue, int(t.timestamp()), r.p10, r.p25, r.p50, r.p90, int(n[t])) for t, r in fut.iterrows()])
        c.commit()          # the archive is safe before anything is read from HA
        try:
            self.snapshot_others(c, issue)
        except Exception as e:      # compare entities unreadable: keep the archive, drop a half-written snapshot
            c.rollback()
            log('snapshot of the compare entities failed:', e)
        c.commit()
        knmi = {'enabled': cfg.knmi_enabled, 'hours_corrected': 0}
        if cfg.knmi_enabled:      # applied to the PUBLISHED curve only; table out stays raw, so no feedback loop
            try:
                knmi.update(self.apply_knmi(c, Q, issue, now))
            except Exception as e:
                log('KNMI correction failed, curve left as is:', e)
        detailed = detailed_forecast(Q, d0, d3, self.tz)
        per = self.per_array_split(per_array, Q, d0, d2)
        extra = self.quality_summary(c)
        c.close()
        loc = Q.tz_convert(self.tz)
        day = loc.index.normalize()

        def dsum(d, k):
            return round(float(loc[k][day == d].sum()), 2)

        if cfg.ha_mode == 'poll':
            # A fresh snapshot can straddle local midnight before the next scheduled run.
            extra['daily'] = {d.date().isoformat(): {k: dsum(d, k) for k in ('p10', 'p50', 'p90')}
                              for d in (d0, d1, d2) if (day == d).any()}
        common = {'unit_of_measurement': 'kWh', 'device_class': 'energy', 'icon': 'mdi:solar-power-variant',
                  'generated_at': now.isoformat(), 'models_ok': sum(1 for v in status.values() if v == 'ok'), 'models': status,
                  'calibration': cal.get('generated'), 'calibration_hours': cal.get('n_hours', 0),
                  'level_factor': cal.get('level') or {'k': 1.0}, 'quantiles_fallback': bool(q.get('fallback')), 'knmi': knmi,
                  'band_coverage': cal.get('coverage') or {}, **({'shadow_map': map_info} if cfg.shadow_map else {})}
        self.ha.set_state(cfg.sensor_today, dsum(d0, 'p50'), {
            **common, 'friendly_name': 'PV forecast today (P50)', 'p10': dsum(d0, 'p10'), 'p25': dsum(d0, 'p25'),
            'p90': dsum(d0, 'p90'), 'detailedForecast': detailed, **({'per_array': per} if per else {}), **extra})
        self.ha.set_state(cfg.sensor_tomorrow, dsum(d1, 'p50'), {
            **common, 'friendly_name': 'PV forecast tomorrow (P50)', 'p10': dsum(d1, 'p10'), 'p25': dsum(d1, 'p25'),
            'p90': dsum(d1, 'p90'), 'day_after_tomorrow_p50': dsum(d2, 'p50')})
        log('published: today', dsum(d0, 'p50'), 'kWh, tomorrow', dsum(d1, 'p50'), 'kWh,', common['models_ok'], 'models')
        return 0

    def per_array_split(self, per_array: dict, Q: pd.DataFrame, d0, d2) -> dict | None:
        """Hourly P50 per array = published P50 x the array's share of the ensemble, so the parts add up to the total
        (AC clipping and KNMI included)."""
        try:
            ms = pd.DataFrame({s: pd.DataFrame(v).mean(axis=1) for s, v in per_array.items() if v})
            sh = ms.div(ms.sum(axis=1), axis=0).fillna(0)
            # local midnight is not on a whole UTC hour in half-hour zones: start at the first whole UTC hour after it
            hh = pd.date_range(d0.tz_convert('UTC').ceil('h'), d2.tz_convert('UTC'), freq='h', inclusive='left')
            p50 = Q.p50.reindex(hh).fillna(0)
            shh = sh.reindex(hh).fillna(0)
            return {'start': hh[0].tz_convert(self.tz).isoformat(), 'step_min': 60, **{s: [round(float(v), 3) for v in p50 * shh[s]] for s in sh}}
        except Exception as e:     # never block publishing the total
            log('per_array split failed:', e)
            return None

    def snapshot_others(self, c, issue: int) -> None:
        """Archive what the other forecasts in HA say right now, so they can be scored on the same day-ahead rule."""
        for e in self.cfg.solcast_entities:
            st = self.ha.get_state(e)
            for x in (st or {}).get('attributes', {}).get('detailedForecast', []) or []:
                t = pd.Timestamp(x['period_start']).tz_convert('UTC')
                c.execute('insert or replace into ext values(?,?,?,?,?,?)',
                          (issue, 'solcast', int(t.timestamp()), x.get('pv_estimate'), x.get('pv_estimate10'), x.get('pv_estimate90')))
        for e in self.cfg.open_meteo_entities:
            st = self.ha.get_state(e)
            for k, v in ((st or {}).get('attributes', {}).get('watts') or {}).items():
                t = pd.Timestamp(k).tz_convert('UTC')
                c.execute('insert or replace into ext values(?,?,?,?,?,?)', (issue, 'open_meteo', int(t.timestamp()), float(v) / 1000, None, None))

    def apply_knmi(self, c, Q: pd.DataFrame, issue: int, now: pd.Timestamp) -> dict:
        """Multiply H+1..H+3 of the published curve by knmi / reference, from the latest KNMI nowcast row set (ext provider
        'knmi', kw10 = the raw P50 it was computed against)."""
        res = {'hours_corrected': 0}
        k = pd.read_sql("select issue, target, kw, kw10 from ext where provider = 'knmi' and issue = (select max(issue) from ext where provider = 'knmi')", c)
        if k.empty or issue - int(k.issue.iloc[0]) > self.cfg.knmi_max_age_s:
            return res
        res['available'] = pd.Timestamp(int(k.issue.iloc[0]), unit='s', tz='UTC').isoformat()
        for r in k.itertuples():
            t = pd.Timestamp(r.target, unit='s', tz='UTC')
            if (r.kw10 and r.kw10 > 0 and t in Q.index and t > now.floor('h')       # current hour left alone
                    and abs(r.kw / r.kw10 - 1) > 1e-6
                    and abs(Q.p50[t] / r.kw10 - 1) < 0.3):                          # P50 moved a lot since: avoid double counting
                Q.loc[t] = (Q.loc[t] * min(max(r.kw / r.kw10, 0.2), 2.0)).clip(upper=self.cfg.ac_limit_kw)
                res['hours_corrected'] += 1
        return res


def _f(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return None if v != v else v
