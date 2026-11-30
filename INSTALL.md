# Install and run Sky Watch

Sky Watch is a command-line planner for astrophotography. It combines darkness, Moon and target geometry, the site's skyline, and weather forecasts to find possible imaging windows. Forecast-only profiles report when rain verification is unavailable and are intended for attended sessions.

## Install

Use Python 3.12 and a virtual environment on macOS or Linux. Run these commands from the unpacked source folder.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install .
skywatch --help
```

For a local wheel, use `python -m pip install ./path-to-wheel.whl` in the same kind of environment. The base install supports forecast-only sites. If using the Catania radar and gauge feeds, install the `radar` extra with `python -m pip install '.[radar]'` from the source folder.

On minimal Debian 12 ARM64, the radar extra also needs the system package `libexpat1`. The base install was tested on macOS ARM64 and in a Debian ARM64 container with Python 3.12. Raspberry Pi hardware still needs a test. [Debian libexpat1 package](https://packages.debian.org/bookworm/libexpat1)

## Try the offline demo

```sh
skywatch demo --output-dir ./skywatch-demo
```

The demo replays synthetic weather at the Sydney example site. It prints a Markdown report and saves a report and chart in the output directory. You should see an attended imaging window, southern targets, and **Rain verification unavailable**.

## Set up your site

```sh
skywatch_config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/skywatch"
mkdir -p "$skywatch_config_dir"
(set -C; skywatch example-profile > "$skywatch_config_dir/site.json")
```

Use a new output file if you already have a profile. Edit the example's display name, `site_id`, signed decimal latitude and longitude, and IANA time zone. Leave `schema_version` at 1. Use the `global` forecast preset outside Catania. Remove the example skyline or replace it with measured `[azimuth, altitude]` pairs in degrees, with azimuth measured clockwise from true north. You can also set local `setup` and `retrieve` times in 24-hour `HH:MM` format.

```sh
skywatch report
skywatch bedtime
skywatch observe --session skipped --rain unknown
skywatch review --days 2
```

`--site PATH` selects a profile for one run. Pass it after the command. `--data-dir DIR` replaces the archive root for that run. Use the same profile and archive flags for reports, observations and reviews. A forecast request sends your configured coordinates to the provider. The local archive includes the effective site configuration and observation notes, so review any files you intend to share.

The default profile is `$XDG_CONFIG_HOME/skywatch/site.json`, with `~/.config/skywatch/site.json` as the fallback. Reports live under `$XDG_DATA_HOME/skywatch/sites/<site_id>/`, or `~/.local/share/skywatch/sites/<site_id>/` if that variable is unset. Look there for `latest-report.md`, `latest-bedtime.md`, and the dated Markdown, JSON and PNG files. The forecast-only preset has no local feeds for `collect`. You can still add your own observations with `observe`.

## Schedule and keep your archive

Use your machine's scheduler to call the absolute path to the virtual environment's `skywatch` executable. For example, a crontab on a machine whose scheduler already uses the site's time zone could contain this line, with the three paths replaced.

```cron
0 17 * * * /absolute/venv/bin/skywatch report --site /absolute/site.json --data-dir /absolute/skywatch-data
```

The profile controls report times and observing dates. The scheduler controls when the process runs. Test the same command manually first, and check the timestamp on the resulting report.

Back up the profile and data directory together. Before upgrading, make a copy of the archive and run `review` against the copy with the new version. To restore, copy the saved profile and data directory back or pass their new locations with `--site` and `--data-dir`. Keep the site's ID the same so the CLI finds its existing history.

The legacy source launcher keeps using its existing archive directly. To try that archive with the installed command, create an explicit Catania profile and copy the contents of the old `reports/` directory into `<data-dir>/sites/<site_id>/`. Pass that profile and data root to `review` first so the working archive stays available.

## Attribution

Target centers are adapted from OpenNGC under CC BY-SA 4.0. The installed catalogue includes its attribution and source revision. Weather data and service terms are documented separately from the software packaging. [OpenNGC](https://github.com/mattiaverga/OpenNGC) · [Open-Meteo terms](https://open-meteo.com/en/terms) · [Provider attribution](THIRD_PARTY.md)
