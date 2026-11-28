"""
Seabed detection algorithms for echosounder data.

This module provides multiple algorithms for detecting seabed echoes:
- maxSv: Finds strongest echo within depth gate, searches upward for edge
- deltaSv: Finds first large Sv gradient (rapid change = seabed surface)
- ariza: Morphological approach using erosion/dilation - robust for automation

All algorithms operate on xarray Datasets with Sv data and return a
SeabedDetectionResult containing the seabed line (depth per ping) and
diagnostic information.

References:
    - echopy library: https://github.com/open-ocean-sounding/echopy
    - De Robertis & Higginbottom (2007), ICES Journal of Marine Science
"""

from __future__ import annotations

import logging
import re
import warnings
from dataclasses import dataclass
from typing import Literal, Optional

import numpy as np
import xarray as xr
from scipy.ndimage import median_filter, binary_erosion, binary_dilation
from scipy.signal import savgol_filter

logger = logging.getLogger(__name__)


@dataclass
class SeabedDetectionResult:
    """Result of seabed detection containing the seabed line and diagnostics.
    
    Attributes:
        seabed_depth: DataArray with seabed depth (m) per ping. NaN = no seabed.
        seabed_index: DataArray with range sample index per ping.
        method: Algorithm used for detection.
        channel: Channel used for detection.
        pings_detected: Number of pings where seabed was detected.
        pings_total: Total number of pings.
        detection_rate: Fraction of pings with detected seabed.
        params: Parameters used for detection.
        edge_depth: Per-ping depth of the seabed echo's leading edge before any
            smoothing (NaN = none), from the composite detector's ``edge`` pick.
    """
    seabed_depth: xr.DataArray
    seabed_index: xr.DataArray
    method: str
    channel: str
    pings_detected: int
    pings_total: int
    detection_rate: float
    params: dict
    edge_depth: Optional[xr.DataArray] = None


def _select_channel(
    ds: xr.Dataset, channel: Optional[str] = None
) -> tuple[xr.Dataset, str]:
    """Select a single channel from a multi-channel dataset.

    Args:
        ds: Dataset, possibly with a ``channel`` dimension.
        channel: Channel label to select.  If *None*, the first channel is
            used (typically 38 kHz for seabed work).

    Returns:
        Tuple of (single-channel Dataset, channel label string).
    """
    if "channel" not in ds.dims:
        return ds, channel or "single_channel"

    channels = ds.channel.values
    if channel is not None:
        if channel in channels:
            return ds.sel(channel=channel), str(channel)
        # Try partial / substring match (e.g. "38" in "WBT 742057-15 ES38-18")
        matches = [c for c in channels if channel in str(c)]
        if matches:
            sel = str(matches[0])
            return ds.sel(channel=sel), sel
        raise ValueError(
            f"Channel '{channel}' not found. Available: {list(channels)}"
        )

    # Default: first channel
    first = str(channels[0])
    return ds.sel(channel=first), first


def _get_range_array(ds: xr.Dataset) -> tuple[xr.DataArray, str]:
    """Get the range array and dimension name from a dataset.
    
    Args:
        ds: Dataset with Sv data.
        
    Returns:
        Tuple of (range_array, range_dim_name).
    """
    # Check common range variable names
    if "echo_range" in ds.data_vars:
        range_arr = ds["echo_range"]
    elif "echo_range" in ds.coords:
        range_arr = ds.coords["echo_range"]
    elif "range" in ds.coords:
        range_arr = ds.coords["range"]
    elif "depth" in ds.coords:
        range_arr = ds.coords["depth"]
    else:
        raise ValueError("No range coordinate found (echo_range, range, or depth)")
    
    # Determine range dimension
    if "range_sample" in ds.dims:
        range_dim = "range_sample"
    elif "depth" in ds.dims:
        range_dim = "depth"
    else:
        # Try to infer from range array dimensions
        for dim in range_arr.dims:
            if dim not in ["ping_time", "channel"]:
                range_dim = str(dim)
                break
        else:
            raise ValueError("Cannot determine range dimension")
    
    return range_arr, range_dim


def _get_sv_2d(ds: xr.Dataset, channel: Optional[str] = None) -> tuple[np.ndarray, np.ndarray, str]:
    """Extract 2D Sv array and range for a single channel.
    
    Args:
        ds: Dataset with Sv data.
        channel: Channel to extract. If None, uses first/only channel.
        
    Returns:
        Tuple of (Sv_2d, range_1d, channel_label).
    """
    Sv = ds["Sv"]
    range_arr, range_dim = _get_range_array(ds)
    
    # Handle channel selection
    if "channel" in Sv.dims:
        if channel is not None:
            # Find matching channel
            channels = Sv.channel.values
            if channel in channels:
                Sv = Sv.sel(channel=channel)
            else:
                # Try partial match (e.g., "38" in "WBT 742057-15 ES38-18")
                matches = [c for c in channels if channel in str(c)]
                if matches:
                    Sv = Sv.sel(channel=matches[0])
                    channel = str(matches[0])
                else:
                    raise ValueError(f"Channel '{channel}' not found. Available: {list(channels)}")
        else:
            # Use first channel (typically 38 kHz for seabed)
            Sv = Sv.isel(channel=0)
            channel = str(Sv.channel.values) if "channel" in Sv.coords else "channel_0"
    else:
        channel = channel or "single_channel"
    
    # Get range array for this channel
    if "channel" in range_arr.dims:
        if channel in range_arr.channel.values:
            range_1d = range_arr.sel(channel=channel)
        else:
            range_1d = range_arr.isel(channel=0)
    else:
        range_1d = range_arr
    
    # A 1D range axis from the ping that recorded furthest. The recorded range can change
    # during a day (EK80 auto range), and the first ping's NaN past its own range used to cut
    # every ping short: on FKt260112 2026-01-22 the first ping reached 602 m, the others
    # 1360-1500 m, and the seabed at 1040-1160 m was never searched.
    if range_1d.ndim > 1:
        other = [d for d in range_1d.dims if d != "ping_time"]
        counts = np.isfinite(range_1d).sum(dim=other).values
        range_1d = range_1d.isel(ping_time=int(np.argmax(counts)))
    
    # Compute arrays
    Sv_2d = Sv.values
    if Sv_2d.ndim == 1:
        raise ValueError("Sv must be at least 2D (ping_time x range_sample)")
    
    range_1d = range_1d.values
    
    # Ensure (ping_time, range_sample) order
    if "ping_time" in Sv.dims:
        ping_idx = list(Sv.dims).index("ping_time")
        if ping_idx != 0:
            Sv_2d = np.moveaxis(Sv_2d, ping_idx, 0)
    
    return Sv_2d, range_1d, channel


def detect_seabed_maxSv(
    ds: xr.Dataset,
    channel: Optional[str] = None,
    r0: float = 10,
    r1: float = 1000,
    roff: float = 0,
    thr: tuple[float, float] = (-40, -60),
    median_kernel: tuple[int, int] = (3, 3),
) -> SeabedDetectionResult:
    """Detect seabed using maximum Sv method.
    
    Finds the sample with strongest Sv within the depth gate. Then searches
    upward until Sv falls below a secondary threshold, where the seabed
    surface is set. Robust for strong, consistent seabed echoes.
    
    Args:
        ds: Dataset with Sv data.
        channel: Channel to use (default: first, typically 38 kHz).
        r0: Minimum search range (m).
        r1: Maximum search range (m).
        roff: Range offset to apply to detected seabed (m).
        thr: Tuple of (primary, secondary) Sv thresholds (dB).
            Primary: minimum Sv for initial detection.
            Secondary: Sv floor for upward search.
        median_kernel: Kernel size for median filtering (pings, samples).
        
    Returns:
        SeabedDetectionResult with seabed line and diagnostics.
        
    References:
        echopy.processing.mask_seabed.maxSv
    """
    # Extract 2D arrays
    Sv_2d, range_1d, ch_label = _get_sv_2d(ds, channel)
    n_pings, n_samples = Sv_2d.shape
    
    # Apply median filter to reduce noise
    Sv_filt = median_filter(Sv_2d, size=median_kernel)
    
    # Get range indices for search gate
    i0 = np.nanargmin(np.abs(range_1d - r0))
    i1 = np.nanargmin(np.abs(range_1d - r1)) + 1
    i1 = min(i1, n_samples)
    
    # Get offset as number of samples
    roff_samples = np.nanargmin(np.abs(range_1d - roff)) if roff > 0 else 0
    
    # Initialize output arrays
    seabed_idx = np.zeros(n_pings, dtype=np.int32)
    
    # For each ping, find max Sv in gate
    Sv_gate = Sv_filt[:, i0:i1]
    
    # Handle all-NaN pings
    valid_pings = ~np.isnan(Sv_gate).all(axis=1)
    
    # Get indices of max Sv within gate
    with np.errstate(invalid='ignore'):
        max_idx_in_gate = np.nanargmax(Sv_gate, axis=1)
    max_idx = max_idx_in_gate + i0
    
    # Get max Sv values
    max_sv = np.array([Sv_filt[p, max_idx[p]] if valid_pings[p] else np.nan 
                       for p in range(n_pings)])
    
    # Reject pings where max Sv is below primary threshold
    detected = valid_pings & (max_sv >= thr[0])
    
    # For detected pings, search upward until below secondary threshold
    for p in range(n_pings):
        if not detected[p]:
            continue
            
        i = max_idx[p]
        
        # Search upward, checking 5-sample mean
        while i >= 5:
            window = Sv_filt[p, max(0, i-5):i]
            if np.isnan(window).all():
                break
            mean_sv = 10 * np.log10(np.nanmean(10 ** (window / 10)))
            if mean_sv < thr[1]:
                break
            i -= 1
        
        # Apply offset and store
        i = max(0, i - roff_samples)
        seabed_idx[p] = i
    
    # Mark non-detected pings
    seabed_idx[~detected] = -1
    
    # Convert to depth
    seabed_depth = np.where(detected, range_1d[np.clip(seabed_idx, 0, n_samples-1)], np.nan)
    
    # Get ping times
    ping_times = ds.ping_time.values if "ping_time" in ds.coords else np.arange(n_pings)
    
    # Create DataArrays
    depth_da = xr.DataArray(
        seabed_depth,
        dims=["ping_time"],
        coords={"ping_time": ping_times},
        name="seabed_depth",
        attrs={"units": "m", "long_name": "Seabed depth"}
    )
    
    idx_da = xr.DataArray(
        seabed_idx,
        dims=["ping_time"],
        coords={"ping_time": ping_times},
        name="seabed_index"
    )
    
    n_detected = int(detected.sum())
    
    return SeabedDetectionResult(
        seabed_depth=depth_da,
        seabed_index=idx_da,
        method="maxSv",
        channel=ch_label,
        pings_detected=n_detected,
        pings_total=n_pings,
        detection_rate=n_detected / n_pings if n_pings > 0 else 0.0,
        params={"r0": r0, "r1": r1, "roff": roff, "thr": thr, "median_kernel": median_kernel}
    )


