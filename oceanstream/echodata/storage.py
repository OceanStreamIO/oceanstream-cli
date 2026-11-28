"""Storage for echodata Zarr stores: Azure Blob or a local folder.

This module reads and writes EchoData and Sv datasets on Azure Blob Storage,
or on the local filesystem in local mode.

Local mode is on after ``use_local_storage(root_dir)``, or when
``OCEANSTREAM_STORAGE_BACKEND=local`` (root ``OCEANSTREAM_OUTPUT_DIR``). A
container is then a folder under the root. ``use_azure_storage()`` turns the
``use_local_storage`` setting off.

The module integrates with the oceanstream storage configuration system,
using credentials from either:
1. Environment variables (AZURE_STORAGE_CONNECTION_STRING, etc.)
2. oceanstream configure (stored in ~/.oceanstream/storage.json)

Storage Structure (recommended):
    {container}/{campaign_id}/
        ├── converted/              # Raw → EchoData conversion
        │   ├── {filename}.zarr/
        │   └── ...
        ├── calibrated/             # Sv (calibrated backscatter)
        │   ├── {filename}_Sv.zarr/
        │   └── ...
        ├── products/               # Derived products (MVBS, NASC)
        │   ├── {filename}_mvbs.zarr/
        │   └── ...
        └── echograms/              # PNG visualizations
            └── ...

Usage:
    from oceanstream.echodata.storage import (
        save_echodata_to_azure,
        save_sv_to_azure,
    )
    
    # Using helper function (recommended)
    save_echodata_to_azure(echodata, campaign_id="campaign_1", filename="file")
    
    # Direct xarray write via URI + storage_options
    uri, opts = get_azure_uri_and_options("campaign_1/calibrated/file_Sv.zarr")
    ds.to_zarr(uri, storage_options=opts, mode="w")

    # Local folder: containers become subfolders of ./output
    use_local_storage("./output")
    save_dataset_to_azure(ds, "day/file.zarr", container="processed")
"""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    import xarray as xr
    from echopype.echodata import EchoData
    import zarr

logger = logging.getLogger(__name__)


# ── Local storage backend ───────────────────────────────────────────

_LOCAL_ROOT: Path | None = None


def use_local_storage(root_dir: str | Path) -> None:
    """Read and write under ``root_dir`` instead of Azure Blob Storage.

    Containers become subfolders of ``root_dir``: after
    ``use_local_storage("./output")``,
    ``save_dataset_to_azure(ds, "2023-08-10/sv.zarr", container="processed")``
    writes ``./output/processed/2023-08-10/sv.zarr``.
    """
    global _LOCAL_ROOT
    _LOCAL_ROOT = Path(root_dir).resolve()
    _LOCAL_ROOT.mkdir(parents=True, exist_ok=True)
    logger.info("Storage backend: local filesystem at %s", _LOCAL_ROOT)


def use_azure_storage() -> None:
    """Undo :func:`use_local_storage`; Azure Blob Storage is the default."""
    global _LOCAL_ROOT
    _LOCAL_ROOT = None
    logger.info("Storage backend: Azure Blob Storage")


def is_local_storage() -> bool:
    """True after :func:`use_local_storage` or with ``OCEANSTREAM_STORAGE_BACKEND=local``."""
    if _LOCAL_ROOT is not None:
        return True
    return os.environ.get("OCEANSTREAM_STORAGE_BACKEND", "").lower() == "local"


