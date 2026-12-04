# Install and run Sky Watch

Sky Watch is a local planner for astrophotography. It combines darkness, Moon and target geometry, the site's skyline, and weather forecasts to find possible imaging windows. Forecast-only profiles report when rain verification is unavailable and are intended for attended sessions.

## Install

Download `catania_skywatch-0.2.0b1-py3-none-any.whl`. Use Python 3.12 and run these commands from the directory containing the wheel. The `web` extra installs the dashboard alongside the CLI. [v0.2.0b1 release](https://github.com/kartikmandar/skywatch/releases/tag/v0.2.0b1)

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install './catania_skywatch-0.2.0b1-py3-none-any.whl[web]'
skywatch --help
```

On Windows, run the following in PowerShell from the download directory.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install '.\catania_skywatch-0.2.0b1-py3-none-any.whl[web]'
.\.venv\Scripts\skywatch.exe --help
```

From a checkout or unpacked source distribution, run `python -m pip install '.[web]'` in the source directory. Use `python -m pip install .` there for forecast-only CLI use. For the Catania radar and gauge feeds, add `radar` to the extras, for example `python -m pip install './catania_skywatch-0.2.0b1-py3-none-any.whl[web,radar]'`.

On minimal Debian 12 ARM64, the radar extra also needs the system package `libexpat1`. Raspberry Pi hardware still needs a test. [Debian libexpat1 package](https://packages.debian.org/bookworm/libexpat1)

## Try the offline demo

```sh
skywatch demo --output-dir ./skywatch-demo
```

The demo replays synthetic weather at the Sydney example site. It prints a Markdown report and saves a report and chart in the output directory. You should see an attended imaging window, southern targets, and **Rain verification unavailable**.

## Open the browser dashboard

After installing the `web` extra, open the local dashboard.

```sh
skywatch web
```

On Windows, use `.\.venv\Scripts\skywatch.exe web` in PowerShell. Open the printed local link if the browser did not open. To start without opening a browser, use `skywatch web --no-browser`. Keep the terminal running while you use the dashboard and press Ctrl+C in that terminal to stop it. The launch link includes a temporary local session code, so keep it private.

1. Select **Sydney demo** in the site picker to explore a report without making a forecast request.
2. Open **Sites → New site**. Enter the site name, a short site ID such as `back-garden`, signed latitude and longitude, and an IANA time zone such as `Europe/Rome`. Choose **Global forecast** and select **Save site**. You can also import a version 1 profile.
3. Open **Tonight** and select **Refresh forecast**. A live forecast sends the site's coordinates to its configured providers. The Global preset shows **Rain verification unavailable** and is for attended imaging.
4. Open **History** to reopen the completed report. Use **Review** to record observations manually, including for Global sites.

Dashboard profiles are saved in the `profiles` subdirectory of the normal config directory. Set `--profiles-dir DIR` to use a different directory. To open an installed profile with an existing archive, use `skywatch web --site PATH --data-dir DIR`. The dashboard uses the same `sites/<site_id>/` archive layout as the installed CLI. For a legacy source archive, follow the archive-copy steps below. Editing an imported or explicitly loaded profile saves a dashboard copy. To use that copy with the CLI, pass its file with `--site`.

Tonight shows the imaging window and the equipment decision. Open **Target details** for an altitude and Moon track for a saved window. A report that was run with camera geometry also offers field of view and a link to a DSS framing preview. Edit the numeric skyline, optional ceiling, or camera geometry under **Sites**. In **Imaging rig**, save named presets for that site and set the camera position angle in degrees east of north. Run a fresh forecast after changing those settings so new reports use them.

On a supported phone over HTTPS, open **Sites → Skyline → Trace with phone**. Stand at the telescope position, hold the phone in portrait, and calibrate by aiming at a landmark with a known true bearing. Aim along the back of the phone and add points along the skyline. Review the numeric points and use **Preview** before saving the site. Tracing uses motion and compass readings in the browser. Physical compass accuracy depends on the phone and nearby metal. [Orientation standard](https://www.w3.org/TR/orientation-event/)

**Check another target** accepts a catalogue name or ID, or `Name,RA,Dec[,TYPE]` for a custom J2000 target. It uses the report’s saved weather and skyline. Open **Filter by target** in **Week** to compare and export windows for that target. Choose an optional reminder under **Calendar options** before downloading, then import the file into a calendar app that supports iCalendar alarms. The CLI equivalent is `skywatch week --target 'M 42' --target-only --calendar windows.ics --calendar-reminder 30`. **History** opens completed reports with their original site settings.

**Review** shows cloud forecast skill by lead time and capture progress through the selected night. Airport and satellite checks use separate samples and describe nearby conditions. In **Capture progress**, set a target/filter goal, log usable frames, or import exposure metadata from single-image XISF files. With the optional `fits` extra installed, you can import FITS primary headers. Each batch accepts up to 32 light frames. The server receives XISF exposure fields or FITS primary headers. Open **Draft capture plan** below a saved forecast to see remaining goals that fit its future windows and download an attended plan CSV. [PixInsight XISF format](https://gitlab.com/pixinsight/PCL/-/blob/master/include/pcl/XISF.h)

Open **Hourly weather** to compare the saved cloud forecast with GEM Global and ARPEGE World, or request seeing and transparency for the remaining window. Both comparison models are delivered through Open-Meteo. The target track can request clouds along that target’s line of sight. [GEM](https://open-meteo.com/en/docs/gem-api) · [ARPEGE](https://open-meteo.com/en/docs/meteofrance-api)

The beta covers attended planning in the browser and CLI. A private Tailscale deployment can share the dashboard with your own devices. Native installers and real observatory hardware are being qualified separately. [Private Tailscale setup](SELF-HOST.md) · [Desktop build plan](WEB-DESKTOP-PLAN.md) · [Hardware-free observatory rehearsal](SELF-HOST.md#rehearse-observatory-automation-before-hardware-arrives)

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

## Advanced planning

These commands use `site.local.json` as the profile. Use the same `--data-dir` on all commands if you keep an archive outside the default location.

### Measure and check your skyline

The `.hrz` format uses one azimuth and altitude pair per line. A phone tracer can export one, or an existing N.I.N.A. site may already have it. Run the import command and copy the resulting `skyline` list into the site profile. The preview shows the effective limits for this profile.

```sh
skywatch horizon import terrace.hrz
skywatch horizon preview --site site.local.json terrace.svg
skywatch horizon export --site site.local.json terrace-roundtrip.hrz
```

Measure from the optics' position. Give different observing spots separate site IDs. In the native JSON profile, `skyline_margin_deg` adds clearance above the measured lower skyline and defaults to zero. `skyline_ceiling` accepts its own azimuth and altitude pairs for eaves and other overhead obstructions. Sky Watch checks targets at five-minute intervals. The `.hrz` export carries the measured lower skyline. Keep the profile to retain the margin, ceiling, and general minimum altitude. [N.I.N.A. horizon format](https://nighttime-imaging.eu/docs/master/site/tabs/options/general.html#custom-horizon) · [Phone horizon tracer](https://quietsky.co.uk/horizon)

### Compare nights and refresh the plan

```sh
skywatch week --site site.local.json --target M42 --calendar candidate-windows.ics
skywatch week --site site.local.json --days 3 --twilight nautical
skywatch report --site site.local.json
skywatch bedtime --site site.local.json
```

The week view uses three global models and the two rain ensembles. It labels incomplete hours and model disagreement and preserves the site's cloud quorum. Nautical twilight applies to this planning view only. The optional calendar contains candidate imaging windows that can be imported into a calendar app. The bedtime refresh compares available afternoon and current estimates for the same site, and uses the common remaining exposure for the rain comparison.

### Use a custom target and camera geometry

```sh
skywatch report --site site.local.json --coordinates 'Custom field,05:35:17,-05:23:28,emission'
skywatch frame --site site.local.json --target M42 --position-angle 35 --mosaic 2 1 --preview
```

The coordinates describe a fixed J2000 target. Decimal RA and Dec are in degrees. Sexagesimal RA uses hours. Set `rig` in the site profile or pass `frame --rig PATH` with a separate JSON file. Rig geometry uses `focal_length_mm`, `sensor_width_mm`, `sensor_height_mm`, and optional `pixel_size_um`. The output gives angular coverage and central pixel scale. A mosaic reports its approximate footprint with configurable overlap. The optional credited preview is a link to a survey cutout. [CDS HiPS2FITS](https://alasky.cds.unistra.fr/hips-image-services/hips2fits)

### Inspect optional weather evidence

```sh
skywatch report --site site.local.json --target M42 --directional-cloud --sky-quality
skywatch cloud-skill --site site.local.json --days 14
```

Directional cloud is an opt-in pilot for one target. It samples model grid cells along the target's path at representative layer heights, uses `observer_elevation_m` (default zero), and labels overhead fallback and unknown values. Sky quality shows available 7Timer seeing and extinction and CAMS aerosol data separately. These advisories leave the rain estimates, weather windows and exposure decision based on the primary forecast and checks. The cloud skill report uses the local archive to compare model and consensus cloud decisions on matched hours. Airport and satellite evidence are displayed separately, with coverage and lead-time bands.

### Track captured time and draft a session

```sh
skywatch capture goal --site site.local.json --target M42 --filter dual-band --minutes 120 --sub-seconds 10 --overhead-seconds 2
skywatch capture log --site site.local.json --night YYYY-MM-DD --target M42 --filter dual-band --count 30 --sub-seconds 10
skywatch capture progress --site site.local.json
skywatch plan --site site.local.json --night YYYY-MM-DD --meridian-guard-minutes 15 --csv capture-plan.csv
```

Use the local observing date of a saved afternoon or bedtime report. The planner uses the report's site settings, remaining per-filter goals, suitable target windows, whole exposures, setup and per-frame overhead, and the optional buffer around upper transit. Archive a fresh report after changing site constraints. Use `--replay` for a historical rehearsal. The plan is a proposal for attended imaging and can be saved as CSV.

Both `capture goal` and `capture log` accept `--coordinates` in place of `--target`. Once saved, a custom target can be selected by name in the ledger.

To count the FITS light frames you kept, install the `fits` extra with `python -m pip install '.[fits]'` from the source folder. Run `skywatch capture import-fits --site site.local.json --night YYYY-MM-DD FILE...`. The importer checks primary headers for light-frame classification, exposure time and `DATE-OBS`. The latter must fall between local noon on the selected date and noon the next day. You can override the target or filter when needed. Importing the same frame headers again skips duplicates. The ledger lives in the site's archive.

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
