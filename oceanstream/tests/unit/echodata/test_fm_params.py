"""FM channels after the Sv stage: parameter tables, integration layers, exports, STAC, compare.

An FM channel (``<channel> FM``, ``waveform_mode`` "FM") shares its transducer's
``frequency_nominal``; it takes the frequency's ``FM`` tables when a preset has them, and the
CW tables otherwise.
"""

from __future__ import annotations

import numpy as np
import pytest

xr = pytest.importorskip("xarray")
pd = pytest.importorskip("pandas")

from oceanstream.echodata.config import DenoiseConfig
from oceanstream.echodata.presets import PresetError, parse_preset
from oceanstream.echodata.waveform import (
    FM_SUFFIX,
    fm_entry,
    fm_flags,
    frequency_key,
    is_fm_channel,
    keyed_params_for,
)

WBT = "WBT 746998-15 ES70-7C"
GPT = "GPT  18 kHz 009072056b0e 2-1 ES18-11"

HEADER = """
[preset]
key = "test-fm"
name = "Test FM"
status = "draft"
summary = "A test preset with an FM table."

[echodata.denoise]
methods = ["impulse", "attenuation", "transient", "background"]
"""

CW_70 = """
[echodata.denoise.frequency_params.70000]
impulse     = { vertical_bin_size = "5m", ping_lags = [1, 2], threshold_db = 12.0 }
attenuation = { upper_limit_sl = 400.0, lower_limit_sl = 500.0, num_side_pings = 100, threshold = 10.0 }
transient   = { exclude_above = 200.0, depth_bin = 20.0, n_pings = 50, thr_dB = 15.0, maxts = -35.0 }
background  = { range_window = 30, ping_window = 50, SNR_threshold = "5.0dB", background_noise_max = "-125.0dB" }
"""

FM_70 = """
[echodata.denoise.frequency_params.70000.FM]
impulse     = { vertical_bin_size = "5m", ping_lags = [1, 2], threshold_db = 9.0 }
attenuation = { upper_limit_sl = 400.0, lower_limit_sl = 500.0, num_side_pings = 100, threshold = 10.0 }
transient   = { exclude_above = 200.0, depth_bin = 20.0, n_pings = 50, thr_dB = 15.0, maxts = -35.0 }
background  = { range_window = 30, ping_window = 50, SNR_threshold = "10.0dB", background_noise_max = "-140.0dB" }
"""


def _sv(channels, freqs, waveforms=None):
    n = len(channels)
    ds = xr.Dataset(
        {"Sv": (("channel", "ping_time", "range_sample"), np.full((n, 3, 4), -70.0)),
         "frequency_nominal": ("channel", np.asarray(freqs, dtype=float))},
        coords={"channel": channels, "ping_time": np.arange(3), "range_sample": np.arange(4)},
    )
    if waveforms is not None:
        start = [45000.0 if w == "FM" else f for w, f in zip(waveforms, freqs, strict=True)]
        stop = [90000.0 if w == "FM" else f for w, f in zip(waveforms, freqs, strict=True)]
        ds = ds.assign_coords(waveform_mode=("channel", waveforms),
                              transmit_frequency_start=("channel", start),
                              transmit_frequency_stop=("channel", stop))
    return ds


class TestWaveformHelpers:
    def test_flags_from_coordinate_and_from_names(self):
        labelled = _sv([GPT, WBT, WBT + FM_SUFFIX], [18e3, 70e3, 70e3], ["CW", "CW", "FM"])
        assert fm_flags(labelled).tolist() == [False, False, True]
        unlabelled = _sv([GPT, WBT + FM_SUFFIX], [18e3, 70e3])
        assert fm_flags(unlabelled).tolist() == [False, True]
        assert is_fm_channel(labelled.isel(channel=[2]))
        assert not is_fm_channel(labelled.isel(channel=[1]))

    def test_keyed_params_take_the_fm_entry_then_the_cw_one(self):
        sets = {"70000": {"a": 1}, "70000 FM": {"a": 2}, "18000": {"a": 3}}
        assert frequency_key(70000.0, fm=True) == "70000 FM"
        assert keyed_params_for(sets, 70000.0, fm=True) == {"a": 2}
        assert keyed_params_for(sets, 70000.0, fm=False) == {"a": 1}
        assert keyed_params_for(sets, 18000.0, fm=True) == {"a": 3}
        assert keyed_params_for(sets, 38000.0, fm=True, default="d") == "d"

    def test_fm_entry(self):
        entry = {"start_depth_m": 10.0, "FM": {"start_depth_m": 20.0}}
        assert fm_entry(entry, fm=True) == {"start_depth_m": 20.0}
        assert fm_entry(entry, fm=False) == {"start_depth_m": 10.0}
        assert fm_entry({"start_depth_m": 10.0}, fm=True) == {"start_depth_m": 10.0}


