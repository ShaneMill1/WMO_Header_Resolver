"""Resolve every product in an icechunk store to structured results.

This is the library form of what ``read_icechunk.py`` does at the command line:
open a store, detect its type (GRIB2-array / CF-encoded GRIB2 / NEXRAD radar),
fan out over its products, and resolve each against the registry. Where
``read_icechunk.py`` *prints* a report, this module *returns* a list of plain
dicts, so other front-ends (the pygeoapi provider, tests, notebooks) can consume
the same resolution without reimplementing the routing.

Each result dict is one resolved-or-unresolved product occurrence::

    {
      "id":          "<stable id>",          # store + group + level + time
      "resolved":    True | False,
      "heading":     "YAUP06 KWNR 301800",   # None when unresolved
      "ttaaii":      "YAUP06",               # None when unresolved
      "cccc":        "KWNR",                 # None when unresolved
      "yygggg":      "301800",               # None when unresolved
      "product":     "MultiSensor_QPE_24H_Pass2",
      "description": "...",
      "domain":      "CONUS" | None,
      "grid":        "..."    | None,
      "level":       <value>  | None,
      "level_units": "m"      | None,
      "lead_hours":  <float>  | None,
      "valid_time":  "2025-09-30T18:00:00Z" | None,
      "match":       "exact" | "parameter" | None,
      "caveat":      "..." | None,           # parameter-level note
      "source_id":   "nws-mrms-sbn" | None,
      "source_ref":  "MRMS-v12.2-supp" | None,
      "cccc_status": "wfo"|"national"|"unlisted"|"no-directory" | None,
      "group":       "/1/precipitation_accumulation_24_hour",
      "reasons":     [ ... ],                # populated when unresolved
    }

The resolution semantics (accurate-or-nothing, parameter-level caveats, radar
Level II / non-disseminated handling) are entirely in :mod:`wmo_header`; this
module only orchestrates the fan-out and shapes the output.
"""

from __future__ import annotations

import warnings
from dataclasses import asdict, dataclass, field
from typing import Iterator, Optional

import numpy as np

from .grib_identity import (
    extract_identity,
    extract_identity_cf,
    is_cf_grib_dataset,
    message_pdt,
)
from .radar_identity import extract_radar_identity, is_radar_store
from .wmo_header import (
    Registry,
    Unresolved,
    WMOHeader,
    load_registry,
    resolve,
    resolve_by_grib_identity,
    resolve_radar,
)

# icechunk is only needed to open a store. Importing lazily keeps this module
# importable (for the dict shape, tests, type hints) on hosts without icechunk.
try:
    import icechunk  # noqa: F401
    import xarray as xr  # noqa: F401
    _HAVE_ICECHUNK = True
except Exception:  # pragma: no cover - environment-dependent
    _HAVE_ICECHUNK = False

warnings.filterwarnings("ignore")

# Domain keywords recognized in a store prefix (evidence only; absence leaves the
# domain unknown rather than assuming one). Mirrors read_icechunk.py.
DOMAIN_KEYWORDS = {
    "conus": "CONUS",
    "alaska": "Alaska",
    "hawaii": "Hawaii",
    "guam": "Guam",
    "caribbean": "Caribbean",
    "carib": "Caribbean",
    "puerto": "Caribbean",
}


# ---------------------------------------------------------------------------
# Store opening
# ---------------------------------------------------------------------------


def open_s3_store(bucket: str, prefix: str, region: str = "us-east-1",
                  branch: str = "main"):
    import icechunk
    import xarray as xr

    storage = icechunk.s3_storage(bucket=bucket, prefix=prefix, region=region,
                                  **_s3_credentials())
    repo = icechunk.Repository.open(storage)
    return xr.open_datatree(
        repo.readonly_session(branch).store,
        engine="zarr", chunks=None, consolidated=False,
    )


def _s3_credentials() -> dict:
    """icechunk.s3_storage credential kwargs resolved via boto3's default chain.

    icechunk's ``from_env=True`` reads environment variables only and does NOT
    fall back to the EC2 instance role (IMDS). boto3's default credential chain
    does handle env vars, shared config/profile, and IMDS, so we resolve through
    it and pass explicit keys to icechunk. Falls back to ``from_env=True`` if
    boto3 or credentials are unavailable (e.g. a public/anonymous store, or the
    standalone CLI run with env creds set).
    """
    try:
        import boto3
        creds = boto3.Session().get_credentials()
        if creds is not None:
            frozen = creds.get_frozen_credentials()
            kw = {
                "access_key_id": frozen.access_key,
                "secret_access_key": frozen.secret_key,
            }
            if frozen.token:
                kw["session_token"] = frozen.token
            return kw
    except Exception:
        pass
    return {"from_env": True}


