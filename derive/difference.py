"""Script for computing the difference between two variables and saving it as a new variable.
This will be used primarily for computing daily temperature range (dtr) from tmax and tmin data,
and for computing tasmin from tmax and dtr data.
This script is designed to work with zarr stores as inputs.

Example usage:
    python difference.py \
        --minuend_store /path/to/adjusted/tasmax_MIROC6_historical_adjusted.zarr \
        --subtrahend_store /path/to/adjusted/dtr_MIROC6_historical_adjusted.zarr \
        --output_store /path/to/derived/tasmin_MIROC6_historical_adjusted.zarr \
        --new_var_id tasmin
"""

import argparse
import logging
import os
import shutil
import sys
from pathlib import Path
import numpy as np
import xarray as xr
import string
from datetime import datetime
import dask
from dask.distributed import Client, LocalCluster

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import (
    DASK_N_WORKERS, DASK_THREADS_PER_WORKER, DASK_MEMORY_LIMIT,
    DASK_MEMORY_TARGET, DASK_MEMORY_SPILL, DASK_MEMORY_PAUSE, DASK_MEMORY_TERMINATE,
    DASK_ARRAY_CHUNK_SIZE,
    SQUEEZE_TASMIN_MIN,
)
from zarr.sync import ThreadSynchronizer

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler()],
)


def configure_dask_for_difference(
    n_workers=4, threads_per_worker=4, memory_limit="28GB"
):
    """Configure Dask LocalCluster for difference calculations.

    Difference calculation is simple (subtraction) but needs careful memory management
    for large zarr stores.

    Args:
        n_workers: Number of worker processes (default: 4)
        threads_per_worker: Threads per worker (default: 4)
        memory_limit: Memory limit per worker (default: 28GB)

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
            # Memory management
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
        }
    )

    cluster = LocalCluster(
        n_workers=n_workers,
        threads_per_worker=threads_per_worker,
        memory_limit=memory_limit,
        processes=True,
        dashboard_address=None,
    )

    client = Client(cluster)

    logging.info(f"Dask cluster configured for difference calculation:")
    logging.info(f"  Workers: {n_workers}, Threads/worker: {threads_per_worker}")
    logging.info(f"  Memory per worker: {memory_limit}")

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


def parse_args():
    """Parse some arguments"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--minuend_store",
        type=str,
        help="Directory containing 'minued' data (that from which subtrahend is subtracted)",
        required=True,
    )
    parser.add_argument(
        "--subtrahend_store",
        type=str,
        help="Directory containing 'subtrahend' data (that which is subtracted from minuend)",
        required=True,
    )
    parser.add_argument(
        "--output_store",
        type=str,
        help="Directory for writing difference data.",
        required=True,
    )
    parser.add_argument(
        "--new_var_id",
        type=str,
        help="New variable id for the resulting difference data",
    )
    args = parser.parse_args()

    return (
        Path(args.minuend_store),
        Path(args.subtrahend_store),
        Path(args.output_store),
        args.new_var_id,
    )


def get_var_id(ds):
    """Get the variable id from the dataset attributes.
    This is a helper function for getting the variable id from the dataset attributes.
    """
    if "variable_id" in ds.attrs.keys():
        var_id = ds.attrs["variable_id"]
        assert var_id in ds.data_vars, f"{var_id} not in {ds.data_vars}"
    else:
        valid_vars = [var for var in ds.data_vars if set(ds[var].dims) == set(ds.dims)]
        assert (
            len(valid_vars) == 1
        ), f"Dataset must have exactly one variable indexed by all dimensions. Found: {valid_vars}"
        var_id = valid_vars[0]

    return var_id


