# Arcuno Camera USB Prototype

This folder contains a native Java Camera2 Android app and a Python receiver for
fast full-resolution JPEG capture over a USB-backed `adb reverse` TCP tunnel.

## Layout

- `android/` - dependency-free Java Android app and manual SDK build scripts.
- `receiver.py` - Mac-side Python receiver.
- `captures/` - default output folder for received JPEGs.

## Protocol

The app connects to `127.0.0.1:27183` on the phone. With:

```bash
adb reverse tcp:27183 tcp:27183
```

that socket is forwarded over USB to the Python process on the Mac.

Each frame is sent as:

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

## Build And Install

From this folder:

```bash
cd android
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
sdkmanager --sdk_root="$ANDROID_SDK_ROOT" "platforms;android-36" "build-tools;36.0.0" "platform-tools"
```

## Run

Start the Python receiver first:

```bash
uv run python receiver.py --dir captures --no-save
```

Then start the Android app:

```bash
cd android
./run.sh
```

`run.sh` accepts optional port, JPEG quality, and camera mode arguments. It
passes the port through both `adb reverse` and the app launch intent. The default
mode is `ultrawide`; use `main` to switch back to the logical/main back camera.
The default JPEG quality is `88`, keeping the selected camera's full resolution
while reducing USB payload size:

```bash
./run.sh 27183 88 ultrawide
./run.sh 27183 88 main
```

The app auto-starts capture when it has camera permission. `install.sh` tries to
grant that permission with adb.

## Useful Commands

Receive without saving files, useful for transport benchmarking:

```bash
uv run python receiver.py --no-save
```

Stop after 100 frames:

```bash
uv run python receiver.py --max-frames 100
```

Run without the OpenCV display:

```bash
uv run python receiver.py --no-window
```

Use a faster reduced decode for the live display when you need lower latency:

```bash
uv run python receiver.py --no-save --decode-reduction 4
```

Use `--decode-reduction 1` for full-size OpenCV detection if the tags are small,
but expect much more display lag.

Run the Arcuno graph reconstruction workflow:

```bash
uv run python receiver.py --no-save --arcuno --profile arcuno_profile.json
```

In Arcuno mode the OpenCV window guides calibration, node registration, edge
registration, and the live debug graph. Use `c` to capture, `y` to confirm, `n`
to advance or enter manual calibration ids during review, `b` to go back, `r`
to redo the current phase, `s` to save, and `q`/`Esc` to quit.

Watch app logs:

```bash
cd android
./logcat.sh
```

## Notes

The Pixel 7a connected during setup exposed `4624 x 3472` as the largest
logical/main back-camera JPEG stream, and its ultra-wide physical camera exposed
`4208 x 3120`. In `ultrawide` mode, the app opens the logical back camera and
binds the JPEG and preview outputs to the shortest-focal-length physical camera.

Capture is intentionally simple: it keeps a small YUV preview stream active for
AE/AF, captures full-resolution JPEGs one at a time, copies each JPEG out of
`ImageReader`, then keeps only the latest queued frame for the socket sender.
If the receiver cannot keep up, older unsent frames are dropped to keep the live
display close to real time.

The receiver uses OpenCV's built-in ArUco dictionary `DICT_4X4_100`. Each
received JPEG is decoded, detected markers are outlined, and detected IDs are
drawn next to the markers in the live window. Press `q` or `Esc` in the window
to stop the receiver.

For the OpenCV window path, the socket reader runs on a background thread and
continuously replaces the pending frame with the newest received JPEG. This means
the display skips stale frames instead of processing them late. Saving is done
after display and only for displayed frames; use `--no-save` for the lowest
latency.
