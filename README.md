# Sky Watch

Sky Watch is a self-hosted command-line planner for astrophotography. It combines weather forecasts with astronomical darkness, Moon position, target tracks, and your local skyline to suggest when and what to image. It can write Markdown reports and charts and compare saved forecasts with your observing notes. It works with any camera or telescope setup.

## Try it

Use Python 3.12 and a virtual environment. Run these commands from a source checkout or an unpacked source archive.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install .
skywatch demo --output-dir skywatch-demo
```

For the [v0.1.0 installer trial](https://github.com/kartikmandar/skywatch/releases/tag/v0.1.0), download the wheel or the source distribution. In your virtual environment, install one of the files with `python -m pip install ./catania_skywatch-0.1.0-py3-none-any.whl` or `python -m pip install ./catania_skywatch-0.1.0.tar.gz`.

The offline demo uses synthetic forecasts for Sydney. It prints a sample evening report and writes `skywatch-demo/report.md` and `skywatch-demo/forecast.png`.

## Plan an evening at your site

```sh
skywatch example-profile > site.local.json
# Edit the example with your own coordinates and time zone.
skywatch report --site site.local.json
skywatch bedtime --site site.local.json
```

Set a site ID, observing hours, and an optional skyline measured clockwise from true north. The [installation guide](INSTALL.md) covers the default config location, archived reports, scheduling, and observing notes.

## Coverage

The global preset uses Open-Meteo forecasts and reports **rain verification unavailable**. Use its windows for attended imaging. The Catania preset also checks regional radar, weather alerts, and nearby observations. Its radar and gauge checks use the optional `radar` install extra. Sky Watch leaves equipment operation to the observer.

The installer trial was tested on macOS ARM64 and in a Debian ARM64 container with Python 3.12. See the [changelog](CHANGELOG.md) for what is included.

## Licence and contributions

Sky Watch's original code and documentation are licensed under [Apache-2.0](LICENSE). The bundled target centres are adapted from OpenNGC under CC BY-SA 4.0. Weather feeds have their own licences and service terms. [Third-party attribution](THIRD_PARTY.md)

Feedback on installation, forecasts, skyline handling, and new regional providers is welcome. [How to contribute](CONTRIBUTING.md)