def open_local_store(path: str, branch: str = "main"):
    import icechunk
    import xarray as xr

    storage = icechunk.local_filesystem_storage(path)
    repo = icechunk.Repository.open(storage)
    return xr.open_datatree(
        repo.readonly_session(branch).store,
        engine="zarr", chunks=None, consolidated=False,
    )


# ---------------------------------------------------------------------------
# Path heuristics (shared with read_icechunk.py's behavior)
# ---------------------------------------------------------------------------


def infer_domain(text: str) -> Optional[str]:
    low = (text or "").lower()
    for kw, label in DOMAIN_KEYWORDS.items():
        if kw in low:
            return label
    return None


def infer_dataset_key(prefix: str) -> Optional[str]:
    """Derive 'dataset|resolution|domain' (e.g. 'rtma|2p5|conus') or None."""
    low = (prefix or "").lower()
    dataset = "rtma" if "rtma" in low else ("urma" if "urma" in low else None)
    if dataset is None:
        return None
    res = "2p5" if ("2p5" in low or "2.5" in low) else ("5" if "5km" in low else None)
    domain = None
    for kw, canon in (("conus", "conus"), ("alaska", "alaska"), ("hawaii", "hawaii"),
                      ("puerto", "puertorico"), ("guam", "guam")):
        if kw in low:
            domain = canon
            break
    if res is None or domain is None:
        return None
    return f"{dataset}|{res}|{domain}"


def infer_model_source(text: str) -> Optional[str]:
    """Infer the registry source id for a CF-encoded GRIB2 store from its path."""
    low = (text or "").lower()
    if "hrrr" in low:
        return "ncep-hrrr-awips"
    return None


# ---------------------------------------------------------------------------
# Result shaping
# ---------------------------------------------------------------------------


@dataclass
class StoreResult:
    """One resolved-or-unresolved product occurrence in a store."""

    id: str
    resolved: bool
    product: str
    group: str
    heading: Optional[str] = None
    ttaaii: Optional[str] = None
    cccc: Optional[str] = None
    yygggg: Optional[str] = None
    description: Optional[str] = None
    domain: Optional[str] = None
    grid: Optional[str] = None
    level: Optional[object] = None
    level_units: Optional[str] = None
    lead_hours: Optional[object] = None
    valid_time: Optional[str] = None
    match: Optional[str] = None
    caveat: Optional[str] = None
    source_id: Optional[str] = None
    source_ref: Optional[str] = None
    cccc_status: Optional[str] = None
    reasons: list = field(default_factory=list)
    # The store data variables this result applies to. GRIB2 results apply to
    # one variable; a radar result applies to its whole product/sweep group
    # (e.g. ['DHC'] for an L3 product, every moment for an L2 sweep), whose
    # variable names differ from the descriptive ``product`` label.
    variables: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


def _iso(t) -> Optional[str]:
    if t is None:
        return None
    try:
        return np.datetime_as_string(np.datetime64(t), unit="s") + "Z"
    except Exception:
        return str(t)


def _slug(*parts) -> str:
    out = []
    for p in parts:
        if p is None:
            continue
        s = str(p).strip().strip("/").replace("/", "-").replace(" ", "_")
        if s:
            out.append(s)
    return "::".join(out) if out else "item"


def _header_result(ident_name, group, header: WMOHeader, *, level=None,
                   level_units=None, lead=None, valid=None, store_id="",
                   variables=None) -> StoreResult:
    rid = _slug(store_id, group, ident_name, header.heading,
                None if level is None else f"lvl{level}",
                None if lead is None else f"f{lead}")
    return StoreResult(
        id=rid,
        resolved=True,
        product=ident_name,
        group=group,
        heading=header.heading,
        ttaaii=header.ttaaii,
        cccc=header.cccc,
        yygggg=header.yygggg,
        description=header.description,
        domain=header.domain,
        grid=header.grid,
        level=None if level is None else _py(level),
        level_units=level_units,
        lead_hours=None if lead is None else _py(lead),
        valid_time=valid,
        match=header.match,
        caveat=header.caveat,
        source_id=header.source_id,
        source_ref=header.source_ref,
        cccc_status=header.cccc_status,
        variables=list(variables or []),
    )


