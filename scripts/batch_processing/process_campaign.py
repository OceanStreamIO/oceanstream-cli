#!/usr/bin/env python3
"""Standalone Dask-based processing script for the Saildrone TPOS 2023 campaign.

Processes pre-computed Sv Zarr stores through:
  GPS merge → day concatenation → denoise → seabed mask →
  MVBS/NASC → echograms → PMTiles/COG → campaign-wide Zarr

Uses the **oceanstream** library for all processing and the Dask
distributed scheduler for parallelism (no Prefect dependency).

Usage:
    # Local test (2 days)
    python process_campaign.py --local-test

    # Local with date range
    python process_campaign.py --start-date 2023-06-22 --end-date 2023-06-28

    # Full campaign on remote Dask cluster
    python process_campaign.py --scheduler tcp://10.0.1.4:8786

    # On Azure VM (reads config from env vars)
    python process_campaign.py --from-env --auto-deallocate
"""

from __future__ import annotations

import argparse
import gc
import json
import logging
import os
import sys
import tempfile
import time
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

load_dotenv()


def _release_memory() -> None:
    """GC + force glibc to return freed pages to OS (Linux only)."""
    gc.collect()
    try:
        import ctypes
        libc = ctypes.CDLL("libc.so.6")
        libc.malloc_trim(0)
    except (OSError, AttributeError):
        pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
    force=True,
)
logger = logging.getLogger(__name__)

# Force line-buffered stdout for nohup/redirect compatibility
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

# Suppress verbose Azure SDK HTTP logging
logging.getLogger("azure").setLevel(logging.WARNING)
logging.getLogger("azure.core.pipeline.policies.http_logging_policy").setLevel(logging.WARNING)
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

# Suppress the repetitive "Running on a single-machine scheduler when a
# distributed client is active" warning that fires on every synchronous
# compute() / to_zarr() call.
import warnings
warnings.filterwarnings(
    "ignore",
    message="Running on a single-machine scheduler",
    category=UserWarning,
)

# ---------------------------------------------------------------------------
# Imports from oceanstream and local config
# ---------------------------------------------------------------------------
from config import PipelineConfig

# Lazy imports for heavy libraries happen inside functions to keep startup fast.


def _save_netcdf_to_blob(ds, nc_path: str, container: str) -> None:
    """Save an xarray Dataset as NetCDF and upload to Azure blob storage.

    Mirrors the approach from saildrone-data's save_dataset_to_netcdf:
    use engine='netcdf4' + NETCDF4 format (native Unicode support) and
    skip compression for string/object variables.
    """
    import tempfile
    import numpy as np
    from oceanstream.echodata.storage import upload_file_to_blob

    try:
        ds_computed = ds.compute()
        # Convert booleans to int8 (NetCDF has no bool type)
        for var in list(ds_computed.data_vars):
            if ds_computed[var].dtype == bool:
                ds_computed[var] = ds_computed[var].astype(np.int8)

        # Build encoding: compress numeric vars, skip string/object vars
        encoding = {}
        for var in ds_computed.data_vars:
            if ds_computed[var].dtype.kind in {"U", "S", "O"}:
                encoding[var] = {}
            else:
                encoding[var] = {"zlib": True, "complevel": 5}

        with tempfile.NamedTemporaryFile(suffix=".nc", delete=True) as tmp:
            ds_computed.to_netcdf(
                tmp.name,
                engine="netcdf4",
                format="NETCDF4",
                encoding=encoding,
            )
            upload_file_to_blob(tmp.name, nc_path, container)
        logger.info("  Saved NetCDF: %s", nc_path)
    except Exception as e:
        logger.warning("NetCDF export failed for %s: %s", nc_path, e)


def _ensure_position_coords(ds) -> "xr.Dataset":
    """Ensure latitude/longitude exist as data vars for echopype compute_MVBS/NASC.

    echopype's _get_reduced_positions uses flox xarray_reduce on
    ds_Sv[["latitude", "longitude"]] which requires them as data variables.
    After concatenation/denoising they may end up as coords-only, and
    xarray's ds[["var"]] only selects data vars — not coords.

    TODO: Port this fix into oceanstream.echodata.compute (compute_mvbs/compute_nasc)
    so the library handles this transparently.
    """
    pos_vars = [v for v in ("latitude", "longitude") if v in ds.coords and v not in ds.data_vars]
    if pos_vars:
        ds = ds.reset_coords(pos_vars)
    return ds


def _exclude_surface(ds, depth_m: float):
    """*ds* with the samples shallower than *depth_m* masked, on the sample grid only.

    ``Dataset.where`` would spread every per-ping and per-channel variable over the
    sample grid as well: latitude, longitude and frequency_nominal then came out NaN
    wherever a ping's top sample had no depth, which is every ping once an integration
    layer starts below the exclusion, and each spread copy was rebuilt lazily from the
    stores when read.
    """
    keep = ds["depth"] >= depth_m
    grid = set(keep.dims)
    return ds.assign({v: ds[v].where(keep) for v in ds.data_vars if grid <= set(ds[v].dims)})


# ═══════════════════════════════════════════════════════════════════════════
# STAGE 0: Dask cluster setup
# ═══════════════════════════════════════════════════════════════════════════

def setup_dask_client(cfg: PipelineConfig):
    """Create or connect to a Dask distributed client.

    When ``cfg.local_save_dir`` is set the pipeline runs all stages in the
    main process without ``client.submit()``.  A distributed scheduler adds
    huge overhead for in-memory numpy data (1+ GiB graph serialisation), so
    we skip it entirely and let Dask fall back to the default synchronous /
    threaded scheduler.
    """
    local_save_dir = getattr(cfg, "local_save_dir", None)
    if local_save_dir:
        logger.info("Local storage mode — skipping Dask distributed client")
        return None

    from dask.distributed import Client, LocalCluster

    if cfg.dask.scheduler_address:
        logger.info("Connecting to Dask scheduler at %s", cfg.dask.scheduler_address)
        client = Client(cfg.dask.scheduler_address)
    else:
        logger.info(
            "Starting LocalCluster with %d workers x %d threads, %s memory each",
            cfg.dask.n_workers,
            cfg.dask.threads_per_worker,
            cfg.dask.memory_limit,
        )
        cluster = LocalCluster(
            n_workers=cfg.dask.n_workers,
            threads_per_worker=cfg.dask.threads_per_worker,
            memory_limit=cfg.dask.memory_limit,
            silence_logs=logging.WARNING,
        )
        client = Client(cluster)

    logger.info("Dask dashboard: %s", client.dashboard_link)
    _register_storage_plugin(client, cfg)
    return client


def _register_storage_plugin(client, cfg: PipelineConfig) -> None:
    """Patch storage on every Dask worker when a non-Azure backend is in use.

    Worker tasks import the storage functions inside their own process, so the
    monkeypatch applied in the driver does not reach them.
    """
    if getattr(cfg, "storage_backend", "azure") != "s3":
        return

    from s3_storage import S3StoragePlugin

    plugin = S3StoragePlugin(
        cfg.s3.bucket,
        cfg.s3.prefix,
        endpoint_url=cfg.s3.endpoint_url or None,
        region=cfg.s3.region or None,
    )
    register = getattr(client, "register_plugin", None) or client.register_worker_plugin
    register(plugin)
    logger.info("Registered S3 storage plugin on Dask workers")


# ═══════════════════════════════════════════════════════════════════════════
# STAGE 1: File discovery and grouping
# ═══════════════════════════════════════════════════════════════════════════

def discover_files(cfg: PipelineConfig) -> list[tuple[str, dict]]:
    """List Sv Zarr files and load GPS metadata.

    Supports three discovery modes:
    1. GPS data file (from DB export) — includes location data
    2. Pre-generated file list JSON (from generate_file_list.py) — fast
    3. Azure container scan (slow for large containers)
    """
    if cfg.gps_data_file and Path(cfg.gps_data_file).exists():
        from export_gps import load_gps_data

        files_list = load_gps_data(Path(cfg.gps_data_file))
        logger.info("Loaded %d file records from GPS export", len(files_list))

    elif cfg.file_list_file and Path(cfg.file_list_file).exists():
        # Pre-generated file list (from generate_file_list.py)
        with open(cfg.file_list_file) as f:
            records = json.load(f)
        files_list = []
        for rec in records:
            files_list.append((rec["zarr_path"], rec))
        logger.info("Loaded %d file records from file list", len(files_list))
    else:
        from oceanstream.echodata.storage import list_zarr_files
        from oceanstream.echodata.concat import extract_datetime
        import re

        all_zarr_paths = list_zarr_files(
            cfg.source_container, cruise_id=cfg.cruise_id,
        )
        logger.info("Found %d Zarr stores (raw) in %s/%s", len(all_zarr_paths), cfg.source_container, cfg.cruise_id)

        # Filter: keep only nested paths ({cruise}/{file_name}/{file_name}.zarr)
        # and exclude denoised copies.
        zarr_paths = []
        for zp in all_zarr_paths:
            parts = zp.parts
            if len(parts) >= 3 and parts[-2] == zp.stem and "_denoised" not in zp.stem:
                zarr_paths.append(zp)
        logger.info("After filtering (nested, non-denoised): %d files", len(zarr_paths))

        files_list = []
        for zp in sorted(zarr_paths):
            parts = zp.parts
            file_name = parts[-2]
            file_dt = None
            try:
                file_dt = extract_datetime(file_name)
            except (ValueError, AttributeError):
                pass

            rec = {
                "file_name": file_name,
                "file_freqs": None,  # will detect from data
                "file_start_time": file_dt.isoformat() if file_dt else None,
                "file_end_time": None,
                "id": file_name,
                "location_data": [],
            }
            files_list.append((str(zp), rec))

    # Apply date filter
    if cfg.start_date or cfg.end_date:
        files_list = _filter_by_date(files_list, cfg.start_date, cfg.end_date)
        logger.info("After date filter: %d files", len(files_list))

    return files_list


def _filter_by_date(
    files_list: list[tuple[str, dict]],
    start: Optional[datetime],
    end: Optional[datetime],
) -> list[tuple[str, dict]]:
    """Filter files_list by file_start_time.

    Inclusive on both ends: start <= file_start_time <= end (at end of day).
    """
    from datetime import timedelta

    filtered = []
    # If end is midnight (no time component), make it end of day
    if end and end.hour == 0 and end.minute == 0 and end.second == 0:
        end = end + timedelta(days=1) - timedelta(seconds=1)

    for source_path, rec in files_list:
        ts_str = rec.get("file_start_time")
        if not ts_str:
            filtered.append((source_path, rec))  # keep files without timestamps
            continue
        ts = datetime.fromisoformat(ts_str) if isinstance(ts_str, str) else ts_str
        if start and ts < start:
            continue
        if end and ts > end:
            continue
        filtered.append((source_path, rec))
    return filtered


def group_files_by_day(
    files_list: list[tuple[str, dict]],
    days_to_combine: int = 1,
) -> dict[str, list[tuple[str, dict]]]:
    """Group files into day batches using batch_key from oceanstream."""
    from oceanstream.echodata.concat import batch_key

    by_batch: dict[str, list[tuple[str, dict]]] = defaultdict(list)

    for source_path, rec in files_list:
        ts_str = rec.get("file_start_time")
        if ts_str:
            ts = datetime.fromisoformat(ts_str) if isinstance(ts_str, str) else ts_str
            key = batch_key(ts, window_days=days_to_combine)
        else:
            key = "unknown"
        by_batch[key].append((source_path, rec))

    return dict(sorted(by_batch.items()))


# ═══════════════════════════════════════════════════════════════════════════
# STAGE 2: Per-file processing (GPS merge + save to output container)
# ═══════════════════════════════════════════════════════════════════════════

def _freqs_to_category(file_freqs: str | None) -> str | None:
    """Convert file_freqs string to pulse category without opening the dataset.

    Returns None if file_freqs is unknown/missing (caller should detect from data).
    """
    FREQ_TO_CATEGORY = {
        "38000.0,200000.0": "short_pulse",
        "38000.0": "long_pulse",
    }
    return FREQ_TO_CATEGORY.get(file_freqs) if file_freqs else None


def process_single_file(
    source_path: str,
    file_record: dict,
    cruise_id: str,
    source_container: str,
    output_container: str,
    chunks: dict,
    save_netcdf: bool = False,
    save_echograms: bool = False,
    colormap: str = "ocean_r",
) -> tuple[str, str, str]:
    """Process one Sv Zarr file: open, merge GPS, save to output container.

    Optionally exports per-file NetCDF and echogram PNGs to match
    the export76 per-file output structure.

    Returns (pulse_category, output_zarr_path, file_name).
    """
    import xarray as xr
    from oceanstream.echodata.storage import open_sv_from_azure, save_dataset_to_azure
    from oceanstream.echodata.concat import merge_location_data, detect_pulse_category

    file_name = file_record["file_name"]
    location_data = file_record.get("location_data", [])

    logger.info("Processing file: %s", file_name)

    # Open Sv from source container using discovered path
    # source_path is the full container-relative path: cruise_id/file_name/file_name.zarr
    ds = open_sv_from_azure(
        zarr_path=source_path,
        container=source_container,
        chunks=chunks,
    )

    # Merge GPS location data if available
    if location_data:
        ds = merge_location_data(ds, location_data)
        logger.info("  Merged GPS data (%d points)", len(location_data))

    # Detect pulse category: use file_freqs from DB if available, else inspect data
    category = _freqs_to_category(file_record.get("file_freqs"))
    if category is None:
        category = detect_pulse_category(ds)

    # Clear per-variable Zarr encoding that may conflict with Dask chunking.
    # Variables like echo_range carry encoding['chunks'] from the source store
    # that can mismatch our Dask chunks, causing ValueError on to_zarr().
    for var in ds.data_vars:
        ds[var].encoding.clear()
    for coord in ds.coords:
        ds[coord].encoding.clear()

    # Save to output container using the same path structure
    output_zarr = f"{cruise_id}/{file_name}/{file_name}.zarr"
    save_dataset_to_azure(ds, zarr_path=output_zarr, container=output_container)
    logger.info("  Saved to %s/%s [%s]", output_container, output_zarr, category)

    # Per-file NetCDF export
    if save_netcdf:
        nc_path = f"{cruise_id}/{file_name}/{file_name}.nc"
        _save_netcdf_to_blob(ds, nc_path, output_container)

    # Per-file echogram PNGs
    if save_echograms:
        try:
            from oceanstream.echodata.plot.echogram import plot_and_upload_echograms

            plot_and_upload_echograms(
                ds,
                cruise_id=cruise_id,
                file_base_name=file_name,
                save_to_blobstorage=True,
                upload_path=f"{cruise_id}/{file_name}",
                container_name=output_container,
                create_interactive_pages=False,
                cmap=colormap,
                plot_var="Sv",
                title_template=f"{file_name}" + " | {channel_label}",
            )
            logger.info("  Per-file echograms saved for %s", file_name)
        except Exception as e:
            logger.warning("  Per-file echogram failed for %s: %s", file_name, e)

    ds.close()
    del ds
    _release_memory()

    return category, output_zarr, file_name


def process_files_parallel(
    client,
    files_list: list[tuple[str, dict]],
    cfg: PipelineConfig,
    output_container: str,
) -> list[tuple[str, str, str]]:
    """Process all files in parallel with Dask, return list of (category, zarr_path, file_name)."""
    from dask.distributed import as_completed

    chunks = cfg.chunks.as_dict()
    in_flight = []
    all_results = []

    for idx, (source_path, rec) in enumerate(files_list):
        future = client.submit(
            process_single_file,
            source_path=source_path,
            file_record=rec,
            cruise_id=cfg.cruise_id,
            source_container=cfg.source_container,
            output_container=output_container,
            chunks=chunks,
            save_netcdf=cfg.per_file_netcdf,
            save_echograms=cfg.per_file_echograms,
            colormap=cfg.colormap,
            key=f"file-{idx}-{rec['file_name']}",
        )
        in_flight.append(future)

        # Throttle when batch_size reached
        if len(in_flight) >= cfg.batch_size:
            finished = next(as_completed(in_flight))
            in_flight.remove(finished)
            all_results.append(finished.result())

    # Drain remaining
    for fut in in_flight:
        all_results.append(fut.result())

    logger.info("Processed %d files", len(all_results))
    return all_results


# ═══════════════════════════════════════════════════════════════════════════
# STAGE 3: Day-level concatenation
# ═══════════════════════════════════════════════════════════════════════════

