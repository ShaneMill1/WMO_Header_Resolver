# cirrus_wmo: WMO abbreviated heading resolver

Repository: https://github.com/ShaneMill1/WMO_Header_Resolver

Given a weather dataset in an icechunk/zarr store, `cirrus_wmo` reports the WMO
abbreviated heading (`TTAAII CCCC YYGGgg`) the product would be disseminated
under, or an explicit reason it has none. The heading isn't computable from the
data; it's a human allocation recorded in an authoritative NWS/NCEP document, and
the tool recovers it by matching the store's identity back to those documents.
Every `TTAAII`/`CCCC` it returns comes from a real record. Nothing is guessed, and
when nothing matches it says why.

```
$ python read_icechunk.py --local /path/to/mrms_store.icechunk
WMO: YAUP06 KWNR 301800
     product     : MultiSensor_QPE_24H_Pass2
     domain      : CONUS
     valid (UTC) : 2025-09-30T18:00
     authority   : nws-mrms-sbn -> MRMS-v12.2-supp
```

Supported: model output (GFS, GEFS, AQM, HRRR), MRMS, RTMA/URMA, and NEXRAD radar.

## Installation

Python 3.13 is recommended (what the project is tested against).

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt            # icechunk, xarray, zarr, numpy, pypdf
pip install -r requirements-dev.txt        # + pytest, to run the tests
```

`grib2io` is not a dependency: `build_registry.py` fetches and parses its
parameter tables at build time. Reading S3 stores needs AWS credentials in the
environment; `--local` stores need none. As an installed package the deps are
available via extras: `pip install "cirrus_wmo[store]"` (plus `[s3]`, `[build]`,
`[pygeoapi]`, `[dev]`).

## Usage

You have to say which store to resolve: a local path or an S3 bucket+prefix.
There is no default store.

```bash
# The registry builds itself on first run.
python read_icechunk.py --local /path/to/store.icechunk
python read_icechunk.py --bucket my-bucket --prefix path/to/store.ic
python read_icechunk.py --local /path/to/store.icechunk --explain  # show evidence
#   --source <id> forces the model for a CF-encoded GRIB2 store

python build_registry.py                   # rebuild the registry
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
| GFS/GEFS native 0.25° | ⚠️ parameter-level `YHPY99 KWBC` | native grid not disseminated; AWIPS-grid header with a caveat |
| HRRR native 3 km (CF-encoded) | ⚠️ parameter-level `YHCA73 KWBY` | same, against HRRR's `KWBY` headers |
| RTMA/URMA field not in the TINs | ❌ unresolved | no NWS record assigns it a header |
| NEXRAD L3 not on the SBN (167/168) | ❌ unresolved | real product, never broadcast under a heading |
| NEXRAD Level II base data | ❌ unresolved | distributed as whole-volume files, never headered |

A ❌ means there's no heading to find, not a coverage gap. Full demo in
[`docs/demo.md`](docs/demo.md); two samples:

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

## How it works

A heading has three parts:

```
YAUP06        KWNR          301800
└─ TTAAII     └─ CCCC       └─ YYGGgg
   product       originating   day/hour/minute
   designator    center        (the only part from the data)
```

`TTAAII` and `CCCC` are copied from a registry record; `YYGGgg` is the day, hour,
and minute from the store's own timestamp. So resolving is a lookup, not a
calculation: at build time, pinned NWS/NCEP/WMO documents are parsed into a local
SQLite registry (`registry.db`); at resolve time the store is opened read-only,
its metadata is read into a *product identity*, and that identity is matched
against the registry.

```mermaid
flowchart LR
    S[icechunk / zarr store] -->|read metadata| ID[product identity]
    ID -->|match| REG[(registry.db<br/>pinned NWS/NCEP docs)]
    REG -->|record found| H["heading<br/>TTAAII CCCC + YYGGgg from data"]
    REG -->|no record| U["Unresolved<br/>+ reason"]
```

The split that makes this work is **identity vs. assignment**. Identity is what a
field is (parameter, grid, level, forecast hour), which comes from the store's
metadata and is decoded with help from grib2io. Assignment is which heading NWS
gives it, which is a dissemination decision that lives only in the registry. The
resolver's job is to pin the identity precisely enough to find the one assignment
that matches. No GRIB library assigns headings; identity gets you to the right
registry row, and the row carries the header.