def _unresolved_result(ident_name, group, unresolved: Unresolved, *,
                       store_id="", variables=None) -> StoreResult:
    return StoreResult(
        id=_slug(store_id, group, ident_name, "unresolved"),
        resolved=False,
        product=ident_name,
        group=group,
        reasons=list(unresolved.reasons),
        variables=list(variables or []),
    )


def _py(v):
    """Coerce numpy scalars to plain Python for JSON-friendliness."""
    if isinstance(v, (np.floating,)):
        return float(v)
    if isinstance(v, (np.integer,)):
        return int(v)
    return v


# ---------------------------------------------------------------------------
# Per-store-type resolution (returns results instead of printing)
# ---------------------------------------------------------------------------


def _resolve_radar(dt, registry: Registry, store_id: str) -> Iterator[StoreResult]:
    root = dt["/"].to_dataset().attrs
    for gpath in sorted(dt.groups):
        if gpath == "/":
            continue
        ds = dt[gpath].to_dataset()
        if not ds.data_vars:
            continue
        ident = extract_radar_identity(ds, root)
        result = resolve_radar(ident, registry)
        name = ident.product_name or ident.short_name
        # One radar result covers every data variable in its group.
        variables = sorted(str(v) for v in ds.data_vars)
        if isinstance(result, Unresolved):
            yield _unresolved_result(name, gpath, result, store_id=store_id,
                                     variables=variables)
        else:
            r = _header_result(name, gpath, result,
                               valid=_iso(ident.scan_time), store_id=store_id,
                               variables=variables)
            r.description = result.description
            yield r


