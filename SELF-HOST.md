# Self-host Sky Watch over Tailscale

Run one Sky Watch server on an always-on computer and open it in a browser from your phone, tablet, or laptop. Devices use your private tailnet to reach the same profiles, forecasts, skyline files, and report history. Each installation owns its own data and access rules. For single-computer use, the beta also runs in a local browser. [Local installation](INSTALL.md)

## Set up the host

Install Docker with Compose and sign the host into Tailscale. Sign your client devices into the same tailnet and check that MagicDNS and HTTPS are available. Choose an unused Tailscale HTTPS port. The examples below use `8444` for Sky Watch and `8791` for the Docker port on the host. [Docker](https://docs.docker.com/compose/) · [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve)

Find your host’s full `*.ts.net` name and the exact Tailscale login name of the person who should have access. Set these values in the shell from the unpacked beta source distribution or checkout. The origin includes the HTTPS port unless it is `443`. Set `SKYWATCH_PORT` as well if `8791` is occupied. [v0.2.0b1 release](https://github.com/kartikmandar/skywatch/releases/tag/v0.2.0b1)

```sh
export SKYWATCH_ORIGIN='https://your-host.your-tailnet.ts.net:8444'
export SKYWATCH_TAILSCALE_USERS='you@example.com'
docker compose up --build --wait -d
```

Compose publishes port `8791` on host loopback only. On the host, create the private HTTPS route and check its status.

```sh
tailscale serve status
tailscale serve --bg --https=8444 http://127.0.0.1:8791
tailscale serve status
```

Open the printed HTTPS URL from a Tailscale-connected device. The home computer, NAS, or VM running the container and Tailscale needs to remain powered on and reachable. Each person’s installation can use their own tailnet, hostname, and ports. [Tailscale Serve commands](https://tailscale.com/docs/reference/tailscale-cli/serve)

## Access and weather data

Sky Watch matches the HTTPS origin and the exact Tailscale login supplied by the host’s Serve proxy. The Docker endpoint stays on host loopback because that proxy provides the identity header. Keep the port mapping on `127.0.0.1` and use **Serve** for the tailnet route. Tailscale network access rules still apply. An authorized login can use every profile and report in the instance. Use a comma-separated list only for people who should share that access. Client devices must provide a Tailscale user identity, which tagged devices do not send. [Tailscale identity headers](https://tailscale.com/docs/features/tailscale-serve#identity-headers)

A fresh dashboard with a single saved site opens that site automatically. You can choose the offline Sydney demo in the site picker. Add a site or import your profile from **Sites**. Live requests send the selected site's coordinates to its configured weather providers. The default container build includes Catania radar, FITS header import, and Web Push support. Global profiles still display when rain verification is unavailable. Use `SKYWATCH_BUILD_EXTRAS=web` when building a forecast-only image.

## Keep profiles and history

The `data` Compose volume holds profiles under `/data/profiles` and report archives under `/data/sites`. Rebuilding and recreating the app keeps the volume. Reuse the same Compose project name and settings when updating. Back up the volume before changing it, using a stopped container so the copy agrees with its latest writes. Restore a backup into a separate volume first and check that Sky Watch can read the profiles and reports. [Docker volume backup and restore](https://docs.docker.com/engine/storage/volumes/#back-up-restore-or-migrate-data-volumes)

The browser launcher and desktop app keep their own local data. To use one history from multiple devices, open the hosted URL on each device. An existing site can be imported from its JSON profile. To migrate its history, copy the existing per-site archive into the server volume under `/data/sites/<site_id>/` with the app stopped. Preserve the site ID and keep a backup of the source archive. [Existing archive layout](INSTALL.md#schedule-and-keep-your-archive)

## Run the forecast and morning review on the server

Open **Sites** in the hosted dashboard and edit your site. Set **Daily forecast** in the site’s IANA time zone for either preset. Sites using **Catania local sources** can also set **Morning review** for automatic overnight weather collection. The corresponding profile fields are `daily_report_at` and `morning_review_at` in `HH:MM` format. Clear a time to disable its schedule.

The server writes the afternoon forecast and chart to **History**. At the morning time for a Catania site, it collects available nearby weather for the previous observing night. Open **Review** to see how that weather compared with the forecast and save what you observed. Global sites can request forecasts manually from **Tonight** and record firsthand observations manually in **Review**. Leave an observation field blank if it is unknown.

If the server starts later in the same local day, it can catch up on a due forecast or morning collection. A completed afternoon report from the scheduled time or later satisfies that day’s forecast. Usable morning data already collected on the site’s local date satisfies the morning collection.

## Get live weather alerts on your phone

On iPhone or iPad, use Safari to add the dashboard to the Home Screen, then open it from its icon. Open **Live weather alerts** on a current Tonight or Bedtime report. Tap **Set up alerts on this device**, then **Allow and start alerts**. A site can send to one device for its selected exposure. Starting from another device replaces that destination. Use **Stop alerts** to end it early. The selection expires at the forecast’s retrieval time. [WebKit](https://webkit.org/blog/13878/)

The server checks fresh onsite telemetry for rain or an explicit controller hold. It can notify when an established onsite weather signal drops. A Catania site also checks for surface rain near the observing site while an alert is armed. The notification stays generic on the lock screen. Open the dashboard to see the reason. Keep the installation’s push key store with its data volume when moving hosts. [DPC SRI radar](https://dpc-radar.readthedocs.io/it/latest/platform.html)

## Copy scheduled reports into hosted History

Add the site profile to the hosted dashboard. On the Docker host, have your existing scheduler run the following command after the forecast finishes. Use the actual local archive directory, site ID, and container name.

```sh
python3 tools/sync_hosted_reports.py --source /path/to/reports --site-id catania --container sky-watch-skywatch-1
```

The command copies completed dated reports and their charts. It also picks up completed reports missed by an earlier sync. Reruns reuse identical files and report any conflicting file. Reload Tonight or refresh History on devices that already have the dashboard open.

## Use onsite weather in an observatory controller

The beta includes read-only weather integrations and hardware-free rehearsals. Qualify real sensors, the mount, and enclosure interlocks separately on a supervised bench before relying on them for equipment operation.

Have the onsite sensor bridge publish fresh measurements against the same profile and data directory that the dashboard uses. Each record includes `schema_version` set to `1`, `site_id`, the actual ISO 8601 observation time in `observed_utc`, `rain` set to `dry`, `wet` or `unknown`, and the independent onsite `controller_safe` decision as `true`, `false` or `null`. Optional `mount_state` and `roof_state` are shown in Review.

```sh
skywatch observatory ingest --site site.local.json --data-dir skywatch-data < telemetry.json
skywatch observatory gate --site site.local.json --data-dir skywatch-data
```

The gate prints JSON. Exit status `0` permits imaging under the weather check. Exit `1` holds imaging when the latest sample is missing, invalid, at least 60 seconds old, wet, or lacks an affirmative onsite controller signal. Exit `2` means a command or input error. A controller can treat any nonzero exit as a hold. Poll it as part of the controller's existing cycle. The mount and roof controller is responsible for park confirmation, physical interlocks and motion. Sky Watch forecasts and saved bedtime verdicts never supply this weather permission. [ASCOM SafetyMonitor interface](https://www.ascom-standards.org/alpyca/alpaca.safetymonitor.html)

For Alpaca devices, the bridge can publish and evaluate one observation in a single call. Substitute the actual local origins and device numbers in the controller’s polling command.

```sh
skywatch observatory poll-alpaca --site site.local.json --data-dir skywatch-data \
  --safety-url http://weather-controller.local:11111 --safety-device 0 \
  --conditions-url http://rain-station.local:11111 --conditions-device 0
```

An affirmative result needs `Connected=true` from both devices, a matching `IsSafe` response and timestamped `DeviceState`, plus fresh `RainRate` and `TimeSinceLastUpdate` from the weather station. Missing or older driver fields hold the gate. A permitting result expires no later than 60 seconds after the older measurement. The poll makes read-only device requests and uses the same JSON and exit status as `gate`. [SafetyMonitor DeviceState](https://ascom-standards.org/newdocs/safetymonitor.html#SafetyMonitor.DeviceState) · [ObservingConditions interface](https://ascom-standards.org/newdocs/observingconditions.html)

To keep polling, run `watch-alpaca` with the same site, archive and device arguments. Use one telemetry writer per site.

```sh
skywatch observatory watch-alpaca --site site.local.json --data-dir skywatch-data \
  --safety-url http://weather-controller.local:11111 \
  --conditions-url http://rain-station.local:11111 --interval-seconds 10
```

The watcher emits one JSON line per cycle and publishes a hold on startup, recoverable polling errors, and graceful shutdown. A forced stop leaves permission bounded by the most recent measurement's expiry. Run the watcher where it can reach the onsite devices and write the shared archive.

For a client that reads an Alpaca SafetyMonitor, start the standalone server against the same profile and archive.

```sh
skywatch observatory serve-alpaca --site site.local.json --data-dir skywatch-data --port 11111
```

The server binds to loopback by default and exposes device `0` with API v1 and the SafetyMonitor V3 read endpoints. Configure the client with the explicit address. Use `--device-id` with a stable UUID if the client remembers the device across restarts. The read-only subset requires a client that can connect by address and read the device without connection writes. Use `--bind` with a specific private interface only when a second machine needs access. [ASCOM Alpaca API reference](https://ascom-standards.org/AlpacaDeveloper/ASCOMAlpacaAPIReference.html)

Home Assistant can display the hold state with a REST binary sensor. Replace the example address with the monitor’s private address. For weather gating, require the explicit `off` state. A timeout becomes `unavailable`.

```yaml
rest:
  - resource: http://192.168.1.20:11111/api/v1/safetymonitor/0/issafe
    scan_interval: 10
    timeout: 3
    binary_sensor:
      - name: Roof weather hold
        device_class: safety
        value_template: >-
          {{ not (value_json is mapping and value_json.ErrorNumber | default(-1) == 0
                  and value_json.Value is sameas true) }}
```

[Home Assistant RESTful integration](https://www.home-assistant.io/integrations/rest/) · [Safety device class](https://www.home-assistant.io/integrations/binary_sensor/)

## Rehearse observatory automation before hardware arrives

Run the rehearsal from any directory. It needs no site profile or credentials.

```sh
skywatch observatory rehearse
```

The command prints JSON with a `passed` flag and results for `weather` and `enclosure`. Exit status 0 means every rehearsal passed. Exit status 1 means at least one result differed from its expected outcome.

- **Weather** runs simulated input devices on ephemeral loopback ports. It exercises the real Alpaca reader, temporary telemetry archive, weather gate, and outgoing SafetyMonitor. Verify that wet, unsafe, disconnected, and expired inputs produce a hold and that fresh affirmative evidence restores the weather permit.
- **Enclosure** uses virtual time and simulated equipment. Its first scenario follows the outgoing SafetyMonitor from dry to rain to recovered. A weather hold requests a park, closure waits for confirmed stationary park and independent clearance, and lost interlocks or timeouts latch a fault. After manual acknowledgement or a return to dry weather, the simulation leaves the roof closed once closure is confirmed.

Commissioning starts with the actual devices and relay indicators on a supervised bench. Verify park and clearance independently, obstruction and travel limits, the emergency stop, and safe behavior when the host, network, or controller power is lost before testing powered movement. The local controller owns the physical interlocks and motion. [ASCOM Telescope Park](https://ascom-standards.org/newdocs/telescope.html#Telescope.Park) · [ASCOM Dome CloseShutter](https://ascom-standards.org/newdocs/dome.html#Dome.CloseShutter)

### Rehearse the V3 twin shutters

```sh
skywatch observatory rehearse --v3
```

The V3 drill feeds the same dry, rain, and recovery readings from the loopback SafetyMonitor into a virtual twin-shutter dome. It asks for an imaging hold and exercises closure at the current heading while the telescope is slewing, with fresh clearance for every telescope pose. The simulated first shutter must confirm its closed position before the second starts. The trace reports both shutters' positions and checks their separate closure and seating evidence.

The drill exercises jams, missing or contradictory feedback, and loss of link or power. A confirmed local link loss can request closure with valid interlocks and available qualified power. A blocked or incomplete closure is reported as a fault. The trace records a pending stop while the control path is unavailable and issues it when control returns. Fault recovery requires a fresh manual acknowledgement and leaves confirmed shutters closed.

The shutter order, timeouts, clearance confirmations, and reserve power states are rehearsal fixtures. Physical qualification includes measuring the telescope envelope, checking clearance through the full range of motion, and verifying both shutter channels and reserve-powered closure on a supervised bench.

### Run the N.I.N.A. simulator in Windows

Use N.I.N.A. 3.2 and Python 3 on the Windows guest. Install the Sky Watch project on the Mac and run the host commands from the source directory. The examples use the addresses on a Parallels Shared network. Substitute the host and guest IPv4 addresses for your network.

1. Start a dedicated Sky Watch listener with synthetic dry readings. Keep this terminal open. The listener accepts connections from the selected guest, and the archive lives in the new temporary directory.

   ```sh
   rehearsal_dir="$(mktemp -d)"
   printf '%s\n' "$rehearsal_dir"
   python3 -m tools.nina_weather_rehearsal --state-dir "$rehearsal_dir" set dry
   python3 -m tools.nina_weather_rehearsal --state-dir "$rehearsal_dir" serve --bind 10.211.55.2 --guest-peer 10.211.55.3
   ```

2. Copy `tools/nina_alpaca_relay.py`, `tools/nina_windows_setup.py`, and `tools/nina_simulator_sequence.json` into one directory on Windows. From that directory, start the relay in PowerShell and keep it open. It handles N.I.N.A.'s connection handshake locally and reads the actual Sky Watch safety state on the host.

   ```powershell
   py -3 .\nina_alpaca_relay.py --guest-address 10.211.55.3 --upstream http://10.211.55.2:14711
   ```

3. Close N.I.N.A. if it's open. In a second Windows PowerShell, create the dedicated **Sky Watch N.I.N.A. Rehearsal** profile and start the simulator sequence. The profile uses N.I.N.A.'s built-in camera simulator and saves images in its own rehearsal directory.

   ```powershell
   py -3 .\nina_windows_setup.py --alpaca-endpoint http://127.0.0.1:14712 --launch
   ```

4. Once N.I.N.A. starts a 60-second exposure, use a second Mac terminal to issue one fault. Set `rehearsal_dir` to the path printed in step 1 before issuing each command.

   | Fault | Host command after exposure starts | Sky Watch behavior |
   | --- | --- | --- |
   | Rain | `python3 -m tools.nina_weather_rehearsal --state-dir "$rehearsal_dir" set rain` | A wet reading holds the gate. |
   | Stale readings | `python3 -m tools.nina_weather_rehearsal --state-dir "$rehearsal_dir" set stale` | The last dry reading expires within five seconds. |
   | Lost connection | `python3 -m tools.nina_weather_rehearsal --state-dir "$rehearsal_dir" set off` | The Mac closes the rehearsal listener. |

5. Check the latest log under `%LOCALAPPDATA%\NINA\Logs` for `Starting Exposure`, `Unsafe conditions detected`, and `Cancelled` on the same `TakeExposure` item. Confirm the sequence ends before another exposure starts. Use `set dry` to restore the rehearsal listener before starting the next run. After a Windows reboot, start the relay again and repeat the same launch command. Stop both rehearsal processes with Ctrl+C when finished.

## Check an Alpaca setup

Use the read-only preflight to compare the live devices, the local weather gate, and an optional outgoing SafetyMonitor.

```sh
skywatch observatory preflight-alpaca --site site.local.json --data-dir skywatch-data \
  --safety-url http://weather-controller.local:11111 \
  --conditions-url http://rain-station.local:11111 \
  --monitor-url http://127.0.0.1:11111 --expect ready
```

In a test archive or device simulator, repeat with `rain`, `controller-unsafe`, `disconnected`, and `stale-telemetry` as the expected case. The stale test requires an expired dry/safe sample in the test archive while the live test inputs remain fresh. Disconnection requires the device to report `Connected=false`. Exit status 0 confirms the expected case. Read the weather gate or SafetyMonitor for current weather permission. [ASCOM interfaces](https://ascom-standards.org/newdocs/index.html)

## Publish a site camera image

From the local camera bridge, publish the latest JPEG with its actual capture timestamp.

```sh
skywatch allsky ingest --site site.local.json --data-dir skywatch-data \
  --captured-utc "$captured_utc" /path/to/latest.jpg
```

**Review → All-sky camera** serves the latest image through the dashboard’s existing session. The site stores one JPEG up to 8 MiB and 12 megapixels, strips source metadata, and marks the image old after 15 minutes. Image age and capture time describe the camera evidence. The onsite weather gate uses its rain and controller inputs.

## Pause the service

To pause the container and remove only the Sky Watch route, use the same ports and Compose project name you used to start it.

```sh
tailscale serve --https=8444 off
docker compose stop
```
