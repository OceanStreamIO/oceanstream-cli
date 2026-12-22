"""`oceanstream ingest run` against an in-memory bucket, with the processing modules faked."""

from __future__ import annotations

import gzip
import io
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from oceanstream.config.settings import Settings
from oceanstream.ingest import run as ingest_run
from oceanstream.stac import products

from .conftest import BUCKET, EK80, RDI, ROOT, FakeS3, make_spec

SOUNDINGS = 10
CITE = {"rel": "cite-as", "href": "https://doi.org/10.1/x"}
DEPTH_CELLS = 4


def _json(s3: FakeS3, key: str) -> Any:
    return json.loads(s3.objects[key])


def _pipeline(
    fail: tuple[str, ...] = (), empty: tuple[str, ...] = ()
) -> tuple[Any, list[tuple[str, list[str], list[str]]]]:
    """A stand-in for process_from_raw.py: writes a day's products where run_day looks for them."""
    calls: list[tuple[str, list[str], list[str]]] = []

    def runner(
        cmd: list[str], cwd: str, env: dict[str, str], check: bool
    ) -> subprocess.CompletedProcess[Any]:
        day = cmd[cmd.index("--start-date") + 1]
        staged = sorted(p.name for p in Path(cmd[cmd.index("--raw-dir") + 1]).iterdir())
        calls.append((day, cmd, staged))
        if day in fail:
            return subprocess.CompletedProcess(cmd, 1)
        if day not in empty:
            out = Path(cmd[cmd.index("--local-save") + 1]) / "echodata" / day
            (out / "Sv.zarr").mkdir(parents=True)
            (out / "Sv.zarr" / ".zattrs").write_text("{}")
            (out / "echogram.png").write_bytes(b"png")
        return subprocess.CompletedProcess(cmd, 0)

    return runner, calls


@pytest.fixture
def fake_publish(monkeypatch: pytest.MonkeyPatch, s3: FakeS3) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def publish(
        root_url: str, cruise_id: str, days: list[str] | None = None, **kw: Any
    ) -> dict[str, Any]:
        seen.update(
            root_url=root_url,
            cruise_id=cruise_id,
            days=days,
            addressing=os.environ.get("OCEANSTREAM_S3_ADDRESSING_STYLE"),
            **kw,
        )
        out, cid = root_url.removeprefix(f"s3://{BUCKET}/"), kw.get("collection_id") or cruise_id
        coll = {
            "type": "Collection",
            "id": cid,
            "title": "Echosounder",
            "extent": {
                "spatial": {"bbox": [[1.0, 2.0, 3.0, 4.0]]},
                "temporal": {"interval": [["2026-05-01T00:00:00Z", "2026-05-01T23:00:00Z"]]},
            },
            "links": [{"rel": "self", "href": "collection.json"}]
            + [{"rel": "item", "href": f"./{d}/item.json"} for d in days or []],
        }
        for d in days or []:  # as publish() writes them, with the echosounder Collection as root
            up = [
                {"rel": r, "href": "../collection.json"} for r in ("collection", "parent", "root")
            ]
            item = {"type": "Feature", "id": f"{cruise_id}_{d}", "collection": cid, "links": up}
            s3.objects[f"{out}/{d}/item.json"] = json.dumps(item).encode()
        s3.objects[f"{out}/collection.json"] = json.dumps(coll).encode()
        return coll

    monkeypatch.setattr("oceanstream.stac.publish.publish", publish)
    return seen


def _echo_bucket(s3: FakeS3) -> None:
    src = f"{ROOT}/raw/echodata"
    s3.objects.update(
        {
            f"{src}/D20260501-T000000.raw": EK80,
            f"{src}/D20260501-T000000.idx": b"idx",
            f"{src}/D20260502-T000000.raw": EK80,
            f"{src}/D20260503-T000000.raw": EK80,
        }
    )


