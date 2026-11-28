"""LCI-90i winch sensor processors.

This module provides both a SensorDescriptor builder and a raw-data
processor for LCI-90i winch instruments.

The LCI-90i (Measurement Technology Northwest) is a winch monitoring display
used on research vessels. R2R winch files log its Remote Data (``RD``)
records, protocol 1 of the LCI-90 manual (section 6.6.4), one per line after
the logger's timestamp::

    2022-06-14T06:25:23.876888Z 03RD,2022-05-14T16:17:36.502,-0000168,00000000,-00004.8,2839

The fields are:

- the logger's ISO timestamp
- the display's LAN ID and ``RD``, here ``03RD``
- the display's clock, which can be off by hours or more
- tension, lbf
- speed, m/min, with the sign of the payout's rate of change
- payout, m; its sign depends on the display's setup (RR2205's trawl
  winch counts wire paid out as negative)
- a checksum: the sum of the ASCII values of every character from the LAN
  ID up to and including the comma before it

Each value field is 8 characters, zero-filled, with an optional leading
minus sign and as many decimals as fit. Units are those set on the display;
R2R's Revelle winches log lbf, m/min and m.
"""

from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import Any

from oceanstream.sensors.processor_base import FileInfo, SensorDescriptor, SensorInfo
from oceanstream.sensors.processors import (
    register_raw_processor,
    register_sensor_processor,
)


SENSOR_TYPE_WINCH = "winch"
SENSOR_ID_WINCH = "lci90i-winch"

# An LCI-90i RD record after the logger's timestamp. The RS (0x1E) and SOH
# (0x01) control characters R2R's logger writes before the LAN ID are skipped.
LCI90I_PATTERN = re.compile(
    r"^(?P<time>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?)"
    r"[\s\x00-\x1f]+"
    r"(?P<body>(?P<device_id>\d{2}RD),"
    r"(?P<time_instrument>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?),"
    r"(?P<tension>[-+]?[\d.]+),"
    r"(?P<speed>[-+]?[\d.]+),"
    r"(?P<payout>[-+]?[\d.]+),)"
    r"(?P<checksum>\d+)\s*$"
)

CSV_COLUMNS = [
    "time",
    "device_id",
    "time_instrument",
    "tension_lbs",
    "wire_speed_mps",
    "wire_out_m",
]


def parse_winch_line(line: str) -> dict[str, Any] | None:
    """Parse one logged LCI-90i ``RD`` record.

    Returns None for a line that is not a complete record or whose checksum
    does not match. ``wire_speed_mps`` is the record's speed in m/min / 60.
    """
    match = LCI90I_PATTERN.match(line.strip())
    if not match:
        return None
    body = match["body"].encode("ascii", "replace")
    if sum(body) != int(match["checksum"]):
        return None
    try:
        tension = float(match["tension"])
        speed = float(match["speed"])
        payout = float(match["payout"])
    except ValueError:
        return None
    return {
        "time": match["time"],
        "device_id": match["device_id"],
        "time_instrument": match["time_instrument"],
        "tension_lbs": tension,
        "wire_speed_mps": speed / 60.0,
        "wire_out_m": payout,
    }


def winch_descriptor_processor(
    data_dir: Path,
    file_info: FileInfo,
    sensor_info: SensorInfo,
    provider_id: str,
) -> SensorDescriptor:
    """Build a SensorDescriptor for an LCI-90i winch.

    This concentrates identification and metadata in one place so that
    other providers sharing the same instrument can re-use the same
    canonical sensor ID and variables.
    """

    campaign_id = file_info.campaign_id or "unknown_campaign"
    platform_id = file_info.platform

    metadata: dict[str, Any] = {}
    metadata.update(file_info.extra or {})
    metadata.update(sensor_info.extra or {})

    # Provide some canonical keys that can be mapped directly into
    # sensor.json or other catalogues.
    if sensor_info.sensor_id:
        metadata.setdefault("instrument_id", sensor_info.sensor_id)
    if sensor_info.description:
        metadata.setdefault("instrument_description", sensor_info.description)

    return SensorDescriptor(
        sensor_type=sensor_info.sensor_type or SENSOR_TYPE_WINCH,
        sensor_id=SENSOR_ID_WINCH,
        provider_id=provider_id,
        platform_id=platform_id,
        campaign_id=campaign_id,
        description=sensor_info.description or "LCI-90i winch monitoring system",
        metadata=metadata,
    )


