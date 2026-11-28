"""Unit tests for R2R winch (LCI-90i) processor."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from oceanstream.sensors.processors.lci90i import (
    SENSOR_ID_WINCH,
    SENSOR_TYPE_WINCH,
    LCI90I_PATTERN,
    parse_winch_file,
    parse_winch_line,
    winch_descriptor_processor,
    winch_raw_processor,
)
from oceanstream.providers.r2r_metadata import R2RFileInfo, R2RSensorInfo
from oceanstream.sensors.processor_base import SensorDescriptor


# Sample LCI-90i data lines for testing
SAMPLE_LINES = [
    "2022-06-14T06:25:23.876888Z \x1e\x0103RD,2022-05-14T16:17:36.502,-0000168,00000000,-00004.8,2839",
    "2022-06-14T06:25:23.927275Z \x1e\x0103RD,2022-05-14T16:17:36.552,-0000171,00000000,-00004.8,2838",
    "2022-06-14T06:25:23.976730Z \x1e\x0103RD,2022-05-14T16:17:36.602,-0000170,00000000,-00004.8,2833",
]


def _rd_line(tension: str, speed: str, payout: str, checksum: int | None = None) -> str:
    """A logged RD record; the checksum is computed unless given."""
    body = f"03RD,2022-05-14T16:17:36.502,{tension},{speed},{payout},"
    if checksum is None:
        checksum = sum(body.encode("ascii"))
    return f"2022-06-14T06:25:23.876888Z \x1e\x01{body}{checksum}"


class TestLCI90IPattern:
    """Tests for the LCI-90i RD record pattern."""

    def test_pattern_reads_the_rd_fields(self) -> None:
        match = LCI90I_PATTERN.match(SAMPLE_LINES[0])
        assert match is not None
        assert match["time"] == "2022-06-14T06:25:23.876888Z"
        assert match["device_id"] == "03RD"
        assert match["time_instrument"] == "2022-05-14T16:17:36.502"
        assert match["tension"] == "-0000168"
        assert match["speed"] == "00000000"
        assert match["payout"] == "-00004.8"
        assert match["checksum"] == "2839"

    def test_pattern_matches_space_separator(self) -> None:
        """Test pattern matches line with just space separator (no control chars)."""
        line = "2022-06-14T06:25:23.876888Z 03RD,2022-05-14T16:17:36.502,-0000168,00000000,-00004.8,2839"
        assert LCI90I_PATTERN.match(line) is not None

    def test_pattern_no_match_invalid_line(self) -> None:
        """Test pattern does not match invalid lines."""
        invalid_lines = [
            "",
            "invalid data",
            "2022-06-14 not a valid timestamp",
            "# comment line",
            # cut short before the payout, as some logged lines are
            "2022-06-14T06:25:23.876888Z \x1e\x0103RD,2022-05-14T16:17:36.502,-0000168,00000000",
        ]
        for line in invalid_lines:
            assert LCI90I_PATTERN.match(line) is None


class TestParseWinchLine:
    """Field meanings, units and checksum of the RD record (LCI-90 manual, 6.6.4)."""

    def test_tension_speed_and_payout(self) -> None:
        record = parse_winch_line(_rd_line("00012500", "-0060.00", "000512.3"))
        assert record["tension_lbs"] == 12500
        assert record["wire_speed_mps"] == pytest.approx(-1.0)
        assert record["wire_out_m"] == pytest.approx(512.3)

    def test_sample_lines_pass_their_checksum(self) -> None:
        for line in SAMPLE_LINES:
            assert parse_winch_line(line) is not None

    def test_a_record_with_a_wrong_checksum_is_skipped(self) -> None:
        line = _rd_line("-0000168", "00000000", "-00004.8")
        assert parse_winch_line(line) is not None
        assert parse_winch_line(line[:-1] + str((int(line[-1]) + 1) % 10)) is None


class TestParseWinchFile:
    """Tests for the parse_winch_file function."""

    def test_parse_empty_file(self, tmp_path: Path) -> None:
        """Test parsing an empty file returns empty list."""
        empty_file = tmp_path / "empty.txt"
        empty_file.write_text("")
        records = parse_winch_file(empty_file)
        assert records == []

    def test_parse_file_with_valid_data(self, tmp_path: Path) -> None:
        """Test parsing a file with valid winch data."""
        test_file = tmp_path / "winch_test"
        content = "\r\n\n".join(SAMPLE_LINES[:2]) + "\r\n\n"
        test_file.write_text(content)

        records = parse_winch_file(test_file)
        assert len(records) == 2

        r = records[0]
        assert r["time"] == "2022-06-14T06:25:23.876888Z"
        assert r["device_id"] == "03RD"
        assert r["time_instrument"] == "2022-05-14T16:17:36.502"
        assert r["tension_lbs"] == -168
        assert r["wire_speed_mps"] == 0
        assert r["wire_out_m"] == pytest.approx(-4.8)
        assert "turns" not in r

    def test_parse_file_skips_invalid_lines(self, tmp_path: Path) -> None:
        """Test that invalid lines are skipped."""
        test_file = tmp_path / "winch_mixed"
        content = (
            "# This is a comment\n"
            + SAMPLE_LINES[0] + "\r\n\n"
            + "invalid line\n"
            + _rd_line("-0000200", "00000001", "-00005.0") + "\r\n\n"
            + _rd_line("-0000200", "00000001", "-00005.0", checksum=3000) + "\r\n\n"
        )
        test_file.write_text(content)

        records = parse_winch_file(test_file)
        assert len(records) == 2


class TestWinchDescriptorProcessor:
    """Tests for the winch descriptor processor."""

    def test_creates_descriptor_with_defaults(self, tmp_path: Path) -> None:
        """Test descriptor processor creates proper SensorDescriptor."""
        file_info = R2RFileInfo(
            campaign_id="RR2205",
            platform="revelle",
        )
        sensor_info = R2RSensorInfo(
            sensor_type="winch",
            sensor_id="lci90i-rr-trawl",
            description="R/V Revelle trawl winch",
        )

        descriptor = winch_descriptor_processor(tmp_path, file_info, sensor_info, "r2r")

        assert descriptor.sensor_type == SENSOR_TYPE_WINCH
        assert descriptor.sensor_id == SENSOR_ID_WINCH
        assert descriptor.provider_id == "r2r"
        assert descriptor.platform_id == "revelle"
        assert descriptor.campaign_id == "RR2205"
        assert descriptor.description == "R/V Revelle trawl winch"

    def test_uses_sensor_info_sensor_type_if_provided(self, tmp_path: Path) -> None:
        """Test that sensor_info.sensor_type is used if provided."""
        file_info = R2RFileInfo(campaign_id="TEST")
        sensor_info = R2RSensorInfo(sensor_type="custom_winch")

        descriptor = winch_descriptor_processor(tmp_path, file_info, sensor_info, "r2r")

        assert descriptor.sensor_type == "custom_winch"


class TestWinchRawProcessor:
    """Tests for the winch raw data processor."""

    def test_generates_csv_file(self, tmp_path: Path) -> None:
        """Test that raw processor generates a CSV file."""
        # Create test winch data file
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        winch_file = data_dir / "winch_lci90i_test-2022-06-14"
        content = "\r\n\n".join(SAMPLE_LINES) + "\r\n\n"
        winch_file.write_text(content)

        file_info = R2RFileInfo(campaign_id="TEST", platform="test_vessel")
        sensor_info = R2RSensorInfo(sensor_type="winch", sensor_id="lci90i-winch")
        descriptor = SensorDescriptor(
            sensor_type=SENSOR_TYPE_WINCH,
            sensor_id=SENSOR_ID_WINCH,
            provider_id="r2r",
            platform_id="test_vessel",
            campaign_id="TEST",
            description="Test winch",
            metadata={},
        )

        csv_path = winch_raw_processor(data_dir, file_info, sensor_info, descriptor)

        assert csv_path.exists()
        assert csv_path.name == "winch.csv"

        # Read and verify CSV content
        lines = csv_path.read_text().strip().split("\n")
        assert len(lines) == 4  # header + 3 data rows

        # Check header
        header = lines[0]
        assert "time" in header
        assert "device_id" in header
        assert header == "time,device_id,time_instrument,tension_lbs,wire_speed_mps,wire_out_m"

    def test_handles_empty_directory(self, tmp_path: Path) -> None:
        """Test processor handles directory with no winch files."""
        data_dir = tmp_path / "empty_data"
        data_dir.mkdir()

        file_info = R2RFileInfo(campaign_id="TEST")
        sensor_info = R2RSensorInfo(sensor_type="winch")
        descriptor = SensorDescriptor(
            sensor_type=SENSOR_TYPE_WINCH,
            sensor_id=SENSOR_ID_WINCH,
            provider_id="r2r",
            platform_id="test",
            campaign_id="TEST",
            description="Test",
            metadata={},
        )

        csv_path = winch_raw_processor(data_dir, file_info, sensor_info, descriptor)

        assert csv_path.exists()
        # Should have just header
        lines = csv_path.read_text().strip().split("\n")
        assert len(lines) == 1  # header only


class TestWinchProcessorRegistration:
    """Tests for processor registration."""

    def test_sensor_processor_is_registered(self) -> None:
        """Test that winch sensor processor is registered."""
        from oceanstream.sensors.processors import get_sensor_processor

        processor = get_sensor_processor(SENSOR_TYPE_WINCH)
        assert processor is not None
        assert processor is winch_descriptor_processor

    def test_raw_processor_is_registered(self) -> None:
        """Test that winch raw processor is registered."""
        from oceanstream.sensors.processors import get_raw_processor

        processor = get_raw_processor(SENSOR_ID_WINCH)
        assert processor is not None
        assert processor is winch_raw_processor
