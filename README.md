# Sky Watch

Sky Watch is a local planner for astrophotography. It combines weather forecasts with astronomical darkness, Moon position, target tracks, and your local skyline to suggest when and what to image. It can write Markdown reports and charts and compare saved forecasts with your observing notes. It works with any camera or telescope setup.

## Try the browser and CLI beta

Download `catania_skywatch-0.2.0b1-py3-none-any.whl` and run these commands from the download directory with Python 3.12. [v0.2.0b1 release](https://github.com/kartikmandar/skywatch/releases/tag/v0.2.0b1) · [Windows and source installation](INSTALL.md#install)

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install './catania_skywatch-0.2.0b1-py3-none-any.whl[web]'
skywatch web
```

On first launch, the dashboard opens the offline Sydney demo. Add a site with the **Global forecast** preset, run a forecast from **Tonight**, and reopen it in **History**. The same installation provides `skywatch demo --output-dir skywatch-demo` for an offline CLI report and chart. [First forecast and storage](INSTALL.md#open-the-browser-dashboard)

The beta covers attended planning in a local browser and from the CLI, with optional private self-hosting. Native desktop installers and real observatory hardware have separate qualification tracks. [Changelog](CHANGELOG.md) · [Desktop qualification](WEB-DESKTOP-PLAN.md)

## Self-host on your tailnet

Run Sky Watch with Docker Compose and open the same dashboard from your Tailscale-connected devices. The host keeps the site profiles and report history. [Docker and Tailscale setup](SELF-HOST.md)

## Plan an evening at your site

```sh
skywatch example-profile > site.local.json
# Edit the example with your own coordinates and time zone.
skywatch report --site site.local.json
skywatch bedtime --site site.local.json
```

Set a site ID, observing hours, and an optional skyline measured clockwise from true north. The [installation guide](INSTALL.md) covers the default config location, archived reports, scheduling, and observing notes.

The [advanced planning guide](INSTALL.md#advanced-planning) covers N.I.N.A. horizon files, week-ahead windows, custom targets and framing, directional cloud, and a local capture ledger.

## Coverage

The global preset uses Open-Meteo forecasts and reports **rain verification unavailable**. Use its windows for attended imaging. The Catania preset also checks regional radar, weather alerts, and nearby observations. Its radar and gauge checks use the optional `radar` install extra. Sky Watch leaves equipment operation to the observer.

The v0.1.0 CLI installer trial was tested on macOS ARM64 and in a Debian ARM64 container with Python 3.12. [v0.1.0 release](https://github.com/kartikmandar/skywatch/releases/tag/v0.1.0)

## Web and desktop roadmap

The [desktop build guide](desktop/README.md) covers the Tauri shell and frozen Python backend. The [web and desktop build plan](WEB-DESKTOP-PLAN.md) tracks installer qualification on macOS, Windows, and Linux.

## Licence and contributions

Sky Watch's original code and documentation are licensed under [Apache-2.0](LICENSE). The bundled target centres are adapted from OpenNGC under CC BY-SA 4.0. Weather feeds have their own licences and service terms. [Third-party attribution](THIRD_PARTY.md)

Feedback on installation, forecasts, skyline handling, and new regional providers is welcome. [How to contribute](CONTRIBUTING.md)
