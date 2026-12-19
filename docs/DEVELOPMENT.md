# Development

Back to the [README](../README.md). How to run RoofCast is in the [guide](GUIDE.md).

## Tests

```sh
pip install -e '.[test]'
pytest
```

The tests run offline (network access fails them).

The [DWD fixture](../tests/fixtures/dwd_nicosia.json) is a [recorded Open-Meteo response](https://satellite-api.open-meteo.com/v1/archive?latitude=35.17&longitude=33.38&hourly=shortwave_radiation,shortwave_radiation_clear_sky&models=dwd_sis_europe_africa_v4&temporal_resolution=native&start_date=2026-12-19&end_date=2026-12-19&timezone=UTC) for central Nicosia. It preserves the trailing nulls seen at fetch time. Data from [Open-Meteo and DWD](https://open-meteo.com/en/docs/satellite-radiation-api) under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

CI ([`.github/workflows/tests.yml`](../.github/workflows/tests.yml)) runs on Python 3.11 and 3.12: it installs `.[test]`, checks the example config with `roofcast -c roofcast.example.yaml check`, runs the self-test `roofcast test`, then `python -m pytest -q`.

## Layout

| Path | What it holds |
| --- | --- |
| `src/roofcast/` | The engine and the `roofcast` command (`cli.py`, `config.py`, `engine.py`, `ha.py`, `horizon.py`, `knmi.py`, `dwd.py`, `nowcast.py`) |
| `tests/` | The offline test suite |
| `roofcast.example.yaml` | The example config, with comments |
| `deploy/systemd/` | The `roofcast-run`, `roofcast-learn`, `roofcast-knmi` and `roofcast-dwd` services and timers, and `roofcast.env.example` |
| `deploy/docker/scheduler.py` | Container entry point: the schedule of the systemd timers, without systemd |
| `Dockerfile` | The Docker image (`--build-arg EXTRAS=knmi` for the nowcast) |
| `addon/` | The Home Assistant add-on (`config.yaml`, `DOCS.md`, its own `Dockerfile` and `run.sh`) |
| `repository.yaml` | Makes this repository an add-on repository |
| `ha/pv_forecast.yaml` | Example Home Assistant package (forecast switch, freshness sensor, EMHASS REST command) |

The optional extras in `pyproject.toml` are `knmi` (eccodes) and `test` (pytest).