def concatenate_day(
    zarr_paths: list[str],
    day_key: str,
    category: str,
    cruise_id: str,
    output_container: str,
    chunks: dict,
    save_netcdf: bool = False,
) -> str:
    """Concatenate multiple per-file Zarrs into a single day Zarr.

    Returns the output zarr path (relative to container).
    """
    from oceanstream.echodata.storage import open_sv_from_azure, save_dataset_to_azure
    from oceanstream.echodata.utils.encoding import fix_chunking
    import xarray as xr

    logger.info("Concatenating %d files for %s/%s", len(zarr_paths), day_key, category)

    datasets = []
    for zp in sorted(zarr_paths):
        ds = open_sv_from_azure(zarr_path=zp, container=output_container, chunks=chunks)
        # Prepare for concatenation — demote coords that vary across files
        for v in ("latitude", "longitude", "speed_knots"):
            if v in ds.coords:
                ds = ds.reset_coords(v)
        if "source_filenames" in ds:
            ds = ds.drop_vars("source_filenames")
        datasets.append(ds)

    # Sort by ping_time
    datasets.sort(key=lambda d: d["ping_time"].min().values)

    concatenated = xr.concat(
        datasets,
        dim="ping_time",
        data_vars="all",
        coords="minimal",
        compat="override",
        join="outer",
    )

    # Collapse frequency_nominal over ping_time
    if "frequency_nominal" in concatenated and "ping_time" in concatenated["frequency_nominal"].dims:
        freq_1d = concatenated["frequency_nominal"].mean("ping_time")
        concatenated = concatenated.drop_vars("frequency_nominal")
        concatenated["frequency_nominal"] = freq_1d
        concatenated = concatenated.assign_coords(
            frequency=("channel", freq_1d.values)
        )

    # Filter chunks to only include dimensions present in the dataset
    # (e.g. chunks may have 'depth' but data still has 'range_sample' pre-denoising)
    valid_chunks = {k: v for k, v in chunks.items() if k in concatenated.dims}
    concatenated = concatenated.chunk(valid_chunks)
    concatenated = fix_chunking(concatenated)

    output_zarr = f"{day_key}/{day_key}--{category}.zarr"
    save_dataset_to_azure(concatenated, zarr_path=output_zarr, container=output_container)
    logger.info("  Saved concatenated day Zarr: %s", output_zarr)

    if save_netcdf:
        _save_netcdf_to_blob(concatenated, f"{day_key}/{day_key}--{category}.nc", output_container)

    # Cleanup — aggressively free memory so the worker doesn't get killed
    for ds in datasets:
        ds.close()
    concatenated.close()
    del datasets, concatenated
    _release_memory()

    return output_zarr


def run_day_concatenation(
    client,
    file_results: list[tuple[str, str, str]],
    files_list: list[tuple[str, dict]],
    cfg: PipelineConfig,
    output_container: str,
) -> dict[str, dict[str, str]]:
    """Group file results by day+category and concatenate.

    Returns: {day_key: {category: day_zarr_path}}
    """
    # Group files by day
    day_groups = group_files_by_day(files_list, cfg.days_to_combine)

    # Map file_name -> (category, zarr_path) from results
    file_info = {}
    for category, zarr_path, file_name in file_results:
        file_info[file_name] = (category, zarr_path)

    day_zarrs: dict[str, dict[str, str]] = {}
    chunks = cfg.chunks.as_dict()

    for day_key, day_files in day_groups.items():
        # Group by pulse category within the day
        by_category: dict[str, list[str]] = defaultdict(list)
        for _, rec in day_files:
            fn = rec["file_name"]
            if fn in file_info:
                cat, zp = file_info[fn]
                by_category[cat].append(zp)

        day_zarrs[day_key] = {}
        for category, zarr_paths in by_category.items():
            if len(zarr_paths) == 1:
                # Single file — no concatenation needed, just reference it
                day_zarrs[day_key][category] = zarr_paths[0]
                logger.info("Day %s/%s: single file, skipping concat", day_key, category)
            else:
                # Run concat on the main thread — not on Dask workers.
                # Short-pulse files (2 channels) can exceed 30 GB worker
                # memory when concatenating 23+ files. The main process
                # has access to the full 125 GB of system RAM.
                day_zarr = concatenate_day(
                    zarr_paths=zarr_paths,
                    day_key=day_key,
                    category=category,
                    cruise_id=cfg.cruise_id,
                    output_container=output_container,
                    chunks=chunks,
                    save_netcdf=cfg.save_to_netcdf,
                )
                day_zarrs[day_key][category] = day_zarr

    logger.info("Concatenation complete: %d days", len(day_zarrs))
    return day_zarrs


# ═══════════════════════════════════════════════════════════════════════════
# STAGE 4: Denoise
# ═══════════════════════════════════════════════════════════════════════════

def denoise_day(
    zarr_path: str,
    output_container: str,
    denoise_config,
    chunks: dict,
    day_key: str,
    category: str,
    cruise_id: str,
    save_netcdf: bool = False,
    sv_clip_max_db: float | None = None,
    source_container: str | None = None,
    emit_diagnostics: bool = False,
    strict: bool = False,
    preset_key: str | None = None,
    preset_toml: str | None = None,
    background_estimator: str = "echopype",
) -> str:
    """Apply denoising to a day Zarr and save the result.

    Matches the Prefect flow denoise pattern:
    1. Apply mask-based denoising (impulse, transient, attenuation)
    2. Apply echopype background noise removal per channel
    3. Optional sanity clip: mask Sv > sv_clip_max_db as NaN

    Reads from *source_container* (defaults to *output_container*) so several
    presets can share one immutable stage-4 Sv source while writing their own
    products. Nothing is ever written to the source container.

    The result is stored as a masked-Sv store (see ``oceanstream.echodata.
    products``): one flag bit per step and the per-ping background level, over
    the source Sv. Readers get the denoised Sv back from ``open_sv_from_azure``.

    With *emit_diagnostics* a ``{day}--{category}--denoise_stats.json`` is
    emitted; the per-stage masks are the store's flag bits. In *strict* mode a
    filter that could not run on a configured channel aborts the day.

    Returns the denoised zarr path.
    """
    import json

    import dask
    import numpy as np
    import xarray as xr
    from oceanstream.echodata.storage import open_sv_from_azure, save_dataset_to_azure
    from oceanstream.echodata.denoise import apply_denoising

    read_container = source_container or output_container
    logger.info("Denoising %s/%s (source=%s → output=%s)",
                day_key, category, read_container, output_container)

    ds = open_sv_from_azure(zarr_path=zarr_path, container=read_container, chunks=chunks)

    # Run everything with the synchronous scheduler.  The data is loaded
    # into memory so there is nothing to parallelise, and the distributed
    # scheduler would serialise the full ~9 GiB numpy arrays into a task
    # graph, overwhelming the scheduler and producing huge log output.
    with dask.config.set(scheduler="synchronous"):

        if denoise_config.use_frequency_specific and denoise_config.frequency_params:
            from oceanstream.echodata.presets import uncovered_frequencies

            # A channel without parameters would be left out of every mask filter with
            # only a warning, so stop before loading the day rather than publish it.
            missing = uncovered_frequencies(
                denoise_config.frequency_params, ds["frequency_nominal"].values.ravel()
            )
            if missing:
                raise ValueError(
                    f"{day_key}/{category}: the denoise preset has no parameters for "
                    f"{', '.join(f'{f / 1000:g}' for f in missing)} kHz. Add a section per "
                    "channel frequency, or pick a preset that covers them "
                    "(`oceanstream process echodata presets match`)."
                )

        logger.info("  Loading dataset into memory (%s/%s)", day_key, category)
        # The read and decompression do parallelise: threads, still in this process.
        ds = ds.load(scheduler="threads")

        # Filter chunks to only include dimensions present in the dataset
        valid_chunks = {k: v for k, v in chunks.items() if k in ds.dims}

        diag_channels: list[dict] = []
        stage_cubes: dict = {}
        stage_status: dict = {}

        # Step 1: Mask-based denoising (impulse, transient, attenuation — no background).
        mask_methods = [m for m in denoise_config.methods if m != "background"]
        if mask_methods:
            ds_denoised, stage_cubes, stage_status = apply_denoising(
                ds, methods=mask_methods, config=denoise_config,
                return_stage_masks=True, return_status=True,
            )
        else:
            ds_denoised = ds

        _check_filter_status(stage_status, day_key, category, strict)

        if emit_diagnostics:
            diag_channels = _build_denoise_diagnostics(
                ds, ds_denoised, stage_cubes, stage_status
            )

        # Step 2: background noise removal per channel (De Robertis &
        # Higginbottom). The only step that changes Sv values rather than
        # removing cells, and it is fully described by one noise level per
        # channel per ping — so that level is kept, not a new copy of Sv.
        # products.background_corrected is the same arithmetic as echopype's
        # remove_background_noise, and the reader uses it too.
        from oceanstream.echodata import products

        background_level = None
        background_snr: dict[str, float | None] = {}
        # Each step's bit is taken as soon as its inputs exist, so no extra
        # full-resolution float copy of Sv outlives the step that made it.
        background_bit = None
        if "background" in denoise_config.methods:
            # Build per-frequency params when frequency-specific mode is on,
            # mirroring the Prefect flow's per-channel dispatch.
            if denoise_config.use_frequency_specific:
                bgn_freq_params = denoise_config.to_frequency_keyed_params("background")
            else:
                bgn_freq_params = None
            bgn_global = denoise_config.to_background_params()

            from oceanstream.echodata.denoise.denoise import (
                channels_ping_in_turn,
                compact_channel,
                expand_channel,
                ping_interval_s,
                scale_ping_windows,
                split_sessions,
            )

            from oceanstream.echodata.denoise.background_estimators import (
                estimate_background_level,
            )
            from oceanstream.echodata.waveform import is_fm_channel, keyed_params_for

            session_gap = getattr(denoise_config, "session_gap_minutes", None)
            reference_interval = getattr(denoise_config, "reference_ping_interval_s", None)
            if background_estimator != "echopype":
                logger.info("  Background estimator: %s (experimental)", background_estimator)

            diag_by_channel = {e["channel"]: e for e in diag_channels}
            before = ds_denoised["Sv"]
            corrected = np.empty(before.shape, dtype=before.dtype)
            channel_axis = before.dims.index("channel")
            # Channels that ping in turn: ping_window must count the channel's own pings.
            compact = channels_ping_in_turn(before)
            levels = []
            for index, label in enumerate(ds_denoised["channel"].values):
                # A slice, not a label list: views, not per-channel copies.
                ch_ds = ds_denoised.isel(channel=slice(index, index + 1))

                # Resolve params: per-frequency if available (an FM channel's own
                # table first), else global
                if bgn_freq_params is not None:
                    opts = keyed_params_for(
                        bgn_freq_params, ch_ds["frequency_nominal"].values.ravel()[0],
                        is_fm_channel(ch_ds), bgn_global,
                    )
                else:
                    opts = bgn_global
                snr = products.parse_db(opts.get("SNR_threshold", "3.0dB"))

                work = ch_ds
                if compact:
                    work, ping_idx, n_range = compact_channel(ch_ds)
                if work.sizes["ping_time"] == 0:
                    level = xr.full_like(ch_ds["Sv"].isel(range_sample=0, drop=True), np.nan)
                    out = xr.full_like(ch_ds["Sv"], np.nan)
                else:
                    times = work["ping_time"].values
                    sessions = split_sessions(times, session_gap) if session_gap else None
                    if reference_interval:
                        interval = ping_interval_s(times, sessions)
                        if interval:
                            opts = scale_ping_windows(
                                "background", opts, float(reference_interval) / interval
                            )
                    levels_by_session, outs_by_session = [], []
                    # One session uses the data as is: isel with an index array would copy it.
                    for idx in sessions if sessions and len(sessions) > 1 else [None]:
                        part = work if idx is None else work.isel(ping_time=idx)
                        part_level = estimate_background_level(
                            part,
                            background_estimator,
                            ping_num=opts.get("ping_window", 50),
                            range_sample_num=opts.get("range_window", 20),
                            background_noise_max=products.parse_db(opts.get("background_noise_max")),
                            quantile=opts.get("depth_quantile"),
                        )
                        levels_by_session.append(part_level)
                        outs_by_session.append(
                            products.background_corrected(part["Sv"], part_level, part, snr)
                        )
                    if len(levels_by_session) == 1:
                        level, out = levels_by_session[0], outs_by_session[0]
                    else:
                        level = xr.concat(levels_by_session, dim="ping_time")
                        out = xr.concat(outs_by_session, dim="ping_time")
                    if compact:
                        out = expand_channel(out, ch_ds["Sv"], ping_idx, n_range, np.nan)
                        level = level.reindex(ping_time=ch_ds["ping_time"])
                out = out.transpose(*before.dims).values
                if emit_diagnostics:
                    import denoise_diagnostics as _diag

                    entry = diag_by_channel.get(str(label))
                    if entry is not None:
                        _diag.add_background_stats(entry, np.asarray(ch_ds["Sv"].values), out)
                np.moveaxis(corrected, channel_axis, 0)[index] = np.moveaxis(
                    out, channel_axis, 0
                )[0]
                background_snr[str(label)] = snr
                levels.append(level)
                del out, ch_ds

            background_level = xr.concat(levels, dim="channel")
            sv_clean = before.copy(data=corrected)
            background_bit = before.notnull() & sv_clean.isnull()
            del before, corrected
            ds_denoised["Sv"] = sv_clean
            del sv_clean
            ds_denoised.attrs.setdefault("processing_level", "Level 2A")
            ds_denoised.attrs["background_estimator"] = background_estimator
            logger.info("  Background noise removal applied per channel")

        # Sanity clip — mask Sv samples louder than sv_clip_max_db as NaN.
        # Catches residual electrical noise / cross-talk / ring-down that the
        # mask-based denoisers miss (they threshold on gradients, not absolute
        # values). Legitimate biology sits well below the default -10 dB clip.
        clip_bit = None
        if sv_clip_max_db is not None and "Sv" in ds_denoised:
            if emit_diagnostics:
                _apply_clip_diagnostics(diag_channels, ds_denoised, sv_clip_max_db)
            # Finite and above the threshold: exactly what .where(<=) turns NaN.
            clip_bit = ds_denoised["Sv"] > sv_clip_max_db
            n_before = int(np.isfinite(ds_denoised["Sv"].values).sum())
            ds_denoised["Sv"] = ds_denoised["Sv"].where(~clip_bit)
            n_clipped = int(clip_bit.sum())
            pct = (n_clipped / n_before * 100) if n_before > 0 else 0.0
            logger.info(
                "  Sv clip @ %.1f dB: masked %d samples (%.4f%% of finite)",
                sv_clip_max_db, n_clipped, pct,
            )

        if emit_diagnostics:
            _write_denoise_stats(
                ds=ds,
                ds_denoised=ds_denoised,
                diag_channels=diag_channels,
                denoise_config=denoise_config,
                output_container=output_container,
                day_key=day_key,
                category=category,
                preset_key=preset_key,
                preset_toml=preset_toml,
                source_container=read_container,
                source_zarr=zarr_path,
                sv_clip_max_db=sv_clip_max_db,
            )

        # One bit per step, each only on the cells that step removed. "other"
        # holds anything the combined mask removed that no stage cube explains,
        # so the rebuild is exact even if the two ever disagree.
        source_finite = ds["Sv"].notnull()
        steps = {name: cube for name, cube in stage_cubes.items() if name in products.FLAG_BITS}
        if "noise_mask" in ds_denoised:
            explained = None
            for cube in steps.values():
                explained = cube if explained is None else (explained | cube)
            combined = ds_denoised["noise_mask"].astype(bool) & source_finite
            steps["other"] = combined if explained is None else (combined & ~explained)
        steps["background"] = background_bit
        steps["clip"] = clip_bit
        flags = products.build_flags(ds["Sv"], steps)
        del steps

        store = products.masked_sv_dataset(
            source=ds,
            flags=flags,
            background_level=background_level,
            background_snr=background_snr,
            source_container=read_container,
            source_path=zarr_path,
            store_container=output_container,
            sv_attrs=ds_denoised["Sv"].attrs,
            dataset_attrs=ds_denoised.attrs,
            chunks=chunks,
        )
        store.attrs["stage_status"] = json.dumps(stage_status)
        stage_cubes.clear()
        diag_channels.clear()

        output_zarr = f"{day_key}/{day_key}--{category}--denoised.zarr"
        save_dataset_to_azure(store, zarr_path=output_zarr, container=output_container)

        if save_netcdf:
            _save_netcdf_to_blob(ds_denoised, f"{day_key}/{day_key}--{category}--denoised.nc", output_container)

    logger.info("  Saved denoised: %s", output_zarr)

    ds.close()
    if hasattr(ds_denoised, "close"):
        ds_denoised.close()
    del ds, ds_denoised
    _release_memory()

    return output_zarr


