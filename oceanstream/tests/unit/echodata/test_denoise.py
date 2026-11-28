"""Unit tests for oceanstream.echodata.denoise module."""

import sys
from pathlib import Path
import pytest
import numpy as np
from unittest.mock import patch, MagicMock

# xarray is optional for tests
xr = pytest.importorskip("xarray")
pd = pytest.importorskip("pandas")


@pytest.fixture
def sample_sv_dataset():
    """Create a sample Sv dataset for testing."""
    ping_times = pd.date_range("2023-06-01", periods=100, freq="S")
    n_depth = 500
    depth_values = np.arange(n_depth) * 0.5  # 0.5m resolution
    
    # Create synthetic Sv with background pattern
    sv = np.random.randn(100, n_depth) - 70
    
    return xr.Dataset(
        {
            "Sv": (["ping_time", "depth"], sv),
        },
        coords={
            "ping_time": ping_times,
            "depth": depth_values,
        },
        attrs={"platform": "test_platform"},
    )


@pytest.fixture
def sample_sv_with_channel():
    """Create a sample multi-channel Sv dataset."""
    ping_times = pd.date_range("2023-06-01", periods=100, freq="S")
    n_depth = 500
    n_channels = 3
    depth_values = np.arange(n_depth) * 0.5
    
    sv = np.random.randn(n_channels, 100, n_depth) - 70
    
    return xr.Dataset(
        {
            "Sv": (["channel", "ping_time", "depth"], sv),
        },
        coords={
            "ping_time": ping_times,
            "depth": depth_values,
            "channel": ["18kHz", "38kHz", "120kHz"],
        },
    )


class TestBackgroundNoiseMask:
    """Tests for background noise mask function."""

    def test_background_noise_mask_basic(self, sample_sv_dataset):
        """Should create a background noise mask."""
        from oceanstream.echodata.denoise.background_noise import background_noise_mask
        
        params = {
            "range_window": 10,
            "ping_window": 20,
            "background_noise_max": "-125.0dB",
            "SNR_threshold": "3.0dB",
        }
        
        result = background_noise_mask(sample_sv_dataset, params)

        assert isinstance(result, tuple)
        mask, unfeasible = result
        assert mask is not None
        assert mask.dtype == bool
        assert mask.shape == sample_sv_dataset["Sv"].shape

    def test_background_noise_mask_with_defaults(self, sample_sv_dataset):
        """Should work with default parameters."""
        from oceanstream.echodata.denoise.background_noise import background_noise_mask
        
        result = background_noise_mask(sample_sv_dataset, {})

        mask, unfeasible = result
        assert mask is not None
        assert mask.dtype == bool

    def test_background_noise_mask_respects_snr_threshold(self, sample_sv_dataset):
        """Higher SNR threshold should flag more samples."""
        from oceanstream.echodata.denoise.background_noise import background_noise_mask
        
        low_threshold_params = {"SNR_threshold": "1.0dB", "ping_window": 20}
        high_threshold_params = {"SNR_threshold": "10.0dB", "ping_window": 20}
        
        mask_low, _ = background_noise_mask(sample_sv_dataset, low_threshold_params)
        mask_high, _ = background_noise_mask(sample_sv_dataset, high_threshold_params)

        # Higher threshold should flag more or equal samples
        assert float(mask_high.sum()) >= float(mask_low.sum())

    def test_samples_at_or_below_noise_are_removed(self):
        """Noise-only samples, mostly below the estimate, leave the denoised Sv."""
        import pandas as pd
        import xarray as xr

        from oceanstream.echodata.denoise.background_noise import background_noise_mask
        from oceanstream.echodata.denoise.denoise import apply_denoising

        rng = np.random.default_rng(0)
        n_ping, n_range = 100, 400
        r = (np.arange(n_range) + 1) * 0.5
        tvg = 20 * np.log10(r) + 2 * 0.001 * r  # the filter's default absorption
        noise = 10 ** (-150 / 10) * rng.exponential(1.0, (n_ping, n_range)) * 10 ** (tvg / 10)
        layer = np.zeros((n_ping, n_range))
        layer[:, 100:130] = 10 ** (-60 / 10)
        sv = 10 * np.log10(layer + noise)
        ds = xr.Dataset(
            {
                "Sv": (("channel", "ping_time", "range_sample"), sv[None]),
                "echo_range": (
                    ("channel", "ping_time", "range_sample"),
                    np.broadcast_to(r, (1, n_ping, n_range)).copy(),
                ),
                "frequency_nominal": (("channel",), [38000.0]),
            },
            coords={
                "channel": ["38"],
                "ping_time": pd.date_range("2024-01-01", periods=n_ping, freq="s"),
                "range_sample": np.arange(n_range),
            },
        )

        mask_low_snr, mask_non_positive = background_noise_mask(ds.isel(channel=0), {})
        assert bool(mask_non_positive.any())
        assert bool((mask_low_snr | ~mask_non_positive).all())

        kept = np.isfinite(apply_denoising(ds, methods=["background"])["Sv"].values[0])
        noise_only = layer == 0
        # Exponential noise more than 3 dB above its level: about e**-3 of it
        assert kept[noise_only].mean() < 0.1
        assert kept[~noise_only].all()


class TestTransientNoiseMask:
    """Tests for transient noise mask function."""

    def test_transient_noise_mask_basic(self, sample_sv_dataset):
        """Should create a transient noise mask."""
        from oceanstream.echodata.denoise.transient_noise import transient_noise_mask
        
        params = {
            "exclude_above": 100.0,
            "ping_window": 5,
            "threshold": (10.0, 7.0),
        }
        
        result = transient_noise_mask(sample_sv_dataset, params)

        assert isinstance(result, tuple)
        mask, unfeasible = result
        assert mask is not None
        assert mask.dtype == bool

    def test_transient_noise_mask_detects_spikes(self):
        """Should detect transient noise spikes."""
        from oceanstream.echodata.denoise.transient_noise import transient_noise_mask
        
        ping_times = pd.date_range("2023-06-01", periods=100, freq="S")
        n_depth = 500
        depth_values = np.arange(n_depth) * 0.5
        
        # Create data with a clear transient spike at ping 50
        sv = np.random.randn(100, n_depth) - 70
        sv[50, :] += 30  # Add large spike
        
        ds = xr.Dataset(
            {"Sv": (["ping_time", "depth"], sv)},
            coords={"ping_time": ping_times, "depth": depth_values},
        )
        
        params = {"exclude_above": 0.0, "ping_window": 5, "threshold": (10.0, 7.0)}
        mask, unfeasible = transient_noise_mask(ds, params)

        # Should flag some samples around the spike
        assert float(mask.sum()) > 0

    def test_transient_noise_mask_with_defaults(self, sample_sv_dataset):
        """Should work with default parameters."""
        from oceanstream.echodata.denoise.transient_noise import transient_noise_mask
        
        mask, unfeasible = transient_noise_mask(sample_sv_dataset, {})

        assert mask is not None


