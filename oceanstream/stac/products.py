"""STAC for ADCP and multibeam products, and a campaign's root Collection.

ADCP: one Item per ``<name>_processed.nc``. Multibeam: one Item per day, with the day's
soundings, grids (VRT mosaics of COG tiles), quick-looks and summary, and one for the
campaign mosaic and its web tiles. Items sit in ``items/`` next to ``collection.json``, and
every href is relative, so a catalogue reads the same private (through signed URLs) as public.

The campaign's root Collection links one child Collection per kind of data.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

STAC_VERSION = "1.0.0"
COLLECTION_FILENAME = "collection.json"
BBOX_LEN = 4  # west, south, east, north


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    try:
        import pandas as pd  # noqa: PLC0415

        ts = pd.Timestamp(value)
    except (ValueError, TypeError):
        return None
    if ts is pd.NaT:
        return None
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
    return str(ts.strftime("%Y-%m-%dT%H:%M:%SZ"))


def _geometry(bbox: list[float] | None) -> dict[str, Any] | None:
    if not bbox:
        return None
    w, s, e, n = bbox
    if w == e and s == n:
        return {"type": "Point", "coordinates": [w, s]}
    return {"type": "Polygon", "coordinates": [[[w, s], [e, s], [e, n], [w, n], [w, s]]]}


def _union_bbox(bboxes: list[list[float] | None]) -> list[float] | None:
    good = [b for b in bboxes if b and len(b) == BBOX_LEN and all(math.isfinite(v) for v in b)]
    if not good:
        return None
    return [
        min(b[0] for b in good),
        min(b[1] for b in good),
        max(b[2] for b in good),
        max(b[3] for b in good),
    ]


def with_metadata(coll: dict[str, Any], metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Set the campaign's descriptive fields on *coll*. Its links (licence, DOI) are added to
    the Collection's own, not put in their place."""
    meta = dict(metadata or {})
    extra = [ln for ln in meta.pop("links", []) if ln not in coll.get("links", [])]
    coll.update(meta)
    coll["links"] = [*coll.get("links", []), *extra]
    return coll


def _item(  # noqa: PLR0913, PLR0917
    item_id: str,
    bbox: list[float] | None,
    start: str | None,
    end: str | None,
    properties: dict[str, Any],
    assets: dict[str, Any],
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "type": "Feature",
        "stac_version": STAC_VERSION,
        "stac_extensions": [],
        "id": item_id,
        "geometry": _geometry(bbox),
        "properties": {
            "datetime": None if start else _iso(datetime.now(UTC)),
            "start_datetime": start,
            "end_datetime": end or start,
            **properties,
        },
        "assets": assets,
        "links": [
            {"rel": "collection", "href": f"../{COLLECTION_FILENAME}", "type": "application/json"},
            {"rel": "parent", "href": f"../{COLLECTION_FILENAME}", "type": "application/json"},
        ],
    }
    if not start:
        del item["properties"]["start_datetime"], item["properties"]["end_datetime"]
    if bbox:
        item["bbox"] = bbox
    return item


def collection(  # noqa: PLR0913
    collection_id: str,
    items: list[dict[str, Any]],
    *,
    title: str,
    description: str,
    data_type: str,
    metadata: dict[str, Any] | None = None,
    item_dir: str = "items",
) -> dict[str, Any]:
    """A Collection over *items*, which are written to ``<item_dir>/<id>.json``. Each Item
    gets the Collection's id: STAC requires it of an Item with a ``collection`` link."""
    for i in items:
        i["collection"] = collection_id
    starts = sorted(
        i["properties"].get("start_datetime") or i["properties"].get("datetime") or ""
        for i in items
    )
    ends = sorted(
        i["properties"].get("end_datetime") or i["properties"].get("datetime") or "" for i in items
    )
    starts, ends = [s for s in starts if s], [e for e in ends if e]
    out: dict[str, Any] = {
        "type": "Collection",
        "stac_version": STAC_VERSION,
        "id": collection_id,
        "title": title,
        "description": description,
        "license": "proprietary",
        "extent": {
            "spatial": {
                "bbox": [
                    _union_bbox([i.get("bbox") for i in items]) or [-180.0, -90.0, 180.0, 90.0]
                ]
            },
            "temporal": {"interval": [[starts[0] if starts else None, ends[-1] if ends else None]]},
        },
        "summaries": {"oceanstream:data_type": [data_type]},
        "links": [
            {"rel": "item", "href": f"./{item_dir}/{i['id']}.json", "type": "application/geo+json"}
            for i in items
        ],
    }
    return with_metadata(out, metadata)


# ── ADCP ──────────────────────────────────────────────────────────────────────


