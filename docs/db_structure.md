# cirrus_wmo registry database — structure

Snapshot of `registry.db` (68 MB, 11 sources, 65,467 entries).

The registry is a single SQLite file produced by `build_registry.py` from the pinned sources in `registry/sources.json`. It is build output (not committed). Every lookup the resolver does is an offline read against this file.

## Schema

Three tables. Entries are stored as JSON blobs rather than typed columns because the entry kinds (notice / parm / radar) have different fields; matching is done in Python against the full dict, so a parser gaining a field does not force a schema migration.

```sql
CREATE TABLE entry (
    rowid     INTEGER PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES source(id),
    kind      TEXT NOT NULL,
    data      TEXT NOT NULL            -- JSON
);
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE source (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    entry_count INTEGER NOT NULL,
    manifest    TEXT NOT NULL          -- JSON
);
CREATE INDEX idx_entry_source ON entry(source_id);
```

## `meta`

| key | value |
| --- | --- |
| `schema_version` | `1` |

## `source` inventory

One row per pinned document. `manifest` holds the non-row data for that source (code tables, grid specs, CCCC lists, composition tables). Sources whose data lives entirely in the manifest have `entry_count = 0`.

| id | kind | entry rows |
| --- | --- | ---: |
| `nws-xr09-ccc-nodes` | `cccc_directory` | 0 |
| `grib2io-param-tables` | `grib2_param_table` | 0 |
| `nws-noaaport-radar` | `nexrad_radar` | 96 |
| `nws-rtma-urma` | `nws_analysis_header` | 0 |
| `nws-xr04-awips-xref` | `nws_awips_xref` | 0 |
| `nws-mrms-sbn` | `nws_notice` | 150 |
| `ncep-aqm-awips` | `tocgrib2_parm` | 884 |
| `ncep-gefs-awips` | `tocgrib2_parm` | 420 |
| `ncep-gfs-awips` | `tocgrib2_parm` | 60,922 |
| `ncep-hrrr-awips` | `tocgrib2_parm` | 2,995 |
| `wmo-grib2-code-tables` | `wmo_code_table` | 0 |

## `entry` — one representative row per kind

Each `entry.data` is a JSON object. The three kinds carry different fields; the shared invariant is that `TTAAII`/`CCCC` come from the record and the timestamp (`YYGGgg`) is stamped from the data at resolve time, never stored here.

### `kind = nexrad_radar` (e.g. source `nws-noaaport-radar`)

```json
{
  "product_code": 2,
  "rpg_header": "GSM",
  "nnn": "GSM",
  "t1t2": "NX",
  "tier": "6",
  "ttaaii_prefix": "NXUS6",
  "elevation": "Elevation Angle Not Applicable",
  "elevation_values": [],
  "radar_kind": "WSR-88D",
  "source_id": "nws-noaaport-radar",
  "source_doc": "noaaport-radar-products",
  "source_raw": "General Status Message 2/GSM NXUS6i cccc GSM xxx Elevation Angle Not Applicable"
}
```

### `kind = nws_notice` (e.g. source `nws-mrms-sbn`)

```json
{
  "code": "YAUC01",
  "cccc": "KWNR",
  "domain": "CONUS",
  "a1": "U",
  "description": "Composite Reflectivity",
  "status": null,
  "layout": "A",
  "product_names": [],
  "usable_for_matching": false,
  "ambiguous": false,
  "ambiguity_reason": "",
  "candidates": [],
  "annotation_qualifier": "",
  "source_id": "nws-mrms-sbn",
  "source_doc": "TIN14-49",
  "source_raw": "YAUC01 Composite Reflectivity"
}
```

### `kind = tocgrib2_parm` (e.g. source `ncep-hrrr-awips`)