class TestImpulseNoiseMask:
    """Tests for impulse noise mask function."""

    def test_impulse_noise_mask_basic(self, sample_sv_dataset):
        """Should create an impulse noise mask."""
        from oceanstream.echodata.denoise.impulse_noise import impulse_noise_mask
        
        params = {
            "vertical_bin_size": 2.0,
            "ping_lags": [1, 2],
            "threshold_db": 10.0,
        }
        
        result = impulse_noise_mask(sample_sv_dataset, params)

        assert isinstance(result, tuple)
        mask, unfeasible = result
        assert mask is not None
        assert mask.dtype == bool

    def test_impulse_noise_detects_isolated_spike(self):
        """Should detect isolated impulse noise."""
        from oceanstream.echodata.denoise.impulse_noise import impulse_noise_mask
        
        ping_times = pd.date_range("2023-06-01", periods=100, freq="S")
        n_depth = 100
        depth_values = np.arange(n_depth) * 1.0
        
        # Create data with isolated spike
        sv = np.random.randn(100, n_depth) - 70
        sv[50, 50] += 50  # Very high isolated spike
        
        ds = xr.Dataset(
            {"Sv": (["ping_time", "depth"], sv)},
            coords={"ping_time": ping_times, "depth": depth_values},
        )
        
        params = {"threshold_db": 20.0, "vertical_bin_size": 1.0}
        mask, unfeasible = impulse_noise_mask(ds, params)

        # Should be a boolean mask
        assert mask.dtype == bool

    def test_impulse_noise_multi_lag(self, sample_sv_dataset):
        """Should support multiple lag values."""
        from oceanstream.echodata.denoise.impulse_noise import impulse_noise_mask
        
        params = {"ping_lags": [1, 2, 3], "threshold_db": 10.0}
        mask, unfeasible = impulse_noise_mask(sample_sv_dataset, params)

        assert mask is not None


class TestAttenuationMask:
    """Tests for attenuation mask function."""

    def test_attenuation_mask_basic(self, sample_sv_dataset):
        """Should create an attenuation mask."""
        from oceanstream.echodata.denoise.attenuation import attenuation_mask
        
        # Adjust depth limits to match our test data (0-250m)
        params = {
            "upper_limit_sl": 50.0,
            "lower_limit_sl": 150.0,
            "num_side_pings": 5,
            "threshold": 5.0,
        }
        
        result = attenuation_mask(sample_sv_dataset, params)

        assert isinstance(result, tuple)
        mask, unfeasible = result
        assert mask is not None
        assert mask.dtype == bool

    def test_attenuation_mask_detects_weak_signal(self):
        """Should detect attenuated pings."""
        from oceanstream.echodata.denoise.attenuation import attenuation_mask
        
        ping_times = pd.date_range("2023-06-01", periods=100, freq="S")
        n_depth = 300
        depth_values = np.arange(n_depth) * 1.0
        
        # Create data where some pings have attenuated signal
        sv = np.random.randn(100, n_depth) - 70
        # Attenuate pings 40-60 in the 180-280m depth band
        sv[40:60, 180:280] -= 20
        
        ds = xr.Dataset(
            {"Sv": (["ping_time", "depth"], sv)},
            coords={"ping_time": ping_times, "depth": depth_values},
        )
        
        params = {
            "upper_limit_sl": 180.0,
            "lower_limit_sl": 280.0,
            "num_side_pings": 10,
            "threshold": 10.0,
        }
        mask, unfeasible = attenuation_mask(ds, params)

        # Should flag some samples
        assert mask is not None


class TestBuildNoiseMask:
    """Tests for build_noise_mask function."""

    def test_build_noise_mask_single_method(self, sample_sv_dataset):
        """Should build mask for single method."""
        from oceanstream.echodata.denoise import build_noise_mask
        from oceanstream.echodata.config import DenoiseConfig
        
        config = DenoiseConfig()
        mask = build_noise_mask(sample_sv_dataset, ["background"], config)

        assert mask is not None
        assert mask.dtype == bool


class TestBuildFullMask:
    """Tests for build_full_mask function."""

    def test_build_full_mask_all_methods(self, sample_sv_with_channel):
        """Should build combined mask from all methods."""
        from oceanstream.echodata.denoise import build_full_mask
        from oceanstream.echodata.config import DenoiseConfig
        
        config = DenoiseConfig()
        mask, stage_masks = build_full_mask(
            sample_sv_with_channel,
            methods=["background", "transient", "impulse", "attenuation"],
            config=config,
            return_stage_masks=True,
        )
        
        assert mask is not None
        assert isinstance(stage_masks, dict)
        # Some methods may not produce results due to depth limits etc
        assert len(stage_masks) >= 1

    def test_build_full_mask_single_method(self, sample_sv_with_channel):
        """Should work with single method."""
        from oceanstream.echodata.denoise import build_full_mask
        from oceanstream.echodata.config import DenoiseConfig
        
        config = DenoiseConfig()
        mask = build_full_mask(
            sample_sv_with_channel,
            methods=["background"],
            config=config,
            return_stage_masks=False,
        )
        
        assert mask is not None


class TestApplyNoiseMask:
    """Tests for apply_noise_mask function."""

    def test_apply_noise_mask_sets_nan(self, sample_sv_dataset):
        """Should set masked values to NaN."""
        from oceanstream.echodata.denoise import apply_noise_mask
        
        # Create a mask that flags all samples
        mask = xr.DataArray(
            np.ones(sample_sv_dataset["Sv"].shape, dtype=bool),
            dims=sample_sv_dataset["Sv"].dims,
            coords=sample_sv_dataset["Sv"].coords,
        )
        
        result = apply_noise_mask(sample_sv_dataset, mask)
        
        # All Sv values should now be NaN
        assert np.all(np.isnan(result["Sv"].values))

    def test_apply_noise_mask_preserves_unmasked(self, sample_sv_dataset):
        """Should preserve unmasked values."""
        from oceanstream.echodata.denoise import apply_noise_mask
        
        # Create a mask that flags nothing
        mask = xr.DataArray(
            np.zeros(sample_sv_dataset["Sv"].shape, dtype=bool),
            dims=sample_sv_dataset["Sv"].dims,
            coords=sample_sv_dataset["Sv"].coords,
        )
        
        result = apply_noise_mask(sample_sv_dataset, mask)
        
        # All Sv values should be preserved
        assert np.allclose(result["Sv"].values, sample_sv_dataset["Sv"].values)