def detect_seabed_deltaSv(
    ds: xr.Dataset,
    channel: Optional[str] = None,
    r0: float = 10,
    r1: float = 1000,
    roff: float = 0,
    thr: float = 20,
    median_kernel: tuple[int, int] = (3, 3),
) -> SeabedDetectionResult:
    """Detect seabed using delta Sv (gradient) method.
    
    Examines the Sv difference over a moving window along each ping.
    Returns the range of the first value that exceeds a threshold,
    indicating a sharp transition (seabed surface).
    
    Args:
        ds: Dataset with Sv data.
        channel: Channel to use (default: first, typically 38 kHz).
        r0: Minimum search range (m).
        r1: Maximum search range (m).
        roff: Range offset to apply to detected seabed (m).
        thr: Threshold for Sv difference (dB). Higher = stricter.
        median_kernel: Kernel size for median filtering.
        
    Returns:
        SeabedDetectionResult with seabed line and diagnostics.
        
    References:
        echopy.processing.mask_seabed.deltaSv
    """
    # Extract 2D arrays
    Sv_2d, range_1d, ch_label = _get_sv_2d(ds, channel)
    n_pings, n_samples = Sv_2d.shape
    
    # Apply median filter
    Sv_filt = median_filter(Sv_2d, size=median_kernel)
    
    # Compute Sv difference along range
    Sv_diff = np.diff(Sv_filt, axis=1)
    # Pad to maintain shape
    Sv_diff = np.concatenate([np.full((n_pings, 1), np.nan), Sv_diff], axis=1)
    
    # Get range indices
    i0 = np.nanargmin(np.abs(range_1d - r0))
    i1 = np.nanargmin(np.abs(range_1d - r1)) + 1
    i1 = min(i1, n_samples)
    
    roff_samples = np.nanargmin(np.abs(range_1d - roff)) if roff > 0 else 0
    
    # Initialize output
    seabed_idx = np.full(n_pings, -1, dtype=np.int32)
    
    # For each ping, find first sample where diff exceeds threshold
    for p in range(n_pings):
        diff_slice = Sv_diff[p, i0:i1]
        
        # Find first index above threshold
        above_thr = np.where(diff_slice > thr)[0]
        
        if len(above_thr) > 0:
            idx = above_thr[0] + i0
            idx = max(0, idx - roff_samples)
            seabed_idx[p] = idx
    
    # Convert to depth
    detected = seabed_idx >= 0
    seabed_depth = np.where(detected, range_1d[np.clip(seabed_idx, 0, n_samples-1)], np.nan)
    
    # Get ping times
    ping_times = ds.ping_time.values if "ping_time" in ds.coords else np.arange(n_pings)
    
    # Create DataArrays
    depth_da = xr.DataArray(
        seabed_depth,
        dims=["ping_time"],
        coords={"ping_time": ping_times},
        name="seabed_depth",
        attrs={"units": "m", "long_name": "Seabed depth"}
    )
    
    idx_da = xr.DataArray(
        seabed_idx,
        dims=["ping_time"],
        coords={"ping_time": ping_times},
        name="seabed_index"
    )
    
    n_detected = int(detected.sum())
    
    return SeabedDetectionResult(
        seabed_depth=depth_da,
        seabed_index=idx_da,
        method="deltaSv",
        channel=ch_label,
        pings_detected=n_detected,
        pings_total=n_pings,
        detection_rate=n_detected / n_pings if n_pings > 0 else 0.0,
        params={"r0": r0, "r1": r1, "roff": roff, "thr": thr, "median_kernel": median_kernel}
    )


def detect_seabed_ariza(
    ds: xr.Dataset,
    channel: Optional[str] = None,
    r0: float = 10,
    r1: float = 1000,
    roff: float = 0,
    thr: float = -40,
    erosion_cycles: int = 1,
    erosion_kernel: tuple[int, int] = (3, 3),
    dilation_cycles: int = 3,
    dilation_kernel: tuple[int, int] = (3, 7),
    median_kernel: tuple[int, int] = (3, 3),
    smoothing: bool = True,
    smooth_window: int = 11,
) -> SeabedDetectionResult:
    """Detect seabed using Ariza's morphological method.
    
    Uses erosion to remove noise/spikes and dilation to fill gaps.
    More robust for automated processing than threshold-only methods.
    Recommended for pelagic surveys and unsupervised processing.
    
    Args:
        ds: Dataset with Sv data.
        channel: Channel to use (default: first).
        r0: Minimum search range (m).
        r1: Maximum search range (m).
        roff: Range offset below seabed (m).
        thr: Sv threshold above which seabed may occur (dB).
        erosion_cycles: Number of erosion iterations.
        erosion_kernel: Kernel size for erosion (range, ping).
        dilation_cycles: Number of dilation iterations.
        dilation_kernel: Kernel size for dilation (range, ping).
        median_kernel: Kernel size for pre-filtering.
        smoothing: Apply Savitzky-Golay smoothing to output.
        smooth_window: Window size for smoothing.
        
    Returns:
        SeabedDetectionResult with seabed line and diagnostics.
        
    References:
        echopy.processing.mask_seabed.ariza
        Ariza et al. (in prep) - Morphological seabed detection
    """
    # Extract 2D arrays
    Sv_2d, range_1d, ch_label = _get_sv_2d(ds, channel)
    n_pings, n_samples = Sv_2d.shape
    
    # Apply median filter
    Sv_filt = median_filter(Sv_2d, size=median_kernel)
    
    # Get range indices
    i0 = np.nanargmin(np.abs(range_1d - r0))
    i1 = np.nanargmin(np.abs(range_1d - r1)) + 1
    i1 = min(i1, n_samples)
    
    roff_samples = np.nanargmin(np.abs(range_1d - roff)) if roff > 0 else 0
    
    # Check if anything above threshold in search range
    Sv_search = Sv_filt[:, i0:i1].copy()
    if not (Sv_search > thr).any():
        # No seabed detected
        ping_times = ds.ping_time.values if "ping_time" in ds.coords else np.arange(n_pings)
        empty_depth = xr.DataArray(
            np.full(n_pings, np.nan),
            dims=["ping_time"],
            coords={"ping_time": ping_times},
            name="seabed_depth"
        )
        empty_idx = xr.DataArray(
            np.full(n_pings, -1, dtype=np.int32),
            dims=["ping_time"],
            coords={"ping_time": ping_times},
            name="seabed_index"
        )
        return SeabedDetectionResult(
            seabed_depth=empty_depth,
            seabed_index=empty_idx,
            method="ariza",
            channel=ch_label,
            pings_detected=0,
            pings_total=n_pings,
            detection_rate=0.0,
            params={"r0": r0, "r1": r1, "roff": roff, "thr": thr,
                    "erosion_cycles": erosion_cycles, "dilation_cycles": dilation_cycles}
        )
    
    # Create binary mask of potential seabed (Sv > threshold)
    # Replace values below threshold with very low value for morphology
    Sv_work = Sv_filt.copy()
    Sv_work[:, :i0] = -999
    Sv_work[:, i1:] = -999
    
    seabed = Sv_work.copy()
    seabed[seabed < thr] = -999
    
    # Run erosion cycles to remove noise/spikes
    erosion_struct = np.ones(erosion_kernel, dtype=bool)
    for _ in range(erosion_cycles):
        seabed_mask = seabed > -999
        seabed_mask = binary_erosion(seabed_mask, structure=erosion_struct)
        seabed[~seabed_mask] = -999
    
    # Run dilation cycles to fill gaps
    dilation_struct = np.ones(dilation_kernel, dtype=bool)
    for _ in range(dilation_cycles):
        seabed_mask = seabed > -999
        seabed_mask = binary_dilation(seabed_mask, structure=dilation_struct)
        seabed[seabed_mask & (Sv_work > -999)] = Sv_work[seabed_mask & (Sv_work > -999)]
    
    # Final mask
    mask = seabed > -999
    
    # Extract seabed line as first True value per ping
    seabed_idx = np.full(n_pings, -1, dtype=np.int32)
    
    for p in range(n_pings):
        ping_mask = mask[p, :]
        if ping_mask.any():
            idx = np.argmax(ping_mask)  # First True
            idx = max(0, idx - roff_samples)
            seabed_idx[p] = idx
    
    # Apply Savitzky-Golay smoothing if enabled
    if smoothing and (seabed_idx >= 0).sum() > smooth_window:
        valid = seabed_idx >= 0
        if valid.sum() >= smooth_window:
            # Interpolate gaps for smoothing
            idx_smooth = seabed_idx.astype(float).copy()
            idx_smooth[~valid] = np.nan
            
            # Savgol on valid segments
            valid_idx = np.where(valid)[0]
            if len(valid_idx) >= smooth_window:
                window = min(smooth_window, len(valid_idx))
                if window % 2 == 0:
                    window -= 1
                if window >= 3:
                    idx_smooth[valid] = savgol_filter(
                        seabed_idx[valid].astype(float), 
                        window, 
                        polyorder=1
                    )
                    seabed_idx[valid] = np.clip(idx_smooth[valid].astype(int), 0, n_samples-1)
    
    # Convert to depth
    detected = seabed_idx >= 0
    seabed_depth = np.where(detected, range_1d[np.clip(seabed_idx, 0, n_samples-1)], np.nan)
    
    # Get ping times
    ping_times = ds.ping_time.values if "ping_time" in ds.coords else np.arange(n_pings)
    
    # Create DataArrays
    depth_da = xr.DataArray(
        seabed_depth,
        dims=["ping_time"],
        coords={"ping_time": ping_times},
        name="seabed_depth",
        attrs={"units": "m", "long_name": "Seabed depth"}
    )
    
    idx_da = xr.DataArray(
        seabed_idx,
        dims=["ping_time"],
        coords={"ping_time": ping_times},
        name="seabed_index"
    )
    
    n_detected = int(detected.sum())
    
    return SeabedDetectionResult(
        seabed_depth=depth_da,
        seabed_index=idx_da,
        method="ariza",
        channel=ch_label,
        pings_detected=n_detected,
        pings_total=n_pings,
        detection_rate=n_detected / n_pings if n_pings > 0 else 0.0,
        params={"r0": r0, "r1": r1, "roff": roff, "thr": thr,
                "erosion_cycles": erosion_cycles, "erosion_kernel": erosion_kernel,
                "dilation_cycles": dilation_cycles, "dilation_kernel": dilation_kernel,
                "smoothing": smoothing, "smooth_window": smooth_window}
    )