class TestDenoiseConfig:
    def _config(self):
        return DenoiseConfig(use_frequency_specific=True, frequency_params={
            70000: {"impulse": {"threshold_db": 12.0, "ping_lags": [1]},
                    "FM": {"impulse": {"threshold_db": 9.0}}},
            18000: {"impulse": {"threshold_db": 11.0}},
        })

    def test_keyed_params_add_an_fm_entry_over_the_cw_one(self):
        keyed = self._config().to_frequency_keyed_params("impulse")
        assert keyed["70000"]["threshold_db"] == 12.0
        assert keyed["70000 FM"]["threshold_db"] == 9.0
        assert keyed["70000 FM"]["ping_lags"] == [1]  # inherited from the CW table
        assert "18000 FM" not in keyed
        assert "70000 FM" not in self._config().to_frequency_keyed_params("background")

    def test_params_for_frequency(self):
        cfg = self._config()
        assert cfg.get_params_for_frequency(70000, "impulse", fm=True)["threshold_db"] == 9.0
        assert cfg.get_params_for_frequency(70000, "impulse")["threshold_db"] == 12.0
        assert cfg.get_params_for_frequency(18000, "impulse", fm=True)["threshold_db"] == 11.0

    def test_channel_lookup_in_denoise(self):
        from oceanstream.echodata.denoise.denoise import _params_for_channel

        keyed = self._config().to_frequency_keyed_params("impulse")
        ds = _sv([GPT, WBT, WBT + FM_SUFFIX], [18e3, 70e3, 70e3], ["CW", "CW", "FM"])
        got = [_params_for_channel(keyed, ds.isel(channel=[i]))["threshold_db"] for i in range(3)]
        assert got == [11.0, 12.0, 9.0]


class TestPresetFmTables:
    def test_fm_table_is_read_and_passed_to_the_pipeline(self):
        preset = parse_preset(HEADER + CW_70 + FM_70, key="test-fm")
        assert preset.frequencies == (70000,)
        assert preset.fm_params[70000]["impulse"]["threshold_db"] == 9.0
        params = preset.frequency_params()
        assert params[70000]["impulse"]["threshold_db"] == 12.0
        assert params[70000]["FM"]["background"]["SNR_threshold"] == "10.0dB"
        keyed = preset.to_denoise_config().to_frequency_keyed_params("background")
        assert keyed["70000 FM"]["SNR_threshold"] == "10.0dB"
        assert keyed["70000"]["SNR_threshold"] == "5.0dB"

    def test_hash_changes_only_with_an_fm_table(self):
        plain = parse_preset(HEADER + CW_70, key="test-fm")
        with_fm = parse_preset(HEADER + CW_70 + FM_70, key="test-fm")
        assert plain.fm_params == {}
        assert plain.params_sha256 != with_fm.params_sha256
        assert plain.params_sha256 == parse_preset(HEADER + CW_70, key="test-fm").params_sha256

    def test_incomplete_fm_table_is_an_error(self):
        partial = "\n".join(line for line in FM_70.splitlines() if not line.startswith("transient"))
        with pytest.raises(PresetError, match="70000 Hz FM: no 'transient' table"):
            parse_preset(HEADER + CW_70 + partial, key="test-fm")

    def test_integration_fm_table(self):
        tables = ("\n[echodata.integration.70000]\nstart_depth_m = 10\n"
                  "\n[echodata.integration.70000.FM]\nstart_depth_m = 20\nmax_noise_sv_db = -90\n")
        preset = parse_preset(HEADER + CW_70 + tables, key="test-fm")
        assert preset.integration == {70000: {"start_depth_m": 10.0, "FM": {
            "start_depth_m": 20.0, "max_noise_sv_db": -90.0}}}
        with pytest.raises(PresetError, match=r"integration\.70000\.FM\]: unknown key"):
            parse_preset(HEADER + CW_70 + "\n[echodata.integration.70000.FM]\nfoo = 1\n",
                         key="test-fm")


