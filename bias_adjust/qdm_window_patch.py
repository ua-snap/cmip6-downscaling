"""Make xclim's QuantileDeltaMapping.adjust rank `sim` over the training window.

What xclim does
---------------
`xclim.sdba._adjustment.qdm_adjust` (xclim 0.47.0 / 0.48.0) ranks the data to adjust
with `main_only=True`. With `group="time.dayofyear", window=31` (config.QDM_WINDOW),
training estimates the quantiles and adjustment factors from a 31-day window (+/-15
days around each calendar day), but adjustment ranks each simulated value against the
values on the exact same calendar day only. No argument of
`QuantileDeltaMapping.adjust` changes this. (xsdba >= 0.7.0 later exposed it as
`rank_window=True`.) See also ua-snap/cmip6-utils#125.

What this module changes
------------------------
`apply()` rebinds `xclim.sdba.adjustment.qdm_adjust` (the name that
`QuantileDeltaMapping._adjust` looks up at call time) to a copy of xclim's function
whose ranking call uses `main_only=False`. The ranking window is taken from the trained
object's `group`, so it always equals the training window. Everything else is xclim's
code unchanged. The installed xclim is not modified, and the trained QDM objects are not
affected (only the adjustment step changes; no retraining is needed).

Call `apply()` once, before any call to `QuantileDeltaMapping.adjust`.

Version guard
-------------
`apply()` refuses to run on any xclim version other than those in
`SUPPORTED_XCLIM_VERSIONS`, or if the ranking line it replaces has changed in the
installed source. Upgrading xclim, or moving to xsdba's `rank_window=True`, requires
reviewing this module.

License
-------
`qdm_adjust` below is copied from xclim (`xclim/sdba/_adjustment.py`, identical in
0.47.0 and 0.48.0), Copyright 2018-2023 Ouranos Inc. and contributors, licensed under
the Apache License, Version 2.0 (see LICENSES/xclim-Apache-2.0.txt in this repository).
Modification: `main_only=True` changed to `main_only=False` in the ranking call, and
the docstring was edited. The rest of this module is CC0 like the rest of this repo.
"""

import logging
import re
from pathlib import Path

import xarray as xr
import xclim
import xclim.sdba._adjustment as _xclim_adjustment
import xclim.sdba.adjustment as _xclim_adjustment_api
from xclim.sdba import utils as u
from xclim.sdba.base import Grouper, map_blocks

# Both versions were checked against xclim's source: qdm_adjust (with its decorator) is
# identical, and utils.rank / interp_on_quantiles / apply_correction are AST-identical.
SUPPORTED_XCLIM_VERSIONS = ("0.47.0", "0.48.0")

# The exact ranking line we expect to find in the supported xclim; if it changes, the
# behaviour we are patching around may have changed too, so refuse to run.
_EXPECTED_RANK_LINE = "sim_q = group.apply(u.rank, ds.sim, main_only=True, pct=True)"


def _check_environment():
    """Make sure the installed xclim is one this patch was written against."""
    if xclim.__version__ not in SUPPORTED_XCLIM_VERSIONS:
        raise RuntimeError(
            f"qdm_window_patch was written for xclim {SUPPORTED_XCLIM_VERSIONS}, "
            f"found {xclim.__version__}. Review bias_adjust/qdm_window_patch.py "
            f"before using this xclim version."
        )
    src = Path(_xclim_adjustment.__file__).read_text()
    m = re.search(r"def qdm_adjust\(.*?\n(?:.*\n){0,15}", src)
    block = m.group(0) if m else ""
    if _EXPECTED_RANK_LINE not in block:
        raise RuntimeError(
            "Did not find the expected ranking line in xclim.sdba._adjustment.qdm_adjust; "
            "the installed xclim differs from the one bias_adjust/qdm_window_patch.py "
            "targets. Review the patch before using it."
        )


# --- Copied from xclim 0.47.0 / 0.48.0 (Apache-2.0), see module docstring ---
@map_blocks(reduces=[Grouper.PROP, "quantiles"], scen=[], sim_q=[])
def qdm_adjust(ds, *, group, interp, extrapolation, kind) -> xr.Dataset:
    """QDM: Adjust process on one block (xclim copy, ranked over the window).

    Dataset variables:
      af : Adjustment factors
      hist_q : Quantiles over the training data
      sim : Data to adjust.
    """
    sim_q = group.apply(u.rank, ds.sim, main_only=False, pct=True)
    af = u.interp_on_quantiles(
        sim_q,
        ds.quantiles,
        ds.af,
        group=group,
        method=interp,
        extrapolation=extrapolation,
    )
    scen = u.apply_correction(ds.sim, af, kind)
    return xr.Dataset(dict(scen=scen, sim_q=sim_q))


# --- End of copied code ---


def apply():
    """Rebind xclim's QDM adjust kernel to the windowed-ranking copy above."""
    _check_environment()
    _xclim_adjustment_api.qdm_adjust = qdm_adjust
    logging.info("qdm_window_patch applied: QDM ranks sim over the training window")
    return qdm_adjust
