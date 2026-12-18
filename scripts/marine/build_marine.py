#!/usr/bin/env python3
"""
Builds the marine tiles StayOrSail serves from its Worker (/api/marine).

Why: MET Norway has no wave model for Spain and no gusts outside the Nordic area, so the
app could only estimate waves from the local wind (no swell). This job downloads, for the
Spanish coasts only:

  - Waves from the E.U. Copernicus Marine Service (free, commercial use allowed with
    attribution): IBI (Atlantic, Cantabrian, Gulf of Cádiz, Canary Islands) and MED
    (Mediterranean, Balearic Islands, Alborán). Significant height, primary swell height,
    peak period and mean direction, hourly.
  - Surface currents and sea temperature from the same service (IBI and MED physics,
    hourly means). Shown to the user; they do not enter the verdict.
  - Gusts from the ECMWF open data (CC BY 4.0): 10 m wind gust (10fg), 0.25°.

It keeps the sea cells within ~12 km of the coast, puts every value on one hourly time
axis and writes 1°×1° binary tiles (see TILE FORMAT) plus index.json. Nothing about users
leaves anywhere: the whole area is downloaded in bulk.

Copernicus access uses the official toolbox with the account in
COPERNICUSMARINE_SERVICE_USERNAME / COPERNICUSMARINE_SERVICE_PASSWORD. `--dev-anonymous`
reads the same public ARCO stores without logging in (local development only).

TILE FORMAT (little endian)
  bytes 0..3   b"SOS1"
  bytes 4..7   uint32 header length H
  bytes 8..    header, UTF-8 JSON (H bytes), then zero padding to an even offset
  then         int16 values, laid out [variable][cell][hour]
  header = {v, generatedAt, t0, stepS, hours, vars, scale, missing,
            cells: [[latE4, lonE4, src, landBearingDeg or -1]],
            sources}
  value = int16 / scale[var]; `missing` (-32768) = no data for that hour.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import struct
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np
from scipy import ndimage

HOURS = 192  # 8 days: covers the app's 7-day view plus the time until the next run
MISSING = -32768
COASTAL_KM = 12.0
EARTH_KM_PER_DEG = 111.2

# Areas per wave product. MED is used east of the Strait; IBI for the Atlantic side.
REGIONS = {
    "IBI": [
        # lat_min, lat_max, lon_min, lon_max
        (41.7, 44.2, -9.95, -1.5),  # Galicia and the Cantabrian coast
        (35.7, 37.6, -7.6, -5.45),  # Gulf of Cádiz and the western Strait
        (27.4, 29.6, -18.4, -13.2),  # Canary Islands
    ],
    "MED": [
        (35.0, 43.0, -5.45, 4.6),  # Alborán to Catalonia, Balearic Islands, Ceuta, Melilla
    ],
}

PRODUCTS = {
    "IBI": {
        "product": "IBI_ANALYSISFORECAST_WAV_005_005",
        "dataset": "cmems_mod_ibi_wav_anfc_0.027deg_PT1H-i",
        "stac": "IBI_ANALYSISFORECAST_WAV_005_005/cmems_mod_ibi_wav_anfc_0.027deg_PT1H-i_202611",
    },
    "MED": {
        "product": "MEDSEA_ANALYSISFORECAST_WAV_006_017",
        "dataset": "cmems_mod_med_wav_anfc_4.2km_PT1H-i",
        "stac": "MEDSEA_ANALYSISFORECAST_WAV_006_017/cmems_mod_med_wav_anfc_4.2km_PT1H-i_202311",
    },
}
WAVE_VARS = {"hs": "VHM0", "sw": "VHM0_SW1", "tp": "VTPK", "dir": "VMDR"}

# Surface currents and sea temperature (Copernicus Marine physics, hourly means).
PHYSICS = {
    "IBI": [
        {
            "product": "IBI_ANALYSISFORECAST_PHY_005_001",
            "dataset": "cmems_mod_ibi_phy_anfc_0.027deg-2D_PT1H-m",
            "stac": "IBI_ANALYSISFORECAST_PHY_005_001/cmems_mod_ibi_phy_anfc_0.027deg-2D_PT1H-m_202411",
            "variables": ["uo", "vo", "thetao"],
        }
    ],
    "MED": [
        {
            "product": "MEDSEA_ANALYSISFORECAST_PHY_006_013",
            "dataset": "cmems_mod_med_phy-cur_anfc_4.2km-2D_PT1H-m",
            "stac": "MEDSEA_ANALYSISFORECAST_PHY_006_013/cmems_mod_med_phy-cur_anfc_4.2km-2D_PT1H-m_202611",
            "variables": ["uo", "vo"],
        },
        {
            "product": "MEDSEA_ANALYSISFORECAST_PHY_006_013",
            "dataset": "cmems_mod_med_phy-temp_anfc_4.2km-2D_PT1H-m",
            "stac": "MEDSEA_ANALYSISFORECAST_PHY_006_013/cmems_mod_med_phy-temp_anfc_4.2km-2D_PT1H-m_202611",
            "variables": ["thetao"],
        },
    ],
}

# cur = surface current speed (m/s), cdir = direction it flows TOWARD (deg), sst = °C.
VARS = ["hs", "sw", "tp", "dir", "gust", "cur", "cdir", "sst"]
SCALE = {"hs": 100, "sw": 100, "tp": 10, "dir": 1, "gust": 10, "cur": 100, "cdir": 1, "sst": 10}

ECMWF_BASE = "https://data.ecmwf.int/forecasts"
GUST_BOX = (27.0, 44.5, -19.0, 5.0)


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Network retries
# ---------------------------------------------------------------------------

RETRY_ATTEMPTS = 4
RETRY_BASE_DELAY_S = 5.0
TRANSIENT_HTTP = {408, 425, 429, 500, 502, 503, 504}


def is_transient(err: BaseException) -> bool:
    """Network hiccups worth another try: resets, timeouts, 429 and 5xx. Not 4xx answers."""
    if isinstance(err, urllib.error.HTTPError):
        return err.code in TRANSIENT_HTTP
    return isinstance(err, (urllib.error.URLError, OSError))  # resets, timeouts, DNS


def with_retries(what: str, fn, transient=is_transient, attempts: int = RETRY_ATTEMPTS,
                 base_delay: float = RETRY_BASE_DELAY_S, sleep=time.sleep):
    """Runs fn(), retrying transient errors with exponential backoff (5, 10, 20 s).

    One reset among the ~120 ECMWF range requests used to fail the whole job (30/11/2026),
    and with it the waves, the data that matters most for the verdict.
    """
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except Exception as err:
            if attempt == attempts or not transient(err):
                raise
            delay = base_delay * 2 ** (attempt - 1)
            log(f"{what}: {err!r}; retry {attempt}/{attempts - 1} in {delay:.0f} s")
            sleep(delay)


def iso(t: np.datetime64 | dt.datetime) -> str:
    if isinstance(t, np.datetime64):
        t = dt.datetime.fromtimestamp(t.astype("datetime64[s]").astype(int), dt.timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Waves (Copernicus Marine)
# ---------------------------------------------------------------------------

def open_wave_dataset(name: str, start: dt.datetime, end: dt.datetime, anonymous: bool):
    return open_copernicus(PRODUCTS[name], list(WAVE_VARS.values()), REGIONS[name], start, end, anonymous)


def open_copernicus(spec: dict, variables: list[str], boxes, start, end, anonymous: bool):
    return with_retries(
        f"Copernicus {spec['dataset']}",
        lambda: _open_copernicus(spec, variables, boxes, start, end, anonymous),
        transient=lambda err: True,
    )


def _open_copernicus(spec: dict, variables: list[str], boxes, start, end, anonymous: bool):
    import xarray as xr

    lat_min = min(b[0] for b in boxes) - 0.1
    lat_max = max(b[1] for b in boxes) + 0.1
    lon_min = min(b[2] for b in boxes) - 0.1
    lon_max = max(b[3] for b in boxes) + 0.1
    if anonymous:
        stac = f"https://stac.marine.copernicus.eu/metadata/{spec['stac']}/dataset.stac.json"
        href = json.loads(http_get(stac))["assets"]["timeChunked"]["href"]
        ds = xr.open_zarr(
            href,
            consolidated=True,
            zarr_format=2,
            storage_options={"client_kwargs": {"trust_env": True}},
        )
        ds = ds[variables].sel(
            time=slice(np.datetime64(start.replace(tzinfo=None)), np.datetime64(end.replace(tzinfo=None))),
            latitude=slice(lat_min, lat_max),
            longitude=slice(lon_min, lon_max),
        )
    else:
        import copernicusmarine

        ds = copernicusmarine.open_dataset(
            dataset_id=spec["dataset"],
            variables=variables,
            minimum_latitude=lat_min,
            maximum_latitude=lat_max,
            minimum_longitude=lon_min,
            maximum_longitude=lon_max,
            start_datetime=iso(start),
            end_datetime=iso(end),
        )
    return ds.load()


def coastal_cells(ds, name: str):
    """Sea cells within COASTAL_KM of land, inside the product's regions."""
    lat = ds["latitude"].values
    lon = ds["longitude"].values
    sea = np.isfinite(ds["VHM0"].values).any(axis=0)  # a cell with data at any hour is sea
    dlat = float(np.median(np.diff(lat)))
    radius = max(1, int(math.ceil(COASTAL_KM / (dlat * EARTH_KM_PER_DEG))))
    yy, xx = np.mgrid[-radius : radius + 1, -radius : radius + 1]
    disk = (yy**2 + xx**2) <= radius**2
    near_land = ndimage.binary_dilation(~sea, structure=disk)
    keep = sea & near_land
    in_region = np.zeros_like(keep)
    la, lo = np.meshgrid(lat, lon, indexing="ij")
    for la0, la1, lo0, lo1 in REGIONS[name]:
        in_region |= (la >= la0) & (la <= la1) & (lo >= lo0) & (lo <= lo1)
    keep &= in_region
    iy, ix = np.nonzero(keep)
    log(f"{name}: {keep.sum()} coastal sea cells (radius {radius} cells)")
    return iy, ix, lat[iy], lon[ix], land_bearing(sea, lat, radius)[iy, ix]


