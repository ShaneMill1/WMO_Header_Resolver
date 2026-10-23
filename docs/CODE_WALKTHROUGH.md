# Code walkthrough

A function-by-function trace of how `cirrus_wmo` turns an icechunk store into a
WMO heading. The README covers the concepts; this points at the actual Python.
Module paths are under `src/cirrus_wmo/`.

## The call graph at a glance

```
resolve_store()                         resolve_store.py   — open store, pick path
├─ is_radar_store()                     radar_identity.py
│  └─ _resolve_radar()                  resolve_store.py
│     ├─ extract_radar_identity()       radar_identity.py  — read CF/Radial attrs
│     └─ resolve_radar()                wmo_header.py       — (product_code, elev) lookup
├─ is_cf_grib_dataset()  → CF path      grib_identity.py
│  └─ _resolve_grib_cf()                resolve_store.py   — fan out level × lead
│     ├─ extract_identity_cf()          grib_identity.py   — read CF metadata
│     └─ resolve_by_grib_identity()     wmo_header.py       — grid + PDT match
└─ else (GRIB2-array) path
   └─ _resolve_grib_array()             resolve_store.py   — fan out over variables
      ├─ extract_identity()             grib_identity.py   — read grib_section3 + attrs
      └─ resolve()                      wmo_header.py       — try notice → TIN → identity
```

Everything above `resolve()` is orchestration: open the store, walk groups, fan
out over levels and leads. `resolve()` and the `resolve_by_*` functions do the
matching, and they match against in-memory indexes on the `Registry` object, not
SQL.

## The pipeline

It helps to read the code as a chain of stages, where each stage's output is the
next stage's input:

```
store location ──▶ [Open]      ──▶ DataTree (groups of variables)
DataTree       ──▶ [Identify]  ──▶ ProductIdentity (short_name, grid, PDT, time, …)
ProductIdentity──▶ [Match]     ──▶ WMOHeader  or  Unresolved(reasons)
WMOHeader      ──▶ [Shape]     ──▶ StoreResult (dict: heading + provenance, or reasons)
```

Two things the straight line hides. First, the registry is loaded and indexed
once up front and is an input to every Match (§2). Second, `resolve_store` runs
Identify→Match→Shape **per product**: it fans out over the store's groups,
variables, levels, and leads, so the chain below describes one product occurrence
and the orchestration repeats it. The sections that follow are those stages in
order.

---

## 1. Open — `resolve_store()` — `resolve_store.py`

**In:** a store location (`local=`, or `bucket=`+`prefix=`).
**Out:** an open `xarray.DataTree` and the chosen resolve path.

Signature: `resolve_store(*, bucket=None, prefix=None, local=None, registry=None, ...)`.

1. **Guard the inputs.** Raises `ValueError` unless exactly one of `local=` or
   `bucket=`+`prefix=` is given. There is no default store.
2. **Load the registry** if the caller didn't pass one: `registry = load_registry()`
   (expensive; callers resolving many stores pass a shared one).
3. **Open the store** read-only via icechunk → `xarray.DataTree`
   (`open_local_store` / `open_s3_store`). `DataTree` is the tree of groups.
4. **Pick the path by store structure**, not by name:
   - `is_radar_store(dt)` → radar path.
   - else any group `is_cf_grib_dataset(...)` → CF-encoded GRIB2 path (HRRR).
   - else → GRIB2-array path (MRMS, GFS, GEFS, AQM, RTMA/URMA).

   MRMS and HRRR are shaped differently on disk, so this branch never has to
   guess.

For the CF path, the model `source` is resolved up front (`source=` arg, else
`infer_model_source(path)`), because a CF store on a native grid can't be pinned
to a model by its grid alone (see §4). If it can't be determined, the call raises
instead of guessing.

---

## 2. Load the registry — `load_registry()` / `Registry.__init__` (`wmo_header.py`)

**In:** `registry.db`. **Out:** a `Registry` of in-memory indexes, used as an
input to every Match below. (Done once, not per product.)

`load_registry()` reads `registry.db` (building it once via `build_registry.py`
if absent) into a list of `LoadedSource(manifest, entries)`, then constructs a
`Registry`. The constructor sorts every entry into the index used to match that
kind. These indexes are the thing to understand:

