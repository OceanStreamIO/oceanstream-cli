"""What raw data is under a prefix: which kinds, how many files and bytes, which days.

Names decide most files. A ``.raw`` file is either a Simrad EK echosounder file or a Teledyne
RDI ADCP file, so the first bytes of a sample of them decide: an EK80 file starts with an
``XML0`` datagram, an EK60/ES60/ES70 file with ``CON0``, an RDI ensemble with ``0x7F 0x7F``.
Days come from the names (``D20260501-T000000`` for EK files, ``_20260501_123456`` for
Kongsberg ``.all`` files).
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from .storage import head_bytes, iter_objects

SCHEMA = "oceanstream.ingest-scan/v1"
LIST_CAP = 100

_EK_DAY = re.compile(r"D(\d{4})(\d{2})(\d{2})-T\d{6}")
_KM_DAY = re.compile(r"(?:^|[_-])(\d{4})(\d{2})(\d{2})[_-]\d{6}")

# What the track converter reads from a folder: CSV and GeoCSV, NMEA logged as .txt, SeaBird
# CTD .hex, and tar archives of those (R2R).
GEOTRACK_EXT = (".csv", ".geocsv", ".txt", ".hex", ".tar.gz", ".tgz")
GEOTRACK_OTHER_EXT = (".nmea", ".zip")
EK_COMPANION_EXT = (".idx", ".bot", ".out")
RDI_OTHER_EXT = (".enr", ".ens", ".enx", ".sta", ".lta", ".000", ".pd0")


def magic(head: bytes) -> str | None:
    """The instrument a ``.raw`` file's first bytes belong to: EK80, EK60, RDI, or None."""
    if head[4:8] == b"XML0":
        return "EK80"
    if head[4:8] == b"CON0":
        return "EK60"
    if head[:2] == b"\x7f\x7f":
        return "RDI"
    return None


def day_of(name: str) -> str | None:
    """The day in an EK or Kongsberg file name, as YYYY-MM-DD."""
    base = name.rsplit("/", 1)[-1]
    m = _EK_DAY.search(base) or _KM_DAY.search(base)
    if not m:
        return None
    y, mo, d = m.groups()
    if not ("01" <= mo <= "12" and "01" <= d <= "31"):
        return None
    return f"{y}-{mo}-{d}"


# File name endings, in the order they are tried, and the (data type, kind) they mean.
KINDS: tuple[tuple[tuple[str, ...], tuple[str | None, str]], ...] = (
    ((".raw",), (None, "raw")),
    (EK_COMPANION_EXT, ("echodata", "companion")),
    ((".all",), ("multibeam", "all")),
    ((".all.gz",), ("multibeam", "all.gz")),
    ((".wcd",), ("multibeam", "watercolumn")),
    ((".kmall",), ("multibeam", "kmall")),
    (RDI_OTHER_EXT, ("adcp", "rdi-other")),
    ((".ad2cp",), ("adcp", "ad2cp")),
    (GEOTRACK_EXT, ("geotrack", "track")),
    (GEOTRACK_OTHER_EXT, ("geotrack", "track-other")),
    ((".xml",), ("echodata", "calibration")),
)


def kind_of(key: str) -> tuple[str | None, str]:
    """(data type, kind) by name. ``raw`` files need :func:`magic` to get their data type."""
    name = key.rsplit("/", 1)[-1].lower()
    return next((kind for ends, kind in KINDS if name.endswith(ends)), (None, "other"))


# Kinds a run reads; the others are reported, not processed.
PROCESSED = {
    ("echodata", "raw"),
    ("echodata", "companion"),
    ("adcp", "raw"),
    ("multibeam", "all"),
    ("multibeam", "all.gz"),
    ("geotrack", "track"),
}
UNSUPPORTED = {
    "kmall": "Kongsberg .kmall is not read yet; only .all",
    "rdi-other": "only RDI .raw files are read; rename or convert VMDAS/WinRiver files",
    "ad2cp": "Nortek .ad2cp files are not processed by the ADCP module yet",
    "watercolumn": "water-column .wcd files are kept but not processed",
    "track-other": "track data is read from .csv, .geocsv, NMEA .txt, .hex and .tar.gz files; "
    "rename .nmea files to .txt and repack .zip archives as .tar.gz",
}


