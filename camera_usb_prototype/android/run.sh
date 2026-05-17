#!/usr/bin/env bash
set -euo pipefail

APP_ID="com.arcuno.cameralink"
PORT="${1:-27183}"
JPEG_QUALITY="${2:-88}"
CAMERA_MODE="${3:-ultrawide}"

adb reverse "tcp:$PORT" "tcp:$PORT"
adb shell am force-stop "$APP_ID"
adb shell am start -n "$APP_ID/.MainActivity" \
  --ei port "$PORT" \
  --ei jpeg_quality "$JPEG_QUALITY" \
  --es camera_mode "$CAMERA_MODE"
