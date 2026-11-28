"""`process echodata convert --compute-sv` writes Sv for each converted store."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

compute = pytest.importorskip("oceanstream.echodata.compute")
convert = pytest.importorskip("oceanstream.echodata.convert")

from oceanstream.cli import app  # noqa: E402

runner = CliRunner()


@pytest.fixture
def fake_pipeline(tmp_path, monkeypatch):
    """Two raw files; conversion and Sv replaced by recorders."""
    in_dir = tmp_path / "raw"
    in_dir.mkdir()
    for name in ("D1-T000000.raw", "D1-T010000.raw"):
        (in_dir / name).touch()

    calls = {"sv": []}

    def fake_convert(raw_files, output_dir, **kwargs):
        paths = [Path(output_dir) / f"{Path(f).stem}.zarr" for f in raw_files]
        for p in paths:
            p.mkdir(parents=True)
        return paths

    def fake_compute_sv(echodata_path, output_path=None, **kwargs):
        calls["sv"].append((Path(echodata_path), Path(output_path)))

    monkeypatch.setattr(convert, "convert_raw_files", fake_convert)
    monkeypatch.setattr(compute, "compute_sv", fake_compute_sv)
    return in_dir, tmp_path / "out", calls


def _convert(in_dir, out_dir, *extra):
    return runner.invoke(
        app,
        ["process", "echodata", "convert", "--input-source", str(in_dir),
         "--output-dir", str(out_dir), "--no-parallel", *extra],
    )


def test_compute_sv_writes_sv_beside_the_converted_stores(fake_pipeline):
    in_dir, out_dir, calls = fake_pipeline

    result = _convert(in_dir, out_dir, "--compute-sv")

    assert result.exit_code == 0, result.output
    assert calls["sv"] == [
        (out_dir / "D1-T000000.zarr", out_dir / "sv" / "D1-T000000_Sv.zarr"),
        (out_dir / "D1-T010000.zarr", out_dir / "sv" / "D1-T010000_Sv.zarr"),
    ]
    assert f"Sv:     {out_dir / 'sv'}" in result.output


def test_compute_sv_with_campaign_uses_the_campaign_sv_folder(fake_pipeline):
    in_dir, out_dir, calls = fake_pipeline

    result = _convert(in_dir, out_dir, "--compute-sv", "--campaign-id", "TPOS2023")

    assert result.exit_code == 0, result.output
    echodata_dir = out_dir / "TPOS2023" / "echodata"
    assert [sv for _, sv in calls["sv"]] == [
        echodata_dir / "sv" / "D1-T000000_Sv.zarr",
        echodata_dir / "sv" / "D1-T010000_Sv.zarr",
    ]
    assert all(src.parent == echodata_dir / "raw" for src, _ in calls["sv"])


def test_without_the_flag_no_sv_is_computed(fake_pipeline):
    in_dir, out_dir, calls = fake_pipeline

    result = _convert(in_dir, out_dir)

    assert result.exit_code == 0, result.output
    assert calls["sv"] == []
    assert "Sv:" not in result.output
