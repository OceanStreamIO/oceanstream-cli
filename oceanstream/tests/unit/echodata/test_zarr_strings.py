"""Strings the pipeline reads back from Zarr must stay writable.

echopype encodes string variables only when they are numpy ``str`` or ``object``. xarray 2026.9
and later read variable-length strings from Zarr as numpy's ``StringDType``, and the day's
combine in process_from_raw.py then fails with "Zarr Encoding for dtype = StringDType() has not
been set!". pyproject.toml keeps xarray below 2026.9 until echopype handles that dtype.

Below 2026.9 zarr 3.4 still returns the values as ``StringDType``, under an ``object`` type that
xarray marks as strings. Combining the day's files loses the mark, so process_from_raw.py holds
the values as Python ``str`` before it writes the combined day (``_strings_as_objects``).
"""

import os
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

xr = pytest.importorskip("xarray")
coding = pytest.importorskip("echopype.utils.coding")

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


def test_strings_read_back_from_zarr_encode_again(tmp_path):
    path = tmp_path / "strings.zarr"
    channels = np.array(["WBT 1-1 ES38", "WBT 2-1 ES200"], dtype=object)
    xr.Dataset({"channel_id": ("channel", channels)}).to_zarr(path)
    back = xr.open_zarr(path)
    encoding = coding.set_storage_encodings(back, coding.COMPRESSION_SETTINGS["zarr"], "zarr")
    assert "channel_id" in encoding


def _day_files(tmp_path, n=2):
    """Per-file stores as the pipeline writes them: text and numbers over channel and ping_time."""
    paths = []
    for i in range(n):
        ds = xr.Dataset(
            {
                "transmit_type": (("channel", "ping_time"), np.full((2, 3), "CW", dtype=object)),
                "sample_interval": (("channel", "ping_time"), np.ones((2, 3))),
            },
            coords={
                "channel": ["WBT 1-1 ES38", "WBT 2-1 ES200"],
                "ping_time": np.arange(3) + 3 * i,
            },
        )
        paths.append(tmp_path / f"file{i}.zarr")
        ds.to_zarr(paths[-1])
    return paths


def test_a_combined_day_writes_its_text_again(tmp_path):
    parts = [xr.open_zarr(p) for p in _day_files(tmp_path)]
    day = xr.concat(parts, dim="ping_time").chunk({"ping_time": -1})
    ed = SimpleNamespace(_tree=xr.DataTree.from_dict({"Sonar/Beam_group1": day}))

    changed = pfr._strings_as_objects(ed)
    pfr._clean_echodata_encoding(ed)
    ed._tree.to_zarr(tmp_path / "combined.zarr")

    back = xr.open_zarr(tmp_path / "combined.zarr", group="Sonar/Beam_group1")
    assert back["transmit_type"].shape == (2, 6)
    assert set(np.asarray(back["transmit_type"].values).ravel().tolist()) == {"CW"}
    assert set(changed) <= {"/Sonar/Beam_group1/transmit_type"}
