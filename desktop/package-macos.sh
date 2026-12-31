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
mkdir -p "$(dirname "$out")"
work=$(mktemp -d "$(dirname "$out")/.octomate-build.XXXXXX")
trap 'rm -rf -- "$work"' EXIT
bundle="$work/Octomate.app"
contents="$bundle/Contents"
resources="$contents/Resources"

if [[ "${2:-}" == "--dev" ]]; then
  # Keep default_app.asar so the development binary can run the source tree.
  cp -cR "$electron/Electron.app" "$bundle"
  identifier=com.kalynnka.octomate.dev
else
  identifier=com.kalynnka.octomate
  python=$(uv python find --system --managed-python --resolve-links "${UV_PYTHON:-$(<.python-version)}")
  export UV_PYTHON="$python"
  prefix=${python%/bin/*}
  runtime="$resources/python"
  interpreter="$runtime/bin/python3"

  uv export --locked --no-default-groups --no-editable \
    --output-file "$work/requirements.txt" >/dev/null
  pnpm --dir app build
  uv pip install --python "$python" --prefix "$work/packages" --link-mode copy \
    --refresh-package octomate --refresh-package octomate-cli --refresh-package octomate-protocol \
    --no-deps -r "$work/requirements.txt"

  rsync -a --exclude=default_app.asar --exclude=electron.icns "$electron/Electron.app/" "$bundle/"
  cp "$electron/LICENSE" "$electron/LICENSES.chromium.html" "$resources/"
  mkdir -p "$resources/app/config" "$resources/app/src/styles" "$runtime/bin"
  cp desktop/{main.cjs,local.cjs,username.cjs,setup.html,setup.css,tour.cjs,tour.css,package.json,host.py} desktop/Octomate*.svg "$resources/app/"
  cp app/src/styles/{lonetrail,motion}.css "$resources/app/src/styles/"
  cp desktop/config/auth.yaml "$resources/app/config/"
  # Build only the local SBX base image on demand, using the shipped dependency locks.
  rsync -aR --exclude=__pycache__ --exclude=.venv --exclude=node_modules \
    pyproject.toml .dockerignore images/sandbox/{Dockerfile,package*.json,pyproject.toml,uv.lock} \
    cli/{LICENSE,README.md,pyproject.toml,octomate_cli} protocol/{LICENSE,README.md,pyproject.toml,octomate_protocol} "$resources/"
  cp -R desktop/skills "$resources/app/"
  cp -R app/dist "$resources/app/"
  cp "$python" "$interpreter"
  rsync -a --exclude=site-packages --exclude=__pycache__ --exclude=ensurepip "$prefix/lib/" "$runtime/lib/"
  rsync -a --exclude=.lock --exclude=direct_url.json "$work/packages/lib/" "$runtime/lib/"

  # Run pip from its wheel without installing it into the app.
  cp "$prefix"/lib/python*/ensurepip/_bundled/pip-*.whl "$runtime/pip.whl"
  "$interpreter" -I -B "$runtime/pip.whl/pip" --version
  "$interpreter" -I -B desktop/requirements.py "$resources/app"
  plutil -remove ElectronAsarIntegrity "$contents/Info.plist"
fi

mkdir "$work/Octomate.iconset"
swift desktop/icon.swift desktop/Octomate.svg "$work/Octomate.iconset"
# Local builds reuse the bundle version. Give changed artwork a fresh cache key.
iconutil -c icns -o "$work/Octomate.icns" "$work/Octomate.iconset"
icon="Octomate-$(shasum -a 256 "$work/Octomate.icns" | cut -c 1-12).icns"
mv "$work/Octomate.icns" "$resources/$icon"

mv "$contents/MacOS/Electron" "$contents/MacOS/Octomate"
plist="$contents/Info.plist"
plutil -replace CFBundleIdentifier -string "$identifier" "$plist"
for key in CFBundleExecutable CFBundleName CFBundleDisplayName; do
  plutil -replace "$key" -string Octomate "$plist"
done
plutil -replace CFBundleIconFile -string "$icon" "$plist"
version=$(node -p 'require("./desktop/package.json").version')
version=${version%%-*}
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
