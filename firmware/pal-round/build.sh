#!/usr/bin/env bash
# Build (and optionally flash) the PAL Round firmware inside Espressif's
# ESP-IDF container, so the host needs nothing but podman/docker.
#   ./build.sh                 build
#   ./build.sh flash [PORT]    build + flash + (no monitor)
#   ./build.sh menuconfig
# Board: PAL_BOARD=175c (default, ESP32-S3-Touch-AMOLED-1.75C) or PAL_BOARD=185b
# (ESP32-S3-Touch-LCD-1.85B); each board builds in its own dir with its own sdkconfig.
set -euo pipefail
cd "$(dirname "$0")"
IMG=${IDF_IMAGE:-docker.io/espressif/idf:v5.5.2}
ENGINE=$(command -v podman || command -v docker)
args=(run --rm -v "$PWD":/project:Z -w /project -e HOME=/tmp -v pal-round-idf-cache:/tmp/.cache)
cmd=${1:-build}
BOARD=${PAL_BOARD:-175c}
args+=(-e PAL_BOARD="$BOARD")
idf=(idf.py)
if [ "$BOARD" = "185b" ]; then
  idf+=(-B build-185b -DSDKCONFIG=sdkconfig.185b
        "-DSDKCONFIG_DEFAULTS=sdkconfig.defaults;sdkconfig.defaults.185b")
elif [ "$BOARD" != "175c" ]; then
  echo "unknown PAL_BOARD=$BOARD (175c | 185b)" >&2; exit 2
fi
case "$cmd" in
  flash)
    port=${2:-/dev/ttyACM0}
    args+=(--device "$port" --group-add keep-groups)
    exec "$ENGINE" "${args[@]}" "$IMG" "${idf[@]}" -p "$port" -b 921600 flash ;;
  menuconfig)
    exec "$ENGINE" "${args[@]}" -it "$IMG" "${idf[@]}" menuconfig ;;
  *)
    exec "$ENGINE" "${args[@]}" "$IMG" "${idf[@]}" "$cmd" ;;
esac
