# Arcuno

![Arcuno cover image](https://github.com/user-attachments/assets/dfe7b44a-a2db-41a4-b295-2504a1e078ae)

[Video Demo](https://youtu.be/wZA_OAv304Y)



Reconstruct directed labelled graphs from physical ArUco-tagged tiles, captured
live from an Android phone over USB.

![Live graph reconstruction](docs/demo.png)

Place 3D-printed node and edge tiles on a desk, point a phone camera at them,
and the host renders the inferred topology in real time. Triples can be exported
as JSON for downstream use.

## Pipeline

![Pipeline diagram](docs/pipeline.png)

- **`android/`** — Camera2 app that streams full-resolution JPEGs over `adb
  reverse` TCP (protocol details in [`android/README.md`](android/README.md)).
- **`receiver.py`** — host script. Decodes frames, runs ArUco detection
  (`DICT_4X4_100`), drives calibration / node registration / edge registration /
  live debug phases.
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

In the OpenCV window: `c` capture, `y` confirm, `n` next / manual ids, `b` back,
`r` redo phase, `s` save, `e` export triples, `q` / Esc quit.

## Useful flags

| flag | effect |
| --- | --- |
| `--save --dir captures` | persist every received JPEG (off by default) |
| `--no-window` | headless mode; disables OpenCV display and `--arcuno` |
| `--decode-reduction {1,2,4,8}` | speed up live display (2 is the default) |
| `--profile path.json` | use a non-default calibration profile |
| `--max-frames N` | stop after N frames |

## Tests

```bash
uv run python -m unittest discover -s tests
```
