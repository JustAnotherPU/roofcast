<div align="center">

# RoofCast

**A solar PV forecast for Home Assistant that learns from your own inverter data.**<br>
It corrects each weather model's PV estimate with what your panels really produced.

[![Home Assistant add-on](https://img.shields.io/badge/Home%20Assistant-add--on-41BDF5)](#install)
[![Docker or systemd](https://img.shields.io/badge/runs%20on-Docker%20or%20systemd-555555)](#install)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB)](#requirements)
[![Solcast format](https://img.shields.io/badge/output-Solcast%20format-F5A623)](#home-assistant-and-emhass)
[![MIT licence](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

[Install](#install) · [Configuration](#configuration) · [Known limits](#known-limits) · [Guide](docs/GUIDE.md) · [Development](docs/DEVELOPMENT.md) · [Background post](https://everythingpatched.com/posts/energy-dashboard/)

</div>

> [!IMPORTANT]
> RoofCast is free and not for commercial use. Please don't sell it, charge for installing it, or bundle it in a paid product.

RoofCast pulls several weather models from Open-Meteo, turns each one into a PV estimate per array with pvlib, corrects each estimate with what your panels actually produced, and publishes the ensemble to Home Assistant in the same format as the Solcast integration, so EMHASS and existing cards can read it without changes.

It runs as a small Python program next to Home Assistant (a container, a VM, a Raspberry Pi), started by systemd timers, as a Docker container or as a Home Assistant add-on. It is not a custom integration.

There is no write-up of RoofCast yet. It grew out of the home setup in [this post on solar and batteries](https://everythingpatched.com/posts/energy-dashboard/).

## Why

Solcast and the stock Open-Meteo integration model each roof face as an unshaded plane. On the author's roof (three faces, some shade from trees), over the last 30 days, the day-ahead error (WMAPE of daily energy) was 21 % for this project, against 32 % for the stock Open-Meteo integration and 44 % for Solcast. That is one roof, one autumn, and your numbers will be different. The engine records the same measurement for your system ([accuracy tracking](docs/GUIDE.md#accuracy-tracking)).

## Features

| Area | What you get |
| --- | --- |
| Weather models | Eight NWP models through Open-Meteo by default (ICON, ECMWF, UKMO, GFS and more) |
| PV model | pvlib per array |
| Calibration | Nightly, per array, per model and per lead day |
| Shade | Optional horizon mask per array, learned from clear days, or an optional [shadow map](docs/GUIDE.md#shadow-map-optional) learned from every day |
| Level factor | Rolling median of actual / forecast over the last 28 days, bounded to 0.85 to 1.10 |
| Uncertainty | P10, P25, P50 and P90 from past daily actual / forecast ratios |
| Clean learning | Hours where the measurement is wrong are left out |
| Archive | Everything in SQLite, optionally with Solcast and Open-Meteo forecasts for comparison |
| Nowcast | Optional KNMI satellite nowcast for the next 1 to 3 hours (Benelux only) |

How each part works: [docs/GUIDE.md](docs/GUIDE.md#how-it-works).

## Requirements

- Python 3.11 or newer. There is no PyPI package: install from a clone of this repository.
- Home Assistant, with one power sensor (W or kW, `state_class: measurement`) per array. Energy sensors (kWh) do not work.
- Direct publishing uses a long-lived access token from an HA administrator in `HA_TOKEN` (the add-on uses the Supervisor). [Docker polling](docs/GUIDE.md#docker-polling) requires a separate bearer token for the RoofCast listener. RoofCast needs no Home Assistant token in this mode.
- For the optional KNMI nowcast: eccodes and a free API key from the KNMI Data Platform.

### Outside Europe

The default models suit Europe. Elsewhere, drop `knmi_harmonie_arome_europe` and `dmi_seamless`; for Australia and New Zealand, `roofcast.example.yaml` has a commented `models` list. Checking a model at your location: [guide](docs/GUIDE.md#outside-europe).

## Install

1. As a Home Assistant add-on (Home Assistant OS): add `https://github.com/JustAnotherPU/roofcast` as an add-on repository (Settings > Add-ons > Add-on store > Repositories), install RoofCast and follow its Documentation tab. No token needed. The KNMI nowcast is not included in the add-on.
2. Build the Docker image and choose [polling](docs/GUIDE.md#docker-polling) or direct publishing. It runs `run` every 15 minutes and `learn` at 01:30 UTC.
3. With systemd: install into a venv and enable `roofcast-run.timer` and `roofcast-learn.timer`.

Full commands, and how to try it next to your current forecast: [guide](docs/GUIDE.md#install).

## Configuration

Everything is in `roofcast.example.yaml`, with comments. For direct publishing, keep the HA token in the `HA_TOKEN` environment variable.

| Key | What it sets |
| --- | --- |
| `location` | Latitude, longitude, altitude and IANA time zone |
| `arrays` | One entry per measured input (usually one MPPT): azimuth (180 = south, 0 = north), tilt, kWp, `actual_entity` |
| `since` | Start date of an array added later |
| `power_unit` | `W` or `kW`, the unit of your sensors |
| `inverter_ac_limit_kw` | The forecast is clipped to it |
| `curtailment` | Battery SoC and grid sensors, to drop hours a full battery may have throttled |
| `curtailment.clip_limit_kw` | Optional, for an array larger than its inverter |
| `compare` | Other forecasts to archive and score |
| `home_assistant.mode` | `push` (default) or `poll` with the Docker scheduler |
| `home_assistant.url` | HA address for push, defaults to `http://homeassistant.local:8123` |
| `models` | The weather models |

What each key does in detail: [guide](docs/GUIDE.md#configuration).

## Home Assistant and EMHASS

With [Docker polling](docs/GUIDE.md#docker-polling), HA creates two template sensors and splits the curve by day. See the guide for the EMHASS changes.

Direct publishing creates `sensor.pv_forecast_today` (with `detailedForecast` in Solcast keys) and `sensor.pv_forecast_tomorrow`. They disappear after an HA restart until the next run (at most 15 minutes). The attributes of `sensor.pv_forecast_today` are about 21 KB with two arrays, above the 16 KB the recorder accepts. Exclude both sensors from Recorder.

```yaml
recorder:
  exclude:
    entities:
      - sensor.pv_forecast_today
      - sensor.pv_forecast_tomorrow
```

`ha/pv_forecast.yaml` is an example package with an EMHASS MPC REST command. Attributes and EMHASS details: [guide](docs/GUIDE.md#home-assistant-and-emhass).

## Tested on

| | |
| --- | --- |
| Roof | The author's: three faces, some shade from trees |
| EMHASS | The REST command on 0.18.8: live at a 15-min step, offline at 15, 30 and 60 min |
| Outside Europe | Eight global models with radiation data at ten cities in Australia and New Zealand, November 2026 |

## Known limits

- It needs history: with less than about two weeks of measured production the calibration is rough.
- Runs before the first successful `learn` can pull k toward its bounds for up to 28 days.
- Some thresholds were tuned on one roof.
- A snow day looks like an outage and is left out of learning and scoring.
- The KNMI nowcast covers the Benelux area only.
- Open-Meteo is free for non-commercial use. Check their terms if your use is commercial.
- SQLite does not shrink the database by itself ([size](docs/GUIDE.md#database-size)).
- No warranty. Do not let it drive anything that can do damage without a sanity check on your side.

Details: [docs/GUIDE.md](docs/GUIDE.md#limitations). Tests and code layout: [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md).

## Contributors

Thanks to @LesIT1 for the EMHASS example with timestamps (#1), the test workflow (#2), docs on sensors and models outside Europe (#3, #8), and robustness fixes (#4, #7).

## License

MIT, see [LICENSE](LICENSE).

The code stays under the MIT licence. Keeping it free and non-commercial is the author's wish, separate from the licence.