# ── Denoise diagnostics helpers (Phase 3) ──────────────────────────────────


class StrictModeError(RuntimeError):
    """A configured filter/channel/product failed while ``--strict`` was on."""


def _check_filter_status(stage_status: dict, day_key: str, category: str, strict: bool) -> None:
    """Abort (strict) or warn when a configured filter could not run.

    ``"ran"`` means the filter executed — possibly finding nothing. Anything
    else means the filter contributed no information, which silently changes
    what a preset comparison is measuring.
    """
    failures = [
        (stage, channel, status)
        for stage, per_channel in stage_status.items()
        for channel, status in per_channel.items()
        if status != "ran"
    ]
    if not failures:
        return
    detail = "; ".join(f"{s}/{c}: {st}" for s, c, st in failures)
    message = f"Denoise filter did not run for {day_key}/{category}: {detail}"
    if strict:
        raise StrictModeError(message)
    logger.warning(message)


def _build_denoise_diagnostics(ds, ds_denoised, stage_cubes, stage_status) -> list[dict]:
    """Per-channel mask statistics computed right after mask application."""
    import numpy as np
    import denoise_diagnostics as diag

    channels = []
    n_ch = ds.sizes.get("channel", 1)
    has_combined = "noise_mask" in ds_denoised
    for ch in range(n_ch):
        label = str(ds["channel"].values[ch])
        masks = {
            name: np.asarray(cube.isel(channel=ch).values, dtype=bool)
            for name, cube in stage_cubes.items()
        }
        combined = (
            np.asarray(ds_denoised["noise_mask"].isel(channel=ch).values, dtype=bool)
            if has_combined else None
        )
        channels.append(
            diag.channel_diagnostics(
                ds_source=ds,
                ch=ch,
                channel_label=label,
                stage_masks=masks,
                stage_status=stage_status,
                combined_mask=combined,
                # Native dtype: an explicit float64 cast would double a
                # ~200M-cell array for statistics that do not need it.
                sv_after_masks=np.asarray(ds_denoised["Sv"].isel(channel=ch).values),
            )
        )
        masks.clear()
        del combined
        _release_memory()
    return channels


def _apply_clip_diagnostics(diag_channels, ds_denoised, threshold) -> None:
    """Clip statistics read one channel at a time from the pre-clip dataset."""
    import numpy as np

    import denoise_diagnostics as diag

    for ch, entry in enumerate(diag_channels):
        sv = np.asarray(ds_denoised["Sv"].isel(channel=ch).values)
        diag.add_clip_stats(entry, sv, threshold)
        del sv


def _write_denoise_stats(
    *, ds, ds_denoised, diag_channels, denoise_config, output_container,
    day_key, category, preset_key, preset_toml, source_container, source_zarr,
    sv_clip_max_db,
) -> str:
    """Emit ``{day}--{category}--denoise_stats.json`` (schema v1)."""
    import tempfile
    from pathlib import Path

    import denoise_diagnostics as diag
    from experiment_contract import write_json_atomic
    from oceanstream.echodata.storage import upload_file_to_blob

    payload = diag.finalise(
        day_key=day_key,
        category=category,
        preset_key=preset_key,
        channels=diag_channels,
        ping_counts={
            "source": int(ds.sizes.get("ping_time", 0)),
            "after_denoise": int(ds_denoised.sizes.get("ping_time", 0)),
            "after_nan_prune": None,
            "after_crosstalk_prune": None,
            "note": "prune counts are filled in by prune_day",
        },
        resolved_params=diag.resolve_consumed_params(denoise_config, ds),
        unused_toml_fields=diag.find_unused_toml_fields(preset_toml) if preset_toml else [],
        source_reference={
            "container": source_container,
            "relpath": source_zarr,
            "preset_toml": preset_toml,
            "sv_clip_max_db": sv_clip_max_db,
        },
    )

    name = f"{day_key}--{category}--denoise_stats.json"
    with tempfile.TemporaryDirectory() as tmp:
        local = write_json_atomic(Path(tmp) / name, payload)
        upload_file_to_blob(str(local), f"{day_key}/{name}", container=output_container)
    logger.info("  Saved denoise stats: %s/%s", day_key, name)
    return f"{day_key}/{name}"


def run_denoising(
    client,
    day_zarrs: dict[str, dict[str, str]],
    cfg: PipelineConfig,
    output_container: str,
    source_container: str | None = None,
) -> dict[str, dict[str, str]]:
    """Denoise all day Zarrs. Returns updated day_zarrs with denoised paths."""
    if cfg.skip_denoising:
        logger.info("Skipping denoising (--skip-denoising)")
        return day_zarrs

    from concurrent.futures import ThreadPoolExecutor, as_completed

    denoise_config = cfg.denoise.to_denoise_config()
    chunks = cfg.chunks.as_dict()
    denoised_zarrs: dict[str, dict[str, str]] = {}

    # Each denoise task loads ~1–2 GB into memory.  Scale concurrency
    # based on available RAM (auto-detected when parallel_workers=0).
    max_workers = cfg.effective_parallel_workers(mem_per_worker_gb=2.0)
    logger.info("Denoising with %d parallel workers", max_workers)

    # Collect all (day_key, category) jobs
    futures: dict = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for day_key, categories in day_zarrs.items():
            denoised_zarrs[day_key] = {}
            for category, zarr_path in categories.items():
                fut = pool.submit(
                    denoise_day,
                    zarr_path=zarr_path,
                    output_container=output_container,
                    denoise_config=denoise_config,
                    chunks=chunks,
                    day_key=day_key,
                    category=category,
                    cruise_id=cfg.cruise_id,
                    save_netcdf=cfg.save_to_netcdf,
                    sv_clip_max_db=cfg.denoise.sv_clip_max_db,
                    source_container=source_container,
                    emit_diagnostics=cfg.emit_denoise_diagnostics,
                    strict=cfg.strict,
                    preset_key=getattr(cfg, "preset_key", None),
                    preset_toml=getattr(cfg, "preset_toml", None),
                    background_estimator=getattr(cfg.denoise, "background_estimator", "echopype"),
                )
                futures[fut] = (day_key, category)

        failures: list[str] = []
        for fut in as_completed(futures):
            day_key, category = futures[fut]
            try:
                denoised_path = fut.result()
                denoised_zarrs[day_key][category] = denoised_path
            except Exception as e:
                failures.append(f"{day_key}/{category}: {e}")
                logger.warning("Denoise failed for %s/%s: %s", day_key, category, e)

    if failures and cfg.strict:
        raise StrictModeError("Denoising failed: " + "; ".join(failures))

    logger.info("Denoising complete")
    return denoised_zarrs


# ═══════════════════════════════════════════════════════════════════════════
# STAGE 5: Seabed masking
# ═══════════════════════════════════════════════════════════════════════════

def mask_seabed_day(
    zarr_path: str,
    output_container: str,
    chunks: dict,
    day_key: str,
    category: str,
    cruise_id: str,
    mask_offset: float = 0.0,
    line: str = "deepest",
    min_range: float = 10.0,
) -> str:
    """Detect and mask seabed for a day Zarr. Returns masked zarr path.

    *line* is the composite detector's ``pick``: ``deepest`` or ``edge``.
    """
    import dask
    from oceanstream.echodata.storage import open_sv_from_azure, save_dataset_to_azure
    from oceanstream.echodata.seabed import detect_seabed_interleaved, mask_seabed, seabed_region

    logger.info("Seabed masking %s/%s", day_key, category)

    ds = open_sv_from_azure(zarr_path=zarr_path, container=output_container)

    with dask.config.set(scheduler="synchronous"):
        try:
            # The guarded detector (echo behind the line, short bridges, nothing far from
            # a detection) whether or not the channels ping in turn: on its own, the
            # composite detector draws a line through the water column when the seabed
            # is out of range, and the mask then removes hours of water (IESSNS 2021).
            seabed_result = detect_seabed_interleaved(ds, pick=line, r0=min_range)
            logger.info(
                "  Seabed on %.1f%% of pings (channel %s)",
                100 * seabed_result.detection_rate, seabed_result.channel,
            )
            ds_masked = mask_seabed(ds, seabed_result, offset=mask_offset)
            region = seabed_region(ds, seabed_result, offset=mask_offset)
        except Exception as e:
            logger.warning("Seabed detection failed for %s/%s: %s — skipping", day_key, category, e)
            ds_masked = ds
            region = None

    # Seabed masking only removes cells, so on top of a masked store it is
    # one more flag bit; an old full store is still written out in full.
    from oceanstream.echodata import products

    # The flag marks every cell at or below the line, also those an earlier step had
    # removed: integration leaves seabed out but counts cells below the noise as zero.
    seabed = region if region is not None else ds["Sv"].notnull() & ds_masked["Sv"].isnull()
    extra = {}
    if "seabed_depth" in ds_masked.coords:
        extra["seabed_depth"] = ds_masked["seabed_depth"]
    store = products.extend_masked(
        ds, {"seabed": seabed},
        store_container=output_container,
        dataset_attrs=ds_masked.attrs,
        extra_coords=extra,
        chunks=chunks,
    )

    output_zarr = f"{day_key}/{day_key}--{category}--masked.zarr"
    save_dataset_to_azure(
        ds_masked if store is None else store, zarr_path=output_zarr, container=output_container
    )
    logger.info("  Saved masked: %s", output_zarr)

    ds.close()
    del ds, ds_masked
    _release_memory()

    return output_zarr


def run_seabed_masking(
    client,
    day_zarrs: dict[str, dict[str, str]],
    cfg: PipelineConfig,
    output_container: str,
) -> dict[str, dict[str, str]]:
    """Apply seabed masking to all denoised day Zarrs."""
    if not cfg.apply_seabed_mask:
        logger.info("Skipping seabed masking")
        return day_zarrs

    chunks = cfg.chunks.as_dict()
    masked_zarrs: dict[str, dict[str, str]] = {}

    for day_key, categories in day_zarrs.items():
        masked_zarrs[day_key] = {}
        for category, zarr_path in categories.items():
            # Run in main process to avoid nested-task deadlock.
            masked_path = mask_seabed_day(
                zarr_path=zarr_path,
                output_container=output_container,
                chunks=chunks,
                day_key=day_key,
                category=category,
                cruise_id=cfg.cruise_id,
                mask_offset=cfg.seabed_mask_offset,
                line=cfg.seabed_line,
                min_range=cfg.seabed_min_range,
            )
            masked_zarrs[day_key][category] = masked_path

    logger.info("Seabed masking complete")
    return masked_zarrs


# ═══════════════════════════════════════════════════════════════════════════
# STAGE 6b: Prune noisy pings (drop pings that are mostly NaN)
# ═══════════════════════════════════════════════════════════════════════════

def prune_day(
    zarr_path: str,
    output_container: str,
    chunks: dict,
    day_key: str,
    category: str,
    drop_threshold: float,
    crosstalk_enabled: bool = True,
    crosstalk_ref_depth_min: float = 800.0,
    crosstalk_ref_depth_max: float = 1200.0,
    crosstalk_threshold_db: float = 6.0,
    artefact_threshold: float | None = 0.5,
    ping_drops: Sequence[Sequence[str]] = (),
    by_hand_only: bool = False,
) -> str:
    """Drop pings whose water column is mostly artefacts (or whose NaN fraction exceeds
    ``drop_threshold``, for stores without per-cell flags) and (optionally) pings
    whose deep reference band shows cross-talk.

    Pings in *ping_drops*, ``(start, end)`` ISO-8601 stretches marked as bad data by
    hand, go first, so they weigh in neither test; with *by_hand_only*, pruning is
    off and only they go.

    Runs after denoising/seabed-masking so that MVBS/NASC are computed on
    an "analysis-ready" Sv dataset with junk pings excluded. Saves output
    to ``{day}--{category}--pruned.zarr``.
    """
    import dask
    import numpy as np
    from oceanstream.echodata import products
    from oceanstream.echodata.denoise import drop_noisy_pings
    from oceanstream.echodata.storage import open_sv_from_azure, save_dataset_to_azure

    logger.info("Pruning %s/%s (threshold=%.0f%% NaN)", day_key, category, drop_threshold * 100)

    ds = open_sv_from_azure(zarr_path=zarr_path, container=output_container)

    n_before = ds.sizes.get("ping_time", 0)

    # ── Step 0: pings dropped as bad data by hand ─────────────────
    ds_pruned, hand = ds, None
    if ping_drops:
        hand = products.dropped_by_hand(ds["ping_time"].values, ping_drops)
        logger.info("  Dropped %d/%d pings by hand (%d stretches)",
                    int(hand.sum()), n_before, len(ping_drops))
        if hand.any():
            ds_pruned = ds.isel(ping_time=~hand)
    n_after_hand = ds_pruned.sizes.get("ping_time", 0)

    # ── Step 1: NaN-fraction drop (existing behaviour) ────────────
    if not by_hand_only:
        with dask.config.set(scheduler="synchronous"):
            ds_pruned = drop_noisy_pings(ds_pruned, drop_threshold=drop_threshold,
                                         artefact_threshold=artefact_threshold)
    n_after_nan = ds_pruned.sizes.get("ping_time", 0)
    n_dropped_nan = n_after_hand - n_after_nan
    pct = (n_dropped_nan / n_before * 100) if n_before > 0 else 0.0
    logger.info("  Dropped %d/%d pings via NaN fraction (%.1f%%)", n_dropped_nan, n_before, pct)

    # ── Step 2: Cross-talk detection ──────────────────────────────
    # Flag pings whose mean Sv in a deep reference band (typically empty at
    # 38 kHz in tropical open ocean) is elevated above the campaign median.
    # This catches cross-instrument interference — full-column echoes from
    # other Saildrones, ADCPs, or electrical sources that the mask denoisers
    # (impulse/transient/attenuation) miss because they look for local
    # discontinuities, not systemic per-ping elevation.
    if crosstalk_enabled and not by_hand_only and "Sv" in ds_pruned and "depth" in ds_pruned:
        try:
            depth = ds_pruned["depth"]
            # Build reference-band mask; depth may be (channel, ping_time, range_sample)
            # or a broadcast of the 3D coord.
            ref_mask = (depth >= crosstalk_ref_depth_min) & (depth < crosstalk_ref_depth_max)
            # Measured on the Sv before background removal: after it the band keeps
            # only the few cells above the noise, and their mean swings past the
            # threshold from ping to ping.
            sv_floor = products.noise_floor_sv(
                ds_pruned,
                lambda path, container: open_sv_from_azure(
                    zarr_path=path, container=container or output_container
                ),
            )
            sv_ref = sv_floor.where(ref_mask)
            # Reduce over range_sample: mean in LINEAR space (energy)
            linear = 10 ** (sv_ref / 10.0)
            reduce_dims = [d for d in linear.dims if d not in ("channel", "ping_time")]
            if reduce_dims:
                mean_linear = linear.mean(dim=reduce_dims, skipna=True)
            else:
                mean_linear = linear
            from oceanstream.echodata.denoise.denoise import channels_ping_in_turn

            if "channel" in mean_linear.dims and channels_ping_in_turn(ds_pruned["Sv"]):
                # Channels that ping in turn: each ping holds one channel, and deep-band
                # levels differ by frequency, so each channel is compared with its own median.
                per_channel = 10 * np.log10(
                    mean_linear.transpose("channel", "ping_time").compute().values
                )
                elevated = np.zeros(per_channel.shape[1], dtype=bool)
                for row in per_channel:
                    finite = np.isfinite(row)
                    if finite.sum() > 100:
                        elevated |= finite & (row > np.median(row[finite]) + crosstalk_threshold_db)
                n_flagged = int(elevated.sum())
                logger.info(
                    "  Cross-talk detection [%d-%dm ref band, per channel]: flagging %d pings",
                    int(crosstalk_ref_depth_min), int(crosstalk_ref_depth_max), n_flagged,
                )
                if n_flagged > 0:
                    ds_pruned = ds_pruned.isel(ping_time=~elevated)
            else:
                # Reduce channels: min across channels (least permissive — only flag
                # pings that are elevated in ALL channels; single-freq interference
                # is legit for a specific transducer).
                if "channel" in mean_linear.dims:
                    mean_linear = mean_linear.min(dim="channel", skipna=True)
                # Back to dB
                mean_db = 10 * np.log10(mean_linear.compute().values)

                finite = np.isfinite(mean_db)
                if finite.sum() > 100:  # need enough pings for a stable median
                    median_db = float(np.median(mean_db[finite]))
                    elevated = np.zeros_like(mean_db, dtype=bool)
                    elevated[finite] = mean_db[finite] > (median_db + crosstalk_threshold_db)
                    n_flagged = int(elevated.sum())
                    if n_flagged > 0:
                        logger.info(
                            "  Cross-talk detection [%d-%dm ref band]: median=%.1f dB, "
                            "flagging %d pings > %.1f dB elevated",
                            int(crosstalk_ref_depth_min), int(crosstalk_ref_depth_max),
                            median_db, n_flagged, crosstalk_threshold_db,
                        )
                        ds_pruned = ds_pruned.isel(ping_time=~elevated)
                    else:
                        logger.info(
                            "  Cross-talk detection: no pings flagged "
                            "(all within %.1f dB of median=%.1f dB)",
                            crosstalk_threshold_db, median_db,
                        )
                else:
                    logger.info(
                        "  Cross-talk detection skipped: too few finite reference-band pings"
                    )
        except Exception as e:
            logger.warning("  Cross-talk detection failed for %s/%s: %s — skipping", day_key, category, e)

    n_after = ds_pruned.sizes.get("ping_time", 0)
    total_dropped = n_before - n_after
    pct_total = (total_dropped / n_before * 100) if n_before > 0 else 0.0
    logger.info("  Total dropped: %d/%d pings (%.1f%%)", total_dropped, n_before, pct_total)

    _record_prune_counts(
        output_container, day_key, category,
        {
            "before_prune": int(n_before),
            "after_hand_drops": int(n_after_hand),
            "after_nan_prune": int(n_after_nan),
            "after_crosstalk_prune": int(n_after),
        },
    )

    if n_after == 0:
        logger.warning("  All pings dropped for %s/%s — keeping unpruned zarr", day_key, category)
        ds.close()
        del ds, ds_pruned
        _release_memory()
        return zarr_path  # fall back to input path

    # Pruning only selects pings, so the store records which ones survived
    # over its parent; readers rebuild the pruned Sv from that.
    view = products.pruned_view_dataset(
        parent=ds,
        kept_ping_times=ds_pruned["ping_time"].values,
        parent_container=output_container,
        parent_path=zarr_path,
        store_container=output_container,
        hand_dropped=hand,
        ping_drops=ping_drops,
    )
    output_zarr = f"{day_key}/{day_key}--{category}--pruned.zarr"
    save_dataset_to_azure(view, zarr_path=output_zarr, container=output_container)
    logger.info("  Saved pruned: %s", output_zarr)

    ds.close()
    del ds, ds_pruned
    _release_memory()

    return output_zarr


