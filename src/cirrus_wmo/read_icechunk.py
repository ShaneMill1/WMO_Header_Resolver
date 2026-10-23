"""Resolve WMO abbreviated headings for the products in an icechunk store.

CLI over the identity extractors and :mod:`wmo_header`. It opens an icechunk
store, detects its type, and routes it:

* GRIB2 stores with a ``grib_section3`` array -> :mod:`grib_identity`
  (fan-out over level x time);
* CF-encoded GRIB2 stores, e.g. HRRR -> :mod:`grib_identity`'s CF extractor
  (fan-out over level x lead time), scoped to the store's model;
* CF/Radial NEXRAD stores -> :mod:`radar_identity` (fan-out over sweeps/products).

A heading is printed only when every field traces to an authoritative record in
``registry/``. Anything else prints as UNRESOLVED with the reason -- never a
partial or guessed heading.

The store to resolve is given explicitly; there is no default store.

Usage::

    # A local-filesystem icechunk store:
    python read_icechunk.py --local <path-to.icechunk>
    # An S3 store (bucket + key prefix):
    python read_icechunk.py --bucket <bucket> --prefix <key-prefix>
    # Options:
    python read_icechunk.py --local <path> --source ncep-hrrr-awips  # force model source
    python read_icechunk.py --local <path> --all-times --all-levels
    python read_icechunk.py --local <path> --explain                 # show evidence

S3 credentials come from the environment; the store is opened read-only.
"""

from __future__ import annotations

import argparse
import sys
import warnings

import numpy as np

# icechunk / xarray are imported lazily inside the store-opening functions so the
# CLI can parse arguments and show --help without the optional `store` extra
# installed (install with: pip install "cirrus_wmo[store]").

from .grib_identity import (
    extract_identity,
    extract_identity_cf,
    is_cf_grib_dataset,
    message_pdt,
)
from .radar_identity import extract_radar_identity, is_radar_store
from .wmo_header import (
    Unresolved,
    load_registry,
    resolve,
    resolve_by_grib_identity,
    resolve_radar,
)

# The icechunk rust client emits harmless CA-cert warnings on this host.
warnings.filterwarnings("ignore")

# Domain keywords recognized in a store prefix. Evidence only: with no keyword the
# domain stays unknown and name-based matching reports that rather than assuming.
DOMAIN_KEYWORDS = {
    "conus": "CONUS",
    "alaska": "Alaska",
    "hawaii": "Hawaii",
    "guam": "Guam",
    "caribbean": "Caribbean",
    "carib": "Caribbean",
    "puerto": "Caribbean",
}


def open_store(bucket: str, prefix: str, region: str, branch: str) -> "xr.DataTree":
    import icechunk
    import xarray as xr

    storage = icechunk.s3_storage(
        bucket=bucket, prefix=prefix, region=region, from_env=True
    )
    repo = icechunk.Repository.open(storage)
    return xr.open_datatree(
        repo.readonly_session(branch).store,
        engine="zarr",
        chunks=None,
        consolidated=False,
    )


def open_local_store(path: str, branch: str) -> "xr.DataTree":
    import icechunk
    import xarray as xr

    storage = icechunk.local_filesystem_storage(path)
    repo = icechunk.Repository.open(storage)
    return xr.open_datatree(
        repo.readonly_session(branch).store,
        engine="zarr",
        chunks=None,
        consolidated=False,
    )


def run_radar(dt: xr.DataTree, registry) -> int:
    """Resolve every product group of a CF/Radial radar store.

    Radar fans out over product/sweep groups, not level x time: each group is one
    product (L3) or one sweep's moments (L2). L2 and non-disseminated L3 products
    resolve to Unresolved by design -- that is the correct answer, not a gap.
    """
    root = dt["/"].to_dataset().attrs
    n_ok = 0
    unresolved: list = []

    for gpath in sorted(dt.groups):
        if gpath == "/":
            continue  # root holds site metadata; radar products live in subgroups
        ds = dt[gpath].to_dataset()
        if not ds.data_vars:
            continue  # container group (e.g. /KTLX), no product here
        ident = extract_radar_identity(ds, root)
        result = resolve_radar(ident, registry)

        if isinstance(result, Unresolved):
            unresolved.append((gpath, result))
            print(f"UNRESOLVED: {ident.short_name}  (group {gpath})")
            for r in result.reasons:
                print(f"     {r}")
            print()
            continue

        n_ok += 1
        print(f"WMO: {result.heading}")
        print(f"     product     : {ident.product_name or ident.short_name}")
        print(f"     code         : {ident.product_code}")
        print(f"     description : {result.description}")
        print(f"     elevation    : {ident.elevation_angle}")
        print(f"     site (CCCC)  : {result.cccc}")
        print(f"     authority    : {result.source_id} -> {result.source_ref}")
        if result.cccc_status == "unlisted":
            print(f"     note         : CCCC {result.cccc} not in XR-09 directory "
                  f"(radar site codes are not WFO nodes)")
        print(f"     source group : {gpath}")
        print()

    print(f"Resolved {n_ok} heading(s); {len(unresolved)} product(s) unresolved.")
    return 0