def _get_local_root() -> Path:
    """The local storage root: the ``use_local_storage`` folder or ``OCEANSTREAM_OUTPUT_DIR``."""
    if _LOCAL_ROOT is not None:
        return _LOCAL_ROOT
    env_dir = os.environ.get("OCEANSTREAM_OUTPUT_DIR", "/tmp/oceanstream/output")
    root = Path(env_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _local_resolve(path: str, container: str | None) -> Path:
    """The local path of ``path`` in ``container``."""
    root = _get_local_root()
    if container:
        return root / container / path
    return root / path


def get_azure_credentials(
    connection_string: str | None = None,
) -> tuple[str, str]:
    """Get Azure credentials from parameter, environment or oceanstream config.

    Args:
        connection_string: Explicit connection string (takes priority over env/config).

    Returns:
        Tuple of (connection_string, container_name)

    Raises:
        ValueError: If no credentials found
    """
    container = os.environ.get("AZURE_CONTAINER_NAME", "oceanstream-data")

    # Explicit parameter takes priority
    if connection_string:
        return connection_string, container

    # Try environment variables
    env_conn = (
        os.environ.get("AZURE_STORAGE_CONNECTION_STRING")
        or os.environ.get("AZURE_CONNECTION_STRING")
    )
    if env_conn:
        return env_conn, container
    
    # Try oceanstream storage config
    try:
        from oceanstream.storage.manager import load_storage_configuration
        from oceanstream.storage.config import AzureStorageConfig
        
        config = load_storage_configuration()
        azure_config = config.providers.get("azure")
        
        if azure_config and isinstance(azure_config, AzureStorageConfig):
            if azure_config.connection_string:
                return azure_config.connection_string, azure_config.container_name
            elif azure_config.account_name and azure_config.access_key:
                # Build connection string from components
                conn_str = (
                    f"DefaultEndpointsProtocol=https;"
                    f"AccountName={azure_config.account_name};"
                    f"AccountKey={azure_config.access_key};"
                    f"EndpointSuffix=core.windows.net"
                )
                return conn_str, azure_config.container_name
    except (ImportError, FileNotFoundError, ValueError) as e:
        logger.debug(f"Could not load oceanstream storage config: {e}")
    
    raise ValueError(
        "Azure credentials not found. Set AZURE_STORAGE_CONNECTION_STRING environment "
        "variable or run 'oceanstream configure' to set up Azure storage."
    )


def get_azure_filesystem(connection_string: str | None = None):
    """Get an fsspec AzureBlobFileSystem configured with credentials.

    In local mode, returns a ``_LocalListFS`` over the local root, with the
    ``ls``, ``isdir`` and ``get_mapper`` methods the listing helpers use.

    Args:
        connection_string: Explicit connection string (takes priority over env/config).

    Returns:
        adlfs.AzureBlobFileSystem instance, or ``_LocalListFS`` in local mode

    Raises:
        ValueError: If credentials not found
        ImportError: If adlfs not installed
    """
    if is_local_storage():
        return _LocalListFS(_get_local_root())

    try:
        import adlfs
    except ImportError as e:
        raise ImportError(
            "adlfs is required for Azure Blob storage. Install with: pip install adlfs"
        ) from e

    conn_str, _container = get_azure_credentials(connection_string)

    return adlfs.AzureBlobFileSystem(connection_string=conn_str)


def get_azure_uri_and_options(
    path: str,
    container: Optional[str] = None,
    connection_string: str | None = None,
) -> tuple[str, dict[str, str] | None]:
    """Get an ``abfs://`` URI and fsspec storage options for a zarr path.

    This is the recommended way to reference Azure zarr stores with zarr v3.
    Both echopype's ``EchoData.to_zarr`` and xarray's ``Dataset.to_zarr``
    accept a string URI plus ``storage_options`` / ``output_storage_options``.

    Args:
        path: Path within the container (e.g., "campaign/converted/file.zarr")
        container: Container name (default: from credentials)
        connection_string: Explicit connection string.

    Returns:
        Tuple of (abfs_uri, storage_options_dict). In local mode, the local
        path (its parent folder created) and None, since zarr takes
        no storage options for a local path.

    Example:
        uri, opts = get_azure_uri_and_options("test/data.zarr")
        ds.to_zarr(uri, storage_options=opts, mode="w")
    """
    if is_local_storage():
        dest = _local_resolve(path, container)
        dest.parent.mkdir(parents=True, exist_ok=True)
        return str(dest), None

    conn_str, default_container = get_azure_credentials(connection_string)
    container = container or default_container
    uri = f"abfs://{container}/{path}"
    return uri, {"connection_string": conn_str}


def get_azure_zarr_store(
    path: str,
    container: Optional[str] = None,
    mode: str = "w",
    connection_string: str | None = None,
):
    """Get an fsspec mapper for a zarr path on Azure Blob Storage.

    .. deprecated::
        Prefer :func:`get_azure_uri_and_options` and pass the URI string
        directly to ``to_zarr(uri, storage_options=...)``.  This function
        is kept for callers that need a mapping object.

    Args:
        path: Path within the container (e.g., "campaign/converted/file.zarr")
        container: Container name (default: from credentials)
        mode: Access mode - "r" (read), "w" (write), "a" (append)
        connection_string: Explicit connection string.

    Returns:
        fsspec.FSMap usable by xarray's ``to_zarr()``; in local mode, the
        local path, its parent folder created.
    """
    if is_local_storage():
        dest = _local_resolve(path, container)
        dest.parent.mkdir(parents=True, exist_ok=True)
        return str(dest)

    _conn_str, default_container = get_azure_credentials(connection_string)
    container = container or default_container

    fs = get_azure_filesystem(connection_string)
    full_path = f"{container}/{path}"
    return fs.get_mapper(full_path)


def get_zarr_store_uri(
    path: str,
    container: Optional[str] = None,
    connection_string: str | None = None,
) -> str:
    """Get the Azure Blob URI for a zarr store path.

    Args:
        path: Path within container
        container: Container name (default: from credentials)
        connection_string: Explicit connection string.

    Returns:
        URI like "abfs://container/path"; the local path in local mode.
    """
    if is_local_storage():
        return str(_local_resolve(path, container))

    _, default_container = get_azure_credentials(connection_string)
    container = container or default_container
    return f"abfs://{container}/{path}"


def build_echodata_path(
    campaign_id: str,
    filename: str,
    stage: str = "converted",
) -> str:
    """Build the standard path for echodata storage.
    
    Args:
        campaign_id: Campaign identifier
        filename: Base filename (without extension)
        stage: Processing stage - "converted", "calibrated", "products"
        
    Returns:
        Path like "{campaign_id}/{stage}/{filename}.zarr"
    """
    # Sanitize filename
    filename = Path(filename).stem
    return f"{campaign_id}/{stage}/{filename}.zarr"


def save_echodata_to_azure(
    echodata: "EchoData",
    campaign_id: str,
    filename: Optional[str] = None,
    container: Optional[str] = None,
    overwrite: bool = True,
    connection_string: str | None = None,
) -> str:
    """Save EchoData to Azure Blob Storage.
    
    Args:
        echodata: EchoData object from echopype
        campaign_id: Campaign identifier for organizing data
        filename: Output filename (default: from echodata source file)
        container: Azure container (default: from credentials)
        overwrite: Whether to overwrite existing data
        
    Returns:
        Azure URI of saved zarr store
        
    Example:
        uri = save_echodata_to_azure(echodata, campaign_id="TPOS_2023")
        print(f"Saved to {uri}")
    """
    # Get filename from echodata if not provided
    if filename is None:
        source_file = echodata.source_file
        if source_file:
            filename = Path(source_file).stem
        else:
            filename = "echodata"
    
    path = build_echodata_path(campaign_id, filename, stage="converted")
    uri, storage_opts = get_azure_uri_and_options(
        path, container=container, connection_string=connection_string,
    )

    logger.info(f"Saving EchoData to Azure: {uri}")

    # Write EchoData groups directly via DataTree.to_zarr, bypassing
    # echopype's validate_output_path / check_file_permissions which
    # fails on cloud URIs with zarr v3.
    tree = echodata._tree
    if tree is None:
        raise ValueError("EchoData has no DataTree to save.")

    mode = "w" if overwrite else "w-"
    tree.to_zarr(uri, mode=mode, storage_options=storage_opts)
    echodata.converted_raw_path = uri

    return uri


def save_sv_to_azure(
    sv_dataset: "xr.Dataset",
    campaign_id: str,
    filename: str,
    container: Optional[str] = None,
    connection_string: str | None = None,
) -> str:
    """Save calibrated Sv dataset to Azure Blob Storage.
    
    Args:
        sv_dataset: xarray Dataset with Sv data
        campaign_id: Campaign identifier
        filename: Base filename
        container: Azure container (default: from credentials)
        
    Returns:
        Azure URI of saved zarr store
    """
    path = build_echodata_path(campaign_id, f"{filename}_Sv", stage="calibrated")
    uri, storage_opts = get_azure_uri_and_options(
        path, container=container, connection_string=connection_string,
    )

    logger.info(f"Saving Sv dataset to Azure: {uri}")
    import xarray as xr_mod
    if isinstance(sv_dataset, xr_mod.Dataset):
        from oceanstream.echodata.utils.encoding import fix_chunking
        sv_dataset = fix_chunking(sv_dataset)
    sv_dataset.to_zarr(uri, storage_options=storage_opts, mode="w")

    return uri


def save_product_to_azure(
    dataset: "xr.Dataset",
    campaign_id: str,
    filename: str,
    product_type: str,
    container: Optional[str] = None,
    connection_string: str | None = None,
) -> str:
    """Save derived product (MVBS, NASC, etc.) to Azure.
    
    Args:
        dataset: xarray Dataset with product data
        campaign_id: Campaign identifier
        filename: Base filename
        product_type: Product type ("mvbs", "nasc", etc.)
        container: Azure container
        
    Returns:
        Azure URI of saved zarr store
    """
    path = build_echodata_path(campaign_id, f"{filename}_{product_type}", stage="products")
    uri, storage_opts = get_azure_uri_and_options(
        path, container=container, connection_string=connection_string,
    )

    logger.info(f"Saving {product_type.upper()} to Azure: {uri}")
    import xarray as xr_mod
    if isinstance(dataset, xr_mod.Dataset):
        from oceanstream.echodata.utils.encoding import fix_chunking
        dataset = fix_chunking(dataset)
    dataset.to_zarr(uri, storage_options=storage_opts, mode="w")

    return uri


def save_dataset_to_azure(
    dataset: "xr.Dataset",
    zarr_path: str,
    container: Optional[str] = None,
    connection_string: str | None = None,
) -> str:
    """Save an xarray Dataset to an arbitrary zarr path on Azure Blob Storage.

    This is a generic helper for callers that manage their own path layout
    (e.g. ``cruise_id/days/2023-01-01_Sv.zarr``).  For campaign-structured
    storage prefer :func:`save_sv_to_azure` or :func:`save_product_to_azure`.

    Args:
        dataset: xarray Dataset to save
        zarr_path: Path inside the container (e.g. "HB2302/file_Sv.zarr")
        container: Azure container (default: from credentials)

    Returns:
        Azure URI of saved zarr store; the local path in local mode.
    """
    uri, storage_opts = get_azure_uri_and_options(
        zarr_path, container=container, connection_string=connection_string,
    )

    logger.info(f"Saving dataset to {uri}")
    import xarray as xr_mod
    if isinstance(dataset, xr_mod.Dataset):
        from oceanstream.echodata.utils.encoding import fix_chunking
        dataset = fix_chunking(dataset)
    if is_local_storage():
        import dask

        with dask.config.set(scheduler="synchronous"):
            dataset.to_zarr(uri, mode="w")
    else:
        dataset.to_zarr(uri, storage_options=storage_opts, mode="w")

    return uri


def open_echodata_from_azure(
    campaign_id: str,
    filename: str,
    stage: str = "converted",
    container: Optional[str] = None,
    connection_string: str | None = None,
) -> "EchoData":
    """Open EchoData from Azure Blob Storage.
    
    Args:
        campaign_id: Campaign identifier
        filename: Base filename
        stage: Processing stage
        container: Azure container
        
    Returns:
        EchoData object
    """
    try:
        import echopype as ep
    except ImportError as e:
        raise ImportError("echopype required to open EchoData") from e
    
    path = build_echodata_path(campaign_id, filename, stage=stage)
    uri = get_zarr_store_uri(path, container, connection_string=connection_string)

    logger.info(f"Opening EchoData from Azure: {uri}")
    return ep.open_converted(uri)


def open_sv_from_azure(
    campaign_id: str | None = None,
    filename: str | None = None,
    container: Optional[str] = None,
    chunks: Optional[dict] = None,
    connection_string: str | None = None,
    *,
    zarr_path: str | None = None,
) -> "xr.Dataset":
    """Open Sv dataset from Azure Blob Storage.

    Can be called in two ways:
        # Structured (campaign-based):
        open_sv_from_azure(campaign_id="HB2302", filename="file1")

        # Direct path:
        open_sv_from_azure(zarr_path="HB2302/file1_Sv.zarr", container="processed")

    Args:
        campaign_id: Campaign identifier (used with *filename*)
        filename: Base filename (used with *campaign_id*)
        container: Azure container (default: from credentials)
        chunks: Dask chunking for lazy loading
        zarr_path: Direct path to the zarr store inside the container.
            When provided, *campaign_id* and *filename* are ignored.

    Returns:
        xarray Dataset with Sv data
    """
    import xarray as xr

    if zarr_path is not None:
        path = zarr_path
    elif campaign_id is not None and filename is not None:
        path = build_echodata_path(campaign_id, f"{filename}_Sv", stage="calibrated")
    else:
        raise ValueError("Provide either zarr_path or both campaign_id and filename.")

    if is_local_storage():
        full_path = str(_local_resolve(path, container))
        open_kw: dict = {}
    else:
        conn_str, default_container = get_azure_credentials(connection_string)
        container = container or default_container
        full_path = f"abfs://{container}/{path}"
        open_kw = {"storage_options": {"connection_string": conn_str}}

    logger.info(f"Opening Sv from {full_path}")

    if chunks:
        open_kw["chunks"] = chunks

    ds = xr.open_zarr(full_path, **open_kw)
    if not ds.data_vars:
        # Zarr v3 stores lack consolidated metadata — retry without it
        ds = xr.open_zarr(full_path, consolidated=False, **open_kw)

    # Masked-Sv and pruned-view stores come back as the Sv they stand for.
    from oceanstream.echodata.products import resolve_product

    return resolve_product(
        ds,
        lambda p, c: open_sv_from_azure(
            zarr_path=p, container=c or container, chunks=chunks,
            connection_string=connection_string,
        ),
    )


def list_campaign_data(
    campaign_id: str,
    stage: Optional[str] = None,
    container: Optional[str] = None,
    connection_string: str | None = None,
) -> list[str]:
    """List all zarr stores for a campaign.
    
    Args:
        campaign_id: Campaign identifier
        stage: Filter by stage (converted, calibrated, products)
        container: Azure container
        
    Returns:
        List of zarr store paths
    """
    fs = get_azure_filesystem(connection_string)
    if not container:
        if is_local_storage():
            container = os.environ.get("AZURE_CONTAINER_NAME", "oceanstream-data")
        else:
            _, container = get_azure_credentials(connection_string)

    base_path = f"{container}/{campaign_id}"
    if stage:
        base_path = f"{base_path}/{stage}"
    
    def find_zarr_stores(path: str) -> list[str]:
        """Recursively find .zarr stores."""
        stores = []
        try:
            items = fs.ls(path, detail=False)
            for item in items:
                if item.endswith(".zarr"):
                    stores.append(item)
                elif fs.isdir(item):
                    # Recurse into subdirectories
                    stores.extend(find_zarr_stores(item))
        except FileNotFoundError:
            pass
        return stores
    
    return find_zarr_stores(base_path)


# Convenience function to check Azure availability
def is_azure_configured() -> bool:
    """Check if Azure storage is configured and accessible.
    
    Returns:
        True if Azure credentials are available
    """
    try:
        get_azure_credentials()
        return True
    except ValueError:
        return False


def ensure_container_exists(
    container_name: str,
    connection_string: str | None = None,
    public_access: str | None = None,
) -> None:
    """Create the Azure Blob container if it does not already exist.

    In local mode, creates the container's folder under the local root.
    """
    if is_local_storage():
        dest = _get_local_root() / container_name
        dest.mkdir(parents=True, exist_ok=True)
        logger.info("Local output directory: %s", dest)
        return

    from azure.storage.blob import BlobServiceClient

    conn_str = (
        connection_string
        or os.environ.get("AZURE_STORAGE_CONNECTION_STRING")
        or os.environ.get("AZURE_CONNECTION_STRING")
    )
    if not conn_str:
        conn_str, _ = get_azure_credentials()

    client = BlobServiceClient.from_connection_string(conn_str)
    container_client = client.get_container_client(container_name)
    if not container_client.exists():
        logger.info("Creating container '%s'", container_name)
        container_client.create_container(public_access=public_access)
    else:
        logger.debug("Container '%s' already exists", container_name)


def generate_container_name(cruise_id: str) -> str:
    """Generate a unique Azure-safe container name from a cruise id."""
    import re
    import uuid
    from datetime import datetime as _dt

    date_str = _dt.now().strftime("%Y%m%d")
    unique_id = uuid.uuid4().hex[:8]
    raw_name = f"{cruise_id}{date_str}{unique_id}".lower()
    sanitized = re.sub(r"[^a-z0-9-]", "", raw_name)
    return sanitized[:63]


def save_dataset_to_netcdf(
    ds: "xr.Dataset",
    *,
    container_name: str,
    ds_path: str = "data.nc",
    base_local_temp_path: str = "/tmp/oceanstream/netcdfdata",
    is_temp_dir: bool = True,
    compression_level: int = 5,
    connection_string: str | None = None,
) -> tuple[Path, int]:
    """Write dataset to NetCDF locally and upload to Azure Blob.

    Returns ``(local_path, netcdf_size_bytes)``.
    """
    import gc as _gc

    local_path = Path(base_local_temp_path).expanduser() / container_name / ds_path
    local_path.parent.mkdir(parents=True, exist_ok=True)

    encoding = _netcdf_encoding(ds, compression_level)
    ds.to_netcdf(local_path, engine="netcdf4", format="NETCDF4", encoding=encoding, compute=True)
    nc_size = local_path.stat().st_size

    upload_file_to_blob(str(local_path), ds_path, container_name, connection_string=connection_string)

    try:
        ds.close()
    except AttributeError:
        pass
    del ds
    _gc.collect()

    logger.info("Saved and uploaded NetCDF: %s (%d bytes)", local_path, nc_size)
    return local_path, nc_size


def zip_and_save_netcdf_files(
    file_paths: list[str | Path],
    zip_name: str,
    container_name: str,
    *,
    tmp_dir: str | None = None,
    connection_string: str | None = None,
) -> None:
    """Zip a list of NetCDF files and upload the archive to Azure Blob."""
    import shutil
    import tempfile
    import zipfile

    if tmp_dir is not None:
        if os.path.exists(tmp_dir):
            shutil.rmtree(tmp_dir)
        os.makedirs(tmp_dir, exist_ok=True)
    else:
        tmp_dir = tempfile.mkdtemp()

    zip_path = Path(tmp_dir) / "archive.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for p in file_paths:
            archive.write(p, arcname=Path(p).name)

    upload_file_to_blob(str(zip_path), zip_name, container_name, connection_string=connection_string)
    logger.info("Uploaded archive %s to %s", zip_name, container_name)


def list_zarr_files(
    container_name: str,
    *,
    cruise_id: str | None = None,
    file_names: list[str] | None = None,
    connection_string: str | None = None,
) -> list[Path]:
    """List zarr stores in a container, optionally filtered by cruise / filenames."""
    fs = get_azure_filesystem(connection_string)

    path = container_name
    if cruise_id is not None:
        path = f"{container_name}/{cruise_id}"

    if file_names is not None and cruise_id is not None:
        return [Path(f"{path}/{fn}.zarr") for fn in file_names]

    results: list[Path] = []

    def _walk(p: str) -> None:
        for blob in fs.ls(p, detail=True):
            if blob["type"] == "directory" and not blob["name"].endswith(".zarr"):
                _walk(blob["name"])
            elif blob["name"].endswith(".zarr"):
                results.append(Path(blob["name"]))

    _walk(path)
    return results


def upload_file_to_blob(
    local_path: str,
    blob_path: str,
    container_name: str,
    connection_string: str | None = None,
) -> None:
    """Upload a local file to Azure Blob Storage.

    In local mode, copies it to ``{root}/{container_name}/{blob_path}``.
    """
    if is_local_storage():
        dest = _local_resolve(blob_path, container_name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(local_path, dest)
        logger.info("Copied %s to %s", Path(local_path).name, dest)
        return

    from azure.storage.blob import BlobServiceClient

    conn_str = (
        connection_string
        or os.environ.get("AZURE_STORAGE_CONNECTION_STRING")
        or os.environ.get("AZURE_CONNECTION_STRING")
    )
    if not conn_str:
        conn_str, _ = get_azure_credentials()

    client = BlobServiceClient.from_connection_string(conn_str)
    container_client = client.get_container_client(container_name)
    with open(local_path, "rb") as data:
        container_client.upload_blob(name=blob_path, data=data, overwrite=True)


# ── Internal helpers ────────────────────────────────────────────────


class _LocalListFS:
    """The part of the fsspec filesystem interface the listing helpers use, on a local root.

    ``get_azure_filesystem()`` returns it in local mode, so ``list_zarr_files``
    and ``list_campaign_data`` work without adlfs. Paths are relative to the root.
    """

    def __init__(self, root: Path) -> None:
        self._root = root

    def ls(self, path: str, detail: bool = False) -> list:
        local = self._root / path
        if not local.exists():
            return []
        items = []
        for p in sorted(local.iterdir()):
            rel = str(p.relative_to(self._root))
            if detail:
                items.append({
                    "name": rel,
                    "type": "directory" if p.is_dir() else "file",
                    "size": p.stat().st_size if p.is_file() else 0,
                })
            else:
                items.append(rel)
        return items

    def isdir(self, path: str) -> bool:
        return (self._root / path).is_dir()

    def get_mapper(self, path: str):
        """The local path, which xarray's ``to_zarr`` accepts."""
        return str(self._root / path)


def _netcdf_encoding(ds: "xr.Dataset", compression_level: int = 5) -> dict:
    """Build per-variable NetCDF4 encoding with zlib compression."""
    encoding = {}
    for var in ds.data_vars:
        enc: dict = {"zlib": True, "complevel": compression_level}
        dtype = ds[var].dtype
        if dtype.kind == "f":
            enc["dtype"] = "float32"
        encoding[var] = enc
    return encoding
