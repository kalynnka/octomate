#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."

# Build a local app for the current Mac with the installed Electron distribution.
out="${1:-dist/Octomate.app}"
if [[ -e "$out" ]]; then
  echo "Output already exists: $out" >&2
  exit 1
fi
electron=desktop/node_modules/electron/dist
python=$(uv python find --system --managed-python 3.14)
prefix=$("$python" -I -c 'import sys; print(sys.base_prefix)')
mkdir -p "$(dirname "$out")"
work=$(mktemp -d "$(dirname "$out")/.octomate-build.XXXXXX")
trap 'rm -rf -- "$work"' EXIT
bundle="$work/Octomate.app"
contents="$bundle/Contents"
resources="$contents/Resources"
runtime="$resources/python"

pnpm --dir app build
uv export --locked --no-default-groups --no-editable --extra codex --extra claude \
  --output-file "$work/requirements.txt" >/dev/null
uv pip install --python "$python" --target "$work/packages" --link-mode copy \
  --no-deps -r "$work/requirements.txt"

rsync -a --exclude=default_app.asar --exclude=electron.icns "$electron/Electron.app/" "$bundle/"
cp "$electron/LICENSE" "$electron/LICENSES.chromium.html" "$resources/"
mkdir "$work/Octomate.iconset"
swift desktop/icon.swift desktop/Octomate.svg "$work/Octomate.iconset"
# Local builds reuse the bundle version. Give changed artwork a fresh cache key.
icon="Octomate-$(shasum -a 256 desktop/Octomate.svg | cut -c 1-12).icns"
iconutil -c icns -o "$resources/$icon" "$work/Octomate.iconset"
mkdir -p "$resources/app/config" "$runtime/bin"
cp desktop/{main.cjs,local.cjs,username.cjs,package.json,host.py} "$resources/app/"
cp desktop/config/auth.yaml "$resources/app/config/"
cp -R app/dist "$resources/app/"
cp "$prefix/bin/python3.14" "$runtime/bin/"
rsync -a --exclude=site-packages --exclude=__pycache__ "$prefix/lib/" "$runtime/lib/"
rsync -a --exclude=/bin --exclude=/include --exclude=.lock --exclude=direct_url.json \
  "$work/packages/" "$runtime/lib/python3.14/site-packages/"

# Read the shipped migration graph once, before signing the bundle.
"$runtime/bin/python3.14" -I -B -c '
from pathlib import Path
import sys
from alembic.script import ScriptDirectory

head, = ScriptDirectory(sys.argv[1]).get_heads()
Path(sys.argv[2]).write_text(head)
' "$runtime/lib/python3.14/site-packages/octomate/migrations" "$resources/app/schema-head"

mv "$contents/MacOS/Electron" "$contents/MacOS/Octomate"
plist="$contents/Info.plist"
plutil -remove ElectronAsarIntegrity "$plist"
plutil -replace CFBundleIdentifier -string com.kalynnka.octomate "$plist"
for key in CFBundleExecutable CFBundleName CFBundleDisplayName; do
  plutil -replace "$key" -string Octomate "$plist"
done
plutil -replace CFBundleIconFile -string "$icon" "$plist"
version=$(node -p 'require("./desktop/package.json").version')
plutil -replace CFBundleShortVersionString -string "$version" "$plist"
plutil -replace CFBundleVersion -string "$version" "$plist"

# Sign only the Electron shell and its helpers. Keep vendor binaries intact.
for component in "$contents"/Frameworks/*.{framework,app} "$bundle"; do
  codesign --force --sign - "$component"
done
codesign --verify --deep --strict "$bundle"
touch "$bundle"
mv "$bundle" "$out"
echo "$out"