def land_bearing(sea: np.ndarray, lat: np.ndarray, radius: int) -> np.ndarray:
    """
    Bearing (deg, clockwise from north) from each cell towards the land around it: the sum of
    unit vectors to every land cell within `radius`, weighted by 1/distance. -1 where there
    is no land nearby or it surrounds the cell evenly. Used for the offshore-wind rule.
    """
    land = (~sea).astype(np.float32)
    yy, xx = np.mgrid[-radius : radius + 1, -radius : radius + 1].astype(np.float32)
    d2 = xx**2 + yy**2
    d2[radius, radius] = np.inf
    inside = d2 <= radius**2
    # Grid rows grow northwards (latitude ascending); columns eastwards.
    kx = np.where(inside, xx / d2, 0)
    ky = np.where(inside, yy / d2, 0)
    # correlate: kernel[dy, dx] multiplies land at (y + dy, x + dx).
    east = ndimage.correlate(land, kx, mode="constant")
    north = ndimage.correlate(land, ky, mode="constant")
    # Cells are not square in km: scale east by cos(latitude).
    east = east * np.cos(np.radians(lat))[:, None]
    bearing = (np.degrees(np.arctan2(east, north)) + 360) % 360
    weak = np.hypot(east, north) < 0.05
    return np.where(weak, -1, np.round(bearing)).astype(int)


