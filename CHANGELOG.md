# Sky Watch changelog

## 0.2.0b1 · 4 December 2026

Public beta for attended planning in the local browser and CLI, with optional private Tailscale self-hosting. Native desktop installers and real observatory hardware remain separate qualification tracks. [Installation guide](INSTALL.md)

- Disable FastAPI's built-in HTTP telemetry for the dashboard, avoiding a startup request failure with current OpenTelemetry installs.
- Added a V3 twin-shutter option to the observatory rehearsal for mid-slew rain, shutter faults, and loss of link or power.
- Added a repeatable Windows N.I.N.A. simulator setup and weather-fault rehearsal over a guest-local Alpaca relay.
- Added a profile-free observatory rehearsal for Alpaca weather failures and virtual mount and roof interlocks.
- Alpaca polling holds weather permission when either input device is disconnected or its connection state is unavailable.
- Hosted sites can opt into live phone alerts for one saved exposure, based on fresh onsite weather or nearby Catania surface-rain detections.
- Phone horizon tracing adds editable lower-skyline points after calibration against a known true bearing.
- Review imports exposure metadata from XISF light frames into the same capture ledger as FITS.
- Observatory preflight verifies expected Alpaca gate states and can check that an outgoing SafetyMonitor agrees with the local gate.
- Week can forecast one selected target and export its observing windows with optional calendar reminders.
- The dashboard can compare GEM Global and ARPEGE cloud forecasts and request seeing, transparency, aerosol, and target-direction cloud advisories.
- Review can set capture goals, log usable frames with retry protection, import FITS primary headers, and display the latest onsite all-sky image.
- Site profiles can save named rig presets and camera position angles for target framing.
- The observatory gate can continuously poll Alpaca telemetry and serve a standalone read-only Alpaca SafetyMonitor on an explicitly chosen interface.
- Simplified the dashboard around the imaging window, the equipment decision, and optional forecast detail.
- Sites can edit the skyline and clearance, set a ceiling, and save camera geometry for framing.
- Saved target windows can show altitude, skyline and Moon tracks, plus a survey framing link when the report has camera geometry.
- Review can compare archived cloud forecasts by lead time against airport and satellite evidence.
- Saved forecasts can check another catalogue or custom J2000 target without running a new forecast.
- Review can read capture progress, and a saved report can draft an attended capture plan with CSV export.
- The live Bedtime card shows radar expiry and changes to the afternoon imaging window.
- Onsite observatory telemetry and read-only Alpaca polling can feed a separate weather permission check for automation.
- Hosted Catania sites can collect overnight weather on a morning schedule. Review shows the comparison and accepts firsthand observations, including manual entries for Global sites.
- Hosted sites can run an automatic daily forecast in the site’s time zone and save it directly to History.
- Hosted Sky Watch selects a sole saved site by default and can sync completed reports from an existing CLI schedule.
- Added a Docker Compose deployment and Tailscale Serve access for a shared dashboard with persistent site profiles and report history.
- Added the desktop packaging preview, which opens the dashboard in a native window using a bundled Python backend.
- Added `skywatch web`, a local browser preview with an offline demo, site and skyline setup, tonight and bedtime reports, seven-night forecasts, calendar export, and report history.
- Shared forecast execution with the CLI and added Windows x64 CI, UTF-8 archive reads, and portable file replacement.
- Added N.I.N.A. horizon import and export, skyline previews, and optional clearance and ceiling settings.
- Added week-ahead planning and calendar export, plus same-night forecast comparisons in the bedtime report.
- Added custom fixed targets, rig geometry, and framing with optional survey preview links.
- Added optional directional clouds, seeing, extinction and aerosol forecasts, and an offline cloud skill report.
- Added a local capture ledger, optional FITS header ingestion, and attended session plans from archived forecast windows.

## 0.1.0 · 30 November 2026

- Added versioned site profiles, isolated site archives, and a forecast-only preset with explicit rain verification status.
- Added azimuth-dependent skylines, southern targets, and support for nights with continuous or absent astronomical darkness.
- Added an installable CLI, an offline Sydney demo, and optional radar dependencies.
- Preserved the Catania source commands and archive format. Added offline tests for its forecast and bedtime rules and for the installed planner.