def adcp_item(nc: Path, campaign_id: str) -> dict[str, Any]:
    """An Item for one processed ADCP file (``<name>_processed.nc``)."""
    import numpy as np  # noqa: PLC0415
    import xarray as xr  # noqa: PLC0415

    with xr.open_dataset(nc) as ds:
        times = ds["time"].values if "time" in ds.coords or "time" in ds else np.array([])
        start = _iso(times.min()) if times.size else None
        end = _iso(times.max()) if times.size else None
        bbox = None
        lat = next((ds[v] for v in ("latitude", "lat") if v in ds.variables), None)
        lon = next((ds[v] for v in ("longitude", "lon") if v in ds.variables), None)
        if lat is not None and lon is not None:
            la, lo = np.asarray(lat.values, dtype=float), np.asarray(lon.values, dtype=float)
            ok = np.isfinite(la) & np.isfinite(lo)
            if ok.any():
                bbox = [
                    float(lo[ok].min()),
                    float(la[ok].min()),
                    float(lo[ok].max()),
                    float(la[ok].max()),
                ]
        props = {
            "oceanstream:data_type": "adcp",
            "oceanstream:ensembles": int(ds.sizes.get("time", 0)),
            "oceanstream:depth_cells": int(ds.sizes.get("depth_cell", ds.sizes.get("range", 0))),
        }
    assets = {
        "data": {
            "href": f"../{nc.name}",
            "type": "application/netcdf",
            "roles": ["data"],
            "title": "Earth-coordinate velocity ensembles (NetCDF)",
        }
    }
    stem = nc.name.removesuffix("_processed.nc").removesuffix(".nc")
    return _item(f"{campaign_id}-adcp-{stem}", bbox, start, end, props, assets)