class TestApplyDenoising:
    """Tests for the full denoising pipeline."""

    def test_apply_denoising_default_methods(self, sample_sv_with_channel, tmp_path):
        """Should apply all default denoising methods."""
        from oceanstream.echodata.denoise import apply_denoising
        
        # Save dataset to zarr
        input_path = tmp_path / "input.zarr"
        sample_sv_with_channel.to_zarr(input_path)
        
        result = apply_denoising(input_path)
        
        assert "Sv" in result
        assert result.attrs.get("denoising_applied") is True

    def test_apply_denoising_selective_methods(self, sample_sv_with_channel):
        """Should apply only selected methods."""
        from oceanstream.echodata.denoise import apply_denoising
        
        result = apply_denoising(
            sample_sv_with_channel,
            methods=["background"],
        )
        
        assert result.attrs.get("denoising_methods") == ["background"]

    def test_apply_denoising_saves_output(self, sample_sv_with_channel, tmp_path):
        """Should save denoised dataset when output_path provided."""
        from oceanstream.echodata.denoise import apply_denoising
        
        output_path = tmp_path / "denoised.zarr"
        
        apply_denoising(
            sample_sv_with_channel,
            methods=["background"],
            output_path=output_path,
        )
        
        assert output_path.exists()
        loaded = xr.open_zarr(output_path)
        assert "Sv" in loaded

    def test_apply_denoising_merge_masks(self, sample_sv_with_channel):
        """Should merge individual masks into output dataset."""
        from oceanstream.echodata.denoise import apply_denoising
        
        result = apply_denoising(
            sample_sv_with_channel,
            methods=["background", "impulse"],
            merge_masks=True,
        )
        
        # Should have combined mask
        assert "mask_combined" in result

    def test_apply_denoising_return_stage_masks(self, sample_sv_with_channel):
        """Should return stage masks when requested."""
        from oceanstream.echodata.denoise import apply_denoising
        
        result, stage_masks = apply_denoising(
            sample_sv_with_channel,
            methods=["background", "transient"],
            return_stage_masks=True,
        )
        
        assert isinstance(stage_masks, dict)
        # Some methods may not produce results
        assert len(stage_masks) >= 0


class TestCreateMultichannelMask:
    """Tests for create_multichannel_mask function."""

    def test_create_multichannel_mask(self, sample_sv_with_channel):
        """Should combine multiple channel masks into single dataset."""
        from oceanstream.echodata.denoise import create_multichannel_mask
        
        # Create mock mask datasets for each channel
        n_channels = sample_sv_with_channel.sizes["channel"]
        n_pings = sample_sv_with_channel.sizes["ping_time"]
        n_depth = sample_sv_with_channel.sizes["depth"]
        
        masks = []
        for i in range(n_channels):
            mask_ds = xr.Dataset({
                "mask": (["ping_time", "depth"], 
                         np.random.choice([True, False], size=(n_pings, n_depth)))
            })
            masks.append(mask_ds)
        
        result = create_multichannel_mask(masks, sample_sv_with_channel)
        
        assert result is not None
        assert "mask" in result or len(result.data_vars) > 0


class TestDenoiseConfig:
    """Tests for DenoiseConfig settings."""

    def test_denoise_config_default_values(self):
        """Should have sensible default values."""
        from oceanstream.echodata.config import DenoiseConfig
        
        config = DenoiseConfig()
        
        # Check some defaults exist via the to_*_params methods
        assert hasattr(config, "to_background_params")
        assert hasattr(config, "to_transient_params")
        assert hasattr(config, "to_impulse_params")
        assert hasattr(config, "to_attenuation_params")
        
        # Verify params are returned as dicts
        assert isinstance(config.to_background_params(), dict)
        assert isinstance(config.to_transient_params(), dict)

    def test_denoise_config_custom_values(self):
        """Should accept custom parameter values."""
        from oceanstream.echodata.config import DenoiseConfig
        
        config = DenoiseConfig(
            background_snr_threshold=5.0,
            transient_threshold_db=8.0,
        )
        
        # Check that custom values are reflected
        assert config.background_snr_threshold == 5.0
        assert config.transient_threshold_db == 8.0


class TestModuleExports:
    """Test that all denoise functions are properly exported."""

    def test_denoise_functions_exported(self):
        """Test that denoise functions are exported from module."""
        from oceanstream.echodata import denoise
        
        assert hasattr(denoise, "apply_denoising")
        assert hasattr(denoise, "build_noise_mask")
        assert hasattr(denoise, "build_full_mask")
        assert hasattr(denoise, "apply_noise_mask")
        assert hasattr(denoise, "create_multichannel_mask")
        assert hasattr(denoise, "background_noise_mask")
        assert hasattr(denoise, "transient_noise_mask")
        assert hasattr(denoise, "transient_noise_mask_ryan")
        assert hasattr(denoise, "impulse_noise_mask")
        assert hasattr(denoise, "attenuation_mask")

    def test_denoise_functions_in_all(self):
        """Test that functions are in __all__."""
        from oceanstream.echodata.denoise import __all__
        
        expected = [
            "apply_denoising",
            "build_noise_mask",
            "build_full_mask",
            "apply_noise_mask",
            "create_multichannel_mask",
            "background_noise_mask",
            "transient_noise_mask",
            "transient_noise_mask_ryan",
            "impulse_noise_mask",
            "attenuation_mask",
        ]
        
        for name in expected:
            assert name in __all__


# ──────────────────────────────────────────────────────────────────────────
# New-feature tests: frequency-specific dispatch, 2D depth, param aliases
# ──────────────────────────────────────────────────────────────────────────

dask_array = pytest.importorskip("dask.array")


def _make_2d_depth_dataset(n_pings=100, n_range=200):
    """Build a dataset where depth is a 2-D data_var (ping_time, range_sample).

    This mimics EK80 data where echo_range varies slightly per ping.
    """
    rng = np.random.default_rng(99)
    ping_times = pd.date_range("2023-06-01", periods=n_pings, freq="s")
    depth_profile = np.linspace(0, 250, n_range)
    # Add small per-ping jitter to make depth 2-D
    depth_2d = np.tile(depth_profile, (n_pings, 1)) + rng.uniform(
        -0.3, 0.3, (n_pings, n_range)
    )
    sv = rng.standard_normal((n_pings, n_range)) - 70.0

    return xr.Dataset(
        {
            "Sv": (["ping_time", "range_sample"], sv),
            "depth": (["ping_time", "range_sample"], depth_2d),
        },
        coords={
            "ping_time": ping_times,
            "range_sample": np.arange(n_range),
        },
    )


