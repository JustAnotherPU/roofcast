"""Optional: KNMI satellite nowcast (Data Platform dataset `surface_solar_irradiance` 1.0, 0-4 h ahead, GRIB2).

Coverage: the dataset grid is centred on the Netherlands and is only useful for roughly the Benelux area.
Needs the `knmi` extra (`pip install '.[knmi]'` from the repository, for eccodes) and a free KNMI Data Platform API key in $KNMI_API_KEY.

Writes two row sets to table ext (kw10 = the raw P50 of table out it was computed against):
  knmi_raw : P50 x (KNMI GHI / mean model GHI), for full hours after the file became available
  knmi     : the rule kept after backtesting: use KNMI only when the last measured hour was off the forecast by more
             than 20 % (|log ratio| > 0.2) AND KNMI corrects in the same direction; otherwise keep P50.
Engine.run() then applies knmi / kw10 to H+1..H+3 of the published curve (never to table out).
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import requests

from .engine import Engine, log
from .nowcast import archive, rule as rule

API = 'https://api.dataplatform.knmi.nl/open-data/v1/datasets/surface_solar_irradiance/versions/1.0/files'
GRID_LAT0, GRID_LON0, GRID_STEP = 35.0, -11.0, 0.05     # regular lat/lon grid, origin 35 N / 11 W


def grid_index(lat: float, lon: float) -> tuple[int, int]:
    return round((lat - GRID_LAT0) / GRID_STEP), round((lon - GRID_LON0) / GRID_STEP)


def ghi_15min(path: str, lat: float, lon: float) -> pd.Series:
    """Accumulated ssrd (J/m2) since issue -> mean GHI (W/m2) per 15-min slot, 3x3 pixels around the site."""
    import eccodes  # optional extra

    J, I = grid_index(lat, lon)
    acc = []
    with open(path, 'rb') as f:
        while (g := eccodes.codes_grib_new_from_file(f)) is not None:
            ni = eccodes.codes_get(g, 'Ni')
            v = eccodes.codes_get_values(g).reshape(-1, ni)
            if not (1 <= J < v.shape[0] - 1 and 1 <= I < ni - 1):
                eccodes.codes_release(g)
                raise ValueError('location is outside the KNMI nowcast grid (Benelux area only)')
            end = int(eccodes.codes_get(g, 'stepRange').split('-')[1].rstrip('mh')) * (60 if eccodes.codes_get(g, 'stepUnits') == 1 else 1)
            acc.append((end, float(v[J - 1:J + 2, I - 1:I + 2].mean())))
            eccodes.codes_release(g)
    acc = pd.DataFrame(sorted(acc), columns=['end', 'cum'])
    return pd.Series(acc.cum.diff().fillna(acc.cum).values / (acc.end.diff().fillna(acc.end).values * 60), index=acc.end)


def main(eng: Engine) -> int:
    cfg = eng.cfg
    now = eng.now()
    if not 5 <= now.hour <= 17:      # night (UTC hours, fine for the covered area)
        return 0
    S = requests.Session()
    S.headers['Authorization'] = cfg.knmi_key()
    f = S.get(f'{API}?maxKeys=1&sorting=desc&orderBy=created', timeout=30).json()['files'][0]
    issue = pd.Timestamp(f['filename'].split('__')[2][:15], tz='UTC')
    avail = pd.Timestamp(f['created'])
    c = eng.db()
    if c.execute("select 1 from ext where provider = 'knmi_raw' and issue = ? limit 1", (int(avail.timestamp()),)).fetchone():
        return 0                       # already processed
    path = cfg.path('knmi_latest.grb2')
    url = S.get(f"{API}/{f['filename']}/url", timeout=30).json()['temporaryDownloadUrl']
    with open(path, 'wb') as fh:
        fh.write(requests.get(url, timeout=120).content)
    g = ghi_15min(path, cfg.latitude, cfg.longitude)
    g.index = issue + pd.to_timedelta(g.index - 15, unit='m')            # start of each slot
    gh = g.groupby(g.index.floor('h')).agg(['mean', 'size'])
    gh = gh[(gh['size'] == 4) & (gh.index >= avail)]['mean']
    if gh.empty:
        log('KNMI: no full hour in this file')
        return 0
    log(f'KNMI issue {issue:%H:%M}')
    archive(eng, c, 'knmi', avail, gh)
    c.close()
    return 0
