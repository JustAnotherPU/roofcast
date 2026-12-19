"""DWD EUMETSAT MTG observations via Open-Meteo. Persist the last clear-sky index for H+1..H+3."""
from __future__ import annotations

from contextlib import closing

import pandas as pd
import requests

from .engine import Engine, log, om_get
from .nowcast import archive

API = 'https://satellite-api.open-meteo.com/v1/archive'
MODEL = 'dwd_sis_europe_africa_v4'


def clear_sky_index(hourly: dict, now: pd.Timestamp) -> float | None:
    """The native timestamps end ten-minute intervals. Future slots are normally null."""
    times = pd.to_datetime(hourly['time'], utc=True)
    data = pd.DataFrame({'ghi': hourly['shortwave_radiation'], 'clear': hourly['shortwave_radiation_clear_sky']},
                        index=times).astype(float)
    if not times.is_unique or not times.is_monotonic_increasing:
        raise ValueError('expected increasing DWD timestamps')
    recent = data.loc[(times <= now) & (times >= now - pd.Timedelta(minutes=40))].dropna()
    if recent.empty:
        return None
    last = recent.iloc[-1]
    if not (0 <= last.ghi <= 1550 and 30 < last.clear <= 1550):
        return None
    return float(last.ghi / last.clear)


def persistence(loc, now: pd.Timestamp, index: float) -> pd.Series:
    """Estimate mean GHI over each future hour from six clear-sky samples at interval midpoints."""
    start = now.floor('h') + pd.Timedelta(hours=1)
    times = pd.date_range(start + pd.Timedelta(minutes=5), periods=18, freq='10min')
    clear = loc.get_clearsky(times).ghi.resample('h').mean()
    return clear[clear > 30] * index


def main(eng: Engine) -> int:
    cfg = eng.cfg
    if eng.loc.get_solarposition(pd.DatetimeIndex([eng.now()])).apparent_elevation.iloc[0] <= 0:
        return 0
    params = dict(latitude=cfg.latitude, longitude=cfg.longitude, models=MODEL, timezone='UTC',
                  hourly='shortwave_radiation,shortwave_radiation_clear_sky', temporal_resolution='native',
                  past_hours=2, forecast_hours=1)
    try:
        hourly = om_get(API, params, tries=1, timeout=30).json()['hourly']
        now = eng.now()  # archive when the data arrived, never backdate it to the observation
        index = clear_sky_index(hourly, now)
    except (requests.RequestException, ValueError, TypeError, KeyError) as e:
        log('DWD satellite data unavailable:', type(e).__name__)
        return 1
    if index is None:
        log('DWD: no fresh daylight observation')
        return 0
    ghi = persistence(eng.loc, now, index)
    if not ghi.empty:
        with closing(eng.db()) as c:
            archive(eng, c, 'dwd', now, ghi)
    return 0
