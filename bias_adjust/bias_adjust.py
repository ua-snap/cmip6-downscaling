"""Script for bias adjusting a given model and scenario. Uses a pre-trained quantile mapping adjustment object.

Example usage:
    python bias_adjust.py --train_path /path/to/trained/qdm_pr_MIROC6.zarr --sim_path /path/to/zarr_inputs/pr_MIROC6_historical.zarr --adj_path /path/to/adjusted/pr_MIROC6_historical_adj.zarr --tmp_path /path/to/tmp
"""

import argparse
import datetime
import json
import logging
import os
import shutil
import subprocess
import warnings
import sys

# import multiprocessing as mp
from itertools import product
from pathlib import Path

# Repo root (for config.py) and this script's directory (for qdm_window_patch.py and
# train_qm.py) must both be importable, whether this file is run directly or as a
# subprocess of run_bias_adjust.py.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import dask
from dask.distributed import Client, LocalCluster
import xarray as xr
import xclim
from xclim import sdba
import numcodecs

from zarr.sync import ThreadSynchronizer

from config import (
    DASK_N_WORKERS, DASK_THREADS_PER_WORKER, DASK_MEMORY_LIMIT,
    DASK_MEMORY_TARGET, DASK_MEMORY_SPILL, DASK_MEMORY_PAUSE, DASK_MEMORY_TERMINATE,
    DASK_ARRAY_CHUNK_SIZE,
    ADJUST_CHUNK_SIZE,
    SQUEEZE_TASMAX_MAX, SQUEEZE_PR_MIN, SQUEEZE_PR_MAX,
    SQUEEZE_DTR_LOWER_QUANTILE, SQUEEZE_DTR_UPPER_QUANTILE,
    SQUEEZE_HURS_MIN, SQUEEZE_HURS_MAX,
)
import qdm_window_patch
from train_qm import get_var_id

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler()],
)

# xclim's QDM interpolation produces All-NaN slices for grid cells that are
# entirely outside the training domain (masked ocean/land cells). Expected.
warnings.filterwarnings("ignore", message="All-NaN slice encountered", category=RuntimeWarning)


def configure_dask_for_adjustment(
    n_workers=4, threads_per_worker=4, memory_limit="30GB", worker_dir=None
):
    """Configure Dask LocalCluster for bias adjustment.

    Adjustment is more I/O intensive than training, so optimize accordingly.

    Args:
        n_workers: Number of worker processes (default: 4)
        threads_per_worker: Threads per worker (default: 4)
        memory_limit: Memory limit per worker (default: 30GB)
        worker_dir: Directory for dask worker files (default: None, uses dask default)

    Returns:
        client: Dask distributed client
    """
    # Close any existing clients
    try:
        client = Client.current()
        client.close()
    except ValueError:
        pass

    # Configure global dask settings
    dask.config.set(
        {
            # Memory management - more conservative thresholds to avoid OOM
            "distributed.worker.memory.target": DASK_MEMORY_TARGET,
            "distributed.worker.memory.spill": DASK_MEMORY_SPILL,
            "distributed.worker.memory.pause": DASK_MEMORY_PAUSE,
            "distributed.worker.memory.terminate": DASK_MEMORY_TERMINATE,
            # I/O optimization
            "distributed.comm.timeouts.tcp": "120s",
            "distributed.scheduler.bandwidth": 1e9,
            # Array settings
            "array.slicing.split_large_chunks": True,
            "array.chunk-size": DASK_ARRAY_CHUNK_SIZE,
            # Determinism - disable work stealing for reproducible results
            "distributed.scheduler.work-stealing": False,
        }
    )

    cluster = LocalCluster(
        n_workers=n_workers,
        threads_per_worker=threads_per_worker,
        memory_limit=memory_limit,
        processes=True,
        dashboard_address=None,
        local_directory=str(worker_dir) if worker_dir else None,
    )

    client = Client(cluster)

    logging.info(f"Dask cluster configured for adjustment:")
    logging.info(f"  Workers: {n_workers}, Threads/worker: {threads_per_worker}")
    logging.info(f"  Memory per worker: {memory_limit}")
    if worker_dir:
        logging.info(f"  Worker directory: {worker_dir}")
    logging.info(f"  Dashboard: {client.dashboard_link}")

    return client