```json
{
  "ttaaii": "YHCA99",
  "cccc": "KWBY",
  "grid": "hrrr_awips_184_2p5km_lambert",
  "desc": "HGT      1000 mb",
  "pdtn": 0,
  "pdt": {
    "parameterCategory": 3,
    "parameterNumber": 5,
    "typeOfGeneratingProcess": 2,
    "backgroundGeneratingProcessIdentifier": 0,
    "generatingProcessIdentifier": 83,
    "hoursAfterDataCutoff": 0,
    "minutesAfterDataCutoff": 0,
    "indicatorOfUnitOfTimeRange": 1,
    "forecastTime": 0,
    "typeOfFirstFixedSurface": 100,
    "scaleFactorOfFirstFixedSurface": 0,
    "scaledValueOfFirstFixedSurface": 100000,
    "typeOfSecondFixedSurface": 255,
    "scaleFactorOfSecondFixedSurface": 0,
    "scaledValueOfSecondFixedSurface": 0
  },
  "cycle": null,
  "source_id": "ncep-hrrr-awips",
  "source_file": "grib2_awips_hrrrf00.184",
  "source_line": 1,
  "source_raw": "&GRIBIDS DESC=' HGT      1000 mb ',WMOHEAD='YHCA99 KWBY',PDTN= 0 ,PDT=  3 5 2 0 83 0 0 1 0 100 0 100000 255 0 0 /"
}
```

## `source.manifest` — one representative per kind

The `source` descriptor block is shown in full; other top-level keys are summarized by size to keep this export compact.

### `kind = cccc_directory` (source `nws-xr09-ccc-nodes`)

```json
{
  "top_level_keys": [
    "cccc_to_ccc",
    "entry_count",
    "files",
    "source",
    "valid_cccc"
  ],
  "source": {
    "id": "nws-xr09-ccc-nodes",
    "kind": "cccc_directory",
    "authority": "NWS COMMS-ID message XR-09: the CCC-node to four-letter CCCC office-identifier list (NWS Communications Identifier Implementation Plan). Used to validate that an emitted CCCC is a real NWS office/originating identifier.",
    "url": "https://www.weather.gov/source/datamgmt/xr09_CCC_NODES_List.html",
    "note": "Tab-delimited CCC<TAB>KCCCC rows. Provides the authoritative set of valid CCCC codes; the tool warns (does not fail) if a resolved header carries a CCCC absent from this set, since national-center codes (KWBC, KWNR, KWBK) are not WFO nodes and legitimately may not appear.",
    "sha256": "e331930ebad30a71948b0c4a252e6e37bb07856ec06686e7af4f12af7a7dd2cb"
  },
  "files (list)": "1 items",
  "entry_count": 0,
  "cccc_to_ccc (dict)": "134 keys",
  "valid_cccc (list)": "134 items"
}
```

### `kind = grib2_param_table` (source `grib2io-param-tables`)

```json
{
  "top_level_keys": [
    "entry_count",
    "files",
    "param_abbrev",
    "param_abbrev_ambiguous",
    "source"
  ],
  "source": {
    "id": "grib2io-param-tables",
    "kind": "grib2_param_table",
    "authority": "NOAA-MDL grib2io GRIB2 parameter tables (section 4.2), the authoritative discipline/category/number to NCEP-abbreviation mapping. Used to identify what a field IS from its short_name; it does not carry WMO header allocations.",
    "repo": "NOAA-MDL/grib2io",
    "tag": "v2.8.2",
    "tarball": "https://github.com/NOAA-MDL/grib2io/archive/refs/tags/v2.8.2.tar.gz",
    "tarball_sha256": "49bf52c47eea213463724c909370c7b1f804602524f9cbde4ff9ff5ce79109ab",
    "table_dir": "src/grib2io/tables"
  },
  "files (list)": "8 items",
  "entry_count": 0,
  "param_abbrev (dict)": "1700 keys",
  "param_abbrev_ambiguous (dict)": "80 keys"
}
```

### `kind = nexrad_radar` (source `nws-noaaport-radar`)

```json
{
  "top_level_keys": [
    "entry_count",
    "files",
    "source"
  ],
  "source": {
    "id": "nws-noaaport-radar",
    "kind": "nexrad_radar",
    "authority": "NWS 'Radar Products Through the NOAAPort Satellite Broadcast' table (WSR-88D and TDWR products). The authoritative public record of which NEXRAD Level III products are disseminated on the SBN and under what WMO heading (SDUS<tier>). Products defined in the WSR-88D ICD but absent from this table (e.g. super-res codes 167/168) are not disseminated and correctly resolve to no heading. Level II base data is not on this table at all (distributed as whole-volume files via LDM/FTP).",
    "matching": "by product code + elevation angle -> NNN mnemonic -> SDUS<tier> heading; CCCC/site is per-site and supplied from the store's site_id at resolve time, not from the table."
  },
  "files (list)": "1 items",
  "entry_count": 96
}
```

### `kind = nws_analysis_header` (source `nws-rtma-urma`)

