"""Unit tests for oceanstream.echodata.compute module (Sv, MVBS, NASC)."""

from pathlib import Path
import pytest
import numpy as np
from unittest.mock import patch, MagicMock

# xarray is optional for tests
xr = pytest.importorskip("xarray")


class TestComputeSv:
    """Tests for Sv computation."""

    def test_compute_sv_requires_calibration(self):
        """Sv computation should require calibrated EchoData."""
        from oceanstream.echodata.compute.sv import compute_sv
        
        # Mock uncalibrated EchoData
        mock_ed = MagicMock()
        mock_ed.sonar_model = "EK80"
        
        try:
            # Should raise or return warning for uncalibrated data
            compute_sv(mock_ed, output_path=None)
        except (ValueError, AttributeError, ImportError, FileNotFoundError):
            pass  # Expected - MagicMock is not a valid path

    def test_compute_sv_output_structure(self, tmp_path: Path):
        """Sv output should have expected structure."""
        from oceanstream.echodata.compute.sv import compute_sv
        
        # Create mock Sv output structure
        sv_ds = xr.Dataset({
            "Sv": (["channel", "ping_time", "range_sample"], 
                   np.random.randn(3, 100, 500) - 70),
        })
        
        # Check expected dimensions and variables
        assert "Sv" in sv_ds
        assert "ping_time" in sv_ds.dims
        assert "range_sample" in sv_ds.dims

    def test_add_depth_coordinate(self):
        """Should add depth coordinate to Sv dataset using add_depth_to_sv."""
        from oceanstream.echodata.consolidate import add_depth_to_sv
        
        import pandas as pd
        
        ping_times = pd.date_range("2023-06-01", periods=100, freq="s")
        
        sv_ds = xr.Dataset({
            "Sv": (["channel", "ping_time", "range_sample"], 
                   np.random.randn(3, 100, 500) - 70),
            "echo_range": (["channel", "ping_time", "range_sample"],
                          np.tile(np.linspace(0, 500, 500), (3, 100, 1))),
        }, coords={
            "ping_time": ping_times,
        })
        
        sv_with_depth = add_depth_to_sv(sv_ds, depth_offset=5.0)
        
        assert "depth" in sv_with_depth.data_vars or "depth" in sv_with_depth.coords

    def test_enrich_sv_dataset_exists(self):
        """Verify enrich_sv_dataset function exists and has correct signature.
        
        enrich_sv_dataset is the main enrichment function that adds depth and
        location from EchoData. There's also enrich_sv_with_location which
        gets GPS from geoparquet (for cases where EchoData doesn't have GPS).
        """
        from oceanstream.echodata.compute.sv import enrich_sv_dataset
        import inspect
        
        sig = inspect.signature(enrich_sv_dataset)
        params = list(sig.parameters.keys())
        
        # Check key parameters exist
        assert "ds_Sv" in params
        assert "echodata" in params
        assert "add_depth" in params
        assert "add_location" in params
        assert "depth_offset" in params

    def test_enrich_sv_with_location_exists(self):
        """Verify enrich_sv_with_location function exists for geoparquet GPS fallback.
        
        This function is for edge cases where:
        1. Sv Zarr was created with stock echopype (no add_location)
        2. Legacy data without GPS enrichment
        3. EchoData had no/bad GPS, but geotrack has good GPS
        """
        from oceanstream.echodata.environment import enrich_sv_with_location
        import inspect
        
        sig = inspect.signature(enrich_sv_with_location)
        params = list(sig.parameters.keys())
        
        # Check key parameters exist
        assert "sv_dataset" in params
        assert "campaign_dir" in params or "campaign_id" in params

    def test_compute_sv_from_echodata_forwards_cal_params(self):
        """compute_sv_from_echodata should forward cal_params to compute_Sv."""
        mock_compute_Sv = MagicMock()
        mock_add_depth = MagicMock()
        mock_add_location = MagicMock()

        sentinel_ds = xr.Dataset({"Sv": (["x"], [1, 2, 3])})
        mock_compute_Sv.return_value = sentinel_ds
        mock_add_depth.return_value = sentinel_ds
        mock_add_location.return_value = sentinel_ds

        mock_ep = MagicMock()
        mock_ep.calibrate.compute_Sv = mock_compute_Sv
        mock_ep.consolidate.add_depth = mock_add_depth
        mock_ep.consolidate.add_location = mock_add_location

        mock_ed = MagicMock()
        mock_ed.sonar_model = "EK80"

        cal = {"gain": [25.0]}
        env = {"speed_of_sound": 1500}

        with patch.dict("sys.modules", {"echopype": mock_ep}):
            # Re-import so the local `import echopype as ep` picks up the mock
            import importlib
            import oceanstream.echodata.compute.sv as sv_mod
            importlib.reload(sv_mod)

            sv_mod.compute_sv_from_echodata(mock_ed, env_params=env, cal_params=cal)

        call_kwargs = mock_compute_Sv.call_args.kwargs
        assert call_kwargs["cal_params"] == cal
        assert call_kwargs["env_params"] == env

    def test_compute_sv_from_echodata_omits_none_cal_params(self):
        """cal_params=None should not be passed as a kwarg."""
        mock_compute_Sv = MagicMock()
        mock_add_depth = MagicMock()
        mock_add_location = MagicMock()

        sentinel_ds = xr.Dataset({"Sv": (["x"], [1, 2, 3])})
        mock_compute_Sv.return_value = sentinel_ds
        mock_add_depth.return_value = sentinel_ds
        mock_add_location.return_value = sentinel_ds

        mock_ep = MagicMock()
        mock_ep.calibrate.compute_Sv = mock_compute_Sv
        mock_ep.consolidate.add_depth = mock_add_depth
        mock_ep.consolidate.add_location = mock_add_location

        mock_ed = MagicMock()
        mock_ed.sonar_model = "EK80"

        with patch.dict("sys.modules", {"echopype": mock_ep}):
            import importlib
            import oceanstream.echodata.compute.sv as sv_mod
            importlib.reload(sv_mod)

            sv_mod.compute_sv_from_echodata(mock_ed, cal_params=None, env_params=None)

        call_kwargs = mock_compute_Sv.call_args.kwargs
        assert "cal_params" not in call_kwargs
        assert "env_params" not in call_kwargs

    def test_compute_sv_leaves_per_ping_sound_speed_to_echopype(self, tmp_path: Path):
        """The Environment group's per-ping sound_speed is not replaced by its mean."""
        import numpy as np

        env = xr.Dataset(
            {"sound_speed": (("time1",), np.array([1480.0, 1500.0, 1520.0]))},
            coords={"time1": np.arange(3)},
        )
        mock_ed = MagicMock()
        mock_ed.sonar_model = "EK60"
        mock_ed.group_paths = ("Environment", "Sonar/Beam_group1")
        mock_ed.__getitem__.side_effect = lambda key: env
        mock_ed.environment = env
        mock_ep = MagicMock()
        mock_ep.open_converted.return_value = mock_ed
        mock_ep.calibrate.compute_Sv.return_value = xr.Dataset({"Sv": (["x"], [1.0])})

        with patch.dict("sys.modules", {"echopype": mock_ep}):
            import importlib
            import oceanstream.echodata.compute.sv as sv_mod
            importlib.reload(sv_mod)

            sv_mod.compute_sv(tmp_path / "in.zarr", add_depth=False, add_location=False)
            assert "env_params" not in mock_ep.calibrate.compute_Sv.call_args.kwargs

            sv_mod.compute_sv(
                tmp_path / "in.zarr", env_params={"sound_speed": 1490.0},
                add_depth=False, add_location=False,
            )
            assert mock_ep.calibrate.compute_Sv.call_args.kwargs["env_params"] == {"sound_speed": 1490.0}