def validate_output_zarr(output_store, var_id, min_size_mb=5):
    """Validate that the written zarr store is valid and has reasonable size.

    Args:
        output_store: Path to the zarr store
        var_id: Variable identifier
        min_size_mb: Minimum expected size in MB

    Raises:
        ValueError: If output is invalid
    """
    import os

    logging.info(f"Validating written zarr store at {output_store}...")

    # Check that the path exists
    if not output_store.exists():
        raise ValueError(f"Output zarr store was not created at {output_store}")

    # Check directory size
    total_size = 0
    for dirpath, dirnames, filenames in os.walk(output_store):
        for filename in filenames:
            filepath = os.path.join(dirpath, filename)
            if os.path.exists(filepath):
                total_size += os.path.getsize(filepath)

    size_mb = total_size / (1024 * 1024)
    logging.info(f"Output zarr store size: {size_mb:.2f} MB")

    if size_mb < min_size_mb:
        raise ValueError(
            f"Output zarr store is suspiciously small ({size_mb:.2f} MB < {min_size_mb} MB). "
            "Computation may have failed."
        )

    # Try to open and validate the zarr store
    try:
        out_ds_check = xr.open_dataset(output_store, engine="zarr")
    except Exception as e:
        raise ValueError(f"Cannot open output zarr store: {e}")

    if var_id not in out_ds_check.data_vars:
        raise ValueError(f"Output variable '{var_id}' not found in {output_store}")

    arr = out_ds_check[var_id]
    if arr.size == 0:
        raise ValueError(f"Output for {output_store} is empty")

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
            else:
                logging.debug(
                    f"  {location} sample valid: "
                    f"min={float(sample_data.min()):.4f}, "
                    f"max={float(sample_data.max()):.4f}, "
                    f"mean={float(sample_data.mean()):.4f}"
                )
        except Exception as e:
            logging.error(f"  ERROR reading {location} sample from {output_store}: {e}")
            raise

    if all_nan_count == len(samples_to_check):
        raise ValueError(
            f"Output for {output_store} appears to be all NaN. "
            f"Checked {len(samples_to_check)} locations, all returned NaN."
        )

    logging.info(f"Written zarr validation passed for {output_store}")
    return True


