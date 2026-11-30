# Contributing to Sky Watch

For a reproducible issue, include the Sky Watch version, Python version, operating system, and the command you ran. Describe the expected and observed behavior. For weather or target-window issues, include a time zone and observing date, the provider preset, and a synthetic or approximate site profile. Share log excerpts with your exact coordinates and personal notes removed.

## Run the tests

Use Python 3.12 and install the radar extra to run the full suite from the source checkout.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install '.[radar]'
python -m unittest
skywatch demo --output-dir skywatch-demo
```

The tests use synthetic weather and observation inputs. For changes to weather logic, cover missing or stale inputs as well as a successful response. For site or skyline changes, include a fixture that exercises the affected direction, time zone, or astronomical condition.

## Add a regional provider

Describe the feed's coverage area, data fields and units, availability and update cadence, and what its missing-data markers mean. Include the official source and redistribution terms and a synthetic fixture for tests. Record how the report distinguishes unavailable or stale observations from a usable reading so a provider outage preserves the attended-imaging guidance.
