# Development

Back to the [README](../README.md). How to run RoofCast is in the [guide](GUIDE.md).

## Tests

```sh
pip install -e '.[test]'
pytest
```

The tests run offline (network access fails them).

CI ([`.github/workflows/tests.yml`](../.github/workflows/tests.yml)) runs on Python 3.11 and 3.12: it installs `.[test]`, checks the example config with `roofcast -c roofcast.example.yaml check`, runs the self-test `roofcast test`, then `python -m pytest -q`.

## Layout

| Path | What it holds |
| --- | --- |
| `src/roofcast/` | The engine and the `roofcast` command (`cli.py`, `config.py`, `engine.py`, `ha.py`, `horizon.py`, `shadowmap.py`, `knmi.py`) |
| `src/roofcast/poll.py` | HTTP listener, hourly statistics store and forecast snapshots for Docker polling |
| `tests/` | The offline test suite |
| `roofcast.example.yaml` | The example config, with comments |
| `deploy/systemd/` | The `roofcast-run`, `roofcast-learn` and `roofcast-knmi` services and timers, and `roofcast.env.example` |
| `deploy/docker/scheduler.py` | Container entry point: the schedule of the systemd timers, without systemd |
| `Dockerfile` | The Docker image (`--build-arg EXTRAS=knmi` for the nowcast) |
| `addon/` | The Home Assistant add-on (`config.yaml`, `DOCS.md`, its own `Dockerfile` and `run.sh`) |
| `repository.yaml` | Makes this repository an add-on repository |
| `ha/poll.yaml` | Home Assistant REST commands and trigger-based template sensors for polling |
| `ha/pv_forecast.yaml` | Example Home Assistant package (forecast switch, freshness sensor, EMHASS REST command) |

The optional extras in `pyproject.toml` are `knmi` (eccodes) and `test` (pytest and Jinja2).