if __name__ == "__main__":
    minuend_store, subtrahend_store, output_store, new_var_id = parse_args()

    success = False
    client = None

    try:
        # Configure Dask
        logging.info("Configuring Dask cluster...")
        client = configure_dask_for_difference(
            n_workers=DASK_N_WORKERS,
            threads_per_worker=DASK_THREADS_PER_WORKER,
            memory_limit=DASK_MEMORY_LIMIT,
        )

        logging.info(
            f"Computing difference: {minuend_store.name} - {subtrahend_store.name}"
        )

        # Read in the stores' native zarr chunks: the output inherits the minuend's
        # encoding (chunks and compressor), and dask chunks that straddle zarr chunks
        # are rejected on write.
        chunk_dict = {}

        # Open datasets with explicit chunking
        logging.info("Opening minuend dataset...")
        minu_ds = xr.open_dataset(minuend_store, engine="zarr", chunks=chunk_dict)

        logging.info("Opening subtrahend dataset...")
        subtr_ds = xr.open_dataset(subtrahend_store, engine="zarr", chunks=chunk_dict)

        minu_var_id = get_var_id(minu_ds)
        subtr_var_id = get_var_id(subtr_ds)

        logging.info(f"Computing: {minu_var_id} - {subtr_var_id} = {new_var_id}")

        minuend = minu_ds[minu_var_id]
        subtrahend = (
            subtr_ds[subtr_var_id]
            .transpose(*minuend.dims)
            .chunk(dict(zip(minuend.dims, minuend.chunks)))
        )
        logging.info(
            f"Chunks: {dict(zip(minuend.dims, minuend.data.chunksize))}; "
            f"dtype {minuend.dtype} - {subtrahend.dtype}"
        )
        diff = minuend - subtrahend

        # get units and make sure they are the same between both inputs
        units = minuend.attrs["units"]
        if units != subtr_ds[subtr_var_id].attrs["units"]:
            raise ValueError(
                f"Units mismatch: minuend has '{units}', subtrahend has '{subtr_ds[subtr_var_id].attrs['units']}'"
            )

        diff.name = new_var_id
        diff.attrs = {
            "units": units,
        }
        diff.encoding = minuend.encoding

        # the list here at the end is just making sure we have a matching dim order
        diff_ds = diff.to_dataset().transpose(*list(minuend.dims))
        # Keep the global attrs both inputs share, except per-store provenance that would
        # be misleading on the derived variable (squeeze bookkeeping, timestamps, input
        # paths). Compared by str(value) rather than by hashing attrs.items(), which
        # raises TypeError for list-valued attrs.
        per_store_prefixes = (
            "squeeze_",
            "creation_date",
            "history",
            "sim_path",
            "trained_qdm_path",
        )
        diff_ds.attrs = {
            k: v
            for k, v in minu_ds.attrs.items()
            if k in subtr_ds.attrs
            and str(v) == str(subtr_ds.attrs[k])
            and not k.startswith(per_store_prefixes)
        }
        diff_ds.attrs.update(
            {
                "derived_as": f"{minu_var_id} - {subtr_var_id}",
                "minuend_store": str(minuend_store),
                "subtrahend_store": str(subtrahend_store),
                "creation_date": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            }
        )
        # give this a variable_id attribute for consistency (helps with e.g. regridding with regrid.py)
        diff_ds.attrs["variable_id"] = new_var_id

        variable_id = diff_ds.attrs["variable_id"]

        # Apply variable-specific thresholding
        min_tasmin = SQUEEZE_TASMIN_MIN
        if variable_id == "tasmin":
            logging.info("Squeezing tasmin values below limit...")
            count_below_threshold = (
                (diff_ds[variable_id] < min_tasmin).sum().compute().item()
            )
            logging.info(
                f"Count of values below {min_tasmin} K: {count_below_threshold}"
            )
            diff_ds[variable_id] = diff_ds[variable_id].where(
                (diff_ds[variable_id] >= min_tasmin) | diff_ds[variable_id].isnull(),
                min_tasmin,
            )
            diff_ds.attrs["squeeze_lower_limit"] = float(min_tasmin)
            diff_ds.attrs["squeeze_count_below"] = int(count_below_threshold)

        # Re-apply the minuend's storage encoding: .where() above drops it, which
        # silently falls back to zarr's default compressor.
        diff_ds[variable_id].encoding = {
            k: v
            for k, v in minuend.encoding.items()
            if k in ("chunks", "compressor", "filters", "dtype", "_FillValue")
        }
        logging.info(f"Output encoding: {diff_ds[variable_id].encoding}")

        # Remove existing output
        if output_store.exists():
            logging.info(f"Removing existing output at {output_store}")
            try:
                shutil.rmtree(output_store)
            except Exception as e:
                logging.error(f"Failed to remove existing output: {e}")
                raise

        # Write output
        logging.info(f"Writing {variable_id} to {output_store}")
        synchronizer = ThreadSynchronizer()
        try:
            diff_ds.to_zarr(output_store, synchronizer=synchronizer, compute=True)
            logging.info(f"Initial write to {output_store} completed")
        except Exception as e:
            logging.error(f"Failed to write zarr store: {e}")
            # Clean up partial write
            if output_store.exists():
                shutil.rmtree(output_store, ignore_errors=True)
            raise

        try:
            validate_zarr_readback(output_store, variable_id)
            logging.info("✓✓✓ Difference data validated and confirmed readable ✓✓✓")
        except Exception as e:
            logging.error(f"✗✗✗ FATAL: Cannot read back written data: {e} ✗✗✗")
            logging.error("This data should NOT be used as input to other scripts!")
            if output_store.exists():
                shutil.rmtree(output_store, ignore_errors=True)
            raise

        logging.info(f"Difference calculation completed successfully for {variable_id}")
        success = True

    except Exception as e:
        logging.error(f"FATAL ERROR during difference calculation: {e}")
        logging.error(f"Difference calculation FAILED")
        # Clean up any partial output
        if output_store.exists():
            logging.info(f"Cleaning up failed output at {output_store}")
            shutil.rmtree(output_store, ignore_errors=True)
        sys.exit(1)

    finally:
        # Always cleanup Dask client
        if client is not None:
            logging.info("Closing Dask client...")
            client.close()

    if not success:
        logging.error("Difference calculation did not complete successfully")
        sys.exit(1)

    logging.info("Exiting with success")
    sys.exit(0)