def _leading_edge(
    sv: np.ndarray,
    cand: np.ndarray,
    thr: np.ndarray,
    top: int = 0,
    strong: Optional[float] = None,
    range_1d: Optional[np.ndarray] = None,
    below_frac: float = 0.5,
) -> np.ndarray:
    """Per ping, the sample where the seabed echo starts, or -1 with no candidate.

    Starts at the ping's strongest candidate — the seabed echo itself rather
    than its tail — and steps up while Sv stays above the ping's threshold.
    A NaN sample ends the step, as a sample below the threshold does.

    With *strong*, a ping holding a candidate of at least *strong* dB starts at the
    strongest sample of the shallowest such candidate's run instead: an echo no fish
    school makes (see :func:`_echo_top`), so the seabed, even where something deeper is
    stronger. On EX2501 2024-11-10 to 11-12 the ship recorded to about 5 km over banks at
    290-670 m, and at 4-5 km the range-compensated noise read -10 to -22 dB in denoised
    Sv, as strong as the seabed: the strongest candidate lay in the noise on most pings,
    the line stood on 27 % of them, and the seabed under the rest was integrated as
    water column (up to 2.1 million m2 nmi-2 in a 0.5 nmi bin).

    That run must be an echo that ends: the ping must record *below_frac* of its range
    further (*range_1d*, else sample indices), and nothing there below the run may be
    stronger than its peak. Where the noise itself rises past *strong* on its way to the
    end of a long range, the first such candidate is the noise, not an echo, and the ping
    keeps the strongest candidate: over 4.4-5.5 km of water on EX2402, EX2404, EX2503 and
    EX2506 the first -25 dB candidate lay 1-2.6 km above the seabed (GEBCO), where the
    noise crossed -25 dB within the last 700 m of a 4 km range. It only ever moves the
    start up: where the strongest candidate is shallower, it stays (on SE2204 2022-06-18
    a gap of removed impulse noise inside the seabed echo held the strongest candidate,
    and the first -25 dB run below the gap stepped up only to the gap, 9 m into the echo).

    The step stays below *top*, the start of the search gate. A candidate whose
    echo stays above the threshold all the way up to *top* is the surface layer or
    the transmit pulse's ring-down, not a seabed, and gets -1: on SE2204 and
    FKt260415 such steps drew a seabed 2-8 m below the transducers and masked the
    whole water column.
    """
    n_samples = sv.shape[1]
    cols = np.arange(n_samples)[np.newaxis, :]
    if top > 0:
        # Drop the candidates of the run that reaches down from the gate's top.
        quiet = ~(sv > thr[:, np.newaxis]) & (cols >= top)
        first_quiet = np.where(quiet.any(axis=1), np.argmax(quiet, axis=1), n_samples)
        cand = cand & (cols >= first_quiet[:, np.newaxis])
    has = cand.any(axis=1)
    peak = np.argmax(np.where(cand, sv, -np.inf), axis=1)
    if strong is not None:
        rng = np.arange(n_samples, dtype=float) if range_1d is None else np.asarray(range_1d, float)
        # In blocks of pings: each step holds a few full-size temporaries.
        for a in range(0, sv.shape[0], 2048):
            rows = slice(a, a + 2048)
            c, v = cand[rows], sv[rows]
            hit = c & (v >= strong)
            hits = hit.any(axis=1)
            if not hits.any():
                continue
            first = np.argmax(hit, axis=1)[:, np.newaxis]
            gap = ~c & (cols > first)
            end = np.where(gap.any(axis=1), np.argmax(gap, axis=1), n_samples)[:, np.newaxis]
            finite = np.isfinite(v)
            run = (cols >= first) & (cols < end) & finite
            run_peak = np.argmax(np.where(run, v, -np.inf), axis=1)
            peak_sv = v[np.arange(v.shape[0]), run_peak]
            reach = (1.0 + below_frac) * rng[first[:, 0]]
            after = (cols >= end) & (rng[np.newaxis, :] <= reach[:, np.newaxis]) & finite
            after_max = np.max(np.where(after, v, -np.inf), axis=1)
            last = n_samples - 1 - np.argmax(finite[:, ::-1], axis=1)
            ends = (reach <= rng[last]) & after.any(axis=1) & (peak_sv >= after_max)
            peak[rows] = np.where(hits & ends & (run_peak < peak[rows]), run_peak, peak[rows])
    below = ~(sv > thr[:, np.newaxis]) & (cols < peak[:, np.newaxis]) & (cols >= top)
    last_below = n_samples - 1 - np.argmax(below[:, ::-1], axis=1)
    edge = np.where(below.any(axis=1), last_below + 1, -1 if top > 0 else 0)
    return np.where(has, edge, -1)


def _running_median_line(idx: np.ndarray, window: int) -> np.ndarray:
    """Smooth a per-ping sample index (NaN = none) with a centred running median.

    Gaps longer than the window are interpolated from either side. With no
    index anywhere the line stays all NaN: there is no seabed.
    """
    import pandas as pd

    rolling = pd.Series(idx).rolling(window, center=True, min_periods=1)
    smooth = rolling.median().to_numpy(copy=True)
    missing = np.isnan(smooth)
    if missing.any() and not missing.all():
        smooth[missing] = np.interp(
            np.flatnonzero(missing), np.flatnonzero(~missing), smooth[~missing]
        )
    return np.floor(smooth)