def wave_series(ds, iy, ix, axis: np.ndarray) -> dict[str, np.ndarray]:
    """[cell][hour] arrays on the common hourly axis (NaN where the product has no hour)."""
    times = ds["time"].values.astype("datetime64[s]")
    pos = {t: i for i, t in enumerate(times)}
    take = np.array([pos.get(t, -1) for t in axis])
    out = {}
    for key, var in WAVE_VARS.items():
        values = ds[var].values[:, iy, ix].T  # cell × time
        series = np.full((len(iy), len(axis)), np.nan, dtype=np.float32)
        ok = take >= 0
        series[:, ok] = values[:, take[ok]]
        out[key] = series
    return out


def run_label(ds) -> str:
    """Last analysis/forecast time available, as a hint of the run."""
    return iso(ds["time"].values[-1])


# ---------------------------------------------------------------------------
# Currents and sea temperature (Copernicus Marine physics)
# ---------------------------------------------------------------------------

def nearest_index(grid: np.ndarray, values: np.ndarray) -> np.ndarray:
    """Index of the nearest grid coordinate (grid ascending)."""
    i = np.clip(np.searchsorted(grid, values), 1, len(grid) - 1)
    left = grid[i - 1]
    right = grid[i]
    return np.where(np.abs(values - left) <= np.abs(right - values), i - 1, i)