def _record_prune_counts(
    output_container: str, day_key: str, category: str, counts: dict
) -> None:
    """Merge stage-6b ping counts into the day's denoise stats JSON, if present.

    Best-effort: the stats file only exists when diagnostics were enabled, and a
    failure to annotate it must never fail the pipeline.
    """
    import json
    import tempfile
    from pathlib import Path

    from oceanstream.echodata.storage import get_zarr_store_uri, upload_file_to_blob

    name = f"{day_key}--{category}--denoise_stats.json"
    rel = f"{day_key}/{name}"
    try:
        local_path = Path(get_zarr_store_uri(rel, container=output_container))
        if not local_path.is_file():
            return
        from experiment_contract import write_json_atomic

        with open(local_path, encoding="utf-8") as fh:
            payload = json.load(fh)
        payload.setdefault("ping_counts", {}).update(counts)
        payload["ping_counts"].pop("note", None)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_file = write_json_atomic(Path(tmp) / name, payload)
            upload_file_to_blob(str(tmp_file), rel, container=output_container)
    except Exception as exc:  # diagnostics annotation is never fatal
        logger.debug("Could not record prune counts in %s: %s", rel, exc)


def run_pruning(
    client,
    day_zarrs: dict[str, dict[str, str]],
    cfg: PipelineConfig,
    output_container: str,
) -> dict[str, dict[str, str]]:
    """Prune noisy pings from all day Zarrs, and drop the pings dropped by hand.

    With pruning off but pings dropped by hand, every day and category still gets a
    pruned view, holding only those drops, so that the pruned panels, the combined
    panel and MVBS/NASC all read the same stage.
    """
    drops = cfg.prune.ping_drops
    if not cfg.prune.enabled and not drops:
        logger.info("Skipping pruning")
        return day_zarrs

    chunks = cfg.chunks.as_dict()
    pruned_zarrs: dict[str, dict[str, str]] = {}

    for day_key, categories in day_zarrs.items():
        pruned_zarrs[day_key] = {}
        for category, zarr_path in categories.items():
            by_hand = drops.get(day_key, {}).get(category, [])
            pruned_path = prune_day(
                zarr_path=zarr_path,
                output_container=output_container,
                chunks=chunks,
                day_key=day_key,
                category=category,
                drop_threshold=cfg.prune.drop_threshold,
                crosstalk_enabled=cfg.prune.crosstalk_enabled,
                crosstalk_ref_depth_min=cfg.prune.crosstalk_ref_depth_min,
                crosstalk_ref_depth_max=cfg.prune.crosstalk_ref_depth_max,
                crosstalk_threshold_db=cfg.prune.crosstalk_threshold_db,
                artefact_threshold=cfg.prune.artefact_threshold,
                ping_drops=by_hand,
                by_hand_only=not cfg.prune.enabled,
            )
            pruned_zarrs[day_key][category] = pruned_path

    logger.info("Pruning complete")
    return pruned_zarrs


# ═══════════════════════════════════════════════════════════════════════════
# STAGE 7: Compute MVBS
# ═══════════════════════════════════════════════════════════════════════════

def compute_mvbs_day(
    zarr_path: str,
    output_container: str,
    chunks: dict,
    range_bin: str,
    ping_time_bin: str,
    day_key: str,
    category: str,
    cruise_id: str,
    save_netcdf: bool = False,
    surface_exclusion_depth: float = 0.0,
    integration_layers: dict | None = None,
    fill_window: tuple[int, int] | None = None,
) -> str:
    """Compute MVBS for a day Zarr.

    Delegates to oceanstream.echodata.compute.compute_mvbs which uses
    echopype's flox reduction (xarray-2026 compatible).

    With *fill_window* (ping-time bins, range bins), bins emptied only by artefact
    removal get the mean of the bins around them (``compute.mvbs.fill_gaps``).

    Returns MVBS zarr path.
    """
    import dask
    import numpy as np
    import xarray as xr
    from oceanstream.echodata.compute import compute_mvbs
    from oceanstream.echodata.compute.mvbs import artefact_marker, fill_gaps
    from oceanstream.echodata.storage import open_sv_from_azure, save_dataset_to_azure

    logger.info("Computing MVBS %s/%s", day_key, category)

    from oceanstream.echodata.products import INTEGRATION_NOTE, NO_BACKSCATTER_DB, integration_view

    ds = open_sv_from_azure(zarr_path=zarr_path, container=output_container)
    ds = _ensure_position_coords(ds)
    # Cells below the noise count as zero, artefacts and the seabed are left out.
    ds = integration_view(ds, integration_layers)
    # Taken before the surface exclusion, whose .where() turns the flags into floats.
    marker = None
    if fill_window is not None:
        if "denoise_flags" in ds:
            marker = artefact_marker(ds)
        else:
            logger.info("  No denoise flags: no MVBS gaps to fill")

    # Snapshot frequency_nominal BEFORE .where() — otherwise it gets broadcast
    # to all masked dims and turns into a NaN-filled 3D array.
    freq_nominal = None
    if "frequency_nominal" in ds:
        fn = ds["frequency_nominal"]
        non_ch_dims = [d for d in fn.dims if d != "channel"]
        if non_ch_dims:
            fn = fn.isel({d: 0 for d in non_ch_dims})
        freq_nominal = fn.reset_coords(drop=True).load()

    # Exclude near-surface bins
    if surface_exclusion_depth > 0 and "depth" in ds:
        ds = _exclude_surface(ds, surface_exclusion_depth)
        if marker is not None:
            marker = marker.where(marker["depth"] >= surface_exclusion_depth)
        logger.info("  Surface exclusion: masked depth < %.1fm", surface_exclusion_depth)

    # Threads in this process: nothing is shipped to the Dask worker, and the
    # MVBS is held once computed, so the gap fill, the empty-bin check and both
    # saves reuse it instead of each re-reading the day from storage.
    with dask.config.set(scheduler="threads"):
        ds_mvbs = compute_mvbs(ds, range_bin=range_bin, ping_time_bin=ping_time_bin).load()

    # Re-attach the clean 1D (channel,) frequency_nominal so plot code can label
    # channels correctly. compute_mvbs otherwise drops it; the pre-.where()
    # snapshot avoids the broadcast-NaN problem.
    if freq_nominal is not None and "frequency_nominal" not in ds_mvbs:
        ds_mvbs = ds_mvbs.assign_coords(frequency_nominal=freq_nominal)

    # A bin measured with nothing above the noise averages to zero (-inf dB).
    if "integration" in ds.attrs and "Sv" in ds_mvbs:
        ds_mvbs["Sv"] = ds_mvbs["Sv"].where(ds_mvbs["Sv"] != -np.inf, NO_BACKSCATTER_DB)
        ds_mvbs.attrs["integration"] = INTEGRATION_NOTE
        if "integration_layers" in ds.attrs:
            ds_mvbs.attrs["integration_layers"] = ds.attrs["integration_layers"]

    # Before the empty time bins go, so a window never reaches across a recording gap.
    if marker is not None and "Sv" in ds_mvbs:
        with dask.config.set(scheduler="threads"):
            held_artefacts = compute_mvbs(
                marker, range_bin=range_bin, ping_time_bin=ping_time_bin
            ).load()
        sv, held = xr.align(ds_mvbs["Sv"], held_artefacts["Sv"], join="exact")
        gaps = sv.isnull() & held.notnull()
        ds_mvbs["Sv"], ds_mvbs["gap_filled"] = fill_gaps(sv, gaps, fill_window)
        n_filled = int(ds_mvbs["gap_filled"].sum())
        ds_mvbs.attrs["gap_fill"] = (
            f"Bins emptied only by artefact removal, in gaps at most {fill_window[1]} range "
            f"bins tall, hold the linear mean of the bins with a value in a {fill_window[0]} "
            f"ping-time x {fill_window[1]} range bin window around them "
            f"({NO_BACKSCATTER_DB:g} dB counting as zero); gap_filled marks them. Taller "
            f"gaps stay empty."
        )
        logger.info(
            "  Filled %d of %d MVBS gap bins from a %d x %d window (gaps up to %d bins tall)",
            n_filled, int(gaps.sum()), *fill_window, fill_window[1],
        )

    # Drop fully-empty ping_time bins (0 raw pings fell in the 10s window,
    # typically at raw-file boundaries — visible as white vertical stripes
    # in echograms). Keeps the ping_time axis honest by preserving the actual
    # UTC timestamps of the remaining bins.
    if "Sv" in ds_mvbs and "ping_time" in ds_mvbs["Sv"].dims:
        reduce_dims = [d for d in ds_mvbs["Sv"].dims if d != "ping_time"]
        all_nan = ds_mvbs["Sv"].isnull().all(dim=reduce_dims).compute().values
        n_empty = int(all_nan.sum())
        if n_empty > 0:
            ds_mvbs = ds_mvbs.isel(ping_time=~all_nan)
            logger.info("  Dropped %d empty MVBS ping_time bins (all-NaN)", n_empty)

    output_zarr = f"{day_key}/{day_key}--{category}--mvbs.zarr"
    save_dataset_to_azure(ds_mvbs, zarr_path=output_zarr, container=output_container)

    if save_netcdf:
        _save_netcdf_to_blob(ds_mvbs, f"{day_key}/{day_key}--{category}--mvbs.nc", output_container)

    logger.info("  Saved MVBS: %s", output_zarr)

    ds.close()
    del ds, ds_mvbs
    _release_memory()

    return output_zarr


def run_mvbs_computation(
    client,
    day_zarrs: dict[str, dict[str, str]],
    cfg: PipelineConfig,
    output_container: str,
) -> dict[str, dict[str, str]]:
    """Compute MVBS for all day Zarrs."""
    if cfg.skip_mvbs:
        logger.info("Skipping MVBS computation")
        return {}

    chunks = cfg.chunks.as_dict()
    mvbs_zarrs: dict[str, dict[str, str]] = {}

    for day_key, categories in day_zarrs.items():
        mvbs_zarrs[day_key] = {}
        for category, zarr_path in categories.items():
            # Run in main process to avoid nested-task deadlock.
            mvbs_path = compute_mvbs_day(
                zarr_path=zarr_path,
                output_container=output_container,
                chunks=chunks,
                range_bin=cfg.mvbs.range_bin,
                ping_time_bin=cfg.mvbs.ping_time_bin,
                day_key=day_key,
                category=category,
                cruise_id=cfg.cruise_id,
                save_netcdf=cfg.save_mvbs_to_netcdf or cfg.save_to_netcdf,
                surface_exclusion_depth=cfg.surface_exclusion_depth,
                integration_layers=getattr(cfg, "integration_layers", None),
                fill_window=cfg.mvbs.fill_window,
            )
            mvbs_zarrs[day_key][category] = mvbs_path

    logger.info("MVBS computation complete")
    return mvbs_zarrs


# ═══════════════════════════════════════════════════════════════════════════
# STAGE 7: Compute NASC
# ═══════════════════════════════════════════════════════════════════════════

def compute_nasc_day(
    zarr_path: str,
    output_container: str,
    chunks: dict,
    range_bin: str,
    dist_bin: str,
    day_key: str,
    category: str,
    cruise_id: str,
    save_netcdf: bool = False,
    surface_exclusion_depth: float = 0.0,
    integration_layers: dict | None = None,
) -> str:
    """Compute NASC for a day Zarr.

    Delegates to oceanstream.echodata.compute.compute_nasc which uses
    echopype's flox reduction (xarray-2026 compatible).

    Returns NASC zarr path.
    """
    import dask
    import numpy as np
    import xarray as xr
    from oceanstream.echodata.compute import compute_nasc
    from oceanstream.echodata.storage import open_sv_from_azure, save_dataset_to_azure

    logger.info("Computing NASC %s/%s", day_key, category)

    from oceanstream.echodata.products import INTEGRATION_NOTE, integration_view

    ds = open_sv_from_azure(zarr_path=zarr_path, container=output_container)
    ds = _ensure_position_coords(ds)
    # Cells below the noise count as zero, artefacts and the seabed are left out.
    ds = integration_view(ds, integration_layers)

    if "depth" not in ds and "depth" not in ds.coords:
        logger.warning("  No depth variable in %s/%s — skipping NASC", day_key, category)
        ds.close()
        return ""
    has_lat_lon = ("latitude" in ds or "latitude" in ds.coords) and (
        "longitude" in ds or "longitude" in ds.coords
    )
    if not has_lat_lon:
        logger.warning("  No lat/lon in %s/%s — skipping NASC", day_key, category)
        ds.close()
        return ""

    # Snapshot frequency_nominal BEFORE .where() (see compute_mvbs_day for details).
    freq_nominal = None
    if "frequency_nominal" in ds:
        fn = ds["frequency_nominal"]
        non_ch_dims = [d for d in fn.dims if d != "channel"]
        if non_ch_dims:
            fn = fn.isel({d: 0 for d in non_ch_dims})
        freq_nominal = fn.reset_coords(drop=True).load()

    # NASC reads Sv and depth from the sample grid; the flags, masks and range terms there
    # only built the view above.
    grid = set(ds["depth"].dims)
    ds = ds.drop_vars(
        [v for v in ds.data_vars if v not in ("Sv", "depth") and grid <= set(ds[v].dims)]
    )

    # Exclude near-surface bins
    if surface_exclusion_depth > 0 and "depth" in ds:
        ds = _exclude_surface(ds, surface_exclusion_depth)
        logger.info("  Surface exclusion: masked depth < %.1fm", surface_exclusion_depth)

    # Held in memory first: compute_nasc reads depth and the positions several times
    # (ranges, distance, position repair), and lazily each read went back to the stores
    # and rebuilt the masks, 36 of 39 minutes on a full TPOS short-pulse day. The result
    # is held too, so the empty-bin check and both saves reuse it.
    with dask.config.set(scheduler="threads"):
        ds = ds.load()
        ds_nasc = compute_nasc(ds, range_bin=range_bin, dist_bin=dist_bin).load()

    # Re-attach the clean 1D (channel,) frequency_nominal.
    if freq_nominal is not None and "frequency_nominal" not in ds_nasc:
        ds_nasc = ds_nasc.assign_coords(frequency_nominal=freq_nominal)
    if "integration" in ds.attrs:
        ds_nasc.attrs["integration"] = INTEGRATION_NOTE
        if "integration_layers" in ds.attrs:
            ds_nasc.attrs["integration_layers"] = ds.attrs["integration_layers"]

    # Drop fully-empty distance bins (all-NaN NASC values along depth+channel).
    # NASC bins by along-track distance; empty bins would leave visible gaps.
    nasc_var = "NASC" if "NASC" in ds_nasc else ("Sv" if "Sv" in ds_nasc else None)
    if nasc_var is not None and "distance" in ds_nasc[nasc_var].dims:
        reduce_dims = [d for d in ds_nasc[nasc_var].dims if d != "distance"]
        all_nan = ds_nasc[nasc_var].isnull().all(dim=reduce_dims).compute().values
        n_empty = int(all_nan.sum())
        if n_empty > 0:
            ds_nasc = ds_nasc.isel(distance=~all_nan)
            logger.info("  Dropped %d empty NASC distance bins (all-NaN)", n_empty)

    output_zarr = f"{day_key}/{day_key}--{category}--nasc.zarr"
    save_dataset_to_azure(ds_nasc, zarr_path=output_zarr, container=output_container)

    if save_netcdf:
        _save_netcdf_to_blob(ds_nasc, f"{day_key}/{day_key}--{category}--nasc.nc", output_container)

    logger.info("  Saved NASC: %s", output_zarr)

    ds.close()
    del ds, ds_nasc
    _release_memory()

    return output_zarr