def detect_seabed_composite(
    ds: xr.Dataset,
    channel: Optional[str] = None,
    r0: float = 10,
    r1: float = 1000,
    thr_dB: float = -40.0,
    fixed_percentile: float = 75.0,
    delta_db: float = 3.0,
    erosion_kernel: tuple[int, int] = (1, 3),
    dilation_kernel: tuple[int, int] = (3, 5),
    use_adaptive_thresholding: bool = False,
    adaptive_window_pings: int = 10,
    adaptive_std_multiplier: float = 1.0,
    continuity_window: int = 5,
    continuity_min_pings: int = 2,
    savgol_window: int = 31,
    savgol_polyorder: int = 1,
    max_index_jump: int = 5,
    pick: Literal["deepest", "edge"] = "deepest",
    strong_sv: Optional[float] = -25.0,
) -> SeabedDetectionResult:
    """Detect seabed using a robust 11-step composite algorithm.

    Ported from legacy ``compute_seabed_line`` in
    ``_echodata-legacy-code/saildrone-echodata-processing/process/seabed.py``.

    The algorithm:
        1. Select channel (default: first / 38 kHz).
        2. 3×3 median filter to remove isolated spikes.
        3. Define vertical depth gate [r0, r1].
        4. Compute per-ping threshold – either fixed-percentile dynamic
           threshold or adaptive rolling-median threshold.
        5. Enforce a static floor (``thr_dB``).
        6. Build candidate mask (Sv > threshold AND inside gate).
        7. Morphological erosion → dilation with empty-ping revert.
        8. Continuity check (≥ ``continuity_min_pings`` in a rolling window).
        9. Pick the deepest candidate per ping.
        10. Fallback for pings with no surviving candidates.
        11. Savitzky-Golay smoothing with jump removal & NaN interpolation.

    This method is the most robust for automated seabed detection on
    Saildrone EK80 data.

    Args:
        ds: Dataset with ``Sv`` variable and ``echo_range`` / depth coordinates.
        channel: Channel to use (default: first channel, typically 38 kHz).
        r0: Minimum search range in metres.
        r1: Maximum search range in metres.
        thr_dB: Static Sv floor threshold (dB).
        fixed_percentile: Percentile for dynamic threshold (0-100).
        delta_db: Offset subtracted from percentile threshold.
        erosion_kernel: (range, ping) kernel for binary erosion.
        dilation_kernel: (range, ping) kernel for binary dilation.
        use_adaptive_thresholding: Use rolling median/std instead of percentile.
        adaptive_window_pings: Window for rolling adaptive threshold.
        adaptive_std_multiplier: Multiplier for adaptive std threshold.
        continuity_window: Rolling window length for continuity check.
        continuity_min_pings: Minimum pings with candidates in window.
        savgol_window: Savitzky-Golay smoothing window (will be clamped to N).
        savgol_polyorder: Polynomial order for Savitzky-Golay.
        max_index_jump: Maximum allowed single-ping jump in smoothed indices.
        pick: Which part of the seabed echo the line follows.
            ``"deepest"`` (the legacy behaviour) takes the deepest candidate,
            which lies in the echo's tail: metres below the seabed, and moving
            with the tail's length from ping to ping. ``"edge"`` takes the
            leading edge — from each ping's strongest candidate it steps up
            while Sv stays above the threshold — so the line is the seabed
            surface, and smooths it with a running median of
            ``savgol_window`` pings, which drops a short excursion where a
            moving average would spread it into a ramp.
        strong_sv: With ``pick="edge"``, a ping whose candidates reach this Sv
            starts its leading edge from the shallowest of them rather than the
            strongest, which can lie in range-compensated noise far below the
            seabed, provided that echo ends before the noise rises past it (see
            :func:`_leading_edge`). ``None`` always starts from the strongest.

    Returns:
        SeabedDetectionResult with seabed depth line and diagnostics.
    """
    if pick not in ("deepest", "edge"):
        raise ValueError(f"Unknown pick '{pick}'. Choose 'deepest' or 'edge'.")

    # ── 1. Extract 2D data for the requested channel ────────────────────
    Sv_2d, range_1d, ch_label = _get_sv_2d(ds, channel)
    n_pings, n_samples = Sv_2d.shape

    # ── 2. Median filter to remove isolated spikes ──────────────────────
    Sv_filt = median_filter(Sv_2d, size=(3, 3))

    # ── 3. Depth gate indices ───────────────────────────────────────────
    i0 = int(np.nanargmin(np.abs(range_1d - r0)))
    i1 = min(int(np.nanargmin(np.abs(range_1d - r1))) + 1, n_samples)

    gate = np.zeros((n_pings, n_samples), dtype=bool)
    gate[:, i0:i1] = True

    # ── 4. Compute per-ping threshold ───────────────────────────────────
    Sv_gate = np.where(gate, Sv_filt, np.nan)

    if use_adaptive_thresholding:
        # Rolling median/std over pings on full array
        from scipy.ndimage import uniform_filter1d
        half = adaptive_window_pings // 2
        # Compute per-ping median of gated region
        with np.errstate(invalid="ignore"):
            ping_medians = np.nanmedian(Sv_gate, axis=1)
            ping_stds = np.nanstd(Sv_gate, axis=1)
        # Smooth with running mean as proxy for rolling
        ping_medians = uniform_filter1d(
            np.nan_to_num(ping_medians, nan=-999), size=adaptive_window_pings
        )
        ping_stds = uniform_filter1d(
            np.nan_to_num(ping_stds, nan=0), size=adaptive_window_pings
        )
        thr_per_ping = ping_medians - adaptive_std_multiplier * ping_stds
    else:
        # Fixed-percentile dynamic threshold
        with np.errstate(invalid="ignore"):
            perc = np.nanpercentile(Sv_gate, fixed_percentile, axis=1)
        thr_per_ping = perc - delta_db

    # ── 5. Enforce static floor ─────────────────────────────────────────
    thr_per_ping = np.clip(thr_per_ping, a_min=thr_dB, a_max=None)
    thr_2d = thr_per_ping[:, np.newaxis]  # broadcast to (n_pings, 1)

    # ── 6. Candidate mask ───────────────────────────────────────────────
    cand = (Sv_filt > thr_2d) & gate

    # ── 7. Morphological erosion → dilation, revert empty pings ─────────
    cand_pre_morph = cand.copy()

    erosion_struct = np.ones(erosion_kernel, dtype=bool)
    dilation_struct = np.ones(dilation_kernel, dtype=bool)

    cand = binary_erosion(cand, structure=erosion_struct).astype(bool)
    cand = binary_dilation(cand, structure=dilation_struct).astype(bool)

    # Revert pings wiped by morphology back to pre-morph
    empty_after = ~cand.any(axis=1)
    cand[empty_after] = cand_pre_morph[empty_after]
    # Re-clip to gate
    cand = cand & gate

    # ── 8. Continuity check ─────────────────────────────────────────────
    has_cand_per_ping = cand.any(axis=1).astype(float)  # (n_pings,)
    from scipy.ndimage import uniform_filter1d as uf1d
    rolling_sum = uf1d(has_cand_per_ping, size=continuity_window, mode="nearest")
    continuity_ok = rolling_sum >= (continuity_min_pings / continuity_window)
    # Broadcast back: only keep candidates in pings passing continuity
    cand[~continuity_ok] = False

    fallback_mask = (Sv_filt > thr_2d) & gate
    N = n_pings
    win = max(3, min(savgol_window, N if N % 2 else N - 1))

    if pick == "edge":
        # ── 9–11. Leading edge, falling back to the candidates before ───
        # morphology, then a running median. A ping with no candidate at
        # all takes its neighbours' line, not the bottom of the range.
        idx_primary = _leading_edge(Sv_filt, cand, thr_per_ping, i0, strong=strong_sv,
                                    range_1d=range_1d)
        has_primary = idx_primary >= 0
        idx_fallback = _leading_edge(Sv_filt, fallback_mask, thr_per_ping, i0, strong=strong_sv,
                                     range_1d=range_1d)
        idx = np.where(has_primary, idx_primary, idx_fallback).astype(float)
        idx[idx < 0] = np.nan
        line = _running_median_line(idx, win)
        edge_idx = np.nan_to_num(idx, nan=0).astype(np.int64)
        edge_depth = np.where(np.isnan(idx), np.nan, range_1d[edge_idx])
        no_seabed = np.isnan(line)
        idx_clean = np.clip(np.nan_to_num(line, nan=n_samples - 1), 0, n_samples - 1).astype(np.int64)
    else:
        edge_depth = None
        no_seabed = np.zeros(n_pings, dtype=bool)
        # ── 9. Pick deepest candidate per ping ──────────────────────────
        idx_primary = np.full(n_pings, -1, dtype=np.int64)
        for p in range(n_pings):
            where = np.where(cand[p])[0]
            if len(where):
                idx_primary[p] = where[-1]  # deepest

        # ── 10. Fallback: first Sv > thr2 in gate, or bottom ───────────
        idx_fallback = np.full(n_pings, n_samples - 1, dtype=np.int64)
        for p in range(n_pings):
            where = np.where(fallback_mask[p])[0]
            if len(where):
                idx_fallback[p] = where[-1]

        has_primary = idx_primary >= 0
        idx = np.where(has_primary, idx_primary, idx_fallback)

        # ── 11. Savitzky-Golay smoothing with jump removal ──────────────
        if N >= 3 and win >= 3:
            idx_float = idx.astype(float)
            idx_sm = savgol_filter(idx_float, win, polyorder=savgol_polyorder, mode="interp")

            # Remove large jumps
            jumps = np.abs(np.diff(idx_sm, prepend=idx_sm[0])) > max_index_jump
            idx_sm[jumps] = np.nan

            # Interpolate NaNs
            nan_mask = np.isnan(idx_sm)
            valid_mask = ~nan_mask
            if nan_mask.any() and valid_mask.any():
                idx_sm[nan_mask] = np.interp(
                    np.flatnonzero(nan_mask),
                    np.flatnonzero(valid_mask),
                    idx_sm[valid_mask],
                )

            idx_clean = np.clip(idx_sm.astype(int), 0, n_samples - 1)
        else:
            idx_clean = np.clip(idx, 0, n_samples - 1)

    # Convert to depth
    seabed_depth = np.where(no_seabed, np.nan, range_1d[idx_clean])

    # Build DataArrays
    ping_times = ds.ping_time.values if "ping_time" in ds.coords else np.arange(n_pings)

    depth_da = xr.DataArray(
        seabed_depth,
        dims=["ping_time"],
        coords={"ping_time": ping_times},
        name="seabed_depth",
        attrs={"units": "m", "long_name": "Seabed depth"},
    )
    idx_da = xr.DataArray(
        idx_clean,
        dims=["ping_time"],
        coords={"ping_time": ping_times},
        name="seabed_index",
    )

    # All pings get a detection in this method (fallback guarantees it)
    n_detected = int(has_primary.sum())

    return SeabedDetectionResult(
        seabed_depth=depth_da,
        seabed_index=idx_da,
        method="composite",
        channel=ch_label,
        pings_detected=n_detected,
        pings_total=n_pings,
        detection_rate=n_detected / n_pings if n_pings > 0 else 0.0,
        params={
            "r0": r0, "r1": r1, "thr_dB": thr_dB,
            "fixed_percentile": fixed_percentile, "delta_db": delta_db,
            "erosion_kernel": erosion_kernel, "dilation_kernel": dilation_kernel,
            "use_adaptive_thresholding": use_adaptive_thresholding,
            "continuity_window": continuity_window,
            "savgol_window": savgol_window,
            "pick": pick,
            "strong_sv": strong_sv if pick == "edge" else None,
        },
        edge_depth=None if edge_depth is None else xr.DataArray(
            edge_depth, dims=["ping_time"], coords={"ping_time": ping_times}, name="edge_depth"
        ),
    )


def detect_seabed(
    ds: xr.Dataset,
    method: Literal["maxSv", "deltaSv", "ariza", "composite", "blackwell"] = "ariza",
    channel: Optional[str] = None,
    r0: float = 10,
    r1: float = 1000,
    **kwargs
) -> SeabedDetectionResult:
    """Detect seabed using the specified algorithm.
    
    This is the main entry point for seabed detection. Automatically handles
    the case where no seabed is present within the search range.
    
    Args:
        ds: Dataset with Sv data.
        method: Detection algorithm to use:
            - "maxSv": Best for strong, consistent seabed echoes
            - "deltaSv": Best for sharp seabed transitions
            - "ariza": Best for automation, handles noise/gaps well
            - "composite": Most robust – 11-step pipeline with morphology,
              continuity checks, and Savitzky-Golay smoothing (recommended
              for Saildrone EK80 data)
        channel: Channel to use. If None, uses first channel (often 38 kHz).
            Lower frequencies (38 kHz) penetrate deeper, good for seabed.
        r0: Minimum search range in meters (default: 10).
        r1: Maximum search range in meters (default: 1000).
        **kwargs: Additional parameters passed to the specific algorithm.
        
    Returns:
        SeabedDetectionResult with:
            - seabed_depth: DataArray with depth (m) per ping, NaN if not detected
            - seabed_index: DataArray with range sample index
            - method: Algorithm used
            - channel: Channel used
            - pings_detected: Number of pings with detected seabed
            - detection_rate: Fraction of pings with seabed
            - params: Parameters used
            
    Examples:
        >>> # Basic usage
        >>> result = detect_seabed(sv_dataset)
        >>> print(f"Detected seabed in {result.detection_rate:.1%} of pings")
        
        >>> # Using specific method and parameters
        >>> result = detect_seabed(sv_dataset, method="maxSv", r1=500, thr=(-35, -55))
        
        >>> # Composite method (most robust for Saildrone)
        >>> result = detect_seabed(sv_dataset, method="composite", thr_dB=-45)
        
        >>> # Handle no seabed case
        >>> if result.pings_detected == 0:
        ...     print("No seabed detected - likely open ocean")
        
    Notes:
        - For open ocean data (depth > max range), detection_rate will be ~0
        - 38 kHz is typically best for seabed detection (deepest penetration)
        - r1 should match your expected maximum depth + margin
    """
    methods = {
        "maxSv": detect_seabed_maxSv,
        "deltaSv": detect_seabed_deltaSv,
        "ariza": detect_seabed_ariza,
        "composite": detect_seabed_composite,
        "blackwell": detect_seabed_blackwell,
    }
    
    if method not in methods:
        raise ValueError(f"Unknown method '{method}'. Choose from: {list(methods.keys())}")
    
    # Auto-select 38 kHz channel for seabed if no channel specified
    if channel is None:
        try:
            channel = find_optimal_seabed_channel(ds)
        except KeyError:
            pass  # fall through to per-method default (first channel)
    
    return methods[method](ds, channel=channel, r0=r0, r1=r1, **kwargs)


