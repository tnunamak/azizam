#!/bin/bash
# Installs the packages from the files kept by the last run on the same machine image; without them it downloads.
# On 29 and 30 December 2026 the nearest package server gave some machines 0.1 MB/s, and 66 MB hit every time limit.
set -euo pipefail
packages=(bubblewrap ffmpeg iproute2 strace)
kept=~/.cache/system-tools
fetched=/var/cache/apt/archives
apt=(sudo apt-get -yq --no-install-recommends -o Acquire::Retries=2 -o Acquire::http::Timeout=15)

works() { for tool in bwrap ffmpeg ip strace; do command -v "$tool" >/dev/null || return 1; done; }

# Only the download may be cut off: it goes on where it stopped, and a half-done installation would not.
download() { timeout -k 5 "$1" "${apt[@]}" update && timeout -k 5 "$1" "${apt[@]}" --download-only install "${packages[@]}"; }

mkdir -p "$kept"
if compgen -G "$kept/*.deb" >/dev/null && sudo dpkg -i "$kept"/*.deb && works; then
  echo "installed from the kept files"
  exit 0
fi

rm -f "$kept"/*.deb
sudo dpkg --configure -a
if ! download 75; then
  echo "::warning::the nearest package server is slow or down; asking the next one"
  sudo sed -i '/azure/d' /etc/apt/apt-mirrors.txt
  download 240
fi
compgen -G "$fetched/*.deb" >/dev/null && cp "$fetched"/*.deb "$kept"/ || true   # none when the machine has them all
"${apt[@]}" --no-download install "${packages[@]}"
works
