# Sky Watch web and desktop build plan

**Status · Browser and desktop packaging code integrated · 2 December 2026**

Build one local-first dashboard that observers can open in a browser or install as a desktop app for macOS, Windows, and Linux. A first-time user should be able to open the offline demo, enter their observing site, see when they could image a target, and return later to review the saved forecast. The CLI remains a supported entry point for scripts, scheduled reports, and headless hosts.

## Release sequence

| Milestone | Deliverable | Acceptance |
| --- | --- | --- |
| 0. Shared service and Windows baseline | Extract reusable site validation, forecast evaluation, and archive operations from the CLI. Add Windows x64 CI and fix platform-specific file handling. | Current CLI commands and deterministic replays produce equivalent decisions and outputs. A Windows install runs the offline demo, writes a valid calendar, and reads an archive under a path with spaces and non-ASCII characters. |
| 1. Browser preview | Add `skywatch web` and the local dashboard. Ship the offline demo, site and skyline setup, tonight and bedtime reports, week view, and report history. | A clean wheel installation runs the demo offline. A new user can configure a site, request a forecast, interpret rain verification, download a calendar, and find the completed report after restarting. |
| 2. Desktop packaging proof | Bundle the browser preview as a desktop app on each reference platform. Start this after milestone 1 has a working launch and offline demo. | The installed app starts and stops its bundled backend and runs the demo on clean systems without a separate Python install. Record the installer prerequisites and native dependency results per platform. |
| 3. Complete the dashboard | Add target selection and framing, observation entry and review, capture goals and progress, session planning, and optional evidence views. | An observer can plan a target, log the session, and review the forecast and capture progress entirely in the dashboard. The matching CLI commands can read the same profile and archive. |
| 4. Public desktop preview | Publish installers for the three reference platforms, a support matrix, installation and upgrade guides, checksums, and attribution. Keep wheel and source downloads available. | Every listed package passes clean installation, first run, upgrade, and uninstall. At least one new user follows the public instructions and completes the demo and site setup. |

