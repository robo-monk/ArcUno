# Arcuno

![Arcuno demo](docs/cover.png)

[Video Demo](https://youtu.be/wZA_OAv304Y)

Reconstruct directed labelled graphs from physical ArUco-tagged tiles, captured
live from an Android phone over USB.

![Live graph reconstruction](docs/demo.png)

Place 3D-printed node and edge tiles on a desk, point a phone camera at them,
and the host renders the inferred topology in real time. Triples can be exported
as Turtle (`.ttl`) for downstream use.

Arcuno runs write a per-run JSONL arrangement trace by default. The trace stores
structured geometry and graph state only: marker, node, and edge positions /
rotations, endpoint connection state, triples, profile changes, and operator
actions. It does not store camera images.

## Pipeline

![Pipeline diagram](docs/pipeline.png)

- **`android/`** — Camera2 app that streams full-resolution JPEGs over `adb
  reverse` TCP (protocol details in [`android/README.md`](android/README.md)).
- **`receiver.py`** — host script. Decodes frames, runs ArUco detection
  (`DICT_4X4_100`), drives calibration / node registration / edge registration /
  live preview and debug phases.
- **`arcuno/`** — pure-Python library: calibration geometry, node-tag inference,
  edge pairing, graph resolution, profile JSON.
- **`cad/`** — STEP / 3MF exports of the node, edge, and marker tiles, plus a
  link to the authoritative [Onshape document](cad/README.md).

## Setup

```bash
uv sync
```

## Run

1. Build and install the Android app (one-time):

   ```bash
   cd android && ./install.sh && ./run.sh
   ```

2. Start the receiver:

   ```bash
   uv run python receiver.py --arcuno
   ```

   Or, after `uv sync`, via the installed entry point:

   ```bash
   uv run arcuno-receive --arcuno
   ```

The OpenCV window starts fullscreen by default. In the window: `c` capture, `y`
confirm, `n` next / manual ids, `b` back, `r` redo phase, `s` save, `e` export
Turtle triples, `Shift+M` toggle preview/debug mode, `Shift+R` rotate the view by 90
degrees, `q` / Esc quit.

After edge registration, `n` enters preview mode. Preview desaturates and fades
the camera feed, then shows only the live graph overlay: subtle node rings,
brighter in-node labels, and edges. Debug mode restores the HUD, diagnostic
overlays, and terminal graph diagnostics.

## Useful flags

| flag | effect |
| --- | --- |
| `--save --dir captures` | persist every received JPEG (off by default) |
| `--trace-dir arcuno_runs` | write per-run arrangement JSONL traces here (on by default with `--arcuno`) |
| `--no-trace` | disable arrangement JSONL traces |
| `--no-window` | headless mode; disables OpenCV display and `--arcuno` |
| `--windowed` | use a normal OpenCV window instead of fullscreen |
| `--decode-reduction {1,2,4,8}` | speed up live display (2 is the default) |
| `--profile path.json` | use a non-default calibration profile |
| `--settings path.json` | use a non-default receiver display settings file |
| `--max-frames N` | stop after N frames |

The camera image is centered on a dark canvas when the window aspect ratio does
not match the camera. View rotation affects the camera image only; the HUD,
controls, and graph labels stay upright. The setting is saved to
`.arcuno_receiver_settings.json` by default and is reused across relaunches.

## Calibration Geometry

The calibration fixture is:

```text
---[A]-------[B]---( [C]    )---[D]------[E]---
```

`B` and `D` are edge endpoint tag centers connected to node ports 0 and 5. `C`
is the node tag center on the port-0 side. The receiver derives the node radius
from `C` with the empirically tuned `cos(75deg)` axis factor, and separately
stores the expected edge endpoint tag radius from `B`/`D`.

## Tests

```bash
uv run python -m unittest discover -s tests
```