def _resolve_grib_cf(dt, registry: Registry, prefer_source: str,
                     store_id: str, max_levels: Optional[int] = None,
                     max_leads: Optional[int] = None,
                     workers: int = 1,
                     level_lead_mode: str = "product",
                     progress=None) -> Iterator[StoreResult]:
    """Resolve a CF-encoded GRIB2 store, fanning out over level x lead per field.

    The registry match (``resolve_by_grib_identity``) is pure and read-only, so
    the level x lead combinations are resolved in a thread pool when
    ``workers > 1``. Store/identity reads stay on the calling thread (xarray and
    the identity extractor are not assumed thread-safe); only the CPU-bound
    registry matching is parallelized. Output order and dedup are kept
    deterministic regardless of ``workers``.

    ``level_lead_mode`` controls the per-field fan-out:

    * ``"product"`` (default): every ``level x lead`` combination -- the exact,
      exhaustive set, but ``O(levels*leads)`` resolves (dozens of levels times
      dozens of forecast hours is tens of thousands of calls for a full HRRR).
    * ``"independent"``: resolve every level at the first lead, plus every lead
      at the first level -- ``O(levels + leads)``. The heading's two
      lead/level-dependent fields are independent (the vertical level sets the
      ``ii`` digits, the forecast hour sets the ``A2`` character), so this
      surfaces every distinct ``ii`` and every distinct ``A2`` as a genuinely
      resolved heading. It is the right choice for *metadata* (the set of
      headings a collection spans) where the full cross-product is redundant.

    ``progress``, if given, is called with short status strings at milestones
    (identity scan, work total, and every ~500 completed resolves) so a caller
    can surface timing/progress for a long run.
    """
    def _p(msg):
        if progress:
            progress(msg)

    root = dt["/"].to_dataset()

    # 1) Serial pass: read each field's identity once and enumerate its work
    #    items. Cheap relative to the registry matching.
    group_list = [g for g in sorted(dt.groups) if g != "/"]
    _p(f"scanning identities across {len(group_list)} group(s)...")
    work = []  # list of dicts describing one resolve call
    for gi, gpath in enumerate(group_list, 1):
        ds = dt[gpath].to_dataset()
        if not ds.data_vars:
            continue
        for var_name, da in ds.data_vars.items():
            ident = extract_identity_cf(da, ds, registry, group_attrs=ds.attrs, root=root)
            src = f"{gpath}/{var_name}"
            t = ident.times[0] if ident.times else None
            levels = ident.levels or [None]
            leads = ident.lead_hours or [None]
            if max_levels is not None:
                levels = levels[:max_levels]
            if max_leads is not None:
                leads = leads[:max_leads]

            if level_lead_mode == "independent" and (len(levels) > 1 or len(leads) > 1):
                # every level @ first lead, then every lead @ first level
                combos = [(lvl, leads[0]) for lvl in levels]
                combos += [(levels[0], lead) for lead in leads[1:]]
            else:
                combos = [(lvl, lead) for lvl in levels for lead in leads]

            for lvl, lead in combos:
                work.append({
                    "src": src, "var": str(var_name),
                    "short_name": ident.short_name, "t": t,
                    "lvl": lvl, "lead": lead,
                    "identity": {
                        "section3": ident.section3, "pdtn": ident.pdtn,
                        "pdt": message_pdt(ident, lvl, lead),
                        "model_cycle_hour": ident.model_cycle_hour,
                    },
                })

    # 2) Resolve each work item (parallel when workers > 1). Pure function of the
    #    item + the shared read-only registry, so safe to run concurrently.
    _p(f"resolving {len(work)} level/lead combination(s) "
       f"across {len({w['src'] for w in work})} field(s) "
       f"with {workers} worker(s)...")

    done = [0]
    step = max(1, len(work) // 10)  # ~10 progress ticks

    def _do(item):
        res = resolve_by_grib_identity(
            item["short_name"], item["identity"], item["t"], registry,
            prefer_source=prefer_source,
        )
        done[0] += 1
        if progress and (done[0] % step == 0 or done[0] == len(work)):
            _p(f"  resolved {done[0]}/{len(work)}")
        return item, res

    if workers and workers > 1 and len(work) > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=workers) as ex:
            resolved = list(ex.map(_do, work))
    else:
        resolved = [_do(item) for item in work]

    # 3) Emit deterministically with the same dedup as the serial version.
    seen_unresolved: set = set()
    emitted: set = set()
    for item, result in resolved:
        short_name, src = item["short_name"], item["src"]
        if isinstance(result, Unresolved):
            if short_name not in seen_unresolved:
                seen_unresolved.add(short_name)
                yield _unresolved_result(short_name, src, result, store_id=store_id,
                                         variables=[item["var"]])
            continue
        key = (result.heading, short_name, repr(item["lvl"]), repr(item["lead"]))
        if key in emitted:
            continue
        emitted.add(key)
        yield _header_result(short_name, src, result, level=item["lvl"],
                             lead=item["lead"], valid=_iso(item["t"]),
                             store_id=store_id, variables=[item["var"]])


