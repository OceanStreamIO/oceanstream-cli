"""Run an ingest spec: stage the raw files, process them, upload the products, write STAC.

Echosounder days are processed one at a time with the same per-day step as on the HPC cluster
(``hpc.node.run_day``: ``process_from_raw.py`` into local scratch), then pushed to
``<output>/<day>/`` and catalogued with ``stac.publish``, so products look the same wherever
they were made. A finished day leaves ``runs/<run>/days/<day>.done``: a restarted Job skips it.
Positions come from the raw files, or from the campaign's processed track data when the spec
says so (``positions: track``), passed to the pipeline a day at a time as ``--gps-dir``.

Track, ADCP and multibeam data are processed with their modules into local scratch (multibeam
a day at a time, with the previous day's last file for pings past midnight) and uploaded at
the end. Track and ADCP runs rebuild their products from every raw file, so their upload also
removes what an earlier run left in the products folder; echosounder and multibeam runs may
cover some days only, and keep the other days' products. The campaign's root Collection is then
rebuilt from the Collections of every kind of data it has.
"""

from __future__ import annotations

import gzip
import json
import os
import posixpath
import shutil
import subprocess
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import events, storage
from .scan import day_of, kind_of, magic, scan
from .spec import DATA_TYPES, EchodataOptions, IngestSpec

if TYPE_CHECKING:
    import pandas as pd

RUN_SCHEMA = "oceanstream.ingest-run/v1"
# Where each kind of data keeps its Collection, under its products prefix.
CHILD_COLLECTION = {"geotrack": "stac/collection.json"}
# Exit codes of `oceanstream ingest run`.
EXIT_OK, EXIT_FAILED, EXIT_PARTIAL = 0, 1, 3


class IngestError(RuntimeError):
    """A run cannot go on; the message says why and what to do."""


@dataclass
class Context:
    spec: IngestSpec
    s3: Any
    work: Path
    code_dir: Path | None = None
    runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run
    parts: list[dict[str, Any]] = field(default_factory=list)

    @property
    def bucket(self) -> str:
        return self.spec.storage.bucket

    def part(self, name: str, status: str, **extra: Any) -> None:
        self.parts.append({"part": name, "status": status, **extra})
        events.emit("part", part=name, status=status, **extra)


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def code_dir() -> Path:
    """The oceanstream-cli checkout holding ``scripts/batch_processing`` (the echodata pipeline)."""
    from oceanstream.hpc.node import PIPELINE  # noqa: PLC0415

    candidates = (
        [Path(os.environ["OCEANSTREAM_CODE_DIR"])] if os.environ.get("OCEANSTREAM_CODE_DIR") else []
    )
    candidates.append(Path(__file__).resolve().parents[2])
    for c in candidates:
        if (c / PIPELINE).is_file():
            return c
    raise IngestError(
        f"{PIPELINE} not found: set OCEANSTREAM_CODE_DIR to an oceanstream-cli checkout "
        "(the ingest image has it in /opt/oceanstream-cli)"
    )


def _flat_names(keys: list[str], what: str) -> None:
    """Refuse files that would land on one another when staged into one folder."""
    dupes = sorted(n for n, c in Counter(k.rsplit("/", 1)[-1] for k in keys).items() if c > 1)
    if dupes:
        raise IngestError(
            f"{what} files with the same name sit in different folders "
            f"({', '.join(dupes[:5])}); give them distinct names or start one run per folder"
        )


def _public_products_base(spec: IngestSpec) -> str:
    if not spec.stac.public_base:
        return ""
    rel = spec.output_prefix[len(spec.campaign_prefix) + 1 :]
    return f"{spec.stac.public_base.rstrip('/')}/{rel}"


# ── Track and underway data ───────────────────────────────────────────────────


@contextmanager
def _env(values: dict[str, str]) -> Iterator[None]:
    """Set environment variables for the length of the block."""
    saved = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@contextmanager
def _geotrack_settings(work: Path) -> Iterator[None]:
    """STAC on, and the module's campaign and file records kept in scratch, for this run only."""
    from oceanstream.config.settings import Settings  # noqa: PLC0415

    saved = {
        k: getattr(Settings, k)
        for k in ("SEMANTIC_ENABLE", "SEMANTIC_GENERATE_STAC", "METADATA_DIR")
    }
    Settings.SEMANTIC_ENABLE = True
    Settings.SEMANTIC_GENERATE_STAC = True
    Settings.METADATA_DIR = work / "metadata"
    try:
        with _env({"OCEANSTREAM_CAMPAIGNS_DIR": str(work / "campaigns")}):
            yield
    finally:
        for k, v in saved.items():
            setattr(Settings, k, v)