| Index (attribute) | Keyed by | Used by |
| --- | --- | --- |
| `by_product` | normalized product name | MRMS (`resolve_by_product_name`) |
| `by_grid` | grid name | GRIB2 parm (`resolve_by_grib_identity`) |
| `grid_specs` | grid name → Section 3 signature | `identify_grid` |
| `radar_by_code` | NEXRAD product code | `resolve_radar` |
| `analysis_headers` | (list of TIN tables) | RTMA/URMA (`resolve_analysis_header`) |
| `abbrev_param` | abbreviation → `(category, number)` | `_resolve_parameter` |
| `valid_cccc` | set of office codes | `validate_cccc` |

`abbrev_param` is built in `_build_abbrev_map()`. grib2io tables are
authoritative; a bounded backfill from parm `DESC` fields covers abbreviations
grib2io lacks. If a documented gap (`GRIB2IO_ABBREV_GAPS`) stops resolving, it
raises `RegistryError` so the build fails loudly instead of producing wrong
identities.

---

## 3. Identify — `grib_identity.py` / `radar_identity.py`

**In:** a group's dataset from the `DataTree`. **Out:** a `ProductIdentity` (or
`RadarIdentity`) — the small bundle of fields that name the product.

Each per-path helper (`_resolve_grib_array`, `_resolve_grib_cf`,
`_resolve_radar`) walks `dt.groups`, calls `to_dataset()` on each, and builds an
identity object from metadata only (never the data arrays).

**`extract_identity(da, ds, registry)`** (GRIB2-array) reads from the *variable's*
attributes:
- `short_name` — the parameter label.
- `parse_section3(a["grib_section3"])` — the grid geometry.
- `product_definition_template_number` → `pdtn`.
- prose attrs → GRIB2 codes via `registry.lookup_code()` (WMO tables 4.3 / 4.5 /
  4.10): generating process, surface type, statistical process.
- the level coordinate (found by a `grib_name` marker), `time`,
  `forecast_reference_time` → `model_cycle_hour`, `lead_time`.

**`extract_identity_cf(...)`** (CF/HRRR) reads the same identity from a different
encoding: grid from the CF `spatial_ref` grid-mapping (`_section3_from_cf`),
surface type from the group `code` attr, levels from scaled-value coords, times
from `init_time`/`lead_time`. `pdtn` is left unset (not recorded per-variable).
Past this point the two encodings look the same to the matcher.

**`extract_radar_identity(ds, root_attrs)`** reads CF/Radial attrs into a
`RadarIdentity`: `level` (2 or 3, from presence of `product_code`),
`product_code`, `elevation_angle`, `site_id`, `scan_time`.

Output is a small `ProductIdentity`/`RadarIdentity` dataclass. Everything
downstream works on it, not the store.

---

## 4. Match — `wmo_header.py`

**In:** a `ProductIdentity` + the `Registry`. **Out:** a `WMOHeader` (resolved) or
an `Unresolved` carrying the reasons. This is the stage that turns "what the field
is" into "what heading it gets."

### `resolve()` — the dispatcher (GRIB2-array path)

**In:** `short_name`, `reference_time`, `domain`/`dataset_key`, GRIB2 `identity`.
**Out:** a `WMOHeader`, or an `Unresolved` with the reasons from every route tried.

Tries each applicable source kind in order, returns the first `WMOHeader`,
and accumulates reasons if all fail:

1. `resolve_by_product_name()` if `by_product` is populated (MRMS).
2. `resolve_analysis_header()` if `analysis_headers` and a `dataset_key` (RTMA/URMA).
3. `resolve_by_grib_identity()` if GRIB2 `identity` was supplied.

Any non-match contributes a `[name match]…` / `[identity match]…` reason to the
final `Unresolved`. On success it sets `cccc_status = validate_cccc(...)`.

The CF path calls `resolve_by_grib_identity()` directly (with `prefer_source`);
the radar path calls `resolve_radar()` directly.

### `resolve_by_product_name()` — MRMS

**In:** `short_name` + `domain`. **Out:** a `WMOHeader`, or `Unresolved`.

`normalize_name(short_name)` → `by_product.get(key)` → filter by `domain`. Then
guard: if surviving candidates disagree on `(code, cccc)` → `Unresolved`
(ambiguous). Otherwise copy `code`→`ttaaii`, `cccc`→`cccc`, stamp
`format_yygggg(reference_time)`.

### `resolve_by_grib_identity()` — GFS/GEFS/AQM/HRRR

**In:** the GRIB2 `identity` (grid `section3`, `pdtn`, PDT fields) + `short_name`.
**Out:** a `WMOHeader` (`match="exact"` or `"parameter"`), or `Unresolved`.