def physics_series(name: str, cell_lat, cell_lon, axis: np.ndarray, start, end, anonymous: bool):
    """cur, cdir, sst [cell][hour] for the wave cells, from the nearest physics sea cell."""
    out = {k: np.full((len(cell_lat), len(axis)), np.nan, dtype=np.float32) for k in ("cur", "cdir", "sst")}
    sources = []
    for spec in PHYSICS[name]:
        ds = open_copernicus(spec, spec["variables"], REGIONS[name], start, end, anonymous)
        lat = ds["latitude"].values
        lon = ds["longitude"].values
        first = spec["variables"][0]
        sea = np.isfinite(ds[first].values).any(axis=0)
        iy = nearest_index(lat, cell_lat)
        ix = nearest_index(lon, cell_lon)
        # A wave cell may fall on a physics land cell (coarser coastline): look up to 2 cells away.
        for k in range(len(iy)):
            if sea[iy[k], ix[k]]:
                continue
            best = None
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    y, x = iy[k] + dy, ix[k] + dx
                    if 0 <= y < len(lat) and 0 <= x < len(lon) and sea[y, x]:
                        d = dy * dy + dx * dx
                        if best is None or d < best[0]:
                            best = (d, y, x)
            if best:
                iy[k], ix[k] = best[1], best[2]
        times = ds["time"].values.astype("datetime64[s]")
        pos = {t: i for i, t in enumerate(times)}
        take = np.array([pos.get(t, -1) for t in axis])
        ok = take >= 0

        def pick(var):
            values = ds[var].values[:, iy, ix].T  # cell × time
            series = np.full((len(iy), len(axis)), np.nan, dtype=np.float32)
            series[:, ok] = values[:, take[ok]]
            return series

        if "uo" in spec["variables"]:
            u, v = pick("uo"), pick("vo")
            out["cur"] = np.hypot(u, v)
            out["cdir"] = (np.degrees(np.arctan2(u, v)) + 360) % 360  # toward, clockwise from N
        if "thetao" in spec["variables"]:
            out["sst"] = pick("thetao")
        sources.append({"product": spec["product"], "dataset": spec["dataset"], "lastHour": run_label(ds)})
        log(f"{name} physics {spec['dataset']}: ok")
    return out, sources


# ---------------------------------------------------------------------------
# Gusts (ECMWF open data)
# ---------------------------------------------------------------------------

def http_get(url: str, headers: dict | None = None) -> bytes:
    def get() -> bytes:
        req = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.read()

    return with_retries(f"GET {url}", get)


def latest_ecmwf_run(now: dt.datetime) -> dt.datetime:
    """Newest 00z/12z run whose last needed step is already published."""
    base = now.replace(minute=0, second=0, microsecond=0)
    for back in range(0, 72, 12):
        run = base - dt.timedelta(hours=back)
        run = run.replace(hour=0 if run.hour < 12 else 12)
        url = index_url(run, 168)
        try:
            # 404 = run not published yet (try the previous one); resets are retried first.
            with_retries(f"HEAD {url}", lambda: urllib.request.urlopen(
                urllib.request.Request(url, method="HEAD"), timeout=30).close())
            return run
        except Exception:
            continue
    raise RuntimeError("no ECMWF open-data run available")


def index_url(run: dt.datetime, step: int) -> str:
    d = run.strftime("%Y%m%d")
    hh = run.strftime("%H")
    return f"{ECMWF_BASE}/{d}/{hh}z/ifs/0p25/oper/{d}{hh}0000-{step}h-oper-fc.index"


