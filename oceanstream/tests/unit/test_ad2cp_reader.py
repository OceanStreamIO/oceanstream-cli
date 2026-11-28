"""Average-mode records of Nortek AD2CP files: layout, scaling and framing."""

from __future__ import annotations

import struct
from pathlib import Path

import numpy as np
import pytest

from oceanstream.adcp.ad2cp_reader import read_ad2cp_velocity

N_CELLS, N_BEAMS = 5, 4


def _avg_record(day: int = 1, scaling: int = -3) -> bytes:
    """A data-format-3 Average record; the data are stored beam by beam."""
    head = bytearray(80)
    head[0], head[1] = 3, 80                           # version, offset of data
    struct.pack_into("<H", head, 2, 0b1110_0000)        # velocity, amplitude, correlation
    head[8:14] = bytes([124, 0, day, 12, 30, 0])        # 2024-01-<day> 12:30:00
    struct.pack_into("<H", head, 16, 15000)             # sound speed 1500.0 m/s
    struct.pack_into("<H", head, 30, N_CELLS | 2 << 10 | N_BEAMS << 12)  # beam coordinates
    struct.pack_into("<b", head, 58, scaling)
    beam, cell = np.meshgrid(np.arange(N_BEAMS), np.arange(N_CELLS), indexing="ij")
    velocity = (100 * beam + cell).astype("<i2")
    amplitude = (10 * beam + cell).astype(np.uint8)
    correlation = (50 + 10 * beam + cell).astype(np.uint8)
    return bytes(head) + velocity.tobytes() + amplitude.tobytes() + correlation.tobytes()


def _packet(data: bytes, header_size: int = 10) -> bytes:
    size = struct.pack("<H", len(data)) if header_size == 10 else struct.pack("<I", len(data))
    return bytes([0xA5, header_size, 0x16, 0x10]) + size + b"\0\0\0\0" + data


def test_cells_and_beams_are_read_beam_by_beam(tmp_path: Path):
    path = tmp_path / "avg.ad2cp"
    path.write_bytes(_packet(_avg_record()) + _packet(_avg_record(), header_size=12))

    ds = read_ad2cp_velocity(path)

    assert dict(ds.sizes) == {"time": 2, "cell": N_CELLS, "beam": N_BEAMS}
    cell, beam = np.meshgrid(np.arange(N_CELLS), np.arange(N_BEAMS), indexing="ij")
    np.testing.assert_allclose(ds["velocity"].values[1], (100 * beam + cell) * 1e-3, rtol=1e-6)
    np.testing.assert_array_equal(ds["amplitude"].values[1], 10 * beam + cell)
    np.testing.assert_array_equal(ds["correlation"].values[1], 50 + 10 * beam + cell)
    assert ds.attrs["coord_sys"] == "beam"
    assert ds["sound_speed"].values[0] == pytest.approx(1500.0)


def test_velocity_scaling_is_the_records(tmp_path: Path):
    path = tmp_path / "avg.ad2cp"
    path.write_bytes(_packet(_avg_record(scaling=-4)))
    ds = read_ad2cp_velocity(path)
    assert ds["velocity"].values[0, 1, 1] == pytest.approx(101e-4)


def test_a_record_without_a_valid_date_has_no_time(tmp_path: Path):
    path = tmp_path / "avg.ad2cp"
    path.write_bytes(_packet(_avg_record(day=0)) + _packet(_avg_record()))
    times = read_ad2cp_velocity(path)["time"].values
    assert np.isnat(times[0])
    assert times[1] == np.datetime64("2024-01-01T12:30:00")


ECHOPYPE_FILE = Path(
    "/Users/andrei/oceanstream/echopype-dev/echopype/test_data/ad2cp/normal/8282021A1_avgd.ad2cp"
)


@pytest.mark.skipif(not ECHOPYPE_FILE.exists(), reason="echopype AD2CP test file not present")
def test_velocity_matches_echopype():
    ep = pytest.importorskip("echopype")
    beam_group = ep.open_raw(ECHOPYPE_FILE, sonar_model="AD2CP")["Sonar/Beam_group1"]
    expected = beam_group["velocity"].transpose("ping_time", "range_sample", "beam").values
    ds = read_ad2cp_velocity(ECHOPYPE_FILE)
    np.testing.assert_allclose(ds["velocity"].values, expected, atol=1e-6)
