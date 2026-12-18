#!/usr/bin/env python3
"""
Sanity checks before the marine tiles go live. The verdict trusts these numbers, so a
broken download must never reach KV: on any failure this exits non-zero and nothing is
uploaded (the previous tiles expire after 36 h and the app falls back to its capped
estimate).

Usage: check_tiles.py <tiles dir>
"""
import json
import struct
import sys
from pathlib import Path

import numpy as np

MIN_TILES = 50
MIN_CELLS = 4000
FIRST_HOURS = 72


def read(path: Path):
    b = path.read_bytes()
    assert b[:4] == b"SOS1", f"{path.name}: bad magic"
    h = struct.unpack("<I", b[4:8])[0]
    head = json.loads(b[8 : 8 + h])
    off = 8 + h + ((8 + h) % 2)
    data = np.frombuffer(b[off:], dtype="<i2").reshape(len(head["vars"]), len(head["cells"]), head["hours"])
    return head, data


def main() -> int:
    out = Path(sys.argv[1])
    errors: list[str] = []
    files = sorted(out.glob("*.bin"))
    if len(files) < MIN_TILES:
        errors.append(f"only {len(files)} tiles (< {MIN_TILES})")
    cells = 0
    have = {v: 0 for v in ("hs", "gust")}
    total = 0
    for f in files:
        head, data = read(f)
        cells += len(head["cells"])
        missing = head["missing"]
        for name in ("hs", "gust"):
            v = head["vars"].index(name)
            scale = head["scale"][name]
            block = data[v, :, :FIRST_HOURS]
            ok = block != missing
            have[name] += int(ok.sum())
            values = block[ok] / scale
            limit = 25 if name == "hs" else 300  # m, km/h
            if values.size and (values.min() < 0 or values.max() > limit):
                errors.append(f"{f.name}: {name} out of range [{values.min()}, {values.max()}]")
        for name, lo, hi in (("cur", 0, 5), ("sst", -2, 36)):  # m/s, °C (shown only)
            if name not in head["vars"]:
                continue
            v = head["vars"].index(name)
            block = data[v, :, :FIRST_HOURS]
            values = block[block != missing] / head["scale"][name]
            if values.size and (values.min() < lo or values.max() > hi):
                errors.append(f"{f.name}: {name} out of range [{values.min()}, {values.max()}]")
        total += len(head["cells"]) * FIRST_HOURS
    if cells < MIN_CELLS:
        errors.append(f"only {cells} cells (< {MIN_CELLS})")
    for name, n in have.items():
        if total and n / total < 0.9:
            errors.append(f"{name}: only {100 * n / total:.0f}% of the first {FIRST_HOURS} h have data")
    if errors:
        print("Marine tiles rejected:\n- " + "\n- ".join(errors), file=sys.stderr)
        return 1
    print(f"OK: {len(files)} tiles, {cells} cells")
    return 0


if __name__ == "__main__":
    sys.exit(main())
