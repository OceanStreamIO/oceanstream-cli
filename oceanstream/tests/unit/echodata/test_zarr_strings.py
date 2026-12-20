"""Strings the pipeline reads back from Zarr must stay writable by echopype.

echopype encodes string variables only when they are numpy ``str`` or ``object``. xarray 2026.9
and later read variable-length strings from Zarr as numpy's ``StringDType``, and the day's
combine in process_from_raw.py then fails with "Zarr Encoding for dtype = StringDType() has not
been set!". pyproject.toml keeps xarray below 2026.9 until echopype handles that dtype.
"""

import numpy as np
import pytest

xr = pytest.importorskip("xarray")
coding = pytest.importorskip("echopype.utils.coding")


def test_strings_read_back_from_zarr_encode_again(tmp_path):
    path = tmp_path / "strings.zarr"
    channels = np.array(["WBT 1-1 ES38", "WBT 2-1 ES200"], dtype=object)
    xr.Dataset({"channel_id": ("channel", channels)}).to_zarr(path)
    back = xr.open_zarr(path)
    encoding = coding.set_storage_encodings(back, coding.COMPRESSION_SETTINGS["zarr"], "zarr")
    assert "channel_id" in encoding
