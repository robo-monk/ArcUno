# Arcuno Camera Link (Android)

Dependency-free Java Camera2 app that streams full-resolution JPEGs to the host
receiver over a USB-backed `adb reverse` TCP tunnel.

## Build And Install

From this directory:

```bash
./install.sh
```

The build script uses the command-line Android SDK directly. It expects or
installs:

- `platforms;android-36`
- `build-tools;36.0.0`
- `platform-tools`

If `sdkmanager` is not on PATH, install command-line tools first:

```bash
brew install --cask android-commandlinetools
export ANDROID_SDK_ROOT="$HOME/Library/Android/sdk"
sdkmanager --sdk_root="$ANDROID_SDK_ROOT" \
  "platforms;android-36" "build-tools;36.0.0" "platform-tools"
```

## Run

```bash
./run.sh                       # default port 27183, JPEG quality 88, main/logical back camera
./run.sh 27183 88 ultrawide    # ultra-wide physical camera
```

`run.sh` runs `adb reverse tcp:$PORT tcp:$PORT` and launches the app with the
chosen port, JPEG quality, and camera mode. The app auto-starts capture when it
has camera permission; `install.sh` grants that permission via adb.

Logs:

```bash
./logcat.sh
```

## Protocol

The app connects to `127.0.0.1:27183` on the device; `adb reverse` forwards that
to the host process. Each frame is sent as:

```text
4 bytes   magic: ARC1
8 bytes   sequence number, unsigned big-endian
8 bytes   Android sensor timestamp ns, unsigned big-endian
8 bytes   Android app receive timestamp ns, unsigned big-endian
4 bytes   width, unsigned big-endian
4 bytes   height, unsigned big-endian
4 bytes   JPEG byte length, unsigned big-endian
N bytes   JPEG payload
```

## Notes

The Pixel 7a exposed `4624 x 3472` as the largest logical/main back-camera JPEG
stream, and its ultra-wide physical camera exposed `4208 x 3120`. By default,
the app uses the logical/main back camera. In `ultrawide` mode, the app opens
the logical back camera and binds the JPEG and preview outputs to the
shortest-focal-length physical camera.

Capture is intentionally simple: a small YUV preview stream stays active for
AE/AF, full-resolution JPEGs are captured one at a time, each is copied out of
`ImageReader`, then only the latest queued frame is kept for the socket sender.
If the receiver cannot keep up, older unsent frames are dropped to keep the live
display close to real time.
