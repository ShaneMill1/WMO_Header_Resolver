"""Hermetic tests for the pygeoapi WMOHeaderProvider.

These avoid two heavy dependencies so the suite stays offline and fast:

* **pygeoapi** is not installed in CI, so a minimal ``pygeoapi.provider.base``
  stub (BaseProvider + the two exceptions the provider raises) is injected into
  ``sys.modules`` before importing the provider. The provider only uses
  BaseProvider for attribute plumbing (``self.data``/``options``/``properties``/
  ``_fields``) and the two exception types, so the stub is faithful to what it
  relies on.
* **icechunk / a real store** is never opened: ``resolve_store.resolve_store`` is
  monkeypatched to return a fixed set of ``StoreResult`` rows, so the test
  exercises the provider's own logic (feature shaping, filtering, paging,
  get-by-id) rather than the resolver (covered by test_resolver.py).
"""

import sys
import types

import pytest


# --- minimal pygeoapi.provider.base stub ----------------------------------

def _install_pygeoapi_stub():
    if "pygeoapi.provider.base" in sys.modules:
        return

    base = types.ModuleType("pygeoapi.provider.base")

    class BaseProvider:
        def __init__(self, provider_def):
            self.name = provider_def["name"]
            self.type = provider_def["type"]
            self.data = provider_def["data"]
            self.options = provider_def.get("options")
            self.id_field = provider_def.get("id_field")
            self.title_field = provider_def.get("title_field")
            self.properties = provider_def.get("properties", [])
            self._fields = {}

    class ProviderGenericError(Exception):
        pass

    class ProviderQueryError(ProviderGenericError):
        pass

    class ProviderItemNotFoundError(ProviderGenericError):
        pass

    base.BaseProvider = BaseProvider
    base.ProviderQueryError = ProviderQueryError
    base.ProviderItemNotFoundError = ProviderItemNotFoundError

    pkg = types.ModuleType("pygeoapi")
    provider_pkg = types.ModuleType("pygeoapi.provider")
    sys.modules.setdefault("pygeoapi", pkg)
    sys.modules.setdefault("pygeoapi.provider", provider_pkg)
    sys.modules["pygeoapi.provider.base"] = base


_install_pygeoapi_stub()

import importlib  # noqa: E402

# The cirrus_wmo package re-exports the resolve_store *function* under the same
# name as the resolve_store *module*, so `from cirrus_wmo import resolve_store`
# would bind the function. Pull the module from sys.modules via importlib so the
# provider and this test monkeypatch the same module object.
resolve_store = importlib.import_module("cirrus_wmo.resolve_store")  # noqa: E402
from cirrus_wmo.resolve_store import StoreResult  # noqa: E402

# The provider lives under the cirrus_wmo package as the pygeoapi_provider
# subpackage (its dotted config path is
# cirrus_wmo.pygeoapi_provider.provider.WMOHeaderProvider).
from cirrus_wmo.pygeoapi_provider.provider import WMOHeaderProvider  # noqa: E402


SAMPLE = [
    StoreResult(
        id="store::g1::MRMS::YAUP06 KWNR 301800", resolved=True,
        product="MultiSensor_QPE_24H_Pass2", group="/1/precip",
        heading="YAUP06 KWNR 301800", ttaaii="YAUP06", cccc="KWNR",
        yygggg="301800", description="24h QPE", domain="CONUS", match="exact",
        source_id="nws-mrms-sbn", source_ref="MRMS-v12.2-supp", cccc_status="national",
    ),
    StoreResult(
        id="store::g2::HGT::YHPY99 KWBC 110000", resolved=True,
        product="HGT", group="/HGT", heading="YHPY99 KWBC 110000",
        ttaaii="YHPY99", cccc="KWBC", yygggg="110000", description="HGT 1000 mb",
        match="parameter", caveat="parameter-level header: …", source_id="ncep-gfs-awips",
    ),
    StoreResult(
        id="store::g3::CEIL::unresolved", resolved=False, product="CEIL",
        group="/CEIL", reasons=["no NWS record assigns it a header"],
    ),
]


@pytest.fixture
def provider(monkeypatch):
    def fake_resolve_store(**kwargs):
        fake_resolve_store.calls.append(kwargs)
        return list(SAMPLE)
    fake_resolve_store.calls = []
    monkeypatch.setattr(resolve_store, "resolve_store", fake_resolve_store)

    p = WMOHeaderProvider({
        "name": "cirrus_wmo.pygeoapi_provider.provider.WMOHeaderProvider",
        "type": "feature",
        "data": "s3://my-bucket/edr-api/mrms/foo.ic",
        "id_field": "id",
        "title_field": "heading",
        "options": {"cache_ttl_seconds": 0},  # disable caching for the test
    })
    p._fake = fake_resolve_store
    return p


