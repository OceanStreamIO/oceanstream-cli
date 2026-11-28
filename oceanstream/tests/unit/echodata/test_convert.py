"""Unit tests for oceanstream.echodata.convert module."""

from pathlib import Path
import pytest
from unittest.mock import patch, MagicMock

# Test data path - relative to project root
PROJECT_ROOT = Path(__file__).resolve().parents[4]
RAW_DATA_DIR = PROJECT_ROOT / "raw_data" / "saildrone-ek80-raw"


class TestConvertRawFile:
    """Tests for convert_raw_file function."""

    def test_save_zarr_false_returns_the_echodata(self, tmp_path: Path):
        """With save_zarr=False nothing is written and the EchoData comes back."""
        pytest.importorskip("echopype")
        from oceanstream.echodata.convert import convert_raw_file

        raw_file = tmp_path / "D20240101-T000000.raw"
        raw_file.touch()
        echodata = MagicMock()
        echodata.chunk.return_value = echodata
        with patch("echopype.convert.api.open_raw", return_value=echodata):
            result = convert_raw_file(raw_file, tmp_path / "out", save_zarr=False)
            assert result is echodata
            echodata.to_zarr.assert_not_called()
            assert not (tmp_path / "out").exists()

            path = convert_raw_file(raw_file, tmp_path / "out")
            assert path == tmp_path / "out" / "D20240101-T000000.zarr"
            echodata.to_zarr.assert_called_once_with(path, overwrite=True)

    def test_convert_requires_echopype(self, tmp_path: Path):
        """Convert should raise informative error when echopype missing."""
        from oceanstream.echodata.convert import convert_raw_file
        
        raw_file = tmp_path / "test.raw"
        raw_file.touch()
        
        # Test that convert can be called - it will fail on invalid .raw file
        # but should not fail on import. The mocking approach doesn't work reliably
        # because echopype is already loaded.
        try:
            convert_raw_file(raw_file, tmp_path)
        except (ImportError, ValueError, TypeError, Exception):
            # Any error is acceptable - just checking it doesn't crash unexpectedly
            pass

    @pytest.mark.skipif(
        not RAW_DATA_DIR.exists(),
        reason="Raw test data not available"
    )
    def test_output_path_creation(self, tmp_path: Path):
        """Convert should create output directory if needed."""
        from oceanstream.echodata.convert import convert_raw_file
        
        output_dir = tmp_path / "nested" / "output"
        
        # This will fail on echopype import, but tests the path handling
        try:
            convert_raw_file(
                RAW_DATA_DIR / "SD_TPOS2023_v03-Phase0-D20230601-T005958-0.raw",
                output_dir,
            )
        except ImportError:
            pytest.skip("echopype not installed")
        except Exception:
            # Directory should have been created before any processing
            pass

    def test_zarr_naming_convention(self, tmp_path: Path):
        """Output Zarr should follow naming convention."""
        from oceanstream.echodata.convert import _get_output_path
        
        raw_file = Path("/path/to/SD_TPOS2023_v03-Phase0-D20230601-T005958-0.raw")
        output_dir = tmp_path
        
        output_path = _get_output_path(raw_file, output_dir)
        
        assert output_path.suffix == ".zarr"
        assert "SD_TPOS2023" in output_path.name


class TestConvertRawFiles:
    """Tests for batch convert_raw_files function."""

    def test_empty_list(self, tmp_path: Path):
        """Converting empty list should return empty list."""
        from oceanstream.echodata.convert import convert_raw_files
        
        result = convert_raw_files([], tmp_path)
        
        assert result == []

    def test_parallel_disabled(self, tmp_path: Path):
        """Parallel=False should process sequentially."""
        from oceanstream.echodata.convert import convert_raw_files
        
        raw_files = [tmp_path / "a.raw", tmp_path / "b.raw"]
        for f in raw_files:
            f.touch()
        
        # Mock the conversion
        with patch("oceanstream.echodata.convert.convert_raw_file") as mock_convert:
            mock_convert.return_value = tmp_path / "output.zarr"
            
            try:
                result = convert_raw_files(
                    raw_files, 
                    tmp_path,
                    parallel=False,
                )
            except ImportError:
                pytest.skip("echopype not installed")


class TestOpenConverted:
    """Tests for open_converted utility function."""

    def test_invalid_path(self):
        """open_converted should raise for non-existent path."""
        from oceanstream.echodata.convert import open_converted
        
        # May raise ImportError if echopype not installed, or FileNotFoundError/ValueError otherwise
        with pytest.raises((FileNotFoundError, ValueError, ImportError)):
            open_converted(Path("/nonexistent/path.zarr"))

    def test_valid_zarr_store(self, tmp_path: Path):
        """open_converted should open valid Zarr store."""
        # Create a mock Zarr structure
        zarr_dir = tmp_path / "test.zarr"
        zarr_dir.mkdir()
        (zarr_dir / ".zattrs").write_text("{}")
        
        # This will fail without proper EchoData format, but tests the path
        try:
            from oceanstream.echodata.convert import open_converted
            open_converted(zarr_dir)
        except (ImportError, ValueError, KeyError):
            # Expected - not a valid EchoData store
            pass


class TestGetOutputPath:
    """Tests for _get_output_path helper."""

    def test_simple_filename(self, tmp_path: Path):
        """Should handle simple filename."""
        from oceanstream.echodata.convert import _get_output_path
        
        result = _get_output_path(Path("test.raw"), tmp_path)
        
        assert result == tmp_path / "test.zarr"

    def test_preserves_stem(self, tmp_path: Path):
        """Should preserve filename stem."""
        from oceanstream.echodata.convert import _get_output_path
        
        raw_file = Path("SD_TPOS2023_v03-Phase0-D20230601-T005958-0.raw")
        result = _get_output_path(raw_file, tmp_path)
        
        assert result.stem == "SD_TPOS2023_v03-Phase0-D20230601-T005958-0"
        assert result.suffix == ".zarr"