def finish_geotrack_collection(path: Path, spec: IngestSpec) -> None:
    """Give the module's Collection the campaign's id, title and licence, and item links."""
    from oceanstream.stac import products  # noqa: PLC0415

    data = json.loads(path.read_text())
    meta = spec.stac.metadata()
    meta["title"] = f"{spec.stac.title or spec.campaign_id}: track and underway data"
    meta.pop("description", None)  # the module describes the measurements; keep that
    links = [ln for ln in data.get("links", []) if ln.get("rel") not in ("items", "item", "self")]
    links += [
        {"rel": "item", "href": f"./items/{p.name}", "type": "application/geo+json"}
        for p in sorted((path.parent / "items").glob("*.json"))
    ]
    data["links"] = links
    data["id"] = f"{spec.campaign_id}-geotrack"
    path.write_text(json.dumps(products.with_metadata(data, meta), indent=1) + "\n")


def run_geotrack(ctx: Context) -> None:
    from oceanstream.geotrack.processor import convert  # noqa: PLC0415
    from oceanstream.providers import detect_or_get_provider  # noqa: PLC0415

    spec, opts = ctx.spec, ctx.spec.typed_options
    keys = [
        k
        for k, _ in storage.iter_objects(ctx.s3, ctx.bucket, spec.source_prefix)
        if kind_of(k) == ("geotrack", "track")
    ]
    if not keys:
        raise IngestError(
            f"No track files (.csv, .geocsv, NMEA .txt, CTD .hex, or a .tar.gz of them) "
            f"under {spec.source_prefix}/"
        )
    _flat_names(keys, "Track")
    raw, out = ctx.work / "raw", ctx.work / "out"
    events.emit("stage", part="all", files=len(keys))
    storage.download(ctx.s3, ctx.bucket, keys, raw)  # flat: the converter reads one folder
    first = next(
        (p for p in sorted(raw.iterdir()) if p.suffix.lower() in (".csv", ".geocsv", ".txt")),
        None,
    )
    provider = detect_or_get_provider(opts.provider, first)
    with _geotrack_settings(ctx.work):
        convert(
            provider=provider,
            input_source=raw,
            output_dir=str(out),
            campaign_id=spec.campaign_id,
            platform_id=opts.platform_id,
            yes=True,
            generate_pmtiles=opts.pmtiles,
            force_reprocess=True,
            fill_positions_max_gap_minutes=opts.fill_positions_max_gap_minutes,
        )
    result = out / spec.campaign_id
    if not result.is_dir() or not any(result.rglob("*.parquet")):
        raise IngestError(
            f"The track conversion wrote no data for {spec.campaign_id}: check that the "
            "files are track or underway records, or name the provider in the options"
        )
    coll = result / CHILD_COLLECTION["geotrack"]
    if coll.exists():
        finish_geotrack_collection(coll, spec)
    # The run rebuilds the whole track dataset from every raw file, and the converter names its
    # Parquet files at random: an earlier run's files would stay beside these and be read again.
    files, size, removed = storage.replace_tree(ctx.s3, ctx.bucket, result, spec.output_prefix)
    events.emit("upload", part="all", files=files, bytes=size, removed=removed)
    ctx.part("all", "ok", provider=provider.name, removed=removed)


# ── ADCP ──────────────────────────────────────────────────────────────────────


def run_adcp(ctx: Context) -> None:
    from oceanstream.adcp import process  # noqa: PLC0415
    from oceanstream.providers import get_provider  # noqa: PLC0415
    from oceanstream.stac import products  # noqa: PLC0415

    spec, opts = ctx.spec, ctx.spec.typed_options
    keys = [
        k
        for k, _ in storage.iter_objects(ctx.s3, ctx.bucket, spec.source_prefix)
        if kind_of(k)[1] == "raw"
    ]
    keys = [k for k in keys if magic(storage.head_bytes(ctx.s3, ctx.bucket, k)) == "RDI"]
    if not keys:
        raise IngestError(f"No Teledyne RDI .raw files under {spec.source_prefix}/")
    _flat_names(keys, "ADCP")
    raw, out = ctx.work / "raw", ctx.work / "out"
    events.emit("stage", part="all", files=len(keys))
    storage.download(ctx.s3, ctx.bucket, keys, raw)  # flat: the module reads one folder
    process(
        provider=get_provider("generic"),
        input_dir=raw,
        output_dir=out,
        transducer_depth=opts.transducer_depth_m,
        ensemble_interval=opts.ensemble_interval_s,
    )
    if not any(out.glob("*.nc")):
        raise IngestError("The ADCP processing wrote no files; see the log above for the reason")
    coll, items = products.adcp_collection(out, spec.campaign_id, metadata=spec.stac.metadata())
    products.write(out, coll, items)
    # Rebuilt from every raw file: a product whose raw file is gone goes too.
    files, size, removed = storage.replace_tree(ctx.s3, ctx.bucket, out, spec.output_prefix)
    events.emit("upload", part="all", files=files, bytes=size, removed=removed)
    ctx.part("all", "ok", files=len(items), removed=removed)