def adcp_collection(
    out_dir: Path, campaign_id: str, metadata: dict[str, Any] | None = None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    items = [adcp_item(nc, campaign_id) for nc in sorted(Path(out_dir).glob("*.nc"))]
    coll = collection(
        f"{campaign_id}-adcp",
        items,
        title=f"{campaign_id}: ADCP currents",
        description="Teledyne RDI ADCP velocities, transformed to earth coordinates "
        "and averaged into ensembles.",
        data_type="adcp",
        metadata=metadata,
    )
    return coll, items


# ── Multibeam ─────────────────────────────────────────────────────────────────


def _grid_bbox(vrt: Path) -> list[float] | None:
    """WGS84 bounds of a grid, or None without rasterio or a grid."""
    if not vrt.exists():
        return None
    try:
        import rasterio  # noqa: PLC0415
        from rasterio.warp import transform_bounds  # noqa: PLC0415
    except ImportError:
        return None
    with rasterio.open(vrt) as src:
        if src.crs is None:
            return None
        w, s, e, n = transform_bounds(src.crs, "EPSG:4326", *src.bounds, densify_pts=21)
    return [round(w, 6), round(s, 6), round(e, 6), round(n, 6)]


def _grid_assets(out_dir: Path, grid: str, quicklooks: str) -> dict[str, Any]:
    assets: dict[str, Any] = {}
    for var in ("depth", "depth_std", "backscatter", "count"):
        vrt = out_dir / "grids" / grid / f"{var}.vrt"
        if vrt.exists():
            assets[var] = {
                "href": f"../grids/{grid}/{var}.vrt",
                "type": "application/x-gdal-vrt",
                "roles": ["data"],
                "title": f"{var.replace('_', ' ')} grid (VRT of COG tiles)",
            }
    for png in sorted((out_dir / "quicklooks" / quicklooks).glob("*.png")):
        assets[f"quicklook-{png.stem}"] = {
            "href": f"../quicklooks/{quicklooks}/{png.name}",
            "type": "image/png",
            "roles": ["overview"],
        }
    return assets


def multibeam_day_item(out_dir: Path, day: str, campaign_id: str) -> dict[str, Any]:
    out_dir = Path(out_dir)
    summary_path = out_dir / "summaries" / f"{day}.json"
    summary = json.loads(summary_path.read_text()) if summary_path.exists() else {}
    assets = _grid_assets(out_dir, f"days/{day}", day)
    if (out_dir / "soundings" / f"{day}.parquet").exists():
        assets["soundings"] = {
            "href": f"../soundings/{day}.parquet",
            "type": "application/vnd.apache.parquet",
            "roles": ["data"],
            "title": "Every valid sounding: time, beam, position, depth, backscatter",
        }
    if summary_path.exists():
        assets["summary"] = {
            "href": f"../summaries/{day}.json",
            "type": "application/json",
            "roles": ["metadata"],
        }
    props = {
        "oceanstream:data_type": "multibeam",
        **{
            f"oceanstream:{k}": summary[k]
            for k in ("soundings", "pings", "files", "epsg", "resolution_m", "depth_reference")
            if k in summary
        },
    }
    start = _iso(summary.get("time_start")) or f"{day}T00:00:00Z"
    end = _iso(summary.get("time_end")) or f"{day}T23:59:59Z"
    return _item(
        f"{campaign_id}-multibeam-{day}",
        _grid_bbox(out_dir / "grids" / "days" / day / "depth.vrt"),
        start,
        end,
        props,
        assets,
    )


def multibeam_campaign_item(out_dir: Path, campaign_id: str) -> dict[str, Any] | None:
    out_dir = Path(out_dir)
    if not (out_dir / "grids" / "campaign").is_dir():
        return None
    summary_path = out_dir / "summaries" / "campaign.json"
    summary = json.loads(summary_path.read_text()) if summary_path.exists() else {}
    assets = _grid_assets(out_dir, "campaign", "campaign")
    for pm in sorted((out_dir / "tiles").glob("*.pmtiles")):
        assets[f"tiles-{pm.stem}"] = {
            "href": f"../tiles/{pm.name}",
            "type": "application/vnd.pmtiles",
            "roles": ["visual"],
            "title": f"Web map tiles: {pm.stem}",
        }
    if summary_path.exists():
        assets["summary"] = {
            "href": "../summaries/campaign.json",
            "type": "application/json",
            "roles": ["metadata"],
        }
    days = summary.get("days") or []
    return _item(
        f"{campaign_id}-multibeam-campaign",
        _grid_bbox(out_dir / "grids" / "campaign" / "depth.vrt"),
        f"{days[0]}T00:00:00Z" if days else None,
        f"{days[-1]}T23:59:59Z" if days else None,
        {"oceanstream:data_type": "multibeam", "oceanstream:scope": "campaign"},
        assets,
    )


def multibeam_collection(
    out_dir: Path, campaign_id: str, metadata: dict[str, Any] | None = None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    out_dir = Path(out_dir)
    days = sorted(p.stem for p in (out_dir / "summaries").glob("*.json") if p.stem != "campaign")
    items = [multibeam_day_item(out_dir, d, campaign_id) for d in days]
    mosaic = multibeam_campaign_item(out_dir, campaign_id)
    if mosaic:
        items.append(mosaic)
    coll = collection(
        f"{campaign_id}-multibeam",
        items,
        title=f"{campaign_id}: multibeam bathymetry",
        description="Kongsberg multibeam soundings, gridded bathymetry and backscatter "
        "per day, and their campaign mosaic.",
        data_type="multibeam",
        metadata=metadata,
    )
    return coll, items


def write(out_dir: Path, coll: dict[str, Any], items: list[dict[str, Any]]) -> None:
    """Write ``collection.json`` and ``items/<id>.json`` under *out_dir*."""
    out_dir = Path(out_dir)
    (out_dir / "items").mkdir(parents=True, exist_ok=True)
    (out_dir / COLLECTION_FILENAME).write_text(json.dumps(coll, indent=1) + "\n")
    for item in items:
        (out_dir / "items" / f"{item['id']}.json").write_text(json.dumps(item, indent=1) + "\n")


# ── Campaign ──────────────────────────────────────────────────────────────────

TYPE_TITLES = {
    "geotrack": "Track and underway data",
    "echodata": "Echosounder",
    "adcp": "ADCP currents",
    "multibeam": "Multibeam bathymetry",
}


def campaign_collection(
    campaign_id: str,
    children: list[tuple[str, str, dict[str, Any]]],
    *,
    metadata: dict[str, Any] | None = None,
    public_base: str = "",
) -> dict[str, Any]:
    """The campaign's root Collection: one ``child`` link per (data type, href, Collection)."""
    bboxes, starts, ends = [], [], []
    for _, _, child in children:
        ext = child.get("extent", {})
        bboxes += ext.get("spatial", {}).get("bbox", [])[:1]
        for interval in ext.get("temporal", {}).get("interval", [])[:1]:
            if interval and interval[0]:
                starts.append(interval[0])
            if interval and len(interval) > 1 and interval[1]:
                ends.append(interval[1])
    meta = dict(metadata or {})
    out: dict[str, Any] = {
        "type": "Collection",
        "stac_version": STAC_VERSION,
        "id": campaign_id,
        "title": meta.pop("title", "") or campaign_id,
        "description": meta.pop("description", "") or f"OceanStream campaign {campaign_id}.",
        "license": meta.pop("license", "proprietary"),
        "extent": {
            "spatial": {"bbox": [_union_bbox(bboxes) or [-180.0, -90.0, 180.0, 90.0]]},
            "temporal": {
                "interval": [[min(starts) if starts else None, max(ends) if ends else None]]
            },
        },
        "summaries": {"oceanstream:data_type": [t for t, _, _ in children]},
        "links": [
            {
                "rel": "child",
                "href": href,
                "type": "application/json",
                "title": child.get("title") or TYPE_TITLES.get(t, t),
            }
            for t, href, child in children
        ],
    }
    with_metadata(out, meta)
    if public_base:
        base = public_base.rstrip("/")
        out["links"] += [
            {"rel": "self", "href": f"{base}/{COLLECTION_FILENAME}", "type": "application/json"},
            {"rel": "root", "href": f"{base}/{COLLECTION_FILENAME}", "type": "application/json"},
        ]
    return out