def run_nasc_computation(
    client,
    day_zarrs: dict[str, dict[str, str]],
    cfg: PipelineConfig,
    output_container: str,
) -> dict[str, dict[str, str]]:
    """Compute NASC for all day Zarrs."""
    if cfg.skip_nasc:
        logger.info("Skipping NASC computation")
        return {}

    from concurrent.futures import ThreadPoolExecutor, as_completed

    chunks = cfg.chunks.as_dict()
    nasc_zarrs: dict[str, dict[str, str]] = {}

    max_workers = cfg.effective_parallel_workers(mem_per_worker_gb=2.0)
    logger.info("NASC computation with %d parallel workers", max_workers)

    futures: dict = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for day_key, categories in day_zarrs.items():
            nasc_zarrs[day_key] = {}
            for category, zarr_path in categories.items():
                fut = pool.submit(
                    compute_nasc_day,
                    zarr_path=zarr_path,
                    output_container=output_container,
                    chunks=chunks,
                    range_bin=cfg.nasc.range_bin,
                    dist_bin=cfg.nasc.dist_bin,
                    day_key=day_key,
                    category=category,
                    cruise_id=cfg.cruise_id,
                    save_netcdf=cfg.save_nasc_to_netcdf or cfg.save_to_netcdf,
                    surface_exclusion_depth=cfg.surface_exclusion_depth,
                    integration_layers=getattr(cfg, "integration_layers", None),
                )
                futures[fut] = (day_key, category)

        nasc_failures: list[str] = []
        for fut in as_completed(futures):
            day_key, category = futures[fut]
            try:
                nasc_path = fut.result()
                if nasc_path:
                    nasc_zarrs[day_key][category] = nasc_path
                else:
                    nasc_failures.append(f"{day_key}/{category}: skipped (missing depth or lat/lon)")
            except Exception as e:
                nasc_failures.append(f"{day_key}/{category}: {e}")
                logger.warning("NASC failed for %s/%s: %s", day_key, category, e, exc_info=True)

    if nasc_failures and cfg.strict:
        raise StrictModeError("NASC computation failed: " + "; ".join(nasc_failures))

    logger.info("NASC computation complete")
    return nasc_zarrs


# ═══════════════════════════════════════════════════════════════════════════
# STAGE 8: Echograms
# ═══════════════════════════════════════════════════════════════════════════

#: Most pings an echogram panel draws. A PNG is a few thousand pixels wide; a day of
#: pings every second (about 86,000) drawn whole needs tens of GB for the mesh.
MAX_ECHOGRAM_PINGS = int(os.environ.get("OCEANSTREAM_MAX_ECHOGRAM_PINGS", "6000"))


def _thin_pings_for_plot(ds: "xr.Dataset", max_pings: int = MAX_ECHOGRAM_PINGS) -> "xr.Dataset":
    """Keep every k-th ping so a panel draws at most *max_pings* columns.

    A panel shows about one ping per pixel column either way. Picking pings keeps
    each ping's own values and the pings the filters removed; a block mean would
    smooth the speckle and fill removed pings from their neighbours. Display only:
    products are untouched.
    """
    import numpy as np

    n = ds.sizes.get("ping_time", 0)
    if not max_pings or n <= max_pings:
        return ds
    step = int(np.ceil(n / max_pings))
    thinned = ds.isel(ping_time=slice(None, None, step))
    logger.info("  Echogram drawn from 1 in %d of %d pings (%d columns)",
                step, n, thinned.sizes["ping_time"])
    return thinned


def _load_zarr_to_memory(zarr_path: str, container: str) -> "xr.Dataset":
    """Open a zarr from Azure and load fully into memory (numpy-backed).

    Loading into memory avoids Dask scheduler / matplotlib GIL contention
    that causes hangs during pcolormesh rendering. Days with more pings than an
    echogram can show are thinned first (_thin_pings_for_plot).
    """
    from oceanstream.echodata.storage import open_sv_from_azure

    ds = open_sv_from_azure(zarr_path=zarr_path, container=container)
    ds = _thin_pings_for_plot(ds)
    # Threads in this process: through the Dask worker the day would be read on one
    # thread and pickled back.
    ds = ds.load(scheduler="threads")  # materialise all dask arrays → numpy
    return ds


# Agg rasterising a day's mesh is most of a panel's time and holds the GIL, so a
# product's colormaps are drawn side by side in spawned processes: 4 panels took
# 10.6 s that way against 36.5 s one after another. Only the drawing goes there;
# uploads stay in this process, where the storage backend is patched in.
_paint_pool = None
_paint_pool_broken = False


def _paint_executor(n_colormaps: int):
    """The drawing processes, or None to draw here (one colormap, or a pool that died)."""
    global _paint_pool
    if n_colormaps < 2 or _paint_pool_broken:
        return None
    if _paint_pool is None:
        import multiprocessing as mp
        from concurrent.futures import ProcessPoolExecutor

        _paint_pool = ProcessPoolExecutor(
            max_workers=n_colormaps, mp_context=mp.get_context("spawn")
        )
    return _paint_pool


def _shutdown_paint_pool() -> None:
    global _paint_pool
    if _paint_pool is not None:
        _paint_pool.shutdown(cancel_futures=True)
        _paint_pool = None


def _seabed_line_for_echograms(
    output_container: str,
    day_key: str,
    category: str,
    source_zarr: str | None,
    source_container: str,
) -> "xr.DataArray | None":
    """The day's seabed line as depth below the surface, for drawing on its echograms.

    The masked store holds the line as range below the transducer; the echograms plot
    depth, so the transducer's depth (from the source Sv) is added. None when the day
    has no masked store or no line.
    """
    from oceanstream.echodata.plot.echogram import transducer_offset
    from oceanstream.echodata.storage import open_sv_from_azure

    try:
        masked = open_sv_from_azure(
            zarr_path=f"{day_key}/{day_key}--{category}--masked.zarr", container=output_container
        )
    except Exception as exc:
        logger.info("  No seabed line for the %s/%s echograms: %s", day_key, category, exc)
        return None
    if "seabed_depth" not in masked.variables:
        return None
    line = masked["seabed_depth"].load()
    offset = 0.0
    if source_zarr:
        try:
            source = open_sv_from_azure(zarr_path=source_zarr, container=source_container)
            offset = transducer_offset(source)
        except Exception as exc:
            logger.warning("  Transducer depth unknown (%s): seabed line drawn as range", exc)
    logger.info("  Seabed line on the echograms: %d pings, transducer at %.2f m",
                int(line.notnull().sum()), offset)
    return line + offset


def _plot_colormaps(
    ds: "xr.Dataset",
    cmap_variants: list,
    *,
    file_base,
    title,
    upload_path: str,
    output_container: str,
    cruise_id: str,
    qc_windows: list | None,
    label: str,
    seabed_depth: "xr.DataArray | None" = None,
) -> list[str]:
    """Draw one product in each colormap and upload the panels.

    *file_base* and *title* map a colormap name to the file base name and the
    title template. Returns the same names ``plot_and_upload_echograms`` does.
    Each panel's ``.json`` sidecar (axes, gaps, colour scale) goes up beside it.
    """
    import shutil
    from concurrent.futures.process import BrokenProcessPool

    from oceanstream.echodata.plot.echogram import plot_sv_data
    from oceanstream.echodata.storage import upload_file_to_blob

    global _paint_pool_broken
    pool = _paint_executor(len(cmap_variants))
    jobs = []
    try:
        for cmap_name, cmap in cmap_variants:
            kwargs = dict(
                file_base_name=file_base(cmap_name),
                output_path=tempfile.mkdtemp(prefix="echograms-"),
                plot_var="Sv",
                cmap=cmap,
                title_template=title(cmap_name),
                qc_windows=qc_windows,
                seabed_depth=seabed_depth,
            )
            jobs.append((cmap_name, kwargs, pool.submit(plot_sv_data, ds, **kwargs) if pool else None))

        all_files = []
        for cmap_name, kwargs, fut in jobs:
            if fut is None:
                paths = plot_sv_data(ds, **kwargs)
            else:
                try:
                    paths = fut.result()
                except BrokenProcessPool:
                    if not _paint_pool_broken:
                        logger.warning("  An echogram process died; drawing the rest in this one")
                    _paint_pool_broken = True
                    paths = plot_sv_data(ds, **kwargs)
            files = []
            for path in paths:
                name = Path(path).name
                upload_file_to_blob(str(path), f"{upload_path}/{name}", output_container)
                files.append(f"{cruise_id}/{kwargs['file_base_name']}/{name}")
                sidecar = Path(path).with_suffix(".json")
                if sidecar.exists():
                    upload_file_to_blob(
                        str(sidecar), f"{upload_path}/{sidecar.name}", output_container
                    )
            all_files.extend(files)
            logger.info("  %s echograms [%s]: %d files", label, cmap_name, len(files))
        return all_files
    finally:
        for _, kwargs, fut in jobs:
            if fut is not None:
                fut.cancel()
            shutil.rmtree(kwargs["output_path"], ignore_errors=True)


def generate_echograms_day(
    source_zarr: str,
    denoised_zarr: str | None,
    mvbs_zarr: str | None,
    output_container: str,
    chunks: dict,
    day_key: str,
    category: str,
    cruise_id: str,
    colormap: str,
    qc_windows: list | None = None,
    colormaps: list | None = None,
    source_container: str | None = None,
    pruned_zarr: str | None = None,
    mvbs_only: bool = False,
) -> list[str]:
    """Generate echogram PNGs for a day and upload to blob storage.

    Output layout (grouped by processing stage under the day key):

      {day}/raw/{day}--{category}[--{cmap}]_{channel}.png
      {day}/denoised/{day}--{category}--denoised[--{cmap}]_{channel}.png
      {day}/pruned/{day}--{category}--denoised-pruned[--{cmap}]_{channel}.png
      {day}/mvbs/{day}--{category}--mvbs[--{cmap}]_{channel}.png

    The ``--{cmap}`` suffix is only appended when ``colormaps`` requests
    more than one variant (backward-compatible with single-cmap runs).

    Parameters
    ----------
    colormap : str
        Fallback colormap name (used only when ``colormaps`` is None).
    colormaps : list, optional
        List of ``(name, cmap_value)`` tuples resolved via
        :func:`oceanstream.echodata.plot.colormaps.resolve_colormap_list`.
        When provided, each echogram is rendered once per colormap and the
        colormap suffix is appended to the file name. The suffix is skipped
        when only one colormap is requested (backward compatibility).
    qc_windows : list, optional
        Pre-filtered QCWindow list for this day/category. Overlaid as
        translucent bands on all echograms. See
        :mod:`oceanstream.echodata.plot.qc` for schema and helpers.
    source_container : str, optional
        Container holding ``source_zarr``. Defaults to *output_container*.
        Split-source runs must pass this or the source panel silently
        disappears.
    pruned_zarr : str, optional
        Path to the stage-6b ``--pruned.zarr``. When given, the pruned panel is
        rendered from that saved product — the same data MVBS/NASC were
        computed from — instead of re-deriving a NaN-fraction-only variant that
        omits cross-talk pruning.
    """
    import gc

    read_container = source_container or output_container

    # Build the (name, cmap_value) list. Suffix only when multiple cmaps.
    if colormaps is None or len(colormaps) == 0:
        cmap_variants: list[tuple[str, object]] = [(colormap, colormap)]
    else:
        cmap_variants = list(colormaps)
    include_cmap_suffix = len(cmap_variants) > 1

    def _fname(base: str, cmap_name: str) -> str:
        return f"{base}--{cmap_name}" if include_cmap_suffix else base

    all_files = []
    seabed = _seabed_line_for_echograms(
        output_container, day_key, category, source_zarr, read_container
    )
    common = dict(
        output_container=output_container, cruise_id=cruise_id, qc_windows=qc_windows,
        seabed_depth=seabed,
    )

    # Source Sv echograms — the pre-denoise reference panel. This is calibrated
    # Sv, not raw power, so it is labelled "source Sv (pre-denoise)".
    if mvbs_only:
        # Full-resolution day panels are loaded whole; skip them on hosts that
        # cannot hold a day of Sv plus the rendered mesh in memory.
        denoised_zarr = None
        pruned_zarr = None
    else:
        try:
            logger.info("  Loading source zarr into memory: %s/%s", read_container, source_zarr)
            ds = _load_zarr_to_memory(source_zarr, read_container)
            all_files += _plot_colormaps(
                ds,
                cmap_variants,
                file_base=lambda c: _fname(f"{day_key}--{category}", c),
                title=lambda c: (
                    f"{day_key} ({category}, source Sv (pre-denoise), cmap: {c})"
                    " | {channel_label}"
                ),
                upload_path=f"{day_key}/raw",
                label="Source",
                **common,
            )
            ds.close()
            del ds
            gc.collect()
        except Exception as e:
            logger.warning("Source echogram failed for %s/%s: %s", day_key, category, e)

    # Denoised Sv echograms + denoised-pruned (reuse same dataset)
    if denoised_zarr:
        try:
            logger.info("  Loading denoised zarr into memory: %s", denoised_zarr)
            ds = _load_zarr_to_memory(denoised_zarr, output_container)

            # --- denoised echograms ---
            all_files += _plot_colormaps(
                ds,
                cmap_variants,
                file_base=lambda c: _fname(f"{day_key}--{category}--denoised", c),
                title=lambda c: f"{day_key} ({category}, denoised, cmap: {c})" + " | {channel_label}",
                upload_path=f"{day_key}/denoised",
                label="Denoised",
                **common,
            )

            ds.close()
            del ds
            gc.collect()
        except Exception as e:
            logger.warning("Denoised echogram failed for %s/%s: %s", day_key, category, e)

    # --- pruned echograms — rendered from the saved stage-6b product ---
    if pruned_zarr:
        try:
            logger.info("  Loading pruned zarr into memory: %s", pruned_zarr)
            ds_pruned = _load_zarr_to_memory(pruned_zarr, output_container)
            if ds_pruned.sizes.get("ping_time", 0) == 0:
                logger.info("  Pruned zarr has no pings — skipping echogram")
            else:
                all_files += _plot_colormaps(
                    ds_pruned,
                    cmap_variants,
                    file_base=lambda c: _fname(f"{day_key}--{category}--denoised-pruned", c),
                    title=lambda c: f"{day_key} ({category}, pruned, cmap: {c})" + " | {channel_label}",
                    upload_path=f"{day_key}/pruned",
                    label="Pruned",
                    **common,
                )
            ds_pruned.close()
            del ds_pruned
            gc.collect()
        except Exception as e:
            logger.warning("Pruned echogram failed for %s/%s: %s", day_key, category, e)

    # MVBS echograms
    if mvbs_zarr:
        try:
            logger.info("  Loading MVBS zarr into memory: %s", mvbs_zarr)
            ds = _load_zarr_to_memory(mvbs_zarr, output_container)
            all_files += _plot_colormaps(
                ds,
                cmap_variants,
                file_base=lambda c: _fname(f"{day_key}--{category}--mvbs", c),
                title=lambda c: f"{day_key} ({category}, cmap: {c})" + " | MVBS | {channel_label}",
                upload_path=f"{day_key}/mvbs",
                label="MVBS",
                **common,
            )
            ds.close()
            del ds
            gc.collect()
        except Exception as e:
            logger.warning("MVBS echogram failed for %s/%s: %s", day_key, category, e)

    return all_files