# ── Multibeam ─────────────────────────────────────────────────────────────────


def day_files(keys: list[str], day: str) -> list[str]:
    """The day's files, and the previous day's last one (its pings may run past midnight)."""
    named = sorted(keys, key=lambda k: k.rsplit("/", 1)[-1])
    mine = [k for k in named if day_of(k) == day]
    before = [k for k in named if (d := day_of(k)) and d < day]
    return ([before[-1]] if before else []) + mine


def _gunzip_all(folder: Path) -> None:
    for gz in folder.rglob("*.all.gz"):
        with gzip.open(gz, "rb") as src, open(gz.with_suffix(""), "wb") as dst:
            shutil.copyfileobj(src, dst)
        gz.unlink()


def run_multibeam(ctx: Context) -> None:
    from oceanstream import multibeam  # noqa: PLC0415
    from oceanstream.providers import get_provider  # noqa: PLC0415
    from oceanstream.stac import products  # noqa: PLC0415

    spec, opts = ctx.spec, ctx.spec.typed_options
    keys = [
        k
        for k, _ in storage.iter_objects(ctx.s3, ctx.bucket, spec.source_prefix)
        if kind_of(k)[1] in ("all", "all.gz")
    ]
    if not keys:
        raise IngestError(f"No Kongsberg .all files under {spec.source_prefix}/")
    _flat_names(keys, "Multibeam")
    days = opts.days or sorted({d for k in keys if (d := day_of(k))})
    if not days:
        raise IngestError(
            "No day could be read from the .all file names (expected _YYYYMMDD_HHMMSS); "
            "name the days in the options"
        )
    out = ctx.work / "out"
    provider = get_provider("generic")
    done = []
    for day in days:
        day_keys = day_files(keys, day)
        if not any(day_of(k) == day for k in day_keys):
            ctx.part(day, "no-input")
            continue
        raw = ctx.work / "raw" / day
        events.emit("stage", part=day, files=len(day_keys))
        storage.download(ctx.s3, ctx.bucket, day_keys, raw)
        _gunzip_all(raw)
        try:
            multibeam.process(
                provider=provider,
                input_dir=raw,
                output_dir=out,
                days=[day],
                resolution=opts.resolution_m,
            )
        except (ValueError, FileNotFoundError, RuntimeError) as e:
            ctx.part(day, "failed", reason=str(e))
            continue
        finally:
            shutil.rmtree(raw, ignore_errors=True)
        if (out / "summaries" / f"{day}.json").exists():
            ctx.part(day, "ok")
            done.append(day)
        else:
            ctx.part(day, "no-products")
    if not done:
        raise IngestError("No day produced a grid; see the reasons above")
    if opts.mosaic:
        events.emit("stage", part="mosaic", days=len(done))
        multibeam.process(
            provider=provider,
            input_dir=None,
            output_dir=out,
            mosaic=True,
            tiles=opts.tiles,
            depth_colours=tuple(opts.depth_colours),
        )
        ctx.part("mosaic", "ok")
    coll, items = products.multibeam_collection(
        out, spec.campaign_id, metadata=spec.stac.metadata()
    )
    products.write(out, coll, items)
    files, size = storage.upload_tree(ctx.s3, ctx.bucket, out, spec.output_prefix)
    events.emit("upload", part="all", files=files, bytes=size)


# ── Echosounder ───────────────────────────────────────────────────────────────


def pipeline_args(opts: EchodataOptions) -> list[str]:
    args = ["--waveform-mode", opts.waveform_mode, "--encode-mode", opts.encode_mode]
    if opts.expected_categories:
        args += ["--expected-categories", opts.expected_categories]
    if opts.preset:
        args += ["--preset", opts.preset]
    return [*args, *opts.pipeline_args]