def ecmwf_field(run: dt.datetime, step: int, param: str):
    import eccodes

    idx = http_get(index_url(run, step)).decode().splitlines()
    for line in idx:
        entry = json.loads(line)
        if entry.get("param") == param:
            start, length = entry["_offset"], entry["_length"]
            grib_url = index_url(run, step).replace(".index", ".grib2")
            data = http_get(grib_url, {"Range": f"bytes={start}-{start + length - 1}"})
            gid = eccodes.codes_new_from_message(data)
            try:
                ni = eccodes.codes_get(gid, "Ni")
                nj = eccodes.codes_get(gid, "Nj")
                values = eccodes.codes_get_values(gid).reshape(nj, ni)
                lat0 = eccodes.codes_get(gid, "latitudeOfFirstGridPointInDegrees")
                lon0 = eccodes.codes_get(gid, "longitudeOfFirstGridPointInDegrees")
                dlat = eccodes.codes_get(gid, "jDirectionIncrementInDegrees")
                dlon = eccodes.codes_get(gid, "iDirectionIncrementInDegrees")
            finally:
                eccodes.codes_release(gid)
            lats = lat0 - dlat * np.arange(nj)
            lons = lon0 + dlon * np.arange(ni)
            lons = np.where(lons > 180, lons - 360, lons)
            return lats, lons, values
    raise RuntimeError(f"{param} not in ECMWF step {step}")


def gust_steps() -> list[int]:
    return list(range(3, 145, 3)) + list(range(150, 361, 6))


def gust_param(step: int) -> str:
    """ECMWF open data names the gust field by its window: up to 90 h `10fg` (max of the
    last hour; published every 3 h, so it stands for the 3 h before it), 93–144 h `10fg3`
    (max of the last 3 h) and from 150 h `10fg` again (max of the last 6 h)."""
    return "10fg3" if 93 <= step <= 144 else "10fg"


def gust_series(cell_lat, cell_lon, axis: np.ndarray, now: dt.datetime):
    """Max 10 m gust (km/h) during each hour of the axis, from the nearest sea-ish point."""
    run = latest_ecmwf_run(now)
    log(f"ECMWF run {iso(run)}")
    lats, lons, lsm = ecmwf_field(run, 0, "lsm")
    la0, la1, lo0, lo1 = GUST_BOX
    rows = np.nonzero((lats >= la0) & (lats <= la1))[0]
    cols_all = np.nonzero((lons >= lo0) & (lons <= lo1))[0]
    sub_lat = lats[rows]
    sub_lon = lons[cols_all]
    sub_lsm = lsm[np.ix_(rows, cols_all)]
    glat, glon = np.meshgrid(sub_lat, sub_lon, indexing="ij")
    flat_lat, flat_lon, flat_lsm = glat.ravel(), glon.ravel(), sub_lsm.ravel()

    # Nearest point that is mostly sea (lsm < 0.5) within 30 km; otherwise the nearest one.
    pick = np.empty(len(cell_lat), dtype=int)
    for i, (la, lo) in enumerate(zip(cell_lat, cell_lon)):
        dy = (flat_lat - la) * EARTH_KM_PER_DEG
        dx = (flat_lon - lo) * EARTH_KM_PER_DEG * math.cos(math.radians(la))
        dist = np.hypot(dx, dy)
        sea = np.where((flat_lsm < 0.5) & (dist <= 30), dist, np.inf)
        pick[i] = int(np.argmin(sea)) if np.isfinite(sea.min()) else int(np.argmin(dist))

    # Each step s holds the max gust of (s - window, s]; map it to every hour it covers.
    out = np.full((len(cell_lat), len(axis)), np.nan, dtype=np.float32)
    axis_s = axis.astype("datetime64[s]").astype(np.int64)
    run_s = int(run.timestamp())
    prev = 0
    for step in gust_steps():
        hour_start_min = run_s + prev * 3600
        hour_start_max = run_s + step * 3600
        cover = (axis_s >= hour_start_min) & (axis_s < hour_start_max)
        if hour_start_max <= axis_s[0]:
            prev = step
            continue
        if hour_start_min > axis_s[-1]:
            break
        _, _, field = ecmwf_field(run, step, gust_param(step))
        sub = field[np.ix_(rows, cols_all)].ravel()
        out[:, cover] = (sub[pick] * 3.6)[:, None]  # m/s → km/h
        prev = step
    return out, iso(run)


# ---------------------------------------------------------------------------
# Tiles
# ---------------------------------------------------------------------------

def encode_tile(header: dict, data: np.ndarray) -> bytes:
    head = json.dumps(header, separators=(",", ":")).encode()
    pad = b"\0" * ((8 + len(head)) % 2)
    return b"SOS1" + struct.pack("<I", len(head)) + head + pad + data.astype("<i2").tobytes()