### Reading the store

An icechunk/zarr store is a tree of groups, each holding variables (data arrays)
and attributes (metadata). `cirrus_wmo` walks the groups and reads only the
attributes, never the data. From each variable's attributes (plus the group/root
attributes and the store path) it pulls the handful of fields that make up the
product identity:

- **GRIB2** (MRMS, GFS, HRRR, …): `short_name`, the grid (from the
  `grib_section3` array or a CF `spatial_ref` grid-mapping), the PDT fields
  (level, forecast hour, generating process), and the reference time.
- **NEXRAD radar**: `product_code`, `elevation_angle`, `site_id`, `scan_time`.
- **domain** (MRMS/analysis): read from the store path (e.g. `…conus…`), since
  the sample stores don't carry a domain attribute. This one is a heuristic.

### Worked example (MRMS)

```
1. IDENTIFY   short_name = "MultiSensor_QPE_24H_Pass2"   (variable attr)
              timestamp  = 2025-09-30T18:00              (coordinate)
              domain     = CONUS                         (from the store path)

2. MATCH      look up (name + domain) in the MRMS notice entries:
                 code = "YAUP06"   → TTAAII   (written by a human in the notice)
                 cccc = "KWNR"     → CCCC     (originating center, from the notice)

3. STAMP      YYGGgg = 301800   (day 30, 18:00, from the timestamp)

   → YAUP06 KWNR 301800
```

### How each source is matched

There's no single lookup key. Radar is matched by site and tilt, a model field by
grid and GRIB2 parameter, MRMS by product name. Each source uses the fields it
actually keys on, but the result is the same shape: one registry row whose
`TTAAII`/`CCCC` become the heading.

| Source | Matched on | Heading from |
| --- | --- | --- |
| **MRMS** (SBN notices) | normalized product name + domain | copy `code`→`TTAAII`, `cccc`→`CCCC` |
| **RTMA/URMA** (TINs) | parameter → `T2`, dataset\|res\|domain → `A1` | compose `TTAAII = T1+T2+A1+A2ii` |
| **GFS/GEFS/AQM/HRRR** (tocgrib2 parm) | grid + parameter + the PDT fields the record pins | copy `TTAAII`/`CCCC` from the parm record |
| **NEXRAD L3** (NOAAPort table) | `(product_code, elevation)` → mnemonic | `TTAAII` = `SDUS<tier>`; `CCCC` = site from the store |

> A **parm file** is NCEP's operational GRIBIDS config: a plain-text file (e.g.
> `grib2_awips_hrrrf00.184`) with one line per disseminated product, pairing a
> GRIB2 identity (grid + PDT fields) with the WMO heading NCEP assigns it.
> `tocgrib2` reads these to stamp headings onto outgoing products; this tool
> reads the same files to recover them. One line becomes one registry entry.

Three things are worth knowing about the GRIB2 path:

**The grid identifies the model.** "Grid" here means more than resolution and
projection: each disseminated model has its own grid, named for the model in the
registry (`gfs_awips_1p0deg_003`, `hrrr_awips_184_2p5km_lambert`). The store
carries the grid geometry; the resolver matches it to one named grid, and since
each model's grid is unique, that match tells you which model the field is from.
Matching then only looks at that grid's records, so GFS and HRRR never collide
even when their parameter, level, and forecast are identical. The model falls out
of the grid match; the stores don't carry a "model" attribute to read.

**The parameter is inferred, not stored.** GRIB2 keeps the field's `short_name`
but not its category/number, so those come from `short_name` via the grib2io
tables. A name that maps to more than one parameter is marked ambiguous and left
unresolved rather than guessed.

**Exact vs. parameter-level.** If the store's grid is a disseminated grid, the
match is exact and pins the model on its own. If the store is on a native,
non-disseminated grid (GFS 0.25°, HRRR 3 km), the grid can't pin the model, so the
tool reports the header NWS assigns to the same field on its disseminated grid,
marked parameter-level with a caveat. There the model has to come from `--source`
(or a scoped fallback); if it still can't be told apart, the result is
unresolved. The two GRIB2 encodings (`grib_section3` array vs. CF metadata) feed
the same matcher once grid, parameter, level, and forecast are in hand.