def generate_combined_echograms_day(
    sv_zarrs_by_category: dict[str, str],
    mvbs_zarrs_by_category: dict[str, str],
    output_container: str,
    day_key: str,
    cruise_id: str,
    colormaps: list,
    qc_windows: list | None = None,
    sv_variant_label: str = "denoised-pruned",
) -> list[str]:
    """Generate combined long+short pulse 24h echograms for a single day.

    Produces one PNG per (input variant, colormap) combination for the
    38 kHz channel merged across short_pulse and long_pulse zarrs:

      - {day}--combined-38kHz--{sv_variant_label}--{cmap}.png
      - {day}--combined-38kHz--MVBS--{cmap}.png

    A pulse-mode indicator bar (blue=long, orange=short) is drawn below the
    main echogram, showing which mode was active at each ping. QC overlays
    are applied to the main panel using the same colors as the per-pulse
    echograms.

    Uploads PNGs to Azure Blob (matching ``plot_and_upload_echograms``).
    """
    import gc
    import shutil
    from pathlib import Path

    from oceanstream.echodata.plot.combined import (
        combine_38khz_day,
        render_combined_echogram,
    )

    all_uploaded: list[str] = []

    if not colormaps:
        return all_uploaded

    variants: list[tuple[str, dict[str, str]]] = []
    if sv_zarrs_by_category:
        variants.append((sv_variant_label, sv_zarrs_by_category))
    if mvbs_zarrs_by_category:
        variants.append(("MVBS", mvbs_zarrs_by_category))
    if not variants:
        logger.info("Combined: no denoised or MVBS zarrs available for %s", day_key)
        return all_uploaded

    # $TMPDIR, not node /tmp: Slurm can clear /tmp when another job on the node ends.
    tmp_dir = Path(tempfile.gettempdir(), "osechograms", cruise_id or "default")
    tmp_dir = tmp_dir / f"combined-{day_key}"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    for variant_label, zarrs_by_cat in variants:
        # Load both pulse-mode zarrs into memory (matches per-category pattern)
        loaded: dict[str, object] = {}
        for cat in ("short_pulse", "long_pulse"):
            path = zarrs_by_cat.get(cat)
            if not path:
                continue
            try:
                loaded[cat] = _load_zarr_to_memory(path, output_container)
            except Exception as exc:
                logger.warning(
                    "Combined: failed to load %s %s for %s: %s",
                    variant_label, cat, day_key, exc,
                )

        if not loaded:
            continue

        combined = combine_38khz_day(loaded)

        # Free the per-category datasets now that we've built the combined one
        for ds in loaded.values():
            try:
                ds.close()  # type: ignore[attr-defined]
            except Exception:
                pass
        del loaded
        gc.collect()

        if combined is None:
            logger.info(
                "Combined: no 38 kHz channel in %s zarrs for %s — skipping",
                variant_label, day_key,
            )
            continue

        logger.info(
            "  Combined %s: %d pings, modes: %s",
            variant_label, combined.n_pings,
            "+".join(combined.pulse_modes_present),
        )

        # Render one PNG per colormap
        rendered_paths: list[Path] = []
        for cmap_name, cmap_value in colormaps:
            try:
                out = render_combined_echogram(
                    combined,
                    day_key=day_key,
                    variant_label=variant_label,
                    cmap_name=cmap_name,
                    cmap=cmap_value,
                    output_dir=tmp_dir,
                    qc_windows=qc_windows,
                )
                if out is not None:
                    rendered_paths.append(out)
                    logger.info(
                        "  Combined echogram [%s / %s]: %s",
                        variant_label, cmap_name, out.name,
                    )
            except Exception as exc:
                logger.warning(
                    "Combined render failed (%s / %s / %s): %s",
                    day_key, variant_label, cmap_name, exc,
                )

        # Release combined dataset before uploading
        try:
            combined.dataset.close()
        except Exception:
            pass
        del combined
        gc.collect()

        # Upload rendered PNGs
        if rendered_paths:
            try:
                from oceanstream.echodata.storage import upload_file_to_blob

                for p in rendered_paths:
                    blob_name = f"{day_key}/combined-38kHz/{p.name}"
                    upload_file_to_blob(
                        str(p), blob_name, output_container,
                    )
                    all_uploaded.append(blob_name)
            except Exception as exc:
                # Local-save mode without Azure creds falls through here.
                # PNGs remain in tmp_dir; caller may inspect them if needed.
                logger.info(
                    "Combined: skipping Azure upload (%s); PNGs in %s",
                    exc, tmp_dir,
                )
                all_uploaded.extend([str(p) for p in rendered_paths])

    # Best-effort cleanup — leave dir if upload above failed and we want the files
    try:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    except Exception:
        pass

    return all_uploaded


def generate_nasc_echograms_day(
    nasc_zarr: str,
    output_container: str,
    day_key: str,
    category: str,
    cruise_id: str,
    surface_exclusion_depth: float = 10.0,
    max_depth: float = 500.0,
    vmin: float = -5,
    vmax: float = 30,
) -> list[str]:
    """Generate NASC echogram PNGs for a day/category.

    Produces two separate images per channel:
      - Depth-resolved echogram (distance × depth heatmap of NASC_log)
      - Depth-integrated NASC transect (sA bar chart along distance)

    Surface bins above *surface_exclusion_depth* are excluded (platform noise).
    """
    import gc

    import cmocean  # noqa: F401 — registers colormaps
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np
    from oceanstream.echodata.storage import open_sv_from_azure

    ds = open_sv_from_azure(zarr_path=nasc_zarr, container=output_container)
    ds = ds.load()

    depth = ds.depth.values
    dist = ds.distance.values
    depth_mask = (depth >= surface_exclusion_depth) & (depth <= max_depth)
    depth_plot = depth[depth_mask]

    all_files: list[str] = []
    n_channels = ds.sizes.get("channel", 1)
    base = f"{day_key}--{category}"

    for ch_idx in range(n_channels):
        ch_name = str(ds.channel.values[ch_idx])
        ch_label = ch_name.split("|")[0].strip() if "|" in ch_name else ch_name
        ch_suffix = f"_ch{ch_idx}" if n_channels > 1 else ""

        nasc_log = ds["NASC_log"].isel(channel=ch_idx).values[:, depth_mask]
        nasc_lin = ds["NASC"].isel(channel=ch_idx).values[:, depth_mask]

        # ── 1. Depth-resolved echogram ────────────────────────────
        fig, ax = plt.subplots(figsize=(14, 5))
        im = ax.pcolormesh(
            dist, depth_plot, nasc_log.T,
            shading="auto", cmap="cmo.haline", vmin=vmin, vmax=vmax,
        )
        ax.invert_yaxis()
        ax.set_xlabel("Distance (nmi)")
        ax.set_ylabel("Depth (m)")
        ax.set_title(
            f"NASC — {base} | {ch_label}\n"
            f"depth-resolved ({surface_exclusion_depth:.0f}–{max_depth:.0f} m)"
        )
        cb = fig.colorbar(im, ax=ax, pad=0.01, aspect=30)
        cb.set_label("NASC_log (dB re 1 m²/nmi²)")
        plt.tight_layout()

        fname1 = f"{base}--nasc{ch_suffix}.png"
        out1 = _save_echogram_png(fig, fname1, day_key, output_container, cruise_id, subfolder="nasc")
        all_files.append(out1)
        plt.close(fig)

        # ── 2. Depth-integrated sA transect ───────────────────────
        integrated = np.nansum(nasc_lin, axis=1)
        bar_w = np.diff(dist).mean() * 0.9 if len(dist) > 1 else 0.5

        fig, ax = plt.subplots(figsize=(14, 3))
        ax.bar(dist, integrated, width=bar_w, color="steelblue", edgecolor="none", alpha=0.8)
        ax.set_xlabel("Distance (nmi)")
        ax.set_ylabel("sA (m²/nmi²)")
        ax.set_title(
            f"Depth-integrated NASC — {base} | {ch_label}\n"
            f"({surface_exclusion_depth:.0f}–{max_depth:.0f} m)"
        )
        ax.set_xlim(dist[0] - bar_w, dist[-1] + bar_w)
        plt.tight_layout()

        fname2 = f"{base}--nasc-integrated{ch_suffix}.png"
        out2 = _save_echogram_png(fig, fname2, day_key, output_container, cruise_id, subfolder="nasc")
        all_files.append(out2)
        plt.close(fig)

    ds.close()
    del ds
    gc.collect()
    return all_files


def _save_echogram_png(
    fig, filename: str, day_key: str, container: str, cruise_id: str,
    *, subfolder: str | None = None,
) -> str:
    """Save a matplotlib figure and upload to blob storage (or local output).

    Parameters
    ----------
    subfolder : str, optional
        Optional subfolder under ``{day_key}/`` for organising echograms by
        processing stage (e.g. ``"nasc"``, ``"raw"``, ``"denoised"``).
        Defaults to no subfolder (files land directly under ``{day_key}/``).

    Returns the local file path.
    """
    import os
    from pathlib import Path

    tmp_dir = Path(tempfile.gettempdir(), "osechograms", str(cruise_id), day_key)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    local_path = tmp_dir / filename
    fig.savefig(str(local_path), dpi=150, bbox_inches="tight")

    if subfolder:
        blob_path = f"{day_key}/{subfolder}/{filename}"
    else:
        blob_path = f"{day_key}/{filename}"
    try:
        from oceanstream.echodata.storage import upload_file_to_blob
        upload_file_to_blob(str(local_path), blob_path, container=container)
        logger.info("  Saved %s", blob_path)
    except Exception as e:
        logger.debug("  Upload skipped for %s: %s", blob_path, e)

    return str(local_path)


def _count_existing_echograms(container: str, day_key: str, category: str) -> int:
    """Return the number of PNG echograms already uploaded for a day/category.

    Scans both the new nested layout (``{day}/raw/``, ``{day}/denoised/``,
    ``{day}/pruned/``, ``{day}/mvbs/``) and the legacy flat layout
    (``{day}/{day}--{category}--*.png``) so partial reruns don't
    re-render already-generated files. Combined and NASC subfolders are
    intentionally NOT counted here — those are separate stages with their
    own submit paths.

    Listing goes through ``get_azure_filesystem()`` so local- and S3-backed
    runs see the same picture as Azure ones.
    """
    from oceanstream.echodata.storage import get_azure_filesystem

    try:
        fs = get_azure_filesystem()
    except Exception:
        return 0

    def _file_names(directory: str) -> list[str]:
        """File names directly inside *directory* (empty on any failure)."""
        try:
            entries = fs.ls(f"{container}/{directory}", detail=True)
        except Exception:
            return []
        names = []
        for entry in entries:
            if isinstance(entry, dict):
                if entry.get("type") == "directory":
                    continue
                entry = entry.get("name", "")
            names.append(Path(str(entry)).name)
        return names

    count = 0
    # New nested layout: {day}/{stage}/{day}--{category}--...png
    for stage in ("raw", "denoised", "pruned", "mvbs"):
        count += sum(
            1 for n in _file_names(f"{day_key}/{stage}")
            if n.startswith(f"{day_key}--{category}") and n.endswith(".png")
        )
    flat = _file_names(day_key)
    # Legacy flat layout: {day}/{day}--{category}--*.png (pre-refactor)
    count += sum(
        1 for n in flat
        if n.startswith(f"{day_key}--{category}") and n.endswith(".png")
    )
    # Legacy MVBS naming: {day}/{category}--mvbs...
    count += sum(
        1 for n in flat if n.startswith(f"{category}--mvbs") and n.endswith(".png")
    )
    return count


