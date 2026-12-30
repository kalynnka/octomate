#!/bin/bash
set -euo pipefail
unset ELECTRON_RUN_AS_NODE
if [[ "$OSTYPE" != darwin* ]]; then
  exec electron . "$@"
fi

# Keep the dev shell stable while Electron loads the checkout on each launch.
cd "$(dirname "$0")/.."
key=$(shasum -a 256 desktop/{node_modules/electron/dist/version,package.json,package-macos.sh,icon.swift,Octomate.svg} | shasum -a 256 | cut -c 1-12)
bundle="desktop/dist/$key/Octomate.app"
if [[ ! -d "$bundle" ]]; then
  bash desktop/package-macos.sh "$bundle" --dev
fi
exec "$bundle/Contents/MacOS/Octomate" "$PWD/desktop" "$@"
