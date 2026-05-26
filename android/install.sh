#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
APP_ID="com.arcuno.cameralink"
APK="$ROOT/build/arcuno-camera-link-debug.apk"

"$ROOT/build.sh"
adb install -r "$APK"
adb shell pm grant "$APP_ID" android.permission.CAMERA >/dev/null 2>&1 || true
printf 'Installed %s\n' "$APP_ID"