The development checkout contains the shared forecast service and `skywatch web`. Use [the browser setup guide](INSTALL.md#open-the-browser-dashboard) to try it. The packaging code for milestone 2 is in [the desktop build directory](desktop/README.md). Platform qualification is in progress. The public v0.1.0 CLI preview is the upgrade baseline. [Changelog](CHANGELOG.md) · [Current installation guide](INSTALL.md)

The browser wheel was exercised on macOS ARM64, Ubuntu 26.04 ARM64, and Windows 11 ARM64 with x64 Python. Chromium checks on macOS covered desktop and narrow viewports.

The local macOS ARM64 disk image passed installation-from-image, native Sydney chart rendering and backend shutdown on macOS 27.2.1. The Linux ARM64 Debian package passed installation, native Sydney chart rendering and backend shutdown on Ubuntu 26.04.1. The manual desktop preview workflow targets macOS ARM64, Ubuntu x64 and Windows x64 for the reference-platform packages below.

The frozen Windows x64 backend passed offline chart rendering, Unicode profile storage and graceful shutdown under emulation on Windows 11 ARM64. The NSIS installer and native Windows window remain pending on a Windows build runner with MSVC and the Windows SDK. The local macOS image uses ad-hoc signing.

## Dashboard workflows

| Screen | Browser preview | Complete dashboard |
| --- | --- | --- |
| **Site setup** | Create or import a versioned site profile. Edit or trace the lower skyline with calibrated phone sensors. Set a ceiling, clearance, rig presets, and camera angles. Import or export a `.hrz` skyline and preview the effective mask. | Qualify tracing on physical phones and add an editor for more observing thresholds. |
| **Tonight** | Inspect suggested or custom target windows and framing from a saved forecast. Request cloud comparisons, optical weather, or directional clouds. Hosted users can opt into live rain and onsite alerts for a saved exposure. | Qualify phone push delivery and support alerts based on a changing imaging plan. |
| **Week** | Compare seven observing nights, including nights without darkness or with incomplete coverage. Filter for one target and export weather or target windows as `.ics` with optional reminders. | Save comparisons and target preferences across sessions. |
| **History and Review** | Reopen completed runs. Record firsthand observations and open archived cloud skill by lead time. | Add time-specific firsthand reports, longer-term verification against baselines, and links between a capture session and the forecast that guided it. |
| **Targets and capture** | Inspect archived geometry, set capture goals, log usable frames or import FITS and XISF metadata, read integration by filter, and export an attended plan from a selected forecast. | Add an interactive mosaic editor and instrument-specific exports. |

### Research feature dependencies

- **Forecast comparison and alerts.** Cloud comparison exposes separate operational models via Open-Meteo. Extend timestamped verification and compare against simple baselines before weighting models by local performance. Calendar exports support reminders. Hosted Web Push monitors a user-selected exposure with deduplication and expiry. Qualify delivery on installed phone apps.
- **Horizon and framing.** Phone tracing calibrates to a known true bearing and adds editable lower skyline points. Qualify iPhone and Android compass accuracy at the telescope. Compare the measured skyline with terrain separately. Add a survey view and mosaic editing. Planetary and event views need explicit observing modes and ephemeris data.
- **Capture and instrument handoff.** Browser FITS and XISF imports share the CLI capture ledger and deduplication. Qualify producer metadata and exports for N.I.N.A., ASIAIR, and Seestar individually. Keep link-sharing and third-party uploads visible to the observer.
- **Observatory automation.** Sky Watch has continuous read-only Alpaca polling, a SafetyMonitor endpoint, a latest-frame camera view, and a preflight for expected gate states. The hardware-free rehearsal checks the actual weather gate over loopback and exercises park and close interlocks in a virtual enclosure. Connect the actual sensors and camera and qualify clients against the monitor. The local observatory controller owns park confirmation, enclosure movement, limit switches, obstruction checks and fault recovery. Qualify the roof sensor and park signal with that controller before testing movement. [Hardware-free rehearsal](SELF-HOST.md#rehearse-observatory-automation-before-hardware-arrives) · [ASCOM interface definitions](https://www.ascom-standards.org/newdocs/index.html)

Make Tonight usable on a small screen and with a keyboard. Pair the chart with a readable table. Put the observing date, time zone, and last update beside the result they qualify. Distinguish the partial current forecast hour from future full hours. Show unknown, stale, unavailable, uncovered, and wet evidence explicitly where applicable. Keep observed weather, future forecasts, and optional advisories legible as separate inputs. A forecast-only site must still show **Rain verification unavailable** and retain attended-imaging guidance. Catania's bedtime flow must expose both the manual checks and ability to retrieve, with conservative defaults for each.

The built-in demo uses the synthetic Sydney fixture, loads without a network call, and stores any demo outputs apart from the user's sites. Live forecasts start when the user requests one. Explain in site setup that live providers receive the selected coordinates.

## Application design

```mermaid
flowchart LR
    CLI[Sky Watch CLI and scheduled runs] --> Service[Shared Python service]
    Browser[Browser] --> Web[Local web server]
    Desktop[Desktop app window] --> Web
    Web --> Service
    Service --> Engine[Weather, astronomy and target planning]
    Service --> Storage[Local profiles and per-site archives]
```

### Shared engine and storage

- Extract site and path resolution, forecast orchestration and evaluation, and completed-run reads from `skywatch_app/cli.py`. Use `make_report` and its structured assessment as the starting point. Keep forecast math, decision rules, source coverage, and time-zone handling in the Python engine. Build Markdown and dashboard views from shared results. Reuse `weekly`, `horizons`, `framing`, `history`, and `capture` through callable operations as each workflow is added.
- Keep profile schema 1 and existing archive formats readable. Use UTC for elapsed times, data matching, and stable timestamps. Carry the profile's IANA zone and local observing-night date through the service. Represent absent data and a completed run with no eligible window as distinct states.
- Honor explicit profile and data paths. Preserve existing CLI XDG paths and the source launcher's `reports/` layout. Use native per-user app directories on fresh desktop installs. Offer to use an existing installed archive or import a copy into the desktop location, with the paths shown before writing. Document a shared-directory setup for app and CLI users. Keep each site's stable ID, reports, and capture ledger together.
- Fix Windows portability in the shared store. Use explicit UTF-8 for text formats, close same-directory temporary files before atomic replacement, and write calendar bytes with exact CRLF separators. Preserve a previous completed report when backend work fails. Write dated report assets before publishing a completed-run reference. Make incomplete runs invisible in history and tolerate a scheduled CLI run publishing alongside the UI.

### Browser API and background work

- Add an optional `web` extra with FastAPI, Uvicorn, and bundled HTML, CSS, and lightweight JavaScript. Reuse templates and server-side validation for forms and give interactive views compact JSON responses. Serve all required interface assets locally. The CLI-only install keeps its current dependency footprint. [FastAPI templates](https://fastapi.tiangolo.com/advanced/templates/)
- Keep a small versioned local HTTP contract for profiles, forecast requests and job status, results, history, and named exports. Return stable IDs, UTC timestamps, source freshness and coverage, decision reasons, and field-level validation errors. The service validates commands and the browser presents their results. Raw archived provider payloads stay outside the API responses.
- Run blocking provider requests in bounded background jobs. Allow one active forecast job per site and coalesce repeated clicks. Take a snapshot of the site settings when a job starts. Keep the last complete report visible with its original timestamp while a job is queued, refreshing, or failed. Reuse the provider timeouts and bound global concurrency, including chart rendering. Test interrupted refresh and restart against an existing archive.
- Bind the personal app to `127.0.0.1` with an OS-assigned port. Use a per-launch local session established by the launcher. Validate the expected Host and Origin, authenticate requests for local data, and require session and origin checks for writes. Parse uploaded profiles and horizon files with size limits. Use site and artifact IDs for downloads, resolve only known artifacts beneath the selected site's archive, and render user notes as text.

### Desktop startup

Use Tauri as the desktop shell and a PyInstaller bundle for the local Python backend. Resolve target-specific packages in CI, start the backend on launch, wait for readiness before opening the dashboard, surface startup errors, and shut it down when the app exits. Reopening the app should show the user's existing sites and history. Ship the CLI wheel with the same service for installs that open in a system browser. [Tauri sidecars](https://v2.tauri.app/develop/sidecar/) · [PyInstaller manual](https://pyinstaller.org/en/stable/)

## Platform targets and packaging

These are the initial test targets. List exact tested OS releases, architectures, and optional capabilities alongside each public download.

| Platform | First target | Package and qualification |
| --- | --- | --- |
| macOS | Apple silicon, using macOS 15 as the initial baseline | `.dmg` with an app bundle. Test the final Developer ID-signed and notarized artifact on a clean machine. Add Intel only after building and testing it separately. |
| Windows | Windows 11 x64 | Installer `.exe`. Test standard-user install, the desktop webview prerequisite, and the signed final artifact. Validate Windows on ARM separately before listing support. |
| Linux | Ubuntu 24.04 x64 reference desktop | `.deb` as the first package. Qualify an AppImage as a portable option and list the distributions actually tested. Test Linux ARM64 and Raspberry Pi as headless wheel targets before promising an ARM desktop bundle. |

Build each backend bundle on its target platform and architecture. Include Python, Ephem, CA and time-zone data, charts and fonts, the catalogue and its licence, demo fixtures, and interface assets. Radar uses native Rasterio/GDAL components and FITS import uses Astropy. Test each optional capability in the final frozen build before enabling it in that installer. Show availability in the app and document the wheel with extras as a supported path where it has passed testing. Test Linux system-library and webview requirements on the actual reference desktop. Check macOS signing and notarization and Windows signing early enough to identify account or credential dependencies before public release. [Tauri distribution formats](https://v2.tauri.app/distribute/) · [macOS signing](https://v2.tauri.app/distribute/sign/macos/) · [Windows signing](https://v2.tauri.app/distribute/sign/windows/)

## Verification and release checklist

| Layer | Scenarios to run |
| --- | --- |
| **Engine and archive parity** | Sydney demo, Catania clear and veto cases, global missing radar, late bedtime refresh and partial-hour labeling, target obstruction at north crossing, polar summer and winter, DST changes, fractional offsets and date line. Verify CLI/UI decisions from the same clock, profile, and provider inputs. Read a copy of the old source archive and a v0.1.0 install archive. |
| **API and browser** | First run offline, valid and invalid site setup, skyline import and export, two sites sharing a data root, tonight and week, bedtime checks, slow and failed providers, duplicate refresh, restart, calendar bytes, and access confined to the active site's archive. Test keyboard operation and a narrow viewport. Run the full browser suite on one CI platform and a launch-and-demo smoke test through every desktop artifact. |
| **Clean install and upgrade** | Verify in a user account without Sky Watch, a source checkout, or Python installed. Launch offline, set up a site, generate a report, upgrade with existing profiles and history, and uninstall while keeping user data. Verify Unicode and spaced paths, resource loading, signed package launch, and availability messaging for unsupported extras. |
| **Live providers and data** | Keep routine CI deterministic and offline. Before release, run live forecast smoke tests with public or synthetic test profiles for the global and Catania presets where the required adapters are installed. Record timestamp, result, and expected degradation for unavailable feeds. |
| **Public artifacts** | Build from a reviewed tagged revision. Extend the existing distribution inspection to check bundled files and logs for private coordinates, local profiles, real reports, credentials, and developer paths. Verify notices for original Apache-2.0 code, the CC BY-SA 4.0 OpenNGC extract, runtime dependencies, and weather data. Generate checksums from the final signed downloads. Publish supported versions, upgrade and backup steps, and the offline demo instructions. |

[Public offline test workflow](https://github.com/kartikmandar/skywatch/blob/main/.github/workflows/test.yml) · [Forecast replays](test_replays.py) · [Distribution inspection](tools/check_distributions.py) · [Third-party notices](THIRD_PARTY.md)

## Scheduling and the rooftop site

Hosted sites can schedule an afternoon forecast and morning weather collection in their own time zone from the site editor. Use **Review** to compare the previous night and record firsthand observations. The CLI and archive sync tool also support existing host schedulers. The [Docker and Tailscale setup](SELF-HOST.md) provides authenticated HTTPS access on a shared host. Qualify a physical Raspberry Pi separately. Sky Watch supplies planning and telemetry context to the mount and observatory controllers, which own the physical sequence.

## First implementation slice

1. Record the working-tree baseline and capture deterministic CLI outputs for Sydney, Catania, and an existing archive.
2. Extract site validation and structured report orchestration with an injectable clock and provider inputs. Keep CLI flags, output, and archive paths compatible.
3. Fix shared file writes, add Windows x64 test coverage, and verify offline demo and calendar export from installed wheels.
4. Add `skywatch web` and connect the offline demo to the same service, then add site setup, live refresh, and the week view.
