"""The ingest spec refuses what would reach outside the campaign; the scan sorts raw files."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from oceanstream import cli as cli_module
from oceanstream.ingest import storage
from oceanstream.ingest.scan import day_of, kind_of, magic, scan
from oceanstream.ingest.spec import IngestSpec, StorageSpec, clean_prefix
from oceanstream.stac.publish import storage_options

from .conftest import BUCKET, EK60, EK80, RDI, ROOT, FakeS3, make_spec


def test_a_spec_loads_and_keeps_its_schema_name(tmp_path: Path) -> None:
    spec = make_spec("echodata", {"days": ["2026-05-02", "2026-05-01", "2026-05-01"]})
    assert spec.typed_options.days == ["2026-05-01", "2026-05-02"]
    assert spec.run_prefix() == f"{ROOT}/runs/r1"
    dumped = spec.model_dump(mode="json", by_alias=True)
    assert dumped["schema"] == "oceanstream.ingest-spec/v1"
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(dumped))
    assert IngestSpec.load(path) == spec


@pytest.mark.parametrize(
    "over, message",
    [
        ({"source_prefix": "other/raw"}, "under the campaign prefix"),
        ({"output_prefix": f"{ROOT}/raw/echodata/out"}, "must not contain each other"),
        ({"output_prefix": f"{ROOT}/../x"}, "not a usable prefix"),
        ({"campaign_id": "c 1"}, "letters, digits"),
        ({"options": {"pipeline_args": ["--s3-bucket=elsewhere"]}}, "sets these itself"),
        ({"options": {"days": ["1 May"]}}, "YYYY-MM-DD"),
        ({"options": {"unknown": 1}}, "Extra inputs"),
        ({"options": {"pipeline_args": ["--gps-dir", "/data"]}}, "sets these itself"),
        ({"options": {"positions": "nmea"}}, "'files' or 'track'"),
        ({"options": {"track_platform": "sd1033"}}, "only with positions 'track'"),
        ({"options": {"positions": "track", "track_platform": "sd 1033"}}, "not a platform"),
        ({"storage": {"endpoint": "s3.example.org", "bucket": BUCKET}}, "must be an http"),
    ],
)
def test_a_spec_is_refused(over: dict, message: str) -> None:
    rest = {k: v for k, v in over.items() if k != "options"}
    with pytest.raises(ValidationError, match=message):
        make_spec("echodata", over.get("options"), **rest)


def test_multibeam_tiles_need_the_mosaic() -> None:
    with pytest.raises(ValidationError, match="campaign mosaic"):
        make_spec("multibeam", {"mosaic": False, "tiles": True})
    assert make_spec("multibeam", {"mosaic": False, "tiles": False}).typed_options.mosaic is False


def test_clean_prefix() -> None:
    assert clean_prefix("/a/b/") == "a/b"
    for bad in ("", "/", "a//b", "a/./b", "a b"):
        with pytest.raises(ValueError):
            clean_prefix(bad)


def test_magic_days_and_kinds() -> None:
    assert (magic(EK80), magic(EK60), magic(RDI), magic(b"nothing")) == (
        "EK80",
        "EK60",
        "RDI",
        None,
    )
    assert day_of("raw/D20260501-T235959.raw") == "2026-05-01"
    assert day_of("0003_20260502_101500_Ship.all.gz") == "2026-05-02"
    assert day_of("D20261341-T000000.raw") is None
    assert kind_of("a/x.RAW") == (None, "raw")
    assert kind_of("x.idx") == ("echodata", "companion")
    assert kind_of("x.all.gz") == ("multibeam", "all.gz")
    assert kind_of("x.kmall") == ("multibeam", "kmall")
    assert kind_of("track.geocsv") == ("geotrack", "track")
    assert kind_of("track.nmea") == ("geotrack", "track-other")
    assert kind_of("notes.docx") == (None, "other")


def test_scan_sorts_files_by_kind_and_day() -> None:
    src = f"{ROOT}/raw/mixed"
    s3 = FakeS3(
        {
            f"{src}/ek/D20260501-T000000.raw": EK80,
            f"{src}/ek/D20260501-T000000.idx": b"i",
            f"{src}/ek/D20260502-T000000.raw": EK80,
            f"{src}/adcp/OS75_001.raw": RDI,
            f"{src}/mb/0001_20260501_120000_Ship.all": b"a" * 10,
            f"{src}/mb/0002_20260501_130000_Ship.kmall": b"k",
            f"{src}/track/nav.csv": b"time,lat,lon\n",
            f"{src}/readme.docx": b"d",
        }
    )
    inv = scan(s3, BUCKET, src)
    assert inv["files"] == len(s3.objects) and inv["unrecognised_count"] == 1
    echo = inv["types"]["echodata"]
    assert echo["instruments"] == {"EK80": 2}
    assert list(echo["days"]) == ["2026-05-01", "2026-05-02"]
    assert (echo["files"], echo["processed_files"]) == (3, 3)  # two .raw and the .idx
    assert inv["types"]["adcp"]["instruments"] == {"RDI": 1}
    mb = inv["types"]["multibeam"]
    assert (mb["files"], mb["processed_files"], list(mb["days"])) == (2, 1, ["2026-05-01"])
    assert [u["key"].rsplit("/", 1)[-1] for u in inv["unsupported"]] == [
        "0002_20260501_130000_Ship.kmall"
    ]
    assert any(".kmall" in w for w in inv["warnings"])
    assert any("more than one instrument" in w for w in inv["warnings"])


def test_scan_reads_only_a_sample_when_every_raw_file_agrees() -> None:
    src = f"{ROOT}/raw/echodata"
    s3 = FakeS3(
        {f"{src}/D202605{d:02d}-T{h:02d}0000.raw": EK80 for d in range(1, 11) for h in range(10)}
    )
    sample = 5
    inv = scan(s3, BUCKET, src, sample=sample)
    assert inv["types"]["echodata"]["instruments"] == {"EK80": len(s3.objects)}
    assert len(s3.ranged) == sample


@pytest.mark.parametrize(
    "addressing, url",
    [
        ("virtual", "https://org-bucket.s3.example.org/raw/x.raw"),
        ("path", "https://s3.example.org/org-bucket/raw/x.raw"),
    ],
)
def test_the_client_uses_the_bucket_addressing(
    monkeypatch: pytest.MonkeyPatch, addressing: str, url: str
) -> None:
    pytest.importorskip("boto3")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    s3 = storage.client(
        StorageSpec(
            endpoint="https://s3.example.org", region="waw3-1", bucket=BUCKET, addressing=addressing
        )
    )
    signed = s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": "raw/x.raw"})
    assert signed.startswith(url + "?")


def test_the_client_needs_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    with pytest.raises(RuntimeError, match="AWS_ACCESS_KEY_ID"):
        storage.client(StorageSpec(endpoint="https://s3.example.org", bucket=BUCKET))


def test_fsspec_options_follow_the_addressing_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OCEANSTREAM_S3_ADDRESSING_STYLE", raising=False)
    assert storage_options("s3://b/x", "https://e") == {"endpoint_url": "https://e"}
    env = storage.fsspec_env(StorageSpec(endpoint="https://e", bucket=BUCKET, addressing="path"))
    assert "AWS_DEFAULT_REGION" not in env
    monkeypatch.setenv("OCEANSTREAM_S3_ADDRESSING_STYLE", env["OCEANSTREAM_S3_ADDRESSING_STYLE"])
    assert storage_options("s3://b/x", "https://e")["config_kwargs"] == {
        "s3": {"addressing_style": "path"}
    }


def test_cli_refuses_a_bad_spec(tmp_path: Path) -> None:
    bad = tmp_path / "spec.json"
    bad.write_text(json.dumps({"run_id": "r1"}))
    result = CliRunner().invoke(cli_module.app, ["ingest", "run", "--spec", str(bad)])
    assert result.exit_code == 2  # noqa: PLR2004 - a usage error
    assert "not a usable ingest spec" in result.output