def to_int16(values: np.ndarray, scale: int) -> np.ndarray:
    scaled = np.round(values * scale)
    scaled = np.where(np.isfinite(scaled), np.clip(scaled, -32767, 32767), MISSING)
    return scaled.astype(np.int16)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="marine-tiles")
    ap.add_argument("--dev-anonymous", action="store_true", help="local development only")
    ap.add_argument("--no-gust", action="store_true")
    ap.add_argument("--no-physics", action="store_true")
    args = ap.parse_args()

    now = dt.datetime.now(dt.timezone.utc)
    t0 = now.replace(minute=0, second=0, microsecond=0)
    axis = np.array([np.datetime64(t0.replace(tzinfo=None) + dt.timedelta(hours=h), "s") for h in range(HOURS)])
    end = t0 + dt.timedelta(hours=HOURS)

    cells_lat: list[np.ndarray] = []
    cells_lon: list[np.ndarray] = []
    cells_src: list[np.ndarray] = []
    cells_land: list[np.ndarray] = []
    series = {k: [] for k in [*WAVE_VARS, "cur", "cdir", "sst"]}
    sources: dict = {"wave": {}, "physics": {}, "gust": None}
    for name in ("IBI", "MED"):
        ds = open_wave_dataset(name, t0, end, args.dev_anonymous)
        iy, ix, lat, lon, bearing = coastal_cells(ds, name)
        s = wave_series(ds, iy, ix, axis)
        for k in WAVE_VARS:
            series[k].append(s[k])
        if args.no_physics:
            for k in ("cur", "cdir", "sst"):
                series[k].append(np.full((len(lat), HOURS), np.nan, dtype=np.float32))
        else:
            phys, sources["physics"][name] = physics_series(name, lat, lon, axis, t0, end, args.dev_anonymous)
            for k in ("cur", "cdir", "sst"):
                series[k].append(phys[k])
        cells_lat.append(lat)
        cells_lon.append(lon)
        cells_src.append(np.full(len(lat), 0 if name == "IBI" else 1))
        cells_land.append(bearing)
        sources["wave"][name] = {"product": PRODUCTS[name]["product"], "lastHour": run_label(ds)}

    lat = np.concatenate(cells_lat)
    lon = np.concatenate(cells_lon)
    src = np.concatenate(cells_src)
    land = np.concatenate(cells_land)
    arrays = {k: np.concatenate(series[k]) for k in series}
    if args.no_gust:
        arrays["gust"] = np.full((len(lat), HOURS), np.nan, dtype=np.float32)
    else:
        arrays["gust"], sources["gust"] = gust_series(lat, lon, axis, now)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    generated = iso(now)
    tiles = {}
    keys = np.stack([np.floor(lat).astype(int), np.floor(lon).astype(int)], axis=1)
    for tlat, tlon in sorted({(int(a), int(b)) for a, b in keys}):
        sel = np.nonzero((keys[:, 0] == tlat) & (keys[:, 1] == tlon))[0]
        header = {
            "v": 1,
            "generatedAt": generated,
            "t0": iso(t0),
            "stepS": 3600,
            "hours": HOURS,
            "vars": VARS,
            "scale": SCALE,
            "missing": MISSING,
            # [lat × 1e4, lon × 1e4, source (0 IBI, 1 MED), bearing towards land (deg, -1 none)]
            "cells": [[int(round(lat[i] * 1e4)), int(round(lon[i] * 1e4)), int(src[i]), int(land[i])] for i in sel],
            "sources": sources,
        }
        data = np.stack([to_int16(arrays[v][sel], SCALE[v]) for v in VARS])  # var × cell × hour
        name = f"{tlat}_{tlon}"
        (out / f"{name}.bin").write_bytes(encode_tile(header, data))
        tiles[name] = len(sel)
    index = {"v": 1, "generatedAt": generated, "t0": iso(t0), "tiles": tiles, "sources": sources}
    (out / "index.json").write_text(json.dumps(index, indent=1))
    total = sum(p.stat().st_size for p in out.glob("*.bin"))
    log(f"{len(tiles)} tiles, {len(lat)} cells, {total / 1e6:.1f} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