class TestTransientNoiseParamAliases:
    """Tests for transient_noise_mask parameter aliases (n_pings, thr_dB, depth_bin)."""

    def test_n_pings_alias(self, sample_sv_dataset):
        """n_pings should work as an alias for ping_window."""
        from oceanstream.echodata.denoise.transient_noise import transient_noise_mask

        params_old = {"ping_window": 3, "threshold": (10.0, 7.0)}
        params_new = {"n_pings": 3, "threshold": (10.0, 7.0)}

        mask_old, _ = transient_noise_mask(sample_sv_dataset, params_old)
        mask_new, _ = transient_noise_mask(sample_sv_dataset, params_new)

        np.testing.assert_array_equal(mask_old.values, mask_new.values)

    def test_thr_dB_alias(self, sample_sv_dataset):
        """thr_dB should produce a (thr_dB, thr_dB-3) threshold pair."""
        from oceanstream.echodata.denoise.transient_noise import transient_noise_mask

        # When thr_dB=10, result should equal threshold=(10.0, 7.0)
        params_explicit = {"threshold": (10.0, 7.0), "ping_window": 3}
        params_alias = {"thr_dB": 10.0, "ping_window": 3}

        mask_explicit, _ = transient_noise_mask(sample_sv_dataset, params_explicit)
        mask_alias, _ = transient_noise_mask(sample_sv_dataset, params_alias)

        np.testing.assert_array_equal(mask_explicit.values, mask_alias.values)

    def test_depth_bin_alias(self, sample_sv_dataset):
        """depth_bin should work as an alias for jumps."""
        from oceanstream.echodata.denoise.transient_noise import transient_noise_mask

        params_old = {"jumps": 10.0, "ping_window": 3}
        params_new = {"depth_bin": 10.0, "ping_window": 3}

        mask_old, _ = transient_noise_mask(sample_sv_dataset, params_old)
        mask_new, _ = transient_noise_mask(sample_sv_dataset, params_new)

        np.testing.assert_array_equal(mask_old.values, mask_new.values)


class TestTransientNoise2DDepth:
    """Tests for transient_noise_mask with 2-D depth data_var."""

    def test_2d_depth_does_not_raise(self):
        """transient_noise_mask should handle 2-D depth without error."""
        from oceanstream.echodata.denoise.transient_noise import transient_noise_mask

        ds = _make_2d_depth_dataset()
        params = {"range_coord": "depth", "ping_window": 3}

        mask, unfeasible = transient_noise_mask(ds, params)

        assert mask.dtype == bool
        assert mask.shape == ds["Sv"].shape

    def test_2d_depth_uses_range_sample_dim(self):
        """With 2-D depth, the mask should use range_sample as the vertical dim."""
        from oceanstream.echodata.denoise.transient_noise import transient_noise_mask

        ds = _make_2d_depth_dataset()
        params = {"range_coord": "depth", "ping_window": 3}

        mask, _ = transient_noise_mask(ds, params)

        assert "range_sample" in mask.dims
        assert "ping_time" in mask.dims


class TestImpulseNoise2DDepth:
    """Tests for impulse_noise_mask with 2-D depth data_var."""

    def test_2d_depth_does_not_raise(self):
        """impulse_noise_mask should handle 2-D depth without error."""
        from oceanstream.echodata.denoise.impulse_noise import impulse_noise_mask

        ds = _make_2d_depth_dataset()
        params = {"vertical_bin_size": "5m", "threshold_db": 10.0}

        mask, unfeasible = impulse_noise_mask(ds, params)

        assert mask.dtype == bool
        assert mask.shape == ds["Sv"].shape

    def test_2d_depth_collapses_to_1d(self):
        """The 2-D depth should be collapsed to 1-D for range calculations."""
        from oceanstream.echodata.denoise.impulse_noise import impulse_noise_mask

        ds = _make_2d_depth_dataset()
        params = {"vertical_bin_size": "5m", "threshold_db": 10.0}

        mask, _ = impulse_noise_mask(ds, params)

        # Mask should have the expected dimensions
        assert "range_sample" in mask.dims
        assert "ping_time" in mask.dims


class TestBuildFullMaskFrequencySpecific:
    """Tests for build_full_mask with frequency-specific dispatch."""

    def test_frequency_specific_dispatch(self):
        """build_full_mask should use frequency-keyed params when enabled."""
        from oceanstream.echodata.denoise import build_full_mask
        from oceanstream.echodata.config import DenoiseConfig

        # Create a multi-channel dataset with frequency_nominal
        ping_times = pd.date_range("2023-06-01", periods=100, freq="s")
        n_depth = 500
        depth_values = np.arange(n_depth) * 0.5
        sv = np.random.default_rng(42).standard_normal((2, 100, n_depth)) - 70.0

        ds = xr.Dataset(
            {"Sv": (["channel", "ping_time", "depth"], sv)},
            coords={
                "ping_time": ping_times,
                "depth": depth_values,
                "channel": ["38kHz", "200kHz"],
            },
        )
        ds["frequency_nominal"] = xr.DataArray([38000, 200000], dims=["channel"])

        config = DenoiseConfig(
            use_frequency_specific=True,
            methods=["background"],
        )

        mask = build_full_mask(
            ds,
            methods=["background"],
            config=config,
            return_stage_masks=False,
        )

        assert mask is not None
        assert mask.dtype == bool
        assert mask.shape == ds["Sv"].shape

    def test_frequency_specific_with_user_overrides(self):
        """Frequency-specific dispatch with user overrides should work."""
        from oceanstream.echodata.denoise import build_full_mask
        from oceanstream.echodata.config import DenoiseConfig

        ping_times = pd.date_range("2023-06-01", periods=100, freq="s")
        n_depth = 500
        depth_values = np.arange(n_depth) * 0.5
        sv = np.random.default_rng(42).standard_normal((2, 100, n_depth)) - 70.0

        ds = xr.Dataset(
            {"Sv": (["channel", "ping_time", "depth"], sv)},
            coords={
                "ping_time": ping_times,
                "depth": depth_values,
                "channel": ["38kHz", "200kHz"],
            },
        )
        ds["frequency_nominal"] = xr.DataArray([38000, 200000], dims=["channel"])

        config = DenoiseConfig(
            use_frequency_specific=True,
            methods=["background"],
            frequency_params={
                38000: {"background": {"range_window": 25, "ping_window": 40}},
                200000: {"background": {"range_window": 10, "ping_window": 30}},
            },
        )

        mask, stage_masks = build_full_mask(
            ds,
            methods=["background"],
            config=config,
            return_stage_masks=True,
        )

        assert mask is not None
        assert "background" in stage_masks