def winch_raw_processor(
    data_dir: Path,
    file_info: FileInfo,
    sensor_info: SensorInfo,
    descriptor: SensorDescriptor,
) -> Path:
    """Process LCI-90i winch raw data into a simple CSV file.

    R2R winch data files (typically named ``winch_lci90i_*``) contain
    lines of the form::

        2022-06-14T06:25:23.876888Z 03RD,2022-05-14T16:17:36.502,-0000168,00000000,-00004.8,2839

    We parse these into a tabular structure with the following columns:

    - ``time`` — ISO timestamp when data was logged
    - ``device_id`` — the display's LAN ID and ``RD``
    - ``time_instrument`` — the display's clock
    - ``tension_lbs`` — wire tension, lbf
    - ``wire_speed_mps`` — wire speed, m/s (the record's m/min / 60)
    - ``wire_out_m`` — payout, m

    The function writes a ``winch.csv`` file in ``data_dir`` and
    returns its path. Incomplete lines and records whose checksum does
    not match are skipped.

    Parameters
    ----------
    data_dir : Path
        Directory containing raw winch data files.
    file_info : FileInfo
        File metadata.
    sensor_info : SensorInfo
        Sensor metadata.
    descriptor : SensorDescriptor
        Sensor descriptor built by the descriptor processor.

    Returns
    -------
    Path
        Path to the generated CSV file.
    """

    rows: list[list[str]] = []

    # Find all winch data files - they typically have no extension
    # and are named like "winch_lci90i_rr_trawl-2022-06-14"
    winch_files: list[Path] = []

    for f in sorted(data_dir.iterdir()):
        if f.is_file() and "winch" in f.name.lower():
            winch_files.append(f)

    # Also check for .Raw files as backup
    if not winch_files:
        winch_files = sorted(data_dir.glob("*.Raw"))

    for raw_path in winch_files:
        try:
            with raw_path.open("r", encoding="ascii", errors="replace") as f:
                for line in f:
                    record = parse_winch_line(line)
                    if record is None:
                        continue
                    rows.append(
                        [
                            record["time"],
                            record["device_id"],
                            record["time_instrument"],
                            f"{record['tension_lbs']:g}",
                            f"{record['wire_speed_mps']:.4f}",
                            f"{record['wire_out_m']:g}",
                        ]
                    )
        except OSError as e:
            # Log and continue with other files
            import logging

            logging.getLogger(__name__).warning(f"Could not read {raw_path}: {e}")
            continue

    out_path = data_dir / "winch.csv"
    with out_path.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_COLUMNS)
        writer.writerows(rows)

    return out_path


def parse_winch_file(file_path: Path) -> list[dict[str, Any]]:
    """Parse a single LCI-90i winch data file.

    This is a convenience function for use by other processors or
    for direct parsing without going through the full processor pipeline.

    Parameters
    ----------
    file_path : Path
        Path to the winch data file.

    Returns
    -------
    list[dict[str, Any]]
        One record per valid ``RD`` line, with keys: time, device_id,
        time_instrument, tension_lbs, wire_speed_mps, wire_out_m.
    """
    records: list[dict[str, Any]] = []
    with file_path.open("r", encoding="ascii", errors="replace") as f:
        for line in f:
            record = parse_winch_line(line)
            if record is not None:
                records.append(record)
    return records


register_sensor_processor(SENSOR_TYPE_WINCH, winch_descriptor_processor)
register_raw_processor(SENSOR_ID_WINCH, winch_raw_processor)
