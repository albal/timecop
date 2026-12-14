#!/bin/sh
# Builds dist/timecop-synology.zip for Synology Container Manager (see synology/INSTALL.md).
set -e
cd "$(dirname "$0")"
[ -f config.yaml ] || { echo "config.yaml missing: copy config.example.yaml first" >&2; exit 1; }
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
mkdir -p "$stage/timecop/data" dist
cp Dockerfile requirements.txt timecop.py config.yaml synology/docker-compose.yml synology/INSTALL.md "$stage/timecop/"
touch "$stage/timecop/data/.keep"
rm -f dist/timecop-synology.zip
(cd "$stage" && zip -qr - timecop) > dist/timecop-synology.zip
echo "Created dist/timecop-synology.zip"