```json
{
  "top_level_keys": [
    "a2ii",
    "analysis_domain_a1",
    "analysis_param_t2",
    "cccc",
    "entry_count",
    "files",
    "source",
    "t1"
  ],
  "source": {
    "id": "nws-rtma-urma",
    "kind": "nws_analysis_header",
    "authority": "NWS TIN 11-42 / TIN 13-39 WMO header assignments for RTMA/URMA analysis grids (CCCC=KWBR). Curated with per-entry source quotes; the curated table and its pinned document hashes live in registry/rtma_urma_headers.json.",
    "cccc": "KWBR",
    "t1": "L",
    "a2ii": "A98",
    "curated_file": "rtma_urma_headers.json"
  },
  "files (list)": "2 items",
  "entry_count": 0,
  "analysis_param_t2 (dict)": "10 keys",
  "analysis_domain_a1 (dict)": "8 keys",
  "cccc": "KWBR",
  "t1": "L",
  "a2ii": "A98"
}
```

### `kind = nws_awips_xref` (source `nws-xr04-awips-xref`)

```json
{
  "top_level_keys": [
    "awips_xref",
    "entry_count",
    "files",
    "source"
  ],
  "source": {
    "id": "nws-xr04-awips-xref",
    "kind": "nws_awips_xref",
    "authority": "NWS COMMS-ID message XR-04: cross-reference of AWIPS product category (NNN) to WMO heading components (T1T2 and ii) with description. The authoritative AWIPS-PIL to WMO-header crossover.",
    "url": "https://www.weather.gov/source/datamgmt/xr04_X_ref_by_NNN.html",
    "note": "Tab-delimited NNN<TAB>TT<TAB>ii<TAB>DESCRIPTION. TT may be multi-valued (e.g. 'NO/WO'); ii is often a placeholder (4i/5i/ce/it) rather than a fixed number. Loaded as a reference/validation table, not a resolver: it lets the tool cross-check a text product's NNN/PIL against the WMO heading it carries.",
    "sha256": "34cc283d3d6941b633882b9273ea38f911d226e2eb08867a2d8513bf61ffc53f"
  },
  "files (list)": "1 items",
  "entry_count": 0,
  "awips_xref (dict)": "556 keys"
}
```

### `kind = nws_notice` (source `nws-mrms-sbn`)

```json
{
  "top_level_keys": [
    "conflicts",
    "entry_count",
    "files",
    "source"
  ],
  "source": {
    "id": "nws-mrms-sbn",
    "kind": "nws_notice",
    "authority": "NWS notices publishing MRMS WMO header assignments on the SBN. MRMS headers are applied by the IDP application rather than tocgrib2, so there is no operational parm file to read; these notices are the authoritative public record.",
    "matching": "by product name and domain (the notices identify products by name, not by GRIB2 template identity)",
    "domain_from": "The A1 (3rd) character of the code encodes the domain (U=CONUS, A=Alaska, H=Hawaii, G=Guam, C=Caribbean). Where a document also states a domain label, the two are cross-checked and disagreement aborts the build.",
    "cccc": "KWNR",
    "cccc_declared_by": "TIN14-49",
    "known_source_defects": [
      {
        "code": "YAUS06",
        "document": "MRMS-v12.2-supp",
        "observed": "PrecipFlag is annotated '*On SBN with WMO code YAUS06 (CONUS)*'",
        "problem": "YAUS06 designates Mid-Level Rotation Tracks per TIN 14-49, PNS 20-86 and the v12.1 SCN; PrecipFlag is YAUP01. The v12.2 supplemental appears to contain a typo.",
        "handling": "Detected automatically: YAUS06 is associated with two unrelated product families within the same document, so the build marks the code unusable rather than choosing between them. PrecipFlag therefore resolves to no header."
      }
    ]
  },
  "files (list)": "4 items",
  "entry_count": 150,
  "conflicts (dict)": "5 keys"
}
```

### `kind = tocgrib2_parm` (source `ncep-aqm-awips`)