def infer_domain(text: str):
    low = (text or "").lower()
    for kw, label in DOMAIN_KEYWORDS.items():
        if kw in low:
            return label
    return None


def infer_dataset_key(prefix: str):
    """Derive an analysis dataset key 'dataset|resolution|domain' from a prefix.

    e.g. 'edr-api/rtma2p5_v2p10/...conus_lambert...' -> 'rtma|2p5|conus'.
    Returns None if the prefix does not look like an RTMA/URMA analysis store.
    """
    low = (prefix or "").lower()
    dataset = "rtma" if "rtma" in low else ("urma" if "urma" in low else None)
    if dataset is None:
        return None
    res = "2p5" if ("2p5" in low or "2.5" in low) else (
        "5" if "5km" in low else None)
    domain = None
    for kw, canon in (("conus", "conus"), ("alaska", "alaska"), ("hawaii", "hawaii"),
                      ("puerto", "puertorico"), ("guam", "guam")):
        if kw in low:
            domain = canon
            break
    if res is None or domain is None:
        return None
    return f"{dataset}|{res}|{domain}"


def infer_model_source(text: str):
    """Infer which registry source a store belongs to, from its path.

    A WMO header is a per-model dissemination decision, so a CF-encoded GRIB2
    store resolves against its own model's records (e.g. an HRRR store takes
    HRRR's KWBY assignments, not another model's). Returns a source id or None.
    """
    low = (text or "").lower()
    if "hrrr" in low:
        return "ncep-hrrr-awips"
    return None


def iter_variables(dt: xr.DataTree):
    for gpath in sorted(dt.groups):
        ds = dt[gpath].to_dataset()
        for var_name, da in ds.data_vars.items():
            yield gpath, var_name, da, ds


def run_grib_cf(dt: xr.DataTree, registry, prefer_source, limit=None):
    """Resolve a CF-encoded GRIB2 store (e.g. CIRRUS HRRR).

    The grid lives on the root group's ``spatial_ref``; product groups carry the
    scaled-value level coordinates. Fan-out is over level x lead-time (per init
    time). Results are typically parameter-level, since these archives are on a
    model's native grid rather than its disseminated AWIPS grid.
    """
    root = dt["/"].to_dataset()
    n_ok = 0
    unresolved: dict = {}
    emitted: dict = {}

    for gpath in sorted(dt.groups):
        if gpath == "/":
            continue
        ds = dt[gpath].to_dataset()
        if not ds.data_vars:
            continue
        for var_name, da in ds.data_vars.items():
            ident = extract_identity_cf(da, ds, registry, group_attrs=ds.attrs, root=root)
            src = f"{gpath}/{var_name}"

            levels = ident.levels or [None]
            leads = ident.lead_hours or [None]
            t = ident.times[0] if ident.times else None

            for lvl in levels:
                for lead in leads:
                    pdt = message_pdt(ident, lvl, lead)
                    result = resolve_by_grib_identity(
                        ident.short_name,
                        {
                            "section3": ident.section3,
                            "pdtn": ident.pdtn,
                            "pdt": pdt,
                            "model_cycle_hour": ident.model_cycle_hour,
                        },
                        t,
                        registry,
                        prefer_source=prefer_source,
                    )

                    if isinstance(result, Unresolved):
                        if ident.short_name not in unresolved:
                            unresolved[ident.short_name] = result
                        continue

                    key = (result.heading, ident.short_name, repr(lvl), repr(lead))
                    if key in emitted:
                        continue
                    emitted[key] = True
                    n_ok += 1

                    print(f"WMO: {result.heading}")
                    print(f"     product     : {ident.short_name}")
                    print(f"     description : {result.description}")
                    if result.match == "parameter":
                        print(f"     match       : parameter-level (see note)")
                        print(f"     note        : {result.caveat}")
                    if lvl is not None:
                        print(f"     level       : {lvl}")
                    if lead is not None:
                        print(f"     lead (h)    : {lead}")
                    print(f"     authority   : {result.source_id} -> {result.source_ref}")
                    print(f"     source group: {src}")
                    print()

                    if limit and n_ok >= limit:
                        print(f"Resolved {n_ok} heading(s) (limit reached).")
                        return 0

    print(f"Resolved {n_ok} heading(s); {len(unresolved)} product(s) unresolved.")
    if unresolved:
        print(f"Unresolved products: {sorted(unresolved)}")
    return 0