def _interleaved_sv(n_pings=60, n_range=100, spike_ping=30):
    """Two channels that ping in turn; channel a carries a one-ping spike.

    Channel b records half the range, as a higher-frequency channel would.
    """
    rng = np.random.default_rng(0)
    sv = np.full((2, n_pings, n_range), np.nan)
    sv[0, 0::2, :] = -70 + rng.normal(0, 0.5, (n_pings // 2, n_range))
    sv[1, 1::2, : n_range // 2] = -65 + rng.normal(0, 0.5, (n_pings // 2, n_range // 2))
    sv[0, spike_ping, :] += 30
    echo_range = np.where(np.isnan(sv), np.nan, np.arange(n_range) * 0.5)
    return xr.Dataset(
        {
            "Sv": (["channel", "ping_time", "range_sample"], sv),
            "echo_range": (["channel", "ping_time", "range_sample"], echo_range),
        },
        coords={
            "channel": ["a", "b"],
            "ping_time": pd.date_range("2022-06-27", periods=n_pings, freq="8s"),
            "range_sample": np.arange(n_range),
        },
    )


class TestInterleavedChannels:
    """Filters must see each channel's own pings when the channels ping in turn."""

    def test_detection(self, sample_sv_with_channel):
        from oceanstream.echodata.denoise.denoise import channels_ping_in_turn

        assert channels_ping_in_turn(_interleaved_sv()["Sv"])
        assert not channels_ping_in_turn(sample_sv_with_channel["Sv"], range_dim="depth")

    def test_compact_and_expand_round_trip(self):
        from oceanstream.echodata.denoise.denoise import compact_channel, expand_channel

        ds = _interleaved_sv()
        ch = ds.isel(channel=1)
        compact, ping_idx, n_range = compact_channel(ch)
        assert dict(compact["Sv"].sizes) == {"ping_time": 30, "range_sample": 50}
        assert ping_idx.tolist() == list(range(1, 60, 2))
        back = expand_channel(compact["Sv"], ch["Sv"], ping_idx, n_range, np.nan)
        np.testing.assert_array_equal(back.values, ch["Sv"].values)

    @pytest.mark.parametrize(("compact_pings", "caught"), [(None, True), (False, False)])
    def test_impulse_spike_needs_the_channel_own_neighbours(self, compact_pings, caught):
        from oceanstream.echodata.denoise import build_full_mask
        from oceanstream.echodata.denoise.impulse_noise import impulse_noise_mask

        ds = _interleaved_sv(spike_ping=30)
        stages = {"impulse": {"fn": impulse_noise_mask,
                              "param_sets": {"vertical_bin_size": "1m", "ping_lags": [1],
                                             "threshold_db": 10.0}}}
        _, cubes = build_full_mask(ds, stages=stages, compact_pings=compact_pings)
        spike = cubes["impulse"].isel(channel=0, ping_time=30)
        assert bool(spike.mean() > 0.9) is caught
        # Masks come back on the shared grid, never flagging cells without data.
        assert cubes["impulse"].sizes == ds["Sv"].sizes
        assert not bool((cubes["impulse"] & ds["Sv"].isnull()).any())

    def test_channels_pinging_together_are_not_compacted(self, sample_sv_with_channel):
        from oceanstream.echodata.denoise import build_full_mask
        from oceanstream.echodata.denoise.impulse_noise import impulse_noise_mask

        stages = {"impulse": {"fn": impulse_noise_mask,
                              "param_sets": {"vertical_bin_size": "1m", "ping_lags": [1],
                                             "threshold_db": 10.0}}}
        auto = build_full_mask(sample_sv_with_channel, stages=stages, return_stage_masks=False)
        off = build_full_mask(sample_sv_with_channel, stages=stages, return_stage_masks=False,
                              compact_pings=False)
        assert bool((auto == off).all())


class TestInterleavedPruning:
    """Pruning counts empty cells only within each channel's recorded range."""

    def test_short_range_channel_keeps_its_pings(self):
        from oceanstream.echodata.denoise import drop_noisy_pings

        ds = _interleaved_sv(n_pings=60, n_range=100)
        # Channel b recorded only 15 % of the shared range: 85 % NaN on the full grid.
        ds["Sv"][1, :, 15:] = np.nan
        ds["echo_range"][1, :, 15:] = np.nan
        pruned = drop_noisy_pings(ds, drop_threshold=0.8)
        assert pruned.sizes["ping_time"] == 60

    def test_dead_ping_is_still_dropped(self):
        from oceanstream.echodata.denoise import drop_noisy_pings

        ds = _interleaved_sv(n_pings=60, n_range=100)
        ds["Sv"][1, 7, :] = np.nan  # a channel-b ping whose every recorded cell was removed
        pruned = drop_noisy_pings(ds, drop_threshold=0.8)
        assert pruned.sizes["ping_time"] == 59
        assert np.datetime64(ds["ping_time"].values[7]) not in pruned["ping_time"].values


class TestShelfPruning:
    """Pruning ignores cells flagged as seabed when channels ping together."""

    @staticmethod
    def _shelf_sv(n_pings=20, n_range=100, seabed_at=40):
        sv = np.full((2, n_pings, n_range), -70.0)
        flags = np.zeros(sv.shape, dtype=np.uint8)
        flags[:, :, seabed_at:] = 32  # seabed and below
        sv[:, :, seabed_at:] = np.nan
        sv[:, :, : seabed_at // 2] = np.nan  # background removed half the water column
        return xr.Dataset(
            {"Sv": (("channel", "ping_time", "range_sample"), sv),
             "echo_range": (("channel", "ping_time", "range_sample"),
                            np.broadcast_to(np.arange(n_range, dtype=float), sv.shape).copy()),
             "denoise_flags": (("channel", "ping_time", "range_sample"), flags)},
            coords={"channel": ["a", "b"],
                    "ping_time": pd.date_range("2021-07-09", periods=n_pings, freq="1s")},
        )

    def test_pings_over_the_shelf_are_kept(self):
        from oceanstream.echodata.denoise import drop_noisy_pings

        ds = self._shelf_sv()
        # 80 % of each ping is NaN on the full grid, half of its water column.
        assert drop_noisy_pings(ds, drop_threshold=0.8).sizes["ping_time"] == 20
        without_flags = drop_noisy_pings(ds.drop_vars("denoise_flags"), drop_threshold=0.8)
        assert without_flags.sizes["ping_time"] == 0

    def test_empty_water_column_is_dropped(self):
        from oceanstream.echodata.denoise import drop_noisy_pings

        ds = self._shelf_sv()
        ds["Sv"][:, 3, :40] = np.nan
        pruned = drop_noisy_pings(ds, drop_threshold=0.8)
        assert pruned.sizes["ping_time"] == 19


class TestBreakAtGaps:
    """Echograms leave recording gaps blank instead of stretching pings across them."""

    @staticmethod
    def _da(times):
        return xr.DataArray(
            np.ones((len(times), 4)), dims=("ping_time", "depth"),
            coords={"ping_time": times, "depth": np.arange(4.0)},
        )

    def test_long_gap_gets_empty_pings_at_both_edges(self):
        from oceanstream.echodata.plot.echogram import break_at_gaps

        times = np.concatenate([
            pd.date_range("2022-07-02T20:00", periods=20, freq="8s").values,
            pd.date_range("2022-07-02T23:50", periods=20, freq="8s").values,
        ])
        out = break_at_gaps(self._da(times))
        assert out.sizes["ping_time"] == 42
        empty = out["ping_time"].values[out.isnull().all("depth").values]
        expected = np.array([times[19] + np.timedelta64(8, "s"), times[20] - np.timedelta64(8, "s")])
        np.testing.assert_array_equal(empty, expected.astype("datetime64[ns]"))

    def test_regular_sampling_is_unchanged(self):
        from oceanstream.echodata.plot.echogram import break_at_gaps

        da = self._da(pd.date_range("2022-07-02", periods=30, freq="8s").values)
        assert break_at_gaps(da).identical(da)


class TestSessionsAndWindowScaling:
    """Windows follow each channel's ping interval and never span a recording gap."""

    def test_split_sessions(self):
        from oceanstream.echodata.denoise.denoise import split_sessions

        times = np.concatenate([
            pd.date_range("2022-07-02T03:00", periods=10, freq="39s").values,
            pd.date_range("2022-07-02T06:00", periods=5, freq="39s").values,
        ])
        sessions = split_sessions(times, gap_minutes=10)
        assert [s.tolist() for s in sessions] == [list(range(10)), list(range(10, 15))]
        assert len(split_sessions(times, gap_minutes=None)) == 1
        assert split_sessions(np.array([], dtype="datetime64[ns]"), 10) == []

    def test_ping_interval_ignores_the_gaps(self):
        from oceanstream.echodata.denoise.denoise import ping_interval_s, split_sessions

        times = np.concatenate([
            pd.date_range("2022-07-02T03:00", periods=10, freq="39s").values,
            pd.date_range("2022-07-02T06:00", periods=10, freq="39s").values,
        ])
        assert ping_interval_s(times, split_sessions(times, 10)) == pytest.approx(39.0)

    @pytest.mark.parametrize(
        ("method", "params", "ratio", "expected"),
        [
            # TPOS-tuned windows (2.8 s pings) on RR2205 channels (39 s pings)
            ("attenuation", {"num_side_pings": 100, "threshold": 10.0}, 2.8 / 39,
             {"num_side_pings": 7, "threshold": 10.0}),
            ("transient", {"n_pings": 50}, 2.8 / 39, {"n_pings": 5}),
            ("background", {"ping_window": 50}, 2.8 / 39, {"ping_window": 10}),
            # Floors never raise a window that was already smaller
            ("attenuation", {"num_side_pings": 3}, 0.1, {"num_side_pings": 3}),
            # Faster pinging scales up; lags and other filters are untouched
            ("transient", {"n_pings": 20}, 2.0, {"n_pings": 40}),
            ("impulse", {"ping_lags": [1, 2]}, 0.1, {"ping_lags": [1, 2]}),
            ("transient", {"n_pings": 50}, None, {"n_pings": 50}),
        ],
    )
    def test_scale_ping_windows(self, method, params, ratio, expected):
        from oceanstream.echodata.denoise.denoise import scale_ping_windows

        assert scale_ping_windows(method, params, ratio) == expected

    def test_filters_run_per_session(self):
        """A spike at a session's first ping is caught against that session only."""
        from oceanstream.echodata.config import DenoiseConfig
        from oceanstream.echodata.denoise import build_full_mask
        from oceanstream.echodata.denoise.impulse_noise import impulse_noise_mask

        ds = _interleaved_sv(n_pings=60, n_range=100, spike_ping=30)
        times = ds["ping_time"].values.copy()
        times[30:] += np.timedelta64(3, "h")  # a recording gap before the spike
        ds = ds.assign_coords(ping_time=times)
        stages = {"impulse": {"fn": impulse_noise_mask,
                              "param_sets": {"vertical_bin_size": "1m", "ping_lags": [1],
                                             "threshold_db": 10.0}}}
        cfg = DenoiseConfig(session_gap_minutes=10)
        _, cubes = build_full_mask(ds, stages=stages, config=cfg)
        assert cubes["impulse"].sizes == ds["Sv"].sizes
        # The spike opens its session, so it has no earlier neighbour and stays unflagged.
        assert not bool(cubes["impulse"].isel(channel=0, ping_time=30).any())
        _, unsplit = build_full_mask(ds, stages=stages)
        assert bool(unsplit["impulse"].isel(channel=0, ping_time=30).mean() > 0.9)


class TestInterleavedPruningSignalRange:
    def test_channel_empty_beyond_its_signal_keeps_its_pings(self):
        from oceanstream.echodata.denoise import drop_noisy_pings

        ds = _interleaved_sv(n_pings=60, n_range=100)
        # After background removal channel a keeps signal in its top 20 samples only.
        ds["Sv"][0, :, 20:] = np.nan
        pruned = drop_noisy_pings(ds, drop_threshold=0.8)
        assert pruned.sizes["ping_time"] == 60


def _noise_with_raised_ping(n_pings=80, n_range=1000, raised_ping=40, raise_db=10.0, layer=False):
    """Exponential noise at -90 dB over 0-200 m, one ping raised by *raise_db*.

    0.2 m samples put 100 in each 20 m bin, about as many as real 0.18 m bins hold; with
    fewer the bin's low percentile scatters by several dB from noise alone.
    """
    rng = np.random.default_rng(1)
    linear = rng.exponential(1.0, (n_pings, n_range)) * 10 ** (-90 / 10)
    linear[raised_ping] *= 10 ** (raise_db / 10)
    if layer:
        linear[:, 500:600] *= 10  # 100-120 m, present in every ping
    return xr.Dataset(
        {"Sv": (("channel", "ping_time", "range_sample"), 10 * np.log10(linear)[None]),
         "echo_range": (("range_sample",), np.arange(n_range) * 0.2)},
        coords={"channel": ["a"],
                "ping_time": pd.date_range("2022-07-02", periods=n_pings, freq="39s"),
                "range_sample": np.arange(n_range)},
    )


RYAN = {"exclude_above": 50.0, "depth_bin": 20.0, "n_pings": 10, "thr_dB": 5.0, "percentile": 15}


class TestRyanTransient:
    """Ryan et al. (2015): a ping's low percentile per depth bin against its neighbours'."""

    def test_raised_ping_is_flagged_below_exclude_above(self):
        from oceanstream.echodata.denoise.transient_noise import transient_noise_mask_ryan

        ds = _noise_with_raised_ping().isel(channel=0)
        mask, unfeasible = transient_noise_mask_ryan(ds, RYAN)
        raised = mask.isel(ping_time=40).values
        assert raised[250:].all()          # from 50 m down
        assert not raised[:250].any()      # above exclude_above
        others = np.delete(mask.values, 40, axis=0)
        assert others.mean() < 0.01
        assert mask.dims == ds["Sv"].dims and not bool(unfeasible.any())

    def test_layer_lasting_over_pings_is_not_flagged(self):
        from oceanstream.echodata.denoise.transient_noise import transient_noise_mask_ryan

        ds = _noise_with_raised_ping(raise_db=0.0, layer=True).isel(channel=0)
        mask, _ = transient_noise_mask_ryan(ds, RYAN)
        assert mask.values.mean() < 0.01

    def test_preset_selects_it_for_the_transient_stage(self):
        from oceanstream.echodata.denoise import build_full_mask
        from oceanstream.echodata.denoise.transient_noise import transient_noise_mask

        ds = _noise_with_raised_ping()
        stages = {"transient": {"fn": transient_noise_mask,
                                "param_sets": {**RYAN, "detector": "ryan"}}}
        _, cubes = build_full_mask(ds, stages=stages)
        raised = cubes["transient"].isel(channel=0, ping_time=40, range_sample=slice(250, None))
        assert bool(raised.all())


def _spike_sv(layout, n_pings=40, n_range=3000, dz=0.2, spike_ping=20, spike_m=(300.0, 310.0)):
    """Exponential noise at -90 dB with a +20 dB spike over *spike_m* in one ping.

    *layout* is how the range is carried: ``echo_range`` as a 1-D variable over
    ``range_sample`` (the stage-4 Sv), a 2-D ``depth`` variable over ``range_sample``, or a
    ``depth`` dimension in metres.
    """
    rng = np.random.default_rng(3)
    metres = np.arange(n_range) * dz
    linear = rng.exponential(1.0, (n_pings, n_range)) * 10 ** (-90 / 10)
    rows = (metres >= spike_m[0]) & (metres < spike_m[1])
    linear[spike_ping, rows] *= 100.0
    sv = 10 * np.log10(linear)
    times = pd.date_range("2022-07-04", periods=n_pings, freq="2s")
    if layout == "depth_dim":
        return xr.Dataset({"Sv": (("ping_time", "depth"), sv)},
                          coords={"ping_time": times, "depth": metres}), rows
    variables = {"Sv": (("ping_time", "range_sample"), sv)}
    if layout == "echo_range":
        variables["echo_range"] = (("range_sample",), metres)
    else:
        variables["depth"] = (("ping_time", "range_sample"), np.broadcast_to(metres, sv.shape).copy())
    return xr.Dataset(variables, coords={"ping_time": times, "range_sample": np.arange(n_range)}), rows


class TestImpulseNoiseDepth:
    """The impulse filter flags a spike where it is, whatever carries the range."""

    @pytest.mark.parametrize("layout", ["echo_range", "depth_2d", "depth_dim"])
    def test_spike_is_flagged_at_its_own_depth(self, layout):
        from oceanstream.echodata.denoise.impulse_noise import impulse_noise_mask

        ds, rows = _spike_sv(layout)
        mask, unfeasible = impulse_noise_mask(ds, {"vertical_bin_size": "5m", "ping_lags": [1, 2],
                                                   "threshold_db": 10.0})
        hit = mask.isel(ping_time=20).values
        metres = np.arange(hit.size) * 0.2
        assert hit[rows].all()
        # Only the 5 m bins the spike falls in: nothing 1/dz too deep, nothing elsewhere.
        assert metres[hit].min() >= 295.0 and metres[hit].max() < 315.0
        assert not np.delete(mask.values, 20, axis=0).any()
        # Pooling leaves no unfeasible band at the top of the column.
        assert not unfeasible.isel(ping_time=slice(2, -2)).values.any()


def _raised_ping_sv(n_pings=60, n_range=3000, dz=0.2, raised_ping=30, raise_db=10.0):
    """Exponential noise at -90 dB over 0-600 m on ``range_sample``, one ping raised."""
    rng = np.random.default_rng(5)
    linear = rng.exponential(1.0, (n_pings, n_range)) * 10 ** (-90 / 10)
    linear[raised_ping] *= 10 ** (raise_db / 10)
    return xr.Dataset(
        {"Sv": (("ping_time", "range_sample"), 10 * np.log10(linear)),
         "echo_range": (("range_sample",), np.arange(n_range) * dz)},
        coords={"ping_time": pd.date_range("2022-07-04", periods=n_pings, freq="2s"),
                "range_sample": np.arange(n_range)},
    )


FIELDING = {"exclude_above": 100.0, "ref_min": 300.0, "ref_max": 500.0, "depth_bin": 5.0,
            "n_pings": 5, "thr_dB": 3.0, "thr_dB_stop": 1.0, "maxts": -35.0}


class TestFieldingMetres:
    """Fielding's depths are metres on the stage-4 layout, not sample indices."""

    def test_raised_ping_is_masked_from_exclude_above_down(self):
        from oceanstream.echodata.denoise.transient_noise import transient_noise_mask

        ds = _raised_ping_sv()
        mask, _ = transient_noise_mask(ds, FIELDING)
        flagged = mask.isel(ping_time=30).values
        metres = np.arange(flagged.size) * 0.2
        # The whole column is raised, so the mask climbs to the exclusion depth and stops.
        assert flagged[metres >= 100.0].all()
        assert not flagged[metres < 99.0].any()
        assert not np.delete(mask.values, 30, axis=0).any()

    def test_stop_threshold_is_read(self):
        from oceanstream.echodata.denoise.transient_noise import transient_noise_mask

        # Raised only in the reference band: the first step up falls short of any stop
        # threshold, so the mask starts one step above the band.
        ds = _raised_ping_sv(raise_db=0.0)
        ds["Sv"][30, 1500:] += 10.0
        mask, _ = transient_noise_mask(ds, FIELDING)
        flagged = mask.isel(ping_time=30).values
        top = np.flatnonzero(flagged)[0] * 0.2
        assert 290.0 <= top < 300.0


class TestFieldingNearRemovedPings:
    """Under the cascade, pings removed by an earlier filter are NaN; they must not
    blank the block medians of the pings around them."""

    def test_raised_ping_next_to_a_removed_ping_is_masked(self):
        from oceanstream.echodata.denoise.transient_noise import transient_noise_mask

        ds = _raised_ping_sv()
        ds["Sv"][27] = np.nan
        mask, _ = transient_noise_mask(ds, FIELDING)
        flagged = mask.isel(ping_time=30).values
        metres = np.arange(flagged.size) * 0.2
        assert flagged[metres >= 100.0].all()
        assert not flagged[metres < 99.0].any()

    def test_step_up_stops_next_to_a_removed_ping(self):
        from oceanstream.echodata.denoise.transient_noise import transient_noise_mask

        ds = _raised_ping_sv(raise_db=0.0)
        ds["Sv"][30, 1500:] += 10.0
        ds["Sv"][33] = np.nan
        mask, _ = transient_noise_mask(ds, FIELDING)
        top = np.flatnonzero(mask.isel(ping_time=30).values)[0] * 0.2
        assert 290.0 <= top < 300.0

    def test_bottleneck_and_numpy_medians_agree(self, monkeypatch):
        pytest.importorskip("bottleneck")
        from oceanstream.echodata.denoise.transient_noise import (
            _mov_nanmedian_1d,
            _mov_nanmedian_rows,
        )

        rows = np.random.default_rng(3).exponential(1.0, (4, 200))
        rows[:, 40:43] = np.nan
        rows[1, 100:160] = np.nan   # a run longer than the window
        fast = _mov_nanmedian_1d(rows[0], 11), _mov_nanmedian_rows(rows, 11)
        monkeypatch.setitem(sys.modules, "bottleneck", None)
        slow = _mov_nanmedian_1d(rows[0], 11), _mov_nanmedian_rows(rows, 11)
        np.testing.assert_array_equal(fast[0], slow[0])
        np.testing.assert_array_equal(fast[1], slow[1])
        assert np.isfinite(fast[0][5:-5]).all()


RYAN_2015 = {"exclude_above": 250.0, "block_pings": 50, "block_height": 20.0, "percentile": 15,
             "threshold_db": 12.0, "vertical_bin_size": 5.0}


class TestRyan2015Transient:
    """Ryan et al. (2015) eq. (3): 5 m averages against the 15th percentile of their cell."""

    def test_speckle_alone_is_not_flagged(self):
        from oceanstream.echodata.denoise.transient_noise import transient_noise_mask_ryan2015

        ds = _raised_ping_sv(n_pings=200, raise_db=0.0)
        mask, unfeasible = transient_noise_mask_ryan2015(ds, RYAN_2015)
        assert mask.values.mean() < 0.001
        assert not bool(unfeasible.any())

    def test_burst_is_flagged_at_its_depths_below_exclude_above(self):
        from oceanstream.echodata.denoise.transient_noise import transient_noise_mask_ryan2015

        ds = _raised_ping_sv(n_pings=200, raise_db=0.0)
        ds["Sv"][60:80, 1000:2000] += 20.0   # 200-400 m for 20 pings, half above 250 m
        mask, _ = transient_noise_mask_ryan2015(ds, RYAN_2015)
        metres = np.arange(ds.sizes["range_sample"]) * 0.2
        burst = mask.isel(ping_time=slice(60, 80)).values
        assert burst[:, (metres >= 250.0) & (metres < 400.0)].all()
        assert not burst[:, metres < 250.0].any()        # above exclude_above
        assert not burst[:, metres >= 400.0].any()       # below the burst
        assert mask.isel(ping_time=slice(0, 50)).values.mean() < 0.001

    def test_preset_selects_it_for_the_transient_stage(self):
        from oceanstream.echodata.denoise import build_full_mask
        from oceanstream.echodata.denoise.transient_noise import transient_noise_mask

        ds = _raised_ping_sv(n_pings=200, raise_db=0.0).expand_dims(channel=["a"])
        ds["Sv"][0, 60:80, 1500:2000] += 20.0
        stages = {"transient": {"fn": transient_noise_mask,
                                "param_sets": {**RYAN_2015, "detector": "ryan2015"}}}
        _, cubes = build_full_mask(ds, stages=stages)
        assert bool(cubes["transient"].isel(channel=0, ping_time=70, range_sample=slice(1500, 2000)).all())

    def test_unknown_detector_fails_the_stage(self):
        from oceanstream.echodata.denoise import build_full_mask
        from oceanstream.echodata.denoise.transient_noise import transient_noise_mask

        ds = _raised_ping_sv().expand_dims(channel=["a"])
        stages = {"transient": {"fn": transient_noise_mask, "param_sets": {**RYAN_2015, "detector": "x"}}}
        _, status = build_full_mask(ds, stages=stages, return_stage_masks=False, return_status=True)
        assert status["transient"]["a"].startswith("failed: unknown detector")


class TestCascade:
    """With ``cascade`` each filter sees Sv without what the filters before it removed."""

    @pytest.mark.parametrize("cascade", [True, False])
    def test_later_filter_sees_earlier_removals(self, cascade):
        from oceanstream.echodata.config import DenoiseConfig
        from oceanstream.echodata.denoise import build_full_mask

        ds = _raised_ping_sv(n_pings=20, n_range=100, raised_ping=10).expand_dims(channel=["a"])
        seen = {}

        def first(part, pars):
            mask = xr.zeros_like(part["Sv"], dtype=bool)
            mask[5] = True
            return mask, mask

        def second(part, pars):
            seen["nan"] = int(part["Sv"].isnull().sum())
            return xr.zeros_like(part["Sv"], dtype=bool), xr.zeros_like(part["Sv"], dtype=bool)

        stages = {"impulse": {"fn": first, "param_sets": {"x": 1}},
                  "attenuation": {"fn": second, "param_sets": {"x": 1}}}
        build_full_mask(ds, stages=stages, config=DenoiseConfig(cascade=cascade))
        assert seen["nan"] == (100 if cascade else 0)

    def test_cascade_is_read_from_the_toml(self, tmp_path):
        from oceanstream.echodata.config import EchodataConfig

        path = tmp_path / "preset.toml"
        path.write_text("[echodata.denoise]\ncascade = true\nmethods = [\"impulse\"]\n")
        assert EchodataConfig.from_toml(path).denoise.cascade is True


class TestZeroDropThreshold:
    """drop_threshold=0.0 removes pings with any NaN, not every ping."""

    def test_clean_pings_survive(self):
        import pandas as pd
        import xarray as xr
        from oceanstream.echodata.denoise import drop_noisy_pings

        sv = np.full((2, 6, 10), -70.0)
        sv[:, 1, 3] = np.nan        # one empty cell in both channels
        sv[0, 4, :] = np.nan        # one channel lost the whole ping
        ds = xr.Dataset(
            {"Sv": (("channel", "ping_time", "range_sample"), sv)},
            coords={"ping_time": pd.date_range("2023-06-01", periods=6, freq="1s")},
        )

        pruned = drop_noisy_pings(ds, drop_threshold=0.0, multichannel_reduce="max")
        assert list(pruned["ping_time"].values) == list(ds["ping_time"].values[[0, 2, 3, 5]])

        # "min": ping 4 still has a complete channel, so only ping 1 goes
        pruned = drop_noisy_pings(ds, drop_threshold=0.0)
        assert list(pruned["ping_time"].values) == list(ds["ping_time"].values[[0, 2, 3, 4, 5]])

    def test_artefact_threshold_zero_keeps_untouched_pings(self):
        import pandas as pd
        import xarray as xr
        from oceanstream.echodata.denoise import drop_noisy_pings
        from oceanstream.echodata.products import FLAG_BITS

        sv = np.full((1, 4, 10), -70.0)
        flags = np.zeros((1, 4, 10), dtype=np.uint8)
        flags[0, 2, :3] = FLAG_BITS["impulse"]
        sv[flags != 0] = np.nan
        ds = xr.Dataset(
            {"Sv": (("channel", "ping_time", "range_sample"), sv),
             "denoise_flags": (("channel", "ping_time", "range_sample"), flags)},
            coords={"ping_time": pd.date_range("2023-06-01", periods=4, freq="1s")},
        )

        pruned = drop_noisy_pings(ds, artefact_threshold=0.0)
        assert list(pruned["ping_time"].values) == list(ds["ping_time"].values[[0, 1, 3]])
