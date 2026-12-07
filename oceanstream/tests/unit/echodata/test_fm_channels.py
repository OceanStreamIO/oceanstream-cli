"""EK80 files that mix CW and FM channels (``--fm-channels``), on synthetic EchoData."""

from __future__ import annotations

import ast
import os
import sys
from contextlib import contextmanager
from pathlib import Path

import numpy as np
import pytest

xr = pytest.importorskip("xarray")
pd = pytest.importorskip("pandas")

from oceanstream.echodata.compute.sv import (
    band_centre,
    beam_group_kinds,
    channel_encode_modes,
    channel_frequencies,
    has_fm,
    needs_reconversion,
)
from oceanstream.echodata.waveform import FM_SUFFIX

_SCRIPTS = Path(__file__).resolve().parents[4] / "scripts" / "batch_processing"


@contextmanager
def scripts_importable():
    """Import ``scripts/batch_processing`` without leaking ``config`` or the environment."""
    env, path, shadowed = dict(os.environ), list(sys.path), sys.modules.pop("config", None)
    sys.path.insert(0, str(_SCRIPTS))
    try:
        yield
    finally:
        sys.path[:] = path
        sys.modules.pop("config", None)
        if shadowed is not None:
            sys.modules["config"] = shadowed
        os.environ.clear()
        os.environ.update(env)


with scripts_importable():
    import process_from_raw as pfr

TIMES = pd.date_range("2019-07-06T22:00", periods=4, freq="1s")
GPT = ["GPT 18", "GPT 120", "GPT 200"]
GPT_FREQS = [18000.0, 120000.0, 200000.0]
WBT = "WBT 70"
G1, G2, G3 = "Sonar/Beam_group1", "Sonar/Beam_group2", "Sonar/Beam_group3"


class _FakeEchoData:
    """Group access as EchoData does it: reads return copies, writes replace the group."""

    def __init__(self, groups, sonar_model="EK80"):
        self._groups = dict(groups)
        self.sonar_model = sonar_model

    @property
    def group_paths(self):
        return tuple(self._groups)

    def __getitem__(self, key):
        return self._groups[key].copy(deep=True)

    def __setitem__(self, key, value):
        self._groups[key] = value

    def __delitem__(self, key):
        del self._groups[key]


def _beam(channels, freqs, kind, pulse=1.024e-3, band=None, channel_mode=None):
    n = len(channels)
    transmit = "LFM" if kind == "complex_FM" else "CW"
    data = {
        "frequency_nominal": ("channel", np.asarray(freqs, dtype=float)),
        "transmit_duration_nominal": (("channel", "ping_time"), np.full((n, 4), pulse)),
        "sample_interval": (("channel", "ping_time"), np.full((n, 4), 2.56e-4)),
        "transmit_type": (("channel", "ping_time"), np.full((n, 4), transmit, dtype="<U3")),
        "backscatter_r": (("channel", "ping_time", "range_sample"), np.ones((n, 4, 5))),
    }
    if kind != "power":
        data["backscatter_i"] = data["backscatter_r"]
    if band is not None:
        data["transmit_frequency_start"] = (("channel", "ping_time"), np.full((n, 4), band[0]))
        data["transmit_frequency_stop"] = (("channel", "ping_time"), np.full((n, 4), band[1]))
    if channel_mode is not None:
        data["channel_mode"] = (("channel", "ping_time"),
                                np.repeat(np.asarray(channel_mode)[:, None], 4, axis=1))
    return xr.Dataset(data, coords={"channel": channels, "ping_time": TIMES,
                                    "range_sample": np.arange(5)})


def _sonar(labels):
    return xr.Dataset({"waveform_encode_descr": ("beam_group_index", labels)},
                      coords={"beam_group_index": np.arange(1, len(labels) + 1)})


def _fm_beam():
    return _beam([WBT], [70000.0], "complex_FM", pulse=2.048e-3, band=(45000.0, 90000.0))


def _mixed(labelled=True):
    """EX1903L2-like: WBT 70 kHz FM (complex) and three GPT channels CW (power)."""
    groups = {G1: _fm_beam(), G2: _beam(GPT, GPT_FREQS, "power")}
    if labelled:
        groups["Sonar"] = _sonar(["complex_FM", "power"])
    return _FakeEchoData(groups)


class TestBeamGroupKinds:
    def test_from_labels(self):
        assert beam_group_kinds(_mixed()) == {G1: ("complex", "FM"), G2: ("power", "CW")}
        assert has_fm(_mixed())
        assert not needs_reconversion(_mixed())

    def test_stores_without_labels(self):
        """Stores converted before upstream #1508: read from the samples."""
        ed = _mixed(labelled=False)
        assert beam_group_kinds(ed) == {G1: ("complex", "FM"), G2: ("power", "CW")}
        assert needs_reconversion(ed)
        assert not needs_reconversion(_FakeEchoData({G1: _beam(GPT, GPT_FREQS, "power")},
                                                    sonar_model="EK60"))

    def test_channel_encode_modes_leaves_fm_out(self):
        assert channel_encode_modes(_mixed()) is None
        ed = _FakeEchoData({G1: _beam([WBT], [70000.0], "complex_CW"),
                            G2: _beam(GPT, GPT_FREQS, "power"),
                            "Sonar": _sonar(["complex_CW", "power"])})
        assert channel_encode_modes(ed) == {WBT: "complex", **dict.fromkeys(GPT, "power")}

    def test_fm_channels_take_the_band_centre(self):
        assert band_centre(_fm_beam(), WBT) == 67500.0
        assert channel_frequencies(_mixed()) == [18000.0, 67500.0, 120000.0, 200000.0]


