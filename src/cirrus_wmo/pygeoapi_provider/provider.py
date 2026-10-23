"""pygeoapi provider: WMO abbreviated headings for an icechunk store.

An OGC API - Features provider that resolves the products in an icechunk /
zarr store to their WMO abbreviated headings using the cirrus_wmo resolver, and
serves them as features. Each feature is one resolved-or-unresolved product
occurrence (see :mod:`resolve_store.StoreResult` for the field set).

Features have no geometry: a WMO heading identifies a dissemination bulletin,
not a point/polygon on the map, so ``geometry`` is always ``null``. The provider
is read-only (``query`` + ``get`` + ``get_fields``), mirroring the stock
pygeoapi feature-provider contract.

Config (a pygeoapi resource ``providers:`` entry)::

    providers:
      - type: feature
        name: cirrus_wmo.pygeoapi_provider.provider.WMOHeaderProvider
        data: s3://wsupviewer-eks-transfer/edr-api/mrms_v12p2/2025-09/mrms_v12p2-conus_lambert-2025-09.ic
        id_field: id
        title_field: heading
        options:
          # any of these may be set; sensible defaults otherwise
          local: /efs/cirrus_test_data/KTLX_165_0.5_icechunk  # overrides data
          region: us-east-1
          branch: main
          source: ncep-hrrr-awips     # force model source for CF-encoded GRIB2
          domain: conus               # override domain inference
          all_times: false
          all_levels: false
          cache_ttl_seconds: 300      # resolve-result cache per store

``data`` is the store location. An ``s3://bucket/prefix`` URL is split into
bucket + prefix; anything else is treated as a local filesystem icechunk path
(equivalently, set ``options.local``). The registry is loaded once per worker
and shared across requests.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Optional

from pygeoapi.provider.base import (
    BaseProvider,
    ProviderItemNotFoundError,
    ProviderQueryError,
)

LOGGER = logging.getLogger(__name__)

# The resolver modules (resolve_store, wmo_header) live in the parent
# cirrus_wmo package and are imported relatively; no sys.path manipulation is
# needed now that cirrus_wmo is an installed package.


# Field catalogue advertised to pygeoapi (OGC API queryables / schema).
_FIELD_DEFS = {
    "resolved":    {"type": "boolean", "title": "Resolved"},
    "heading":     {"type": "string", "title": "WMO heading"},
    "ttaaii":      {"type": "string", "title": "TTAAII"},
    "cccc":        {"type": "string", "title": "CCCC"},
    "yygggg":      {"type": "string", "title": "YYGGgg (day/hour/minute)"},
    "product":     {"type": "string", "title": "Product"},
    "description": {"type": "string", "title": "Description"},
    "domain":      {"type": "string", "title": "Domain"},
    "grid":        {"type": "string", "title": "Grid"},
    "level":       {"type": "number", "title": "Level"},
    "level_units": {"type": "string", "title": "Level units"},
    "lead_hours":  {"type": "number", "title": "Lead time (hours)"},
    "valid_time":  {"type": "string", "title": "Valid time (UTC)"},
    "match":       {"type": "string", "title": "Match quality"},
    "caveat":      {"type": "string", "title": "Caveat"},
    "source_id":   {"type": "string", "title": "Authority source"},
    "source_ref":  {"type": "string", "title": "Source reference"},
    "cccc_status": {"type": "string", "title": "CCCC status"},
    "group":       {"type": "string", "title": "Store group"},
}

# One shared registry per worker process (building/loading it is expensive and
# the result is immutable), guarded for first-use initialization.
_registry = None
_registry_lock = threading.Lock()


def _get_registry():
    global _registry
    if _registry is None:
        with _registry_lock:
            if _registry is None:
                from .. import wmo_header
                _registry = wmo_header.load_registry()
    return _registry


def _parse_data_location(data: str):
    """Return (bucket, prefix, local) from a ``data`` string.

    ``s3://bucket/prefix`` -> (bucket, prefix, None); anything else is a local
    icechunk path -> (None, None, path).
    """
    if data and data.startswith("s3://"):
        rest = data[len("s3://"):]
        bucket, _, prefix = rest.partition("/")
        return bucket, prefix, None
    return None, None, data


class WMOHeaderProvider(BaseProvider):
    """Resolve an icechunk store's products to WMO headings as features."""

    def __init__(self, provider_def):
        super().__init__(provider_def)

        opts = provider_def.get("options") or {}
        bucket, prefix, local_from_data = _parse_data_location(self.data)

        # options.local wins over a local path given in data; both are "local".
        self.local = opts.get("local", local_from_data)
        self.bucket = opts.get("bucket", bucket)
        self.prefix = opts.get("prefix", prefix)
        self.region = opts.get("region", "us-east-1")
        self.branch = opts.get("branch", "main")
        self.source = opts.get("source")
        self.domain = opts.get("domain")
        self.all_times = bool(opts.get("all_times", False))
        self.all_levels = bool(opts.get("all_levels", False))
        self.cache_ttl = int(opts.get("cache_ttl_seconds", 300))

        self._cache_lock = threading.Lock()
        self._cache_results: Optional[list] = None
        self._cache_ts = 0.0

        LOGGER.info(
            "[WMOHeader] init: %s (region=%s branch=%s source=%s ttl=%ds)",
            self.local or f"s3://{self.bucket}/{self.prefix}",
            self.region, self.branch, self.source, self.cache_ttl,
        )

    # ------------------------------------------------------------------
    # BaseProvider interface
    # ------------------------------------------------------------------

    def get_fields(self) -> dict:
        if not self._fields:
            self._fields = _FIELD_DEFS
        return self._fields

    def query(self, offset=0, limit=10, resulttype="results", bbox=[],
              datetime_=None, properties=[], sortby=[], select_properties=[],
              skip_geometry=False, q=None, **kwargs) -> dict:
        try:
            results = self._resolved_results()
        except Exception as exc:  # pragma: no cover - surfaced as a provider error
            LOGGER.error("[WMOHeader] resolve failed: %s", exc)
            raise ProviderQueryError(str(exc))

        features = [self._to_feature(r) for r in results]

        # Attribute (property) filter: equality on any advertised field.
        if properties:
            features = [
                f for f in features
                if all(str(f["properties"].get(k)) == str(v) for k, v in properties)
            ]

        # Free-text search over heading/product/description.
        if q:
            needle = q.lower()
            features = [
                f for f in features
                if any(f["properties"].get(k) is not None
                       and needle in str(f["properties"][k]).lower()
                       for k in ("heading", "product", "description"))
            ]

        if sortby:
            for s in reversed(sortby):
                prop = s.get("property")
                reverse = s.get("order", "+") == "-"
                features.sort(
                    key=lambda f: (f["properties"].get(prop) is None,
                                   str(f["properties"].get(prop))),
                    reverse=reverse,
                )

        number_matched = len(features)

        if resulttype == "hits":
            return {"type": "FeatureCollection", "features": [],
                    "numberMatched": number_matched, "numberReturned": 0}

        page = features[offset: offset + limit]

        active = set(select_properties) | set(self.properties or [])
        if active:
            for f in page:
                f["properties"] = {k: v for k, v in f["properties"].items()
                                   if k in active}
        if skip_geometry:
            for f in page:
                f["geometry"] = None

        return {
            "type": "FeatureCollection",
            "features": page,
            "numberMatched": number_matched,
            "numberReturned": len(page),
        }

    def get(self, identifier, **kwargs) -> dict:
        try:
            results = self._resolved_results()
        except Exception as exc:  # pragma: no cover
            raise ProviderQueryError(str(exc))
        for r in results:
            if r["id"] == identifier:
                return self._to_feature(r)
        raise ProviderItemNotFoundError(f"item {identifier} not found")

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _resolved_results(self) -> list:
        """Resolve the store (cached per worker for ``cache_ttl`` seconds)."""
        now = time.time()
        with self._cache_lock:
            fresh = (self._cache_results is not None
                     and now - self._cache_ts < self.cache_ttl)
            if fresh:
                return self._cache_results

        # Fetch the resolve_store *module* (not the function): the parent
        # package re-exports the resolve_store function under the same name, so a
        # plain `from .. import resolve_store` / `import ... as` would bind the
        # function and shadow the module. importlib pulls the module from
        # sys.modules directly, bypassing the shadowed attribute, and keeps it
        # monkeypatchable in tests.
        import importlib
        resolve_store = importlib.import_module("cirrus_wmo.resolve_store")

        # The provider's data location (parsed into self.bucket/self.prefix or
        # self.local at init) is passed through as-is; resolve_store validates
        # that exactly one store source is present.
        results = resolve_store.resolve_store(
            bucket=self.bucket,
            prefix=self.prefix,
            local=self.local,
            region=self.region,
            branch=self.branch,
            domain=self.domain,
            source=self.source,
            all_times=self.all_times,
            all_levels=self.all_levels,
            registry=_get_registry(),
        )
        dicts = [r.as_dict() for r in results]
        with self._cache_lock:
            self._cache_results = dicts
            self._cache_ts = time.time()
        return dicts

    @staticmethod
    def _to_feature(result: dict) -> dict:
        """Shape one result dict into a geometryless GeoJSON Feature."""
        props = {k: v for k, v in result.items() if k != "id"}
        return {
            "type": "Feature",
            "id": result["id"],
            "geometry": None,
            "properties": props,
        }