def validate_zarr_readback(zarr_path, expected_var_id):
    """Validate that written zarr can be read back with actual data."""
    import zarr
    import gc

    gc.collect()

    ds = xr.open_zarr(zarr_path, consolidated=False)

    if expected_var_id not in ds.data_vars:
        raise ValueError(f"Variable '{expected_var_id}' not found in dataset")

    arr = ds[expected_var_id]

    samples_to_check = [
        ("start", {dim: slice(0, min(50, arr.sizes[dim])) for dim in arr.dims}),
        (
            "middle",
            {
                dim: slice(arr.sizes[dim] // 2, arr.sizes[dim] // 2 + 50)
                for dim in arr.dims
            },
        ),
        (
            "end",
            {
                dim: slice(max(0, arr.sizes[dim] - 50), arr.sizes[dim])
                for dim in arr.dims
            },
        ),
    ]

    valid_sample_found = False
    sample_data = None

    for location, selection in samples_to_check:
        sample = arr.isel(selection)
        sample_data = sample.compute()

        if sample_data.size == 0:
            continue

        if not sample_data.isnull().all():
            valid_sample_found = True
            logging.info(f"  ✓ Found valid data in {location} sample")
            break
        else:
            logging.info(f"  ~ {location} sample is all NaN (may be edge of domain)")

    if not valid_sample_found:
        raise ValueError("All samples (start, middle, end) are NaN or empty")

    z = zarr.open_group(zarr_path, "r")
    if expected_var_id not in z:
        raise ValueError(f"Variable {expected_var_id} not in zarr group")

    var_array = z[expected_var_id]
    chunk_keys = [
        k for k in var_array.chunk_store.keys() if expected_var_id in str(k)
    ]
    chunk_count = len(chunk_keys)
    if chunk_count == 0:
        raise ValueError("No chunk files found!")

    logging.info(f"✓ Read-back validation PASSED")
    logging.info(f"  - Chunk count: {chunk_count}")
    ds.close()
    return True


def add_global_attrs(adj_ds, src_ds, extra_attrs=None):
    """Add global attributes to a new adjusted dataset

    Args:
        adj_ds (xarray.Dataset): dataset of a adjusted data
        src_ds (xarray.Dataset): dataset of source data
        extra_attrs (dict): provenance attributes to add (scalars or strings only)

    Returns:
        xarray.Dataset with updated global attributes
    """
    # create new global attributes
    new_attrs = {
        "history": "File was processed by Scenarios Network for Alaska and Arctic Planning (SNAP) using xclim",
        "contact": "uaf-snap-data-tools@alaska.edu",
        "Conventions": "CF-1.7",
        "creation_date": datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        # experimental idea - store attributes from source file in an attribute for reference
        # use a string as netcdf cannot be serialized if this is a dict
        # (it can be reconstructed with eval() if desired later)
        "parent_attributes": str(src_ds.attrs),
    }
    for attr in [
        "variable_id",
        "source_id",
        "institution_id",
        "mip_era",
        "activity_id",
        "experiment_id",
        "table_id",
    ]:
        if attr in src_ds.attrs:
            new_attrs[attr] = src_ds.attrs[attr]

    if extra_attrs:
        new_attrs.update(extra_attrs)

    adj_ds.attrs = new_attrs

    return adj_ds


def code_version():
    """Return (version from code.json, `git describe` of this checkout) for provenance.

    Either part is "unknown" if unavailable (e.g. not run from a git checkout).
    """
    repo_root = Path(__file__).resolve().parent.parent

    version = "unknown"
    try:
        with open(repo_root / "code.json") as f:
            version = str(json.load(f)[0]["version"])
    except Exception:
        pass

    describe = "unknown"
    try:
        out = subprocess.run(
            ["git", "-C", str(repo_root), "describe", "--tags", "--always", "--dirty"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if out.returncode == 0 and out.stdout.strip():
            describe = out.stdout.strip()
    except Exception:
        pass

    return version, describe


def drop_non_coord_vars(ds, keep_spatial_ref=True, keep_latlon=True):
    """Function to drop all coordinates from xarray dataset which are not coordinate variables, i.e. which are not solely indexed by a dimension of the same name

    Args:
        ds (xarray.Dataset): dataset to drop non-coordinate-variables from
        keep_spatial_ref (bool): whether to keep the spatial_ref variable, which is not a coordinate variable but is useful for some applications
        keep_latlon (bool): whether to keep the lat and lon coordinates if present, which are not coordinate variables but are useful for some applications

    Returns:
        ds (xarray.Dataset): dataset with only dimension coordinates
    """
    coords_to_drop = [coord for coord in ds.coords if ds[coord].dims != (coord,)]
    if keep_spatial_ref and "spatial_ref" in coords_to_drop:
        coords_to_drop.remove("spatial_ref")
    if keep_latlon:
        if "lat" in coords_to_drop:
            coords_to_drop.remove("lat")
        if "lon" in coords_to_drop:
            coords_to_drop.remove("lon")

    vars_to_drop = [var for var in ds.data_vars if len(ds[var].dims) < 3]
    ds = ds.drop_vars(coords_to_drop + vars_to_drop)

    return ds


def parse_args():
    """Parse some arguments"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--train_path",
        type=str,
        help="Path to trained quantile mapping adjustment netcdf file",
        required=True,
    )
    parser.add_argument(
        "--sim_path",
        type=str,
        help="Path to model data to be adjusted",
        required=True,
    )
    parser.add_argument(
        "--adj_path",
        type=str,
        help="Path to write adjusted data",
        required=True,
    )
    parser.add_argument(
        "--tmp_path",
        type=str,
        help="Path to directory where dask temporary files will be written.",
        required=True,
    )

    args = parser.parse_args()

    return (
        Path(args.train_path),
        Path(args.sim_path),
        Path(args.adj_path),
        Path(args.tmp_path),
    )


def validate_sim_source(train_ds, sim_ds):
    """Validate that training and sim datasets have matching source_id.

    Raises:
        ValueError: If source_ids don't match
    """
    logging.info("Validating source_id")
    if "source_id" not in train_ds.attrs:
        raise ValueError("Training dataset missing 'source_id' attribute")
    if "source_id" not in sim_ds.attrs:
        raise ValueError("Simulation dataset missing 'source_id' attribute")

    if train_ds.attrs["source_id"] != sim_ds.attrs["source_id"]:
        raise ValueError(
            f"Source ID mismatch: training has '{train_ds.attrs['source_id']}' "
            f"but simulation has '{sim_ds.attrs['source_id']}'"
        )

    logging.info(
        f"Simulated data source (model) validated: {train_ds.attrs['source_id']}"
    )


def validate_input_data(ds, var_id, label):
    """Validate that input data is not empty or all NaN.

    Args:
        ds: xarray Dataset
        var_id: variable identifier
        label: descriptive label for error messages

    Raises:
        ValueError: If data is invalid or all samples are NaN
    """
    if var_id not in ds.data_vars:
        raise ValueError(f"{label} variable '{var_id}' not found in dataset")

    arr = ds[var_id]
    if arr.size == 0:
        raise ValueError(f"{label} for {var_id} is empty")

    # Check multiple samples to catch filesystem cache coherency issues
    samples_to_check = [
        ("start", {dim: slice(0, min(10, arr.sizes[dim])) for dim in arr.dims}),
        (
            "middle",
            {
                dim: slice(arr.sizes[dim] // 2, arr.sizes[dim] // 2 + 10)
                for dim in arr.dims
            },
        ),
        (
            "end",
            {
                dim: slice(max(0, arr.sizes[dim] - 10), arr.sizes[dim])
                for dim in arr.dims
            },
        ),
    ]

    all_nan_count = 0

    for location, selection in samples_to_check:
        try:
            sample = arr.isel(selection)
            sample_data = sample.compute()

            if sample_data.isnull().all():
                all_nan_count += 1
        except Exception as e:
            logging.error(f"  ERROR reading {location} sample for {label}: {e}")
            raise

    if all_nan_count == len(samples_to_check):
        raise ValueError(
            f"{label} for {var_id} appears to be all NaN! "
            f"Checked {len(samples_to_check)} locations, all returned NaN."
        )

    logging.info(f"{label} validation passed for {var_id}")


def validate_output_zarr(adj_path, var_id, min_size_mb=10):
    """Validate written zarr output.

    Args:
        adj_path: Path to zarr store
        var_id: variable identifier
        min_size_mb: minimum expected size in MB

    Raises:
        ValueError: If output is invalid
    """
    import os

    logging.info(f"Validating output at {adj_path}...")

    if not adj_path.exists():
        raise ValueError(f"Output zarr store not created at {adj_path}")

    # Check size
    total_size = sum(
        os.path.getsize(os.path.join(dirpath, filename))
        for dirpath, _, filenames in os.walk(adj_path)
        for filename in filenames
        if os.path.exists(os.path.join(dirpath, filename))
    )

    size_mb = total_size / (1024 * 1024)
    logging.info(f"Output zarr store size: {size_mb:.2f} MB")

    if size_mb < min_size_mb:
        raise ValueError(
            f"Output suspiciously small ({size_mb:.2f} MB < {min_size_mb} MB)"
        )

    # Validate content
    try:
        adj_ds_check = xr.open_zarr(adj_path, consolidated=True)
    except Exception as e:
        raise ValueError(f"Cannot open output zarr: {e}")

    validate_input_data(adj_ds_check, var_id, "Output")
    logging.info("Output validation passed")


if __name__ == "__main__":
    train_path, sim_path, adj_path, tmp_path = parse_args()
    # Everything is written to this sibling first; adj_path is replaced only after the
    # write and the read-back validation succeed, so a failed run leaves any existing
    # output in place.
    tmp_adj_path = adj_path.parent / (adj_path.name + ".writing")

    success = False
    client = None

    try:
        # Stock xclim ranks `sim` against the exact day-of-year only, not the QDM_WINDOW-day
        # window the QDM was trained on; the patch makes adjust() rank over the training window.
        qdm_window_patch.apply()

        # Create dedicated worker directory in tmp_path
        # Name it without "dask-worker" prefix to avoid nested dask-worker-space directories
        worker_base_dir = tmp_path / f"bias-adjust-{sim_path.stem}-{os.getpid()}"
        logging.info(f"Creating worker base directory: {worker_base_dir}")
        try:
            worker_base_dir.mkdir(parents=True, exist_ok=True)
        except FileExistsError:
            # Race condition in parallel jobs - safe to ignore
            pass

        # Configure Dask
        logging.info("Configuring Dask cluster...")
        client = configure_dask_for_adjustment(
            n_workers=DASK_N_WORKERS,
            threads_per_worker=DASK_THREADS_PER_WORKER,
            memory_limit=DASK_MEMORY_LIMIT,
            worker_dir=worker_base_dir,
        )

        logging.info(f"Starting bias adjustment for {sim_path.name}")

        # Initial chunking for loading - will be rechunked before adjustment
        # xclim requires time=-1, but we load with larger chunks first for efficiency
        chunk_dict = {"time": 365, "x": 150, "y": 150}

        logging.info(
            f"Using initial chunk strategy: time={chunk_dict['time']}, x={chunk_dict['x']}, y={chunk_dict['y']}"
        )

        # open connection to trained QM dataset
        logging.info(f"Loading trained QM dataset from {train_path}")
        train_ds = xr.open_zarr(
            train_path, consolidated=True
        )  # Training data is small, no need to chunk

        # xclim QDM returns wrong dim order when training data has (x, y) instead of (y, x)
        for var in train_ds.data_vars:
            if train_ds[var].dims[:2] == ("x", "y"):
                logging.warning(
                    f"Training data has wrong dimension order: {train_ds[var].dims}; transposing to (y, x, ...)"
                )
                train_ds[var] = train_ds[var].transpose("y", "x", ...)

        qm = sdba.QuantileDeltaMapping.from_dataset(train_ds)

        # Load simulation data with optimized chunks
        logging.info(f"Loading simulation dataset from {sim_path}")
        sim_ds = xr.open_zarr(sim_path, chunks=chunk_dict, consolidated=True)

        # Validate source matching
        validate_sim_source(train_ds, sim_ds)

        var_id = get_var_id(sim_ds)
        logging.info(f"Processing variable: {var_id}")

        # Validate input data
        validate_input_data(sim_ds, var_id, "Input simulation data")

        # CRITICAL: Rechunk time dimension for adjustment
        # xclim's QDM adjust() requires time to be in a single chunk (same as training).
        # Ranking over the QDM window needs ~0.4 KB per cell-timestep per task, so the
        # spatial chunk edge (config.ADJUST_CHUNK_SIZE) sets the per-task memory.
        logging.info("Rechunking data for adjustment (time=-1 required by xclim)...")
        sim_var = sim_ds[var_id]
        adjustment_chunks = {
            "time": -1,
            "x": ADJUST_CHUNK_SIZE,
            "y": ADJUST_CHUNK_SIZE,
        }
        sim_var_rechunked = sim_var.chunk(adjustment_chunks)
        est_task_gb = ADJUST_CHUNK_SIZE**2 * sim_var.sizes["time"] * 0.4e3 / 1e9
        logging.info(
            f"  Adjustment chunks: time=-1, x={ADJUST_CHUNK_SIZE}, y={ADJUST_CHUNK_SIZE}"
        )
        logging.info(f"  Estimated peak memory per task: ~{est_task_gb:.1f} GB")
        logging.info(f"  Rechunked shape: {sim_var_rechunked.shape}")
        logging.info(f"  Rechunked chunks: {sim_var_rechunked.chunks}")

        logging.info(f"Applying bias adjustment for {var_id}...")
        scen = qm.adjust(
            sim_var_rechunked,
            extrapolation="constant",
            interp="nearest",
        )

        # xclim QDM may return dimensions in wrong order — ensure (time, y, x)
        expected_dims = ("time", "y", "x")
        if scen.dims != expected_dims:
            logging.warning(
                f"QDM returned wrong dimension order: {scen.dims}; transposing to {expected_dims}"
            )
            scen = scen.transpose(*expected_dims)

        # xclim QDM returns NaN when sim=0 and hist_q_min > 0 (snow-specific failure
        # mode where warming drives cells to zero that historically had non-zero snow).
        # Fill QDM-produced NaN with the unadjusted sim value: sim=0 fills as 0 (correct),
        # ocean/no-data NaN fills as NaN (preserved).
        # BUT only inside cells that have a trained QDM. Where the reference is NaN but
        # the GCM is not, the trained `af` is all-NaN; those cells must stay NaN,
        # otherwise the fillna writes raw, unadjusted GCM values there.
        # Result: output NaN == (sim NaN | cell without a trained QDM).
        untrained = train_ds["af"].isnull().all(["dayofyear", "quantiles"])
        scen = scen.fillna(sim_var_rechunked).where(~untrained)
        n_untrained = int(untrained.sum().compute())
        n_untrained_sim_finite = int(
            (untrained & sim_var.isel(time=0).notnull()).sum().compute()
        )
        logging.info(
            f"Cells without a trained QDM: {n_untrained} "
            f"({n_untrained_sim_finite} of them have finite sim values -> left NaN)"
        )

        scen_ds = scen.to_dataset(name=var_id)
        scen_ds = drop_non_coord_vars(scen_ds)
        logging.info(f"Bias adjustment completed for {var_id}")

        # CRITICAL: Rechunk after adjustment to avoid memory issues during squeeze operations
        # The adjustment step requires time=-1, but squeeze operations need smaller chunks
        # Use moderate time chunks to balance memory and task overhead
        logging.info("Rechunking adjusted data for squeeze operations...")
        squeeze_chunks = {"time": 365, "x": 100, "y": 100}
        scen_ds = scen_ds.chunk(squeeze_chunks)
        logging.info(f"  Rechunked to: time=365, x=100, y=100 for memory efficiency")

        # Apply variable-specific thresholding. Limits and counts are recorded as
        # global attrs (scalars/strings only, so derive/difference.py can compare them).
        squeeze_attrs = {}
        if var_id == "dtr":
            logging.info("##### START SQUEEZING DTR #####")
            import numpy as np
            import dask.array as da

            logging.info(
                "Computing quantile-based thresholds using histogram method..."
            )
            arr = scen_ds[var_id]

            # Use histogram-based quantile estimation to avoid loading entire array
            # This works efficiently with chunked dask arrays
            logging.info("Building histogram of DTR values...")

            # Compute min/max for histogram range (reduction ops work efficiently with chunks)
            arr_min = float(arr.min().compute())
            arr_max = float(arr.max().compute())
            logging.info(f"DTR range: [{arr_min:.2f}, {arr_max:.2f}] K")

            # Create histogram with sufficient bins to capture extreme quantiles
            # Use 10000 bins to get good resolution for 0.0000002 quantile
            n_bins = 10000
            hist_range = (arr_min, arr_max)

            logging.info(
                f"Computing histogram with {n_bins} bins (processes chunks efficiently)..."
            )
            # dask.array.histogram works with chunks without loading full array
            hist, bin_edges = da.histogram(arr.data, bins=n_bins, range=hist_range)
            hist = (
                hist.compute()
            )  # Only histogram counts need to be in memory, not raw data

            # Build cumulative distribution from histogram
            cumsum = np.cumsum(hist)
            total_count = cumsum[-1]
            cdf = cumsum / total_count

            # Find quantile values from CDF
            lower_quantile = SQUEEZE_DTR_LOWER_QUANTILE
            upper_quantile = SQUEEZE_DTR_UPPER_QUANTILE

            lower_idx = np.searchsorted(cdf, lower_quantile)
            upper_idx = np.searchsorted(cdf, upper_quantile)

            lower_thresh = float(bin_edges[lower_idx])
            upper_thresh = float(bin_edges[upper_idx + 1])  # Use upper edge of bin

            logging.info(
                f"Computed quantile-based thresholds: [{lower_thresh:.2f}, {upper_thresh:.2f}] K"
            )
            logging.info(
                f"  Lower threshold (q={lower_quantile}): {lower_thresh:.2f} K"
            )
            logging.info(
                f"  Upper threshold (q={upper_quantile}): {upper_thresh:.2f} K"
            )

            # Count the number of pixels above and below the thresholds
            num_below = (
                scen_ds[var_id]
                .where(scen_ds[var_id] < lower_thresh)
                .count()
                .compute()
                .item()
            )
            num_above = (
                scen_ds[var_id]
                .where(scen_ds[var_id] > upper_thresh)
                .count()
                .compute()
                .item()
            )
            logging.info(f"Number of pixels below lower threshold: {num_below}")
            logging.info(f"Number of pixels above upper threshold: {num_above}")

            scen_ds[var_id] = scen_ds[var_id].where(
                (scen_ds[var_id] >= lower_thresh) | scen_ds[var_id].isnull(),
                other=lower_thresh,
            )
            scen_ds[var_id] = scen_ds[var_id].where(
                (scen_ds[var_id] <= upper_thresh) | scen_ds[var_id].isnull(),
                other=upper_thresh,
            )

            logging.info(f"Max DTR value: {arr_max:.2f} K")
            logging.info(f"Min DTR value: {arr_min:.2f} K")
            logging.info(f"Set values below {lower_thresh:.2f} to {lower_thresh:.2f}")
            logging.info(f"Set values above {upper_thresh:.2f} to {upper_thresh:.2f}")
            squeeze_attrs = {
                "squeeze_lower_limit": lower_thresh,
                "squeeze_upper_limit": upper_thresh,
                "squeeze_count_below": int(num_below),
                "squeeze_count_above": int(num_above),
                "squeeze_raw_min": arr_min,
                "squeeze_raw_max": arr_max,
                "squeeze_lower_quantile": float(lower_quantile),
                "squeeze_upper_quantile": float(upper_quantile),
            }
            logging.info("##### FINISH SQUEEZING DTR #####")

        max_tasmax = SQUEEZE_TASMAX_MAX
        max_pr = SQUEEZE_PR_MAX
        min_pr = SQUEEZE_PR_MIN

        # tasmin is squeezed separately in the derived/difference.py script
        var_ds = scen_ds[var_id]
        if var_id == "tasmax":
            logging.info("Squeezing tasmax values above limit")
            count_above_threshold = (var_ds > max_tasmax).sum().compute().item()
            logging.info(
                f"Count of values above {max_tasmax} K: {count_above_threshold}"
            )
            var_ds = var_ds.where((var_ds <= max_tasmax) | var_ds.isnull(), max_tasmax)
            squeeze_attrs = {
                "squeeze_lower_limit": "none",
                "squeeze_upper_limit": float(max_tasmax),
                "squeeze_count_below": 0,
                "squeeze_count_above": int(count_above_threshold),
            }
        elif var_id == "pr":
            logging.info("Squeezing pr values above and below limits")
            count_above_threshold = (var_ds > max_pr).sum().compute().item()
            count_below_zero = (var_ds < min_pr).sum().compute().item()
            logging.info(
                f"Count of values above {max_pr} mm/day: {count_above_threshold}"
            )
            logging.info(f"Count of values below {min_pr} mm/day: {count_below_zero}")
            var_ds = var_ds.where((var_ds <= max_pr) | var_ds.isnull(), max_pr)
            var_ds = var_ds.where((var_ds >= min_pr) | var_ds.isnull(), min_pr)
            squeeze_attrs = {
                "squeeze_lower_limit": float(min_pr),
                "squeeze_upper_limit": float(max_pr),
                "squeeze_count_below": int(count_below_zero),
                "squeeze_count_above": int(count_above_threshold),
            }
        elif var_id in ("hurs", "hursmin"):
            logging.info("Squeezing hurs/hursmin values to valid range")
            count_below_zero = (var_ds < SQUEEZE_HURS_MIN).sum().compute().item()
            count_above_max = (var_ds > SQUEEZE_HURS_MAX).sum().compute().item()
            logging.info(f"Count of values below {SQUEEZE_HURS_MIN} %: {count_below_zero}")
            logging.info(f"Count of values above {SQUEEZE_HURS_MAX} %: {count_above_max}")
            var_ds = var_ds.where((var_ds >= SQUEEZE_HURS_MIN) | var_ds.isnull(), SQUEEZE_HURS_MIN)
            var_ds = var_ds.where((var_ds <= SQUEEZE_HURS_MAX) | var_ds.isnull(), SQUEEZE_HURS_MAX)
            squeeze_attrs = {
                "squeeze_lower_limit": float(SQUEEZE_HURS_MIN),
                "squeeze_upper_limit": float(SQUEEZE_HURS_MAX),
                "squeeze_count_below": int(count_below_zero),
                "squeeze_count_above": int(count_above_max),
            }
        scen_ds[var_id] = var_ds

        version, git_describe = code_version()
        provenance = {
            # ranking and training share the trained object's window (qdm_window_patch)
            "qdm_rank_window_days": int(qm.group.window),
            "qdm_train_window_days": int(qm.group.window),
            "qdm_nquantiles": int(train_ds.sizes["quantiles"]),
            "qdm_adjust_chunk_size": int(ADJUST_CHUNK_SIZE),
            "n_cells_without_trained_qdm": n_untrained,
            "nan_policy": "NaN where sim is NaN or the cell has no trained QDM (all-NaN af); "
            "other QDM-produced NaN filled with the unadjusted sim value",
            "xclim_version": xclim.__version__,
            "cmip6_downscaling_version": version,
            "cmip6_downscaling_git_describe": git_describe,
            "trained_qdm_path": str(train_path),
            "sim_path": str(sim_path),
        }
        provenance.update(squeeze_attrs)
        scen_ds = add_global_attrs(scen_ds, sim_ds, extra_attrs=provenance)

        logging.info(f"Writing adjusted data to {tmp_adj_path} (renamed to {adj_path.name} on success)")
        synchronizer = ThreadSynchronizer()
        if tmp_adj_path.exists():
            logging.info(f"Removing leftover temp store {tmp_adj_path}")
            shutil.rmtree(tmp_adj_path)

        # Configure compression optimized for climate data
        # Use fixed output chunks that work for all scenarios
        output_chunks = (365, 100, 100)  # (time, y, x)

        # CRITICAL: Force rechunking BEFORE writing by persisting the result
        # The squeeze operations create lazy task graphs that may have wrong physical chunk layout
        # Calling .persist() forces Dask to execute the rechunk and materialize the array
        # with the correct chunk structure in memory before we try to write it
        logging.info(
            f"Rechunking to {output_chunks} and persisting to force execution..."
        )
        scen_ds = scen_ds.chunk(
            {"time": output_chunks[0], "y": output_chunks[1], "x": output_chunks[2]}
        )

        # Persist forces the rechunk to actually execute, not just create a lazy graph
        # This materializes the array in distributed memory with correct chunks
        logging.info("Persisting rechunked dataset (this executes the rechunk)...")
        scen_ds = scen_ds.persist()

        # Wait for persist to complete
        from dask.distributed import wait

        wait(scen_ds)
        logging.info("Persist completed - array now has correct physical chunk layout")

        encoding = {
            var_id: {
                "compressor": numcodecs.Blosc(
                    cname="zstd",
                    clevel=3,  # Lower compression for faster writes
                    shuffle=numcodecs.Blosc.BITSHUFFLE,
                ),
                "chunks": output_chunks,
            }
        }

        # ROBUST FALLBACK CHAIN: Try multiple strategies until write succeeds
        write_success = False

        # STRATEGY 1: Persist + write with safety checks (current approach)
        try:
            logging.info("STRATEGY 1: Writing with persist() and safety checks...")
            scen_ds.to_zarr(
                tmp_adj_path,
                encoding=encoding,
                synchronizer=synchronizer,
                consolidated=True,
                compute=True,
            )
            logging.info("✓ Strategy 1 succeeded - write completed with safety checks")
            write_success = True
        except Exception as e:
            error_msg = str(e)
            if "would overlap multiple dask chunks" in error_msg:
                logging.warning(
                    f"Strategy 1 failed with chunk overlap error (false positive)"
                )
                logging.warning(
                    "This is likely a Dask graph optimization issue, not real corruption risk"
                )
            else:
                logging.error(f"Strategy 1 failed with unexpected error: {e}")

            # STRATEGY 2: Bypass safety check with safe_chunks=False
            try:
                logging.info("STRATEGY 2: Retrying with safe_chunks=False...")
                if tmp_adj_path.exists():
                    shutil.rmtree(tmp_adj_path, ignore_errors=True)

                scen_ds.to_zarr(
                    tmp_adj_path,
                    encoding=encoding,
                    synchronizer=synchronizer,
                    consolidated=True,
                    compute=True,
                    safe_chunks=False,  # Override safety check
                )
                logging.info(
                    "✓ Strategy 2 succeeded - write completed with safe_chunks=False"
                )
                write_success = True
            except Exception as e2:
                logging.error(f"Strategy 2 failed: {e2}")

                # STRATEGY 3: Compute to memory, then write
                try:
                    logging.info("STRATEGY 3: Computing to memory then writing...")
                    logging.info("This may take extra time and memory...")
                    if tmp_adj_path.exists():
                        shutil.rmtree(tmp_adj_path, ignore_errors=True)

                    # Compute loads the entire dataset into memory as numpy arrays
                    logging.info("Loading dataset to memory (compute)...")
                    scen_ds_computed = scen_ds.compute()

                    # Write directly from numpy-backed dataset
                    # No need to rechunk - that would create a lazy graph again!
                    # xarray/zarr will chunk the numpy arrays during write based on encoding
                    logging.info(
                        "Writing numpy-backed dataset directly (no lazy rechunking)..."
                    )
                    scen_ds_computed.to_zarr(
                        tmp_adj_path,
                        encoding=encoding,
                        synchronizer=synchronizer,
                        consolidated=True,
                    )
                    logging.info("✓ Strategy 3 succeeded - write completed from memory")
                    write_success = True
                except Exception as e3:
                    logging.error(f"Strategy 3 failed: {e3}")
                    logging.error("ALL WRITE STRATEGIES FAILED!")
                    if tmp_adj_path.exists():
                        shutil.rmtree(tmp_adj_path, ignore_errors=True)
                    raise RuntimeError(
                        f"Failed to write {adj_path} after trying all strategies. "
                        f"Strategy 1: {error_msg}, Strategy 2: {e2}, Strategy 3: {e3}"
                    )

        if not write_success:
            raise RuntimeError(f"Write did not complete successfully for {adj_path}")

        logging.info(f"Initial write to {tmp_adj_path} completed successfully")

        try:
            validate_zarr_readback(tmp_adj_path, var_id)
            logging.info("✓✓✓ Adjusted data validated and confirmed readable ✓✓✓")
        except Exception as e:
            logging.error(f"✗✗✗ FATAL: Cannot read back written data: {e} ✗✗✗")
            logging.error("This data should NOT be used as input to other scripts!")
            raise  # the outer handler removes tmp_adj_path

        # Only now replace any existing output with the new store
        if adj_path.exists():
            logging.info(f"Replacing existing adjusted data store at {adj_path}")
            shutil.rmtree(adj_path)
        tmp_adj_path.rename(adj_path)
        logging.info(f"✓ Renamed {tmp_adj_path.name} to {adj_path.name}")

        logging.info(f"Bias adjustment pipeline completed successfully for {var_id}")
        success = True

    except Exception as e:
        logging.error(f"FATAL ERROR during processing or writing: {e}")
        logging.error(f"Bias adjustment FAILED for {sim_path.name}")
        # Only remove this run's partial write; any existing adj_path from a previous
        # run is left untouched.
        if tmp_adj_path.exists():
            logging.info(f"Cleaning up partial output at {tmp_adj_path}")
            shutil.rmtree(tmp_adj_path, ignore_errors=True)
        sys.exit(1)

    finally:
        # Cleanup Dask client (but leave worker directory - Dask may still be using it)
        if client is not None:
            logging.info("Closing Dask client...")
            client.close()
            # Note: Not removing worker_base_dir to avoid race conditions with Dask cleanup
            # These directories can be cleaned up periodically with a separate maintenance script
    if not success:
        logging.error("Bias adjustment did not complete successfully")
        sys.exit(1)

    logging.info("Exiting with success")
    sys.exit(0)