def test_data_location_parsed_to_bucket_prefix(provider):
    assert provider.bucket == "my-bucket"
    assert provider.prefix == "edr-api/mrms/foo.ic"
    assert provider.local is None


def test_local_data_is_treated_as_filesystem_path():
    _install_pygeoapi_stub()
    p = WMOHeaderProvider({
        "name": "x", "type": "feature",
        "data": "/efs/cirrus_test_data/KTLX_165_0.5_icechunk",
    })
    assert p.local == "/efs/cirrus_test_data/KTLX_165_0.5_icechunk"
    assert p.bucket is None and p.prefix is None


def test_get_fields_advertises_schema(provider):
    fields = provider.get_fields()
    assert "heading" in fields and fields["heading"]["type"] == "string"
    assert fields["resolved"]["type"] == "boolean"
    assert fields["level"]["type"] == "number"


def test_query_returns_feature_collection(provider):
    fc = provider.query()
    assert fc["type"] == "FeatureCollection"
    assert fc["numberMatched"] == 3
    assert fc["numberReturned"] == 3
    f0 = fc["features"][0]
    assert f0["type"] == "Feature"
    assert f0["geometry"] is None          # headings are not geometric features
    assert f0["id"] == SAMPLE[0].id
    assert f0["properties"]["heading"] == "YAUP06 KWNR 301800"
    assert f0["properties"]["ttaaii"] == "YAUP06"
    assert "id" not in f0["properties"]    # id promoted to the feature, not a prop


def test_query_hits_returns_count_only(provider):
    fc = provider.query(resulttype="hits")
    assert fc["numberMatched"] == 3
    assert fc["features"] == []
    assert fc["numberReturned"] == 0


def test_query_paging(provider):
    fc = provider.query(offset=1, limit=1)
    assert fc["numberMatched"] == 3
    assert fc["numberReturned"] == 1
    assert fc["features"][0]["id"] == SAMPLE[1].id


def test_query_property_filter(provider):
    fc = provider.query(properties=[("resolved", True)])
    assert fc["numberMatched"] == 2
    assert all(f["properties"]["resolved"] for f in fc["features"])

    fc = provider.query(properties=[("cccc", "KWBC")])
    assert fc["numberMatched"] == 1
    assert fc["features"][0]["properties"]["product"] == "HGT"


def test_query_free_text_search(provider):
    fc = provider.query(q="qpe")
    assert fc["numberMatched"] == 1
    assert fc["features"][0]["properties"]["product"] == "MultiSensor_QPE_24H_Pass2"


def test_query_free_text_does_not_match_unresolved_none(provider):
    # Unresolved rows have heading=None; a search for "none" must not match them
    # via str(None) == "none".
    fc = provider.query(q="none")
    assert fc["numberMatched"] == 0


def test_query_select_properties(provider):
    fc = provider.query(select_properties=["heading"])
    props = fc["features"][0]["properties"]
    assert set(props.keys()) == {"heading"}


def test_query_sortby(provider):
    fc = provider.query(sortby=[{"property": "product", "order": "+"}])
    products = [f["properties"]["product"] for f in fc["features"]]
    assert products == sorted(products)


def test_get_by_id(provider):
    f = provider.get(SAMPLE[1].id)
    assert f["id"] == SAMPLE[1].id
    assert f["properties"]["match"] == "parameter"
    assert f["properties"]["caveat"].startswith("parameter-level")


def test_get_missing_raises_not_found(provider):
    from pygeoapi.provider.base import ProviderItemNotFoundError
    with pytest.raises(ProviderItemNotFoundError):
        provider.get("does-not-exist")


def test_resolve_called_with_configured_location(provider):
    provider.query()
    assert provider._fake.calls, "resolve_store should have been invoked"
    call = provider._fake.calls[-1]
    assert call["bucket"] == "my-bucket"
    assert call["prefix"] == "edr-api/mrms/foo.ic"
    assert call["local"] is None


def test_query_failure_wrapped_as_provider_error(provider, monkeypatch):
    from pygeoapi.provider.base import ProviderQueryError

    def boom(**kwargs):
        raise RuntimeError("store blew up")
    monkeypatch.setattr(resolve_store, "resolve_store", boom)

    with pytest.raises(ProviderQueryError):
        provider.query()