def run_echogram_generation(
    client,
    source_day_zarrs: dict[str, dict[str, str]],
    denoised_day_zarrs: dict[str, dict[str, str]],
    mvbs_zarrs: dict[str, dict[str, str]],
    cfg: PipelineConfig,
    output_container: str,
    nasc_zarrs: dict[str, dict[str, str]] | None = None,
    source_container: str | None = None,
    pruned_day_zarrs: dict[str, dict[str, str]] | None = None,
) -> None:
    """Generate echograms for all days."""
    if cfg.skip_echograms:
        logger.info("Skipping echogram generation")
        return

    chunks = cfg.chunks.as_dict()
    pruned_day_zarrs = pruned_day_zarrs or {}

    from concurrent.futures import ThreadPoolExecutor, as_completed

    # Resolve the list of colormaps once. Falls back to [cfg.colormap] when no
    # multi-colormap list is configured, so the filename layout matches the
    # legacy single-colormap behaviour.
    try:
        from oceanstream.echodata.plot.colormaps import resolve_colormap_list

        cmap_names = getattr(cfg, "colormaps", None) or [cfg.colormap]
        cmap_variants = resolve_colormap_list(cmap_names)
    except Exception as exc:
        logger.warning("Colormap resolution failed (%s); falling back to %s", exc, cfg.colormap)
        cmap_variants = [(cfg.colormap, cfg.colormap)]
    if len(cmap_variants) > 1:
        logger.info(
            "Echogram colormaps: %s",
            ", ".join(name for name, _ in cmap_variants),
        )

    # Load QC windows once for the whole run (if a QC file is configured).
    # Filtering per day/category happens inside the submit loop below.
    all_qc_windows: list = []
    if getattr(cfg, "qc_file", None):
        try:
            from oceanstream.echodata.plot.qc import load_qc_windows

            all_qc_windows = load_qc_windows(cfg.qc_file)
        except Exception as exc:
            logger.warning("Failed to load QC file %s: %s", cfg.qc_file, exc)

    # Build union of all day/category combos across source, denoised, and
    # MVBS zarrs so we don't skip combos that are missing a source zarr.
    all_keys: dict[str, set[str]] = {}
    for mapping in (source_day_zarrs, denoised_day_zarrs, mvbs_zarrs):
        for dk, cats in mapping.items():
            all_keys.setdefault(dk, set()).update(cats.keys())

    # Parallelize echogram generation — each day/category is independent.
    # Workers overlap Azure I/O with matplotlib rendering (Agg backend
    # is used throughout, safe for concurrent use).
    max_workers = cfg.effective_parallel_workers(mem_per_worker_gb=2.0)
    logger.info("Echogram generation with %d parallel workers", max_workers)

    futures: dict = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for day_key in sorted(all_keys):
            for category in sorted(all_keys[day_key]):
                # --force means the denoise parameters changed, so the existing
                # PNGs render the previous run and must not be reused.
                existing = (
                    0 if cfg.force else _count_existing_echograms(output_container, day_key, category)
                )
                if existing > 0:
                    logger.info("  Skipping %s/%s — %d echograms already exist", day_key, category, existing)
                    continue

                source_zarr = source_day_zarrs.get(day_key, {}).get(category)
                denoised_zarr = denoised_day_zarrs.get(day_key, {}).get(category)
                mvbs_zarr = mvbs_zarrs.get(day_key, {}).get(category)
                pruned_zarr = pruned_day_zarrs.get(day_key, {}).get(category)

                # Use denoised as source fallback when base source zarr is missing
                if not source_zarr and denoised_zarr:
                    logger.info("  No source zarr for %s/%s — using denoised as source", day_key, category)
                    source_zarr = denoised_zarr

                if not source_zarr:
                    logger.warning("  No source or denoised zarr for %s/%s — skipping", day_key, category)
                    if cfg.strict:
                        raise StrictModeError(
                            f"No source Sv zarr for {day_key}/{category} — the "
                            "pre-denoise echogram panel would be missing"
                        )
                    continue

                # Filter QC windows for this day/category (channel is left as *
                # here — channel-specific filtering happens inside plot_sv_channel
                # via the channel_label passed through prepare_channel_da).
                day_qc: list = []
                if all_qc_windows:
                    from oceanstream.echodata.plot.qc import filter_qc_windows

                    day_qc = filter_qc_windows(
                        all_qc_windows,
                        date=day_key,
                        category=category,
                    )
                    if day_qc:
                        logger.info(
                            "  %s/%s: %d QC window(s) to overlay",
                            day_key, category, len(day_qc),
                        )

                fut = pool.submit(
                    generate_echograms_day,
                    source_zarr=source_zarr,
                    denoised_zarr=denoised_zarr,
                    mvbs_zarr=mvbs_zarr,
                    output_container=output_container,
                    chunks=chunks,
                    day_key=day_key,
                    category=category,
                    cruise_id=cfg.cruise_id,
                    colormap=cfg.colormap,
                    qc_windows=day_qc or None,
                    colormaps=cmap_variants,
                    source_container=source_container,
                    pruned_zarr=pruned_zarr,
                    mvbs_only=getattr(cfg, "mvbs_echograms_only", False),
                )
                futures[fut] = (day_key, category)

        echogram_failures: list[str] = []
        for fut in as_completed(futures):
            day_key, category = futures[fut]
            try:
                result = fut.result()
                logger.info("  Echograms completed for %s/%s: %d files", day_key, category, len(result))
            except Exception as e:
                echogram_failures.append(f"{day_key}/{category}: {e}")
                logger.warning("  Echogram failed for %s/%s: %s", day_key, category, e)

    _shutdown_paint_pool()
    if echogram_failures and cfg.strict:
        raise StrictModeError("Echogram generation failed: " + "; ".join(echogram_failures))

    # ── Combined long+short-pulse 24h echograms (38 kHz merged) ───
    if not getattr(cfg, "skip_combined_echograms", False):
        # Prefer the stage-6b product so the combined panel matches what MVBS
        # and NASC were computed from; fall back to stage 5 when pruning is off.
        if pruned_day_zarrs:
            sv_day_zarrs, sv_variant_label = pruned_day_zarrs, "denoised-pruned"
        else:
            sv_day_zarrs, sv_variant_label = denoised_day_zarrs, "denoised"
        combined_days = sorted(set(sv_day_zarrs) | set(mvbs_zarrs))
        if combined_days:
            logger.info(
                "Combined 38 kHz echograms: %d day(s), %d colormap(s), Sv variant '%s'",
                len(combined_days), len(cmap_variants), sv_variant_label,
            )
            futures = {}
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                for day_key in combined_days:
                    sv_by_cat = sv_day_zarrs.get(day_key, {})
                    mvbs_by_cat = mvbs_zarrs.get(day_key, {})
                    # Only submit if we have zarrs for at least one pulse mode
                    if not sv_by_cat and not mvbs_by_cat:
                        continue

                    # Filter QC windows once per day (categories filter is "*"
                    # so we get the union across pulse modes).
                    day_qc: list = []
                    if all_qc_windows:
                        from oceanstream.echodata.plot.qc import filter_qc_windows

                        day_qc = filter_qc_windows(all_qc_windows, date=day_key)

                    fut = pool.submit(
                        generate_combined_echograms_day,
                        sv_zarrs_by_category=sv_by_cat,
                        mvbs_zarrs_by_category=mvbs_by_cat,
                        output_container=output_container,
                        day_key=day_key,
                        cruise_id=cfg.cruise_id,
                        colormaps=cmap_variants,
                        qc_windows=day_qc or None,
                        sv_variant_label=sv_variant_label,
                    )
                    futures[fut] = day_key

                for fut in as_completed(futures):
                    day_key = futures[fut]
                    try:
                        result = fut.result()
                        logger.info(
                            "  Combined echograms for %s: %d files", day_key, len(result),
                        )
                    except Exception as e:
                        logger.warning("  Combined echogram failed for %s: %s", day_key, e)

    # ── NASC echograms (also parallelized) ────────────────────────
    if nasc_zarrs:
        futures = {}
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            for day_key in sorted(nasc_zarrs):
                for category, nasc_zarr in sorted(nasc_zarrs[day_key].items()):
                    fut = pool.submit(
                        generate_nasc_echograms_day,
                        nasc_zarr=nasc_zarr,
                        output_container=output_container,
                        day_key=day_key,
                        category=category,
                        cruise_id=cfg.cruise_id,
                        surface_exclusion_depth=cfg.surface_exclusion_depth,
                    )
                    futures[fut] = (day_key, category)

            for fut in as_completed(futures):
                day_key, category = futures[fut]
                try:
                    files = fut.result()
                    logger.info("  NASC echograms for %s/%s: %d files", day_key, category, len(files))
                except Exception as e:
                    logger.warning("  NASC echogram failed for %s/%s: %s", day_key, category, e)


# ═══════════════════════════════════════════════════════════════════════════
# STAGE 9: PMTiles + COG heatmaps
# ═══════════════════════════════════════════════════════════════════════════

def export_nasc_and_generate_pmtiles(
    nasc_zarrs: dict[str, dict[str, str]],
    output_container: str,
    cruise_id: str,
    local_output_dir: Path,
    max_workers: int = 2,
) -> Path | None:
    """Export NASC to GeoParquet then generate track PMTiles.

    Returns path to generated PMTiles file, or None on failure.
    """
    from oceanstream.echodata.storage import open_sv_from_azure
    from oceanstream.echodata.compute import export_nasc_to_geoparquet
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import dask

    geoparquet_dir = local_output_dir / "nasc_geoparquet"
    geoparquet_dir.mkdir(parents=True, exist_ok=True)

    def _export_one(day_key, category, zarr_path):
        ds = open_sv_from_azure(zarr_path=zarr_path, container=output_container)
        with dask.config.set(scheduler="synchronous"):
            export_nasc_to_geoparquet(
                ds,
                output_dir=geoparquet_dir,
                campaign_id=cruise_id,
                file_id=f"{day_key}_{category}",
            )
        ds.close()

    futures = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for day_key, categories in nasc_zarrs.items():
            for category, zarr_path in categories.items():
                fut = pool.submit(_export_one, day_key, category, zarr_path)
                futures[fut] = (day_key, category)
        for fut in as_completed(futures):
            dk, cat = futures[fut]
            try:
                fut.result()
            except Exception as e:
                logger.warning("NASC export failed for %s/%s: %s", dk, cat, e)

    # Generate PMTiles from the accumulated GeoParquet
    nasc_parquet_dir = geoparquet_dir / "nasc"
    if not nasc_parquet_dir.exists():
        logger.warning("No NASC GeoParquet data generated — skipping PMTiles")
        return None

    pmtiles_path = local_output_dir / "tiles" / "nasc_track.pmtiles"
    pmtiles_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        from oceanstream.geotrack.tiling import generate_pmtiles_from_geoparquet

        generate_pmtiles_from_geoparquet(
            geoparquet_root=nasc_parquet_dir,
            pmtiles_path=pmtiles_path,
            minzoom=2,
            maxzoom=12,
        )
        logger.info("Generated PMTiles: %s", pmtiles_path)
    except ImportError:
        logger.warning("geotrack tiling not available (missing geopandas?) — skipping PMTiles")
        pmtiles_path = None
    except Exception as e:
        logger.warning("PMTiles generation failed: %s", e)
        pmtiles_path = None

    return pmtiles_path


def generate_cog_heatmaps(
    mvbs_zarrs: dict[str, dict[str, str]],
    output_container: str,
    cruise_id: str,
    local_output_dir: Path,
) -> list[Path]:
    """Generate Cloud-Optimized GeoTIFF heatmaps from daily MVBS data.

    Returns list of generated COG file paths.
    """
    cog_files = []
    cog_dir = local_output_dir / "cog_heatmaps"
    cog_dir.mkdir(parents=True, exist_ok=True)

    try:
        import numpy as np
        import rasterio
        from rasterio.transform import from_bounds
    except ImportError:
        logger.warning("rasterio not installed — skipping COG heatmap generation")
        return cog_files

    from oceanstream.echodata.storage import open_sv_from_azure
    import dask

    for day_key, categories in mvbs_zarrs.items():
        for category, zarr_path in categories.items():
            try:
                ds = open_sv_from_azure(zarr_path=zarr_path, container=output_container)
                with dask.config.set(scheduler="synchronous"):
                    ds = ds.compute()

                if "latitude" not in ds or "longitude" not in ds:
                    logger.warning("No lat/lon in MVBS for %s/%s — skipping COG", day_key, category)
                    continue

                # For each channel, create a COG raster
                channels = ds["channel"].values if "channel" in ds.dims else [None]
                sv_var = "Sv" if "Sv" in ds else list(ds.data_vars)[0]

                for ch_idx, ch in enumerate(channels):
                    if ch is not None:
                        data_2d = ds[sv_var].isel(channel=ch_idx).values
                    else:
                        data_2d = ds[sv_var].values

                    if data_2d.ndim != 2:
                        continue

                    lat = ds["latitude"].values if "latitude" in ds else None
                    lon = ds["longitude"].values if "longitude" in ds else None
                    if lat is None or lon is None:
                        continue

                    lat_valid = lat[~np.isnan(lat)]
                    lon_valid = lon[~np.isnan(lon)]
                    if len(lat_valid) == 0 or len(lon_valid) == 0:
                        continue

                    ch_label = str(ch) if ch is not None else "all"
                    cog_path = cog_dir / f"{day_key}_{category}_{ch_label}_mvbs.tif"

                    height, width = data_2d.shape
                    transform = from_bounds(
                        float(lon_valid.min()), float(lat_valid.min()),
                        float(lon_valid.max()), float(lat_valid.max()),
                        width, height,
                    )

                    with rasterio.open(
                        cog_path,
                        "w",
                        driver="GTiff",
                        height=height,
                        width=width,
                        count=1,
                        dtype="float32",
                        crs="EPSG:4326",
                        transform=transform,
                        compress="deflate",
                        tiled=True,
                        blockxsize=256,
                        blockysize=256,
                    ) as dst:
                        dst.write(np.nan_to_num(data_2d, nan=-9999).astype("float32"), 1)
                        dst.update_tags(ns="rio_overview", resampling="average")

                    cog_files.append(cog_path)
                    logger.info("  COG heatmap: %s", cog_path)

                ds.close()
            except Exception as e:
                logger.warning("COG generation failed for %s/%s: %s", day_key, category, e)

    return cog_files


def run_tiles_and_cog(
    client,
    nasc_zarrs: dict[str, dict[str, str]],
    mvbs_zarrs: dict[str, dict[str, str]],
    cfg: PipelineConfig,
    output_container: str,
) -> None:
    """Generate PMTiles from NASC and COG heatmaps from MVBS."""
    if cfg.skip_pmtiles:
        logger.info("Skipping PMTiles/COG generation")
        return

    from concurrent.futures import ThreadPoolExecutor

    max_workers = cfg.effective_parallel_workers(mem_per_worker_gb=2.0)

    # Run NASC→GeoParquet→PMTiles and COG heatmaps concurrently
    with ThreadPoolExecutor(max_workers=2) as pool:
        nasc_future = None
        cog_future = None

        if nasc_zarrs:
            nasc_future = pool.submit(
                export_nasc_and_generate_pmtiles,
                nasc_zarrs=nasc_zarrs,
                output_container=output_container,
                cruise_id=cfg.cruise_id,
                local_output_dir=cfg.local_output_dir,
                max_workers=max_workers,
            )

        if mvbs_zarrs:
            cog_future = pool.submit(
                generate_cog_heatmaps,
                mvbs_zarrs=mvbs_zarrs,
                output_container=output_container,
                cruise_id=cfg.cruise_id,
                local_output_dir=cfg.local_output_dir,
            )

        if nasc_future:
            try:
                nasc_future.result()
            except Exception as e:
                logger.warning("PMTiles generation failed: %s", e)

        if cog_future:
            try:
                cog_future.result()
            except Exception as e:
                logger.warning("COG generation failed: %s", e)


# ═══════════════════════════════════════════════════════════════════════════
# STAGE 10: Campaign-wide Zarr aggregation
# ═══════════════════════════════════════════════════════════════════════════

def build_campaign_zarr(
    day_zarrs: dict[str, dict[str, str]],
    product_suffix: str,
    output_container: str,
    cruise_id: str,
    chunks: dict,
    output_name: str,
) -> str | None:
    """Concatenate all daily Zarrs into per-category campaign-wide Zarrs.

    Different pulse categories (long_pulse, short_pulse) have different
    channel dimensions, so they get separate campaign zarrs.

    Returns the first campaign zarr path, or None on failure.
    """
    import xarray as xr
    from oceanstream.echodata.storage import (
        open_sv_from_azure, get_azure_zarr_store,
    )
    from oceanstream.echodata.utils.encoding import fix_chunking

    # Group paths by category so each gets its own campaign zarr
    by_category: dict[str, list[tuple[str, str]]] = {}
    for day_key in sorted(day_zarrs.keys()):
        for category, zarr_path in day_zarrs[day_key].items():
            if product_suffix == "" or zarr_path.endswith(f"--{product_suffix.lstrip('_')}.zarr"):
                by_category.setdefault(category, []).append((day_key, zarr_path))

    if not by_category:
        logger.warning("No Zarr stores found for campaign aggregation")
        return None

    first_zarr = None
    for category, paths in sorted(by_category.items()):
        stem, ext = output_name.rsplit(".", 1)
        cat_name = f"{stem}_{category}.{ext}"
        campaign_zarr = f"{cruise_id}/{cat_name}"
        logger.info("Building campaign Zarr: %s (%d days)", campaign_zarr, len(paths))

        first = True
        for day_key, zarr_path in paths:
            try:
                ds = open_sv_from_azure(
                    zarr_path=zarr_path, container=output_container, chunks=None,
                )
                # Filter chunk spec to only dims present in this dataset
                ds_chunks = {k: v for k, v in chunks.items() if k in ds.dims}
                ds = ds.chunk(ds_chunks)
                # Clear stale encoding to prevent chunk overlap errors
                for var in ds.data_vars:
                    ds[var].encoding.clear()
                for coord in ds.coords:
                    ds[coord].encoding.clear()

                if first:
                    store = get_azure_zarr_store(campaign_zarr, container=output_container, mode="w")
                    ds.to_zarr(store, mode="w")
                    first = False
                else:
                    store = get_azure_zarr_store(campaign_zarr, container=output_container, mode="a")
                    # An appended day rarely starts on a chunk boundary of the
                    # store. Written in parallel, the Dask chunks that share a
                    # store chunk overwrite each other, so write them in turn.
                    import dask

                    with dask.config.set(scheduler="synchronous"):
                        ds.to_zarr(store, append_dim="ping_time", safe_chunks=False)

                ds.close()
                logger.info("  Appended %s/%s to campaign Zarr", day_key, category)
            except Exception as e:
                logger.warning("Failed to append %s/%s: %s", day_key, category, e)

        if first_zarr is None:
            first_zarr = campaign_zarr
        logger.info("Campaign Zarr complete: %s", campaign_zarr)

    return first_zarr