The structured match:

1. `_resolve_parameter(short_name, registry, prefer_source)` → `(category, number)`
   from `abbrev_param`. Ambiguous or unknown abbreviation → `Unresolved`.
2. Build `want` = the PDT fields + `(category, number)`.
3. **Path 1, exact.** `identify_grid(section3, registry)` matches the store's
   grid geometry against each `grid_specs` signature, giving one named grid
   (which belongs to one model). `_match_records(by_grid[grid], want, pdtn)` keeps
   records whose every pinned PDT field agrees (`_pdt_matches`); `_unique_header`
   picks the hit. More than one distinct hit → `Unresolved`. Result is
   `match="exact"`.
4. **Path 2, parameter-level fallback.** If the grid isn't a headered grid
   (native 3 km / 0.25°), `_match_across_all_grids(..., prefer_source)` searches
   grids for the same parameter/level/forecast. `prefer_source` scopes to one
   model's records so HRRR doesn't match GFS's header; a global-grid tie-break
   handles native GFS; anything still ambiguous → `Unresolved`. Result is
   `match="parameter"` with a caveat.

### `_pdt_matches(want, entry_pdt)` — the field comparison

**In:** the store's wanted PDT (`want`) and one record's PDT (`entry_pdt`).
**Out:** `None` if they're compatible, else the name of the first field that disagrees.

Rules:
- a `None` field in the record is a wildcard (the record left it `-9999`);
- a field with no evidence is skipped (absence isn't disagreement);
- level is compared in physical space: `physical_level()` reconciles the
  archive's physical value against the record's scaled value plus scale factor.

### `resolve_analysis_header()` — RTMA/URMA

**In:** `short_name` + `dataset_key` (`dataset|res|domain`). **Out:** a composed
`WMOHeader`, or `Unresolved`.

The only composed heading: parameter → `T2`, `dataset_key` → `A1`, then
`ttaaii = T1 + T2 + A1 + A2ii` (T1/A2ii/CCCC are fixed per TIN table). Any piece
missing → `Unresolved`.

### `resolve_radar()` — NEXRAD

**In:** a `RadarIdentity` (`level`, `product_code`, `elevation_angle`, `site_id`,
`scan_time`). **Out:** a `WMOHeader`, or `Unresolved`.

Level II → `Unresolved` (no heading exists). Level III → `radar_by_code[code]`,
filter by `elevation_angle`, → one `SDUS<tier>` prefix; `cccc = site_id` from the
store; stamp `yygggg` from `scan_time`. Code not in the table (167/168) →
`Unresolved`.

---

## 5. Shape — `resolve_store.py`

**In:** a `WMOHeader` or `Unresolved` per product. **Out:** the list of
`StoreResult` dicts `resolve_store()` returns.

The per-path helpers wrap each `WMOHeader`/`Unresolved` into a `StoreResult`
dataclass (`_header_result` / `_unresolved_result`) with a stable `id`,
provenance, and a `resolved` flag, deduplicating identical headings across
resolution-pyramid groups (the `emitted` set). `resolve_store()` returns the
list. `StoreResult.as_dict()` is the plain-dict form the pygeoapi provider and
the EDR API consume.

---

## Quick reference

Jump straight to the code behind a given question:

| Question | File · function |
| --- | --- |
| How is store type decided? | `resolve_store.py` · `resolve_store` (branch), `radar_identity.py` · `is_radar_store`, `grib_identity.py` · `is_cf_grib_dataset` |
| What's read from the store? | `grib_identity.py` · `extract_identity` / `extract_identity_cf`; `radar_identity.py` · `extract_radar_identity` |
| How is the model identified? | `wmo_header.py` · `identify_grid` (via grid), `_match_across_all_grids` (`prefer_source` scope) |
| How are PDT fields compared? | `wmo_header.py` · `_pdt_matches` |
| How is the registry indexed? | `wmo_header.py` · `Registry.__init__`, `_build_abbrev_map` |
| How is the registry built? | `build_registry.py`; parsers `tocgrib2_parm.py` / `nws_notice.py` / `nexrad_radar.py` |
| Why did a product not resolve? | the `reasons` on the returned `Unresolved`; run the CLI with `--explain` |

Tests mirror this structure: `tests/test_resolver.py` (matching),
`test_grib_identity.py` (extraction), `test_tocgrib2_parm.py` /
`test_nws_notice.py` (parsers), `test_pygeoapi_provider.py` (provider).