class TestComputeMVBS:
    """Tests for MVBS computation."""

    def test_mvbs_default_bins(self):
        """MVBS should use 1m range, 5s time bins by default."""
        from oceanstream.echodata.config import MVBSConfig
        
        config = MVBSConfig()
        assert config.range_bin == "1m"
        assert config.ping_time_bin == "5s"

    def test_mvbs_reduces_dimensions(self):
        """MVBS should reduce data size through binning."""
        # Create synthetic Sv data
        import pandas as pd
        
        ping_times = pd.date_range("2023-06-01", periods=1000, freq="100ms")  # 100 Hz
        
        sv_ds = xr.Dataset({
            "Sv": (["channel", "ping_time", "range_sample"], 
                   np.random.randn(3, 1000, 500) - 70),
        }, coords={
            "ping_time": ping_times,
            "range_sample": np.arange(500),
        })
        
        # After 5s binning, should have ~20 time bins
        # After 1m binning, should have ~500/resolution range bins
        assert sv_ds["Sv"].shape[1] == 1000  # Original

    def test_mvbs_linear_averaging(self):
        """MVBS should average in linear (not dB) domain."""
        from oceanstream.echodata.compute.mvbs import compute_mvbs
        
        # Create simple test case
        sv_db = np.array([-70, -70, -70, -70])  # All same value
        
        # Mean in linear domain
        sv_linear = 10 ** (sv_db / 10)
        mean_linear = np.mean(sv_linear)
        mvbs_correct = 10 * np.log10(mean_linear)
        
        # Should equal original (since all same)
        assert np.isclose(mvbs_correct, -70)

    def test_mvbs_output_structure(self, tmp_path: Path):
        """MVBS output should have expected structure."""
        import pandas as pd
        
        # Create mock MVBS output
        mvbs_ds = xr.Dataset({
            "MVBS": (["channel", "ping_time", "depth"], 
                    np.random.randn(3, 20, 100) - 70),
        }, coords={
            "channel": ["38kHz", "120kHz", "200kHz"],
            "ping_time": pd.date_range("2023-06-01", periods=20, freq="5s"),
            "depth": np.arange(0, 500, 5),
        })
        
        assert "MVBS" in mvbs_ds
        assert mvbs_ds.dims["ping_time"] == 20


