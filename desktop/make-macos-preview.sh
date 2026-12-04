#!/usr/bin/env bash
set -euo pipefail

bundle_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
cd "$bundle_root"

if [[ "$(uname -s)" != Darwin || "$(uname -m)" != arm64 ]]; then
    printf '%s\n' 'The local preview recipe runs on macOS ARM64.' >&2
    exit 1
fi

frozen_engine="$bundle_root/src-tauri/binaries/skywatch-backend-aarch64-apple-darwin"
test -x "$frozen_engine"
codesign --verify --strict "$frozen_engine"

npm ci --ignore-scripts --no-audit --no-fund
npm run tauri -- build --bundles app --ci

app="$bundle_root/src-tauri/target/release/bundle/macos/Sky Watch.app"
installed_engine="$app/Contents/MacOS/skywatch-backend"

# Preserve the freeze-time ad-hoc signature. Tauri's default hardened
# runtime signing of the one-file helper can block its embedded Python dylibs.
cp -p "$frozen_engine" "$installed_engine"
codesign --force --sign - "$app"
cmp "$frozen_engine" "$installed_engine"
codesign --verify --deep --strict "$app"
"$installed_engine" --help > /dev/null

version="$(node -p "require('./package.json').version")"
artifact="Sky Watch_${version}_aarch64.dmg"
staging="$(mktemp -d "$bundle_root/.macos-stage.XXXXXX")"
trap 'rm -rf -- "$staging"' EXIT

mkdir "$staging/image"
ditto "$app" "$staging/image/Sky Watch.app"
ln -s /Applications "$staging/image/Applications"
hdiutil create -quiet -fs HFS+ -volname "Sky Watch" -format UDZO \
    -srcfolder "$staging/image" "$staging/$artifact"
hdiutil verify "$staging/$artifact"

mkdir -p "$bundle_root/macos-preview"
mv "$staging/$artifact" "$bundle_root/macos-preview/$artifact"
shasum -a 256 "$bundle_root/macos-preview/$artifact"