class TestCategory:
    def test_mixed_file(self):
        assert pfr._detect_pulse_category(_mixed(), "skip") == "broadband"
        assert pfr._detect_pulse_category(_mixed(), "include") == "short_pulse"

    def test_fm_only_file_stays_broadband(self):
        ed = _FakeEchoData({G1: _fm_beam(), "Sonar": _sonar(["complex_FM"])})
        assert pfr._detect_pulse_category(ed, "include") == "broadband"

    def test_fm_in_a_later_group(self):
        """Complex CW first, FM second: still broadband unless FM is included."""
        ed = _FakeEchoData({G1: _beam([WBT], [70000.0], "complex_CW", pulse=2.048e-3),
                            G2: _beam(["WBT 38"], [38000.0], "complex_FM", band=(34e3, 45e3)),
                            G3: _beam(GPT, GPT_FREQS, "power"),
                            "Sonar": _sonar(["complex_CW", "complex_FM", "power"])})
        assert pfr._detect_pulse_category(ed, "skip") == "broadband"
        # every CW group counts: the GPTs' 200 kHz makes it short pulse
        assert pfr._detect_pulse_category(ed, "include") == "short_pulse"

    def test_complex_cw_beside_power(self):
        """EX1903L2 2019-06-21 13:22: WBT 70 kHz complex CW at 2.048 ms, GPTs power."""
        ed = _FakeEchoData({G1: _beam([WBT], [70000.0], "complex_CW", pulse=2.048e-3),
                            G2: _beam(GPT, GPT_FREQS, "power"),
                            "Sonar": _sonar(["complex_CW", "power"])})
        assert pfr._detect_pulse_category(ed, "include") == "short_pulse"
        assert pfr._detect_pulse_category(ed, "skip") == "long_pulse"  # as before
        targets, by_channel = pfr._fm_targets(ed)
        assert targets == {WBT: (G1, "complex", "CW"),
                           **{c: (G2, "power", "CW") for c in GPT}}
        assert set(by_channel) == set(targets)

    def test_first_group_removed(self):
        """The passive drop removed Beam_group1; the category reads the groups left."""
        ed = _FakeEchoData({G2: _beam(GPT, GPT_FREQS, "power"),
                            "Sonar": _sonar(["complex_CW", "power"])})
        assert pfr._detect_pulse_category(ed, "include") == "short_pulse"
        assert pfr._detect_pulse_category(ed, "skip") == "short_pulse"

    def test_cw_file_unchanged(self):
        ed = _FakeEchoData({G1: _beam(GPT, GPT_FREQS, "power"), "Sonar": _sonar(["power"])})
        assert pfr._detect_pulse_category(ed, "skip") == "short_pulse"
        assert pfr._detect_pulse_category(ed, "include") == "short_pulse"
        assert pfr._encode_mode_of(ed) == "power"

    def test_encode_mode_names_the_groups(self):
        assert pfr._encode_mode_of(_mixed()) == "complex_FM+power"


class TestTargets:
    def test_every_channel_of_every_group(self):
        targets, by_channel = pfr._fm_targets(_mixed())
        assert targets == {f"{WBT}{FM_SUFFIX}": (G1, "complex", "FM"),
                           **{ch: (G2, "power", "CW") for ch in GPT}}
        assert set(by_channel) == set(targets)
        assert all(pings.all() for pings in by_channel.values())

    def test_label_waveform(self):
        sv = xr.Dataset({"Sv": (("channel", "ping_time"), np.zeros((1, 4)))},
                        coords={"channel": [WBT], "ping_time": TIMES})
        fm = pfr._label_waveform(sv, _fm_beam(), WBT, "FM")
        assert fm["channel"].values.tolist() == [f"{WBT}{FM_SUFFIX}"]
        assert fm["waveform_mode"].values.tolist() == ["FM"]
        assert fm["transmit_frequency_start"].values.tolist() == [45000.0]
        assert fm["transmit_frequency_stop"].values.tolist() == [90000.0]
        cw = pfr._label_waveform(sv, _beam([WBT], [70000.0], "complex_CW"), WBT, "CW")
        assert cw["channel"].values.tolist() == [WBT]
        assert cw["waveform_mode"].values.tolist() == ["CW"]
        assert cw["transmit_frequency_start"].values.tolist() == [70000.0]