# The track module's folders that hold no positions
TRACK_EXTRAS = ("stac/", "tiles/", "heatmaps/")
# Positions kept on either side of a day, as process_from_raw.py keeps them
TRACK_MARGIN_HOURS = 2


def track_positions(ctx: Context, platform: str) -> pd.DataFrame:
    """time (UTC), latitude and longitude of the campaign's processed track data, for
    *platform* (its ``platform_id``; empty: the only one there is)."""
    import pandas as pd  # noqa: PLC0415
    import pyarrow.parquet as pq  # noqa: PLC0415

    prefix = f"{ctx.spec.campaign_prefix}/products/geotrack"
    keys = [
        k
        for k, _ in storage.iter_objects(ctx.s3, ctx.bucket, prefix)
        if k.endswith(".parquet") and not k[len(prefix) + 1 :].startswith(TRACK_EXTRAS)
    ]
    if not keys:
        raise IngestError(
            "The campaign has no processed track data to take positions from: process its "
            "track files first, or take the positions from the echosounder files"
        )
    dest = ctx.work / "track"
    storage.download(ctx.s3, ctx.bucket, keys, dest, strip=prefix)
    wanted = ("time", "latitude", "longitude", "platform_id")
    frames = [
        pq.read_table(p, columns=[c for c in wanted if c in pq.read_schema(p).names]).to_pandas()
        for p in sorted(dest.rglob("*.parquet"))
    ]
    shutil.rmtree(dest, ignore_errors=True)
    df = pd.concat(frames, ignore_index=True)
    missing = sorted({"time", "latitude", "longitude"} - set(df.columns))
    if missing:
        raise IngestError(f"The track data has no {', '.join(missing)} column")
    names = sorted(df["platform_id"].dropna().astype(str).unique()) if "platform_id" in df else []
    if platform:
        if platform not in names:
            raise IngestError(
                f"The track data has no platform {platform!r}; it has "
                f"{', '.join(names) if names else 'no platform names'}"
            )
        df = df[df["platform_id"].astype(str) == platform]
    elif len(names) > 1:
        raise IngestError(
            f"The track data holds {len(names)} platforms ({', '.join(names)}): name the one "
            "that carried the echosounder"
        )
    df = df[["time", "latitude", "longitude"]].assign(time=pd.to_datetime(df["time"], utc=True))
    return df.dropna().sort_values("time").drop_duplicates("time").reset_index(drop=True)


def day_positions(track: pd.DataFrame, day: str, dest: Path) -> int:
    """Write the track's positions around *day* to *dest*/track.parquet, for the pipeline's
    ``--gps-dir``; returns how many fall inside the day (none: nothing is written)."""
    import pandas as pd  # noqa: PLC0415

    start = pd.Timestamp(day, tz="UTC")
    end = start + pd.Timedelta(days=1)
    inside = int(((track["time"] >= start) & (track["time"] < end)).sum())
    if inside:
        margin = pd.Timedelta(hours=TRACK_MARGIN_HOURS)
        near = track[(track["time"] >= start - margin) & (track["time"] < end + margin)]
        dest.mkdir(parents=True, exist_ok=True)
        near.to_parquet(dest / "track.parquet", index=False)
    return inside


