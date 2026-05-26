#!/usr/bin/env bash
set -euo pipefail

adb logcat -v time ArcunoCameraLink:D '*:S'