def _sv_part(channels, freqs, start, labels=None, bins=None):
    ds = xr.Dataset(
        {"Sv": (("channel", "ping_time", "range_sample"), np.full((len(channels), 2, 3), -70.0)),
         "frequency_nominal": ("channel", np.asarray(freqs, dtype=float))},
        coords={"channel": channels,
                "ping_time": pd.date_range(start, periods=2, freq="1s"),
                "range_sample": np.arange(3)},
    )
    if labels is not None:
        ds = ds.assign_coords({name: ("channel", values)
                               for name, values in zip(pfr.WAVEFORM_COORDS, labels, strict=True)})
    if bins is not None:
        ds["Sv"].attrs["range_bin_samples"] = str(bins)
    return ds


class TestJoin:
    def test_fm_and_cw_files_of_a_day(self):
        fm_file = _sv_part(["GPT 18", f"{WBT} FM"], [18000.0, 70000.0], "2019-07-06T22:00",
                           labels=(["CW", "FM"], [18000.0, 45000.0], [18000.0, 90000.0]),
                           bins={"GPT 18": 1, f"{WBT} FM": 15})
        cw_file = _sv_part(["GPT 18", WBT], [18000.0, 70000.0], "2019-07-06T22:10",
                           bins={"GPT 18": 1, WBT: 3})
        joined = pfr._join_sv_parts([fm_file, cw_file])
        channels = joined["channel"].values.tolist()
        assert sorted(channels) == sorted(["GPT 18", WBT, f"{WBT} FM"])
        labels = dict(zip(channels, joined["waveform_mode"].values.tolist(), strict=True))
        assert labels == {"GPT 18": "CW", WBT: "CW", f"{WBT} FM": "FM"}
        start = dict(zip(channels, joined["transmit_frequency_start"].values.tolist(), strict=True))
        assert start == {"GPT 18": 18000.0, WBT: 70000.0, f"{WBT} FM": 45000.0}
        # every channel keeps its frequency, not only those of the first file
        assert np.isfinite(joined["frequency_nominal"].values).all()
        assert ast.literal_eval(joined["Sv"].attrs["range_bin_samples"]) == {
            "GPT 18": 1, f"{WBT} FM": 15, WBT: 3}

    def test_cw_files_unchanged(self):
        a = _sv_part(["GPT 18", "GPT 120"], [18000.0, 120000.0], "2019-07-06T22:00",
                     bins={"GPT 18": 1, "GPT 120": 1})
        b = _sv_part(["GPT 18", "GPT 120"], [18000.0, 120000.0], "2019-07-06T22:10",
                     bins={"GPT 18": 1, "GPT 120": 1})
        joined = pfr._join_sv_parts([a, b])
        assert "waveform_mode" not in joined.coords
        assert joined["Sv"].attrs["range_bin_samples"] == str({"GPT 18": 1, "GPT 120": 1})
        assert joined.sizes["ping_time"] == 4


def test_passive_channel_in_a_later_group_is_dropped():
    """A GPT channel that only listens, in the power group after the FM group."""
    gpt = _beam(["GPT 18", "GPT 38"], [18000.0, 38000.0], "power", channel_mode=[0, 1])
    ed = _FakeEchoData({G1: _fm_beam(), G2: gpt, "Sonar": _sonar(["complex_FM", "power"])})
    ed, dropped = pfr._drop_passive_channels(ed)
    assert dropped == ["GPT 38"]
    assert ed[G2]["channel"].values.tolist() == ["GPT 18"]


def test_group_holding_only_a_passive_channel_is_removed():
    """EX1903L2 2019-06-20: a passive WBT 38 kHz alone in the complex CW group."""
    wbt38 = _beam(["WBT 38"], [38000.0], "complex_CW", channel_mode=[1])
    ed = _FakeEchoData({G1: _fm_beam(), G2: wbt38, G3: _beam(GPT, GPT_FREQS, "power"),
                        "Sonar": _sonar(["complex_FM", "complex_CW", "power"]),
                        "Environment": xr.Dataset({"sound_speed_indicative": 1500.0})})
    ed, dropped = pfr._drop_passive_channels(ed)
    assert dropped == ["WBT 38"]
    assert G2 not in ed.group_paths
    assert beam_group_kinds(ed) == {G1: ("complex", "FM"), G3: ("power", "CW")}
    ed = pfr._crop_echodata_range(ed, 0.5)  # failed on the empty group before
    assert ed[G3].sizes["range_sample"] == 3
    assert pfr._detect_pulse_category(ed, "include") == "short_pulse"


def test_echogram_label_shows_the_fm_band():
    from oceanstream.echodata.plot.echogram import ensure_channel_labels

    ds = xr.Dataset(
        {"frequency_nominal": ("channel", [70000.0, 70000.0])},
        coords={"channel": [WBT, f"{WBT} FM"],
                "waveform_mode": ("channel", ["CW", "FM"]),
                "transmit_frequency_start": ("channel", [70000.0, 45000.0]),
                "transmit_frequency_stop": ("channel", [70000.0, 90000.0])},
    )
    labels = ensure_channel_labels(ds)["channel_label"].values.tolist()
    assert labels == [f"{WBT} (70 kHz)", f"{WBT} FM (45-90 kHz)"]