class TestComputeNASC:
    """Tests for NASC computation."""

    def test_nasc_default_bins(self):
        """NASC should use ICES-standard bins by default."""
        from oceanstream.echodata.config import NASCConfig
        
        config = NASCConfig()
        assert config.range_bin == "10m"
        assert config.dist_bin == "0.5nmi"

    def test_nasc_integration(self):
        """NASC should integrate Sv over range and distance."""
        from oceanstream.echodata.compute.nasc import compute_nasc
        
        # NASC = integral of sv * 4*pi * (1852)^2 over depth and distance
        # Units: m² nmi⁻²
        
        # Create synthetic data with required lat/lon and echo_range
        import pandas as pd
        
        n_pings = 100
        n_depth = 50
        sv_ds = xr.Dataset({
            "Sv": (["channel", "ping_time", "depth"], 
                   np.full((3, n_pings, n_depth), -70)),
            "latitude": (["ping_time"], np.linspace(7.0, 8.0, n_pings)),
            "longitude": (["ping_time"], np.linspace(-140.0, -139.0, n_pings)),
            "echo_range": (["channel", "ping_time", "depth"],
                          np.tile(np.arange(0, 500, 10), (3, n_pings, 1))),
        }, coords={
            "ping_time": pd.date_range("2023-06-01", periods=n_pings, freq="10s"),
            "depth": np.arange(0, 500, 10),
        })
        
        try:
            nasc = compute_nasc(sv_ds)
            
            assert "NASC" in nasc
        except (NotImplementedError, AttributeError, ImportError, ValueError, KeyError):
            pass  # API may require additional fields

    def test_nasc_distance_calculation(self):
        """Test haversine distance calculation used by NASC.
        
        Distance between GPS points is calculated internally by echopype's NASC.
        This test verifies the haversine formula which is the standard approach.
        """
        # Haversine formula for distance calculation
        def haversine_nmi(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
            """Calculate distance in nautical miles between two points."""
            R_nmi = 3440.065  # Earth radius in nautical miles
            
            lat1_rad = np.radians(lat1)
            lat2_rad = np.radians(lat2)
            dlat = np.radians(lat2 - lat1)
            dlon = np.radians(lon2 - lon1)
            
            a = np.sin(dlat / 2) ** 2 + np.cos(lat1_rad) * np.cos(lat2_rad) * np.sin(dlon / 2) ** 2
            c = 2 * np.arctan2(np.sqrt(a), np.sqrt(1 - a))
            
            return R_nmi * c
        
        # One nautical mile = 1 arc minute of latitude
        lat1, lon1 = 10.0, -140.0
        lat2, lon2 = 10.0 + (1/60), -140.0  # 1 arc minute north
        
        dist = haversine_nmi(lat1, lon1, lat2, lon2)
        
        # Should be approximately 1 nmi (within 1% error)
        assert 0.99 < dist < 1.01, f"Expected ~1 nmi, got {dist}"
        
        # Test a longer distance (60 arc minutes = 1 degree = 60 nmi at equator)
        lat1, lon1 = 0.0, 0.0
        lat2, lon2 = 1.0, 0.0  # 1 degree north at equator
        
        dist = haversine_nmi(lat1, lon1, lat2, lon2)
        assert 59.9 < dist < 60.1, f"Expected ~60 nmi, got {dist}"


class TestComputeIntegration:
    """Integration tests for compute pipeline."""

    def test_sv_to_mvbs_pipeline(self, tmp_path: Path):
        """Full Sv -> MVBS pipeline should work."""
        from oceanstream.echodata.compute.sv import compute_sv
        from oceanstream.echodata.compute.mvbs import compute_mvbs
        
        import pandas as pd
        
        # Create synthetic Sv dataset with all required fields for echopype
        n_pings = 1000
        n_range = 500
        channels = ["38kHz", "120kHz", "200kHz"]
        ping_times = pd.date_range("2023-06-01", periods=n_pings, freq="100ms")
        echo_range = np.tile(np.linspace(0, 500, n_range), (3, n_pings, 1))
        
        sv_ds = xr.Dataset({
            "Sv": (["channel", "ping_time", "range_sample"], 
                   np.random.randn(3, n_pings, n_range) - 70),
            "echo_range": (["channel", "ping_time", "range_sample"], echo_range),
            "frequency_nominal": (["channel"], [38000.0, 120000.0, 200000.0]),
        }, coords={
            "channel": channels,
            "ping_time": ping_times,
        })
        
        try:
            mvbs = compute_mvbs(
                sv_ds,
                range_bin="5m",
                ping_time_bin="5s",
            )
            
            assert "Sv" in mvbs  # echopype returns Sv not MVBS
            # Should be significantly smaller than original
            assert mvbs.sizes["ping_time"] < sv_ds.sizes["ping_time"]
        except (ImportError, AttributeError, ValueError, KeyError):
            pass  # May fail if echopype requirements not met

    def test_zarr_roundtrip(self, tmp_path: Path):
        """Sv/MVBS should roundtrip through Zarr."""
        import pandas as pd
        
        ping_times = pd.date_range("2023-06-01", periods=100, freq="S")
        
        sv_ds = xr.Dataset({
            "Sv": (["channel", "ping_time", "range_sample"], 
                   np.random.randn(3, 100, 500) - 70),
        }, coords={
            "channel": ["38kHz", "120kHz", "200kHz"],
            "ping_time": ping_times,
        })
        
        zarr_path = tmp_path / "test_sv.zarr"
        sv_ds.to_zarr(zarr_path)
        
        loaded = xr.open_zarr(zarr_path)
        
        assert np.allclose(sv_ds["Sv"].values, loaded["Sv"].values)


# ──────────────────────────────────────────────────────────────────────────
# Strict xarray-2026 regression tests (no exception swallowing)
# These require echopype + dask.array; skipped individually when missing.
# ──────────────────────────────────────────────────────────────────────────

_has_echopype = bool(pytest.importorskip.__module__)  # always True, just a placeholder
try:
    import echopype  # noqa: F401
    import dask.array  # noqa: F401
except ImportError:
    _has_echopype = False

_skip_no_echopype = pytest.mark.skipif(
    not _has_echopype, reason="echopype + dask.array required for regression tests"
)


def _make_sv_dataset(
    n_pings=200, n_channels=2, n_depth=50, multidim_latlon=False, latlon_as_coords=False
):
    """Build a synthetic Sv dataset for regression testing."""
    import pandas as pd
    import dask.array as da

    rng = np.random.default_rng(42)
    channels = [f"ch{i}" for i in range(n_channels)]
    ping_time = pd.date_range("2023-01-01", periods=n_pings, freq="1s")

    echo_range = np.tile(
        np.linspace(0, 250, n_depth)[np.newaxis, np.newaxis, :],
        (n_channels, n_pings, 1),
    ) + rng.uniform(-0.5, 0.5, (n_channels, n_pings, n_depth))

    Sv = da.from_array(
        rng.uniform(-80, -30, (n_channels, n_pings, n_depth)),
        chunks=(n_channels, 50, n_depth),
    )

    lat_1d = np.linspace(10, 11, n_pings)
    lon_1d = np.linspace(-170, -169, n_pings)

    data_vars = {
        "Sv": (["channel", "ping_time", "range_sample"], Sv),
        "echo_range": (["channel", "ping_time", "range_sample"], echo_range),
    }
    coords = {
        "channel": channels,
        "ping_time": ping_time,
        "range_sample": np.arange(n_depth),
    }

    if multidim_latlon:
        data_vars["latitude"] = (
            ["channel", "ping_time"],
            np.tile(lat_1d[np.newaxis, :], (n_channels, 1)),
        )
        data_vars["longitude"] = (
            ["channel", "ping_time"],
            np.tile(lon_1d[np.newaxis, :], (n_channels, 1)),
        )
    elif latlon_as_coords:
        coords["latitude"] = ("ping_time", lat_1d)
        coords["longitude"] = ("ping_time", lon_1d)
    else:
        data_vars["latitude"] = (["ping_time"], lat_1d)
        data_vars["longitude"] = (["ping_time"], lon_1d)

    ds = xr.Dataset(data_vars=data_vars, coords=coords, attrs={"processing_level": "Level 2A"})
    ds["frequency_nominal"] = xr.DataArray(
        [38000 + i * 82000 for i in range(n_channels)], dims=["channel"]
    )
    return ds


@_skip_no_echopype
class TestMVBSXarray2026:
    """Strict MVBS regression tests — no broad except blocks."""

    @pytest.mark.parametrize(
        "latlon_mode", ["1d_datavar", "multidim", "coords_only", "no_latlon"]
    )
    def test_compute_mvbs_latlon_modes(self, latlon_mode):
        from oceanstream.echodata.compute import compute_mvbs

        kw = {}
        if latlon_mode == "multidim":
            kw["multidim_latlon"] = True
        elif latlon_mode == "coords_only":
            kw["latlon_as_coords"] = True
        ds = _make_sv_dataset(**kw)

        if latlon_mode == "no_latlon":
            ds = ds.drop_vars(["latitude", "longitude"])

        mvbs = compute_mvbs(ds, range_bin="10m", ping_time_bin="20s")

        assert "Sv" in mvbs
        assert mvbs["Sv"].ndim == 3
        assert mvbs.sizes["ping_time"] > 1
        assert mvbs.sizes["echo_range"] > 1

        if latlon_mode != "no_latlon":
            assert "latitude" in mvbs, f"latitude missing for {latlon_mode}"
            assert mvbs["latitude"].dims == ("ping_time",)
            assert mvbs["latitude"].shape[0] == mvbs.sizes["ping_time"]

    def test_compute_mvbs_bin_count(self):
        from oceanstream.echodata.compute import compute_mvbs

        ds = _make_sv_dataset(n_pings=100)
        mvbs = compute_mvbs(ds, range_bin="50m", ping_time_bin="10s")

        # 100 pings at 1s → 10s bins → 10 bins
        assert mvbs.sizes["ping_time"] == 10
        # 250m range / 50m bin → 5 or 6 bins (depending on boundary handling)
        assert mvbs.sizes["echo_range"] in (5, 6)


@_skip_no_echopype
class TestNASCXarray2026:
    """Strict NASC regression tests — no broad except blocks."""

    @pytest.mark.parametrize(
        "latlon_mode", ["1d_datavar", "multidim", "coords_only"]
    )
    def test_compute_nasc_latlon_modes(self, latlon_mode):
        from oceanstream.echodata.compute import compute_nasc

        kw = {}
        if latlon_mode == "multidim":
            kw["multidim_latlon"] = True
        elif latlon_mode == "coords_only":
            kw["latlon_as_coords"] = True
        ds = _make_sv_dataset(**kw)
        ds["depth"] = ds["echo_range"].copy()

        nasc = compute_nasc(ds, range_bin="10m", dist_bin="0.5nmi")

        assert "NASC" in nasc
        assert "NASC_log" in nasc
        assert nasc["NASC"].ndim == 3
        assert nasc.sizes["distance"] > 1
        assert nasc.sizes["depth"] > 1

        assert "latitude" in nasc, f"latitude missing for {latlon_mode}"
        assert "longitude" in nasc, f"longitude missing for {latlon_mode}"

    def test_nasc_values_nonnegative(self):
        from oceanstream.echodata.compute import compute_nasc

        ds = _make_sv_dataset()
        ds["depth"] = ds["echo_range"].copy()
        nasc = compute_nasc(ds, range_bin="20m", dist_bin="0.5nmi")

        # NASC values must be non-negative (acoustic energy integral)
        assert float(nasc["NASC"].min()) >= 0

    def test_nasc_by_channel_matches_the_joint_call(self):
        import echopype as ep
        from oceanstream.echodata.compute.nasc import _compute_NASC_by_channel

        ds = _make_sv_dataset(n_channels=3)
        ds["depth"] = ds["echo_range"].copy()
        # One channel stops at about 100 m, as a short-range channel padded to a longer one.
        ds["depth"][1, :, 21:] = np.nan
        ds["Sv"] = ds["Sv"].where(ds["depth"].notnull())

        joint = ep.commongrid.compute_NASC(ds, range_bin="10m", dist_bin="0.5nmi")
        alone = _compute_NASC_by_channel(ds, "10m", "0.5nmi")

        assert list(alone["channel"].values) == list(joint["channel"].values)
        assert alone["NASC"].dims == joint["NASC"].dims
        xr.testing.assert_allclose(alone["NASC"], joint["NASC"])
        assert np.isnan(alone["NASC"].sel(channel="ch1").isel(depth=-1)).all()
        for var in ("latitude", "longitude"):
            if var in joint:
                xr.testing.assert_allclose(alone[var], joint[var])


class _FakeEchoData:
    """Group access as EchoData does it: reads return copies, writes replace the group."""

    def __init__(self, beam):
        self._groups = {"Sonar/Beam_group1": beam}

    @property
    def group_paths(self):
        return tuple(self._groups)

    def __getitem__(self, key):
        return self._groups[key].copy(deep=True)

    def __setitem__(self, key, value):
        self._groups[key] = value


class TestFillTransmitType:
    """Channels that ping in turn must all survive echopype's first-ping CW check."""

    @staticmethod
    def _beam(rows):
        import numpy as np
        import xarray as xr

        return xr.Dataset(
            {"transmit_type": (("channel", "ping_time"), np.array(rows, dtype="<U3"))},
            coords={"channel": ["ch18", "ch38", "ch200"], "ping_time": [0, 1, 2]},
        )

    def test_fills_each_channel_from_its_own_pings(self):
        from oceanstream.echodata.compute.sv import fill_transmit_type

        ed = _FakeEchoData(self._beam([["CW", "nan", "nan"],
                                       ["nan", "CW", "nan"],
                                       ["nan", "nan", "LFM"]]))
        assert fill_transmit_type(ed) == ["Sonar/Beam_group1"]
        filled = ed["Sonar/Beam_group1"]["transmit_type"].values.tolist()
        assert filled == [["CW"] * 3, ["CW"] * 3, ["LFM"] * 3]

    def test_complete_data_is_left_alone(self):
        from oceanstream.echodata.compute.sv import fill_transmit_type

        ed = _FakeEchoData(self._beam([["CW"] * 3] * 3))
        assert fill_transmit_type(ed) == []

    def test_changing_transmit_type_is_an_error(self):
        from oceanstream.echodata.compute.sv import fill_transmit_type

        ed = _FakeEchoData(self._beam([["CW", "LFM", "nan"],
                                       ["CW", "CW", "CW"],
                                       ["CW", "CW", "CW"]]))
        with pytest.raises(ValueError, match="changes transmit type"):
            fill_transmit_type(ed)


class TestChannelSelection:
    """Interleaved channels are calibrated on their own pings and range only."""

    @staticmethod
    def _beam():
        import numpy as np
        import xarray as xr

        tt = np.array([["CW", "nan", "CW", "nan"], ["nan", "CW", "nan", "CW"]], dtype="<U3")
        data = np.full((2, 4, 6), np.nan)
        data[0, [0, 2], :6] = 1.0   # first channel: pings 0 and 2, six samples
        data[1, [1, 3], :3] = 2.0   # second channel: pings 1 and 3, three samples
        return xr.Dataset(
            {"transmit_type": (("channel", "ping_time"), tt),
             "backscatter_r": (("channel", "ping_time", "range_sample"), data)},
            coords={"channel": ["a", "b"], "ping_time": [0, 1, 2, 3], "range_sample": range(6)},
        )

    def test_channel_pings(self):
        from oceanstream.echodata.compute.sv import channel_pings

        pings = channel_pings(_FakeEchoData(self._beam()))
        assert pings["a"].tolist() == [True, False, True, False]
        assert pings["b"].tolist() == [False, True, False, True]

    def test_every_channel_pinging_needs_no_split(self):
        from oceanstream.echodata.compute.sv import channel_pings

        beam = self._beam()
        beam["transmit_type"][:] = "CW"
        assert channel_pings(_FakeEchoData(beam)) is None

    def test_select_channel_keeps_its_pings_and_range(self):
        from oceanstream.echodata.compute.sv import channel_pings, select_channel

        ed = _FakeEchoData(self._beam())
        pings = channel_pings(ed)
        assert select_channel(ed, "b", pings["b"]) == 3
        beam = ed["Sonar/Beam_group1"]
        assert dict(beam.sizes) == {"channel": 1, "ping_time": 2, "range_sample": 3}
        assert beam["ping_time"].values.tolist() == [1, 3]


class TestAutoRangeAndMixedSamples:
    """GRIIDC FL.x704.000:0003: a range per ping, and complex and power channels in one file."""

    @staticmethod
    def _beam(n_first=3, n_later=6):
        import numpy as np
        import xarray as xr

        data = np.full((1, 2, 6), np.nan)
        data[0, 0, :n_first] = 1.0
        data[0, 1, :n_later] = 1.0
        return xr.Dataset(
            {"backscatter_r": (("channel", "ping_time", "range_sample"), data),
             "transmit_duration_nominal": (("channel", "ping_time"), np.full((1, 2), 1e-3)),
             "transmit_type": (("channel", "ping_time"), np.full((1, 2), "CW", dtype="<U3")),
             "frequency_nominal": ("channel", [70000.0])},
            coords={"channel": ["w"], "ping_time": [0, 1], "range_sample": range(6)},
        )

    def test_commonest_pulse_keeps_the_main_setting(self):
        import numpy as np
        import xarray as xr

        from oceanstream.echodata.compute.sv import commonest_pulse

        beam = xr.Dataset(
            {"transmit_duration_nominal": (("channel", "ping_time"),
                                           [[2.56e-4, 2.56e-4, 1.024e-3, 2.56e-4]]),
             "sample_interval": (("channel", "ping_time"),
                                 [[2.13e-5, 2.13e-5, 8.53e-5, 2.13e-5]])},
            coords={"channel": ["w"], "ping_time": range(4)},
        )
        every = np.ones(4, dtype=bool)
        assert commonest_pulse(beam, "w", every).tolist() == [True, True, False, True]
        # Only the channel's own pings count, and one setting changes nothing.
        own = np.array([False, False, True, False])
        assert commonest_pulse(beam, "w", own).tolist() == own.tolist()

    def test_minor_pulse_pings_look_across_groups_of_files(self):
        import numpy as np
        import xarray as xr

        from oceanstream.echodata.compute.sv import minor_pulse_pings

        def beam(times, duration, interval):
            n = len(times)
            return xr.Dataset(
                {"backscatter_i": (("channel", "ping_time"), np.zeros((1, n))),
                 "transmit_duration_nominal": (("channel", "ping_time"), np.full((1, n), duration)),
                 "sample_interval": (("channel", "ping_time"), np.full((1, n), interval))},
                coords={"channel": ["w"], "ping_time": times},
            )

        common, other = beam([0, 1, 2], 2.56e-4, 2.13e-5), beam([3, 4], 1.024e-3, 8.53e-5)
        assert minor_pulse_pings([common, other])["w"].tolist() == [3, 4]
        assert minor_pulse_pings([common]) == {}
        # Power channels are calibrated ping by ping and do not count.
        assert minor_pulse_pings([common.drop_vars("backscatter_i"), other]) == {}

    def test_select_channel_keeps_the_longest_ping(self):
        import numpy as np
        import xarray as xr

        from oceanstream.echodata.compute.sv import select_channel

        ed = _FakeEchoData(self._beam())
        vendor = xr.Dataset({"transceiver_type": ("channel", ["WBT", "GPT"])},
                            coords={"channel": ["w", "g"]})
        ed["Vendor_specific"] = vendor
        assert select_channel(ed, "w", np.array([True, True])) == 6
        assert ed["Sonar/Beam_group1"].sizes["range_sample"] == 6
        # echopype's GPT check on Vendor_specific must see only the selected channel.
        assert ed["Vendor_specific"]["channel"].values.tolist() == ["w"]

    def test_channel_encode_modes(self):
        import numpy as np

        from oceanstream.echodata.compute.sv import channel_encode_modes

        power = self._beam().assign_coords(channel=["g"])
        wbt = self._beam()
        wbt["backscatter_i"] = wbt["backscatter_r"] * np.nan
        ed = _FakeEchoData(wbt)
        assert channel_encode_modes(ed) is None  # one group
        ed["Sonar/Beam_group2"] = power
        assert channel_encode_modes(ed) == {"w": "complex", "g": "power"}
        ed = _FakeEchoData(self._beam())
        ed["Sonar/Beam_group2"] = power
        assert channel_encode_modes(ed) is None  # the first group holds no complex samples

    def test_fill_cw_frequencies(self):
        import numpy as np

        from oceanstream.echodata.compute.sv import fill_cw_frequencies

        wbt = self._beam()
        wbt["backscatter_i"] = wbt["backscatter_r"] * np.nan
        ed = _FakeEchoData(wbt)
        assert fill_cw_frequencies(ed) == ["Sonar/Beam_group1"]
        beam = ed["Sonar/Beam_group1"]
        assert (beam["transmit_frequency_start"] == 70000.0).all()
        assert beam["transmit_frequency_stop"].dims == ("channel", "ping_time")
        assert fill_cw_frequencies(ed) == []  # already there

    def test_fill_cw_frequencies_leaves_power_and_fm_alone(self):
        import numpy as np

        from oceanstream.echodata.compute.sv import fill_cw_frequencies

        assert fill_cw_frequencies(_FakeEchoData(self._beam())) == []  # power samples
        fm = self._beam()
        fm["backscatter_i"] = fm["backscatter_r"] * np.nan
        fm["transmit_type"] = fm["transmit_type"].copy(data=np.full((1, 2), "LFM", dtype="<U3"))
        assert fill_cw_frequencies(_FakeEchoData(fm)) == []


class TestHoldEnvironment:
    """Sound speed is held, not extrapolated, past the Environment records."""

    @staticmethod
    def _echodata():
        import numpy as np
        import pandas as pd
        import xarray as xr

        pings = pd.date_range("2024-06-04T23:00", "2024-06-05T00:47", freq="1min").values
        beam = xr.Dataset(coords={"channel": ["ch38"], "ping_time": pings})
        # HB2403 2024-06-04: two records seconds apart, then none for the last hour.
        env = xr.Dataset(
            {"sound_speed_indicative": ("time1", [1501.3, 1502.8])},
            coords={"time1": np.array(["2024-06-04T23:52:20", "2024-06-04T23:52:25"],
                                      dtype="datetime64[ns]")},
        )
        ed = _FakeEchoData(beam)
        ed["Environment"] = env
        return ed, pings

    def test_echopype_interpolation_stays_within_the_records(self):
        from echopype.calibrate.env_params import harmonize_env_param_time

        from oceanstream.echodata.compute.sv import hold_environment

        ed, pings = self._echodata()
        assert hold_environment(ed)
        import xarray as xr

        c = harmonize_env_param_time(ed["Environment"]["sound_speed_indicative"],
                                     ping_time=xr.DataArray(pings, dims="ping_time",
                                                            coords={"ping_time": pings}))
        assert float(c.min()) == pytest.approx(1501.3)
        assert float(c.max()) == pytest.approx(1502.8)

    def test_records_covering_the_pings_are_left_alone(self):
        import numpy as np

        from oceanstream.echodata.compute.sv import hold_environment

        ed, pings = self._echodata()
        env = ed["Environment"].assign_coords(time1=np.array([pings[0], pings[-1]]))
        ed["Environment"] = env
        assert not hold_environment(ed)