def generate_campaign_echograms(
    campaign_zarr: str,
    category: str,
    output_container: str,
    cruise_id: str,
    vmin: float = -90,
    vmax: float = -30,
    max_depth: float = 500.0,
    cmap: str = "ocean_r",
) -> list[str]:
    """Generate full-campaign MVBS echogram PNGs from a campaign Zarr.

    Produces one Sv echogram (ping_time x depth) per channel.
    Time gaps are collapsed so data segments are plotted contiguously,
    with red dashed vertical lines marking segment boundaries.
    """
    import gc

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    import matplotlib.ticker as mticker
    import numpy as np
    from oceanstream.echodata.storage import open_sv_from_azure

    ds = open_sv_from_azure(zarr_path=campaign_zarr, container=output_container)
    ds = ds.load()

    ping_time = ds.ping_time.values
    depth = ds.depth.values
    depth_mask = depth <= max_depth
    depth_plot = depth[depth_mask]

    # ── Detect time gaps ──────────────────────────────────────────
    diffs = np.diff(ping_time).astype("timedelta64[s]").astype(float)
    median_dt = np.median(diffs)
    gap_threshold = max(5 * median_dt, 120)
    gap_indices = np.where(diffs > gap_threshold)[0]

    # Build contiguous segments
    seg_bounds = [0]
    for gi in gap_indices:
        seg_bounds.append(gi + 1)
    seg_bounds.append(len(ping_time))

    all_files: list[str] = []
    n_channels = ds.sizes.get("channel", 1)

    for ch_idx in range(n_channels):
        ch_name = str(ds.channel.values[ch_idx])
        ch_label = ch_name.split("|")[0].strip() if "|" in ch_name else ch_name
        ch_suffix = f"_ch{ch_idx}" if n_channels > 1 else ""

        sv = ds["Sv"].isel(channel=ch_idx).values[:, depth_mask]

        # Use sequential ping index as x-axis so gaps collapse
        x = np.arange(len(ping_time))

        # ── Date span for title ───────────────────────────────────
        t0_str = np.datetime_as_string(ping_time[0], unit="D")
        t1_str = np.datetime_as_string(ping_time[-1], unit="D")
        date_span = t0_str if t0_str == t1_str else f"{t0_str} — {t1_str}"

        fig, ax = plt.subplots(figsize=(18, 5))
        im = ax.pcolormesh(
            x, depth_plot, sv.T,
            shading="auto", cmap=cmap, vmin=vmin, vmax=vmax,
        )
        ax.invert_yaxis()
        ax.set_ylabel("Depth (m)")
        ax.set_title(
            f"Campaign MVBS — {category} | {ch_label}\n"
            f"{date_span}  (0–{max_depth:.0f} m, {len(ping_time)} pings)"
        )

        # Segment boundary lines
        for gi in gap_indices:
            mid = gi + 0.5
            ax.axvline(mid, color="red", lw=1.2, ls="--", alpha=0.8)

        # Custom x-tick labels: show real timestamps
        # Place ~12 ticks evenly, plus segment start labels
        n_ticks = 12
        tick_positions = np.linspace(0, len(ping_time) - 1, n_ticks, dtype=int)
        # Add segment starts (skip the very first)
        for sb in seg_bounds[1:-1]:
            tick_positions = np.append(tick_positions, sb)
        tick_positions = np.unique(np.sort(tick_positions))

        tick_labels = []
        for tp in tick_positions:
            ts = ping_time[tp]
            dt = ts.astype("datetime64[s]").astype("int64")
            from datetime import datetime, timezone
            t = datetime.fromtimestamp(dt, tz=timezone.utc)
            tick_labels.append(t.strftime("%b %d\n%H:%M"))

        ax.set_xticks(tick_positions)
        ax.set_xticklabels(tick_labels, fontsize=8)
        ax.set_xlim(0, len(ping_time) - 1)

        cb = fig.colorbar(im, ax=ax, pad=0.01, aspect=30)
        cb.set_label("Sv (dB re 1 m⁻¹)")
        plt.tight_layout()

        fname = f"campaign_mvbs_{category}{ch_suffix}_{cmap}.png"
        out = _save_echogram_png(
            fig, fname, "campaign", output_container, cruise_id,
        )
        all_files.append(out)
        plt.close(fig)
        logger.info("  Campaign echogram: %s (%d pings)", fname, len(ping_time))

    ds.close()
    del ds
    gc.collect()
    return all_files


def run_campaign_aggregation(
    client,
    day_zarrs: dict[str, dict[str, str]],
    mvbs_zarrs: dict[str, dict[str, str]],
    cfg: PipelineConfig,
    output_container: str,
) -> None:
    """Build campaign-wide Zarr stores."""
    if not cfg.build_campaign_zarr:
        logger.info("Skipping campaign Zarr aggregation")
        return

    chunks = cfg.chunks.as_dict()

    # Campaign MVBS Zarr
    campaign_mvbs_zarrs: dict[str, str] = {}
    if mvbs_zarrs:
        build_campaign_zarr(
            day_zarrs=mvbs_zarrs,
            product_suffix="_mvbs",
            output_container=output_container,
            cruise_id=cfg.cruise_id,
            chunks=chunks,
            output_name="campaign_mvbs.zarr",
        )
        # Collect per-category campaign zarr paths for echograms
        categories = set()
        for day_cats in mvbs_zarrs.values():
            categories.update(day_cats.keys())
        for cat in sorted(categories):
            campaign_mvbs_zarrs[cat] = f"{cfg.cruise_id}/campaign_mvbs_{cat}.zarr"

    # Campaign Sv Zarr (experimental — large data)
    if cfg.build_campaign_sv_zarr:
        logger.info("Building campaign Sv Zarr (experimental)")
        build_campaign_zarr(
            day_zarrs=day_zarrs,
            product_suffix="",
            output_container=output_container,
            cruise_id=cfg.cruise_id,
            chunks=chunks,
            output_name="campaign_sv.zarr",
        )

    # Campaign MVBS echograms — generate with both default and jet colormaps
    if campaign_mvbs_zarrs and not cfg.skip_campaign_echograms:
        cmaps = [cfg.colormap]
        if "jet" not in cmaps:
            cmaps.append("jet")
        logger.info(
            "Generating campaign MVBS echograms (%d categories × %d colormaps)",
            len(campaign_mvbs_zarrs), len(cmaps),
        )
        for category, zarr_path in sorted(campaign_mvbs_zarrs.items()):
            for cmap in cmaps:
                try:
                    generate_campaign_echograms(
                        campaign_zarr=zarr_path,
                        category=category,
                        output_container=output_container,
                        cruise_id=cfg.cruise_id,
                        cmap=cmap,
                    )
                except Exception as e:
                    logger.warning("Failed campaign echogram (%s/%s): %s", category, cmap, e)
    elif cfg.skip_campaign_echograms:
        logger.info("Skipping campaign MVBS echograms (--skip-campaign-echograms)")


# ═══════════════════════════════════════════════════════════════════════════
# MAIN PIPELINE ORCHESTRATOR
# ═══════════════════════════════════════════════════════════════════════════

def run_pipeline(cfg: PipelineConfig) -> None:
    """Execute the full processing pipeline."""
    from oceanstream.echodata.storage import ensure_container_exists, generate_container_name

    pipeline_start = time.time()

    # Output container
    output_container = cfg.output_container
    if not output_container:
        output_container = generate_container_name(cfg.cruise_id)
    ensure_container_exists(output_container, public_access="container")
    logger.info("Output container: %s", output_container)

    # Stage 0: Dask
    client = setup_dask_client(cfg)

    try:
        # Stage 1: Discover files
        t0 = time.time()
        files_list = discover_files(cfg)
        if not files_list:
            logger.error("No files found — aborting")
            return
        logger.info("STAGE 1 complete: %d files discovered (%.1fs)", len(files_list), time.time() - t0)

        # Stage 2: Per-file processing (GPS merge)
        t0 = time.time()
        file_results = process_files_parallel(client, files_list, cfg, output_container)
        logger.info("STAGE 2 complete: %d files processed (%.1fs)", len(file_results), time.time() - t0)

        # Stage 3: Day-level concatenation
        t0 = time.time()
        source_day_zarrs = run_day_concatenation(client, file_results, files_list, cfg, output_container)
        logger.info("STAGE 3 complete: %d days concatenated (%.1fs)", len(source_day_zarrs), time.time() - t0)

        # Stage 4: Denoise
        t0 = time.time()
        denoised_day_zarrs = run_denoising(client, source_day_zarrs, cfg, output_container)
        logger.info("STAGE 4 complete: denoising (%.1fs)", time.time() - t0)

        # Stage 5: Seabed masking (optional — not used in export76 pipeline)
        t0 = time.time()
        if cfg.apply_seabed_mask:
            masked_day_zarrs = run_seabed_masking(client, denoised_day_zarrs, cfg, output_container)
            logger.info("STAGE 5 complete: seabed masking (%.1fs)", time.time() - t0)
            mvbs_input = masked_day_zarrs
        else:
            logger.info("STAGE 5 skipped: seabed masking disabled (%.1fs)", time.time() - t0)
            mvbs_input = denoised_day_zarrs

        # Stage 6 & 7: MVBS + NASC
        t0 = time.time()
        mvbs_zarrs = run_mvbs_computation(client, mvbs_input, cfg, output_container)
        nasc_zarrs = run_nasc_computation(client, mvbs_input, cfg, output_container)
        logger.info("STAGE 6+7 complete: MVBS + NASC (%.1fs)", time.time() - t0)

        # Stage 8: Echograms
        t0 = time.time()
        run_echogram_generation(
            client, source_day_zarrs, denoised_day_zarrs, mvbs_zarrs, cfg, output_container,
            nasc_zarrs=nasc_zarrs,
        )
        logger.info("STAGE 8 complete: echograms (%.1fs)", time.time() - t0)

        # Stage 9: PMTiles + COG
        t0 = time.time()
        run_tiles_and_cog(client, nasc_zarrs, mvbs_zarrs, cfg, output_container)
        logger.info("STAGE 9 complete: PMTiles + COG (%.1fs)", time.time() - t0)

        # Stage 10: Campaign aggregation
        t0 = time.time()
        run_campaign_aggregation(client, mvbs_input, mvbs_zarrs, cfg, output_container)
        logger.info("STAGE 10 complete: campaign Zarr (%.1fs)", time.time() - t0)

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
        description="Batch process Saildrone TPOS 2023 echodata campaign",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )

    # Mode shortcuts
    parser.add_argument(
        "--local-test", action="store_true",
        help="Quick local test (2 days, 4 workers, no PMTiles)",
    )
    parser.add_argument(
        "--from-env", action="store_true",
        help="Load config from environment variables",
    )

    # Data source
    parser.add_argument("--cruise-id", default="SD_TPOS2023_v03")
    parser.add_argument("--source-container", default="processed")
    parser.add_argument("--output-container", default="")
    parser.add_argument("--gps-data-file", help="Path to exported GPS JSON")
    parser.add_argument("--file-list", help="Path to pre-generated file list JSON (from generate_file_list.py)")

    # Date range
    parser.add_argument("--start-date", help="Start date (YYYY-MM-DD)")
    parser.add_argument("--end-date", help="End date (YYYY-MM-DD)")

    # Dask
    parser.add_argument("--scheduler", help="Dask scheduler address (tcp://...)")
    parser.add_argument("--n-workers", type=int, default=4)
    parser.add_argument("--memory-limit", default="12GB")
    parser.add_argument("--batch-size", type=int, default=6)

    # Processing toggles
    parser.add_argument("--skip-denoising", action="store_true")
    parser.add_argument("--skip-echograms", action="store_true")
    parser.add_argument("--skip-pmtiles", action="store_true")
    parser.add_argument("--skip-nasc", action="store_true")
    parser.add_argument("--skip-mvbs", action="store_true")
    parser.add_argument("--skip-seabed-mask", action="store_true")
    parser.add_argument("--save-netcdf", action="store_true", help="Save all products as NetCDF")
    parser.add_argument("--save-nasc-netcdf", action="store_true", help="Save NASC as NetCDF")
    parser.add_argument("--save-mvbs-netcdf", action="store_true", help="Save MVBS as NetCDF")
    parser.add_argument("--per-file-netcdf", action="store_true", help="Export per-file NetCDF in Stage 2")
    parser.add_argument("--per-file-echograms", action="store_true", help="Generate per-file echograms in Stage 2")
    parser.add_argument("--build-campaign-zarr", action="store_true", default=True)
    parser.add_argument("--build-campaign-sv-zarr", action="store_true")

    # Denoise config file
    parser.add_argument(
        "--denoise-config",
        help="TOML file with denoise parameters (loads EchodataConfig.from_toml)",
    )

    # MVBS/NASC params
    parser.add_argument("--mvbs-range-bin", default="1m")
    parser.add_argument("--mvbs-ping-time-bin", default="10s")
    parser.add_argument("--nasc-range-bin", default="10m")
    parser.add_argument("--nasc-dist-bin", default="0.5nmi")

    # Azure VM
    parser.add_argument("--auto-deallocate", action="store_true")
    parser.add_argument("--vm-name", default="oceanstream-batch-vm")

    # Output
    parser.add_argument("--output-dir", default="/tmp/oceanstream/batch_output")
    parser.add_argument("--colormap", default="ocean_r")

    args = parser.parse_args()

    # Build config
    if args.local_test:
        cfg = PipelineConfig.for_local_test()
        if args.start_date:
            cfg.start_date = datetime.fromisoformat(args.start_date)
        if args.end_date:
            cfg.end_date = datetime.fromisoformat(args.end_date)
        cfg.file_list_file = getattr(args, 'file_list', None)
        cfg.output_container = args.output_container or cfg.output_container
        cfg.save_to_netcdf = args.save_netcdf
        cfg.save_nasc_to_netcdf = args.save_nasc_netcdf or cfg.save_nasc_to_netcdf
        cfg.save_mvbs_to_netcdf = args.save_mvbs_netcdf or cfg.save_mvbs_to_netcdf
        cfg.per_file_netcdf = args.per_file_netcdf or cfg.per_file_netcdf
        cfg.per_file_echograms = args.per_file_echograms or cfg.per_file_echograms
        cfg.skip_denoising = args.skip_denoising
        cfg.skip_echograms = args.skip_echograms
        cfg.skip_pmtiles = args.skip_pmtiles
        cfg.skip_nasc = args.skip_nasc
        cfg.skip_mvbs = args.skip_mvbs
        cfg.colormap = args.colormap
        return cfg

    if args.from_env:
        cfg = PipelineConfig.from_env()
    else:
        cfg = PipelineConfig()

    # Override from CLI args
    cfg.cruise_id = args.cruise_id
    cfg.source_container = args.source_container
    cfg.output_container = args.output_container
    cfg.gps_data_file = args.gps_data_file
    cfg.file_list_file = getattr(args, 'file_list', None)
    cfg.colormap = args.colormap
    cfg.local_output_dir = Path(args.output_dir)
    cfg.batch_size = args.batch_size

    if args.start_date:
        cfg.start_date = datetime.fromisoformat(args.start_date)
    if args.end_date:
        cfg.end_date = datetime.fromisoformat(args.end_date)

    # Dask
    cfg.dask.scheduler_address = args.scheduler
    cfg.dask.n_workers = args.n_workers
    cfg.dask.memory_limit = args.memory_limit

    # Processing toggles
    cfg.skip_denoising = args.skip_denoising
    cfg.skip_echograms = args.skip_echograms
    cfg.skip_pmtiles = args.skip_pmtiles
    cfg.skip_nasc = args.skip_nasc
    cfg.skip_mvbs = args.skip_mvbs
    cfg.apply_seabed_mask = not args.skip_seabed_mask
    cfg.save_to_netcdf = args.save_netcdf
    cfg.save_nasc_to_netcdf = args.save_nasc_netcdf
    cfg.save_mvbs_to_netcdf = args.save_mvbs_netcdf
    cfg.per_file_netcdf = args.per_file_netcdf
    cfg.per_file_echograms = args.per_file_echograms
    cfg.build_campaign_zarr = args.build_campaign_zarr
    cfg.build_campaign_sv_zarr = args.build_campaign_sv_zarr

    # MVBS / NASC
    cfg.mvbs.range_bin = args.mvbs_range_bin
    cfg.mvbs.ping_time_bin = args.mvbs_ping_time_bin
    cfg.nasc.range_bin = args.nasc_range_bin
    cfg.nasc.dist_bin = args.nasc_dist_bin

    # Denoise config from TOML
    if args.denoise_config:
        from oceanstream.echodata.config import EchodataConfig

        echo_cfg = EchodataConfig.from_toml(Path(args.denoise_config))
        # Replace denoise params from the TOML-loaded config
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
        )

    # Azure VM
    cfg.azure_vm.auto_deallocate = args.auto_deallocate
    cfg.azure_vm.vm_name = args.vm_name

    return cfg


def main():
    cfg = parse_args()

    logger.info("=" * 70)
    logger.info("Saildrone TPOS 2023 Batch Processing Pipeline")
    logger.info("=" * 70)
    logger.info("Cruise: %s", cfg.cruise_id)
    logger.info("Source: %s", cfg.source_container)
    logger.info("Date range: %s → %s", cfg.start_date, cfg.end_date)
    logger.info("Dask: %d workers, %s each", cfg.dask.n_workers, cfg.dask.memory_limit)
    logger.info("Denoise: %s", "enabled" if not cfg.skip_denoising else "disabled")
    logger.info("=" * 70)

    try:
        run_pipeline(cfg)
    except KeyboardInterrupt:
        logger.info("Pipeline interrupted by user")
    except Exception:
        logger.exception("Pipeline failed with error")
        raise
    finally:
        if cfg.azure_vm.auto_deallocate:
            from infra import deallocate_vm
            logger.info("Auto-deallocating VM...")
            try:
                deallocate_vm(cfg.azure_vm)
            except Exception as e:
                logger.warning("VM deallocation failed: %s", e)


if __name__ == "__main__":
    main()