def _sample(keys: list[str], n: int) -> list[str]:
    if len(keys) <= n:
        return keys
    step = len(keys) / n
    return [keys[int(i * step)] for i in range(n)]


def scan(  # noqa: PLR0912, PLR0915 - one pass over the listing
    s3: Any, bucket: str, prefix: str, *, sample: int = 20, max_magic: int = 2000
) -> dict[str, Any]:
    """Inventory of the raw data under *prefix*."""
    objects = list(iter_objects(s3, bucket, prefix))
    raws = [k for k, _ in objects if kind_of(k)[1] == "raw"]
    raw_type: dict[str, str | None] = {}
    warnings: list[str] = []
    if raws:
        seen = {k: magic(head_bytes(s3, bucket, k)) for k in _sample(raws, sample)}
        found = set(seen.values())
        if len(found) == 1 and None not in found:
            only = found.pop()
            raw_type = dict.fromkeys(raws, only)
        else:
            raw_type = {k: magic(head_bytes(s3, bucket, k)) for k in raws[:max_magic]}
            if len(raws) > max_magic:
                warnings.append(
                    f"{len(raws)} .raw files of mixed kinds: only the first "
                    f"{max_magic} were checked"
                )
            if len({v for v in raw_type.values() if v}) > 1:
                warnings.append(
                    ".raw files of more than one instrument are mixed under this prefix"
                )

    types: dict[str, dict[str, Any]] = {}
    unsupported: list[dict[str, Any]] = []
    unrecognised: list[dict[str, Any]] = []
    n_unrecognised = 0
    for key, size in objects:
        data_type, kind = kind_of(key)
        instrument = None
        if kind == "raw":
            instrument = raw_type.get(key)
            data_type = {"EK80": "echodata", "EK60": "echodata", "RDI": "adcp"}.get(
                instrument or ""
            )
        if data_type is None:
            n_unrecognised += 1
            if len(unrecognised) < LIST_CAP:
                unrecognised.append({"key": key, "size": size})
            continue
        if kind in UNSUPPORTED:
            if len(unsupported) < LIST_CAP:
                unsupported.append({"key": key, "size": size, "reason": UNSUPPORTED[kind]})
        t = types.setdefault(
            data_type,
            {"files": 0, "bytes": 0, "processed_files": 0, "days": {}, "instruments": Counter()},
        )
        t["files"] += 1
        t["bytes"] += size
        if (data_type, kind) in PROCESSED:
            t["processed_files"] += 1
            day = day_of(key) if data_type in ("echodata", "multibeam") else None
            if day and kind in ("raw", "all", "all.gz"):
                d = t["days"].setdefault(day, {"files": 0, "bytes": 0})
                d["files"] += 1
                d["bytes"] += size
        if instrument:
            t["instruments"][instrument] += 1
        if kind == "all.gz":
            t.setdefault("notes", set()).add("gzipped .all files are unzipped when staged")

    for name, t in types.items():
        t["days"] = dict(sorted(t["days"].items()))
        t["instruments"] = dict(t["instruments"])
        t["notes"] = sorted(t.get("notes", set()))
        if name in ("echodata", "multibeam") and t["processed_files"] and not t["days"]:
            warnings.append(f"{name}: no day could be read from the file names")
    for kind, reason in UNSUPPORTED.items():
        if any(u["reason"] == reason for u in unsupported):
            warnings.append(reason)

    return {
        "schema": SCHEMA,
        "bucket": bucket,
        "prefix": prefix.rstrip("/") + "/",
        "files": len(objects),
        "bytes": sum(s for _, s in objects),
        "types": dict(sorted(types.items())),
        "unsupported": unsupported,
        "unrecognised": unrecognised,
        "unrecognised_count": n_unrecognised,
        "warnings": warnings,
    }
