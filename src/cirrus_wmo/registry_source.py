"""Load the WMO-header registry from S3 (cached once per process).

The built registry database (``registry.db``, ~68 MB) is not vendored into the
repo; it lives in S3 and is fetched on first use to a local cache file, which is
then handed to :func:`wmo_header.load_registry` with ``auto_build=False`` (so a
missing/garbled download fails loudly rather than silently triggering a network
rebuild).

Defaults (overridable by environment variable):

* ``CIRRUS_WMO_REGISTRY_S3``  — full ``s3://bucket/key`` of the registry db
  (default ``s3://edr-api-data/cirrus_wmo/registry.db``);
* ``CIRRUS_WMO_REGISTRY_CACHE`` — local cache path for the db file; it must be
  named ``registry.db`` because :func:`wmo_header.load_registry` looks for that
  filename in the directory it is given (default
  ``<tmpdir>/cirrus_wmo_registry/registry.db``);
* ``CIRRUS_WMO_REGISTRY_REGION`` — bucket region (default ``us-east-1``).

A single download is shared across threads via a module lock; subsequent calls
return the already-loaded :class:`wmo_header.Registry`.

Credentials: by default the loader uses the ambient boto3 session (an instance
role on EC2 / EKS, a shared profile, or env vars on a dev box), so it works
standalone with no configuration. A host that resolves credentials differently
(e.g. cirrus-api's ``credential_manager``) can inject them by registering a
provider via :func:`set_credentials_provider`; the registered callable returns a
mapping of boto3 ``client`` kwargs (``aws_access_key_id`` etc.) and is preferred
over the ambient session when present.
"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Callable, Optional

from . import wmo_header

LOGGER = logging.getLogger(__name__)

DEFAULT_REGISTRY_S3 = "s3://edr-api-data/cirrus_wmo/registry.db"
DEFAULT_REGION = "us-east-1"

_lock = threading.Lock()
_registry: Optional["wmo_header.Registry"] = None
_cached_db_path: Optional[Path] = None

# Optional host-supplied credential provider. When set, it is called with the
# target region and must return a dict of boto3 ``client("s3", **kwargs)``
# keyword arguments (e.g. ``aws_access_key_id``/``aws_secret_access_key``/
# ``aws_session_token``/``region_name``). Left unset, the loader uses the ambient
# boto3 default credential chain. This is how a host like cirrus-api injects its
# own credential_manager without the library depending on it.
CredentialsProvider = Callable[[str], dict]
_credentials_provider: Optional[CredentialsProvider] = None


def set_credentials_provider(provider: Optional[CredentialsProvider]) -> None:
    """Register (or clear with ``None``) a boto3 S3 credential-kwargs provider.

    ``provider(region)`` returns a mapping passed straight to
    ``boto3.client("s3", **mapping)``. Use this to plug a host's credential
    source into the registry loader; without it, ambient boto3 credentials are
    used.
    """
    global _credentials_provider
    _credentials_provider = provider


def _registry_s3_uri() -> str:
    return os.environ.get("CIRRUS_WMO_REGISTRY_S3", DEFAULT_REGISTRY_S3)


def _registry_region() -> str:
    return os.environ.get("CIRRUS_WMO_REGISTRY_REGION", DEFAULT_REGION)


def _cache_path() -> Path:
    # Must be a file named 'registry.db' in its own directory: load_registry is
    # given the directory and reads '<dir>/registry.db'.
    override = os.environ.get("CIRRUS_WMO_REGISTRY_CACHE")
    if override:
        return Path(override)
    return Path(tempfile.gettempdir()) / "cirrus_wmo_registry" / "registry.db"


def _parse_s3_uri(uri: str) -> tuple[str, str]:
    if not uri.startswith("s3://"):
        raise ValueError(f"not an s3:// URI: {uri!r}")
    bucket, _, key = uri[len("s3://"):].partition("/")
    if not bucket or not key:
        raise ValueError(f"s3 URI must be s3://bucket/key, got {uri!r}")
    return bucket, key


def _s3_client(region: str):
    """Build a boto3 S3 client.

    If a host registered a credential provider via
    :func:`set_credentials_provider`, its kwargs are used; otherwise the ambient
    boto3 default credential chain (instance role / shared profile / env creds)
    is used.
    """
    import boto3

    if _credentials_provider is not None:
        try:
            kwargs = _credentials_provider(region)
            return boto3.client("s3", **kwargs)
        except Exception as exc:  # noqa: BLE001 - any failure -> ambient creds
            LOGGER.info(
                "cirrus_wmo registry: credential provider failed (%s); "
                "using ambient boto3 credentials", exc,
            )
    return boto3.client("s3", region_name=region)


def ensure_registry_db(force: bool = False) -> Path:
    """Download the registry db from S3 to the local cache if needed.

    Returns the local cache path. A non-empty existing cache file is reused
    unless ``force`` is set. Raises on download failure (never silently
    continues with a missing registry).
    """
    global _cached_db_path
    cache = _cache_path()

    with _lock:
        if (not force and _cached_db_path is not None
                and _cached_db_path.exists() and _cached_db_path.stat().st_size > 0):
            return _cached_db_path
        if (not force and cache.exists() and cache.stat().st_size > 0):
            _cached_db_path = cache
            return cache

        uri = _registry_s3_uri()
        bucket, key = _parse_s3_uri(uri)
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(cache.suffix + ".part")

        LOGGER.info("cirrus_wmo registry: downloading %s -> %s", uri, cache)
        client = _s3_client(_registry_region())
        client.download_file(bucket, key, str(tmp))
        if tmp.stat().st_size == 0:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"downloaded registry db is empty: {uri}")
        os.replace(tmp, cache)  # atomic swap into place
        _cached_db_path = cache
        LOGGER.info("cirrus_wmo registry: cached %s (%d bytes)",
                    cache, cache.stat().st_size)
        return cache


def load_registry_from_s3(force: bool = False) -> "wmo_header.Registry":
    """Return the :class:`wmo_header.Registry`, loading it once per process.

    Fetches ``registry.db`` from S3 (cached), then loads it with
    ``auto_build=False``. Thread-safe; the heavy work happens once.
    """
    global _registry
    if _registry is not None and not force:
        return _registry

    db_path = ensure_registry_db(force=force)

    with _lock:
        if _registry is not None and not force:
            return _registry
        # load_registry expects the directory containing registry.db.
        registry = wmo_header.load_registry(db_path.parent, auto_build=False)
        _registry = registry
        return registry
