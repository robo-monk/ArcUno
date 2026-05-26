# Arcuno CAD

Source models for the physical node tiles, edge tiles, and printable ArUco
marker plates.

The live model lives in Onshape:

- <https://cad.onshape.com/documents/9c17ad4e428556c2c64a4c4f/w/60d87d600c62462dbce80ad0/e/423de58deb4db52edf6275e9>

The files committed here are exports — the Onshape document is authoritative.

## Files

| file | what |
| --- | --- |
| `arcuno-node.step` / `arcuno-node.3mf` | node tile body (10-slot disc) |
| `arcuno-edge.step` / `arcuno-edge.3mf` | edge tile / linkage body |
| `markers/aruco-DICT_4X4_250-NNN-NNN.3mf` | printable ArUco marker plates, 50 tags per file, covering ids 1-100 |

`.step` is the parametric format for editing in other CAD tools; `.3mf` is the
ready-to-slice mesh.

## Dictionary note

The marker plates are generated against the OpenCV `DICT_4X4_250` dictionary,
but the receiver currently detects with `DICT_4X4_100` (see
`arcuno/profile.py` and `receiver.py`). ArUco dictionaries are not nested, so a
tag printed under `DICT_4X4_250` will not decode under a `DICT_4X4_100`
detector. To use these prints, switch `DICTIONARY_NAME` and the detector call
to `DICT_4X4_250`.
