# Sky Watch desktop packaging proof

The Tauri window displays the existing Sky Watch dashboard. The bundled Python helper serves it on an available loopback port and uses the same forecast engine and archives as the CLI. This proof includes the forecast-only desktop runtime.

## Build

Use a native Python 3.12 environment for the desired payload architecture and install the Sky Watch `web` extra. Install PyInstaller in the same environment. See the Tauri prerequisites for the target operating system.

```sh
python -m pip install '../[web]' 'pyinstaller==6.22.3'
python python/build_backend.py --source ..
./make-macos-preview.sh
```

Run the commands from `desktop/` in the Sky Watch checkout. The macOS script builds a locally ad-hoc-signed `.dmg` in `macos-preview/`. It preserves PyInstaller’s helper signature so the frozen Python libraries can load.

| Target | Build parameter | Native Python |
| --- | --- | --- |
| macOS Apple silicon | `./make-macos-preview.sh` | arm64 |
| Ubuntu x64 or ARM64 | `--bundles deb` | Same architecture as the Linux target |
| Windows x64 | `--bundles nsis --target x86_64-pc-windows-msvc` | `win-amd64` |

On Linux and Windows, run `npm ci` followed by `npm run tauri -- build --ci` with the build parameters above. Run Windows packaging on an appropriately provisioned MSVC and Windows SDK build runner. When a target differs from the Rust host architecture, install its Rust standard library before bundling. Build the Linux installer against the oldest supported Linux release for that architecture. Add signed Windows and notarized macOS artifacts using the release signing workflow when qualifying public downloads.

[Visual Studio Build Tools terms](https://visualstudio.microsoft.com/license-terms/vs2026-ga-diagnostic-buildtools/) · [Tauri build prerequisites](https://v2.tauri.app/start/prerequisites/) · [PyInstaller build guide](https://pyinstaller.org/en/stable/) · [Tauri Windows installer guidance](https://v2.tauri.app/distribute/windows-installer/)

The manually triggered **Sky Watch desktop preview** GitHub Actions workflow builds macOS ARM64, Ubuntu x64, and Windows x64 preview artifacts. It checks each frozen backend before bundling. Native window and installer checks run separately on the target operating system.

## Verify

Run `python python/smoke_backend.py PATH_TO_STAGED_BACKEND` to check the packaged Python runtime. It covers the startup record, bundled assets, session authorization, offline demo, generated chart, Unicode profile, and graceful shutdown. Then install or copy the final desktop package to an isolated location and launch the app. Confirm that the actual window shows the offline Sydney demo and that closing it stops the helper process.

The desktop app stores its data in its native per-user application data folder. The CLI continues to use its existing configuration and history paths. The executable accepts `--site PATH`, `--profiles-dir DIR`, and `--data-dir DIR` for testing against a separate profile or archive. For a CLI archive, pass the directory that contains `sites/`. Use copies when qualifying upgrades.

## Build inputs

The helper requires Sky Watch's default settings, catalogue and licence, offline Sydney profile, time-zone and certificate data, and the dashboard HTML, CSS, and JavaScript. Keep the forecast-only preview dependencies separate from optional regional radar and FITS import until those capabilities are verified in the final packages.