def test_echodata_runs_day_by_day_and_resumes(
    tmp_path: Path, s3: FakeS3, fake_publish: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OCEANSTREAM_S3_ADDRESSING_STYLE", raising=False)
    _echo_bucket(s3)
    spec = make_spec("echodata", {"preset": "tpos-sd-2023"})
    runner, calls = _pipeline(fail=("2026-05-03",), empty=("2026-05-02",))
    manifest = ingest_run.run(spec, tmp_path / "w1", s3=s3, code=tmp_path, runner=runner)

    assert (
        manifest["status"] == "partial"
        and ingest_run.exit_code(manifest) == ingest_run.EXIT_PARTIAL
    )
    assert [(p["part"], p["status"]) for p in manifest["parts"]] == [
        ("2026-05-01", "ok"),
        ("2026-05-02", "no-products"),
        ("2026-05-03", "failed"),
    ]
    day1 = calls[0]
    assert day1[2] == ["D20260501-T000000.idx", "D20260501-T000000.raw"]
    assert day1[1][-6:] == [
        "--waveform-mode",
        "CW",
        "--encode-mode",
        "complex",
        "--preset",
        "tpos-sd-2023",
    ]
    out = f"{ROOT}/products/echodata"
    assert s3.under(f"{out}/2026-05-01/") == [
        f"{out}/2026-05-01/Sv.zarr/.zattrs",
        f"{out}/2026-05-01/echogram.png",
        f"{out}/2026-05-01/item.json",
    ]
    assert s3.under(f"{ROOT}/runs/r1/days/") == [f"{ROOT}/runs/r1/days/2026-05-01.done"]

    assert fake_publish["root_url"] == f"s3://{BUCKET}/{out}" and fake_publish["days"] == [
        "2026-05-01"
    ]
    assert (
        fake_publish["metadata"]["license"] == "CC-BY-4.0"
        and fake_publish["title"] == "Campaign one: echosounder backscatter"
        and fake_publish["collection_id"] == "c1-echodata"
    )
    assert fake_publish["addressing"] == "virtual" and fake_publish["public_base"] == ""
    assert "OCEANSTREAM_S3_ADDRESSING_STYLE" not in os.environ

    root = _json(s3, f"{ROOT}/collection.json")
    assert root["license"] == "CC-BY-4.0" and root["title"] == "Campaign one"
    assert [ln["href"] for ln in root["links"] if ln["rel"] == "child"] == [
        "./products/echodata/collection.json"
    ]
    assert root["extent"]["spatial"]["bbox"] == [[1.0, 2.0, 3.0, 4.0]]
    child = _json(s3, f"{out}/collection.json")
    assert {ln["rel"]: ln["href"] for ln in child["links"]}["parent"] == "../../collection.json"
    assert (root["id"], child["id"]) == ("c1", "c1-echodata")
    # The day's Item keeps the echosounder Collection as parent; its root is now the
    # campaign's, as that Collection's is.
    item = _json(s3, f"{out}/2026-05-01/item.json")
    assert item["collection"] == "c1-echodata"
    assert [(ln["rel"], ln["href"]) for ln in item["links"]] == [
        ("collection", "../collection.json"),
        ("parent", "../collection.json"),
        ("root", "../../../collection.json"),
    ]
    stored = _json(s3, f"{ROOT}/runs/r1/run-manifest.json")
    assert stored["status"] == "partial" and stored["inventory"]["types"]["echodata"][
        "files"
    ] == len(s3.under(f"{ROOT}/raw/"))
    assert stored["spec"]["schema"] == "oceanstream.ingest-spec/v1"

    # The Job restarts: the finished day is skipped, the failed one runs again.
    runner, calls = _pipeline(empty=("2026-05-02",))
    manifest = ingest_run.run(spec, tmp_path / "w2", s3=s3, code=tmp_path, runner=runner)
    assert manifest["status"] == "succeeded"
    assert [c[0] for c in calls] == ["2026-05-02", "2026-05-03"]
    assert manifest["parts"][0] == {
        "part": "2026-05-01",
        "status": "skipped",
        "reason": "done in an earlier attempt of this run",
    }
    assert fake_publish["days"] == ["2026-05-01", "2026-05-03"]


def _track_data(s3: FakeS3, rows: list[tuple[str, str]]) -> None:
    """The campaign's processed track data: (platform_id, time) rows over two partitions whose
    files share a name, as the converter writes them, beside its STAC and tiles."""
    pd = pytest.importorskip("pandas")
    pytest.importorskip("pyarrow")
    out = f"{ROOT}/products/geotrack"
    parts = ("lat_bin=lat_0_2/lon_bin=lon_0_2", "lat_bin=lat_2_4/lon_bin=lon_0_2")
    for i, part in enumerate(parts):
        mine = rows[i::2]
        buf = io.BytesIO()
        pd.DataFrame(
            {
                "time": pd.to_datetime([t for _, t in mine], utc=True),
                "latitude": [1.0 + i] * len(mine),
                "longitude": [2.0] * len(mine),
                "platform_id": [p for p, _ in mine],
            }
        ).to_parquet(buf, index=False)
        s3.objects[f"{out}/{part}/9f8e-0.parquet"] = buf.getvalue()
    s3.objects[f"{out}/stac/collection.json"] = b"{}"
    s3.objects[f"{out}/tiles/track.pmtiles"] = b"pm"


def test_echodata_takes_positions_from_the_campaigns_track_data(
    tmp_path: Path, s3: FakeS3, fake_publish: dict[str, Any]
) -> None:
    pd = pytest.importorskip("pandas")
    _echo_bucket(s3)
    _track_data(
        s3,
        [
            ("sd1", "2026-04-30T21:00Z"),  # more than two hours before the first day
            ("sd1", "2026-04-30T23:00Z"),
            ("sd1", "2026-05-01T06:00Z"),
            ("sd2", "2026-05-01T07:00Z"),  # another platform
            ("sd1", "2026-05-01T18:00Z"),
            ("sd1", "2026-05-02T01:00Z"),
            ("sd1", "2026-05-02T12:00Z"),
            ("sd2", "2026-05-03T10:00Z"),
        ],
    )
    pipeline, calls = _pipeline()
    seen: dict[str, list[str]] = {}

    def runner(
        cmd: list[str], cwd: str, env: dict[str, str], check: bool
    ) -> subprocess.CompletedProcess[Any]:
        if "--gps-dir" in cmd:
            track = pd.read_parquet(Path(cmd[cmd.index("--gps-dir") + 1]) / "track.parquet")
            seen[cmd[cmd.index("--start-date") + 1]] = [
                t.strftime("%m-%dT%H") for t in track["time"]
            ]
        return pipeline(cmd, cwd, env, check)

    spec = make_spec("echodata", {"positions": "track", "track_platform": "sd1"})
    manifest = ingest_run.run(spec, tmp_path, s3=s3, code=tmp_path, runner=runner)

    assert manifest["status"] == "succeeded", manifest["error"]
    assert seen == {  # the day and two hours either side, for sd1 only
        "2026-05-01": ["04-30T23", "05-01T06", "05-01T18", "05-02T01"],
        "2026-05-02": ["05-02T01", "05-02T12"],
    }
    assert "--gps-dir" not in calls[2][1]  # no sd1 point on 3 May: the files' own positions
    assert [(p["part"], p["positions"], p["track_points"]) for p in manifest["parts"]] == [
        ("2026-05-01", "track", 2),
        ("2026-05-02", "track", 2),
        ("2026-05-03", "missing", 0),
    ]
    assert not (tmp_path / "gps").exists() or not any((tmp_path / "gps").iterdir())


@pytest.mark.parametrize(
    "options, message",
    [
        ({"positions": "track"}, "holds 2 platforms (sd1, sd2): name the one"),
        ({"positions": "track", "track_platform": "sd9"}, "no platform 'sd9'; it has sd1, sd2"),
    ],
)
def test_track_positions_need_one_known_platform(
    tmp_path: Path, s3: FakeS3, options: dict[str, Any], message: str
) -> None:
    _echo_bucket(s3)
    _track_data(s3, [("sd1", "2026-05-01T06:00Z"), ("sd2", "2026-05-01T07:00Z")])
    runner, calls = _pipeline()
    manifest = ingest_run.run(
        make_spec("echodata", options), tmp_path, s3=s3, code=tmp_path, runner=runner
    )
    assert manifest["status"] == "failed" and message in manifest["error"]
    assert calls == []


def test_track_positions_need_processed_track_data(tmp_path: Path, s3: FakeS3) -> None:
    _echo_bucket(s3)
    s3.objects[f"{ROOT}/raw/geotrack/track.csv"] = b"time,lat,lon\n"  # not processed yet
    runner, calls = _pipeline()
    manifest = ingest_run.run(
        make_spec("echodata", {"positions": "track"}), tmp_path, s3=s3, code=tmp_path,
        runner=runner,
    )
    assert manifest["status"] == "failed" and "no processed track data" in manifest["error"]
    assert calls == []


def test_a_public_campaign_gets_public_links(
    tmp_path: Path, s3: FakeS3, fake_publish: dict[str, Any]
) -> None:
    _echo_bucket(s3)
    base = f"https://{BUCKET}.s3.example.org/{ROOT}"
    spec = make_spec(
        "echodata", {"days": ["2026-05-01"]}, stac={"license": "CC-BY-4.0", "public_base": base}
    )
    ingest_run.run(spec, tmp_path / "w", s3=s3, code=tmp_path, runner=_pipeline()[0])
    assert fake_publish["public_base"] == f"{base}/products/echodata"
    links = {ln["rel"]: ln["href"] for ln in _json(s3, f"{ROOT}/collection.json")["links"]}
    assert links["self"] == f"{base}/collection.json"


def test_a_run_without_input_fails_with_a_reason(tmp_path: Path, s3: FakeS3) -> None:
    manifest = ingest_run.run(make_spec("echodata"), tmp_path, s3=s3, code=tmp_path)
    assert (
        manifest["status"] == "failed" and ingest_run.exit_code(manifest) == ingest_run.EXIT_FAILED
    )
    assert "No echosounder .raw files" in manifest["error"]
    assert _json(s3, f"{ROOT}/runs/r1/run-manifest.json")["status"] == "failed"
    assert f"{ROOT}/collection.json" not in s3.objects


def test_files_that_would_collide_when_staged_are_refused(tmp_path: Path, s3: FakeS3) -> None:
    src = f"{ROOT}/raw/echodata"
    s3.objects.update(
        {f"{src}/a/D20260501-T000000.raw": EK80, f"{src}/b/D20260501-T000000.raw": EK80}
    )
    manifest = ingest_run.run(make_spec("echodata"), tmp_path, s3=s3, code=tmp_path)
    assert manifest["status"] == "failed" and "same name" in manifest["error"]


def test_an_unexpected_error_is_recorded_then_raised(tmp_path: Path, s3: FakeS3) -> None:
    _echo_bucket(s3)

    def broken(*_: Any, **__: Any) -> subprocess.CompletedProcess[Any]:
        raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        ingest_run.run(make_spec("echodata"), tmp_path, s3=s3, code=tmp_path, runner=broken)
    stored = _json(s3, f"{ROOT}/runs/r1/run-manifest.json")
    assert stored["status"] == "failed" and stored["error"] == "OSError: disk full"


def test_multibeam_stages_each_day_with_the_previous_days_last_file(
    tmp_path: Path, s3: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = f"{ROOT}/raw/multibeam"
    s3.objects.update(
        {
            f"{src}/0001_20260501_220000_Ship.all": b"one",
            f"{src}/0002_20260502_010000_Ship.all.gz": gzip.compress(b"two"),
            f"{src}/0003_20260502_050000_Ship.all": b"three",
            f"{src}/0004_20260503_050000_Ship.all": b"four",
        }
    )
    staged: dict[str, dict[str, bytes]] = {}
    mosaics: list[dict[str, Any]] = []

    def process(  # noqa: PLR0913 - the module's signature
        provider: Any,
        input_dir: Path | None,
        output_dir: Path,
        *,
        days: Any = None,
        resolution: float = 1.0,
        mosaic: bool = False,
        tiles: bool = False,
        depth_colours: Any = ("stretch",),
        **_: Any,
    ) -> None:
        if mosaic:
            mosaics.append({"tiles": tiles, "depth_colours": depth_colours})
            (output_dir / "grids" / "campaign").mkdir(parents=True)
            (output_dir / "tiles").mkdir()
            (output_dir / "tiles" / "depth-stretch.pmtiles").write_bytes(b"pm")
            (output_dir / "summaries" / "campaign.json").write_text(
                json.dumps({"days": ["2026-05-01", "2026-05-02"]})
            )
            return
        day = days[0]
        assert input_dir is not None
        staged[day] = {p.name: p.read_bytes() for p in sorted(input_dir.iterdir())}
        if day == "2026-05-03":
            return  # no pings that day
        (output_dir / "summaries").mkdir(parents=True, exist_ok=True)
        (output_dir / "summaries" / f"{day}.json").write_text(
            json.dumps(
                {
                    "time_start": f"{day}T01:00:00",
                    "time_end": f"{day}T05:00:00",
                    "soundings": SOUNDINGS,
                }
            )
        )
        (output_dir / "soundings").mkdir(exist_ok=True)
        (output_dir / "soundings" / f"{day}.parquet").write_bytes(b"p")
        (output_dir / "quicklooks" / day).mkdir(parents=True)
        (output_dir / "quicklooks" / day / "depth.png").write_bytes(b"png")

    monkeypatch.setattr("oceanstream.multibeam.process", process)
    manifest = ingest_run.run(make_spec("multibeam"), tmp_path, s3=s3)

    assert manifest["status"] == "succeeded"
    assert [(p["part"], p["status"]) for p in manifest["parts"]] == [
        ("2026-05-01", "ok"),
        ("2026-05-02", "ok"),
        ("2026-05-03", "no-products"),
        ("mosaic", "ok"),
    ]
    assert staged["2026-05-02"] == {
        "0001_20260501_220000_Ship.all": b"one",
        "0002_20260502_010000_Ship.all": b"two",
        "0003_20260502_050000_Ship.all": b"three",
    }
    assert mosaics == [{"tiles": True, "depth_colours": ("stretch",)}]
    out = f"{ROOT}/products/multibeam"
    coll = _json(s3, f"{out}/collection.json")
    assert coll["license"] == "CC-BY-4.0"
    assert [ln["href"] for ln in coll["links"] if ln["rel"] == "item"] == [
        "./items/c1-multibeam-2026-05-01.json",
        "./items/c1-multibeam-2026-05-02.json",
        "./items/c1-multibeam-campaign.json",
    ]
    day = _json(s3, f"{out}/items/c1-multibeam-2026-05-02.json")
    assert day["properties"]["start_datetime"] == "2026-05-02T01:00:00Z"
    assert day["properties"]["oceanstream:soundings"] == SOUNDINGS
    assert {"soundings", "quicklook-depth", "summary"} <= set(day["assets"])
    assert day["assets"]["soundings"]["href"] == "../soundings/2026-05-02.parquet"
    campaign = _json(s3, f"{out}/items/c1-multibeam-campaign.json")
    assert campaign["assets"]["tiles-depth-stretch"]["href"] == "../tiles/depth-stretch.pmtiles"
    assert coll["extent"]["temporal"]["interval"] == [
        ["2026-05-01T00:00:00Z", "2026-05-02T23:59:59Z"]
    ]


def test_geotrack_writes_licensed_stac_next_to_the_other_data(
    tmp_path: Path, s3: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = (Settings.SEMANTIC_ENABLE, Settings.SEMANTIC_GENERATE_STAC, Settings.METADATA_DIR)
    s3.objects[f"{ROOT}/raw/geotrack/nav/track.csv"] = b"time,lat,lon\n"
    s3.objects[f"{ROOT}/products/echodata/collection.json"] = json.dumps(
        {"type": "Collection", "id": "c1", "title": "Echo", "extent": {}, "links": []}
    ).encode()
    seen: dict[str, Any] = {}

    def convert(provider: Any, input_source: Path, output_dir: str, **kw: Any) -> None:
        seen.update(
            kw,
            provider=provider.name,
            semantic=(Settings.SEMANTIC_ENABLE, Settings.SEMANTIC_GENERATE_STAC),
            metadata_dir=Settings.METADATA_DIR,
            campaigns=os.environ.get("OCEANSTREAM_CAMPAIGNS_DIR"),
        )
        assert sorted(p.name for p in input_source.iterdir()) == ["track.csv"]
        out = Path(output_dir) / kw["campaign_id"]
        (out / "stac" / "items").mkdir(parents=True)
        (out / "track.parquet").write_bytes(b"pq")
        (out / "stac" / "items" / "c1-2026-05-01.json").write_text(
            json.dumps(  # the module's Item, for the Collection it names after the provider
                {
                    "type": "Feature",
                    "id": "x-item-0",
                    "collection": "x",
                    "links": [{"rel": "collection", "href": "../collection.json"}],
                }
            )
        )
        (out / "stac" / "collection.json").write_text(
            json.dumps(
                {
                    "type": "Collection",
                    "id": "x",
                    "license": "MIT",
                    "description": "Position, SST",
                    "links": [
                        {"rel": "self", "href": "collection.json"},
                        {"rel": "items", "href": "items/"},
                    ],
                }
            )
        )

    monkeypatch.setattr("oceanstream.geotrack.processor.convert", convert)
    manifest = ingest_run.run(
        make_spec(
            "geotrack",
            {"provider": "generic"},
            stac={"title": "Campaign one", "license": "CC-BY-4.0", "links": [CITE]},
        ),
        tmp_path,
        s3=s3,
    )

    assert manifest["status"] == "succeeded", manifest["error"]
    assert seen["semantic"] == (True, True) and seen["force_reprocess"] is True
    assert str(seen["metadata_dir"]).startswith(str(tmp_path)) and seen["campaigns"].startswith(
        str(tmp_path)
    )
    assert (
        Settings.SEMANTIC_ENABLE,
        Settings.SEMANTIC_GENERATE_STAC,
        Settings.METADATA_DIR,
    ) == before
    out = f"{ROOT}/products/geotrack"
    assert f"{out}/track.parquet" in s3.objects
    coll = _json(s3, f"{out}/stac/collection.json")
    assert (coll["id"], coll["license"], coll["description"]) == (
        "c1-geotrack",
        "CC-BY-4.0",
        "Position, SST",
    )
    assert coll["title"] == "Campaign one: track and underway data"
    links = [(ln["rel"], ln["href"]) for ln in coll["links"]]
    assert ("item", "./items/c1-2026-05-01.json") in links and (
        "parent",
        "../../../collection.json",
    ) in links
    assert not any(rel in ("items", "self") for rel, _ in links)
    assert ("cite-as", CITE["href"]) in links
    item = _json(s3, f"{out}/stac/items/c1-2026-05-01.json")
    assert item["collection"] == "c1-geotrack"
    assert [(ln["rel"], ln["href"]) for ln in item["links"]] == [
        ("collection", "../collection.json"),
        ("parent", "../collection.json"),
        ("root", "../../../../collection.json"),
    ]
    root_links = _json(s3, f"{ROOT}/collection.json")["links"]
    assert CITE in root_links
    root = _json(s3, f"{ROOT}/collection.json")
    assert [ln["href"] for ln in root["links"] if ln["rel"] == "child"] == [
        "./products/geotrack/stac/collection.json",
        "./products/echodata/collection.json",
    ]
    assert root["summaries"]["oceanstream:data_type"] == ["geotrack", "echodata"]


def test_adcp_items_describe_each_processed_file(
    tmp_path: Path, s3: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    np = pytest.importorskip("numpy")
    xr = pytest.importorskip("xarray")
    src = f"{ROOT}/raw/adcp"
    s3.objects.update({f"{src}/leg1/OS75_001.raw": RDI, f"{src}/D20260501-T000000.raw": EK80})

    def process(
        provider: Any,
        input_dir: Path,
        output_dir: Path,
        transducer_depth: float,
        ensemble_interval: float,
    ) -> None:
        assert sorted(p.name for p in input_dir.iterdir()) == ["OS75_001.raw"]
        assert (transducer_depth, ensemble_interval) == (5.0, 120.0)
        output_dir.mkdir(parents=True)
        times = np.array(
            ["2026-05-01T00:00", "2026-05-01T00:02", "2026-05-01T00:04"], dtype="datetime64[ns]"
        )
        xr.Dataset(
            {"u": (("time", "depth_cell"), np.zeros((times.size, DEPTH_CELLS)))},
            coords={"time": times},
        ).to_netcdf(output_dir / "OS75_001_processed.nc")

    monkeypatch.setattr("oceanstream.adcp.process", process)
    manifest = ingest_run.run(make_spec("adcp", {"transducer_depth_m": 5}), tmp_path, s3=s3)

    assert manifest["status"] == "succeeded", manifest["error"]
    item = _json(s3, f"{ROOT}/products/adcp/items/c1-adcp-OS75_001.json")
    assert item["geometry"] is None and "bbox" not in item
    assert item["properties"]["start_datetime"] == "2026-05-01T00:00:00Z"
    assert item["properties"]["end_datetime"] == "2026-05-01T00:04:00Z"
    assert item["properties"]["oceanstream:depth_cells"] == DEPTH_CELLS
    assert item["assets"]["data"]["href"] == "../OS75_001_processed.nc"
    assert f"{ROOT}/products/adcp/OS75_001_processed.nc" in s3.objects
    assert item["collection"] == "c1-adcp"
    assert {ln["rel"]: ln["href"] for ln in item["links"]}["root"] == "../../../collection.json"


def _track_converter(parquet: str | None) -> Any:
    """A stand-in for the track converter: one Parquet file at *parquet* (none: no data), and
    a Collection with one Item."""

    def convert(provider: Any, input_source: Path, output_dir: str, **kw: Any) -> None:
        out = Path(output_dir) / kw["campaign_id"]
        (out / "stac" / "items").mkdir(parents=True)
        if parquet:
            (out / parquet).parent.mkdir(parents=True, exist_ok=True)
            (out / parquet).write_bytes(b"pq")
        (out / "stac" / "items" / "item-0.json").write_text(
            json.dumps({"type": "Feature", "id": "x-item-0", "collection": "x", "links": []})
        )
        (out / "stac" / "collection.json").write_text(
            json.dumps({"type": "Collection", "id": "x", "description": "Position", "links": []})
        )

    return convert


def test_a_track_rerun_replaces_the_files_of_the_run_before(
    tmp_path: Path, s3: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = f"{ROOT}/products/geotrack"
    kept = {  # the raw file, the other kinds of data and the records of earlier runs
        f"{ROOT}/raw/geotrack/track.csv": b"time,lat,lon\n",
        f"{ROOT}/products/echodata/2026-05-01/mvbs.nc": b"nc",
        f"{ROOT}/runs/r0/run-manifest.json": b"{}",
    }
    stale = {  # the run before: its Parquet named at random, and an Item this run does not write
        f"{out}/lat_bin=lat_0_2/lon_bin=lon_0_2/1a2b-0.parquet": b"old",
        f"{out}/stac/items/item-1.json": b"{}",
    }
    s3.objects.update({**kept, **stale, f"{out}/stac/items/item-0.json": b"{}"})
    monkeypatch.setattr(
        "oceanstream.geotrack.processor.convert",
        _track_converter("lat_bin=lat_0_2/lon_bin=lon_0_2/3c4d-0.parquet"),
    )
    manifest = ingest_run.run(make_spec("geotrack", {"provider": "generic"}), tmp_path, s3=s3)

    assert manifest["status"] == "succeeded", manifest["error"]
    assert s3.under(out) == [
        f"{out}/lat_bin=lat_0_2/lon_bin=lon_0_2/3c4d-0.parquet",
        f"{out}/stac/collection.json",
        f"{out}/stac/items/item-0.json",
    ]
    assert manifest["parts"][0]["removed"] == len(stale)
    assert all(s3.objects.get(key) == data for key, data in kept.items())


def test_a_failed_track_run_leaves_the_products_of_the_run_before(
    tmp_path: Path, s3: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = f"{ROOT}/products/geotrack"
    before = {f"{out}/lat_bin=lat_0_2/lon_bin=lon_0_2/1a2b-0.parquet": b"old"}
    s3.objects.update({f"{ROOT}/raw/geotrack/track.csv": b"time,lat,lon\n", **before})
    monkeypatch.setattr("oceanstream.geotrack.processor.convert", _track_converter(None))
    manifest = ingest_run.run(make_spec("geotrack", {"provider": "generic"}), tmp_path, s3=s3)

    assert manifest["status"] == "failed" and "wrote no data" in manifest["error"]
    assert {key: s3.objects[key] for key in s3.under(out)} == before


def test_an_adcp_rerun_drops_the_products_of_raw_files_now_gone(
    tmp_path: Path, s3: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    np = pytest.importorskip("numpy")
    xr = pytest.importorskip("xarray")
    out = f"{ROOT}/products/adcp"
    stale = {  # the products of a raw file that was removed
        f"{out}/OS75_000_processed.nc": b"nc",
        f"{out}/items/c1-adcp-OS75_000.json": b"{}",
    }
    s3.objects.update({f"{ROOT}/raw/adcp/OS75_001.raw": RDI, **stale})

    def process(provider: Any, input_dir: Path, output_dir: Path, **_: Any) -> None:
        output_dir.mkdir(parents=True)
        times = np.array(["2026-05-01T00:00", "2026-05-01T00:02"], dtype="datetime64[ns]")
        xr.Dataset(
            {"u": (("time", "depth_cell"), np.zeros((times.size, DEPTH_CELLS)))},
            coords={"time": times},
        ).to_netcdf(output_dir / "OS75_001_processed.nc")

    monkeypatch.setattr("oceanstream.adcp.process", process)
    manifest = ingest_run.run(make_spec("adcp"), tmp_path, s3=s3)

    assert manifest["status"] == "succeeded", manifest["error"]
    assert s3.under(out) == [
        f"{out}/OS75_001_processed.nc",
        f"{out}/collection.json",
        f"{out}/items/c1-adcp-OS75_001.json",
    ]
    assert manifest["parts"][0]["removed"] == len(stale)


def test_a_collections_items_carry_its_id() -> None:
    # STAC requires the field of an Item with a "collection" link, which every Item here has.
    items: list[dict[str, Any]] = [
        {"id": "a", "properties": {"datetime": "2026-05-01T00:00:00Z"}, "links": []}
    ]
    coll = products.collection("c1-adcp", items, title="t", description="d", data_type="adcp")
    assert items[0]["collection"] == coll["id"] == "c1-adcp"


def test_the_campaign_collection_spans_its_children() -> None:
    def child(bbox: list[float], start: str, end: str) -> dict[str, Any]:
        return {
            "title": "t",
            "extent": {"spatial": {"bbox": [bbox]}, "temporal": {"interval": [[start, end]]}},
        }

    root = products.campaign_collection(
        "c1",
        [
            (
                "geotrack",
                "./a/collection.json",
                child([0, 0, 1, 1], "2026-05-02T00:00:00Z", "2026-05-03T00:00:00Z"),
            ),
            (
                "echodata",
                "./b/collection.json",
                child([-1, 0, 0.5, 2], "2026-05-01T00:00:00Z", "2026-05-02T00:00:00Z"),
            ),
        ],
        metadata={"title": "Campaign", "license": "CC0-1.0", "links": [CITE]},
    )
    assert [ln["rel"] for ln in root["links"]] == ["child", "child", "cite-as"]
    assert root["extent"]["spatial"]["bbox"] == [[-1, 0, 1, 2]]
    assert root["extent"]["temporal"]["interval"] == [
        ["2026-05-01T00:00:00Z", "2026-05-03T00:00:00Z"]
    ]
    assert (root["title"], root["license"]) == ("Campaign", "CC0-1.0")
    assert not any(ln["rel"] == "self" for ln in root["links"])
