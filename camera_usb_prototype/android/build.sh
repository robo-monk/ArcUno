#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
APP_ID="com.arcuno.cameralink"
BUILD_DIR="$ROOT/build"
MIN_API="26"

find_sdk_root() {
  if [[ -n "${ANDROID_SDK_ROOT:-}" && -d "$ANDROID_SDK_ROOT" ]]; then
    printf '%s\n' "$ANDROID_SDK_ROOT"
    return 0
  fi
  if [[ -n "${ANDROID_HOME:-}" && -d "$ANDROID_HOME" ]]; then
    printf '%s\n' "$ANDROID_HOME"
    return 0
  fi
  if [[ -d "$HOME/Library/Android/sdk" ]]; then
    printf '%s\n' "$HOME/Library/Android/sdk"
    return 0
  fi
  return 1
}

find_sdkmanager() {
  if command -v sdkmanager >/dev/null 2>&1; then
    command -v sdkmanager
    return 0
  fi
  local sdk="${1:-}"
  if [[ -n "$sdk" ]]; then
    for candidate in \
      "$sdk/cmdline-tools/latest/bin/sdkmanager" \
      "$sdk/cmdline-tools/bin/sdkmanager" \
      "$sdk/tools/bin/sdkmanager"; do
      if [[ -x "$candidate" ]]; then
        printf '%s\n' "$candidate"
        return 0
      fi
    done
  fi
  return 1
}

latest_android_platform() {
  local sdk="$1"
  find "$sdk/platforms" -maxdepth 1 -type d -name 'android-*' 2>/dev/null \
    | sed 's#^.*/android-##' \
    | sort -n \
    | tail -n 1
}

latest_build_tools() {
  local sdk="$1"
  find "$sdk/build-tools" -maxdepth 1 -type d 2>/dev/null \
    | sed 's#^.*/##' \
    | sort -t . -k1,1n -k2,2n -k3,3n \
    | tail -n 1
}

SDK_ROOT="$(find_sdk_root || true)"
SDKMANAGER="$(find_sdkmanager "${SDK_ROOT:-}" || true)"

if [[ -z "${SDK_ROOT:-}" ]]; then
  SDK_ROOT="$HOME/Library/Android/sdk"
fi

if [[ ! -f "$SDK_ROOT/platforms/android-36/android.jar" || ! -d "$SDK_ROOT/build-tools" ]]; then
  if [[ -n "$SDKMANAGER" ]]; then
    mkdir -p "$SDK_ROOT"
    set +o pipefail
    yes | "$SDKMANAGER" --sdk_root="$SDK_ROOT" \
      "platforms;android-36" \
      "build-tools;36.0.0" \
      "platform-tools"
    sdkmanager_status="${PIPESTATUS[1]}"
    set -o pipefail
    if [[ "$sdkmanager_status" -ne 0 ]]; then
      echo "sdkmanager failed with status $sdkmanager_status" >&2
      exit "$sdkmanager_status"
    fi
  else
    cat >&2 <<EOF
Android SDK build tools are not installed.

Expected SDK root:
  $SDK_ROOT

Install command-line tools, then rerun:
  brew install --cask android-commandlinetools
  export ANDROID_SDK_ROOT="$SDK_ROOT"
  sdkmanager --sdk_root="$SDK_ROOT" "platforms;android-36" "build-tools;36.0.0" "platform-tools"
EOF
    exit 2
  fi
fi

API_LEVEL="$(latest_android_platform "$SDK_ROOT")"
BUILD_TOOLS_VERSION="$(latest_build_tools "$SDK_ROOT")"

if [[ -z "$API_LEVEL" || -z "$BUILD_TOOLS_VERSION" ]]; then
  echo "Could not locate Android platform/build-tools under $SDK_ROOT" >&2
  exit 2
fi

ANDROID_JAR="$SDK_ROOT/platforms/android-$API_LEVEL/android.jar"
BUILD_TOOLS="$SDK_ROOT/build-tools/$BUILD_TOOLS_VERSION"
AAPT2="$BUILD_TOOLS/aapt2"
D8="$BUILD_TOOLS/d8"
APKSIGNER="$BUILD_TOOLS/apksigner"
ZIPALIGN="$BUILD_TOOLS/zipalign"

for tool in "$AAPT2" "$D8" "$APKSIGNER" "$ZIPALIGN"; do
  if [[ ! -x "$tool" ]]; then
    echo "Missing required Android build tool: $tool" >&2
    exit 2
  fi
done

rm -rf "$BUILD_DIR"
mkdir -p "$BUILD_DIR/classes" "$BUILD_DIR/dex" "$BUILD_DIR/gen"

"$AAPT2" compile --dir "$ROOT/res" -o "$BUILD_DIR/resources.zip"
"$AAPT2" link \
  -o "$BUILD_DIR/app-unsigned.apk" \
  -I "$ANDROID_JAR" \
  --manifest "$ROOT/AndroidManifest.xml" \
  --java "$BUILD_DIR/gen" \
  --min-sdk-version "$MIN_API" \
  --target-sdk-version "$API_LEVEL" \
  "$BUILD_DIR/resources.zip"

(cd "$ROOT" && find src build/gen -name '*.java' | sort > "$BUILD_DIR/sources.list")
(cd "$ROOT" && javac --release 8 \
  -encoding UTF-8 \
  -classpath "$ANDROID_JAR" \
  -d "$BUILD_DIR/classes" \
  @"$BUILD_DIR/sources.list")

(cd "$BUILD_DIR/classes" && find . -name '*.class' | sort > "$BUILD_DIR/classes.list")
(cd "$BUILD_DIR/classes" && "$D8" \
  --min-api "$MIN_API" \
  --output "$BUILD_DIR/dex" \
  @"$BUILD_DIR/classes.list")

cp "$BUILD_DIR/app-unsigned.apk" "$BUILD_DIR/app-with-dex.apk"
(cd "$BUILD_DIR/dex" && zip -q "$BUILD_DIR/app-with-dex.apk" classes.dex)

"$ZIPALIGN" -f 4 "$BUILD_DIR/app-with-dex.apk" "$BUILD_DIR/app-aligned.apk"

KEYSTORE="$ROOT/debug.keystore"
if [[ ! -f "$KEYSTORE" ]]; then
  keytool -genkeypair \
    -keystore "$KEYSTORE" \
    -storepass android \
    -keypass android \
    -alias androiddebugkey \
    -dname "CN=Android Debug,O=Android,C=US" \
    -keyalg RSA \
    -keysize 2048 \
    -validity 10000 >/dev/null
fi

APK="$BUILD_DIR/arcuno-camera-link-debug.apk"
"$APKSIGNER" sign \
  --ks "$KEYSTORE" \
  --ks-pass pass:android \
  --key-pass pass:android \
  --out "$APK" \
  "$BUILD_DIR/app-aligned.apk"
"$APKSIGNER" verify "$APK"

printf 'Built %s\n' "$APK"
printf 'Package %s, compile API %s, build-tools %s\n' "$APP_ID" "$API_LEVEL" "$BUILD_TOOLS_VERSION"
