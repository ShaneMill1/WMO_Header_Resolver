# cirrus_wmo: WMO abbreviated heading resolver

Repository: https://github.com/ShaneMill1/WMO_Header_Resolver

Given a weather dataset in an icechunk/zarr store, `cirrus_wmo` reports the **WMO
abbreviated heading** (`TTAAII CCCC YYGGgg`) the product would be disseminated
under — or an explicit reason it has none. The heading is a human allocation
recorded in an authoritative NWS/NCEP document; it is not computable from the
data. The tool recovers it by matching the store's identity back to those
documents. **Accurate or nothing:** every `TTAAII`/`CCCC` traces to a real
record, nothing is guessed, and when nothing traces the result says why.

```
$ python read_icechunk.py --local /path/to/mrms_store.icechunk
WMO: YAUP06 KWNR 301800
     product     : MultiSensor_QPE_24H_Pass2
     domain      : CONUS
     valid (UTC) : 2025-09-30T18:00
     authority   : nws-mrms-sbn -> MRMS-v12.2-supp
```

Supported: model output (GFS, GEFS, AQM, HRRR), MRMS, RTMA/URMA, and NEXRAD radar.

---

## How it works

A heading has three parts, and they come from two different places:

```
YAUP06        KWNR          301800
└─ TTAAII     └─ CCCC       └─ YYGGgg
   product       originating   day/hour/minute
   designator    center        (the ONLY field from the data)

   TTAAII + CCCC are copied from an authoritative record; YYGGgg is stamped from
   the store's timestamp.
```

Resolution is a **lookup, not a computation**. At build time, pinned NWS/NCEP/WMO
documents are parsed into a local SQLite registry (`registry.db`). At resolve
time the store is opened read-only, its metadata is read into a *product
identity*, and that identity is matched against the registry. `TTAAII`/`CCCC`
are read off the matched record; only `YYGGgg` is stamped from the store's
timestamp.

```mermaid
flowchart LR
    S[icechunk / zarr store] -->|read metadata| ID[product identity]
    ID -->|match| REG[(registry.db<br/>pinned NWS/NCEP docs)]
    REG -->|record found| H["heading<br/>TTAAII CCCC + YYGGgg from data"]
    REG -->|no record| U["Unresolved<br/>+ reason"]
```

The store never carries the heading itself — these archives were built without
one — which is why it has to be reconstructed by lookup.

**The core idea — identity vs. assignment.** Two different questions have two
different answers:

- *What is this field?* (**identity**) — parameter, grid, level, forecast hour.
  This comes from the store's metadata, decoded with help from grib2io.
- *What heading does NWS give it?* (**assignment**) — `TTAAII`/`CCCC`. This is a
  human dissemination decision, not derivable from the data; it lives only in the
  registry, copied verbatim from an authoritative NWS/NCEP document.

The resolver's whole job is to pin the identity precisely enough to look up the
one assignment that matches. No GRIB library assigns headings — identity gets you
to the right registry row, and the row carries the header.

### Reading the store

An icechunk/zarr store is a tree of **groups**, each holding **variables** (data
arrays) and **attributes** (metadata key/values). `cirrus_wmo` opens it read-only
and walks the groups; it reads only metadata, never the data arrays. From each
variable's attributes (plus the group/root attributes and the store path) it
pulls the few fields that identify the product — this bundle is the *product
identity*:

- **GRIB2** (MRMS, GFS, HRRR, …): the variable's `short_name`, the grid
  (from the `grib_section3` array, or a CF `spatial_ref` grid-mapping), the PDT
  fields (level, forecast hour, generating process), and the reference time.
- **NEXRAD radar**: `product_code`, `elevation_angle`, `site_id`, `scan_time`.
- **domain** (MRMS/analysis): a heuristic read of the store path (e.g.
  `…conus…`), since the sample stores don't carry a domain attribute.

Everything after this step works on that small identity bundle, not the store.

### Worked example (MRMS)

