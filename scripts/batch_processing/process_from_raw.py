#!/usr/bin/env python3
"""Zarr-v3-native pipeline: raw EK80 → EchoData → combine → Sv → denoise → MVBS/NASC → echograms.

Downloads raw .raw files from an Azure File Share, converts via echopype
(0.11.x + zarr 3), combines EchoData per day, computes Sv with depth, then
feeds into the standard post-processing stages (denoise → MVBS → NASC →
echograms → PMTiles).

Architecture (EchoData-first):
  Stage 1:  Discover raw files on Azure File Share
  Stage 2:  Download (parallel ThreadPool) + convert to EchoData Zarr
  Stage 3:  Combine EchoData per day+category (lazy via echopype)
  Stage 4:  Compute Sv + add_depth + merge GPS → save Sv Zarr
  Stage 5:  Denoise (background noise, impulse, transient, attenuation)
  Stage 6:  Seabed masking (optional)
  Stage 7:  MVBS (echopype compute_MVBS)
  Stage 8:  NASC (echopype compute_NASC)
  Stage 9:  Echograms
  Stage 10: PMTiles + COG
  Stage 11: Campaign aggregation

Usage:
    # Local test — single day (Jun 25, 24 files ≈ 2.9 GB)
    python process_from_raw.py --local-test

    # Custom date range
    python process_from_raw.py --local-test \\
        --start-date 2023-06-25 --end-date 2023-06-25

    # With custom calibration and output container
    python process_from_raw.py --local-test \\
        --calibration-file /path/to/calibration_values.xlsx \\
        --output-container my-test-run

Requires:
    pip install -e ".[echodata,echodata-viz]"   # echopype 0.11.x + zarr 3
    pip install azure-storage-file-share         # file share access
"""

from __future__ import annotations

import argparse
import gc
import logging
import os
import re
import sys
import tempfile
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import pandas as pd
from dotenv import load_dotenv

from oceanstream.echodata.time_correction import shift_datetime, shift_echodata_times

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
    force=True,
)
logger = logging.getLogger(__name__)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

# Suppress verbose Azure SDK logging
logging.getLogger("azure").setLevel(logging.WARNING)
logging.getLogger("azure.core.pipeline.policies.http_logging_policy").setLevel(
    logging.WARNING
)
logging.getLogger("adlfs").setLevel(logging.WARNING)

# Suppress verbose Dask / distributed logging — these produce millions of
# lines at INFO level (task events, heartbeats, memory status, serialisation)
# which overflow SSH sessions and crash the remote IDE.
for _noisy in (
    "distributed", "distributed.worker", "distributed.scheduler",
    "distributed.nanny", "distributed.comm", "distributed.batched",
    "dask", "bokeh", "tornado.access",
    "echopype", "fsspec", "zarr",
):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

import warnings
warnings.filterwarnings(
    "ignore",
    message="Running on a single-machine scheduler",
    category=UserWarning,
)

from config import PipelineConfig

# Import post-processing stages from the existing pipeline
from process_campaign import (
    _release_memory,
    group_files_by_day,
    run_denoising,
    run_echogram_generation,
    run_mvbs_computation,
    run_nasc_computation,
    run_pruning,
    run_seabed_masking,
    run_tiles_and_cog,
    run_campaign_aggregation,
    setup_dask_client,
)


# ═══════════════════════════════════════════════════════════════════════════
# STAGE 1: Discover raw files from Azure File Share
# ═══════════════════════════════════════════════════════════════════════════

# Regex to extract date from raw filenames like SD_TPOS2023_v03-Phase0-D20230625-T005958-0.raw
_RAW_DATE_RE = re.compile(r"D(\d{4})(\d{2})(\d{2})")
_RAW_TIME_RE = re.compile(r"T(\d{2})(\d{2})(\d{2})")


def _parse_raw_datetime(filename: str) -> Optional[datetime]:
    """Extract datetime from a raw EK80 filename."""
    dm = _RAW_DATE_RE.search(filename)
    if not dm:
        return None
    y, m, d = int(dm.group(1)), int(dm.group(2)), int(dm.group(3))
    tm = _RAW_TIME_RE.search(filename)
    if tm:
        hh, mm, ss = int(tm.group(1)), int(tm.group(2)), int(tm.group(3))
    else:
        hh = mm = ss = 0
    return datetime(y, m, d, hh, mm, ss)


def _read_ping_drops(path: Path) -> dict[str, dict[str, list[tuple[str, str]]]]:
    """The pings marked as bad data by hand in a ``--ping-drops-file``.

    Raises:
        ValueError: not ``{day: {category: [[start, end], ...]}}`` with ISO-8601 times.
    """
    import json

    import numpy as np
    from oceanstream.echodata.products import dropped_by_hand

    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not all(isinstance(c, dict) for c in data.values()):
        raise ValueError("expected {day: {category: [[start, end], ...]}}")
    drops: dict[str, dict[str, list[tuple[str, str]]]] = {}
    for day, categories in data.items():
        for category, stretches in categories.items():
            try:
                pairs = [(str(start), str(end)) for start, end in stretches]
            except (TypeError, ValueError) as e:
                raise ValueError(f"{day} {category}: each drop is [start, end]") from e
            # Reads every time, so a malformed one fails here rather than mid-run.
            dropped_by_hand(np.array([], dtype="datetime64[ns]"), pairs)
            drops.setdefault(day, {})[category] = pairs
    return drops


def _within_date_range(dt: Optional[datetime], cfg: PipelineConfig) -> bool:
    """Whether *dt* falls inside the configured range (undated files always pass)."""
    if dt is None:
        return True
    if cfg.start_date and dt < cfg.start_date:
        return False
    if cfg.end_date:
        end = cfg.end_date
        # If end is midnight, extend to end of day
        if end.hour == 0 and end.minute == 0 and end.second == 0:
            from datetime import timedelta

            end = end + timedelta(days=1) - timedelta(seconds=1)
        if dt > end:
            return False
    return True


def _discover_local_raw_files(cfg: PipelineConfig) -> list[tuple[str, dict]]:
    """List raw EK80 files from a mounted directory, filtered by date range.

    The first tuple element is the path relative to ``raw.local_source_dir``,
    matching how the file-share branch keys ``download_all_raw_files``.
    """
    root = cfg.raw.local_source_dir
    if root is None:
        raise ValueError("raw_source='local' requires raw.local_source_dir to be set.")
    root = Path(root)
    if not root.is_dir():
        raise ValueError(f"Raw directory does not exist: {root}")

    logger.info("Listing raw files from local directory %s", root)
    files_list: list[tuple[str, dict]] = []
    for path in root.rglob("*.raw"):
        if not path.is_file():
            continue
        dt = shift_datetime(_parse_raw_datetime(path.name), cfg.raw.ping_time_offset_s)
        if not _within_date_range(dt, cfg):
            continue
        rel = str(path.relative_to(root))
        files_list.append((
            rel,
            {
                "file_name": path.stem,
                "raw_filename": rel,
                "file_start_time": dt.isoformat() if dt else None,
                "file_size": path.stat().st_size,
            },
        ))

    files_list.sort(key=lambda x: x[1].get("file_start_time") or "")
    logger.info("After date filter: %d raw files", len(files_list))
    return files_list


def discover_raw_files(cfg: PipelineConfig) -> list[tuple[str, dict]]:
    """List raw EK80 files, filtered by date range.

    Reads from the Azure File Share, or from a mounted directory when
    ``cfg.raw_source == "local"``.

    Returns a list of (filename, record_dict) tuples compatible with
    group_files_by_day() and the downstream processing stages.
    """
    if getattr(cfg, "raw_source", "fileshare") == "local":
        return _discover_local_raw_files(cfg)

    from azure.storage.fileshare import ShareServiceClient

    conn_str = os.environ.get(
        "AZURE_STORAGE_CONNECTION_STRING",
        os.environ.get("AZ_SOURCE_CONNECTION_STRING", ""),
    )
    if not conn_str:
        raise ValueError(
            "Set AZURE_STORAGE_CONNECTION_STRING or AZ_SOURCE_CONNECTION_STRING "
            "to access the raw data file share."
        )

    svc = ShareServiceClient.from_connection_string(conn_str)
    share = svc.get_share_client(cfg.raw.file_share_name)
    dc = share.get_directory_client(cfg.raw.file_share_path)

    logger.info(
        "Listing raw files from file share %s/%s",
        cfg.raw.file_share_name,
        cfg.raw.file_share_path,
    )
    all_items = list(dc.list_directories_and_files())

    # Filter to .raw files only
    raw_files = [
        item
        for item in all_items
        if item["name"].endswith(".raw") and not item.get("is_directory", False)
    ]
    logger.info("Found %d .raw files in file share", len(raw_files))

    # Build records with datetime and apply date filter
    files_list: list[tuple[str, dict]] = []
    for item in raw_files:
        fname = item["name"]
        dt = shift_datetime(_parse_raw_datetime(fname), cfg.raw.ping_time_offset_s)

        if not _within_date_range(dt, cfg):
            continue

        rec = {
            "file_name": Path(fname).stem,
            "raw_filename": fname,
            "file_start_time": dt.isoformat() if dt else None,
            "file_size": item.get("size", 0),
        }
        files_list.append((fname, rec))

    files_list.sort(key=lambda x: x[1].get("file_start_time") or "")
    logger.info("After date filter: %d raw files", len(files_list))
    return files_list


# ═══════════════════════════════════════════════════════════════════════════
# STAGE 2: Convert raw → EchoData → calibrate → compute Sv
# ═══════════════════════════════════════════════════════════════════════════


def _download_raw_file(
    filename: str,
    cfg: PipelineConfig,
    directory_client=None,
) -> Path:
    """Download a single .raw file from Azure File Share to local disk.

    Parameters
    ----------
    directory_client : ShareDirectoryClient, optional
        Pre-built directory client to reuse across downloads.
        When None, a new client is created per call (legacy behaviour).
    """
    local_dir = cfg.raw.local_raw_dir
    local_dir.mkdir(parents=True, exist_ok=True)
    local_path = local_dir / filename

    if local_path.exists():
        logger.info("  Raw file already cached: %s", local_path)
        return local_path

    if directory_client is None:
        from azure.storage.fileshare import ShareServiceClient

        conn_str = os.environ.get(
            "AZURE_STORAGE_CONNECTION_STRING",
            os.environ.get("AZ_SOURCE_CONNECTION_STRING", ""),
        )
        svc = ShareServiceClient.from_connection_string(conn_str)
        share = svc.get_share_client(cfg.raw.file_share_name)
        directory_client = share.get_directory_client(cfg.raw.file_share_path)

    fc = directory_client.get_file_client(filename)

    logger.info("  Downloading %s...", filename)
    download = fc.download_file()
    with open(local_path, "wb") as f:
        download.readinto(f)

    size_mb = local_path.stat().st_size / 1024 / 1024
    logger.info("  Downloaded %s (%.1f MB)", filename, size_mb)
    return local_path


def _clean_echodata_encoding(ed) -> None:
    """Clear variable encoding on all groups in an EchoData's DataTree.

    Prevents zarr v3 'Cannot specify both compressor and compressors' error
    when echopype's to_zarr adds new encoding on top of stale v2 encoding
    carried over from source zarr stores.
    """
    tree = ed._tree
    for group_path in tree.groups:
        node = tree[group_path] if group_path != "/" else tree
        ds = node.to_dataset(inherit=False)
        for var in ds.data_vars:
            ds[var].encoding.clear()
        for coord in ds.coords:
            ds[coord].encoding.clear()
        node.dataset = ds


def _strings_as_objects(ed) -> list[str]:
    """Hold a combined EchoData's text variables as Python ``str`` objects again.

    zarr 3.4 reads variable-length strings back as numpy's ``StringDType``, while xarray 2026.7
    declares them ``object`` and marks them as strings. Combining the day's lazily opened files
    drops that mark, so the write makes xarray infer a type from the values, and it fails with
    "infer_type must be called on a dtype=object array" (``transmit_type`` on TPOS 2023 EK80
    days). Loads only those variables, which xarray would load to infer their type anyway.
    Returns the variables it changed.
    """
    import numpy as np  # noqa: PLC0415

    changed = []
    tree = ed._tree
    for group_path in tree.groups:
        node = tree[group_path] if group_path != "/" else tree
        ds = node.to_dataset(inherit=False)
        coords, data = {}, {}
        for name in [*ds.data_vars, *ds.coords]:
            var = ds[name]
            if var.dtype.kind != "O":
                continue
            values = np.asarray(var.values)
            if values.dtype.kind == "T":
                (coords if name in ds.coords else data)[name] = var.copy(data=values.astype(object))
        if coords or data:
            node.dataset = ds.assign_coords(coords).assign(data)
            changed += [f"{group_path.rstrip('/')}/{name}" for name in [*coords, *data]]
    if changed:
        logger.info("  Text held as Python str for the write: %s", ", ".join(changed))
    return changed