def _supported_line(
    sv: np.ndarray,
    range_1d: np.ndarray,
    line: np.ndarray,
    min_sv: float,
    above_m: float = 10.0,
    below_m: float = 10.0,
    window: int = 7,
    min_pings: int = 3,
    top_m: float = 0.0,
) -> np.ndarray:
    """*line* where a seabed echo backs it, NaN elsewhere.

    A ping's line stands when the strongest Sv from *above_m* above it (but not above
    *top_m*, the search gate's top) to *below_m* below it reaches *min_sv*, and at least
    *min_pings* of the *window* pings around it stand too. The composite detector falls back on any cell above its floor and smooths with a
    running median, so in water deeper than the range a few interference spikes become a
    line wandering through the water column; a real seabed echo is tens of dB stronger.
    The band is narrow so that a line drawn tens of metres above the seabed, over
    near-bottom scatter, does not stand on the seabed echo below it.
    """
    from scipy.ndimage import uniform_filter1d

    backed = np.zeros(line.size, dtype=bool)
    for p in np.flatnonzero(np.isfinite(line)):
        band = (range_1d >= max(line[p] - above_m, top_m)) & (range_1d <= line[p] + below_m)
        values = sv[p, band]
        backed[p] = bool(np.isfinite(values).any()) and float(np.nanmax(values)) >= min_sv
    near = uniform_filter1d(backed.astype(float), size=window, mode="constant") * window
    return np.where(backed & (near >= min_pings - 1e-9), line, np.nan)


def _dense_line(
    times_ns: np.ndarray, line: np.ndarray, window_s: float, min_frac: float
) -> np.ndarray:
    """*line* where at least *min_frac* of the pings within *window_s* either side stand too.

    A seabed backs nearly every ping. Where it lies below the range, a few pings with a
    strong echo near the composite line (a school, a spike) still stand, three of seven
    within a second, and the line was then carried two minutes either side of them: on
    NF2104 2021-06-17 short lines at 16-39 m of range, where the ship's multibeam put the
    seabed at 46-51 m and the echo within 10 m of them peaked at -55 dB (median), against
    0 to +3 dB on the day's real seabed.
    """
    if min_frac <= 0 or not np.isfinite(line).any():
        return line
    standing = np.isfinite(line).astype(float)
    cum = np.concatenate([[0.0], np.cumsum(standing)])
    w = int(window_s * 1e9)
    lo = np.searchsorted(times_ns, times_ns - w, side="left")
    hi = np.searchsorted(times_ns, times_ns + w, side="right")
    frac = (cum[hi] - cum[lo]) / np.maximum(hi - lo, 1)
    return np.where(frac >= min_frac, line, np.nan)


def _last_recorded_range(sv: np.ndarray, range_1d: np.ndarray) -> np.ndarray:
    """Each ping's last finite sample in range, -inf for a ping without one."""
    finite = np.isfinite(sv)
    has = finite.any(axis=1)
    last = sv.shape[1] - 1 - np.argmax(finite[:, ::-1], axis=1)
    return np.where(has, range_1d[np.clip(last, 0, range_1d.size - 1)], -np.inf)


def _second_echo_line(
    sv: np.ndarray,
    range_1d: np.ndarray,
    times_ns: np.ndarray,
    line: np.ndarray,
    transducer_depth_m: float = 0.0,
    second_sv: float = -50.0,
    strong_sv: float = -25.0,
    tol_m: float = 3.0,
    tol_frac: float = 0.1,
    window_s: float = 600.0,
    min_frac: float = 0.25,
    min_tested: int = 1,
    dense_frac: float = 0.5,
) -> np.ndarray:
    """*line* without the stretches where twice its range is recorded but shows no second echo.

    A seabed echo goes back up to the sea surface (or the hull) and down to the seabed
    again: a second echo starting between twice the seabed's range and that plus the
    transducer depth, 10-25 dB weaker than the first. A ping is tested where that band,
    widened by *tol_m* or *tol_frac* of the line's range, lies within its recorded range,
    and shows the echo when Sv there reaches *second_sv*. A ping whose own echo, from 2 m
    above the line to 5 m below it, reaches *strong_sv* is backed whatever lies at twice
    its range: no layer or school is that strong, and over a deep slope the second echo
    goes astray (SE2204 2022-06-19 22:30-23:50, a -18 dB seabed at 560-580 m of range
    with only -54 dB at twice that). Within *window_s* around each ping, if fewer than
    *dense_frac* of the pings have a line of their own, at least *min_tested* were tested
    and fewer than *min_frac* of those are backed, the line is dropped there.

    On FKt260415 2026-04-24 the line stood for an hour at 66-73 m on a night layer about
    16 m thick, peaking at -39 dB (median) with no sharp onset, and on 2026-04-20 for
    minutes at 11-12 m on bubbles under the hull; twice their range peaked at -58 to -65
    dB, the water column's level. Real seabeds show their second echo at -24 to -35 dB
    (SD1022, SD1076, HB2401). The test is on the stretch, not the ping: over steep or
    rough ground (SE2204) a quarter to a third of a real seabed's pings show no second
    echo of their own. A false stretch can stand on a few pings only (21 of 2327 on
    FKt260415 2026-04-24, -33 to -35 dB, just over the backing threshold), which the
    bridge then joined into hour-long lines, so one tested ping is enough to judge. A
    stretch where most pings stand on their own echo is a seabed whatever lies at twice
    its range: in denoised Sv the second echo of real seabeds at 90-240 m was mostly gone
    (HB1507, HB2401, HB2403: -55 to -67 dB), and an uncalibrated seabed can read weak
    (FLx704-0003 2016-05-16, about -27 dB at 21 m, the line on 97 % of pings).
    """
    if min_frac <= 0 or not np.isfinite(line).any():
        return line
    end = _last_recorded_range(sv, range_1d)
    tested = np.zeros(line.size, dtype=bool)
    seen = np.zeros(line.size, dtype=bool)

    def reaches(p: int, lo: float, hi: float, level: float) -> bool:
        values = sv[p, (range_1d >= lo) & (range_1d <= hi)]
        return bool(np.isfinite(values).any()) and float(np.nanmax(values)) >= level

    for p in np.flatnonzero(np.isfinite(line)):
        if reaches(p, line[p] - 2.0, line[p] + 5.0, strong_sv):
            tested[p] = seen[p] = True
            continue
        tol = max(tol_m, tol_frac * line[p])
        lo, hi = 2 * line[p] - tol, 2 * line[p] + transducer_depth_m + tol
        if hi > end[p]:
            continue
        tested[p] = True
        seen[p] = reaches(p, lo, hi, second_sv)
    if not tested.any():
        return line
    cum_tested = np.concatenate([[0], np.cumsum(tested)])
    cum_seen = np.concatenate([[0], np.cumsum(seen)])
    half = int(window_s / 2 * 1e9)
    lo_i = np.searchsorted(times_ns, times_ns - half, side="left")
    hi_i = np.searchsorted(times_ns, times_ns + half, side="right")
    n_tested = cum_tested[hi_i] - cum_tested[lo_i]
    n_seen = cum_seen[hi_i] - cum_seen[lo_i]
    cum_line = np.concatenate([[0], np.cumsum(np.isfinite(line))])
    sparse = (cum_line[hi_i] - cum_line[lo_i]) < dense_frac * (hi_i - lo_i)
    lacking = sparse & (n_tested >= min_tested) & (n_seen < min_frac * n_tested)
    return np.where(lacking, np.nan, line)