def select(values: list, want_all: bool, index):
    """Choose which axis values to report on."""
    if not values:
        return [None]
    if want_all:
        return values
    if index is not None:
        return [values[index]]
    return [values[-1]]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    # The store to resolve must be given explicitly: an S3 store via
    # --bucket/--prefix, or a local filesystem store via --local. There is no
    # default store.
    p.add_argument("--bucket", default=None,
                   help="S3 bucket of the icechunk store (use with --prefix).")
    p.add_argument("--prefix", default=None,
                   help="S3 key prefix of the icechunk store (use with --bucket).")
    p.add_argument("--local", default=None,
                   help="Path to a local-filesystem icechunk store (e.g. a radar "
                        "store on /efs). Use instead of --bucket/--prefix.")
    p.add_argument("--region", default="us-east-1")
    p.add_argument("--branch", default="main")
    p.add_argument("--domain", default=None, help="Domain override (e.g. conus).")
    p.add_argument("--explain", action="store_true", help="Show matching evidence.")
    p.add_argument("--limit", type=int, default=None, help="Stop after N headings.")
    p.add_argument("--all-levels", action="store_true", help="Every vertical level.")
    p.add_argument("--level-index", type=int, default=None)
    p.add_argument("--source", default=None,
                   help="Registry source id to resolve a CF-encoded GRIB2 store "
                        "against (e.g. ncep-hrrr-awips). Inferred from the path "
                        "when omitted.")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--time-index", type=int, default=None)
    g.add_argument("--all-times", action="store_true")
    args = p.parse_args(argv)

    # Require exactly one store source. No default store: the caller must say
    # what to read.
    if args.local and (args.bucket or args.prefix):
        p.error("use either --local or --bucket/--prefix, not both.")
    if not args.local and not (args.bucket and args.prefix):
        p.error("no store given. Pass --local <path>, or --bucket <b> "
                "--prefix <key> for an S3 store.")

    registry = load_registry()

    if args.local:
        print(f"Opening {args.local} (branch={args.branch})")
        dt = open_local_store(args.local, args.branch)
    else:
        print(f"Opening s3://{args.bucket}/{args.prefix} (branch={args.branch})")
        dt = open_store(args.bucket, args.prefix, args.region, args.branch)

    print(f"Registry: {registry.describe()}")

    # Radar (CF/Radial) stores use the radar path, which fans out over
    # product/sweep groups rather than GRIB2 level x time.
    if is_radar_store(dt):
        print("Store type: NEXRAD radar (CF/Radial)\n")
        return run_radar(dt, registry)

    # CF-encoded GRIB2 stores (e.g. CIRRUS HRRR) carry the grid as a CF
    # spatial_ref on the root rather than a grib_section3 array. Detect by
    # checking the root plus any product group for the CF markers.
    root_ds = dt["/"].to_dataset()
    cf_group = next(
        (dt[g].to_dataset() for g in sorted(dt.groups)
         if g != "/" and is_cf_grib_dataset(dt[g].to_dataset(), root=root_ds)),
        None,
    )
    if cf_group is not None:
        prefer = args.source or infer_model_source(args.local or args.prefix)
        print(f"Store type: CF-encoded GRIB2 (model source: {prefer or 'unknown'})\n")
        if prefer is None:
            print("No model source could be inferred from the store path; pass "
                  "--source <id> (e.g. ncep-hrrr-awips).")
            return 2
        return run_grib_cf(dt, registry, prefer, limit=args.limit)

    # Domain/dataset heuristics read the store's own location. For a local
    # store that is --local; only fall back to --prefix for S3 stores. (Using
    # --prefix unconditionally would misread a local store's domain from the
    # default S3 prefix.)
    path_hint = args.local or args.prefix
    domain = args.domain or infer_domain(path_hint)
    dataset_key = infer_dataset_key(path_hint)
    print(f"Domain evidence: {domain or 'undetermined'}\n")

    n_ok = 0
    unresolved: dict = {}
    # Archives often store a resolution pyramid (groups /1 /2 /4 /8) of the same
    # product. Those are renderings of one message, not separate bulletins, so an
    # identical result is reported once. The key includes the heading and the
    # level/time it came from, so genuinely distinct results are never collapsed.
    emitted: dict = {}
    done = False

    for gpath, var_name, da, ds in iter_variables(dt):
        ident = extract_identity(da, ds, registry)
        src = gpath if gpath.rstrip("/").endswith(var_name) else f"{gpath}/{var_name}"

        times = select(ident.times, args.all_times, args.time_index)
        levels = select(ident.levels, args.all_levels, args.level_index)

        for t in times:
            # lead time is parallel to the time axis when present
            lead = None
            if ident.lead_hours and t is not None and ident.times:
                try:
                    lead = ident.lead_hours[ident.times.index(t)]
                except (ValueError, IndexError):
                    lead = None

            for lvl in levels:
                result = resolve(
                    ident.short_name,
                    reference_time=t,
                    registry=registry,
                    domain=domain,
                    dataset_key=dataset_key,
                    identity={
                        "section3": ident.section3,
                        "pdtn": ident.pdtn,
                        "pdt": message_pdt(ident, lvl, lead),
                        "model_cycle_hour": ident.model_cycle_hour,
                    },
                )

                if isinstance(result, Unresolved):
                    # Report once per product to keep output readable.
                    if ident.short_name not in unresolved:
                        unresolved[ident.short_name] = result
                        print(f"UNRESOLVED: {ident.short_name}")
                        for r in result.reasons:
                            print(f"     {r}")
                        if args.explain:
                            for k, v in result.evidence.items():
                                print(f"     evidence: {k} = {v}")
                            for note in ident.notes:
                                print(f"     note: {note}")
                        print(f"     source group: {src}")
                        print()
                    continue

                key = (result.heading, ident.short_name, repr(lvl), str(t))
                if key in emitted:
                    emitted[key].append(src)
                    continue
                emitted[key] = [src]

                n_ok += 1
                tstr = np.datetime_as_string(np.datetime64(t), unit="m") if t is not None else "n/a"
                print(f"WMO: {result.heading}")
                print(f"     product     : {ident.short_name}")
                print(f"     description : {result.description}")
                if result.domain:
                    print(f"     domain      : {result.domain}")
                if result.grid:
                    print(f"     grid        : {result.grid}")
                if result.match == "parameter":
                    print(f"     match       : parameter-level (see note)")
                    print(f"     note        : {result.caveat}")
                    if args.explain and result.alternatives:
                        for a in result.alternatives:
                            print(f"     alt         : {a['ttaaii']} {a['cccc']} on {a['grid']}")
                if lvl is not None:
                    print(f"     level       : {lvl} {ident.level_units or ''}".rstrip())
                print(f"     valid (UTC) : {tstr}")
                print(f"     authority   : {result.source_id} -> {result.source_ref}")
                if result.cccc_status == "unlisted":
                    print(f"     WARNING     : CCCC {result.cccc} not in the XR-09 office directory")
                elif result.cccc_status in ("wfo", "national") and args.explain:
                    print(f"     cccc check  : {result.cccc} ({result.cccc_status}, per XR-09)")
                if args.explain and result.source_raw:
                    print(f"     source text : {result.source_raw[:150]}")
                print(f"     source group: {src}")
                print()

                if args.limit and n_ok >= args.limit:
                    done = True
                    break

            if done:
                break
        if done:
            break

    collapsed = sum(len(v) - 1 for v in emitted.values())
    print(f"Resolved {n_ok} heading(s); {len(unresolved)} product(s) unresolved.")
    if collapsed:
        print(
            f"({collapsed} duplicate result(s) from resolution-pyramid groups "
            f"collapsed; use --explain to see source groups)"
        )
    if unresolved:
        print(f"Unresolved products: {sorted(unresolved)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
