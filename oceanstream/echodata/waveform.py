"""CW and FM channels in Sv stores, and the parameter tables chosen for each.

With ``--fm-channels include`` the Sv stage writes an EK80 channel's band-averaged FM Sv as
a channel of its own, named ``<channel> FM``, with a per-channel ``waveform_mode``
coordinate ("CW" or "FM"). Its ``frequency_nominal`` stays the transducer's, so a preset's
tables for that frequency apply to it unless the preset has FM tables for it:
``[echodata.denoise.frequency_params.<Hz>.FM.<filter>]`` and ``[echodata.integration.<Hz>.FM]``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import numpy as np

#: Appended to an FM channel's name.
FM_SUFFIX = " FM"

#: Key of a frequency's FM table, in the denoise and integration parameters.
FM_TABLE = "FM"


def fm_flags(ds: Any) -> np.ndarray:
    """One boolean per channel of *ds* (Dataset or DataArray): True for FM channels.

    From the ``waveform_mode`` coordinate, or, for stores written without it, from the
    channel names.
    """
    if "waveform_mode" in ds.coords:
        modes = ds["waveform_mode"]
        extra = [d for d in modes.dims if d != "channel"]
        if extra:
            modes = modes.isel({d: 0 for d in extra})
        return np.array([str(m) == "FM" for m in np.ravel(modes.values)], dtype=bool)
    if "channel" not in ds.coords:
        return np.zeros(0, dtype=bool)
    return np.array([str(c).endswith(FM_SUFFIX) for c in np.ravel(ds["channel"].values)],
                    dtype=bool)


def is_fm_channel(ds: Any) -> bool:
    """True when the first (usually only) channel of *ds* holds FM Sv."""
    flags = fm_flags(ds)
    return bool(flags.size) and bool(flags[0])


def frequency_key(freq_hz: Any, fm: bool = False) -> str:
    """The key ``DenoiseConfig.to_frequency_keyed_params`` uses: ``"70000"`` or ``"70000 FM"``."""
    key = str(round(float(freq_hz)))
    return f"{key} {FM_TABLE}" if fm else key


def keyed_params_for(
    param_sets: Mapping[Any, Any], freq_hz: Any, fm: bool, default: Any = None
) -> Any:
    """The entry of a frequency-keyed parameter dict for one channel.

    An FM channel takes its frequency's FM entry when there is one, and the CW entry
    otherwise; ``float`` keys are accepted as well as string ones.
    """
    if fm:
        fm_key = frequency_key(freq_hz, fm=True)
        if fm_key in param_sets:
            return param_sets[fm_key]
    key = frequency_key(freq_hz)
    if key in param_sets:
        return param_sets[key]
    freq = float(freq_hz)
    if freq in param_sets:
        return param_sets[freq]
    return default


def fm_entry(entry: Mapping[str, Any], fm: bool) -> dict[str, Any]:
    """A frequency's table for a CW or FM channel, without the nested FM table.

    For ``[echodata.integration.<Hz>]``-style entries, where the FM table sits next to the
    CW values: an FM channel gets the FM table when there is one, else the CW values.
    """
    nested = entry.get(FM_TABLE)
    if fm and isinstance(nested, Mapping):
        return dict(nested)
    return {k: v for k, v in entry.items() if k != FM_TABLE}