def run_echodata(ctx: Context) -> None:  # noqa: PLR0915
    from oceanstream.hpc.node import NO_PRODUCTS, DayRun, run_day  # noqa: PLC0415

    spec, opts = ctx.spec, ctx.spec.typed_options
    objects = [k for k, _ in storage.iter_objects(ctx.s3, ctx.bucket, spec.source_prefix)]
    raws = [k for k in objects if kind_of(k)[1] == "raw"]
    if not raws:
        raise IngestError(f"No echosounder .raw files under {spec.source_prefix}/")
    _flat_names(raws, "Echosounder")
    companions = [k for k in objects if kind_of(k)[1] == "companion"]
    days = opts.days or sorted({d for k in raws if (d := day_of(k))})
    if not days:
        raise IngestError(
            "No day could be read from the .raw file names (expected D<yyyymmdd>-T<hhmmss>); "
            "name the days in the options"
        )
    code = ctx.code_dir or code_dir()
    track = track_positions(ctx, opts.track_platform) if opts.positions == "track" else None
    done: list[str] = []
    for day in days:
        marker = f"{spec.run_prefix()}/days/{day}.done"
        if storage.exists(ctx.s3, ctx.bucket, marker):
            ctx.part(day, "skipped", reason="done in an earlier attempt of this run")
            done.append(day)
            continue
        day_raws = [k for k in raws if day_of(k) == day]
        if not day_raws:
            ctx.part(day, "no-input")
            continue
        stems = {k.rsplit(".", 1)[0] for k in day_raws}
        day_keys = day_raws + [k for k in companions if k.rsplit(".", 1)[0] in stems]
        run = DayRun(
            cruise=spec.campaign_id,
            day=day,
            container="echodata",
            raw_root=ctx.work / "raw",
            products_root=ctx.work / "products",
            job_tmp=ctx.work / "tmp",
            code_dir=code,
            dask_workers=opts.dask_workers,
            dask_memory=opts.dask_memory,
        )
        args: list[str] = pipeline_args(opts)
        where: dict[str, Any] = {}
        gps = ctx.work / "gps" / day
        if track is not None:
            # A day with no track points keeps the files' own positions (often none): the
            # pipeline would otherwise extend the nearest day's track over it.
            points = day_positions(track, day, gps)
            where = {"positions": "track" if points else "missing", "track_points": points}
            if points:
                args = [*args, "--gps-dir", str(gps)]
        events.emit("stage", part=day, files=len(day_keys))
        storage.download(ctx.s3, ctx.bucket, day_keys, run.raw_dir)
        try:
            rc = run_day(run, args, runner=ctx.runner)
        finally:
            shutil.rmtree(run.raw_dir, ignore_errors=True)
            shutil.rmtree(gps, ignore_errors=True)
        products_dir = run.products_root / run.container / day
        if rc == 0 and products_dir.is_dir():
            files, size = storage.upload_tree(
                ctx.s3, ctx.bucket, products_dir, f"{spec.output_prefix}/{day}"
            )
            shutil.rmtree(products_dir, ignore_errors=True)
            ctx.s3.put_object(Bucket=ctx.bucket, Key=marker, Body=_now().encode())
            events.emit("upload", part=day, files=files, bytes=size)
            ctx.part(day, "ok", **where)
            done.append(day)
        elif rc == NO_PRODUCTS:
            ctx.part(day, "no-products", **where)
        else:
            ctx.part(day, "failed", exit_code=rc, **where)
    if not done:
        raise IngestError("No day produced products; see the pipeline log above")

    from oceanstream.stac.publish import publish  # noqa: PLC0415

    with _env(storage.fsspec_env(spec.storage)):  # s3fs: the bucket's addressing style
        publish(
            f"s3://{ctx.bucket}/{spec.output_prefix}",
            spec.campaign_id,
            done,
            run_id=spec.run_id,
            metadata=spec.stac.metadata(),
            title=f"{spec.stac.title or spec.campaign_id}: echosounder backscatter",
            public_base=_public_products_base(spec),
            endpoint=spec.storage.endpoint,
            collection_id=f"{spec.campaign_id}-echodata",  # the campaign's own id is the root's
        )
    events.emit("stac", part="echodata", days=len(done))


RUNNERS: dict[str, Callable[[Context], None]] = {
    "geotrack": run_geotrack,
    "echodata": run_echodata,
    "adcp": run_adcp,
    "multibeam": run_multibeam,
}


# ── Campaign ──────────────────────────────────────────────────────────────────


def child_collection_key(spec: IngestSpec, data_type: str) -> str:
    prefix = (
        spec.output_prefix
        if data_type == spec.data_type
        else f"{spec.campaign_prefix}/products/{data_type}"
    )
    return f"{prefix}/{CHILD_COLLECTION.get(data_type, 'collection.json')}"


def settle_items(ctx: Context, key: str, child: dict[str, Any], root_key: str) -> None:
    """Point each Item of the Collection at *key* to that Collection, by id and by link, and
    to the campaign's root. The modules write their Items for a tree of their own: the track
    module's name a Collection after the provider, and publish() makes the echosounder
    Collection an Item's root, as it is on MN5."""
    here = posixpath.dirname(key)
    for ln in child.get("links", []):
        href = ln.get("href", "")
        if ln.get("rel") != "item" or "://" in href or href.startswith("/"):
            continue
        item_key = posixpath.normpath(posixpath.join(here, href))
        item = storage.get_json(ctx.s3, ctx.bucket, item_key)
        if not item:
            continue
        at = posixpath.dirname(item_key)
        up = posixpath.relpath(key, at)
        links = [
            x for x in item.get("links", []) if x.get("rel") not in ("collection", "parent", "root")
        ]
        links += [
            {"rel": "collection", "href": up, "type": "application/json"},
            {"rel": "parent", "href": up, "type": "application/json"},
            {"rel": "root", "href": posixpath.relpath(root_key, at), "type": "application/json"},
        ]
        settled = {**item, "collection": child["id"], "links": links}
        if settled != item:
            storage.put_json(ctx.s3, ctx.bucket, item_key, settled)