```
1. IDENTIFY   store variable → short_name = "MultiSensor_QPE_24H_Pass2"
              store timestamp → 2025-09-30T18:00
              store path "…conus_lambert…" → domain = CONUS

2. MATCH      look up (normalized name + domain) in the MRMS notice entries:
                 code = "YAUP06"   ← TTAAII, written by a human in the notice
                 cccc = "KWNR"     ← originating center, from the notice

3. STAMP      TTAAII = YAUP06, CCCC = KWNR   (copied from the record)
              YYGGgg = 301800                (day 30, 18:00 from the timestamp)

   → YAUP06 KWNR 301800
```

### What identifies a product differs by source

There is no single lookup key: radar is identified by site and tilt, a model
field by grid and GRIB2 parameter, MRMS by product name. Each source is matched
on the fields it actually uses, but the result is always the same: a single
registry row whose `TTAAII`/`CCCC` are copied into the heading. (Radar is the one
exception to "`CCCC` comes from the record" — a radar's `CCCC` is its site code,
read from the store.)

| Source | Matched on | Heading produced by |
| --- | --- | --- |
| **MRMS** (SBN notices) | normalized product name + domain | copy `code`→`TTAAII`, `cccc`→`CCCC` from the entry |
| **RTMA/URMA** (TINs) | parameter → `T2`, dataset\|res\|domain → `A1` | **compose** `TTAAII = T1+T2+A1+A2ii` |
| **GFS/GEFS/AQM/HRRR** (tocgrib2 parm) | grid + parameter + every PDT field the record pins (level, forecast hour, process, …) | copy `TTAAII`/`CCCC` from the matched parm record |
| **NEXRAD L3** (NOAAPort table) | `(product_code, elevation)` → mnemonic | `TTAAII` = row's `SDUS<tier>`; `CCCC` = site from the data |

> A **parm file** is NCEP's operational "GRIBIDS" parameter config: a plain-text
> file (e.g. `grib2_awips_hrrrf00.184`) with one line per disseminated product,
> pairing a GRIB2 identity (grid + PDT fields) with the WMO heading NCEP assigns
> it. `tocgrib2`, NCEP's dissemination tool, reads these to *stamp* headings onto
> outgoing products; this resolver reads the same files to recover them. One
> line is one `entry` in the registry.

Three points that explain most of the surprising results:

