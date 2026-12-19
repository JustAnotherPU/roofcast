"""Shared satellite correction gate, SQLite archive and shadow score."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
import pandas as pd

from .engine import Engine, log

THR, CLIP = 0.2, (0.2, 2.0)


def rule(r_prev: float, k: float) -> bool:
    """Use the satellite only after a large miss in the same direction as its correction."""
    return bool(r_prev == r_prev and r_prev > 0 and k > 0 and abs(np.log(r_prev)) > THR and np.sign(np.log(r_prev)) == np.sign(np.log(k)))


def prod_last_hour(eng: Engine, start: pd.Timestamp) -> float:
    """Mean PV production (kW) over the hour, NaN on a gap or when output may be curtailed (same rule as learning)."""
    cfg = eng.cfg
    pv = sorted({e for a in cfg.arrays for e in a.entities})
    extra = [x for x in (cfg.soc_entity, cfg.grid_entity) if x]
    m = eng.ha.hour_means(start, pv + extra)
    if m is None:
        return np.nan
    if cfg.soc_entity and cfg.grid_entity and m[cfg.soc_entity] >= cfg.soc_full_pct and m[cfg.grid_entity] > cfg.export_threshold_w:
        return np.nan
    return sum(m[x] for x in pv) * cfg.power_factor


def archive(eng: Engine, c: sqlite3.Connection, provider: str, available: pd.Timestamp, ghi: pd.Series) -> None:
    """Archive raw and gated PV estimates against the P50 available at issue time.
    GHI is the predicted mean irradiance for each full hour, indexed by its start in UTC."""
    av = int(available.timestamp())
    hp = (av // 3600) * 3600 - 3600
    row = c.execute('select p50 from out where target = ? and issue <= ? order by issue desc limit 1', (hp, hp)).fetchone()
    r_prev = np.nan
    if row and row[0] and row[0] > 0.02 * eng.cfg.total_kwp:
        try:
            r_prev = prod_last_hour(eng, pd.Timestamp(hp, unit='s', tz='UTC')) / row[0]
        except Exception as e:
            log(provider.upper(), 'reading production from HA failed:', e)

    lo, hi = int(ghi.index.min().timestamp()), int(ghi.index.max().timestamp())
    out = pd.read_sql('select issue, target, p50 from out where issue <= ? and target between ? and ?', c, params=(av, lo, hi))
    out = out[out.issue == out.groupby('target').issue.transform('max')].set_index('target').p50
    nwp = pd.read_sql('select issue, provider, target, ghi from nwp where issue <= ? and target between ? and ?', c, params=(av, lo, hi))
    nwp = nwp[nwp.issue == nwp.groupby(['provider', 'target']).issue.transform('max')].groupby('target').ghi.mean()
    rows = []
    for t, gk in ghi.items():
        ts = int(t.timestamp())
        p50, gn = out.get(ts), nwp.get(ts)
        if p50 is None or gn is None or not np.isfinite([p50, gn, gk]).all() or gn <= 30:
            continue
        k = min(max(gk / gn, CLIP[0]), CLIP[1])
        raw = p50 * k
        rows += [(av, provider + '_raw', ts, raw, p50, None), (av, provider, ts, raw if rule(r_prev, k) else p50, p50, None)]
    c.executemany('insert or replace into ext values(?,?,?,?,?,?)', rows)
    c.commit()
    log(f'{provider.upper()} available {available:%H:%M}: {len(rows) // 2} h archived, last hour actual/forecast = '
        + (f'{r_prev:.2f}' if r_prev == r_prev else 'n/a (rule inactive)'))


def score(db_path: str, provider: str) -> str:
    """Read-only WMAPE on paired rows. kw10 holds the exact P50 used for each correction."""
    if not Path(db_path).exists():
        return 'nothing to score yet'
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=ro', uri=True)) as c:
        e = pd.read_sql('''
            select g.issue, g.target, g.kw10 as p50, g.kw as gated, r.kw as raw, a.total as y
            from ext g join ext r on r.issue = g.issue and r.target = g.target
            join actual a on a.hour = g.target
            where g.provider = ? and r.provider = ? and g.kw10 + a.total > 0.05
        ''', c, params=(provider, provider + '_raw')).dropna()
    if e.empty:
        return 'nothing to score yet (table actual is filled by the nightly learn)'
    e['lead'] = (e.target - (e.issue // 3600) * 3600) // 3600

    def report(g):
        def w(col):
            total = g.y.sum()
            return f'{100 * (g[col] - g.y).abs().sum() / total:.1f}%' if total > 0 else 'n/a'

        name = provider.upper()
        return f'forecast {w("p50")}  {name} rule {w("gated")}  {name} raw {w("raw")}'

    lines = [f'H+{lead}: n={len(g):4d}  {report(g)}' for lead, g in e.groupby('lead')]
    return '\n'.join(lines + ['ALL: ' + report(e)])