def _transducer_depth(ds: xr.Dataset, channel: str) -> float:
    """The channel's transducer depth (``depth`` minus ``echo_range``), 0 when unknown."""
    if "depth" not in ds or "echo_range" not in ds:
        return 0.0
    sub = ds[["depth", "echo_range"]]
    if "channel" in sub.dims:
        sub = sub.sel(channel=channel)
    step = max(1, sub.sizes.get("ping_time", 1) // 200)
    sub = sub.isel(ping_time=slice(None, None, step), range_sample=slice(0, 1))
    diff = (sub["depth"] - sub["echo_range"]).values
    if not np.isfinite(diff).any():
        return 0.0
    return max(0.0, float(np.nanmedian(diff)))


def _drop_at_range_end(
    sv: np.ndarray, range_1d: np.ndarray, line: np.ndarray, margin_m: float
) -> np.ndarray:
    """*line* with NaN where it lies within *margin_m* of the ping's last recorded sample.

    A line there cannot be told from a seabed below the recorded range: on NF2104
    2021-06-17 09:00-09:30 the seabed was at 44-47 m of range, a few metres past the
    40 m recorded, and a line stood at 39.9 m on a few backed pings and was bridged
    between them. A ping's last sample is its last finite one, as the recorded range
    can change during a day (40 m, then 25 m on that day).
    """
    if margin_m <= 0:
        return line
    end = _last_recorded_range(sv, range_1d)
    return np.where(np.isfinite(line) & (line >= end - margin_m), np.nan, line)


def _bridge_line(
    times_ns: np.ndarray,
    line: np.ndarray,
    max_bridge_s: float,
    max_step_m: float,
    sv: Optional[np.ndarray] = None,
    range_1d: Optional[np.ndarray] = None,
    free_s: float = 300.0,
    evidence_sv: float = -45.0,
    evidence_m: float = 2.0,
    evidence_frac: float = 0.5,
    evidence_pings: int = 200,
) -> np.ndarray:
    """Fill runs of missing line between two detections that agree.

    A run is filled by linear interpolation when the detections either side are at most
    *max_bridge_s* apart and differ by at most *max_step_m*, as on station, where a
    seabed echo weakened for a few minutes has not moved.

    A run longer than *free_s* is filled only where the seabed shows along it: with *sv*
    and *range_1d* given, at least *evidence_frac* of its pings (up to *evidence_pings* of
    them, evenly spread) must hold an echo of at least *evidence_sv* within *evidence_m*
    of the interpolated line. Without that test, two stray detections in water deeper
    than the range anchored 20-30 minute bridges through the water column on NF2104
    2021-06-17 (a ramp from 39 to 18 m of range, against a seabed at 42-50 m by the
    ship's multibeam); along them the echo under the line peaked at -56 to -67 dB.
    """
    out = line.copy()
    found = np.flatnonzero(np.isfinite(line))
    for a, b in zip(found[:-1], found[1:]):
        if not (b - a > 1 and times_ns[b] - times_ns[a] <= max_bridge_s * 1e9
                and abs(line[b] - line[a]) <= max_step_m):
            continue
        fill = np.interp(times_ns[a + 1 : b], times_ns[[a, b]], line[[a, b]])
        long = times_ns[b] - times_ns[a] > free_s * 1e9
        if long and sv is not None and range_1d is not None:
            count = min(evidence_pings, fill.size)
            pick = np.unique(np.linspace(0, fill.size - 1, count).astype(int))
            seen = 0
            for k in pick:
                near = np.abs(range_1d - fill[k]) <= evidence_m
                values = sv[a + 1 + k, near]
                seen += bool(np.isfinite(values).any()) and float(np.nanmax(values)) >= evidence_sv
            if seen < evidence_frac * pick.size:
                continue
        out[a + 1 : b] = fill
    return out


def _echo_top(
    sv: np.ndarray,
    range_1d: np.ndarray,
    times_ns: np.ndarray,
    line: np.ndarray,
    edge: Optional[np.ndarray] = None,
    top_m: float = 0.0,
    seabed_sv: float = -25.0,
    seabed_step_sv: float = -40.0,
    slope_sv: float = -45.0,
    slope_step_sv: float = -50.0,
    max_rise_m: float = 50.0,
    max_rise_frac: float = 0.55,
    min_rate_m_s: float = 0.1,
    rate_window_s: float = 30.0,
    max_spread_m: float = 5.0,
    near_s: float = 120.0,
    multiples: tuple[int, ...] = (3, 2),
    multiple_tol: float = 0.15,
    backing_sv: float = -35.0,
    backing_m: float = 10.0,
    smooth_m: float = 1.0,
) -> np.ndarray:
    """*line* raised, ping by ping, to the start of a seabed echo found above it.

    Each ping's profile, smoothed over *smooth_m* in range only, is searched from the line
    up by *max_rise_frac* of its depth (at most *max_rise_m*, never above *top_m*). From
    the shallowest sample of at least *seabed_sv* the top steps up while Sv stays at or
    above *seabed_step_sv*: no fish school is that strong, but over rough ground a second
    seabed echo, a dip apart from the strongest, can start metres above the line (HB2403
    2024-06-05 00:03, -11 dB at 15 m over a line at 21 m).
    More than half the depth, so a line drawn on the seabed's second echo, at twice
    its depth, finds the first (HB2401 2024-02-17 00:24 near port, a line at 15.6 m of
    range over a seabed echo at 7.9 m). Further up, an echo of at least *seabed_sv* within
    *multiple_tol* of a third or a half of the line's range takes the line too: the line
    was drawn on a repeat of it (HB2202 2022-03-11 in Chesapeake Bay, a line at 22.9 m over
    the seabed at 5-8 m).

    Where the seabed is steep or rough the beam meets the upslope seabed first, and the
    echo is a smear tens of metres long, mostly -45 to -30 dB, which moves by tens of
    metres from ping to ping (HB2403 2024-06-07 at the shelf edge): there the search
    starts from *slope_sv* and steps at *slope_step_sv*. Steep or rough means the line
    changes by more than *min_rate_m_s* over *rate_window_s* either side, or the pings'
    own edges (*edge*) spread by more than *max_spread_m* (interquartile range) within
    half that window, as where a bridged line lies flat over rough ground. On a flat
    seabed the weaker thresholds never apply, so a fish layer resting on it is not taken
    for seabed. A ping whose own profile holds nothing of *backing_sv* within *backing_m*
    of the line is searched the same way: its line was carried over from its neighbours
    (bridged or interpolated), not drawn on its own echo (HB2403 2024-06-07 11:28, a
    -26 dB seabed echo starting at 430 m under a line carried at 470 m).

    A ping without a line within *near_s* of one with a line, as where the seabed comes
    back into range, is searched the same way around the nearest line, down to 20 m below
    it, and takes a line where it holds an echo of at least *seabed_sv* (HB2403
    2024-06-07 11:27, the seabed at 430 m with no line).
    """
    from scipy.ndimage import median_filter

    out = line.copy()
    found = np.flatnonzero(np.isfinite(line))
    if found.size == 0:
        return out
    steep = np.zeros(found.size, dtype=bool)
    if found.size > 1:
        t = times_ns[found] / 1e9
        ahead = np.interp(t + rate_window_s, t, line[found])
        behind = np.interp(t - rate_window_s, t, line[found])
        steep = np.abs(ahead - behind) / (2 * rate_window_s) > min_rate_m_s
    if edge is not None:
        import pandas as pd

        series = pd.Series(edge, index=pd.to_datetime(times_ns))
        rolling = series.rolling(pd.Timedelta(seconds=rate_window_s), center=True, min_periods=3)
        spread = (rolling.quantile(0.75) - rolling.quantile(0.25)).to_numpy()
        steep |= spread[found] > max_spread_m
    dz = float(np.nanmedian(np.diff(range_1d)))
    width = max(1, int(round(smooth_m / dz)) | 1)
    # Pings without a line near one with a line: the nearest line is their reference.
    lost = np.flatnonzero(~np.isfinite(line))
    if lost.size:
        t_found = times_ns[found]
        pos = np.clip(np.searchsorted(t_found, times_ns[lost]), 1, max(found.size - 1, 1))
        before = np.clip(pos - 1, 0, found.size - 1)
        after = np.clip(pos, 0, found.size - 1)
        nearer = np.where(np.abs(times_ns[lost] - t_found[before])
                          <= np.abs(t_found[after] - times_ns[lost]), before, after)
        close = np.abs(times_ns[lost] - t_found[nearer]) <= near_s * 1e9
        lost, nearer = lost[close], found[nearer[close]]
    ref = line.copy()
    ref[lost] = line[nearer] if lost.size else ref[lost]
    pings_all = np.concatenate([found, lost])
    kinds = np.concatenate([np.where(steep, 1, 0), np.full(lost.size, 2)])
    for c in range(0, pings_all.size, 5000):
        pings = pings_all[c : c + 5000]
        # Cells an earlier step removed (impulse noise) can sit inside the seabed echo
        # (HB2202 2022-03-13): short gaps take their neighbours' values before smoothing.
        import pandas as pd

        filled = pd.DataFrame(sv[pings]).ffill(axis=1, limit=2 * width).bfill(axis=1, limit=2 * width)
        prof = median_filter(np.nan_to_num(filled.to_numpy(), nan=-999.0), size=(1, width))
        for row, p, kind in zip(prof, pings, kinds[c : c + 5000]):
            rise = min(max_rise_m, max_rise_frac * ref[p])
            below = 20.0 if kind == 2 else 0.0
            span = np.flatnonzero((range_1d >= max(ref[p] - rise, top_m))
                                  & (range_1d <= ref[p] + below))
            if span.size == 0:
                continue
            if kind == 0:
                near = np.abs(range_1d - ref[p]) <= backing_m
                if not (row[near] >= backing_sv).any():
                    kind = 1
            start_sv, step_sv = (slope_sv, slope_step_sv) if kind == 1 else (seabed_sv, seabed_step_sv)
            strong = span[row[span] >= start_sv]
            if strong.size == 0 and kind != 2:
                for k in multiples:
                    near = np.flatnonzero((np.abs(range_1d - ref[p] / k) <= multiple_tol * ref[p] / k)
                                          & (range_1d >= top_m))
                    strong = near[row[near] >= seabed_sv]
                    if strong.size:
                        step_sv = seabed_step_sv
                        break
            if strong.size == 0:
                continue
            i = strong[0]
            while i > span[0] and row[i - 1] >= step_sv:
                i -= 1
            top = float(range_1d[i])
            out[p] = top if kind == 2 else min(line[p], top)
    return out


def detect_seabed_interleaved(
    ds: xr.Dataset,
    channel: Optional[str] = None,
    max_gap_s: float = 120.0,
    min_seabed_sv: float = -35.0,
    max_bridge_s: float = 1800.0,
    max_step_m: float = 25.0,
    free_bridge_s: float = 300.0,
    bridge_evidence_sv: float = -45.0,
    range_margin_m: float = 0.5,
    density_window_s: float = 30.0,
    density_frac: float = 0.2,
    second_echo_sv: float = -50.0,
    second_echo_window_s: float = 600.0,
    second_echo_frac: float = 0.25,
    **kwargs,
) -> SeabedDetectionResult:
    """Seabed line on every ping when the channels transmit in turn.

    A multiplexed echosounder leaves each channel empty at the other channels' pings, so
    a line detected on one channel of the shared ping grid is empty, and masks nothing,
    at every ping of the others. Here the composite detector runs on the chosen channel's
    own pings, down to the full range it recorded unless ``r1`` is given. Only the parts
    of its line backed by an echo of at least *min_seabed_sv* stand (see
    :func:`_supported_line`). Gaps of up to *max_bridge_s* between standing parts that
    agree within *max_step_m* are bridged (:func:`_bridge_line`); one longer than
    *free_bridge_s* only where an echo of at least *bridge_evidence_sv* lies along it.
    A line within *range_margin_m* of a ping's last recorded sample does not stand
    (:func:`_drop_at_range_end`): the seabed may lie anywhere below the range. A
    detection stands only where at least *density_frac* of the pings within
    *density_window_s* either side stand too (:func:`_dense_line`). Where twice the
    line's range is recorded, a stretch of *second_echo_window_s* in which fewer than
    *second_echo_frac* of the pings show a second echo of at least *second_echo_sv*
    does not stand (:func:`_second_echo_line`; 0 turns it off). The line
    is then interpolated in time onto every ping. A ping more than *max_gap_s* from the
    nearest standing detection gets no line, and one beside a gap that was not bridged
    takes the nearest detection's line rather than a slope drawn across the gap.

    Where a ping's own leading edge, before smoothing, is shallower than the line and
    is backed by a seabed echo too, the line takes it, and where the seabed changes depth
    fast, or an echo only a seabed makes lies above it, the line is raised to the start
    of that echo (:func:`_echo_top`).
    Across a shelf edge the seabed can climb 200 m in five minutes, and the smoothed
    line, or a bridge drawn where it lost its backing, then lay up to 40 m below the
    echo's start (HB2403 2024-06-07): the seabed echo above it was integrated as water
    column, most of the day's NASC.

    On RR2205 at 38 kHz the seabed's strongest echo reached -21 to -3 dB in 90 % of
    pings, while in water deeper than the range 90 % of pings peaked below -48 dB.

    The composite detector's leading edge starts from the shallowest echo reaching
    ``strong_sv`` (-25 dB unless given; ``None`` for the strongest candidate) that ends
    before anything stronger below it, so noise amplified at the far end of a long
    recorded range does not draw the line down to it (EX2501 2024-11-11, see
    :func:`_leading_edge`).

    It suits channels that ping together as well (every ping is then the channel's own),
    and the pipeline uses it for both: in deep water the composite detector alone joined
    a few detections on fish or noise into a line across hours of water column.
    """
    from oceanstream.echodata.denoise.denoise import compact_channel

    if channel is None:
        channel = find_optimal_seabed_channel(ds)
    compact, _, _ = compact_channel(ds.sel(channel=[channel]))
    compact = compact[[v for v in ("Sv", "echo_range") if v in compact.data_vars]].load()
    if "r1" not in kwargs:
        kwargs["r1"] = float(_get_range_array(compact)[0].max())
    result = detect_seabed(compact, method="composite", channel=channel, **kwargs)
    sv, range_1d, _ = _get_sv_2d(compact, channel)
    # Only an echo inside the search gate backs the line: the transmit pulse above it,
    # within ten metres of a line just below the gate's top, backed lines 4-8 m below the
    # transducers on SE2204 and FKt260415 that masked the whole water column.
    top_m = float(kwargs.get("r0", 10.0))
    line = _supported_line(sv, range_1d, result.seabed_depth.values.astype(float), min_seabed_sv,
                           top_m=top_m)
    line = _drop_at_range_end(sv, range_1d, line, range_margin_m)
    src = compact["ping_time"].values.astype("datetime64[ns]").astype(np.int64)
    line = _dense_line(src, line, density_window_s, density_frac)
    transducer_depth = _transducer_depth(ds, channel)
    line = _second_echo_line(sv, range_1d, src, line, transducer_depth_m=transducer_depth,
                             second_sv=second_echo_sv, window_s=second_echo_window_s,
                             min_frac=second_echo_frac)
    line = _bridge_line(src, line, max_bridge_s, max_step_m, sv=sv, range_1d=range_1d,
                        free_s=free_bridge_s, evidence_sv=bridge_evidence_sv)
    edge = None if result.edge_depth is None else result.edge_depth.values.astype(float)
    if edge is not None:
        own = _supported_line(sv, range_1d, edge, min_seabed_sv, top_m=top_m)
        own = _drop_at_range_end(sv, range_1d, own, range_margin_m)
        own = _dense_line(src, own, density_window_s, density_frac)
        line = np.where(np.isfinite(line) & (own < line), own, line)
    line = _echo_top(sv, range_1d, src, line, edge=edge, top_m=top_m)

    dst = ds["ping_time"].values.astype("datetime64[ns]").astype(np.int64)
    found = np.isfinite(line)
    depth = np.full(dst.size, np.nan)
    index = np.full(dst.size, np.nan)
    if found.any():
        t = src[found]
        depth = np.interp(dst, t, line[found])
        index = np.interp(dst, t, np.asarray(result.seabed_index.values, dtype=float)[found])
        pos = np.searchsorted(t, dst)
        prev = np.clip(pos - 1, 0, t.size - 1)
        nxt = np.clip(pos, 0, t.size - 1)
        before = np.abs(dst - t[prev])
        after = np.abs(t[nxt] - dst)
        # Beside a gap that was not bridged, hold the nearest detection's line.
        unbridged = (t[nxt] - t[prev]) > 2 * max_gap_s * 1e9
        nearest = np.where(before <= after, prev, nxt)
        held = line[found][nearest]
        held_index = np.asarray(result.seabed_index.values, dtype=float)[found][nearest]
        depth = np.where(unbridged, held, depth)
        index = np.where(unbridged, held_index, index)
        far = np.minimum(before, after) > max_gap_s * 1e9
        depth[far] = np.nan
        index[far] = np.nan

    coords = {"ping_time": ds["ping_time"].values}
    detected = int(np.isfinite(depth).sum())
    return SeabedDetectionResult(
        seabed_depth=xr.DataArray(depth, dims=["ping_time"], coords=coords, name="seabed_depth"),
        seabed_index=xr.DataArray(index, dims=["ping_time"], coords=coords, name="seabed_index"),
        method=result.method,
        channel=result.channel,
        pings_detected=detected,
        pings_total=int(dst.size),
        detection_rate=detected / dst.size if dst.size else 0.0,
        params={**result.params, "interleaved": int(src.size) < int(dst.size),
                "max_gap_s": max_gap_s,
                "min_seabed_sv": min_seabed_sv, "max_bridge_s": max_bridge_s,
                "max_step_m": max_step_m, "free_bridge_s": free_bridge_s,
                "bridge_evidence_sv": bridge_evidence_sv, "range_margin_m": range_margin_m,
                "density_window_s": density_window_s, "density_frac": density_frac,
                "second_echo_sv": second_echo_sv,
                "second_echo_window_s": second_echo_window_s,
                "second_echo_frac": second_echo_frac,
                "transducer_depth_m": transducer_depth,
                "channel_pings": int(src.size),
                "channel_pings_detected": int(found.sum())},
    )


def mask_seabed(
    ds: xr.Dataset,
    seabed_result: SeabedDetectionResult,
    offset: float = 0,
    mask_below: bool = True,
) -> xr.Dataset:
    """Apply seabed mask to dataset, masking data at/below the seabed.
    
    Args:
        ds: Dataset with Sv data.
        seabed_result: Result from detect_seabed().
        offset: Additional offset below seabed to mask (m).
            Positive = mask more (safer), negative = mask less.
        mask_below: If True, mask everything below seabed. If False,
            only mask the seabed echo itself (thin band).
            
    Returns:
        Dataset with Sv masked below the seabed.
        
    Example:
        >>> result = detect_seabed(sv_dataset)
        >>> if result.detection_rate > 0.5:
        ...     sv_masked = mask_seabed(sv_dataset, result, offset=5)
    """
    ds_out = ds.copy(deep=True)
    range_arr, range_dim = _get_range_array(ds)
    
    # Get seabed depth with offset
    seabed_depth = seabed_result.seabed_depth
    
    # Fill NaN with bottom of range (no masking where no detection)
    if "channel" in range_arr.dims:
        bottom_depth = range_arr.isel({range_dim: -1}).max(dim="channel")
    else:
        if range_arr.ndim > 1:
            bottom_depth = range_arr.isel({range_dim: -1}).max()
        else:
            bottom_depth = range_arr.isel({range_dim: -1})
    
    seabed_safe = seabed_depth.fillna(float(bottom_depth.max().values) + 100)
    seabed_safe = seabed_safe - offset  # Apply offset (subtract to mask more)
    
    # Build mask
    if mask_below:
        # Mask everything below seabed
        # Need to broadcast seabed_safe to match range_arr shape
        if "channel" in range_arr.dims:
            # 3D case: (ping_time, channel, range_sample) or similar
            mask = range_arr < seabed_safe
        else:
            # 2D case
            mask = range_arr < seabed_safe
    else:
        # Mask only the seabed band
        band_thickness = 10  # meters
        mask = ~((range_arr >= seabed_safe) & (range_arr <= seabed_safe + band_thickness))
    
    # Apply mask
    ds_out["Sv"] = ds_out["Sv"].where(mask)
    
    # Add seabed info as coordinates
    ds_out = ds_out.assign_coords(
        seabed_depth=seabed_result.seabed_depth,
    )
    
    return ds_out


def seabed_region(
    ds: xr.Dataset, seabed_result: SeabedDetectionResult, offset: float = 0
) -> xr.DataArray:
    """Every recorded cell that :func:`mask_seabed` puts at or below the seabed.

    Unlike comparing Sv before and after masking, this includes cells an earlier step
    had already removed (below the noise, say): they are seabed all the same, and echo
    integration must leave them out rather than count them as empty water.
    """
    probe = mask_seabed(ds.assign(Sv=xr.ones_like(ds["Sv"])), seabed_result, offset=offset)
    region = probe["Sv"].isnull()
    if "echo_range" in ds:
        region = region & ds["echo_range"].notnull()
    return region.reset_coords(drop=True)


def compute_seabed_stats(ds: xr.Dataset, result: SeabedDetectionResult) -> dict:
    """Compute statistics about detected seabed.
    
    Args:
        ds: Dataset with Sv data.
        result: SeabedDetectionResult from detection.
        
    Returns:
        Dictionary with seabed statistics.
    """
    depth = result.seabed_depth.values
    valid = ~np.isnan(depth)
    
    if not valid.any():
        return {
            "detected": False,
            "detection_rate": 0.0,
            "mean_depth": np.nan,
            "std_depth": np.nan,
            "min_depth": np.nan,
            "max_depth": np.nan,
        }
    
    return {
        "detected": True,
        "detection_rate": result.detection_rate,
        "mean_depth": float(np.nanmean(depth)),
        "std_depth": float(np.nanstd(depth)),
        "min_depth": float(np.nanmin(depth)),
        "max_depth": float(np.nanmax(depth)),
        "method": result.method,
        "channel": result.channel,
    }


# =========================================================================
# Blackwell method — aliased seabed detection via split-beam angles
# =========================================================================


#: Degrees to the units of EK60 raw angle data, for a transducer of angle
#: sensitivity 22 (ES38B): electrical angle = 22 x mechanical, 128 steps per 180°.
#: Blackwell et al. set their thresholds in these units.
_BLACKWELL_ANGLE_SCALE = 22.0 * 128.0 / 180.0


def _channel_2d(ds: xr.Dataset, name: str, channel: str) -> np.ndarray:
    """``ds[name]`` for one channel as a (ping_time, range) array."""
    da = ds[name]
    if "channel" in da.dims:
        da = da.sel(channel=channel) if channel in da.channel.values else da.isel(channel=0)
    other = [d for d in da.dims if d != "ping_time"]
    return np.asarray(da.transpose("ping_time", *other).values, dtype=float)


def _nan_box_mean(values: np.ndarray, window: int) -> np.ndarray:
    """Mean over a ``window`` x ``window`` box, ignoring NaN; NaN where the box has no data."""
    from scipy.ndimage import uniform_filter

    valid = np.isfinite(values)
    total = uniform_filter(np.where(valid, values, 0.0), size=window, mode="reflect")
    share = uniform_filter(valid.astype(float), size=window, mode="reflect")
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(share > 1e-9, total / share, np.nan)


def detect_seabed_blackwell(
    ds: xr.Dataset,
    channel: Optional[str] = None,
    r0: float = 10,
    r1: float = 1000,
    tSv: float = -55.0,
    ttheta: float = 702.0,
    tphi: float = 282.0,
    wtheta: int = 28,
    wphi: int = 52,
) -> SeabedDetectionResult:
    """Detect the seabed, including aliased seabed echoes, from split-beam angles and Sv.

    Blackwell et al. (2019), "Aliased seabed detection in fisheries acoustic
    data" (https://arxiv.org/abs/1904.10736), as implemented in echopy's
    ``mask_seabed.blackwell``:

    1. The angles, in degrees, are scaled to EK60 raw angle units
       (x 22 x 128 / 180) and averaged over ``wtheta`` and ``wphi`` boxes of
       pings by samples, ignoring missing samples.
    2. Between ``r0`` and ``r1``, a sample is angle-flagged where the squared
       average along-ship angle exceeds ``ttheta`` or the squared average
       athwart-ship angle exceeds ``tphi``.
    3. The Sv threshold is the median Sv of the angle-flagged samples, in the
       linear domain, and never below ``tSv``.
    4. Connected patches of Sv above that threshold that touch an
       angle-flagged sample are seabed; the seabed of a ping is the shallowest
       seabed sample.

    Parameters
    ----------
    ds : xr.Dataset
        Dataset with ``Sv``, ``echo_range``, ``angle_alongship`` and
        ``angle_athwartship`` (degrees), as echopype's ``compute_Sv`` and
        ``add_splitbeam_angle`` write them.
    channel : str, optional
        Channel name or part of one. If None, the first channel is used.
    r0, r1 : float
        Search range (m).
    tSv : float
        Lowest Sv threshold (dB). echopy uses -75 dB; on JR179's EK60 record
        that lets range-amplified noise below 700 m join the seabed patch, and
        -55 dB put the seabed within 5 m of ``ariza``'s on 88% of pings.
    ttheta, tphi : float
        Thresholds for the squared, averaged along-ship and athwart-ship
        angles, in raw angle units squared.
    wtheta, wphi : int
        Side, in pings and samples, of the along-ship and athwart-ship
        averaging boxes.

    Returns
    -------
    SeabedDetectionResult
    """
    from scipy import ndimage

    for name in ("angle_alongship", "angle_athwartship"):
        if name not in ds.data_vars:
            raise ValueError(
                f"Blackwell method requires '{name}' variable. "
                "Use echopype add_splitbeam_angle() first."
            )

    sv, range_1d, channel_name = _get_sv_2d(ds, channel)
    theta = _channel_2d(ds, "angle_alongship", channel_name) * _BLACKWELL_ANGLE_SCALE
    phi = _channel_2d(ds, "angle_athwartship", channel_name) * _BLACKWELL_ANGLE_SCALE
    if theta.shape != sv.shape or phi.shape != sv.shape:
        raise ValueError(
            f"Angle arrays {theta.shape}, {phi.shape} do not match Sv {sv.shape}"
        )

    n_pings, n_range = sv.shape
    in_range = np.isfinite(range_1d) & (range_1d >= r0) & (range_1d <= r1)
    recorded = np.isfinite(sv)
    with np.errstate(invalid="ignore"):
        angle_mask = (
            (_nan_box_mean(theta, wtheta) ** 2 > ttheta)
            | (_nan_box_mean(phi, wphi) ** 2 > tphi)
        ) & in_range[None, :] & recorded

    seabed_mask = np.zeros_like(angle_mask)
    sv_threshold = float("nan")
    if angle_mask.any():
        median_lin = np.nanmedian(10.0 ** (sv[angle_mask] / 10.0))
        sv_threshold = 10.0 * np.log10(median_lin) if median_lin > 0 else np.inf
        sv_threshold = max(sv_threshold, tSv)
        with np.errstate(invalid="ignore"):
            sv_mask = (sv > sv_threshold) & in_range[None, :]
        items, _ = ndimage.label(sv_mask, ndimage.generate_binary_structure(2, 2))
        touched = np.unique(items[angle_mask])
        touched = touched[touched != 0]
        seabed_mask = np.isin(items, touched)

    has_seabed = seabed_mask.any(axis=1)
    first = np.argmax(seabed_mask, axis=1)
    seabed_idx = np.where(has_seabed, first, np.nan)
    seabed_depth_vals = np.where(has_seabed, range_1d[first], np.nan)

    n_detected = int(has_seabed.sum())
    ping_time = ds["ping_time"]

    seabed_depth_da = xr.DataArray(
        seabed_depth_vals,
        dims=("ping_time",),
        coords={"ping_time": ping_time},
        attrs={"long_name": "Seabed depth (Blackwell)", "units": "m"},
    )
    seabed_index_da = xr.DataArray(
        seabed_idx,
        dims=("ping_time",),
        coords={"ping_time": ping_time},
        attrs={"long_name": "Seabed range sample index (Blackwell)"},
    )

    return SeabedDetectionResult(
        seabed_depth=seabed_depth_da,
        seabed_index=seabed_index_da,
        method="blackwell",
        channel=channel_name,
        pings_detected=n_detected,
        pings_total=n_pings,
        detection_rate=n_detected / n_pings if n_pings > 0 else 0.0,
        params={
            "r0": r0, "r1": r1,
            "tSv": tSv, "ttheta": ttheta, "tphi": tphi,
            "wtheta": wtheta, "wphi": wphi,
            "angle_flagged_samples": int(angle_mask.sum()),
            "sv_threshold": sv_threshold,
        },
    )


# =========================================================================
# Channel auto-selection for seabed detection
# =========================================================================


def _is_38khz(value, tol_hz: float = 500.0) -> bool:
    """Return True if *value* represents 38 kHz within ±tol_hz."""
    if np.issubdtype(type(value), np.number):
        hz = float(value) * 1e3 if value < 1e3 else float(value)
        return abs(hz - 38_000.0) <= tol_hz

    if isinstance(value, (bytes, str)):
        txt = value.decode() if isinstance(value, bytes) else value
        m = re.search(r"(\d+(?:\.\d+)?)", txt)
        if m:
            return _is_38khz(float(m.group(1)), tol_hz=tol_hz)

    return False


def find_optimal_seabed_channel(
    ds: xr.Dataset,
    tol_hz: float = 500.0,
) -> str:
    """Find the best channel for seabed detection (prefer 38 kHz).

    38 kHz penetrates deepest and is the standard choice for seabed
    detection in fisheries acoustics. Without one, the channel with the lowest
    ``frequency_nominal`` is used: Falkor (too) files with 18 kHz alone active
    (FKt260112 2026-01-29 21:13-22:02) left their seabed unmasked.

    Parameters
    ----------
    ds : xr.Dataset
        Multi-channel dataset with ``Sv``.
    tol_hz : float
        Allowed deviation from 38 000 Hz (default ±500 Hz).

    Returns
    -------
    str
        Channel label for the 38 kHz channel.

    Raises
    ------
    KeyError
        If no 38 kHz channel is found and no channel has a nominal frequency.
    """
    if {"channel", "frequency"}.isdisjoint(ds.dims):
        # Single-channel dataset — return its channel label
        if "channel" in ds.coords:
            return str(ds.coords["channel"].values)
        return None

    chan_dim = "channel" if "channel" in ds.dims else "frequency"

    # Strategy 1: look for frequency_nominal
    if "frequency_nominal" in ds.data_vars or "frequency_nominal" in ds.coords:
        fn = ds["frequency_nominal"]
        if chan_dim in fn.dims:
            fn_vals = fn.values
            if hasattr(fn_vals, "compute"):
                fn_vals = fn_vals.compute()
            for idx, val in enumerate(fn_vals):
                if _is_38khz(val, tol_hz):
                    return str(ds.coords[chan_dim].values[idx])

    # Strategy 2: textual/numeric channel labels
    for idx, val in enumerate(ds.coords[chan_dim].values):
        if _is_38khz(val, tol_hz):
            return str(val)

    # Strategy 3: the lowest frequency, which reaches deepest.
    if "frequency_nominal" in ds.data_vars or "frequency_nominal" in ds.coords:
        fn = ds["frequency_nominal"]
        if chan_dim in fn.dims:
            fn_vals = np.asarray(fn.values, dtype=float)
            if np.isfinite(fn_vals).any():
                return str(ds.coords[chan_dim].values[int(np.nanargmin(fn_vals))])

    raise KeyError(
        f"Could not locate a 38 kHz channel. "
        f"Available channels: {list(ds.coords.get(chan_dim, []).values)}"
    )