- **The grid identifies the model.** "Grid" here is not just resolution and
  projection — each disseminated model has its own unique grid, and in the
  registry that grid is named for its model (e.g. `gfs_awips_1p0deg_003`,
  `hrrr_awips_184_2p5km_lambert`). The store carries the grid *geometry* (GRIB2
  Section 3 / the CF `spatial_ref`); the resolver matches that geometry to one
  named grid, and because each model's grid is unique, that match pins **which
  model** the field belongs to. Matching is then scoped to just that grid's
  records, so GFS and HRRR never compete even when their parameter/level/forecast
  (PDT) fields are identical. The model is a *consequence of the grid match*, not
  something read from a "model" attribute (the stores generally don't carry one).
- **The GRIB2 parameter is never stored**, so it is inferred from `short_name`
  via the grib2io parameter tables. A name that maps to more than one parameter
  is reported **ambiguous** (unresolved), not guessed.
- **Exact vs parameter-level.** If the store's grid *is* a disseminated grid, the
  match is **exact** (and, per above, uniquely identifies the model). If the store
  is on a native, non-disseminated grid (GFS 0.25°, HRRR 3 km), the grid no longer
  pins the model, so the resolver reports the header NWS assigns to the *same
  field on its disseminated grid*, flagged **parameter-level** with a caveat —
  never as if it were the real bulletin. In this case the model is pinned another
  way (an explicit `source=`/`--source`, or a scoped fallback); if it still can't
  be told apart, the result is **unresolved**, not a guess.
- **Two GRIB2 encodings, same logic.** Some stores keep a raw `grib_section3`
  array; others (CIRRUS HRRR) keep CF metadata (`spatial_ref` grid-mapping,
  scaled-value levels). The resolver reads either; the match is identical once
  grid, parameter, level, and forecast hour are in hand.

---

## Installation

Python 3.13 is recommended (what the project is tested against).

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt            # icechunk, xarray, zarr, numpy, pypdf
pip install -r requirements-dev.txt        # + pytest, to run the tests
```

`grib2io` is intentionally **not** a dependency: `build_registry.py` fetches and
parses its parameter tables at build time. Reading S3 stores needs AWS
credentials in the environment; `--local` stores need none.

As an installed package, the same deps are available via extras:
`pip install "cirrus_wmo[store]"` (store reading) and `[s3]`, `[build]`,
`[pygeoapi]`, `[dev]`.

## Usage

The store to resolve is **required** — a local path or an S3 bucket+prefix. There
is no default store.

```bash
# The registry builds itself on first run.
python read_icechunk.py --local /path/to/store.icechunk          # local store
python read_icechunk.py --bucket my-bucket --prefix path/to/store.ic
python read_icechunk.py --local /path/to/store.icechunk --explain # show evidence
#   --source <id> forces the model source for a CF-encoded GRIB2 store

python build_registry.py                   # rebuild the registry explicitly
python -m pytest tests/ -q                 # hermetic tests, no network
```

Store type (GRIB2-array / CF-encoded GRIB2 / NEXRAD radar) is detected
automatically.

## Results at a glance

| Product | Result | Why |
| --- | --- | --- |
| MRMS SBN product (e.g. 24-h QPE) | ✅ exact `YAUP06 KWNR 301800` | assigned a header in the MRMS SBN notices |
| RTMA/URMA field in the TINs | ✅ exact `LTIA98 KWBR 312300` | header pieces published in the NWS TINs |
| NEXRAD L3 SBN product (e.g. 165 DHC) | ✅ exact `SDUS8 KTLX 081617` | listed in the NOAAPort radar table |
| GFS/GEFS native 0.25° | ⚠️ parameter-level `YHPY99 KWBC` | native grid not disseminated; AWIPS-grid header reported with a caveat |
| HRRR native 3 km (CF-encoded) | ⚠️ parameter-level `YHCA73 KWBY` | same: HRRR's `KWBY` header reported with a caveat |
| RTMA/URMA field not in the TINs | ❌ unresolved | no NWS record assigns it a header |
| NEXRAD L3 not on the SBN (167/168) | ❌ unresolved | real product, never broadcast under a heading |
| NEXRAD Level II base data | ❌ unresolved | distributed as whole-volume files, never headered |

A ❌ reflects a product with no heading to find — not a coverage gap. Two sample
runs (full demo in [`docs/demo.md`](docs/demo.md)):

```
# Parameter-level (HRRR, native 3 km):
$ python read_icechunk.py --local /efs/cirrus_test_data/HRRR-sample.icechunk --limit 1
WMO: YHCA73 KWBY 160700
     product     : HGT
     match       : parameter-level (see note)
     note        : NWS assigns this to the field on grid 'hrrr_awips_184_2p5km_lambert';
                   the archive is the native file grid, not disseminated under a WMO header
     authority   : ncep-hrrr-awips -> grib2_awips_hrrrf00.184:56

# Unresolved (NEXRAD L3 product 167, not broadcast):
$ python read_icechunk.py --local /efs/cirrus_test_data/KTLX_167_0.5_icechunk
UNRESOLVED: HC  (group /KTLX/167_HC)
     product code 167 is not disseminated on the SBN under a WMO heading
```

## Use as a library

```python
from cirrus_wmo import resolve_store, load_registry

registry = load_registry()
results  = resolve_store(local="/path/store.icechunk", registry=registry)
# or: resolve_store(bucket="my-bucket", prefix="path/to/store.ic", registry=registry)
# each result is a StoreResult (heading + provenance, or resolved=False + reasons)
```

It is also a [pygeoapi](https://pygeoapi.io) OGC API – Features provider
(`cirrus_wmo.pygeoapi_provider.provider.WMOHeaderProvider`): one geometryless
feature per product occurrence, resolved to its heading. Reference it by dotted
`name:` in a pygeoapi collection's `providers:` (no `PLUGINS` entry needed);
`data` is the store location (`s3://bucket/prefix` or a local path).

### Used by

`cirrus_wmo` is consumed as a library by `edr-nws-cirrus-prototype`, an NWS EDR
API **prototype / proof of concept** serving data available in CIRRUS (not a
production system). It calls `resolve_store()` per store at config-generation
time and surfaces the headings as EDR collection metadata — e.g.
<https://edr-api-c.mdl.nws.noaa.gov/edr/collections/hrrr_cloud_ceiling?f=json>.

## Registry & sources

The registry is a single SQLite file (`registry/registry.db`), built once from
pinned, hash-verified public documents; every lookup thereafter is offline. It is
build output and is **not** committed — `read_icechunk.py` builds it on first
run. `registry/sources.json` is the audit trail: it pins every upstream document
by tag and sha256, and the build refuses to proceed on a mismatch.

![registry schema](docs/registry_schema.png)

Three tables: **`source`** (one row per pinned document), **`entry`** (one row
per product→heading assignment; stores `TTAAII`/`CCCC` but **no time** — `YYGGgg`
is stamped from the data at resolve time; stored as a JSON blob since notice/
model/radar entries have different fields), and **`meta`** (build metadata).

| Source | What it provides |
| --- | --- |
| **tocgrib2 parm** (GFS·GEFS·AQM·HRRR) | NCEP config that stamps the WMO header onto each model GRIB2 product |
| **MRMS SBN notices** | header assignments for MRMS products, by name |
| **RTMA/URMA TINs** | the header pieces (`T2`/`A1`) for the analysis grids |
| **NOAAPort radar table** | which NEXRAD L3 products are broadcast, under which `SDUS` heading |
| **grib2io parameter tables** | what a field *is* (parameter/discipline) — identity, not assignment |
| **XR-09 office directory** | valid NWS office identifiers (CCCC), to sanity-check the originating office |

This is the **identity vs. assignment** split from "How it works", made concrete:
grib2io (and the WMO/GRIB2 code tables) answer *what a field is*; only the parm
files, notices, TINs, and radar table answer *which heading it gets*.

### Adding a source (what qualifies)

If you're looking for documents to extend the registry, the bar is specific: a
source must **map a product's identity to an actual WMO abbreviated heading
(`TTAAII`/`CCCC`)**. That is the only kind of statement that produces a heading.

- **Qualifies** — sources that record the human assignment: NCEP's `tocgrib2`
  parm files (the authoritative model→header config), the MRMS SBN notices, the
  RTMA/URMA TINs, the NOAAPort radar table. These say "this product is
  disseminated under *this* heading."
- **Does NOT qualify as a heading source** — WMO/GRIB2 code tables and parameter
  catalogs (including grib2io). They tell you *what a field is* (parameter,
  discipline, units), never *which heading it gets*. They're used only to decode
  identity so a heading source can be matched; on their own they resolve nothing.

The practical test: if a document doesn't contain `TTAAII`/`CCCC` strings tied to
products, it's an identity/reference source, not a heading source.

> **Why this exists.** The forward direction (NCEP's `tocgrib2` stamping a heading
> at dissemination) is already solved. This tool runs that lookup *in reverse*,
> for archived icechunk/zarr data whose heading was never applied or was stripped,
> recovering the assignment NCEP/NWS already made — with provenance.

## Project layout

| Path | Role |
| --- | --- |
| `read_icechunk.py` | CLI entry point; branches GRIB2-array vs CF-encoded GRIB2 vs radar |
| `resolve_store.py` | library form: resolves a store to structured result dicts |
| `wmo_header.py` | the resolver: match an identity to a header, or return `Unresolved` |
| `grib_identity.py` / `radar_identity.py` | read store metadata into a product identity |
| `build_registry.py` / `registry_db.py` | build and read/write the SQLite registry |
| `tocgrib2_parm.py` · `nws_notice.py` · `nexrad_radar.py` | parsers for each source format |

For a function-by-function trace of a resolve call through the actual Python, see
[`docs/CODE_WALKTHROUGH.md`](docs/CODE_WALKTHROUGH.md).
| `pygeoapi_provider/` | OGC API – Features provider exposing the resolver over HTTP |
| `registry/sources.json` | the pinned source manifest (the only hand-written data file) |
| `tools/` · `docs/` · `tests/` | dev utilities · diagrams/notes · hermetic tests |