def _resolve_grib_array(dt, registry: Registry, domain, dataset_key, store_id,
                        all_times: bool, all_levels: bool) -> Iterator[StoreResult]:
    seen_unresolved: set = set()
    emitted: set = set()
    for gpath in sorted(dt.groups):
        ds = dt[gpath].to_dataset()
        for var_name, da in ds.data_vars.items():
            ident = extract_identity(da, ds, registry)
            src = gpath if gpath.rstrip("/").endswith(var_name) else f"{gpath}/{var_name}"
            times = ident.times if (all_times and ident.times) else [
                (ident.times[-1] if ident.times else None)]
            levels = ident.levels if (all_levels and ident.levels) else [
                (ident.levels[-1] if ident.levels else None)]
            for t in times:
                lead = None
                if ident.lead_hours and t is not None and ident.times:
                    try:
                        lead = ident.lead_hours[ident.times.index(t)]
                    except (ValueError, IndexError):
                        lead = None
                for lvl in levels:
                    result = resolve(
                        ident.short_name, reference_time=t, registry=registry,
                        domain=domain, dataset_key=dataset_key,
                        identity={"section3": ident.section3, "pdtn": ident.pdtn,
                                  "pdt": message_pdt(ident, lvl, lead),
                                  "model_cycle_hour": ident.model_cycle_hour},
                    )
                    if isinstance(result, Unresolved):
                        if ident.short_name not in seen_unresolved:
                            seen_unresolved.add(ident.short_name)
                            yield _unresolved_result(ident.short_name, src, result,
                                                     store_id=store_id,
                                                     variables=[str(var_name)])
                        continue
                    key = (result.heading, ident.short_name, repr(lvl), str(t))
                    if key in emitted:
                        continue
                    emitted.add(key)
                    yield _header_result(ident.short_name, src, result, level=lvl,
                                         level_units=ident.level_units, lead=lead,
                                         valid=_iso(t), store_id=store_id,
                                         variables=[str(var_name)])


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def resolve_store(
    *,
    bucket: Optional[str] = None,
    prefix: Optional[str] = None,
    local: Optional[str] = None,
    region: str = "us-east-1",
    branch: str = "main",
    domain: Optional[str] = None,
    source: Optional[str] = None,
    all_times: bool = False,
    all_levels: bool = False,
    max_levels: Optional[int] = None,
    max_leads: Optional[int] = None,
    workers: int = 1,
    level_lead_mode: str = "product",
    progress=None,
    registry: Optional[Registry] = None,
) -> list:
    """Resolve every product in a store and return a list of ``StoreResult``.

    The store to resolve must be given explicitly: pass either ``local`` (a
    filesystem icechunk path) or both ``bucket`` and ``prefix`` (an S3 store).
    There is no default store. ``source`` forces the model source for a
    CF-encoded GRIB2 store (otherwise inferred from the path). ``registry`` lets
    a caller reuse a loaded registry across many stores; it is loaded once if
    omitted.

    ``max_levels`` / ``max_leads`` cap the per-group fan-out over vertical levels
    and forecast lead-times (CF-encoded stores like HRRR). ``None`` means no cap
    (resolve every combination). A caller that only needs the distinct heading
    family of each group -- e.g. baking collection metadata -- can pass small
    caps to avoid resolving dozens of pressure levels per group, which otherwise
    dominates runtime. The radar and GRIB2-array paths are unaffected.

    ``workers`` parallelizes the per-combination registry matching for
    CF-encoded stores (the match is read-only and thread-safe). Use it when
    resolving a full HRRR store (all levels x all leads) so the fan-out is
    tractable; ``1`` keeps resolution single-threaded.

    ``level_lead_mode`` (``"product"`` | ``"independent"``) controls the CF
    fan-out; see :func:`_resolve_grib_cf`. ``"independent"`` is far cheaper and
    captures the full distinct-heading set, suited to metadata generation.
    """
    if not _HAVE_ICECHUNK:
        raise RuntimeError(
            "icechunk/xarray are required to open a store; install them with the "
            "'store' extra (pip install 'cirrus_wmo[store]')."
        )
    # Require exactly one store source; there is no default store.
    if local and (bucket or prefix):
        raise ValueError("pass either local= or bucket=/prefix=, not both.")
    if not local and not (bucket and prefix):
        raise ValueError(
            "no store given: pass local=<path>, or both bucket=<b> and "
            "prefix=<key> for an S3 store."
        )
    if registry is None:
        registry = load_registry()

    if progress:
        progress(f"opening store {'local:'+local if local else 's3://'+bucket+'/'+prefix}...")
    if local:
        dt = open_local_store(local, branch)
        store_id = local
    else:
        dt = open_s3_store(bucket, prefix, region, branch)
        store_id = f"s3://{bucket}/{prefix}"
    if progress:
        progress("store opened; detecting type...")

    path_hint = local or prefix

    # Radar (CF/Radial).
    if is_radar_store(dt):
        return list(_resolve_radar(dt, registry, store_id))

    # CF-encoded GRIB2 (e.g. CIRRUS HRRR).
    root_ds = dt["/"].to_dataset()
    is_cf = any(
        g != "/" and is_cf_grib_dataset(dt[g].to_dataset(), root=root_ds)
        for g in sorted(dt.groups)
    )
    if is_cf:
        prefer = source or infer_model_source(path_hint)
        if prefer is None:
            raise ValueError(
                "CF-encoded GRIB2 store but no model source could be inferred "
                "from the path; pass source=<id> (e.g. 'ncep-hrrr-awips')."
            )
        return list(_resolve_grib_cf(dt, registry, prefer, store_id,
                                     max_levels=max_levels, max_leads=max_leads,
                                     workers=workers,
                                     level_lead_mode=level_lead_mode,
                                     progress=progress))

    # GRIB2-array (MRMS / RTMA / URMA / GFS / GEFS / AQM).
    dom = domain or infer_domain(path_hint)
    dataset_key = infer_dataset_key(path_hint)
    return list(_resolve_grib_array(
        dt, registry, dom, dataset_key, store_id, all_times, all_levels
    ))