def download_all_raw_files(
    files_list: list[tuple[str, dict]],
    cfg: PipelineConfig,
) -> dict[str, Path]:
    """Download all raw files in parallel using ThreadPoolExecutor.

    Creates a single Azure FileShare directory client and shares it
    across all download threads to avoid per-file client overhead.
    With ``raw_source == "local"`` nothing is copied — the mounted paths
    are returned as-is.

    Returns dict mapping raw_filename → local_path.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    local_paths: dict[str, Path] = {}

    if getattr(cfg, "raw_source", "fileshare") == "local":
        root = Path(cfg.raw.local_source_dir)
        for raw_filename, _rec in files_list:
            path = root / raw_filename
            if path.exists():
                local_paths[raw_filename] = path
            else:
                logger.error("Raw file missing from %s: %s", root, raw_filename)
        logger.info("Using %d/%d local raw files", len(local_paths), len(files_list))
        return local_paths

    max_workers = min(cfg.raw.download_workers, len(files_list))

    # Create a shared directory client once for all downloads
    from azure.storage.fileshare import ShareServiceClient

    conn_str = os.environ.get(
        "AZURE_STORAGE_CONNECTION_STRING",
        os.environ.get("AZ_SOURCE_CONNECTION_STRING", ""),
    )
    svc = ShareServiceClient.from_connection_string(conn_str)
    share = svc.get_share_client(cfg.raw.file_share_name)
    dir_client = share.get_directory_client(cfg.raw.file_share_path)

    logger.info("Downloading %d raw files with %d threads", len(files_list), max_workers)

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {}
        for raw_filename, rec in files_list:
            fut = pool.submit(
                _download_raw_file, raw_filename, cfg, directory_client=dir_client
            )
            futures[fut] = raw_filename

        for fut in as_completed(futures):
            raw_filename = futures[fut]
            try:
                local_paths[raw_filename] = fut.result()
            except Exception as e:
                logger.error("Download failed %s: %s", raw_filename, e)

    logger.info("Downloaded %d/%d files", len(local_paths), len(files_list))
    return local_paths


def convert_and_save_echodata(
    local_raw_path: Path,
    file_record: dict,
    cfg: PipelineConfig,
    echodata_dir: Path,
) -> tuple[str, str, str]:
    """Convert one raw file → EchoData → calibrate → save EchoData Zarr.

    Does NOT compute Sv — that happens after day-level combine (Stage 4).
    Returns (pulse_category, echodata_zarr_path, file_name).
    """
    from echopype.convert.api import open_raw

    file_name = file_record["file_name"]

    ed_zarr_path = echodata_dir / f"{file_name}.zarr"
    if cfg.raw.reuse_converted and ed_zarr_path.is_dir():
        from echopype import open_converted

        from oceanstream.echodata.compute.sv import needs_reconversion

        reused = open_converted(str(ed_zarr_path), chunks={})
        category = ("unknown" if needs_reconversion(reused)
                    else _detect_pulse_category(reused, cfg.raw.fm_channels))
        if category != "unknown":
            logger.info("  Reusing converted EchoData: %s [%s]", ed_zarr_path, category)
            return category, str(ed_zarr_path), file_name

    # Step 1: Convert to EchoData
    logger.info("  Converting %s → EchoData", file_name)
    echodata = open_raw(str(local_raw_path), sonar_model=cfg.raw.sonar_model)
    if cfg.raw.ping_time_offset_s:
        logger.info("  Shifting every timestamp by %+.0f s (recorder clock)",
                    cfg.raw.ping_time_offset_s)
        echodata = shift_echodata_times(echodata, cfg.raw.ping_time_offset_s)

    if echodata.beam is None:
        logger.warning("  No beam data in %s — skipping", file_name)
        return "unknown", "", file_name

    from oceanstream.echodata.compute.sv import beam_groups

    echodata, passive = _drop_passive_channels(echodata)
    if passive:
        logger.info("  Passive channels left out: %s", ", ".join(passive))
    if not beam_groups(echodata):
        logger.warning("  Only passive channels in %s — skipping", file_name)
        return "unknown", "", file_name

    if cfg.raw.max_range_m > 0:
        echodata = _crop_echodata_range(echodata, cfg.raw.max_range_m)

    # Step 2: Apply calibration (mutates EchoData beam groups in-place)
    if cfg.raw.calibration_file:
        from oceanstream.echodata.calibrate import apply_calibration

        logger.info("  Applying calibration from %s", cfg.raw.calibration_file)
        echodata = apply_calibration(echodata, Path(cfg.raw.calibration_file))

    # Detect pulse category from transmit_duration_nominal
    category = _detect_pulse_category(echodata, cfg.raw.fm_channels)

    # Step 3: Save EchoData to local Zarr (intermediate artifact)
    logger.info("  Saving EchoData: %s [%s]", ed_zarr_path, category)
    _clean_echodata_encoding(echodata)
    echodata.to_zarr(str(ed_zarr_path), overwrite=True)

    del echodata
    _release_memory()

    return category, str(ed_zarr_path), file_name


def _drop_passive_channels(echodata):
    """Leave out the channels that only listen, and blank the passive pings of the others.

    An EK80 channel in passive mode (``channel_mode`` other than 0) transmits nothing, so
    its samples are noise and Sv computed from them as echoes means nothing. On Falkor (too)
    the 333 kHz channel is passive on every 2026 cruise (and 120 and 200 kHz on FKt260415
    2026-04-16/17); it records 335,069 samples a ping, about 6 km, against 23,932 for the
    longest active channel (18 kHz, 1.5 km), and as ``range_sample`` is shared it made
    every channel's pings 14 times larger.

    A channel passive on every ping of the file is dropped from every group, and a beam
    group left without channels is removed (EX1903L2's first files hold a passive WBT
    38 kHz alone in a complex CW group); ``Sonar`` keeps listing it, as echopype finds a
    group by its position there. On a channel passive on some pings only, those pings are
    blanked. ``range_sample`` is then cut after the last sample a remaining channel
    recorded. Returns the EchoData and the names of the channels dropped.
    """
    import numpy as np

    from oceanstream.echodata.compute.sv import beam_groups

    groups = beam_groups(echodata)
    # A channel can sit in more than one group (CW and FM pings); it is passive only if it
    # never transmits in any of them.
    passive, active = set(), set()
    any_passive = False
    for group in groups:
        beam = echodata[group]
        if "channel_mode" not in beam:
            continue
        mode = beam["channel_mode"]
        passive_ping = mode.notnull() & (mode != 0)
        active_ping = mode.notnull() & (mode == 0)
        any_passive |= bool(passive_ping.any())
        channels = [str(c) for c in beam["channel"].values]
        passive.update(c for c, p in zip(channels, passive_ping.any("ping_time").values) if p)
        active.update(c for c, a in zip(channels, active_ping.any("ping_time").values) if a)
    dropped = sorted(passive - active)
    if not dropped and not any_passive:
        return echodata, []
    for group in echodata.group_paths:
        ds = echodata[group]
        if ds is None or "channel" not in ds.dims:
            continue
        drop = [c for c in ds["channel"].values if str(c) in dropped]
        if drop:
            echodata[group] = ds.drop_sel(channel=drop)
    for group in groups:
        if not echodata[group].sizes.get("channel", 0):
            _remove_group(echodata, group)
    groups = beam_groups(echodata)
    for group in groups:
        ds = echodata[group]
        if ds is None or "channel_mode" not in ds or "range_sample" not in ds.dims:
            continue
        m = ds["channel_mode"]
        listening = m.notnull() & (m != 0)
        if bool(listening.any()):
            for name, var in ds.data_vars.items():
                if "range_sample" in var.dims and {"channel", "ping_time"} <= set(var.dims):
                    ds[name] = var.where(~listening).transpose(*var.dims).astype(var.dtype)
        if "backscatter_r" in ds and ds.sizes.get("channel", 0):
            data = ds["backscatter_r"]
            recorded = data.notnull().any(dim=[d for d in data.dims if d != "range_sample"]).values
            n_keep = int(np.flatnonzero(recorded)[-1]) + 1 if recorded.any() else 0
            if n_keep < ds.sizes["range_sample"]:
                logger.info("  %s: %d → %d range samples without the passive channels",
                            group, ds.sizes["range_sample"], n_keep)
                ds = ds.isel(range_sample=slice(0, n_keep))
        echodata[group] = ds
    return echodata, dropped


def _remove_group(echodata, group: str) -> None:
    """Delete *group* (e.g. ``Sonar/Beam_group2``) from the EchoData tree."""
    tree = getattr(echodata, "_tree", None)
    if tree is None:  # a stand-in mapping, as in the unit tests
        del echodata[group]
        return
    parent, name = group.rsplit("/", 1)
    del tree[parent][name]


def _crop_echodata_range(echodata, max_range_m: float):
    """Drop range samples beyond *max_range_m* from every beam group.

    ``range_sample`` is shared by all channels while the sample interval is
    not, so the dimension is cut where the channel with the shortest interval
    reaches *max_range_m* and the other channels are set to NaN beyond their
    own sample count for that range.
    """
    import numpy as np

    from oceanstream.echodata.compute.sv import beam_groups

    sound_speed = float(echodata["Environment"]["sound_speed_indicative"].values.flat[0])
    for group in beam_groups(echodata):
        beam = echodata[group]
        if ("range_sample" not in beam.dims or "sample_interval" not in beam
                or not beam.sizes.get("channel", 0)):
            continue
        sample_interval = beam["sample_interval"].min("ping_time")
        n_keep = np.ceil(max_range_m / (sample_interval * sound_speed / 2))
        n_max = int(n_keep.max())
        if n_max >= beam.sizes["range_sample"] and bool((n_keep == n_max).all()):
            continue
        logger.info(
            "  Cropping %s to %.0f m: %d → %d range samples",
            group, max_range_m, beam.sizes["range_sample"], min(n_max, beam.sizes["range_sample"]),
        )
        beam = beam.isel(range_sample=slice(0, n_max))
        within_range = beam["range_sample"] < n_keep
        for name, var in beam.data_vars.items():
            if "range_sample" in var.dims:
                beam[name] = var.where(within_range).transpose(*var.dims).astype(var.dtype)
                beam[name].attrs = var.attrs
        echodata[group] = beam
    return echodata


def _detect_pulse_category(echodata, fm_channels: str = "skip") -> str:
    """Detect short_pulse vs long_pulse from transmit_duration_nominal; FM pings are broadband.

    With *fm_channels* "include", a file with FM and CW channels takes the category of its
    CW channels, so it joins the day's CW files; a file with FM channels only is broadband.
    It also reads every CW beam group, not only the first: EX1903L2 2019-06-21 13:22-21:01
    has the WBT 70 kHz alone in a complex CW group at 2.048 ms, beside the GPTs' power group
    at 1.024 ms, and its files would otherwise be long pulse apart from the rest of the day.
    """
    import numpy as np

    from oceanstream.echodata.compute.sv import beam_group_kinds

    try:
        kinds = beam_group_kinds(echodata)
        cw = [group for group, (_, waveform) in kinds.items() if waveform == "CW"]
        groups = [next(iter(kinds))]  # the first group left after the passive drop
        beam = echodata[groups[0]]
        if "transmit_type" in beam and np.isin(beam.transmit_type.values, ["LFM", "FMD"]).any():
            if fm_channels != "include" or not cw:
                return "broadband"
            groups = cw
        elif len(cw) < len(kinds) and fm_channels != "include":
            return "broadband"
        elif fm_channels == "include" and cw:
            groups = cw
        beams = [echodata[g] for g in groups]
        first_ping = np.concatenate([
            np.atleast_1d(b.transmit_duration_nominal.isel(ping_time=0).values.astype(float))
            for b in beams])
        # If any channel has 200 kHz, it's short pulse
        freqs = np.concatenate([np.atleast_1d(b.frequency_nominal.values) for b in beams])
        has_200k = any(np.isclose(f, 200_000.0) for f in freqs)
        if has_200k:
            return "short_pulse"
        # Check duration: short ≈ 1.024ms, long ≈ 2.048ms
        if any(d < 1.5e-3 for d in first_ping):
            return "short_pulse"
        return "long_pulse"
    except Exception:
        return "unknown"


def process_raw_files(
    files_list: list[tuple[str, dict]],
    cfg: PipelineConfig,
    echodata_dir: Path,
    gps_df: pd.DataFrame | None = None,
) -> list[tuple[str, str, str]]:
    """Download and convert raw files to EchoData Zarrs.

    Downloads in batches to limit disk usage, then converts sequentially.
    Each raw file is deleted after conversion to free disk space.

    Returns list of (category, echodata_zarr_path, file_name).
    """
    results = []
    total = len(files_list)
    batch_size = min(cfg.raw.download_batch_size, total)

    pool = None
    if cfg.raw.sv_per_file and cfg.raw.sv_workers > 1:
        import multiprocessing as mp
        from concurrent.futures import ProcessPoolExecutor

        pool = ProcessPoolExecutor(max_workers=cfg.raw.sv_workers, mp_context=mp.get_context("spawn"))
        logger.info("Converting and calibrating %d files with %d processes", total, cfg.raw.sv_workers)
        if getattr(cfg, "raw_source", "") == "local":
            batch_size = total  # nothing to download: keep every process busy
    try:
        _process_batches(files_list, cfg, echodata_dir, gps_df, results, batch_size, pool)
    finally:
        if pool is not None:
            pool.shutdown()

    successful = sum(1 for _, zp, _ in results if zp)
    logger.info("Converted %d/%d files to EchoData", successful, total)
    return results


def _convert_and_sv(local_raw_path: Path, rec: dict, cfg: PipelineConfig, echodata_dir: Path,
                    gps_df: pd.DataFrame | None) -> tuple[str, str, str]:
    """One file of --sv-per-file in a worker process: convert, then Sv."""
    import dask

    # Several of these run at once; keep each to a couple of threads.
    dask.config.set(scheduler="threads", num_workers=2)
    category, path, name = convert_and_save_echodata(local_raw_path, rec, cfg, echodata_dir)
    if path:
        path = _sv_for_file(path, rec, cfg, echodata_dir, gps_df)
    return category, path, name


def _process_batches(files_list, cfg, echodata_dir, gps_df, results, batch_size, pool) -> None:  # noqa: PLR0913
    """Stage 2 batch loop: download each batch, then convert it (in *pool* when given)."""
    from concurrent.futures import as_completed

    total = len(files_list)
    for batch_start in range(0, total, batch_size):
        batch = files_list[batch_start:batch_start + batch_size]
        logger.info("Download batch %d-%d/%d", batch_start + 1, batch_start + len(batch), total)

        # Download this batch in parallel
        local_paths = download_all_raw_files(batch, cfg)

        if pool is not None:
            futures = {}
            for raw_filename, rec in batch:
                if raw_filename not in local_paths:
                    logger.error("  File %s not downloaded — skipping", rec["file_name"])
                    results.append(("unknown", "", rec["file_name"]))
                    continue
                futures[pool.submit(_convert_and_sv, local_paths[raw_filename], rec, cfg,
                                    echodata_dir, gps_df)] = (raw_filename, rec)
            for done, fut in enumerate(as_completed(futures), 1):
                raw_filename, rec = futures[fut]
                try:
                    results.append(fut.result())
                    logger.info("Converted %d/%d: %s", batch_start + done, total, rec["file_name"])
                except Exception as e:
                    logger.error("  FAILED: %s — %s", rec["file_name"], e)
                    results.append(("unknown", "", rec["file_name"]))
                finally:
                    if cfg.raw.delete_raw_after_convert or (
                            not cfg.keep_raw and getattr(cfg, "raw_source", "fileshare") != "local"):
                        local_paths[raw_filename].unlink(missing_ok=True)
            continue

        # Convert each file in the batch
        for idx, (raw_filename, rec) in enumerate(batch, batch_start + 1):
            if raw_filename not in local_paths:
                logger.error("  File %s not downloaded — skipping", rec["file_name"])
                results.append(("unknown", "", rec["file_name"]))
                continue

            logger.info("Converting file %d/%d: %s", idx, total, rec["file_name"])
            try:
                result = convert_and_save_echodata(
                    local_raw_path=local_paths[raw_filename],
                    file_record=rec,
                    cfg=cfg,
                    echodata_dir=echodata_dir,
                )
                if cfg.raw.sv_per_file and result[1]:
                    result = (result[0], _sv_for_file(result[1], rec, cfg, echodata_dir, gps_df),
                              result[2])
                results.append(result)
            except Exception as e:
                logger.error("  FAILED: %s — %s", rec["file_name"], e)
                results.append(("unknown", "", rec["file_name"]))
            finally:
                # Delete raw file after conversion to free disk space.
                # Never touch files on a read-only local raw mount.
                if cfg.raw.delete_raw_after_convert or (
                        not cfg.keep_raw and getattr(cfg, "raw_source", "fileshare") != "local"):
                    local_paths[raw_filename].unlink(missing_ok=True)


# ═══════════════════════════════════════════════════════════════════════════
# STAGE 3: Combine EchoData per day (lazy)
# ═══════════════════════════════════════════════════════════════════════════


def _files_with_common_channels(files: list[tuple[str, tuple, int]]) -> tuple[list[str], list[str]]:
    """Paths to combine, and paths to skip, when a day's files disagree on channels.

    *files* holds (path, channels, pings) per file. echopype combines only files with
    the same channels, and a few files of a day can hold fewer: on RR2205 the EK80
    wrote 0.5-1.4 MB files seconds apart while starting up. The channel set with the
    most pings wins; files with any other set are skipped.
    """
    pings: dict[tuple, int] = {}
    for _, channels, n in files:
        pings[channels] = pings.get(channels, 0) + n
    if len(pings) <= 1:
        return [path for path, _, _ in files], []
    best = max(pings, key=pings.get)
    keep = [path for path, channels, _ in files if channels == best]
    skip = [path for path, channels, _ in files if channels != best]
    return keep, skip


def _encode_mode_of(ed) -> str:
    """"complex" when the EchoData holds complex samples, else "power".

    With FM channels, the beam groups' kinds instead (e.g. "complex_FM+power"): such files
    are calibrated group by group.
    """
    from oceanstream.echodata.compute.sv import beam_group_kinds

    kinds = beam_group_kinds(ed)
    if any(waveform == "FM" for _, waveform in kinds.values()):
        return "+".join(sorted({f"{encode}_FM" if waveform == "FM" else encode
                                for encode, waveform in kinds.values()}))
    beam = ed["Sonar/Beam_group1"]
    return "complex" if beam is not None and "backscatter_i" in beam.data_vars else "power"


def _recording_order(path: str) -> tuple[str, str]:
    """Sort key: the file's D<date>-T<time> stamp, then its name.

    Sorting by name alone breaks when the file prefix changes during a day (HB2401
    2024-02-15: HB-D20240215-T145956 ... then D20240215-T183215 ...), and echopype
    refuses to combine files out of time order.
    """
    name = Path(path).name
    stamp = re.search(r"D(\d{8})-T(\d{6})", name)
    return (stamp.group(1) + stamp.group(2) if stamp else "", name)


def _static_platform(ed):
    """The ``Platform`` variables without a time dimension (drop keel, water level), or None."""
    try:
        platform = ed["Platform"]
    except KeyError:
        return None
    if platform is None:
        return None
    static = [name for name, var in platform.data_vars.items()
              if not any(str(dim).startswith(("time", "ping_time")) for dim in var.dims)]
    return platform[static].reset_coords(drop=True)


def _same(a, b, attrs: bool = True) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return a.identical(b) if attrs else a.equals(b)


def _vendor_settings(ed):
    """``Vendor_specific`` as compared between files: without ``filter_time``.

    oceanstream-echopype 0.11.1a4 stamps each file's filter tables with ``filter_time``,
    the time of that file's filter record, so it differs between files whose filters are
    the same.
    """
    vendor = ed["Vendor_specific"]
    if vendor is None or "filter_time" not in vendor.coords:
        return vendor
    return vendor.drop_vars("filter_time")


def _single_filter_time(ed) -> bool:
    """Keep only the first ``filter_time`` of a combined EchoData whose files had the same
    filters; True when it did.

    combine_echodata stacks each file's filter tables along ``filter_time``, and compute_Sv
    then calibrates every channel file by file and merges the pieces. The files of a part
    have the same filters (``_split_by_vendor_settings``), so one set stands for all of
    them and the day is calibrated in one piece, as with oceanstream-echopype 0.11.1a3.
    """
    vendor = ed["Vendor_specific"]
    if vendor is None or vendor.sizes.get("filter_time", 0) < 2:
        return False
    stacked = [name for name, var in vendor.data_vars.items() if "filter_time" in var.dims]
    tables = vendor[stacked].drop_vars("filter_time")
    first = tables.isel(filter_time=0)
    if not all(tables.isel(filter_time=i).equals(first)
               for i in range(1, vendor.sizes["filter_time"])):
        return False
    ed["Vendor_specific"] = vendor.isel(filter_time=[0])
    return True


def _split_by_vendor_settings(members: list[tuple[str, object]]) -> list[list[tuple[str, object]]]:
    """Files grouped by identical settings, in order: the ``Vendor_specific`` group
    (filters, decimation; not the time of the filter record) and the ``Platform``
    variables that have no time dimension.

    echopype refuses to combine files whose filter settings differ, e.g. when the
    transceiver settings change during the day, or whose drop keel offset differs, when
    the drop keel is moved (HB2202 2022-03-01).
    """
    parts: list[list[tuple[str, object]]] = []
    for path, ed in members:
        vendor, platform = _vendor_settings(ed), _static_platform(ed)
        for part in parts:
            ref = part[0][1]
            if (_same(vendor, _vendor_settings(ref))
                    and _same(platform, _static_platform(ref), attrs=False)):
                part.append((path, ed))
                break
        else:
            parts.append([(path, ed)])
    return parts


def _combine_parts(
    groups: dict[str, list[tuple[str, object]]], day_key: str, category: str,
) -> list[tuple[str, list[tuple[str, object]]]]:
    """(Zarr name suffix, files) for each set of files that can be combined together.

    Files whose filter settings differ cannot be combined either: each set of settings
    is combined on its own, and their Sv joined in stage 4 like the sample types.
    """
    parts: list[tuple[str, list[tuple[str, object]]]] = []
    for mode, members in groups.items():
        settings = _split_by_vendor_settings(members)
        if len(settings) > 1:
            logger.info("  %s/%s %s files change filter or platform settings during the day: %s — "
                        "combined apart", day_key, category, mode,
                        ", ".join(str(len(s)) for s in settings))
        mode_suffix = f"-{mode}" if len(groups) > 1 else ""
        for i, part in enumerate(settings):
            parts.append((mode_suffix + (f"-{i + 1}" if len(settings) > 1 else ""), part))
    return parts


def combine_echodata_day(
    ed_zarr_paths: list[str],
    day_key: str,
    category: str,
    echodata_dir: Path,
) -> str | list[str]:
    """Combine per-file EchoData Zarrs into one per-day EchoData Zarr.

    A day whose files hold different sample types (complex and power/angle), or whose
    filter settings change, gives one Zarr per type and set of settings, returned as a list.

    Follows echopype's recommended pattern:
    1. Open each EchoData Zarr lazily (chunks={})
    2. combine_echodata() — graph/metadata operation, no data loads
    3. Save combined EchoData to Zarr (materializes on write)

    Returns the combined EchoData zarr path.
    """
    import echopype as ep

    logger.info("Combining %d EchoData files for %s/%s", len(ed_zarr_paths), day_key, category)

    ed_list = []
    ordered = sorted(ed_zarr_paths, key=_recording_order)
    for zarr_path in ordered:
        ed = ep.open_converted(zarr_path, chunks={})
        # The raw configuration XML embeds transceiver status text that changes
        # when the transceiver restarts (e.g. after a power drop). It would
        # make combine_echodata reject files whose filter parameters match.
        if "config_xml" in ed["Vendor_specific"]:
            ed["Vendor_specific"] = ed["Vendor_specific"].drop_vars("config_xml")
        ed_list.append(ed)

    beam_channels = []
    for zarr_path, ed in zip(ordered, ed_list, strict=True):
        group = ed["Platform"] if ed["Platform"] is not None and "channel" in ed["Platform"].coords \
            else ed["Sonar/Beam_group1"]
        channels = tuple(sorted(str(c) for c in group["channel"].values)) if group is not None else ()
        beam = ed["Sonar/Beam_group1"]
        n_pings = int(beam.sizes.get("ping_time", 0)) if beam is not None else 0
        beam_channels.append((zarr_path, channels, n_pings))
    keep, skip = _files_with_common_channels(beam_channels)
    if skip:
        for path, channels, n in beam_channels:
            if path in skip:
                logger.warning("  Skipping %s for %s/%s: %d pings on channels %s, unlike the "
                               "day's other files", Path(path).name, day_key, category, n,
                               list(channels))

    # Files with complex samples and files with power/angle samples cannot be combined;
    # each kind is combined on its own and their Sv joined in stage 4.
    groups: dict[str, list[tuple[str, object]]] = {}
    for (path, _, _), ed in zip(beam_channels, ed_list, strict=True):
        if path in keep:
            groups.setdefault(_encode_mode_of(ed), []).append((path, ed))
    if len(groups) > 1:
        logger.info("  %s/%s mixes sample types: %s — combined apart", day_key, category,
                    ", ".join(f"{len(g)} {mode}" for mode, g in groups.items()))

    parts = _combine_parts(groups, day_key, category)
    outputs = []
    for suffix, members in parts:
        if len(members) == 1:
            logger.info("  Single file for %s/%s%s — no combine needed", day_key, category, suffix)
            outputs.append(members[0][0])
            continue
        ed_combined = ep.combine_echodata([ed for _, ed in members])
        if _single_filter_time(ed_combined):
            logger.info("  %d files share one set of filters: calibrated as one", len(members))
        combined_zarr = str(echodata_dir / f"{day_key}--{category}--combined{suffix}.zarr")
        logger.info("  Saving combined EchoData: %s", combined_zarr)
        _strings_as_objects(ed_combined)
        _clean_echodata_encoding(ed_combined)
        ed_combined.to_zarr(combined_zarr, overwrite=True)
        outputs.append(combined_zarr)
        del ed_combined
    del ed_list, groups, parts
    _release_memory()

    # Delete per-file EchoData Zarrs to free disk space
    import shutil
    removed = 0
    for zarr_path in ed_zarr_paths:
        p = Path(zarr_path)
        if zarr_path not in outputs and p.exists() and p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
            removed += 1
    if removed:
        logger.info("  Cleaned up %d per-file EchoData Zarrs", removed)

    return outputs[0] if len(outputs) == 1 else outputs


def run_echodata_combine(
    file_results: list[tuple[str, str, str]],
    files_list: list[tuple[str, dict]],
    cfg: PipelineConfig,
    echodata_dir: Path,
) -> dict[str, dict[str, str]]:
    """Group file EchoData results by day+category and combine.

    Returns: {day_key: {category: combined_echodata_zarr_path}}
    """
    day_groups = group_files_by_day(files_list, cfg.days_to_combine)

    file_info = {}
    for category, zarr_path, file_name in file_results:
        if zarr_path:
            file_info[file_name] = (category, zarr_path)

    day_echodata: dict[str, dict[str, str]] = {}

    for day_key, day_files in day_groups.items():
        by_category: dict[str, list[str]] = defaultdict(list)
        for _, rec in day_files:
            fn = rec["file_name"]
            if fn in file_info:
                cat, zp = file_info[fn]
                by_category[cat].append(zp)
        # FM files recorded among CW ones (the Saildrones' daily chirp) cannot be combined
        # with them; they are processed only when asked for.
        if "broadband" in by_category and "broadband" not in cfg.expected_categories:
            logger.info("  %s: %d broadband (FM) file(s) skipped, not in --expected-categories",
                        day_key, len(by_category.pop("broadband")))

        day_echodata[day_key] = {}

        if cfg.raw.sv_per_file:
            # Per-file Sv is joined in stage 4; nothing to combine.
            for category, zarr_paths in by_category.items():
                day_echodata[day_key][category] = sorted(zarr_paths)
                logger.info("  %s/%s: Sv of %d files", day_key, category, len(zarr_paths))
            continue

        if cfg.category_parallel and len(by_category) > 1:
            from concurrent.futures import ThreadPoolExecutor, as_completed

            with ThreadPoolExecutor(max_workers=len(by_category)) as pool:
                futures = {}
                for category, zarr_paths in by_category.items():
                    fut = pool.submit(
                        combine_echodata_day,
                        ed_zarr_paths=zarr_paths,
                        day_key=day_key,
                        category=category,
                        echodata_dir=echodata_dir,
                    )
                    futures[fut] = category
                for fut in as_completed(futures):
                    cat = futures[fut]
                    day_echodata[day_key][cat] = fut.result()
        else:
            for category, zarr_paths in by_category.items():
                combined_zarr = combine_echodata_day(
                    ed_zarr_paths=zarr_paths,
                    day_key=day_key,
                    category=category,
                    echodata_dir=echodata_dir,
                )
                day_echodata[day_key][category] = combined_zarr

    logger.info("EchoData combine complete: %d days", len(day_echodata))
    return day_echodata


# ═══════════════════════════════════════════════════════════════════════════
# GPS: Download GeoParquet from Azure + linear interpolation
# ═══════════════════════════════════════════════════════════════════════════


def download_gps_geoparquet(cfg: PipelineConfig) -> pd.DataFrame | None:
    """Load GPS GeoParquet and return a normalised DataFrame.

    Reads all .parquet / .geoparquet files under ``{gps_container}/{gps_blob_path}``
    in Azure Blob Storage, or under the local ``gps_dir`` when that is set
    (for hosts without cloud access), and normalises the schema to columns:
    ``lat``, ``lon``, ``dt``.

    Returns None if GPS is not configured or no data is found.
    """
    if getattr(cfg, "gps_dir", ""):
        return _load_gps_from_dir(cfg)
    if not cfg.gps_container:
        return None

    from azure.storage.blob import BlobServiceClient

    conn_str = os.environ.get(
        "AZURE_STORAGE_CONNECTION_STRING",
        os.environ.get("AZ_SOURCE_CONNECTION_STRING", ""),
    )
    if not conn_str:
        logger.warning("No Azure connection string — cannot download GPS data")
        return None

    blob_prefix = cfg.gps_blob_path or f"{cfg.cruise_id}/"
    logger.info("Downloading GPS GeoParquet from gpsdata/%s", blob_prefix)

    svc = BlobServiceClient.from_connection_string(conn_str)
    container_client = svc.get_container_client(cfg.gps_container)

    # List parquet blobs under the prefix
    blobs = [
        b for b in container_client.list_blobs(name_starts_with=blob_prefix)
        if b.name.endswith(".parquet") or b.name.endswith(".geoparquet")
    ]
    if not blobs:
        logger.warning("No parquet files found in %s/%s", cfg.gps_container, blob_prefix)
        return None

    logger.info("Found %d GPS parquet file(s)", len(blobs))

    frames: list[pd.DataFrame] = []
    for blob in blobs:
        logger.info("  Downloading %s (%.1f MB)", blob.name, blob.size / 1024 / 1024)
        tmp = tempfile.NamedTemporaryFile(suffix=".parquet", delete=False)
        try:
            data = container_client.download_blob(blob.name).readall()
            tmp.write(data)
            tmp.close()
            df = _read_gps_parquet(tmp.name)
            if df is not None and not df.empty:
                frames.append(df)
        except Exception as e:
            logger.error("  Failed to read %s: %s", blob.name, e)
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    return _finalise_gps(frames, cfg)


def _load_gps_from_dir(cfg: PipelineConfig) -> pd.DataFrame | None:
    """Read every .parquet / .geoparquet file under ``cfg.gps_dir``."""
    root = Path(cfg.gps_dir).expanduser()
    if not root.is_dir():
        logger.warning("GPS directory does not exist: %s", root)
        return None
    paths = sorted(
        p for p in root.rglob("*")
        if p.is_file() and p.suffix in (".parquet", ".geoparquet")
    )
    if not paths:
        logger.warning("No parquet files found in %s", root)
        return None

    logger.info("Reading %d GPS parquet file(s) from %s", len(paths), root)
    frames: list[pd.DataFrame] = []
    for path in paths:
        try:
            df = _read_gps_parquet(str(path))
            if df is not None and not df.empty:
                frames.append(df)
        except Exception as e:
            logger.error("  Failed to read %s: %s", path, e)
    return _finalise_gps(frames, cfg)


def _finalise_gps(frames: list[pd.DataFrame], cfg: PipelineConfig) -> pd.DataFrame | None:
    """Concatenate, de-duplicate and date-filter normalised GPS frames."""
    if not frames:
        logger.warning("No valid GPS data extracted from parquet files")
        return None

    gps_df = pd.concat(frames, ignore_index=True).sort_values("dt").reset_index(drop=True)
    gps_df = gps_df.drop_duplicates(subset=["dt"])

    # Filter to pipeline date range if configured
    if cfg.start_date:
        gps_df = gps_df[gps_df["dt"] >= cfg.start_date - timedelta(hours=2)]
    if cfg.end_date:
        end = cfg.end_date + timedelta(days=1, hours=2)
        gps_df = gps_df[gps_df["dt"] <= end]

    logger.info(
        "GPS loaded: %d points, time: %s → %s, lat: [%.2f, %.2f], lon: [%.2f, %.2f]",
        len(gps_df),
        gps_df["dt"].min(),
        gps_df["dt"].max(),
        gps_df["lat"].min(),
        gps_df["lat"].max(),
        gps_df["lon"].min(),
        gps_df["lon"].max(),
    )
    return gps_df


def _read_gps_parquet(path: str) -> pd.DataFrame | None:
    """Read a single GPS parquet file and normalise to lat/lon/dt columns.

    Handles both GeoParquet (with geometry Point column) and plain parquet
    with separate latitude/longitude columns.
    """
    try:
        import geopandas as gpd

        gdf = gpd.read_parquet(path)
        df = pd.DataFrame(gdf)
    except Exception:
        # Fall back to plain pandas if geopandas fails
        import pyarrow.parquet as pq

        table = pq.read_table(path)
        df = table.to_pandas()

    # Detect and normalise column names
    col_map = {}
    columns_lower = {c.lower(): c for c in df.columns}

    # Latitude
    for candidate in ("lat", "latitude", "lat_deg"):
        if candidate in columns_lower:
            col_map["lat"] = columns_lower[candidate]
            break

    # Longitude
    for candidate in ("lon", "longitude", "lng", "lon_deg"):
        if candidate in columns_lower:
            col_map["lon"] = columns_lower[candidate]
            break

    # Time
    for candidate in ("time", "dt", "datetime", "timestamp", "date_time"):
        if candidate in columns_lower:
            col_map["dt"] = columns_lower[candidate]
            break

    # If lat/lon not found, try to extract from geometry column
    if "lat" not in col_map or "lon" not in col_map:
        if "geometry" in df.columns:
            try:
                df["lat"] = df["geometry"].apply(lambda g: g.y if g else None)
                df["lon"] = df["geometry"].apply(lambda g: g.x if g else None)
                col_map["lat"] = "lat"
                col_map["lon"] = "lon"
            except Exception:
                pass

    if "lat" not in col_map or "lon" not in col_map or "dt" not in col_map:
        logger.warning(
            "Cannot identify lat/lon/time columns from: %s", list(df.columns)
        )
        return None

    result = pd.DataFrame({
        "lat": pd.to_numeric(df[col_map["lat"]], errors="coerce"),
        "lon": pd.to_numeric(df[col_map["lon"]], errors="coerce"),
        "dt": pd.to_datetime(df[col_map["dt"]], utc=True, errors="coerce").dt.tz_localize(None),
    })
    result = result.dropna(subset=["lat", "lon", "dt"])
    return result


def _interpolate_gps_linear(ds_Sv, gps_df: pd.DataFrame):
    """Linearly interpolate GPS lat/lon onto ds_Sv's ping_time.

    Matches echopype's add_location best practice:
      xr.DataArray.interp(method="linear", fill_value="extrapolate")
    """
    import xarray as xr

    gps_time = pd.DatetimeIndex(gps_df["dt"].values)

    lat_da = xr.DataArray(
        data=gps_df["lat"].values,
        dims=["gps_time"],
        coords={"gps_time": gps_time},
    )
    lon_da = xr.DataArray(
        data=gps_df["lon"].values,
        dims=["gps_time"],
        coords={"gps_time": gps_time},
    )

    ping_time = ds_Sv["ping_time"]

    lat_interp = lat_da.interp(
        gps_time=ping_time, method="linear",
        kwargs={"fill_value": "extrapolate"},
    ).drop_vars("gps_time")
    lon_interp = lon_da.interp(
        gps_time=ping_time, method="linear",
        kwargs={"fill_value": "extrapolate"},
    ).drop_vars("gps_time")

    # Drop pre-existing location variables to avoid conflicts
    for v in ("latitude", "longitude"):
        if v in ds_Sv.data_vars:
            ds_Sv = ds_Sv.drop_vars(v)
        if v in ds_Sv.coords:
            ds_Sv = ds_Sv.reset_coords(v, drop=True)

    ds_Sv["latitude"] = lat_interp
    ds_Sv["longitude"] = lon_interp
    ds_Sv["latitude"].attrs = {"long_name": "Latitude", "units": "degrees_north"}
    ds_Sv["longitude"].attrs = {"long_name": "Longitude", "units": "degrees_east"}

    return ds_Sv


# ═══════════════════════════════════════════════════════════════════════════
# STAGE 4: Compute Sv + add_depth + merge GPS → save Sv Zarr
# ═══════════════════════════════════════════════════════════════════════════


#: Sound speed assumed to turn sample counts into range before the CTD gives a better one.
NOMINAL_SOUND_SPEED = 1500.0


def _globe_casts(cfg: PipelineConfig, ed, ed_zarr_path: str, gps_df: pd.DataFrame | None):
    """The globe's water columns along the EchoData's track: (casts file, Sv note).

    The track is *gps_df* over the EchoData's pings and an hour either side, else the raw
    files' NMEA. The file is written next to the EchoData Zarr.
    """
    from datetime import timedelta

    import numpy as np

    from oceanstream.echodata.compute.sv import all_ping_times
    from oceanstream.echodata.environment.globe import GlobeSettings, track_casts

    times = pd.to_datetime(np.asarray(all_ping_times(ed)))
    fixes = None
    if gps_df is not None and not gps_df.empty:
        start, end = times.min() - timedelta(hours=1), times.max() + timedelta(hours=1)
        fixes = gps_df[(gps_df["dt"] >= start) & (gps_df["dt"] <= end)]
    if fixes is None or fixes.empty:
        fixes = _platform_gps(ed)
    settings = GlobeSettings(url=cfg.raw.globe_url, model=cfg.raw.globe_model,
                             insitu=cfg.raw.globe_insitu)
    path = Path(ed_zarr_path).with_name(f"{Path(ed_zarr_path).name.removesuffix('.zarr')}"
                                        "--globe-casts.nc")
    casts = track_casts(fixes if fixes is not None else pd.DataFrame(columns=["dt", "lat", "lon"]),
                        path, settings)
    logger.info("  Water from the globe (%s, %s): %s", settings.url, casts.model,
                ", ".join(f"{n} {kind}" for kind, n in casts.kinds.items() if n))
    return str(path), casts.describe(settings.url)


def _load_ctd(cfg: PipelineConfig, ed, ed_zarr_path: str = "",
              gps_df: pd.DataFrame | None = None):
    """CastProfiles for the day's channel frequencies and ranges, and the Sv note on them.

    From ``cfg.raw.ctd_file``, or from the globe along the track (``--water-from-globe``).
    """
    import numpy as np

    from oceanstream.echodata.compute.sv import all_ping_times, beam_groups, channel_frequencies
    from oceanstream.echodata.environment.ctd_casts import load_cchdo_ctd

    if cfg.raw.water_from_globe:
        path, note = _globe_casts(cfg, ed, ed_zarr_path, gps_df)
    else:
        path, note = cfg.raw.ctd_file, ""
    # FM channels take the water's absorption at the centre of their band.
    freqs = channel_frequencies(ed)
    longest = max(float(ed[g].sizes["range_sample"] * np.nanmax(ed[g]["sample_interval"].values)
                        * NOMINAL_SOUND_SPEED / 2) for g in beam_groups(ed))
    profiles = load_cchdo_ctd(path, freqs,
                              max_depth_m=cfg.raw.depth_offset + 1.05 * longest + 10)
    logger.info("  CTD: %d casts from %s, %s to %s", profiles.time.size, path,
                profiles.time.min(), profiles.time.max())
    pings = all_ping_times(ed)
    if not note:
        from oceanstream.echodata.environment.globe import casts_file_note

        hour = np.timedelta64(1, "h")
        note = casts_file_note(path, pings.min() - hour, pings.max() + hour)
    if not note:
        from oceanstream.echodata.environment.ctd_casts import casts_file_origin

        # Name where the casts come from, and how many lie among these pings: a cruise's
        # file holds all its casts, and each ping takes the two either side of it.
        origin = casts_file_origin(path)
        within = int(((profiles.time >= pings.min()) & (profiles.time <= pings.max())).sum())
        note = (f"Sound speed and absorption from the CTD casts in {os.path.basename(path)}"
                + (f" ({origin})" if origin else "")
                + f", {within} of its {profiles.time.size} casts between the first and last "
                "ping, each ping taking the casts either side of it, interpolated in time; "
                "Mackenzie (1981) sound speed and Francois-Garrison (1982) absorption, pH 8.0")
    return profiles, note


def _ctd_environment(ed_ch, channel: str, n_samples: int, ctd, cfg: PipelineConfig,
                     group: str = "Sonar/Beam_group1", fm: bool = False):
    """env_params for one channel from CTD casts, the absorption per ping, and the frequency.

    The values are given per ping (``time1`` = the channel's ping times), which echopype
    takes as they are. An FM channel (*fm*) takes them at the centre of its band.
    """
    import numpy as np
    import xarray as xr

    from oceanstream.echodata.compute.sv import band_centre
    from oceanstream.echodata.environment.ctd_casts import channel_environment

    beam = ed_ch[group]
    freq = (band_centre(beam, channel) if fm
            else float(beam["frequency_nominal"].values.ravel()[0]))
    pings = beam["ping_time"].values
    travel = n_samples * float(np.nanmax(beam["sample_interval"].values)) / 2
    max_range = travel * NOMINAL_SOUND_SPEED
    for _ in range(2):  # the range follows the sound speed it is averaged over
        speed, absorption = channel_environment(ctd, freq, pings, max_range_m=max_range,
                                                transducer_depth_m=cfg.raw.depth_offset)
        max_range = travel * float(np.mean(speed))
    coords = {"channel": [channel], "time1": pings}
    env = {
        "sound_speed": xr.DataArray(speed[None, :], dims=("channel", "time1"), coords=coords),
        "sound_absorption": xr.DataArray(absorption[None, :], dims=("channel", "time1"),
                                         coords=coords),
    }
    logger.info("    %.0f kHz: sound speed %.1f-%.1f m/s, absorption %.5f-%.5f dB/m over %.0f m",
                freq / 1e3, speed.min(), speed.max(), absorption.min(), absorption.max(), max_range)
    return env, absorption, freq


def _correct_absorption(sv_ch, ctd, freq: float, used, cfg: PipelineConfig):
    """Add 2 [A(d + r) - A(d)] - 2 r a_used to one channel's Sv (see ctd_casts)."""
    import numpy as np
    import xarray as xr

    from oceanstream.echodata.environment.ctd_casts import absorption_correction

    depth = cfg.raw.depth_offset

    def block(echo_range, times, absorption):
        shape = echo_range.shape
        flat = echo_range.reshape(-1, shape[-1])
        t = np.broadcast_to(times, shape[:-1]).reshape(-1)
        a = np.broadcast_to(absorption, shape[:-1]).reshape(-1)
        return absorption_correction(ctd, freq, t, flat, a, transducer_depth_m=depth).reshape(shape)

    chunks = {"ping_time": sv_ch["echo_range"].chunksizes.get("ping_time", -1)} \
        if sv_ch["echo_range"].chunks else None
    times = sv_ch["ping_time"].copy()
    used_da = xr.DataArray(np.asarray(used, dtype=float), dims="ping_time",
                           coords={"ping_time": sv_ch["ping_time"].values})
    if chunks:
        times, used_da = times.chunk(chunks), used_da.chunk(chunks)
    correction = xr.apply_ufunc(
        block, sv_ch["echo_range"], times, used_da,
        input_core_dims=[["range_sample"], [], []], output_core_dims=[["range_sample"]],
        dask="parallelized", output_dtypes=[np.float64],
    )
    sv_ch["Sv"] = (sv_ch["Sv"] + correction).assign_attrs(
        {**sv_ch["Sv"].attrs,
         "absorption": "Francois-Garrison absorption averaged from the transducer to each "
                       "sample, from CTD casts either side of the ping"})
    # sound_absorption keeps the channel's one value per ping, which no longer describes
    # this Sv; the noise estimators rebuild Sv's range terms from this instead.
    sv_ch["absorption_loss"] = (
        2 * sv_ch["sound_absorption"] * sv_ch["echo_range"] + correction
    ).transpose(*sv_ch["echo_range"].dims).assign_attrs(
        units="dB", long_name="Two-way absorption loss compensated in Sv",
        comment="2 x the absorption integrated from the transducer to each sample; noise "
                "estimates use it in place of 2 x sound_absorption x echo_range")
    return sv_ch


PULSE_DROPPED_ATTR = "pings_dropped_for_changing_pulse"


def _compute_sv_by_channel(ed_zarr_path: str, by_channel: dict, compute_kwargs: dict,
                           cfg: PipelineConfig, ctd=None, cal=None, modes: dict | None = None,
                           targets: dict | None = None):
    """Sv one channel at a time, for channels that ping in turn or with CTD casts.

    Each channel is calibrated on its own pings and recorded range only, then binned, and
    the channels are joined back on the union of their pings. Calibrating the shared,
    NaN-padded grid instead costs about 12 times the work and memory on RR2205. With
    *ctd* (CastProfiles), each channel's sound speed and absorption come from the casts,
    and Sv is corrected to the mean absorption along each sample's path before binning.
    *modes* gives each channel's encode mode, for files that mix complex and power/angle
    channels (see ``channel_encode_modes``). *targets* (``--fm-channels include``) gives
    each key of *by_channel* its (beam group, encode mode, waveform mode); FM channels
    are keyed and named ``<channel> FM`` (see ``_fm_targets``).
    """
    import echopype as ep
    import xarray as xr

    from oceanstream.echodata.compute.sv import (
        commonest_pulse,
        fill_cw_frequencies,
        fill_transmit_type,
        hold_environment,
        select_channel,
    )
    from oceanstream.echodata.waveform import FM_SUFFIX

    parts = []
    dropped = {}
    for key, pings in by_channel.items():
        ed_ch = ep.open_converted(ed_zarr_path, chunks={})
        waveform = None
        if targets:
            group, mode, waveform = targets[key]
            channel = key.removesuffix(FM_SUFFIX) if waveform == "FM" else key
        else:
            channel = key
            mode = modes[channel] if modes else None
            group = "Sonar/Beam_group2" if mode == "power" else "Sonar/Beam_group1"
        if "backscatter_i" in ed_ch[group]:
            kept = commonest_pulse(ed_ch[group], channel, pings)
            if kept.sum() < pings.sum():
                dropped[key] = int(pings.sum() - kept.sum())
                logger.warning("  %s: pulse changes; dropping %d of %d pings to keep the commonest",
                               key, dropped[key], int(pings.sum()))
                pings = kept
        n_samples = select_channel(ed_ch, channel, pings, group)
        fill_transmit_type(ed_ch)
        fill_cw_frequencies(ed_ch)
        hold_environment(ed_ch)
        ping_chunk = cfg.chunks.ping_time
        if waveform == "FM":
            # Pulse compression works on complex samples at the full rate: keep a chunk
            # about the size of a CW channel's.
            ping_chunk = max(16, ping_chunk * FM_CHUNK_REFERENCE_SAMPLES // max(n_samples, 1))
        ed_ch = ed_ch.chunk({"ping_time": ping_chunk, "range_sample": -1})
        logger.info("  %s: %d pings, %d range samples%s", key, int(pings.sum()), n_samples,
                    f" [{mode}{'/' + waveform if waveform else ''}]" if mode else "")
        kwargs, used = compute_kwargs, None
        if mode:
            kwargs = {**kwargs, "encode_mode": mode}
        if waveform:
            kwargs = {**kwargs, "waveform_mode": "BB" if waveform == "FM" else "CW"}
        if ctd is not None:
            env, used, freq = _ctd_environment(ed_ch, channel, n_samples, ctd, cfg, group,
                                               fm=waveform == "FM")
            kwargs = {**kwargs, "env_params": env}
        if cal is not None and waveform != "FM":
            # A case XML calibrates CW channels; an FM channel keeps the file's
            # frequency-dependent gain table.
            from oceanstream.echodata.calibrate.case_xml import case_cal_params

            kwargs = {**kwargs, "cal_params": case_cal_params(ed_ch[group], cal)}
        sv_ch = ep.calibrate.compute_Sv(ed_ch, **kwargs)
        if ctd is not None:
            sv_ch = _correct_absorption(sv_ch, ctd, freq, used, cfg)
        if targets:
            sv_ch = _label_waveform(sv_ch, ed_ch[group], channel, waveform)
        if cfg.raw.sv_range_bin_m > 0:
            sv_ch = _bin_sv_range(sv_ch, cfg.raw.sv_range_bin_m, cut_padding=False)
        parts.append(sv_ch)
    ds_Sv = xr.concat(parts, dim="channel", join="outer", data_vars="minimal",
                      coords="minimal", compat="override", combine_attrs="override")
    if cfg.raw.sv_range_bin_m > 0:
        # Each part records only its own channel's bin factor.
        import ast

        factors = {}
        for part in parts:
            factors.update(ast.literal_eval(part["Sv"].attrs.get("range_bin_samples", "{}")))
        ds_Sv["Sv"].attrs["range_bin_samples"] = str(factors)
    if dropped:
        ds_Sv["Sv"].attrs[PULSE_DROPPED_ATTR] = str(dropped)
    return ds_Sv


#: Range samples of a CW channel that ``--chunk-ping-time`` is sized for (EX1903L2's GPT
#: channels at 500 m); FM channels get proportionally fewer pings per chunk.
FM_CHUNK_REFERENCE_SAMPLES = 2604

#: Channel coordinates of Sv from ``--fm-channels include``.
WAVEFORM_COORDS = ("waveform_mode", "transmit_frequency_start", "transmit_frequency_stop")


def _label_waveform(sv_ch, beam, channel: str, waveform: str):
    """One channel's Sv with its waveform and transmitted band as channel coordinates.

    An FM channel is renamed ``<channel> FM``, so the transducer's CW pings (another file,
    or another beam group) stay a channel of their own: band-averaged FM Sv and CW Sv at
    the nominal frequency are not the same quantity.
    """
    import numpy as np

    from oceanstream.echodata.compute.sv import band_centre
    from oceanstream.echodata.waveform import FM_SUFFIX

    nominal = float(np.asarray(beam.sel(channel=channel)["frequency_nominal"].values).ravel()[0])
    start = stop = nominal
    if waveform == "FM":
        ch = beam.sel(channel=channel)
        centre = band_centre(beam, channel)
        bands = np.column_stack([np.asarray(ch["transmit_frequency_start"].values, dtype=float),
                                 np.asarray(ch["transmit_frequency_stop"].values, dtype=float)])
        bands = bands[np.isfinite(bands).all(axis=1) & (bands.mean(axis=1) == centre)]
        if len(bands):
            start, stop = (float(v) for v in bands[0])
        sv_ch = sv_ch.assign_coords(channel=[f"{channel}{FM_SUFFIX}"])
    for name in WAVEFORM_COORDS:
        if name in sv_ch.data_vars:
            sv_ch = sv_ch.drop_vars(name)
    return sv_ch.assign_coords(
        waveform_mode=("channel", [waveform]),
        transmit_frequency_start=("channel", [start]),
        transmit_frequency_stop=("channel", [stop]),
    )


def _bin_sv_range(ds_Sv, target_bin_m: float, cut_padding: bool = True):
    """Average Sv into coarser range bins, channel by channel.

    Each channel is reduced by a whole number of its own range samples (the
    count closest to *target_bin_m*), averaging Sv in the linear domain and
    echo_range arithmetically. Heavily oversampled channels (e.g. a 200 kHz
    short pulse sampled at 9 mm) shrink enough for a full day to be denoised
    in memory. *cut_padding* removes trailing bins empty in every ping of the
    day; a channel already cut to its own range (``select_channel``) needs no cut.
    """
    import numpy as np
    import xarray as xr

    binned = []
    factors = {}
    # Range quantities averaged arithmetically, like echo_range (absorption_loss with casts).
    by_range = [v for v in ("echo_range", "absorption_loss") if v in ds_Sv]
    # Samples each channel recorded in any ping of the day. echopype leaves echo_range NaN where
    # the samples are, so this reads the raw samples once but skips the calibration. The first
    # pings are not enough: on NF2409 2024-08-21 they recorded 43 m and later files 228 m.
    n_recorded = {}
    if cut_padding:
        recorded = ds_Sv["echo_range"].notnull().any("ping_time").compute()
        for ch in ds_Sv["channel"].values:
            row = recorded.sel(channel=ch).values
            n_recorded[str(ch)] = int(np.flatnonzero(row).max()) + 1 if row.any() else 0
    for ch in ds_Sv["channel"].values:
        ds_ch = ds_Sv[["Sv", *by_range]].sel(channel=[ch])
        spacing = float(np.nanmedian(
            ds_ch["echo_range"].isel(ping_time=slice(0, 50)).diff("range_sample").values
        ))
        factor = max(1, round(target_bin_m / spacing))
        factors[str(ch)] = factor
        sv_linear = 10 ** (ds_ch["Sv"] / 10)
        sv_binned = 10 * np.log10(
            sv_linear.coarsen(range_sample=factor, boundary="trim").mean()
        )
        ds_binned = xr.Dataset({"Sv": sv_binned, **{
            v: ds_ch[v].coarsen(range_sample=factor, boundary="trim").mean() for v in by_range
        }})
        # A channel with a longer sample interval is NaN-padded along
        # range_sample; cut the padding off so it does not count as missing data.
        if cut_padding:
            n_valid = -(-n_recorded[str(ch)] // factor)  # bins holding any recorded sample
            ds_binned = ds_binned.isel(range_sample=slice(0, n_valid))
        ds_binned = ds_binned.assign_coords(range_sample=np.arange(ds_binned.sizes["range_sample"]))
        binned.append(ds_binned)
        logger.info(
            "  Range binning %s: %d samples (%.4f m) per bin → %d bins",
            ch, factor, spacing * factor, ds_binned.sizes["range_sample"],
        )

    ds_binned = xr.concat(binned, dim="channel", join="outer")
    ds_out = ds_Sv.drop_dims("range_sample").merge(ds_binned)
    ds_out["Sv"].attrs = {
        **ds_Sv["Sv"].attrs,
        "range_bin_samples": str(factors),
        "cell_methods": "range_sample: mean (linear domain)",
    }
    for v in by_range:
        ds_out[v].attrs = dict(ds_Sv[v].attrs)
    ds_out["range_sample"].attrs = {"long_name": "Along-range bin number, base 0"}
    return ds_out


def _env_params_for_day(cfg: PipelineConfig, day_key: str) -> dict | None:
    """Environment parameters for *day_key* from ``cfg.raw.env_params_file``."""
    if not cfg.raw.env_params_file:
        return None
    import json

    with open(cfg.raw.env_params_file) as fh:
        by_day = json.load(fh)
    params = by_day.get(day_key, by_day.get("default"))
    if not params:
        return None
    return {k: params[k] for k in ("temperature", "salinity", "pressure", "pH") if k in params}


def _reconstruct_combined_echodata(echodata_dir: Path, cfg: PipelineConfig) -> dict[str, dict[str, str]]:
    """Find the per-day combined EchoData Zarrs written by Stage 3."""
    day_echodata: dict[str, dict] = {}
    for path in sorted(echodata_dir.glob("*--*--combined*.zarr")):
        day_key, category, _ = path.name.split("--")
        if not _within_date_range(datetime.fromisoformat(day_key), cfg):
            continue
        # A day of mixed sample types left one Zarr per type ("combined-<type>.zarr").
        prev = day_echodata.setdefault(day_key, {}).get(category)
        day_echodata[day_key][category] = (
            str(path) if prev is None else [*([prev] if isinstance(prev, str) else prev), str(path)]
        )
    return day_echodata


def _platform_gps(ed) -> pd.DataFrame | None:
    """GPS fixes from the raw files' NMEA (the EchoData Platform group) as dt/lat/lon.

    GGA fixes are used when the files hold any; (0, 0) is a failed fix and is dropped.
    """
    import numpy as np

    plat = ed["Platform"]
    if plat is None or "latitude" not in plat or "longitude" not in plat or not plat["latitude"].dims:
        return None
    lat = plat["latitude"]
    tdim = lat.dims[0]
    df = pd.DataFrame({
        "dt": pd.to_datetime(plat[tdim].values),
        "lat": np.asarray(lat.values, dtype=float),
        "lon": np.asarray(plat["longitude"].values, dtype=float),
    })
    if "sentence_type" in plat and plat["sentence_type"].dims == lat.dims:
        kinds = np.char.upper(plat["sentence_type"].values.astype(str))
        if (kinds == "GGA").any():
            df = df[kinds == "GGA"]
    ok = np.isfinite(df["lat"]) & np.isfinite(df["lon"])
    ok &= ~((df["lat"].abs() < 1e-6) & (df["lon"].abs() < 1e-6))
    df = df[ok & df["dt"].notna()].sort_values("dt").drop_duplicates("dt").reset_index(drop=True)
    return df if not df.empty else None


def _sv_for_echodata(ed_zarr_path: str, day_key: str, cfg: PipelineConfig,
                     gps_df: pd.DataFrame | None = None):
    """Sv of one combined EchoData Zarr: (ds_Sv, encode mode, GPS fixes from its NMEA).

    *gps_df* is the track the globe is asked about with ``--water-from-globe``.
    """
    import echopype as ep

    # Open combined EchoData lazily and chunk for out-of-core processing
    ed = ep.open_converted(ed_zarr_path, chunks={})
    ed = ed.chunk({"ping_time": cfg.chunks.ping_time, "range_sample": -1})
    encode_mode = _encode_mode_of(ed) if cfg.raw.encode_mode == "auto" else cfg.raw.encode_mode
    from oceanstream.echodata.compute.sv import hold_environment

    hold_environment(ed)

    # Compute Sv
    compute_kwargs = {}
    by_channel = None
    modes = None
    targets = None
    if cfg.raw.sonar_model == "EK80":
        from oceanstream.echodata.compute.sv import (
            beam_group_kinds,
            channel_encode_modes,
            channel_pings,
            fill_cw_frequencies,
            fill_transmit_type,
            has_fm,
        )

        compute_kwargs["waveform_mode"] = cfg.raw.waveform_mode
        compute_kwargs["encode_mode"] = encode_mode
        if cfg.raw.fm_channels == "include" and (has_fm(ed) or len(beam_group_kinds(ed)) > 1):
            # Every channel of every beam group, each calibrated in its group's mode; also
            # complex CW beside power (EX1903L2 2019-06-21), which works with CTD casts here.
            targets, by_channel = _fm_targets(ed)
            # The groups' kinds, e.g. "complex_FM+power" or "complex+power"
            encode_mode = "+".join(sorted({f"{e}_FM" if w == "FM" else e
                                           for _, e, w in targets.values()}))
            logger.info("  Channels by beam group: %s",
                        {key: f"{e}/{w}" for key, (_, e, w) in targets.items()})
        else:
            by_channel = channel_pings(ed)
            modes = channel_encode_modes(ed) if cfg.raw.encode_mode == "auto" else None
        if modes:
            import numpy as np

            if cfg.raw.ctd_file or cfg.raw.water_from_globe or cfg.raw.cal_params_file:
                raise ValueError("--ctd-file, --water-from-globe and --cal-params-file need one "
                                 "sample type per file; "
                                 f"{Path(ed_zarr_path).name} mixes complex and power channels.")
            # Every channel, each calibrated from its own beam group.
            logger.info("  Channels of mixed sample types: %s", modes)
            encode_mode = "complex+power"
            by_channel = {
                channel: pinged
                for group in ("Sonar/Beam_group1", "Sonar/Beam_group2")
                for channel, pinged in (
                    channel_pings(ed, group)
                    or {str(c): np.ones(ed[group].sizes["ping_time"], dtype=bool)
                        for c in ed[group]["channel"].values}
                ).items()
            }
        # Channels that ping in turn would otherwise be dropped (see fill_transmit_type).
        fill_transmit_type(ed)
        fill_cw_frequencies(ed)

    # The combined EchoData is opened lazily; a GPU-enabled echopype would
    # materialise the whole day at once, so stay on the chunked CPU path.
    import inspect

    if "use_gpu" in inspect.signature(ep.calibrate.compute_Sv).parameters:
        compute_kwargs["use_gpu"] = False

    env_params = _env_params_for_day(cfg, day_key)
    if env_params:
        compute_kwargs["env_params"] = env_params
        logger.info("  Environment parameters for %s: %s", day_key, env_params)

    ctd = None
    environment = ""
    if cfg.raw.ctd_file or cfg.raw.water_from_globe:
        ctd, environment = _load_ctd(cfg, ed, ed_zarr_path, gps_df)
        if not by_channel:
            # The CTD correction works one channel at a time.
            import numpy as np

            beam = ed["Sonar/Beam_group1"]
            by_channel = {str(ch): np.ones(beam.sizes["ping_time"], dtype=bool)
                          for ch in beam["channel"].values}

    cal = None
    if cfg.raw.cal_params_file:
        from oceanstream.echodata.calibrate.case_xml import case_cal_params, load_case_xml

        cal = load_case_xml(cfg.raw.cal_params_file)

    logger.info("  compute_Sv (waveform=%s, encode=%s) on %s", cfg.raw.waveform_mode, encode_mode,
                Path(ed_zarr_path).name)
    if by_channel:
        ds_Sv = _compute_sv_by_channel(ed_zarr_path, by_channel, compute_kwargs, cfg, ctd=ctd,
                                       cal=cal, modes=modes, targets=targets)
        if ctd is not None:
            ds_Sv.attrs["environment"] = environment
    else:
        if cal is not None:
            compute_kwargs["cal_params"] = case_cal_params(ed["Sonar/Beam_group1"], cal)
        ds_Sv = ep.calibrate.compute_Sv(ed, **compute_kwargs)
        if cfg.raw.sv_range_bin_m > 0:
            ds_Sv = _bin_sv_range(ds_Sv, cfg.raw.sv_range_bin_m)
    if cal is not None:
        ds_Sv.attrs["calibration"] = (
            f"Gain, Sa correction and equivalent beam angle from {os.path.basename(cfg.raw.cal_params_file)}"
        )
    if cfg.raw.depth_from_platform:
        import numpy as np

        depth = _platform_transducer_depth(ed)
        if depth is None:
            logger.warning("  No transducer depth in the Platform group; using --depth-offset %.2f m",
                           cfg.raw.depth_offset)
            depth = cfg.raw.depth_offset
        logger.info("  Transducer depth from the Platform group: %.2f m", depth)
        ds_Sv["transducer_depth"] = ("ping_time", np.full(ds_Sv.sizes["ping_time"], depth))
    return ds_Sv, encode_mode, _platform_gps(ed)


def _fm_targets(ed) -> tuple[dict, dict]:
    """Every (beam group, channel) of an EchoData with FM pings or several beam groups.

    Returns (targets, by_channel).

    *targets* maps a key to (group, encode mode, waveform mode), *by_channel* the same key
    to the pings the channel transmitted in. FM channels are keyed ``<channel> FM``.
    """
    import numpy as np

    from oceanstream.echodata.compute.sv import beam_group_kinds, channel_pings
    from oceanstream.echodata.waveform import FM_SUFFIX

    targets, by_channel = {}, {}
    for group, (encode, waveform) in beam_group_kinds(ed).items():
        beam = ed[group]
        pinged = channel_pings(ed, group) or {
            str(c): np.ones(beam.sizes["ping_time"], dtype=bool) for c in beam["channel"].values}
        for channel, pings in pinged.items():
            key = f"{channel}{FM_SUFFIX}" if waveform == "FM" else channel
            if key in targets:
                raise ValueError(f"Channel {key} is in {targets[key][0]} and {group}; "
                                 "convert the file with oceanstream-echopype 0.11.1a4 or later.")
            if not pings.any():
                continue
            targets[key] = (group, encode, waveform)
            by_channel[key] = pings
    return targets, by_channel


def _platform_transducer_depth(ed) -> float | None:
    """Water level + drop keel offset + transducer z offset from the Platform group (metres).

    On the Henry B. Bigelow the transducers sit on a drop keel whose offset (6.0 to 7.5 m on
    HB2202 2022-03-01) is the transducer depth: TransducerOffsetZ and the water level are 0.
    None when the Platform group gives none of the three.
    """
    import numpy as np

    platform = ed["Platform"]
    if platform is None:
        return None
    parts = []
    for name in ("water_level", "drop_keel_offset", "transducer_offset_z"):
        if name in platform:
            values = np.asarray(platform[name].values, dtype=float).ravel()
            values = values[np.isfinite(values)]
            if values.size:
                parts.append(float(np.median(values)))
    return float(sum(parts)) if parts and any(parts) else None


def _fill_missing_positions(ds_Sv):
    """Positions for pings that have none, interpolated in time from the day's fixes.

    With --sv-per-file each file takes positions from its own NMEA, and a file of one
    or two start-up pings can hold no fix. NASC measures distance from the positions
    and leaves out pings without one, which breaks its alignment with the pings.
    """
    import numpy as np

    lat = ds_Sv["latitude"].values.astype(float)
    lon = ds_Sv["longitude"].values.astype(float)
    missing = ~(np.isfinite(lat) & np.isfinite(lon))
    if not missing.any() or missing.all():
        return ds_Sv
    t = ds_Sv["ping_time"].values.astype("datetime64[ns]").astype(np.int64).astype(float)
    ok = ~missing
    lat[missing] = np.interp(t[missing], t[ok], lat[ok])
    lon[missing] = np.interp(t[missing], t[ok], lon[ok])
    logger.info("  Positions interpolated for %d pings without a fix", int(missing.sum()))
    attrs_lat, attrs_lon = ds_Sv["latitude"].attrs, ds_Sv["longitude"].attrs
    ds_Sv["latitude"] = ds_Sv["latitude"].copy(data=lat).assign_attrs(attrs_lat)
    ds_Sv["longitude"] = ds_Sv["longitude"].copy(data=lon).assign_attrs(attrs_lon)
    return ds_Sv


def _trim_repeated_pings(parts: list) -> list | None:
    """The parts cut so that their pings follow one another, or None if they interleave.

    A ping can close one raw file and open the next; it is sliced off the later part.
    Parts already in time order then join without sortby and drop_duplicates, whose dask
    take turns a day of per-file stores (--sv-per-file) into millions of tasks.
    """
    out, last = [], None
    for part in parts:
        times = part.indexes["ping_time"]
        if times.size and not (times.is_monotonic_increasing and times.is_unique):
            return None
        if times.size and last is not None and times[0] < last:
            return None
        repeated = bool(times.size) and last is not None and times[0] == last
        out.append(part.isel(ping_time=slice(1, None)) if repeated else part)
        if times.size:
            last = times[-1]
    return out


def _join_sv_parts(parts: list):
    """Sv of one day's groups of files (e.g. complex and power/angle), joined in time."""
    import ast
    from collections import Counter

    import xarray as xr

    # Waveform labels (--fm-channels include) are per channel, and not every part has
    # every channel: collect them, and put them back on the joined channels.
    labels = {}
    for part in parts:
        if "waveform_mode" in part.coords:
            for i, channel in enumerate(part["channel"].values):
                labels.setdefault(str(channel), tuple(part[c].values[i] for c in WAVEFORM_COORDS))
    if labels:
        parts = [part.drop_vars([c for c in WAVEFORM_COORDS if c in part.coords])
                 for part in parts]
    ordered = _trim_repeated_pings(parts)
    ds_Sv = xr.concat(ordered or parts, dim="ping_time", join="outer", data_vars="minimal",
                      coords="minimal", compat="override", combine_attrs="override")
    # Variables along channel only (frequency_nominal, ...) come from the first part, which
    # may lack channels of the others: fill them from every part.
    for name in [v for v in ds_Sv.data_vars if ds_Sv[v].dims == ("channel",)]:
        filled = ds_Sv[name]
        for part in parts[1:]:
            if name in part and part[name].dims == ("channel",):
                filled = filled.combine_first(part[name])
        ds_Sv[name] = filled.reindex(channel=ds_Sv["channel"]).assign_attrs(ds_Sv[name].attrs)
    if labels:
        nominal = ds_Sv["frequency_nominal"]
        rows = [labels.get(str(ch), ("CW", float(nominal.sel(channel=ch)),
                                     float(nominal.sel(channel=ch))))
                for ch in ds_Sv["channel"].values]
        ds_Sv = ds_Sv.assign_coords(
            {c: ("channel", [row[i] for row in rows]) for i, c in enumerate(WAVEFORM_COORDS)})
    # Each part's range_bin_samples covers its own channels.
    merged: dict = {}
    for part in parts:
        for channel, factor in ast.literal_eval(part["Sv"].attrs.get("range_bin_samples", "{}")
                                                or "{}").items():
            merged.setdefault(channel, set()).add(factor)
    differ = {c: sorted(f) for c, f in merged.items() if len(f) > 1}
    if differ:
        logger.warning("  Channels range-binned differently between groups: %s", differ)
    if merged:
        ds_Sv["Sv"].attrs["range_bin_samples"] = str({c: min(f) for c, f in merged.items()})
    dropped = Counter()
    for part in parts:
        dropped.update(ast.literal_eval(part["Sv"].attrs.get(PULSE_DROPPED_ATTR, "{}")))
    if dropped:
        ds_Sv["Sv"].attrs[PULSE_DROPPED_ATTR] = str(dict(dropped))
    # A ping can close one raw file and open the next; keep it once. Repeated ping
    # times also break joins on ping_time downstream (echopype's NASC distance).
    n = sum(part.sizes["ping_time"] for part in parts)
    if ordered is None:
        ds_Sv = ds_Sv.sortby("ping_time").drop_duplicates("ping_time", keep="first")
    if ds_Sv.sizes["ping_time"] < n:
        logger.info("  Dropped %d repeated ping times", n - ds_Sv.sizes["ping_time"])
    return ds_Sv


def _blank_minor_pulses(ds_Sv, paths: list[str]):
    """Keep only each complex channel's commonest pulse of the day (--single-pulse)."""
    import echopype as ep

    from oceanstream.echodata.compute.sv import minor_pulse_pings

    minor = minor_pulse_pings([ep.open_converted(p, chunks={})["Sonar/Beam_group1"] for p in paths])
    for channel, times in minor.items():
        logger.warning("  %s: pulse differs on %d pings of the day; keeping the commonest",
                       channel, len(times))
        blank = (ds_Sv["channel"] == channel) & ds_Sv["ping_time"].isin(times)
        for name in ("Sv", "echo_range"):
            ds_Sv[name] = ds_Sv[name].where(~blank).assign_attrs(ds_Sv[name].attrs)
    if minor:
        # Counted from the files, so this includes pings dropped inside a group of files.
        ds_Sv["Sv"].attrs[PULSE_DROPPED_ATTR] = str({c: len(t) for c, t in minor.items()})
    return ds_Sv


def _sv_for_file(ed_zarr_path: str, file_record: dict, cfg: PipelineConfig, echodata_dir: Path,
                 gps_df: pd.DataFrame | None = None) -> str:
    """Sv of one converted file, with positions, saved next to it; the EchoData is removed.

    Positions come from *gps_df* when given, else from the file's own NMEA.
    """
    import shutil

    start = file_record.get("file_start_time") or ""
    day_key = start[:10] if start else (datetime.now().strftime("%Y-%m-%d"))
    ds_Sv, encode_mode, nmea = _sv_for_echodata(ed_zarr_path, day_key, cfg, gps_df)
    gps = gps_df if gps_df is not None and not gps_df.empty else nmea
    if gps is not None:
        ds_Sv = _interpolate_gps_linear(ds_Sv, gps)
    ds_Sv.attrs["encode_mode"] = encode_mode
    for name in list(ds_Sv.data_vars) + list(ds_Sv.coords):
        ds_Sv[name].encoding.clear()
    for var in ("Sv", "echo_range"):
        if var in ds_Sv:
            ds_Sv[var] = ds_Sv[var].astype("float32", keep_attrs=True)
    out = echodata_dir / f"{Path(ed_zarr_path).name.removesuffix('.zarr')}--sv.zarr"
    ds_Sv.chunk({"ping_time": cfg.chunks.ping_time, "range_sample": -1}).to_zarr(out, mode="w")
    logger.info("  Sv of %s: %d pings [%s] -> %s", Path(ed_zarr_path).name, ds_Sv.sizes["ping_time"],
                encode_mode, out.name)
    ds_Sv.close()
    del ds_Sv
    if not cfg.raw.keep_intermediate:
        shutil.rmtree(ed_zarr_path, ignore_errors=True)
    _release_memory()
    return str(out)


def compute_sv_day(
    ed_zarr_path: str | list[str],
    day_key: str,
    category: str,
    cfg: PipelineConfig,
    output_container: str,
    gps_df: pd.DataFrame | None = None,
) -> str:
    """Compute Sv from combined EchoData, add depth + GPS, save Sv Zarr.

    Follows echopype's recommended pattern:
    1. Open combined EchoData lazily
    2. Chunk along ping_time for out-of-core processing
    3. compute_Sv (lazy computation)
    4. add_depth (adds depth variable from echo_range + offset)
    5. Interpolate GPS location data (linear, matching echopype add_location)
    6. Save to output storage

    *ed_zarr_path* may list several Zarrs (a day whose files hold different sample
    types); their Sv is joined along ping_time. Without *gps_df*, positions come from
    the NMEA in the raw files.

    Returns the Sv zarr path (in the output container).
    """
    import echopype as ep
    from oceanstream.echodata.storage import save_dataset_to_azure

    logger.info("Computing Sv for %s/%s", day_key, category)
    paths = [ed_zarr_path] if isinstance(ed_zarr_path, str) else list(ed_zarr_path)
    if cfg.raw.sv_per_file:
        import xarray as xr

        # Stage 2 computed Sv (with positions) file by file; join it in time.
        files = [xr.open_zarr(path, chunks={}) for path in paths]
        ds_Sv = files[0] if len(files) == 1 else _join_sv_parts(files)
        ds_Sv.attrs["encode_mode"] = ",".join(dict.fromkeys(
            f.attrs.get("encode_mode", "") for f in files if f.attrs.get("encode_mode")))
        logger.info("  Joined Sv of %d files: %d pings", len(files), ds_Sv.sizes["ping_time"])
        parts = files
        if "latitude" in ds_Sv:
            gps_df = None  # positions were added file by file
            ds_Sv = _fill_missing_positions(ds_Sv)
    else:
        parts = [_sv_for_echodata(path, day_key, cfg, gps_df) for path in paths]
        ds_Sv = parts[0][0] if len(parts) == 1 else _join_sv_parts([p[0] for p in parts])
        if cfg.raw.single_pulse and len(parts) > 1:
            ds_Sv = _blank_minor_pulses(ds_Sv, paths)
        ds_Sv.attrs["encode_mode"] = ",".join(dict.fromkeys(p[1] for p in parts))

        if gps_df is None or gps_df.empty:
            frames = [p[2] for p in parts if p[2] is not None]
            if frames:
                gps_df = pd.concat(frames).sort_values("dt").drop_duplicates("dt")
                logger.info("  GPS from the raw files' NMEA: %d fixes", len(gps_df))

    # Add depth variable from echo_range + transducer depth offset
    if "transducer_depth" in ds_Sv:
        import numpy as np

        # Per set of files, from their Platform group (--depth-from-platform).
        logger.info("  add_depth (transducer depth %s m from the Platform group)",
                    sorted({round(float(v), 2) for v in np.unique(ds_Sv["transducer_depth"].values)
                            if np.isfinite(v)}))
        ds_Sv = ep.consolidate.add_depth(ds_Sv, depth_offset=0.0)
        attrs = ds_Sv["depth"].attrs
        ds_Sv["depth"] = (ds_Sv["depth"] + ds_Sv["transducer_depth"]).assign_attrs(attrs)
    else:
        depth_offset = cfg.raw.depth_offset
        logger.info("  add_depth (offset=%.1fm)", depth_offset)
        ds_Sv = ep.consolidate.add_depth(ds_Sv, depth_offset=depth_offset)

    # Merge GPS location data if available
    if gps_df is not None and not gps_df.empty:
        ds_Sv = _interpolate_gps_linear(ds_Sv, gps_df)
        logger.info("  GPS interpolated (linear) onto %d pings", ds_Sv.sizes["ping_time"])

    # Clean encoding and chunk before saving
    for var in ds_Sv.data_vars:
        ds_Sv[var].encoding.clear()
    for coord in ds_Sv.coords:
        ds_Sv[coord].encoding.clear()

    if cfg.raw.sv_float32:
        for var in ("Sv", "echo_range", "depth", "absorption_loss"):
            if var in ds_Sv:
                ds_Sv[var] = ds_Sv[var].astype("float32", keep_attrs=True)

    chunk_spec = {"ping_time": cfg.chunks.ping_time, "range_sample": -1}
    ds_Sv = ds_Sv.chunk(chunk_spec)

    output_zarr = f"{day_key}/{day_key}--{category}.zarr"
    save_dataset_to_azure(ds_Sv, zarr_path=output_zarr, container=output_container)
    logger.info("  Saved Sv: %s/%s [%s]", output_container, output_zarr, category)

    ds_Sv.close()
    del ds_Sv, parts
    _release_memory()

    # Delete the combined EchoData Zarrs to free disk space
    import shutil
    for path in paths:
        ed_path = Path(path)
        if ed_path.exists() and ed_path.is_dir() and not cfg.raw.keep_intermediate:
            shutil.rmtree(ed_path, ignore_errors=True)
            logger.info("  Cleaned up combined EchoData: %s", path)

    return output_zarr


def run_sv_computation(
    day_echodata: dict[str, dict[str, str]],
    files_list: list[tuple[str, dict]],
    cfg: PipelineConfig,
    output_container: str,
    gps_df: pd.DataFrame | None = None,
) -> dict[str, dict[str, str]]:
    """Compute Sv for all day EchoData. Returns {day_key: {category: sv_zarr_path}}."""
    sv_zarrs: dict[str, dict[str, str]] = {}

    for day_key, categories in day_echodata.items():
        sv_zarrs[day_key] = {}

        # Filter GPS to this day ±1 hour buffer
        day_gps = None
        if gps_df is not None and not gps_df.empty:
            day_dt = datetime.fromisoformat(day_key)
            day_start = day_dt - timedelta(hours=1)
            day_end = day_dt + timedelta(days=cfg.days_to_combine, hours=1)
            mask = (gps_df["dt"] >= day_start) & (gps_df["dt"] <= day_end)
            day_gps = gps_df.loc[mask]
            if day_gps.empty:
                logger.warning("  No GPS data for %s — Sv will lack coordinates", day_key)
                day_gps = None
            else:
                logger.info("  GPS for %s: %d points", day_key, len(day_gps))

        if cfg.category_parallel and len(categories) > 1:
            from concurrent.futures import ThreadPoolExecutor, as_completed

            with ThreadPoolExecutor(max_workers=len(categories)) as pool:
                futures = {}
                for category, ed_zarr_path in categories.items():
                    fut = pool.submit(
                        compute_sv_day,
                        ed_zarr_path=ed_zarr_path,
                        day_key=day_key,
                        category=category,
                        cfg=cfg,
                        output_container=output_container,
                        gps_df=day_gps,
                    )
                    futures[fut] = category
                for fut in as_completed(futures):
                    cat = futures[fut]
                    sv_zarrs[day_key][cat] = fut.result()
        else:
            for category, ed_zarr_path in categories.items():
                sv_path = compute_sv_day(
                    ed_zarr_path=ed_zarr_path,
                    day_key=day_key,
                    category=category,
                    cfg=cfg,
                    output_container=output_container,
                    gps_df=day_gps,
                )
                sv_zarrs[day_key][category] = sv_path

    logger.info("Sv computation complete: %d days", len(sv_zarrs))
    return sv_zarrs


def _reconstruct_day_zarrs(
    output_container: str,
    suffix: str = ".zarr",
    start_date: "datetime | None" = None,
    end_date: "datetime | None" = None,
) -> dict:
    """List zarrs in Azure container and reconstruct day→category→path dict.

    *suffix* controls what to match:
      - '.zarr'            → source (concatenated) day zarrs
      - '--denoised.zarr'  → denoised day zarrs

    When *start_date* / *end_date* are given, only days inside that inclusive
    range are returned. A resume run must reconstruct exactly the days it was
    asked for: silently picking up neighbouring days already in the container
    turns a single-day comparison into a multi-day one.
    """
    import re
    from oceanstream.echodata.storage import get_azure_filesystem

    fs = get_azure_filesystem()
    day_zarrs: dict[str, dict[str, str]] = {}
    # Listed paths start with the container; a trailing slash would cut a character more.
    output_container = output_container.rstrip("/")

    # List day directories in container
    try:
        top_level = fs.ls(output_container, detail=False)
    except Exception as e:
        logger.error("Failed to list container %s: %s", output_container, e)
        return day_zarrs

    # Pattern: {day_key}/{day_key}--{category}{suffix}
    escaped_suffix = re.escape(suffix)
    pattern = re.compile(
        r"(\d{4}-\d{2}-\d{2})/\d{4}-\d{2}-\d{2}--(\w+)" + escaped_suffix + r"$"
    )

    def _in_range(day_key: str) -> bool:
        if start_date is None and end_date is None:
            return True
        try:
            day = datetime.fromisoformat(day_key)
        except ValueError:
            return False
        if start_date is not None and day < start_date.replace(
            hour=0, minute=0, second=0, microsecond=0
        ):
            return False
        if end_date is not None and day > end_date.replace(
            hour=0, minute=0, second=0, microsecond=0
        ):
            return False
        return True

    for top_path in top_level:
        # Each top_path like: container/2023-06-25
        try:
            sub_items = fs.ls(top_path, detail=False)
        except Exception:
            continue
        for item_path in sub_items:
            # item_path like: container/2023-06-25/2023-06-25--short_pulse--denoised.zarr
            rel = item_path[len(output_container) + 1:]  # strip container/
            m = pattern.search(rel)
            if m:
                day_key, category = m.group(1), m.group(2)
                if not _in_range(day_key):
                    continue
                day_zarrs.setdefault(day_key, {})[category] = rel

    logger.info("Reconstructed %d days from %s/*%s", len(day_zarrs), output_container, suffix)
    for dk, cats in sorted(day_zarrs.items()):
        for cat, zp in sorted(cats.items()):
            logger.info("  %s/%s → %s", dk, cat, zp)
    return day_zarrs


def _filter_categories(day_zarrs: dict, categories: list[str]) -> dict:
    """Keep only *categories*, so a run processes exactly what it declares.

    Used for restricted runs (e.g. the short-pulse-only pilot) where the source
    container holds more categories than the run is meant to touch.
    """
    if not categories:
        return day_zarrs
    allowed = set(categories)
    return {
        day: {cat: path for cat, path in cats.items() if cat in allowed}
        for day, cats in day_zarrs.items()
    }


def _expected_day_keys(cfg: PipelineConfig) -> list[str]:
    """Every calendar day in ``[start_date, end_date]``, inclusive."""
    if cfg.start_date is None or cfg.end_date is None:
        return []
    days = []
    current = cfg.start_date.date()
    last = cfg.end_date.date()
    while current <= last:
        days.append(current.isoformat())
        current += timedelta(days=1)
    return days


def _require_expected_days(
    day_zarrs: dict, cfg: PipelineConfig, container: str, what: str
) -> None:
    """Fail (not warn) when the reconstructed set is missing an expected day.

    A comparison that silently runs on one pulse category because the other was
    never reconstructed produces plausible-looking but incomparable products.
    """
    expected_days = _expected_day_keys(cfg)
    if not expected_days:
        if not day_zarrs:
            raise RuntimeError(
                f"No {what} reconstructed from container {container!r}."
            )
        return

    missing: list[str] = []
    for day in expected_days:
        found = day_zarrs.get(day, {})
        if not found:
            missing.append(f"{day} (no categories)")
            continue
        for category in cfg.expected_categories:
            if category not in found:
                missing.append(f"{day}/{category}")

    if missing:
        raise RuntimeError(
            f"Missing expected {what} in container {container!r}: "
            + ", ".join(missing)
            + ". Re-run the earlier stages or correct --start-date/--end-date."
        )


# ═══════════════════════════════════════════════════════════════════════════
# MAIN PIPELINE ORCHESTRATOR
# ═══════════════════════════════════════════════════════════════════════════


def _container_root(container: str) -> Path | None:
    """Local filesystem root for *container*, or ``None`` for Azure-backed runs."""
    from oceanstream.echodata.storage import get_zarr_store_uri

    try:
        uri = get_zarr_store_uri("", container=container)
    except Exception:
        return None
    path = Path(uri)
    return path if path.is_absolute() and "://" not in uri else None


def _guard_output_container(
    cfg: PipelineConfig, output_container: str, sv_source_container: str
) -> None:
    """Refuse to write into a non-empty output container unless ``--force``.

    A comparison arm that silently merges with a previous run's leftovers is
    indistinguishable from a clean one in the artifact matrix.
    """
    if cfg.force:
        return
    root = _container_root(output_container)
    if root is None or not root.exists():
        return
    entries = [p for p in root.iterdir() if p.name != ".DS_Store"]
    if entries:
        raise RuntimeError(
            f"Output container {output_container!r} is not empty "
            f"({len(entries)} entries at {root}). Remove it or pass --force. "
            f"The Sv source {sv_source_container!r} is never modified."
        )


def _finalise_run(
    cfg: PipelineConfig,
    *,
    output_container: str,
    sv_source_container: str,
    day_zarrs: dict,
) -> None:
    """Validate the artifact matrix and write ``run-manifest.json`` atomically.

    The manifest is the run's certificate of completeness: it is written only
    after every required artifact has been observed, so its presence means the
    run can be compared against the other arms.
    """
    if not cfg.emit_denoise_diagnostics and not cfg.strict:
        return

    from experiment_contract import (
        CORE_PRODUCTS,
        REQUIRED_PRODUCTS,
        RUN_MANIFEST_SCHEMA,
        capture_code_revision,
        capture_environment,
        hash_file,
        validate_artifact_matrix,
        write_json_atomic,
    )

    root = _container_root(output_container)
    if root is None:
        logger.info("Non-local output container — skipping artifact-matrix validation")
        return

    required = REQUIRED_PRODUCTS if cfg.emit_denoise_diagnostics else CORE_PRODUCTS
    days = _expected_day_keys(cfg) or sorted(day_zarrs.get("denoised", {}))
    missing: list[str] = []
    for day in days:
        missing.extend(
            f"{day}: {m}"
            for m in validate_artifact_matrix(
                root, day=day, categories=cfg.expected_categories, required=required
            )
        )

    if missing:
        message = "Incomplete artifact matrix: " + "; ".join(missing)
        if cfg.strict:
            raise RuntimeError(message)
        logger.warning("%s — run-manifest.json not written", message)
        return

    preset_toml = Path(cfg.preset_toml) if cfg.preset_toml else None
    manifest = {
        "schema": RUN_MANIFEST_SCHEMA,
        "created_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "preset": cfg.preset_key or None,
        "preset_toml": str(preset_toml) if preset_toml else None,
        "preset_toml_sha256": (
            hash_file(preset_toml) if preset_toml and preset_toml.is_file() else None
        ),
        "output_container": output_container,
        "sv_source_container": sv_source_container,
        "days": days,
        "categories": list(cfg.expected_categories),
        "cli_args": sys.argv[1:],
        "resume_stage": cfg.resume_stage,
        "stop_after_stage": cfg.stop_after_stage,
        "strict": cfg.strict,
        "resolved_config": _serialisable_config(cfg),
        "artifacts": {
            kind: {d: dict(sorted(c.items())) for d, c in sorted(mapping.items())}
            for kind, mapping in day_zarrs.items()
        },
        "code": capture_code_revision(),
        "environment": capture_environment(),
    }
    path = write_json_atomic(root / "run-manifest.json", manifest)
    logger.info("Wrote %s", path)


def _serialisable_config(cfg: PipelineConfig) -> dict:
    """Config snapshot with the fields that change what the run produces."""
    from dataclasses import asdict

    def _coerce(value):
        if isinstance(value, dict):
            return {str(k): _coerce(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [_coerce(v) for v in value]
        if isinstance(value, (Path, datetime)):
            return str(value)
        return value

    return {
        "cruise_id": cfg.cruise_id,
        "start_date": str(cfg.start_date) if cfg.start_date else None,
        "end_date": str(cfg.end_date) if cfg.end_date else None,
        "denoise": _coerce(asdict(cfg.denoise)),
        "mvbs": _coerce(asdict(cfg.mvbs)),
        "nasc": _coerce(asdict(cfg.nasc)),
        "prune": _coerce(asdict(cfg.prune)),
        "chunks": cfg.chunks.as_dict(),
        "surface_exclusion_depth": cfg.surface_exclusion_depth,
        "apply_seabed_mask": cfg.apply_seabed_mask,
        "seabed_mask_offset": cfg.seabed_mask_offset,
        "seabed_line": cfg.seabed_line,
        "seabed_min_range": cfg.seabed_min_range,
        "parallel_workers": cfg.parallel_workers,
    }


def run_pipeline(cfg: PipelineConfig) -> None:
    """Execute the raw-to-products pipeline.

    New EchoData-first architecture:
      Stage 1:  Discover raw files
      Stage 2:  Download (parallel) + convert to EchoData Zarr (sequential)
      Stage 3:  Combine EchoData per day+category (lazy)
      Stage 4:  Compute Sv + add_depth + merge GPS → save Sv Zarr
      Stage 5:  Denoise
      Stage 6:  Seabed masking (optional)
      Stage 7:  MVBS
      Stage 8:  NASC
      Stage 9:  Echograms
      Stage 10: PMTiles + COG
      Stage 11: Campaign aggregation
    """
    from oceanstream.echodata.storage import ensure_container_exists, generate_container_name

    pipeline_start = time.time()

    # Output container
    output_container = cfg.output_container
    if not output_container:
        output_container = generate_container_name(cfg.cruise_id)

    # Resolve (and validate) the immutable Sv source before creating anything.
    sv_source_container = cfg.resolve_sv_source_container(output_container)
    split_source = sv_source_container != output_container

    _guard_output_container(cfg, output_container, sv_source_container)
    ensure_container_exists(output_container, public_access="container")
    logger.info("Output container: %s", output_container)
    if split_source:
        logger.info("Sv source container (read-only): %s", sv_source_container)

    # EchoData intermediate directory — use local save dir when available
    if cfg.local_save_dir:
        echodata_dir = cfg.local_save_dir / "echodata_intermediate"
    else:
        echodata_dir = cfg.raw.local_raw_dir.parent / "echodata_intermediate"
    echodata_dir.mkdir(parents=True, exist_ok=True)

    # Stage 0: Dask (for post-processing stages)
    client = setup_dask_client(cfg)

    resume = cfg.resume_stage
    stop_after = cfg.stop_after_stage or 99

    def _stage_enabled(stage: int) -> bool:
        return stage <= stop_after

    try:
        # ── Resume logic — skip early stages ──────────────────────
        if resume >= 6:
            # Reconstruct from existing output zarrs
            logger.info("RESUMING from stage %d — reconstructing paths", resume)
            source_day_zarrs = _reconstruct_day_zarrs(
                sv_source_container, suffix=".zarr",
                start_date=cfg.start_date, end_date=cfg.end_date,
            )
            denoised_day_zarrs = _reconstruct_day_zarrs(
                output_container, suffix="--denoised.zarr",
                start_date=cfg.start_date, end_date=cfg.end_date,
            )
            for dk in list(source_day_zarrs.keys()):
                source_day_zarrs[dk] = {
                    cat: zp for cat, zp in source_day_zarrs[dk].items()
                    if all(marker not in zp for marker in (
                        "--denoised", "--masked", "--pruned", "--mvbs", "--nasc",
                    ))
                }
            source_day_zarrs = _filter_categories(source_day_zarrs, cfg.expected_categories)
            denoised_day_zarrs = _filter_categories(denoised_day_zarrs, cfg.expected_categories)
            _require_expected_days(
                source_day_zarrs, cfg, sv_source_container, "source Sv zarrs"
            )
            _require_expected_days(
                denoised_day_zarrs, cfg, output_container, "denoised zarrs"
            )
            logger.info("Stages 1-5 skipped (resume=%d)", resume)

        elif resume >= 5:
            # Resume from Stage 5 (denoise): reconstruct source Sv zarrs
            logger.info("RESUMING from stage %d — reconstructing source zarrs", resume)
            source_day_zarrs = _reconstruct_day_zarrs(
                sv_source_container, suffix=".zarr",
                start_date=cfg.start_date, end_date=cfg.end_date,
            )
            for dk in list(source_day_zarrs.keys()):
                source_day_zarrs[dk] = {
                    cat: zp for cat, zp in source_day_zarrs[dk].items()
                    if all(marker not in zp for marker in (
                        "--denoised", "--masked", "--pruned", "--mvbs", "--nasc",
                    ))
                }
            source_day_zarrs = _filter_categories(source_day_zarrs, cfg.expected_categories)
            _require_expected_days(
                source_day_zarrs, cfg, sv_source_container, "source Sv zarrs"
            )
            logger.info("Stages 1-4 skipped (resume=%d)", resume)

            # Stage 5: Denoise
            t0 = time.time()
            denoised_day_zarrs = run_denoising(
                client, source_day_zarrs, cfg, output_container,
                source_container=sv_source_container,
            )
            logger.info("STAGE 5 complete: denoising (%.1fs)", time.time() - t0)

        else:
            # ── Full pipeline from Stage 1 ────────────────────────

            # Download GPS GeoParquet (if configured)
            gps_df = None
            if cfg.gps_container or cfg.gps_dir:
                t0 = time.time()
                gps_df = download_gps_geoparquet(cfg)
                if gps_df is not None:
                    logger.info(
                        "GPS ready: %d points (%.1fs)", len(gps_df), time.time() - t0,
                    )
                else:
                    logger.warning("GPS download returned no data (%.1fs)", time.time() - t0)

            if resume == 4:
                # Resume from Stage 4: reuse the combined EchoData left by Stage 3
                day_echodata = _reconstruct_combined_echodata(echodata_dir, cfg)
                files_list = []
                if not day_echodata:
                    logger.error("No combined EchoData in %s — aborting", echodata_dir)
                    return
                logger.info("Stages 1-3 skipped (resume=4): %d days", len(day_echodata))
            else:
                # Stage 1: Discover raw files
                t0 = time.time()
                files_list = discover_raw_files(cfg)
                if not files_list:
                    logger.error("No raw files found — aborting")
                    return
                total_size_gb = sum(r.get("file_size", 0) for _, r in files_list) / 1024**3
                logger.info(
                    "STAGE 1 complete: %d raw files discovered (%.1f GB total, %.1fs)",
                    len(files_list), total_size_gb, time.time() - t0,
                )

                # Stage 2: Download + convert to EchoData Zarr
                if not _stage_enabled(2):
                    logger.info("Stopping after stage 1 (--stop-after-stage)")
                    return
                t0 = time.time()
                file_results = process_raw_files(files_list, cfg, echodata_dir, gps_df=gps_df)
                n_converted = sum(1 for r in file_results if r[1])
                logger.info(
                    "STAGE 2 complete: %d of %d files converted to EchoData (%.1fs)",
                    n_converted, len(files_list), time.time() - t0,
                )
                if not n_converted:
                    # Exit non-zero, so a day with no products is not reported as done.
                    raise RuntimeError(f"none of the {len(files_list)} raw files converted")

                # Stage 3: Combine EchoData per day+category
                if not _stage_enabled(3):
                    logger.info("Stopping after stage 2 (--stop-after-stage)")
                    return
                t0 = time.time()
                day_echodata = run_echodata_combine(
                    file_results, files_list, cfg, echodata_dir,
                )
                logger.info(
                    "STAGE 3 complete: %d days combined (%.1fs)",
                    len(day_echodata), time.time() - t0,
                )

            # Stage 4: Compute Sv + add_depth + merge GPS
            if not _stage_enabled(4):
                logger.info("Stopping after stage 3 (--stop-after-stage)")
                return
            t0 = time.time()
            source_day_zarrs = run_sv_computation(
                day_echodata, files_list, cfg, output_container,
                gps_df=gps_df,
            )
            logger.info(
                "STAGE 4 complete: Sv computation (%d days, %.1fs)",
                len(source_day_zarrs), time.time() - t0,
            )

            # Cleanup any remaining intermediate EchoData Zarrs
            import shutil
            remaining = [f for f in echodata_dir.iterdir() if f.is_dir()]
            if remaining and not cfg.raw.keep_intermediate:
                for ed_file in remaining:
                    shutil.rmtree(ed_file, ignore_errors=True)
                logger.info("Cleaned up %d remaining intermediate files", len(remaining))

            # Stage 5: Denoise
            if not _stage_enabled(5):
                logger.info("Stopping after stage 4 (--stop-after-stage)")
                return
            t0 = time.time()
            denoised_day_zarrs = run_denoising(
                client, source_day_zarrs, cfg, output_container
            )
            logger.info("STAGE 5 complete: denoising (%.1fs)", time.time() - t0)

        # Stage 6: Seabed masking
        t0 = time.time()
        if cfg.apply_seabed_mask:
            masked_day_zarrs = run_seabed_masking(
                client, denoised_day_zarrs, cfg, output_container
            )
            logger.info("STAGE 6 complete: seabed masking (%.1fs)", time.time() - t0)
            pre_prune_input = masked_day_zarrs
        else:
            logger.info("STAGE 6 skipped: seabed masking disabled (%.1fs)", time.time() - t0)
            pre_prune_input = denoised_day_zarrs

        # Stage 6b: Prune noisy pings (drops pings that are mostly NaN so MVBS/NASC
        # are computed on an analysis-ready Sv dataset)
        t0 = time.time()
        pruned_day_zarrs: dict = {}
        # Pings dropped by hand go here too, with pruning off as well.
        if cfg.prune.enabled or cfg.prune.ping_drops:
            pruned_day_zarrs = run_pruning(
                client, pre_prune_input, cfg, output_container
            )
            logger.info(
                "STAGE 6b complete: %s (%.1fs)",
                "pruning" if cfg.prune.enabled else "pings dropped by hand",
                time.time() - t0,
            )
            mvbs_input = pruned_day_zarrs
        else:
            logger.info("STAGE 6b skipped: pruning disabled (%.1fs)", time.time() - t0)
            mvbs_input = pre_prune_input

        # Stage 7+8: MVBS + NASC
        t0 = time.time()
        if resume >= 9:
            mvbs_zarrs = _reconstruct_day_zarrs(
                output_container, suffix="--mvbs.zarr",
                start_date=cfg.start_date, end_date=cfg.end_date,
            )
            nasc_zarrs = _reconstruct_day_zarrs(
                output_container, suffix="--nasc.zarr",
                start_date=cfg.start_date, end_date=cfg.end_date,
            )
            logger.info("STAGE 7+8 skipped (resume=%d), reconstructed %d MVBS, %d NASC zarrs",
                        resume,
                        sum(len(v) for v in mvbs_zarrs.values()),
                        sum(len(v) for v in nasc_zarrs.values()))
        else:
            mvbs_zarrs = run_mvbs_computation(
                client, mvbs_input, cfg, output_container
            )
            nasc_zarrs = run_nasc_computation(
                client, mvbs_input, cfg, output_container
            )
            logger.info("STAGE 7+8 complete: MVBS + NASC (%.1fs)", time.time() - t0)

        # Stage 9: Echograms
        t0 = time.time()
        if resume >= 11 or not _stage_enabled(9):
            logger.info("STAGE 9 skipped (resume=%d, stop_after=%d)", resume, stop_after)
        else:
            run_echogram_generation(
                client,
                source_day_zarrs,
                denoised_day_zarrs,
                mvbs_zarrs,
                cfg,
                output_container,
                nasc_zarrs=nasc_zarrs,
                source_container=sv_source_container,
                pruned_day_zarrs=pruned_day_zarrs,
            )
            logger.info("STAGE 9 complete: echograms (%.1fs)", time.time() - t0)

        # Stage 10: PMTiles + COG
        t0 = time.time()
        if resume >= 11 or not _stage_enabled(10):
            logger.info("STAGE 10 skipped (resume=%d, stop_after=%d)", resume, stop_after)
        else:
            run_tiles_and_cog(
                client, nasc_zarrs, mvbs_zarrs, cfg, output_container
            )
            logger.info("STAGE 10 complete: PMTiles + COG (%.1fs)", time.time() - t0)

        # Stage 11: Campaign aggregation
        t0 = time.time()
        if not _stage_enabled(11):
            logger.info("STAGE 11 skipped (stop_after=%d)", stop_after)
        else:
            run_campaign_aggregation(
                client, mvbs_input, mvbs_zarrs, cfg, output_container
            )
            logger.info("STAGE 11 complete: campaign Zarr (%.1fs)", time.time() - t0)

        _finalise_run(
            cfg,
            output_container=output_container,
            sv_source_container=sv_source_container,
            day_zarrs={
                "source": source_day_zarrs,
                "denoised": denoised_day_zarrs,
                "pruned": pruned_day_zarrs,
                "mvbs": mvbs_zarrs,
                "nasc": nasc_zarrs,
            },
        )

    finally:
        if client is not None:
            client.close()

    total_time = time.time() - pipeline_start
    logger.info(
        "Pipeline complete. Total time: %.1fs (%.1f min). Output: %s",
        total_time, total_time / 60, output_container,
    )


# ═══════════════════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════════════════


def parse_args() -> PipelineConfig:
    parser = argparse.ArgumentParser(
        description="Process Saildrone TPOS 2023 from raw EK80 files (zarr v3 pipeline)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )

    # Mode
    parser.add_argument(
        "--local-test",
        action="store_true",
        help="Quick local test (1 day, 2 workers, 6 GB each)",
    )

    # Data source
    parser.add_argument("--cruise-id", default="SD_TPOS2023_v03")
    parser.add_argument("--output-container", default="")
    parser.add_argument(
        "--file-share",
        default="saildroneraw",
        help="Azure File Share name containing raw .raw files",
    )
    parser.add_argument(
        "--file-share-path",
        default="DATA",
        help="Directory within the file share",
    )

    # Calibration
    parser.add_argument(
        "--calibration-file",
        default="",
        help="Path to calibration_values.xlsx (Saildrone Excel format)",
    )

    # GPS
    parser.add_argument(
        "--gps-container",
        default="",
        help="Azure blob container with GPS GeoParquet (e.g. 'gpsdata')",
    )
    parser.add_argument(
        "--gps-blob-path",
        default="",
        help="Path prefix within gps-container (default: {cruise_id}/)",
    )
    parser.add_argument(
        "--gps-dir",
        default="",
        help="Local directory of GPS GeoParquet files (read recursively). "
             "Alternative to --gps-container for hosts without cloud access.",
    )

    # Date range
    parser.add_argument("--start-date", help="Start date (YYYY-MM-DD)")
    parser.add_argument("--end-date", help="End date (YYYY-MM-DD)")

    # Dask
    parser.add_argument("--scheduler", help="Dask scheduler address")
    parser.add_argument("--n-workers", type=int, default=2)
    parser.add_argument("--memory-limit", default="6GB")
    parser.add_argument(
        "--threads-per-worker", type=int, default=1,
        help="Threads in each local Dask worker. Reads and decompression of a store's "
             "chunks run in parallel across them (default: 1).",
    )
    parser.add_argument(
        "--parallel-workers", type=int, default=0,
        help="Max parallel stage workers (denoise, NASC, echograms). "
             "0 = auto-detect from available RAM (default: 0).",
    )

    # Processing toggles
    parser.add_argument("--skip-denoising", action="store_true")
    parser.add_argument("--skip-echograms", action="store_true")
    parser.add_argument("--skip-pmtiles", action="store_true")
    parser.add_argument("--skip-nasc", action="store_true")
    parser.add_argument("--skip-mvbs", action="store_true")
    parser.add_argument(
        "--skip-combined-echograms",
        action="store_true",
        help="Skip the combined long+short pulse 38 kHz 24h per-day echograms. "
             "The per-category echograms still run.",
    )
    parser.add_argument(
        "--skip-pruning", action="store_true",
        help="Skip Stage 6b (drop noisy pings) — feed denoised/masked Sv directly to MVBS/NASC",
    )
    parser.add_argument(
        "--prune-threshold", type=float, default=0.8,
        help="NaN fraction above which a ping is dropped, for stores without per-cell "
             "flags (default: 0.8 = drop pings ≥80%% NaN)",
    )
    parser.add_argument(
        "--prune-artefact-threshold", type=float, default=0.5,
        help="Share of a ping's measured water column removed as noise artefacts at which "
             "the ping is dropped (default 0.5). Cells below the noise do not count.",
    )
    parser.add_argument(
        "--no-crosstalk", action="store_true",
        help="Disable the cross-talk detector in Stage 6b (keeps NaN-fraction pruning)",
    )
    parser.add_argument(
        "--ping-drops-file", default="",
        help="JSON of pings marked as bad data by hand, {day: {category: [[start, end], "
             "...]}} in ISO-8601 UTC, ends included. Stage 6b drops them first, even with "
             "--skip-pruning, so MVBS and NASC leave them out.",
    )
    parser.add_argument(
        "--crosstalk-ref-depth-min", type=float, default=800.0,
        help="Start of the reference band used for cross-talk detection (metres). "
             "At 38 kHz in tropical open ocean, ~800m sits below the DSL and should be quiet. "
             "Default: 800",
    )
    parser.add_argument(
        "--crosstalk-ref-depth-max", type=float, default=1200.0,
        help="End of the reference band (metres). Default: 1200",
    )
    parser.add_argument(
        "--crosstalk-threshold-db", type=float, default=6.0,
        help="Elevation above the median reference-band Sv (in dB) that flags a ping as cross-talk. "
             "Default: 6 dB. Lower = stricter (drops more pings); higher = permissive.",
    )
    parser.add_argument(
        "--skip-campaign-echograms", action="store_true",
        help="Skip Stage 11's campaign MVBS echogram rendering (keeps campaign zarr build)",
    )
    parser.add_argument(
        "--sv-clip-max-db", type=float, default=-10.0,
        help="Sanity clip: mask Sv samples louder than this (dB) as NaN after denoising. "
             "Catches residual cross-talk/electrical noise the mask denoisers miss. "
             "Default: -10 dB. Pass a very high value (e.g. 100) to disable.",
    )
    parser.add_argument(
        "--denoise-config",
        help="TOML file with per-frequency denoise parameters (loads EchodataConfig.from_toml)",
    )
    parser.add_argument(
        "--background-estimator", choices=["echopype", "quantile"], default="echopype",
        help="Background noise estimator: echopype's (default) or the experimental "
             "quantile estimator (oceanstream.echodata.denoise.background_estimators).",
    )
    parser.add_argument(
        "--preset",
        help="Denoise preset from the library (`oceanstream process echodata presets list`). "
             "Sets --denoise-config to the library file and --preset-key to the key.",
    )
    parser.add_argument(
        "--keep-raw", action="store_true",
        help="Keep downloaded raw files for re-use (default: delete after conversion)",
    )
    parser.add_argument(
        "--raw-cache-dir", type=str, default="",
        help="Directory to cache raw .raw files (default: /tmp/oceanstream/raw_downloads)",
    )
    parser.add_argument(
        "--raw-source",
        choices=("fileshare", "local"),
        default="fileshare",
        help="Where stage 1 lists raw .raw files from. 'local' scans --raw-dir "
             "and needs no Azure credentials.",
    )
    parser.add_argument(
        "--raw-dir", type=str, default="",
        help="Directory holding raw .raw files for --raw-source local. "
             "Treated as read-only: source files are never deleted.",
    )
    parser.add_argument(
        "--resume-stage", type=int, default=0,
        help="Resume from stage N (4=Sv from combined EchoData, 5=denoise, 6=after denoise, 9=after MVBS/NASC, 11=campaign zarr only). "
             "Reconstructs intermediate data from existing output zarrs.",
    )
    parser.add_argument(
        "--sv-source-container", default="",
        help="Container holding the stage-4 Sv zarrs to resume from. Defaults to "
             "--output-container. Set it to share one immutable Sv source across "
             "several runs; requires --resume-stage >= 5 and must differ from the "
             "output container. The source container is never written to. On the "
             "S3 backend it may be an s3:// URI outside --s3-prefix, such as Sv "
             "published by another pipeline (s3://bucket/hpc/products/HB2402); "
             "on the local backend, an absolute folder.",
    )
    parser.add_argument(
        "--stop-after-stage", type=int, default=0,
        help="Stop after stage N (0 = run everything). Use 9 for single-day runs "
             "so the campaign-aggregation stages are skipped.",
    )
    parser.add_argument(
        "--strict", action="store_true",
        help="Abort with a non-zero exit on any configured filter/channel failure, "
             "missing expected day/category, or failed required product, instead of "
             "warning and continuing.",
    )
    parser.add_argument(
        "--force", action="store_true",
        help="Allow writing into a non-empty output container.",
    )
    parser.add_argument(
        "--emit-denoise-diagnostics", action="store_true",
        help="Emit per-day denoise stats JSON and a separate compressed masks zarr. "
             "Masks are then dropped from the denoised/pruned/MVBS/NASC data path.",
    )
    parser.add_argument(
        "--preset-key", default="",
        help="Preset identifier recorded in the diagnostics artifacts (e.g. 'tpv3').",
    )
    parser.add_argument(
        "--expected-categories", default="long_pulse,short_pulse",
        help="Comma-separated pulse categories every expected day must provide "
             "when resuming (default: long_pulse,short_pulse).",
    )
    parser.add_argument("--save-netcdf", action="store_true")
    parser.add_argument("--save-nasc-netcdf", action="store_true")
    parser.add_argument("--save-mvbs-netcdf", action="store_true")

    # MVBS/NASC params
    parser.add_argument("--mvbs-range-bin", default="1m")
    parser.add_argument("--mvbs-ping-time-bin", default="10s")
    parser.add_argument(
        "--mvbs-fill-gaps",
        action="store_true",
        help="Fill MVBS bins emptied only by artefact removal with the mean of the bins "
             "around them. Bins below the noise (-999 dB) stay as they are.",
    )
    parser.add_argument(
        "--mvbs-fill-window",
        default="11x3",
        help="Gap-filling window as PINGxRANGE MVBS bins, both odd: ping-time bins wide, "
             "range bins tall (default: 11x3).",
    )
    parser.add_argument("--nasc-range-bin", default="10m")
    parser.add_argument("--nasc-dist-bin", default="0.5nmi")

    parser.add_argument(
        "--single-pulse",
        action="store_true",
        help="Keep only each complex channel's commonest pulse of the day: another pulse needs "
             "its own calibration and range grid. Other channels keep their pings.",
    )
    parser.add_argument(
        "--sonar-model",
        default="EK80",
        choices=["EK80", "EK60"],
        help="Format of the raw files, read from the files themselves: NCEI files EK80-format "
             "data under EK60 folders too. Default EK80.",
    )

    # EK80 parameters
    parser.add_argument(
        "--waveform-mode",
        default="CW",
        choices=["CW", "BB"],
        help="EK80 waveform mode",
    )
    parser.add_argument(
        "--encode-mode",
        default="complex",
        choices=["complex", "power", "auto"],
        help="EK80 encode mode; auto picks complex or power per group of files, and calibrates "
             "each channel from its own samples when one file holds both",
    )
    parser.add_argument(
        "--fm-channels",
        default="skip",
        choices=["skip", "include"],
        help="EK80 files with FM (LFM) pings: skip leaves them out as category broadband; "
             "include calibrates their FM channels too, as a channel named '<id> FM' with "
             "band-averaged Sv, next to the files' CW channels. include needs --sv-per-file "
             "and --sv-range-bin-m",
    )

    # Depth
    parser.add_argument(
        "--seabed-mask",
        action="store_true",
        help="Enable Stage 6: detect the seabed and mask it (and everything "
             "below) before MVBS/NASC. Off by default (open-ocean campaigns).",
    )
    parser.add_argument(
        "--sv-float32",
        action="store_true",
        help="Store Sv, echo_range and depth as float32 instead of float64.",
    )
    parser.add_argument(
        "--mvbs-echograms-only",
        action="store_true",
        help="Render per-day echograms from MVBS only, skipping the "
             "full-resolution source/denoised/pruned panels.",
    )
    parser.add_argument(
        "--keep-intermediate",
        action="store_true",
        help="Keep the combined per-day EchoData after Sv is computed.",
    )
    parser.add_argument(
        "--chunk-ping-time",
        type=int,
        default=0,
        help="Pings per Dask chunk (default: 1000). Lower it when a ping "
             "holds many range samples and Stage 4 runs out of memory.",
    )
    parser.add_argument(
        "--reuse-converted",
        action="store_true",
        help="Reuse per-file EchoData Zarrs already in the intermediate "
             "directory instead of converting again.",
    )
    parser.add_argument(
        "--env-params-file",
        default="",
        help="JSON file of environment parameters for compute_Sv, keyed by day "
             "(YYYY-MM-DD) with an optional 'default' entry; each entry gives "
             "temperature, salinity, pressure and pH. Default: values in the raw files.",
    )
    parser.add_argument(
        "--ctd-file",
        default="",
        help="CCHDO CF netCDF of the cruise's CTD casts (<expocode>_ctd.nc). Sound speed and "
             "absorption then come from the casts either side of each ping, and Sv is "
             "corrected to the mean absorption along each sample's path. Excludes "
             "--env-params-file.",
    )
    parser.add_argument(
        "--water-from-globe", action="store_true",
        help="Take sound speed and absorption from the OceanStream globe: ocean-model water "
             "columns along the day's GPS track, corrected with measured profiles nearby, used "
             "like CTD casts (Sv corrected to the mean absorption along each sample's path). "
             "Needs the globe reachable from where the pipeline runs; an API key in "
             "OCEANSTREAM_GLOBE_API_KEY reaches waters outside the globe's mirror. Excludes "
             "--ctd-file and --env-params-file.",
    )
    parser.add_argument(
        "--globe-model", choices=["auto", "glorys", "anfc"], default="auto",
        help="With --water-from-globe: the ocean model. auto (default) takes the GLORYS12 "
             "reanalysis where it covers the day, else the analysis and forecast (anfc).",
    )
    parser.add_argument(
        "--globe-no-insitu", action="store_true",
        help="With --water-from-globe: model columns only, not corrected with measured profiles.",
    )
    parser.add_argument(
        "--globe-url", default="",
        help="With --water-from-globe: the globe's address. Default: $OCEANSTREAM_GLOBE_URL, "
             "else https://globe.oceanstream.io.",
    )
    parser.add_argument(
        "--sv-per-file", action="store_true",
        help="Compute Sv for each file right after conversion and join the day's Sv in time, "
             "instead of combining a day's EchoData first. Needs far less disk for large days.",
    )
    parser.add_argument(
        "--sv-workers", type=int, default=1,
        help="With --sv-per-file: files converted and calibrated at once, one process each "
             "(about 5-9 GB per 500 MB EK80 file). Default 1.",
    )
    parser.add_argument(
        "--delete-raw-after-convert", action="store_true",
        help="Delete each raw file once converted, even from --raw-dir (staged copies).",
    )
    parser.add_argument(
        "--cal-params-file",
        default="",
        help="Calibration XML of <case kHz= g= SA= equivalentBeamAngle=/> entries (MFRI/PANGAEA "
             "format); replaces gain, Sa correction and equivalent beam angle from the raw files.",
    )
    parser.add_argument(
        "--seabed-mask-offset",
        type=float,
        default=0.0,
        help="Start the seabed mask this many metres above the detected seabed "
             "(default: 0).",
    )
    parser.add_argument(
        "--seabed-min-range",
        type=float,
        default=10.0,
        help="Range below the transducer (metres) where the seabed search starts (default: 10). "
             "Lower it where the seabed can be shallower than 10 m of range, e.g. 3 for the "
             "NEFSC Bigelow near port and Saildrones on the coast; the transmit pulse above "
             "the search start never backs a line.",
    )
    parser.add_argument(
        "--seabed-line",
        choices=["deepest", "edge"],
        default="deepest",
        help="Which part of the seabed echo the detected seabed is: 'deepest' "
             "(default) is the deepest strong sample, in the echo's tail several "
             "metres below the seabed; 'edge' is the leading edge, the seabed "
             "surface itself. Set --seabed-mask-offset to match: a few metres "
             "for 'deepest', about half a metre for 'edge'.",
    )
    parser.add_argument(
        "--sv-range-bin-m",
        type=float,
        default=0.0,
        help="Average Sv (linear domain) into range bins of about this size "
             "(metres) before saving. 0 = keep native sample resolution (default).",
    )
    parser.add_argument(
        "--max-range-m",
        type=float,
        default=0.0,
        help="Crop every channel to this range (metres) at conversion. "
             "0 = keep the full recorded range (default).",
    )
    parser.add_argument(
        "--depth-offset",
        type=float,
        default=1.9,
        help="Transducer depth below waterline in metres (default: 1.9 for Saildrone)",
    )
    parser.add_argument(
        "--depth-from-platform",
        action="store_true",
        help="Take the transducer depth from each set of files' Platform group (water level + "
             "drop keel offset + transducer z offset) instead of --depth-offset, for ships whose "
             "drop keel moves, such as the NEFSC Henry B. Bigelow.",
    )
    parser.add_argument(
        "--ping-time-offset",
        type=float,
        default=0.0,
        help="Seconds added to every timestamp of the raw files, for a recorder clock that was "
             "wrong (e.g. -25200 for a clock 7 h fast). File dates are corrected before the "
             "date filter, so --start-date/--end-date select corrected UTC days.",
    )

    # Storage mode
    parser.add_argument(
        "--storage-backend",
        choices=("azure", "local", "s3"),
        default=None,
        help="Where zarr stores, echograms and NetCDFs are written. "
             "Default: 'local' when --local-save/--upload-after is given, else 'azure'.",
    )
    parser.add_argument(
        "--s3-bucket", default="",
        help="Target bucket for --storage-backend s3 (required for that backend)",
    )
    parser.add_argument(
        "--s3-prefix", default="",
        help="Key prefix inside --s3-bucket (default: bucket root)",
    )
    parser.add_argument(
        "--s3-endpoint-url", default="",
        help="S3 endpoint (e.g. https://minio.dive.edito.eu). "
             "Default: AWS_S3_ENDPOINT / S3_ENDPOINT_URL.",
    )
    parser.add_argument(
        "--s3-region", default="",
        help="S3 region name (default: AWS_DEFAULT_REGION)",
    )
    parser.add_argument(
        "--local-save",
        type=str,
        default="",
        metavar="DIR",
        help="Save all outputs to local directory instead of Azure. "
             "Zarrs, echograms, NetCDFs all go under DIR/container/.",
    )
    parser.add_argument(
        "--upload-after",
        action="store_true",
        help="Process locally for speed, then bulk-upload to Azure at the end. "
             "Uses --local-save dir (or /mnt/data/output) during processing.",
    )

    # Surface exclusion
    parser.add_argument(
        "--surface-exclusion-depth",
        type=float,
        default=1.9,
        help="Exclude depth bins above this value (metres) from MVBS/NASC "
             "(default: 1.9 for Saildrone transducer depth)",
    )

    # Azure VM
    parser.add_argument("--auto-deallocate", action="store_true",
                        help="Deallocate the Azure VM after pipeline completes")
    parser.add_argument("--vm-name", default="oceanstream-batch-vm")

    # Output
    parser.add_argument("--output-dir", default="/tmp/oceanstream/batch_output")
    parser.add_argument("--colormap", default="ocean_r")
    parser.add_argument(
        "--colormaps",
        default="",
        metavar="LIST",
        help="Comma-separated list of colormap names to render each echogram in. "
             "Supported: any matplotlib built-in (ocean_r, jet, viridis, …) plus "
             "EK500 (the legacy Simrad palette). Filename gets a '--{cmap}' suffix "
             "when >1 colormap is requested. When empty, falls back to --colormap.",
    )
    parser.add_argument(
        "--qc-file",
        type=str,
        default="",
        metavar="PATH",
        help="Path to QC JSON file with flagged time windows to overlay on "
             "echograms (see oceanstream.echodata.plot.qc for schema). "
             "Overlays are visual-only — data is NOT masked out.",
    )

    args = parser.parse_args()

    if args.preset:
        if args.denoise_config:
            parser.error("--preset and --denoise-config are mutually exclusive")
        from oceanstream.echodata.presets import PresetError, preset_path

        try:
            args.denoise_config = str(preset_path(args.preset))
        except PresetError as e:
            parser.error(str(e))
        args.preset_key = args.preset_key or args.preset

    # Build config
    if args.local_test:
        cfg = PipelineConfig.for_local_test(
            start_date=args.start_date or "2023-06-25",
            end_date=args.end_date or "2023-06-25",
        )
        # Override Dask for local raw processing (lower memory per worker)
        cfg.dask.n_workers = args.n_workers
        cfg.dask.memory_limit = args.memory_limit
    else:
        cfg = PipelineConfig()
        cfg.cruise_id = args.cruise_id
        if args.start_date:
            cfg.start_date = datetime.fromisoformat(args.start_date)
        if args.end_date:
            cfg.end_date = datetime.fromisoformat(args.end_date)
        cfg.dask.scheduler_address = args.scheduler
        cfg.dask.n_workers = args.n_workers
        cfg.dask.memory_limit = args.memory_limit

    # Common overrides
    cfg.dask.threads_per_worker = max(1, args.threads_per_worker)
    cfg.resume_stage = args.resume_stage
    cfg.output_container = args.output_container or cfg.output_container
    cfg.sv_source_container = args.sv_source_container
    cfg.stop_after_stage = args.stop_after_stage
    cfg.strict = args.strict
    cfg.force = args.force
    cfg.emit_denoise_diagnostics = args.emit_denoise_diagnostics
    cfg.preset_key = args.preset_key
    cfg.expected_categories = [
        c.strip() for c in args.expected_categories.split(",") if c.strip()
    ]
    cfg.skip_denoising = args.skip_denoising
    cfg.skip_echograms = args.skip_echograms
    cfg.skip_pmtiles = args.skip_pmtiles
    cfg.skip_nasc = args.skip_nasc
    cfg.skip_mvbs = args.skip_mvbs
    cfg.skip_combined_echograms = args.skip_combined_echograms
    cfg.mvbs_echograms_only = args.mvbs_echograms_only
    cfg.prune.enabled = not args.skip_pruning
    cfg.prune.drop_threshold = args.prune_threshold
    cfg.prune.artefact_threshold = args.prune_artefact_threshold
    cfg.prune.crosstalk_enabled = not args.no_crosstalk
    cfg.prune.crosstalk_ref_depth_min = args.crosstalk_ref_depth_min
    cfg.prune.crosstalk_ref_depth_max = args.crosstalk_ref_depth_max
    cfg.prune.crosstalk_threshold_db = args.crosstalk_threshold_db
    if args.ping_drops_file:
        try:
            cfg.prune.ping_drops = _read_ping_drops(Path(args.ping_drops_file))
        except (OSError, ValueError) as e:
            parser.error(f"--ping-drops-file {args.ping_drops_file}: {e}")
    cfg.skip_campaign_echograms = args.skip_campaign_echograms
    cfg.denoise.sv_clip_max_db = args.sv_clip_max_db
    cfg.save_to_netcdf = args.save_netcdf
    cfg.save_nasc_to_netcdf = args.save_nasc_netcdf or cfg.save_nasc_to_netcdf
    cfg.save_mvbs_to_netcdf = args.save_mvbs_netcdf or cfg.save_mvbs_to_netcdf
    cfg.colormap = args.colormap
    cfg.colormaps = [c.strip() for c in args.colormaps.split(",") if c.strip()]
    cfg.qc_file = Path(args.qc_file) if args.qc_file else None
    cfg.local_output_dir = Path(args.output_dir)

    # MVBS / NASC
    cfg.mvbs.range_bin = args.mvbs_range_bin
    cfg.mvbs.ping_time_bin = args.mvbs_ping_time_bin
    if args.mvbs_fill_gaps:
        window = args.mvbs_fill_window
        try:
            pings, ranges = (int(part) for part in window.lower().split("x"))
        except ValueError:
            parser.error(f"--mvbs-fill-window must be PINGxRANGE, e.g. 11x3, not {window!r}.")
        if min(pings, ranges) < 1 or pings % 2 == 0 or ranges % 2 == 0:
            parser.error(f"--mvbs-fill-window sizes must be odd and at least 1, not {window}.")
        cfg.mvbs.fill_window = (pings, ranges)
    cfg.nasc.range_bin = args.nasc_range_bin
    cfg.nasc.dist_bin = args.nasc_dist_bin

    # Raw conversion settings
    cfg.raw.file_share_name = args.file_share
    cfg.raw.file_share_path = args.file_share_path
    cfg.raw.calibration_file = args.calibration_file
    cfg.raw.sonar_model = args.sonar_model
    cfg.raw.single_pulse = args.single_pulse
    cfg.raw.waveform_mode = args.waveform_mode
    cfg.raw.encode_mode = args.encode_mode
    cfg.raw.depth_offset = args.depth_offset
    cfg.raw.depth_from_platform = args.depth_from_platform
    cfg.raw.ping_time_offset_s = args.ping_time_offset
    cfg.raw.max_range_m = args.max_range_m
    cfg.raw.sv_float32 = args.sv_float32
    cfg.raw.keep_intermediate = args.keep_intermediate
    if args.chunk_ping_time > 0:
        cfg.chunks.ping_time = args.chunk_ping_time
    cfg.raw.reuse_converted = args.reuse_converted
    cfg.raw.env_params_file = args.env_params_file
    cfg.raw.ctd_file = args.ctd_file
    cfg.raw.cal_params_file = args.cal_params_file
    cfg.raw.sv_per_file = args.sv_per_file
    cfg.raw.delete_raw_after_convert = args.delete_raw_after_convert
    cfg.raw.sv_workers = max(1, args.sv_workers)
    if cfg.raw.sv_workers > 1 and not cfg.raw.sv_per_file:
        parser.error("--sv-workers needs --sv-per-file.")
    cfg.raw.water_from_globe = args.water_from_globe
    cfg.raw.globe_model = args.globe_model
    cfg.raw.globe_insitu = not args.globe_no_insitu
    cfg.raw.globe_url = args.globe_url
    if sum(map(bool, (cfg.raw.ctd_file, cfg.raw.env_params_file, cfg.raw.water_from_globe))) > 1:
        parser.error("--ctd-file, --env-params-file and --water-from-globe each set the water "
                     "properties; use one.")
    if (args.globe_model != "auto" or args.globe_no_insitu or args.globe_url) \
            and not cfg.raw.water_from_globe:
        parser.error("--globe-model, --globe-no-insitu and --globe-url need --water-from-globe.")
    cfg.apply_seabed_mask = args.seabed_mask
    cfg.seabed_mask_offset = args.seabed_mask_offset
    cfg.seabed_line = args.seabed_line
    cfg.seabed_min_range = args.seabed_min_range
    cfg.raw.sv_range_bin_m = args.sv_range_bin_m
    cfg.raw.fm_channels = args.fm_channels
    if cfg.raw.fm_channels == "include":
        if not cfg.raw.sv_per_file:
            parser.error("--fm-channels include needs --sv-per-file: files with and without FM "
                         "pings have different beam groups, and echopype cannot combine them.")
        if cfg.raw.sv_range_bin_m <= 0:
            parser.error("--fm-channels include needs --sv-range-bin-m (e.g. 0.18): FM Sv is "
                         "pulse-compressed at the full sample rate, about 16 times the samples of "
                         "a CW channel.")
        if cfg.raw.sonar_model != "EK80":
            parser.error("--fm-channels include is for EK80 data.")
    if args.raw_cache_dir:
        cfg.raw.local_raw_dir = Path(args.raw_cache_dir)
    cfg.keep_raw = args.keep_raw

    # Raw source — local mount vs Azure File Share
    cfg.raw_source = args.raw_source
    if cfg.raw_source == "local":
        if not args.raw_dir:
            parser.error("--raw-source local requires --raw-dir")
        cfg.raw.local_source_dir = Path(args.raw_dir).expanduser()
        if not cfg.raw.local_source_dir.is_dir():
            parser.error(f"--raw-dir {cfg.raw.local_source_dir} is not a directory")
        # Source files belong to the user, not to the pipeline's scratch space.
        cfg.keep_raw = True

    # Storage backend
    cfg.storage_backend = args.storage_backend or (
        "local" if (args.local_save or args.upload_after) else "azure"
    )
    if cfg.storage_backend == "s3":
        if not args.s3_bucket:
            parser.error("--storage-backend s3 requires --s3-bucket")
        cfg.s3.bucket = args.s3_bucket
        cfg.s3.prefix = args.s3_prefix
        cfg.s3.endpoint_url = args.s3_endpoint_url
        cfg.s3.region = args.s3_region

    # Local save mode
    cfg.upload_after = args.upload_after
    if args.upload_after and not args.local_save:
        # Default to /mnt/data/output for fast local NVMe processing
        cfg.local_save_dir = Path("/mnt/data/output")
    else:
        cfg.local_save_dir = Path(args.local_save) if args.local_save else None

    # GPS
    cfg.gps_container = args.gps_container
    cfg.gps_blob_path = args.gps_blob_path
    cfg.gps_dir = args.gps_dir

    # Surface exclusion
    cfg.surface_exclusion_depth = args.surface_exclusion_depth

    # Parallel stage workers (denoise, NASC, echograms)
    cfg.parallel_workers = args.parallel_workers

    # Azure VM
    cfg.azure_vm.auto_deallocate = args.auto_deallocate
    cfg.azure_vm.vm_name = args.vm_name

    # Denoise config from TOML (per-frequency params)
    if args.denoise_config:
        from oceanstream.echodata.config import EchodataConfig

        cfg.preset_toml = str(Path(args.denoise_config).resolve())
        echo_cfg = EchodataConfig.from_toml(Path(args.denoise_config))
        from oceanstream.echodata.presets import (
            PresetError,
            integration_from_toml,
            load_preset,
        )

        try:
            cfg.integration_layers = load_preset(Path(args.denoise_config)).integration
        except PresetError:
            # Not a complete preset (the Denoise Lab writes only the parameters its
            # filters use), but its integration layer applies all the same.
            cfg.integration_layers = integration_from_toml(Path(args.denoise_config))
        if cfg.integration_layers:
            logger.info("Integration layers from the denoise config: %s", cfg.integration_layers)
        cfg.denoise = type(cfg.denoise)(
            enabled=True,
            methods=echo_cfg.denoise.methods,
            use_frequency_specific=echo_cfg.denoise.use_frequency_specific,
            frequency_params=echo_cfg.denoise.frequency_params,
            # Background
            background_num_side_pings=echo_cfg.denoise.background_num_side_pings,
            background_range_window=echo_cfg.denoise.background_range_window,
            background_ping_window=echo_cfg.denoise.background_ping_window,
            background_snr_threshold=echo_cfg.denoise.background_snr_threshold,
            background_noise_max=echo_cfg.denoise.background_noise_max,
            # Impulse
            impulse_threshold_db=echo_cfg.denoise.impulse_threshold_db,
            impulse_num_lags=echo_cfg.denoise.impulse_num_lags,
            impulse_vertical_bin=echo_cfg.denoise.impulse_vertical_bin,
            impulse_ping_lags=list(echo_cfg.denoise.impulse_ping_lags),
            # Transient
            transient_n=echo_cfg.denoise.transient_n,
            transient_exclude_above=echo_cfg.denoise.transient_exclude_above,
            transient_depth_bin=echo_cfg.denoise.transient_depth_bin,
            transient_n_pings=echo_cfg.denoise.transient_n_pings,
            transient_threshold_db=echo_cfg.denoise.transient_threshold_db,
            # Attenuation
            attenuation_threshold=echo_cfg.denoise.attenuation_threshold,
            attenuation_upper_limit=echo_cfg.denoise.attenuation_upper_limit,
            attenuation_lower_limit=echo_cfg.denoise.attenuation_lower_limit,
            attenuation_side_pings=echo_cfg.denoise.attenuation_side_pings,
            reference_ping_interval_s=echo_cfg.denoise.reference_ping_interval_s,
            session_gap_minutes=echo_cfg.denoise.session_gap_minutes,
            cascade=echo_cfg.denoise.cascade,
        )
    cfg.denoise.background_estimator = args.background_estimator

    return cfg


def _bulk_upload_to_azure(local_dir: Path, container: str) -> None:
    """Upload all files from local output directory to Azure Blob Storage.

    Uses a ThreadPoolExecutor to upload multiple blobs in parallel.
    Skips files that already exist in Azure with the same size.
    """
    import os
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from azure.storage.blob import ContainerClient

    conn_str = os.environ.get("AZURE_STORAGE_CONNECTION_STRING", "")
    if not conn_str:
        logger.error("AZURE_STORAGE_CONNECTION_STRING not set — cannot upload")
        return

    source_dir = local_dir / container
    if not source_dir.exists():
        logger.error("Local output directory %s does not exist", source_dir)
        return

    client = ContainerClient.from_connection_string(conn_str, container)
    try:
        client.create_container()
    except Exception:
        pass  # already exists

    # Collect all files to upload
    files_to_upload = []
    for root, _dirs, files in os.walk(source_dir):
        for fname in files:
            local_path = Path(root) / fname
            blob_name = str(local_path.relative_to(source_dir))
            files_to_upload.append((local_path, blob_name))

    logger.info("Uploading %d files from %s to container '%s'", len(files_to_upload), source_dir, container)

    # Build set of existing blobs with their sizes for skip logic
    existing = {}
    try:
        for blob in client.list_blobs():
            existing[blob.name] = blob.size
    except Exception:
        pass

    uploaded = 0
    skipped = 0

    def _upload_one(local_path: Path, blob_name: str) -> bool:
        size = local_path.stat().st_size
        if blob_name in existing and existing[blob_name] == size:
            return False  # skip — same size
        with open(local_path, "rb") as f:
            client.upload_blob(blob_name, f, overwrite=True)
        return True

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {
            pool.submit(_upload_one, lp, bn): bn
            for lp, bn in files_to_upload
        }
        for fut in as_completed(futures):
            try:
                if fut.result():
                    uploaded += 1
                else:
                    skipped += 1
            except Exception as e:
                logger.warning("Upload failed for %s: %s", futures[fut], e)

    elapsed = time.time() - t0
    logger.info(
        "Upload complete: %d uploaded, %d skipped (same size) in %.1fs",
        uploaded, skipped, elapsed,
    )


def main():
    cfg = parse_args()

    logger.info("=" * 70)
    logger.info("Saildrone TPOS 2023 — Raw EK80 Pipeline (zarr v3)")
    logger.info("=" * 70)
    logger.info("Cruise: %s", cfg.cruise_id)
    if cfg.raw_source == "local":
        logger.info("Raw source: local dir %s", cfg.raw.local_source_dir)
    else:
        logger.info("File share: %s/%s", cfg.raw.file_share_name, cfg.raw.file_share_path)
    logger.info(
        "Date range: %s → %s",
        cfg.start_date.date() if cfg.start_date else "start",
        cfg.end_date.date() if cfg.end_date else "end",
    )
    logger.info("Calibration: %s", cfg.raw.calibration_file or "(none)")
    logger.info(
        "EK80 mode: waveform=%s, encode=%s",
        cfg.raw.waveform_mode,
        cfg.raw.encode_mode,
    )
    logger.info("Depth offset: %.1fm", cfg.raw.depth_offset)
    logger.info(
        "Dask: %d workers x %d threads, %s each",
        cfg.dask.n_workers, cfg.dask.threads_per_worker, cfg.dask.memory_limit,
    )
    logger.info(
        "Parallel stage workers: %d (0=auto → %d)",
        cfg.parallel_workers, cfg.effective_parallel_workers(),
    )
    logger.info(
        "Denoise: %s", "enabled" if not cfg.skip_denoising else "disabled"
    )
    if not cfg.skip_denoising and cfg.denoise.use_frequency_specific:
        freqs = list(cfg.denoise.frequency_params.keys()) if cfg.denoise.frequency_params else []
        logger.info("Denoise mode: per-frequency (%s)", ", ".join(str(f) for f in freqs) or "presets")
    elif not cfg.skip_denoising:
        logger.info("Denoise mode: global (methods=%s)", cfg.denoise.methods)
    logger.info(
        "GPS source: %s",
        cfg.gps_dir or (
            f"{cfg.gps_container}/{cfg.gps_blob_path or cfg.cruise_id + '/'}" if cfg.gps_container else "(none)"
        ),
    )
    if cfg.local_save_dir and cfg.upload_after:
        logger.info("Storage: LOCAL → %s (will upload to Azure after)", cfg.local_save_dir)
    elif cfg.local_save_dir:
        logger.info("Storage: LOCAL → %s", cfg.local_save_dir)
    elif cfg.storage_backend == "s3":
        logger.info(
            "Storage: S3 → s3://%s/%s", cfg.s3.bucket, cfg.s3.prefix or "",
        )
    else:
        logger.info("Storage: Azure Blob")
    logger.info("=" * 70)

    # Patch storage before pipeline imports (function-level imports)
    if cfg.storage_backend == "local" and cfg.local_save_dir:
        from local_storage import patch_storage

        patch_storage(cfg.local_save_dir)
    elif cfg.storage_backend == "s3":
        from s3_storage import patch_storage as patch_s3_storage

        patch_s3_storage(
            cfg.s3.bucket,
            cfg.s3.prefix,
            endpoint_url=cfg.s3.endpoint_url or None,
            region=cfg.s3.region or None,
        )

    try:
        run_pipeline(cfg)
    except KeyboardInterrupt:
        logger.info("Pipeline interrupted by user")
        raise SystemExit(130)
    except Exception:
        logger.exception("Pipeline failed with error")
        raise

    # Bulk upload to Azure after local processing
    if cfg.upload_after and cfg.local_save_dir:
        _bulk_upload_to_azure(cfg.local_save_dir, cfg.output_container)

    if cfg.azure_vm.auto_deallocate:
        from infra import deallocate_vm
        logger.info("Auto-deallocating VM...")
        try:
            deallocate_vm(cfg.azure_vm)
        except Exception as e:
            logger.warning("VM deallocation failed: %s", e)


if __name__ == "__main__":
    main()