```json
{
  "top_level_keys": [
    "entry_count",
    "files",
    "source"
  ],
  "source": {
    "id": "ncep-aqm-awips",
    "kind": "tocgrib2_parm",
    "authority": "NCEP Air Quality Model (AQM/CMAQ) dissemination configuration (NOAA-EMC/AQM-utils parm/wmo, the tocgrib2 config that stamps WMO headers on AQM AWIPS products). CCCC=KWBP.",
    "repo": "NOAA-EMC/AQM-utils",
    "tag": "production/AQMv7.0.13",
    "tarball": "https://github.com/NOAA-EMC/AQM-utils/archive/refs/tags/production/AQMv7.0.13.tar.gz",
    "tarball_sha256": "91bb55a46a0b4406309cdeb5429a9d60ad54705e274391e2dcd8fb42a7f59ea6",
    "parm_dir": "parm/wmo",
    "tocgrib2_reference": {
      "repo": "NOAA-EMC/NCEPLIBS-grib_util",
      "path": "src/tocgrib2/tocgrib2.F90",
      "namelist": "GRIBIDS",
      "header_assembly": "CALL MAKWMO(WMOHEAD(1:6), dayofmonth, hourofday, WMOHEAD(8:11), WMOHDR)",
      "pdt_wildcard_default": "PDT=-9999 is set before each namelist READ, so PDT slots a record does not supply are wildcards"
    },
    "grid_binding": {
      "derived_from": "parm-file suffix (the AWIPS dissemination script is not in this public repo)",
      "how": "AQM parm files are named grib2_aqm_*.tCCz.<grid>, where <grid> is the NCEP grid number (196=Hawaii 2.5km, 198=Alaska 6km, 227=5km Lambert CONUS). The grid is bound by that suffix. Unlike GFS/GEFS, the A1 character does NOT uniquely encode the grid here (it encodes the averaging period), so no expect_a1 cross-check is declared; grids are matched by GRIB2 Section 3 template + dimensions instead.",
      "parm_file_selection": [
        "grib2_aqm_*.<grid>  where <grid> in {196,198,227}"
      ],
      "cross_check": "Grid matched by gridDefinitionTemplateNumber + Ni + Nj against the archive's grib_section3. The three AQM grids have distinct dimensions so this is unambiguous. 'SUPER WMO HEADER' sentinel rows are dropped.",
      "cross_check_reference": "https://www.nco.ncep.noaa.gov/pmb/docs/grib2/grib2_doc/awips/appendixa.html",
      "grids": [
        {
          "name": "aqm_conus_227_5km_lambert",
          "file_glob": "grib2_aqm*.227",
          "a1_meaning_on388": "227 - 5 km Lambert Conformal CONUS",
          "section3": {
            "gridDefinitionTemplateNumber": 30,
            "Ni": 1473,
            "Nj": 1025
          }
        }
      ],
      "unbound": [
        {
          "file_glob": "grib2_aqm*.196",
          "reason": "NCEP grid 196 (2.5 km Hawaii). Header records are recorded, but the exact Section 3 dimensions were not verified against a real store, so no matchable section3 binding is asserted (would risk a wrong dimension). Add dimensions once a Hawaii AQM store is available."
        },
        {
          "file_glob": "grib2_aqm*.198",
          "reason": "NCEP grid 198 (6.0 km Alaska). Same as 196: recorded but not bound with verified dimensions."
        }
      ]
    }
  },
  "files (list)": "56 items",
  "entry_count": 884
}
```

### `kind = wmo_code_table` (source `wmo-grib2-code-tables`)

```json
{
  "top_level_keys": [
    "code_tables",
    "entry_count",
    "files",
    "source"
  ],
  "source": {
    "id": "wmo-grib2-code-tables",
    "kind": "wmo_code_table",
    "authority": "WMO GRIB2 code tables, machine-readable, maintained by the WMO Infrastructure Commission (wmo-im). Used to translate the decoded metadata strings held in the archives back into the GRIB2 numeric codes that the tocgrib2 parm records are keyed on.",
    "repo": "wmo-im/GRIB2",
    "ref": "master",
    "note": "Archive metadata renders these meanings with extra unit suffixes, e.g. 'Specified Height Level Above Ground (m)' for 'Specific height level above ground'. Lookups normalize case, whitespace and trailing parenthetical suffixes; a string that does not resolve to exactly one code is treated as unresolvable rather than guessed."
  },
  "files (list)": "3 items",
  "entry_count": 0,
  "code_tables (dict)": "3 keys"
}
```

## Sample database

`registry_sample.db` is a tiny SQLite file with the identical schema and a few rows per source, openable in any SQLite viewer (`sqlite3 registry_sample.db`) to inspect the real shape without the full build output.

