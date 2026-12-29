# RoofCast guide

The full reference for RoofCast. The short version is in the [README](../README.md).

- [Why](#why)
- [How it works](#how-it-works)
- [Install](#install)
- [Configuration](#configuration)
- [Home Assistant and EMHASS](#home-assistant-and-emhass)
- [Accuracy tracking](#accuracy-tracking)
- [Database size](#database-size)
- [Shadow map (optional)](#shadow-map-optional)
- [KNMI nowcast (optional)](#knmi-nowcast-optional)
- [Limitations](#limitations)

## Why

I wrote it for a roof with three faces pointing in different directions and some shade from trees. Solcast and the stock Open-Meteo integration model each face as an unshaded plane and know nothing about how a given inverter performs, so on this roof their forecasts were often far off.

On the author's roof, over the last 30 days, the day-ahead error (WMAPE of daily energy) was 21 % for this project, against 32 % for the stock Open-Meteo integration and 44 % for Solcast. That is one roof, one autumn, and your numbers will be different. The engine records the same measurement for your system, see "Accuracy tracking" below.

## How it works

- Eight NWP models through Open-Meteo by default: ICON, ECMWF IFS and AIFS, Meteo-France, KNMI HARMONIE-AROME, UKMO, DMI and GFS. Use the ones that cover your area (see "Outside Europe" below).
- pvlib per array: Perez transposition, physical IAM, Faiman cell temperature, a simple temperature coefficient.
- Nightly calibration per array, per model and per lead day (today or day-ahead), trained on the Open-Meteo Previous Runs API, so each model is judged on the forecast it really gave a day earlier, not on its analysis. The calibration has a level and a shape over solar azimuth x elevation bins. Sparse bins are pulled back toward the level.
- Optional horizon mask per array, learned from clear days. It only removes part of the direct beam. Diffuse light still reaches a shaded panel.
- Optional shadow map per array, learned from your own production. It is scored next to the normal forecast before it can replace it (see below).
- Rolling level factor k: median of actual / forecast over the last 28 days, half-life 14 days, bounded to 0.85 to 1.10. It is measured on the archived raw day-ahead members, before k. If you measure it on the published forecast instead, k only sees its own residual and drifts back to 1 (there is a test for that).
- P10, P25, P50 and P90 as fixed multipliers learned from past daily actual / forecast ratios.
- Hours where the measurement is wrong are left out of learning: inverter at zero while the forecast expected real output, values above the physical cap, and, if you configure it, hours where a full battery may have throttled the PV.
- Everything is archived in SQLite: each model's forecast, the published output, the actuals, and optionally Solcast and Open-Meteo integration forecasts for comparison.
- Day boundaries use local calendar days, so the 23 h and 25 h days at DST changes come out right.
- Optional KNMI satellite nowcast for the next 1 to 3 hours (Benelux only, see below).

### Outside Europe

The default model list is chosen for Europe. Elsewhere, only the global models have data:

- `knmi_harmonie_arome_europe` answers HTTP 400, "No data is available for this location".
- `dmi_seamless` returns the same values as `ecmwf_ifs`, so with `ecmwf_ifs025` also in the list the mean gets the same IFS model twice.
- `icon_seamless`, `ukmo_seamless` and `meteofrance_seamless` still work, but only with their global model.

Open-Meteo has no regional model for Australia or New Zealand. `bom_access_global` answers, but with nulls only: Open-Meteo's docs say BOM suspended its open data during a platform upgrade, and the last run they have is from June 2025, so this may change. The commented `models` list in `roofcast.example.yaml` has eight global models that all had radiation data, in the forecast and in the previous runs, at ten cities across both countries in November 2026. Leave `knmi.enabled` off there.

To check a model at your own location before you add it, look at `shortwave_radiation` in both APIs (these coordinates are central Sydney):

```sh
curl 'https://api.open-meteo.com/v1/forecast?latitude=-33.87&longitude=151.21&hourly=shortwave_radiation&models=gem_seamless&forecast_days=2'
curl 'https://previous-runs-api.open-meteo.com/v1/forecast?latitude=-33.87&longitude=151.21&hourly=shortwave_radiation_previous_day1&models=gem_seamless&start_date=2026-06-01&end_date=2026-06-02'
```

An HTTP 400, or nothing but nulls, means the model has no data there. `learn` fits on the previous runs of the last `history_days` (150 by default), so check a `start_date` that far back, not just last week. If two models return exactly the same values, keep only one of them.

## Install

Python 3.11 or newer. There is no PyPI package: install from a clone of this repository.

```sh
sudo useradd --system --home /var/lib/roofcast roofcast
git clone <this repository> roofcast && cd roofcast
sudo python3 -m venv /opt/roofcast/venv
sudo /opt/roofcast/venv/bin/pip install .                                # or '.[knmi]' for the nowcast
sudo mkdir -p /etc/roofcast
sudo cp roofcast.example.yaml /etc/roofcast/config.yaml                    # then edit it
sudo cp deploy/systemd/roofcast.env.example /etc/roofcast/roofcast.env
sudo chmod 600 /etc/roofcast/roofcast.env                              # put the HA token in it
sudo cp deploy/systemd/*.service deploy/systemd/*.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now roofcast-run.timer roofcast-learn.timer
```

With the systemd units, set `data_dir: /var/lib/roofcast` and keep `home_assistant.mode: push`. The timers do not start the [Docker polling](#docker-polling) listener.

Check the config, then do a first calibration and a first run by hand:

```sh
/opt/roofcast/venv/bin/roofcast -c /etc/roofcast/config.yaml check
sudo systemctl start roofcast-learn.service
sudo systemctl start roofcast-run.service
journalctl -u roofcast-learn -u roofcast-run -n 50
```

Commands:

| command | what it does | when |
|---|---|---|
| `roofcast run` | fetch forecasts, publish to HA | every 15 min (timer) |
| `roofcast learn` | recalibrate on the history | nightly (timer) |
| `roofcast horizon [--write]` | learn the horizon mask from clear days | by hand, monthly in winter, then `learn` |
| `roofcast test` | offline self-test of the level factor | any time |
| `roofcast check` | validate the config | after editing it |
| `roofcast knmi [--score]` | KNMI nowcast, or its shadow score | every 15 min (optional timer) |

Run the manual commands (`horizon`, `knmi --score`) as the service user, with the env file loaded, so the files in the data dir keep the right owner and the token is available. The env file is readable by root only, so let systemd load it:

```sh
sudo systemd-run --pipe --wait --quiet --uid=roofcast --gid=roofcast \
  -p EnvironmentFile=/etc/roofcast/roofcast.env -p WorkingDirectory=/var/lib/roofcast \
  /opt/roofcast/venv/bin/roofcast -c /etc/roofcast/config.yaml horizon
```

### Docker

The image runs the same schedule as the systemd timers: `run` every 15 minutes, `learn` at 01:30 UTC with up to three retries, and `knmi` if it is enabled in the config. On first start it attempts `learn` before the first forecast. Build the image and edit the config for either mode.

```sh
git clone <this repository> roofcast && cd roofcast
docker build -t roofcast .                       # add --build-arg EXTRAS=knmi for the nowcast
mkdir -p config data && cp roofcast.example.yaml config/config.yaml   # edit it, set data_dir: /data
```

The container runs as uid 1000, so the `data` folder must be writable by that user. For [Docker polling](#docker-polling), skip to the next section. For direct publishing, start the container with an HA token.

```sh
echo 'HA_TOKEN=paste-a-home-assistant-long-lived-token-here' > roofcast.env && chmod 600 roofcast.env
docker run -d --name roofcast --restart unless-stopped --env-file roofcast.env \
  -v "$PWD/config:/config:ro" -v "$PWD/data:/data" roofcast
docker logs -f roofcast
```

Any argument runs that one command instead of the schedule, for example `docker run --rm --env-file roofcast.env -v "$PWD/config:/config:ro" -v "$PWD/data:/data" roofcast horizon`.

To try it without touching what EMHASS uses, publish under other names (`publish.today`, `publish.tomorrow`), list your current forecast under `compare`, and read the `*_wmape_7d` attributes after a few days.

### Docker polling

With `home_assistant.mode: poll`, Home Assistant (HA) sends hourly means for calibration and fetches forecasts. RoofCast makes no calls to HA and needs no HA token. Only the Docker scheduler runs the listener. Direct publishing (`push`) remains the default.

1. Use [HA 2025.6](https://www.home-assistant.io/blog/2025/06/11/release-20256/) or newer for `recorder.get_statistics`. Build the image as above. Set `data_dir: /data` and change `mode` to `poll` under `home_assistant`. Disable `knmi.enabled` and leave `compare` empty. Both need extra reads from HA.
2. Configure a separate bearer token and start the container on a private network as shown below. Both endpoints require the token.
3. Merge [ha/poll.yaml](../ha/poll.yaml) into HA's `configuration.yaml`, keeping one `rest_command` and one `template` section. Match the time zone, `history_days` (default 150), every `actual_entity` and both curtailment IDs if used. Check the configuration, then reload REST commands and template entities or restart HA.
4. Fire `roofcast_refresh` in Developer tools > Events or wait for the next poll. Without a saved calibration the scheduler waits up to 30 minutes for recent PV data, then tries to learn from the available history. If learning fails, scheduled runs can publish uncalibrated forecasts. Check the container logs and look for `sensor.roofcast_today` and `sensor.roofcast_tomorrow` under Entities.

#### Network and access

Set exactly one of `home_assistant.poll_token_file` or `home_assistant.poll_token_env`. Startup requires a non-empty token of printable ASCII characters without spaces.

For the read-only `/config` mount below, set `poll_token_file: /config/poll_token` under `home_assistant`. Generate the file once as uid 1000. If you use another account, run `sudo chown 1000 config/poll_token` afterwards so the container user can read it.

```sh
(set -C && umask 077 && openssl rand -hex 32 > config/poll_token)
```

Alternatively, set `poll_token_env: ROOFCAST_POLL_TOKEN` and pass the token in that environment variable with `--env-file` when starting the container.

Store the full header value in HA's `secrets.yaml` as `roofcast_auth: "Bearer <same token>"`. Both [REST commands](../ha/poll.yaml) use `!secret roofcast_auth`. The file or environment variable on the RoofCast side holds just the token.

The listener binds to `0.0.0.0:8080` inside the container. HTTP carries the token in clear text. **Never run RoofCast with `--network host` or expose this port to the LAN or internet.**

If HA runs directly on the Docker host or uses its host network, publish to loopback with [Docker Engine 28 or newer](https://docs.docker.com/engine/network/port-publishing/#publishing-ports). Older versions could expose loopback ports to other machines on the same network.

```sh
docker network create roofcast
docker run -d --name roofcast --network roofcast --restart unless-stopped \
  -p 127.0.0.1:8124:8080 -v "$PWD/config:/config:ro" -v "$PWD/data:/data" roofcast
docker logs -f roofcast
```

If HA runs on a Docker bridge, put both containers on a dedicated bridge, omit `-p`, and replace `http://127.0.0.1:8124` with `http://roofcast:8080` in both REST commands.

#### How HA updates the sensors

The trigger-based template fetches `GET /forecast` every five minutes. Before the first forecast, HTTP 503 includes `needs_history` to indicate whether recent PV data is missing. After that, HA gets the last complete `forecast.json` with `today` and `tomorrow` (each with `state` and `attributes`). Check `generated_at` for freshness. Polls make no extra weather requests. [Open-Meteo's free API](https://open-meteo.com/en/pricing) needs no key for non-commercial use.

HA sends the full history in batches, oldest first, on first setup, daily at 01:15 UTC and on the `roofcast_refresh` event. Fire it after a long outage or a sensor change. Hourly updates cover the last two days, or the full window when `needs_history` is true (no recent PV data, even with a cached forecast). Lower `batch_days` for many sensors to stay within HA's template size limit.

`POST /statistics` accepts up to 2 MiB of JSON from `recorder.get_statistics` (`period: hour`, `types: [mean]`) for configured IDs only. Use ISO timestamps with offsets, one hour apart, starting on a UTC hour. Missing or null means are skipped. Overlapping batches update matching hours in `statistics.db`.

The template names the entities independently of `publish.today` and `publish.tomorrow`. It uses `today.attributes.daily` (P10, P50 and P90 in kWh by local date) and splits `detailedForecast` by local day to stay within Recorder's attribute limit. At midnight it can use the next two days of a fresh three-day forecast. The full curve remains in the HTTP response. The example requires at least three successful models and a forecast less than an hour old. Adjust the model threshold if you use fewer models.

To adapt [ha/pv_forecast.yaml](../ha/pv_forecast.yaml) for EMHASS, replace `sensor.pv_forecast_today` throughout with `sensor.roofcast_today`. Change `[[src], fallback]` to `[[src, 'sensor.roofcast_tomorrow'], fallback]` so the payload joins both days.

### Home Assistant add-on

On Home Assistant OS, add `https://github.com/JustAnotherPU/roofcast` as an add-on repository (Settings > Add-ons > Add-on store > Repositories), install RoofCast and follow the add-on's Documentation tab. It runs the same schedule as the Docker image above and reaches Home Assistant through the Supervisor, so it needs no token.

## Configuration

Everything is in `roofcast.example.yaml`, with comments. The parts that matter most:

- `location`: your latitude, longitude, altitude and IANA time zone.
- `arrays`: one entry per independently measured input (usually one MPPT). Give azimuth (180 = south, 0 = north), tilt and nameplate kWp, and the HA power sensor(s) for that input in `actual_entity`. If one input has panels facing two ways, list them under `faces`. Orientation matters more than kWp: the level is learned, the geometry is not.
- `since`: for an array added later. Before that date it counts as zero and its data is ignored. Until it has `new_array.level_only_hours` of data it gets a level only, starting from `new_array.start_efficiency`.
- `power_unit`: `W` or `kW`, the unit of your sensors. With a wrong unit, `learn` logs the reason and exits with an error instead of writing a calibration.
- `inverter_ac_limit_kw`: the forecast is clipped to it.
- `curtailment`: battery SoC and grid power sensors, to drop hours where a full battery may have throttled the PV. Set both or neither. The grid sensor must be in W, whatever `power_unit` says, because `export_threshold_w` is compared with it as is.
- `curtailment.clip_limit_kw`: optional, for an array larger than its inverter. Hours where the day-ahead forecast (raw pvlib times `new_array.start_efficiency`) reaches 70 % of this limit or more are left out of learning, and out of `band_coverage`, since a clipped hour shows the inverter's ceiling, not what the roof could do. Without it, those flat tops are learned as lost yield and hazy middays come out low. The hours are picked on the forecast because picking them on the measured value pulls the level down: on a roof that never clips, dropping the top 20 % of hours gave 0.89 against a true 0.90 when picked on the forecast, and 0.79 when picked on the measured value. Some bias is left when the forecast is very noisy, and the filter only catches clipping while the real efficiency stays under about `start_efficiency` / 0.7. The limit applies to the sum of all arrays. On a hybrid that sends PV above the AC rating into the battery, an hour at the AC limit is real production: leave it unset, or set it to the PV-side limit if there is one.
- `compare`: Solcast or Open-Meteo integration sensors to archive and score next to this forecast.
- `home_assistant.url`: the default is `http://homeassistant.local:8123`. A systemd service on a headless host, or a Docker container, may not be able to resolve `.local` names, so an IP address is more reliable. The add-on uses `http://supervisor/core` instead and doesn't need this.
- `models`: two of the defaults only have their own data for Europe. Outside Europe, `knmi_harmonie_arome_europe` returns no data, so it never gets a calibration: the `models` attribute shows it as `no calibration` (`failed` until the first successful `learn`) and the other models still publish. `dmi_seamless` returns the same values as ECMWF IFS there, so the ensemble gets IFS twice, next to `ecmwf_ifs025`. Drop both there.

Direct publishing reads the HA token from the `HA_TOKEN` environment variable. `actual_entity` must be a power sensor (W or kW) with `state_class: measurement`, so that HA keeps long-term statistics for it: learning reads the hourly mean from those statistics. Energy sensors (`state_class: total_increasing`, kWh) do not work, because they have no mean. `learn` then finds no usable hours and exits with an error instead of writing a calibration.

## Home Assistant and EMHASS

Direct publishing creates two sensors (names configurable). For template sensors and their EMHASS setup see [Docker polling](#docker-polling).

- `sensor.pv_forecast_today`: state = P50 kWh today. Attributes: `p10`, `p25`, `p90`, `detailedForecast` (30-min slots for today and the next two days, Solcast keys `period_start`, `pv_estimate`, `pv_estimate10`, `pv_estimate90`, plus `pv_estimate25`, values in kW), `per_array` (hourly P50 per array, adds up to the total), `models_ok`, `models`, `generated_at`, `level_factor`, `knmi`, `band_coverage`, and accuracy stats such as `ensemble_wmape_30d`.

- `sensor.pv_forecast_tomorrow`: state = P50 kWh tomorrow. Attributes: `p10`, `p25`, `p90`, `day_after_tomorrow_p50`, and the common ones (`models_ok`, `models`, `generated_at`, `level_factor`, `knmi` and so on). It has no `detailedForecast`, `per_array` or accuracy stats. Those are only on the today sensor, which covers today plus the next two days.

`band_coverage` says how often the actual fell outside the published day-ahead band over the last 60 days (or `history_days` if shorter): `hours_below_p10_pct`, `hours_above_p90_pct`, `days_below_p10_pct` and `days_above_p90_pct`, with the number of scored `days` and `hours`. It is on both sensors, updated by `learn`, and gives only the counts until 7 days are scored. Hours where the band is clipped flat at the AC limit are not scored. P10 and P90 come from the 5 % and 95 % levels of the daily ratios, so about 5 % of days on each side is the expected result. They are applied to every hour, so expect more hours than days outside the band.

These are state objects written through the REST API. They are not tied to an integration, so they disappear after an HA restart until the next run (at most 15 minutes).

The attributes of `sensor.pv_forecast_today` are about 21 KB with two arrays, above the 16 KB the recorder accepts, so HA logs a warning on every update. Exclude both sensors from the recorder:

```yaml
recorder:
  exclude:
    entities:
      - sensor.pv_forecast_today
      - sensor.pv_forecast_tomorrow
```

`ha/pv_forecast.yaml` is an example package with a switch to choose between this forecast and another one, a freshness sensor (published less than 2 h ago, at least 3 models), and an example REST command for an EMHASS MPC run. It sends the curve as `pv_power_forecast` with a timestamp per slot, so it works with a 15, 30 or 60-min EMHASS time step, plus `pv_power_forecast_p10` (EMHASS 0.18.4 or newer) and `soc_init`. Set the time step, horizon and battery SOC sensor at the top of the payload. EMHASS does not read the sensor by itself: it only sees the forecast through a call like this one. The REST command was tested on EMHASS 0.18.8: POSTed to a live instance at a 15-min step, and run offline at 15, 30 and 60 min.

## Accuracy tracking

Every night `learn` compares each day's actual production with the last forecast issued before 21:00 the day before, for this engine and for any sensors listed under `compare`. The results are in the `quality` table and in the attributes `<provider>_wmape_7d`, `_wmape_30d`, `_bias_7d`, `_bias_30d`.

## Database size

The forecast archive goes into `data_dir/roofcast.db`. With 8 models and a run every 15 minutes, the per-model archive (table `nwp`) grows by about 10 MB a day. `learn` deletes rows older than 35 days except the short-lead ones (up to 1 h ahead), which the outage filter needs for the whole history. Expect roughly 350 MB for the rolling window plus under 1 MB a day for what is kept, including table `out`. These figures are estimates. SQLite does not shrink the file by itself; run `sqlite3 roofcast.db VACUUM` now and then if disk space matters.

## Shadow map (optional)

Trees, chimneys and neighbouring houses take the direct sun at some hours and leave the diffuse light. The shadow map learns, for every sun position seen so far, how much of the direct sun reaches each array. It only needs what RoofCast already uses: your measured production and the archived day-ahead forecasts.

```yaml
shadow_map:
  enabled: true      # learn it every night and score it next to the normal forecast
  publish: false     # true: it may replace the normal forecast, once it has been better
```

Start with `publish: false`. The `shadow_map` attribute of both sensors shows `days`, `map_error_pct` and `normal_error_pct`: the hourly error of the two day-ahead forecasts, both archived the evening before.

With `publish: true` the map takes over after at least 14 scored days, when its error over the last 28 days is at least 3 % below the normal one (32.0 against 33.0, for example). The normal forecast comes back when the map is worse over 28 days, or more than 10 % worse over the last 7. It also comes back when the map is older than 3 days, or can't be read or computed. When the two are about equal, expect a switch now and then.

What to know:

- An array needs 150 usable hours. With fewer it keeps its normal forecast inside the total.
- At a sun position never seen before, the forecast stays the normal one. With 150 days of history that covers most of the day from about March to June in northern Europe.
- Hours at almost nothing while the map expects production (a fault, snow on the panels) are left out, and so are runs of three or more identical values (a stuck sensor, output held at a limit). An array that loses half its output for a few days is not recognised.
- The map replaces the horizon mask in its own forecast. The normal forecast keeps using `horizon.json`.

It was tested on one roof in Belgium, shaded on two sides, by replaying 114 days of day-ahead forecasts. The hourly error went from 28.0 to 26.6 % (95 % interval of the difference: 0.8 to 2.1 points). The comparison is with a replay of the normal method without a horizon mask, on two of the arrays. The same days were used to choose the settings, so expect less. Most of the gain came after 20 October, with the sun low, and a roof with little shade has less to gain. If you try it on yours, your two error figures are welcome in an issue.

## KNMI nowcast (optional)

The Dutch weather service publishes a satellite-based solar irradiance nowcast for the next few hours. Its grid is only useful for roughly the Benelux area. To use it:

1. From the repository: `/opt/roofcast/venv/bin/pip install '.[knmi]'` (needs eccodes).
2. Get a free API key from the KNMI Data Platform and put `KNMI_API_KEY=...` in the env file.
3. Set `knmi.enabled: true` and enable `roofcast-knmi.timer`.

The nowcast is only used when the last measured hour was more than 20 % off the forecast and KNMI corrects in the same direction. That rule came out best in the author's backtest. It only changes the next 1 to 3 hours of the published curve. `roofcast knmi --score` compares forecast, rule and raw KNMI on the archive.

## Limitations

- It needs history. With less than about two weeks of measured production the calibration is rough, and before that it publishes plain pvlib times a starting efficiency, with default uncertainty bands.
- Runs published before the first successful `learn` are archived uncalibrated, and the level factor k reads that archive, so they can pull k toward its bounds for up to 28 days.
- Some thresholds (the minimum daily energy for a usable day, the outage detector) are scaled from the system size and were tuned on one roof.
- A snow day looks like an outage to the filter and is left out of learning and scoring.
- The KNMI nowcast covers the Benelux area only.
- Open-Meteo is free for non-commercial use. Check their terms if your use is commercial.
- No warranty. Do not let it drive anything that can do damage without a sanity check on your side.
