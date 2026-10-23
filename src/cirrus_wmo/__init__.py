"""cirrus_wmo: resolve the WMO abbreviated heading for a weather dataset.

Given a weather dataset in an icechunk / zarr store (MRMS, RTMA/URMA,
GFS/GEFS/AQM, HRRR, or NEXRAD radar), cirrus_wmo reports the WMO abbreviated
heading (``TTAAII CCCC YYGGgg``) the product would be disseminated under, or an
explicit :class:`~cirrus_wmo.wmo_header.Unresolved` with the precise reason it
would not be. Every ``TTAAII``/``CCCC`` traces to an authoritative pinned
record; only ``YYGGgg`` is derived from the data. See the README for the full
design ("accurate or nothing").

Public API
----------

High level (resolve a whole store)::

    from cirrus_wmo import resolve_store, StoreResult
    results = resolve_store(local="/path/to/store.icechunk")

Registry loading::

    from cirrus_wmo import load_registry               # build/open a local db
    from cirrus_wmo import load_registry_from_s3        # fetch a prebuilt db from S3

Low-level resolution and result types::

    from cirrus_wmo import (
        Registry, WMOHeader, Unresolved,
        resolve, resolve_by_grib_identity, resolve_radar,
    )

The pygeoapi OGC API - Features provider is referenced by its dotted path in a
pygeoapi config and does not need to be imported here::

    name: cirrus_wmo.pygeoapi_provider.provider.WMOHeaderProvider

Heavy, store-reading dependencies (icechunk/xarray/zarr/numpy) are only needed
to open a store; install them with the ``store`` extra. The resolver types and
registry layer import without them.
"""

from __future__ import annotations

__version__ = "0.2.0"

from .wmo_header import (
    Registry,
    Unresolved,
    WMOHeader,
    load_registry,
    resolve,
    resolve_by_grib_identity,
    resolve_radar,
)
from .resolve_store import StoreResult, resolve_store
from .registry_source import load_registry_from_s3, set_credentials_provider

__all__ = [
    "__version__",
    # whole-store resolution
    "resolve_store",
    "StoreResult",
    # registry loading
    "load_registry",
    "load_registry_from_s3",
    "set_credentials_provider",
    # low-level resolution + result types
    "Registry",
    "WMOHeader",
    "Unresolved",
    "resolve",
    "resolve_by_grib_identity",
    "resolve_radar",
]