def test_integration_layer_per_waveform():
    from oceanstream.echodata.products import _outside_layer

    ds = _sv([WBT, WBT + FM_SUFFIX], [70e3, 70e3], ["CW", "FM"])
    ds = ds.assign_coords(depth=(("channel", "ping_time", "range_sample"),
                                 np.broadcast_to(np.arange(4.0) * 10, (2, 3, 4))))
    layers = {70000: {"start_depth_m": 15.0, "FM": {"start_depth_m": 25.0}}}
    outside, used = _outside_layer(ds, layers)
    # depths 0, 10, 20, 30: CW keeps from 20 m, FM from 30 m
    assert outside.isel(ping_time=0).values.tolist() == [[True, True, False, False],
                                                         [True, True, True, False]]
    assert used == {WBT: {"start_depth_m": 15.0}, WBT + FM_SUFFIX: {"start_depth_m": 25.0}}


def test_nasc_rows_carry_frequency_and_waveform():
    from oceanstream.echodata.compute import nasc_export

    ds = xr.Dataset(
        {"NASC": (("channel", "distance", "depth"), np.ones((2, 1, 1))),
         "frequency_nominal": ("channel", [70000.0, 70000.0]),
         "latitude": ("distance", [10.0]), "longitude": ("distance", [-70.0])},
        coords={"channel": [WBT, WBT + FM_SUFFIX], "distance": [0.0], "depth": [5.0],
                "waveform_mode": ("channel", ["CW", "FM"])},
    )
    got = nasc_export._nasc_frame(ds, "EX1903L2", "2019-07-06_short_pulse")
    assert got["frequency_nominal"].tolist() == [70000.0, 70000.0]
    assert got["waveform_mode"].tolist() == ["CW", "FM"]


def test_stac_waveforms():
    from oceanstream.stac.echodata import _waveform_summary, _waveforms

    ds = _sv([GPT, WBT + FM_SUFFIX], [18e3, 70e3], ["CW", "FM"])
    assert _waveforms(ds) == {(18000.0, "CW", None, None), (70000.0, "FM", 45000.0, 90000.0)}
    assert _waveforms(_sv([GPT], [18e3])) == {(18000.0, "CW", None, None)}
    items = [{"properties": {"oceanstream:waveforms": [
        {"frequency": 18000.0, "waveform": "CW"},
        {"frequency": 70000.0, "waveform": "FM", "band": [45000.0, 90000.0]}]}},
        {"properties": {}}]
    assert _waveform_summary(items) == {"oceanstream:waveforms": ["CW", "FM"]}
    assert _waveform_summary([{"properties": {}}]) == {}


def test_stac_waveforms_drop_fm_without_band():
    """A masked or MVBS store keeps the FM channel's name but not its band."""
    from oceanstream.stac.echodata import _with_bands

    day = {(70000.0, "CW", None, None), (70000.0, "FM", None, None),
           (70000.0, "FM", 45000.0, 90000.0), (38000.0, "FM", None, None)}
    assert _with_bands(day) == {(70000.0, "CW", None, None), (70000.0, "FM", 45000.0, 90000.0),
                                (38000.0, "FM", None, None)}


def test_compare_on_shared_channels():
    from oceanstream.hpc.compare import _shared_channels

    ref = _sv([GPT, WBT], [18e3, 70e3])
    new = _sv([GPT, WBT, WBT + FM_SUFFIX], [18e3, 70e3, 70e3], ["CW", "CW", "FM"])
    a, b, info = _shared_channels(ref, new)
    assert a["channel"].values.tolist() == b["channel"].values.tolist() == [GPT, WBT]
    assert info == {"channels_only_in_ref": [], "channels_only_in_new": [WBT + FM_SUFFIX]}


def test_frequency_differencing_prefers_the_cw_channel():
    from oceanstream.echodata.multifrequency.frequency_differencing import (
        _resolve_channel,
    )

    ds = _sv([WBT + FM_SUFFIX, WBT, GPT], [70e3, 70e3, 18e3])
    assert _resolve_channel(ds, "ES70") == WBT
    assert _resolve_channel(ds, WBT + FM_SUFFIX) == WBT + FM_SUFFIX