For the same path traced function by function through the code, see
[`docs/CODE_WALKTHROUGH.md`](docs/CODE_WALKTHROUGH.md).

## Registry & sources

The registry is a single SQLite file (`registry/registry.db`), built once from
pinned, hash-verified public documents; every lookup after that is offline. It's
build output and is not committed — `read_icechunk.py` builds it on first run.
`registry/sources.json` pins every upstream document by tag and sha256, and the
build stops on a mismatch.

![registry schema](docs/registry_schema.png)

Three tables: `source` (one row per pinned document), `entry` (one row per
product→heading assignment; holds `TTAAII`/`CCCC` but no time, since `YYGGgg`
comes from the data; stored as JSON because notice/model/radar entries have
different fields), and `meta` (build metadata).

| Source | What it provides |
| --- | --- |
| **tocgrib2 parm** (GFS·GEFS·AQM·HRRR) | NCEP config that stamps the WMO header onto each model GRIB2 product |
| **MRMS SBN notices** | header assignments for MRMS products, by name |
| **RTMA/URMA TINs** | the header pieces (`T2`/`A1`) for the analysis grids |
| **NOAAPort radar table** | which NEXRAD L3 products are broadcast, under which `SDUS` heading |
| **grib2io parameter tables** | what a field *is* (parameter/discipline) — identity, not assignment |
| **XR-09 office directory** | valid NWS office identifiers, to sanity-check the originating office |

### Adding a source

To extend the registry, a source has to map a product's identity to an actual WMO
heading (`TTAAII`/`CCCC`) — that's the only kind of document that produces a
heading. The parm files, MRMS notices, RTMA/URMA TINs, and the NOAAPort radar
table all do this. WMO/GRIB2 code tables and parameter catalogs (grib2io
included) do not: they describe what a field is, and are used only to decode
identity so a heading source can be matched. Quick test: if a document doesn't
contain `TTAAII`/`CCCC` codes tied to products, it's a reference source, not a
heading source.

The forward direction of all this — NCEP's `tocgrib2` stamping a heading at
dissemination — is already solved. This tool runs the lookup in reverse, for
archived data whose heading was never applied or was stripped off.

## Use as a library

```python
from cirrus_wmo import resolve_store, load_registry

registry = load_registry()
results  = resolve_store(local="/path/store.icechunk", registry=registry)
# or: resolve_store(bucket="my-bucket", prefix="path/to/store.ic", registry=registry)
# each result is a StoreResult (heading + provenance, or resolved=False + reasons)
```

It's also a [pygeoapi](https://pygeoapi.io) OGC API – Features provider
(`cirrus_wmo.pygeoapi_provider.provider.WMOHeaderProvider`): one geometryless
feature per product occurrence. Reference it by dotted `name:` in a collection's
`providers:` (no `PLUGINS` entry needed); `data` is the store location.

`cirrus_wmo` is used as a library by `edr-nws-cirrus-prototype`, a proof-of-concept
NWS EDR API exploring how data of the kind held in CIRRUS could be exposed. It is
not connected to live CIRRUS and is not a production system; it runs against
sample icechunk stores. It calls `resolve_store()` per store and surfaces the
headings as EDR collection metadata, e.g.
<https://edr-api-c.mdl.nws.noaa.gov/edr/collections/hrrr_cloud_ceiling?f=json>.

## Project layout

| Path | Role |
| --- | --- |
| `read_icechunk.py` | CLI entry point; branches GRIB2-array vs CF-encoded GRIB2 vs radar |
| `resolve_store.py` | library form: resolves a store to structured result dicts |
| `wmo_header.py` | the resolver: match an identity to a header, or return `Unresolved` |
| `grib_identity.py` / `radar_identity.py` | read store metadata into a product identity |
| `build_registry.py` / `registry_db.py` | build and read/write the SQLite registry |
| `tocgrib2_parm.py` · `nws_notice.py` · `nexrad_radar.py` | parsers for each source format |
| `pygeoapi_provider/` | OGC API – Features provider exposing the resolver over HTTP |
| `registry/sources.json` | the pinned source manifest (the only hand-written data file) |
| `tools/` · `docs/` · `tests/` | dev utilities · diagrams/notes · hermetic tests |

For a function-by-function trace of a resolve call through the Python, see
[`docs/CODE_WALKTHROUGH.md`](docs/CODE_WALKTHROUGH.md).