def refresh_campaign_collection(ctx: Context) -> list[str]:
    """Rebuild ``<campaign>/collection.json`` from the Collections of every kind of data, and
    point each of those, and their Items, back at it."""
    from oceanstream.stac import products  # noqa: PLC0415

    spec = ctx.spec
    root_key = f"{spec.campaign_prefix}/collection.json"
    children = []
    for t in DATA_TYPES:
        key = child_collection_key(spec, t)
        child = storage.get_json(ctx.s3, ctx.bucket, key)
        if not child:
            continue
        children.append((t, f"./{key[len(spec.campaign_prefix) + 1 :]}", child))
        up = posixpath.relpath(root_key, posixpath.dirname(key))
        links = [ln for ln in child.get("links", []) if ln.get("rel") not in ("parent", "root")]
        links += [
            {"rel": "parent", "href": up, "type": "application/json"},
            {"rel": "root", "href": up, "type": "application/json"},
        ]
        if links != child.get("links"):
            storage.put_json(ctx.s3, ctx.bucket, key, {**child, "links": links})
        settle_items(ctx, key, child, root_key)
    root = products.campaign_collection(
        spec.campaign_id, children, metadata=spec.stac.metadata(), public_base=spec.stac.public_base
    )
    storage.put_json(ctx.s3, ctx.bucket, root_key, root)
    return [t for t, _, _ in children]


def run(
    spec: IngestSpec,
    work_dir: Path,
    *,
    s3: Any = None,
    code: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
) -> dict[str, Any]:
    """Run *spec*; returns the run's manifest, also written to ``runs/<run>/run-manifest.json``.

    Its ``status`` is ``succeeded``, ``partial`` (some days failed) or ``failed`` (``error``
    says why). An unexpected exception is recorded the same way, then raised again.
    """
    from oceanstream import __version__  # noqa: PLC0415

    ctx = Context(
        spec=spec,
        s3=s3 or storage.client(spec.storage),
        work=Path(work_dir),
        code_dir=code,
        runner=runner,
    )
    ctx.work.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "schema": RUN_SCHEMA,
        "run_id": spec.run_id,
        "campaign_id": spec.campaign_id,
        "data_type": spec.data_type,
        "started": _now(),
        "software": {
            "oceanstream": __version__,
            "revision": os.environ.get("OCEANSTREAM_REVISION", ""),
        },
        "spec": spec.model_dump(mode="json", by_alias=True),
    }
    manifest_key = f"{spec.run_prefix()}/run-manifest.json"
    events.emit("start", run_id=spec.run_id, campaign_id=spec.campaign_id, data_type=spec.data_type)

    def finish(status: str, error: str = "") -> dict[str, Any]:
        if error:
            events.emit("error", message=error)
        manifest.update(status=status, error=error, parts=ctx.parts, ended=_now())
        storage.put_json(ctx.s3, ctx.bucket, manifest_key, manifest)
        events.emit("done", status=status, parts=len(ctx.parts))
        return manifest

    try:
        inventory = scan(ctx.s3, ctx.bucket, spec.source_prefix)
        manifest["inventory"] = {k: inventory[k] for k in ("files", "bytes", "types", "warnings")}
        events.emit(
            "scan",
            files=inventory["files"],
            bytes=inventory["bytes"],
            types=sorted(inventory["types"]),
            warnings=inventory["warnings"],
        )
        RUNNERS[spec.data_type](ctx)
        manifest["collections"] = refresh_campaign_collection(ctx)
        events.emit("stac", part="campaign", children=manifest["collections"])
    except IngestError as e:
        return finish("failed", str(e))
    except Exception as e:
        finish("failed", f"{type(e).__name__}: {e}")
        raise
    return finish("partial" if any(p["status"] == "failed" for p in ctx.parts) else "succeeded")


def exit_code(manifest: dict[str, Any]) -> int:
    return {"succeeded": EXIT_OK, "partial": EXIT_PARTIAL}.get(
        manifest.get("status", ""), EXIT_FAILED
    )
