"""Decode WMO abbreviated headings (TTAAii CCCC) into human-readable parts.

This is the *reverse* of what the resolver does. The resolver recovers which
heading a product is disseminated under; this module explains what a heading's
characters mean, using the generic WMO GTS designator tables (Table A for T1,
B for T2, C for A1/A2, D for ii) as transcribed in the wis2-node project and
vendored under ``registry/gts_tables`` with a sha256-pinned manifest.

Guarantees, matching the resolver's "accurate or nothing" stance:

* Decoding **never selects or changes a heading**. It only annotates one the
  registry already resolved.
* A part with no table, or whose code is not in its table, is reported with
  ``meaning: None`` and a note. Nothing is guessed.
* The vendored tables are verified against the manifest hashes at load time.
* The generic WMO meaning is not always how a national centre uses a
  designator (e.g. NCEP's ``YACA50`` is ``DPT 500 mb`` although T2 ``A`` reads
  "Radar data" in Table B2). The registry record a heading traces to stays the
  authority; this module only describes the generic table reading.

Public entry points:

* :func:`decode_heading` -- one ``TTAAii`` (+ optional ``CCCC``).
* :func:`decode_product` -- all headings of one product, with parts that are the
  same across headings factored out (so ``T1/T2/A1`` appear once, ``ii``/``A2``
  appear per heading where they vary).
* :func:`structure_issues` -- table-coverage problems for one decoded heading
  (a list of ``{part, code, kind, text}``), used by the registry cross-check in
  :mod:`check_headings`.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import threading
from pathlib import Path
from typing import Optional

import yaml

TABLE_DIR = Path(__file__).with_name("registry") / "gts_tables"

DECODE_NOTE = (
    "Meanings are the generic WMO GTS designator tables. A national centre can "
    "assign a designator differently, so the registry record named by "
    "'authority' remains the authoritative assignment for this heading."
)

# Entry fields that carry mappings or machinery rather than the meaning.
_NON_MEANING_KEYS = {
    "type", "topic", "metadata", "index", "regex", "code_form",
    "T1T2", "T2", "T2A1", "A1", "A2", "A1A2", "ii",
}


class GtsTableError(RuntimeError):
    """The vendored GTS tables are missing or do not match the manifest."""


class _StrLoader(yaml.SafeLoader):
    """YAML loader that keeps every scalar a string.

    Standard YAML turns an unquoted ``NO:`` (Norway, in Table C1) into the
    boolean ``False`` and ``01`` into an int; designator codes must stay text.
    """


_StrLoader.yaml_implicit_resolvers = {}


class _Tables:
    def __init__(self, manifest: dict, tables: dict, offices: dict):
        self.manifest = manifest
        self.tables = tables      # file name -> parsed YAML mapping
        self.offices = offices    # CCCC -> office row
        commit = (manifest.get("source") or {}).get("commit") or ""
        self.source = f"{manifest.get('id', 'gts-tables')}@{commit[:10]}"


_lock = threading.Lock()
_cached: Optional[_Tables] = None


def get_tables() -> _Tables:
    """Load (once) and verify the vendored tables against the manifest."""
    global _cached
    if _cached is not None:
        return _cached
    with _lock:
        if _cached is not None:
            return _cached
        manifest_path = TABLE_DIR / "manifest.json"
        if not manifest_path.is_file():
            raise GtsTableError(f"GTS table manifest not found: {manifest_path}")
        manifest = json.loads(manifest_path.read_text())

        tables: dict = {}
        offices: dict = {}
        for name, want in (manifest.get("files_sha256") or {}).items():
            path = TABLE_DIR / name
            if not path.is_file():
                raise GtsTableError(f"GTS table missing: {name}")
            raw = path.read_bytes()
            got = hashlib.sha256(raw).hexdigest()
            if got != want:
                raise GtsTableError(
                    f"GTS table {name} does not match the manifest sha256 "
                    f"(expected {want[:12]}..., got {got[:12]}...); refusing to "
                    f"use an unpinned table"
                )
            if name.endswith((".yml", ".yaml")):
                tables[name] = yaml.load(raw.decode("utf-8"), Loader=_StrLoader) or {}
            elif name == "CCCC-Station.csv":
                rows = csv.DictReader(raw.decode("utf-8").splitlines())
                offices = {r["cccc"]: r for r in rows if r.get("cccc")}
        _cached = _Tables(manifest, tables, offices)
        return _cached


# ---------------------------------------------------------------------------
# Table access
# ---------------------------------------------------------------------------


def _label(file_name: str) -> str:
    """'gts-b1-f.yml' -> 'Table B1-F'; 'gts-a.yml' -> 'Table A'."""
    stem = file_name[len("gts-"):] if file_name.startswith("gts-") else file_name
    stem = stem.rsplit(".", 1)[0]
    return f"Table {stem.upper()}"


def _meaning(entry) -> Optional[str]:
    """The human meaning of one table entry, whatever its field is called."""
    if entry is None:
        return None
    if isinstance(entry, str):
        return entry.strip() or None
    if isinstance(entry, dict):
        for key in ("desc", "name"):
            val = entry.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for key, val in entry.items():
            if key in _NON_MEANING_KEYS:
                continue
            if isinstance(val, str) and val.strip():
                return val.strip()
        # Some tables (e.g. D3-FA) keep the description in 'type'. A bare
        # 'TBD' placeholder is not a meaning.
        val = entry.get("type")
        if isinstance(val, str) and val.strip() and val.strip().upper() != "TBD":
            return val.strip()
    return None


def _part(tables: _Tables, table_file: Optional[str], code: str,
          no_table_note: str) -> dict:
    """Decode one designator against one table file."""
    part = {"code": code, "meaning": None, "table": None}
    if not table_file:
        part["note"] = no_table_note
        return part
    part["table"] = _label(table_file)
    table = tables.tables.get(table_file)
    if table is None:
        part["note"] = f"{table_file} is not available in the source tables"
        return part
    entry = table.get(code)
    if entry is None:
        part["note"] = f"{code!r} is not listed in {part['table']}"
        return part
    part["meaning"] = _meaning(entry)
    if part["meaning"] is None:
        part["note"] = f"{part['table']} has an entry for {code!r} but no description"
    elif re.match(r"(?i)^(unassigned|reserved)", part["meaning"]):
        part["note"] = f"{part['table']} lists this designator as unassigned"
    return part


# ---------------------------------------------------------------------------
# Decoding
# ---------------------------------------------------------------------------


def decode_heading(ttaaii: str, cccc: Optional[str] = None) -> Optional[dict]:
    """Decode one ``TTAAii`` (and optionally its ``CCCC``).

    Returns ``None`` when ``ttaaii`` is too short to contain T1T2A1A2. Radar
    headings carry only the ``SDUS<tier>`` prefix (the final ``ii`` is
    per-site), so a one-character ``ii`` is tolerated and simply not decoded.
    """
    tables = get_tables()
    code = (ttaaii or "").strip().upper()
    if len(code) < 4:
        return None
    t1, t2, a1, a2 = code[0], code[1], code[2], code[3]
    ii = code[4:6]

    parts: dict = {}
    spec = (tables.tables.get("gts-a.yml") or {}).get(t1)

    t1_part = {"code": t1, "meaning": None, "table": "Table A"}
    if isinstance(spec, dict):
        t1_part["meaning"] = spec.get("name")
    else:
        t1_part["note"] = f"T1 {t1!r} is not defined in the source tables"
    parts["T1"] = t1_part

    if not isinstance(spec, dict):
        # No table family for this T1: report the remaining codes undecoded.
        parts["T2"] = {"code": t2, "meaning": None, "table": None}
        parts["A1"] = {"code": a1, "meaning": None, "table": None}
        parts["A2"] = {"code": a2, "meaning": None, "table": None}
        if len(ii) == 2:
            parts["ii"] = {"code": ii, "meaning": None, "table": None}
    else:
        if spec.get("T2A1"):
            # BUFR-style: one table keyed by the T2+A1 pair.
            pair = _part(tables, spec["T2A1"], t2 + a1,
                         "no T2A1 table for this T1 in the source")
            parts["T2A1"] = pair
        else:
            parts["T2"] = _part(tables, spec.get("T2"), t2,
                                f"no T2 table defined for T1={t1} in the source")
        if spec.get("A1A2"):
            parts["A1A2"] = _part(tables, spec["A1A2"], a1 + a2,
                                  "no A1A2 table for this T1 in the source")
        else:
            if not spec.get("T2A1"):
                parts["A1"] = _part(tables, spec.get("A1"), a1,
                                    f"no A1 table defined for T1={t1} in the source")
            parts["A2"] = _part(tables, spec.get("A2"), a2,
                                f"no A2 table defined for T1={t1} in the source")
        ii_spec = spec.get("ii")
        if len(ii) == 2:
            if isinstance(ii_spec, str) and ii_spec.endswith(".yml"):
                parts["ii"] = _part(tables, ii_spec, ii, "")
            else:
                parts["ii"] = {"code": ii, "meaning": None, "table": None,
                               "note": f"no ii table defined for T1={t1} in the source"}

    out = {"ttaaii": code, "parts": parts, "wis2": _wis2(tables, spec, t2)}
    if cccc:
        row = tables.offices.get(cccc.strip().upper())
        office = None
        if row:
            office = {k: row[k] for k in ("city", "province", "country", "type")
                      if row.get(k)}
        out["originator"] = {"cccc": cccc.strip().upper(), "office": office}
    return out


def _wis2(tables: _Tables, spec, t2: str) -> Optional[dict]:
    """WIS2 topic for this T1/T2, only where the source table gives one."""
    if not isinstance(spec, dict) or not spec.get("T2"):
        return None
    table = tables.tables.get(spec["T2"]) or {}
    entry = table.get(t2)
    if isinstance(entry, dict) and entry.get("topic"):
        return {
            "topic": entry["topic"],
            "metadata": entry.get("metadata"),
            "source": "wis2-node mapping (project mapping, not WMO authority)",
        }
    return None


def _check_ii(part: dict, level) -> str:
    """Compare the table's reading of ``ii`` with the level in the data."""
    meaning = part.get("meaning")
    if level is None:
        return "no vertical level in the data to compare"
    m = re.match(r"^\s*0*(\d+)\s*hPa\b", meaning or "")
    if not m:
        return "table reading is not a pressure level; not compared"
    hpa = int(m.group(1))
    try:
        lvl = float(level)
    except (TypeError, ValueError):
        return "data level is not numeric; not compared"
    if abs(lvl - hpa * 100) < 1e-6 or abs(lvl - hpa) < 1e-6:
        return f"matches the data level ({hpa} hPa)"
    return f"table reads {hpa} hPa; data level is {level:g} (not corroborated)"


def decode_product(entries: list) -> Optional[dict]:
    """Decode every heading of one product.

    ``entries`` are the product's heading records,
    ``{"heading": "YHCA50 KWBY", "level": ..., "forecast_hour": ...}``. Parts
    that are identical across all headings (typically T1, T2, A1) are returned
    once under ``parts``; parts that vary (typically A2 and ii) are returned
    per heading under ``per_heading`` (a list parallel to ``entries``), with any
    ``table``/``note`` shared by every heading hoisted to ``varying_parts``.

    Returns ``None`` if nothing could be decoded.
    """
    decoded = []
    for e in entries:
        tt, _, cc = (e.get("heading") or "").partition(" ")
        d = decode_heading(tt, cc or None)
        if d is not None and "ii" in d["parts"]:
            d["parts"]["ii"]["check"] = _check_ii(d["parts"]["ii"], e.get("level"))
        decoded.append(d)
    if not decoded or any(d is None for d in decoded):
        return None

    names: list = []
    for d in decoded:
        for n in d["parts"]:
            if n not in names:
                names.append(n)

    common: dict = {}
    per: list = [dict() for _ in decoded]
    for n in names:
        vals = [d["parts"].get(n) for d in decoded]
        if all(v == vals[0] for v in vals):
            common[n] = vals[0]
        else:
            for i, v in enumerate(vals):
                if v is not None:
                    per[i][n] = v

    # For parts that vary per heading, state a table/note that is identical for
    # every heading once, instead of repeating it on each heading.
    varying: dict = {}
    for n in names:
        present = [p[n] for p in per if n in p]
        if not present:
            continue
        info = {}
        for key in ("table", "note"):
            vals = {json.dumps(v.get(key)) for v in present}
            if len(vals) == 1 and present[0].get(key) is not None:
                info[key] = present[0][key]
                for v in present:
                    v.pop(key, None)
        if info:
            varying[n] = info

    first = decoded[0]
    wis2 = first["wis2"] if all(d["wis2"] == first["wis2"] for d in decoded) else None
    originators = {json.dumps(d.get("originator"), sort_keys=True) for d in decoded}
    originator = first.get("originator") if len(originators) == 1 else None

    result = {"parts": common, "source": get_tables().source, "note": DECODE_NOTE}
    if varying:
        result["varying_parts"] = varying
    if originator:
        result["originator"] = originator
    return {"decoded": result, "per_heading": per, "wis2": wis2}


# ---------------------------------------------------------------------------
# Registry cross-check support
# ---------------------------------------------------------------------------


def structure_issues(decoded: dict) -> list:
    """Table-coverage problems for one decoded heading (empty list = clean).

    Reports parts the source tables cannot explain. It never says a heading is
    wrong: a heading comes from an authoritative record, and a gap here means
    the generic tables are incomplete or the centre uses a designator locally.
    """
    issues = []
    for name, part in decoded["parts"].items():
        note = part.get("note")
        meaning = part.get("meaning")
        if name == "T1" and meaning is None:
            kind = "t1_undefined"
        elif part.get("table") is None and meaning is None:
            # No table family was available for this part.
            kind = "no_table"
        elif meaning is None and note and "is not listed" in note:
            kind = "not_listed"
        elif meaning is None:
            kind = "no_description"
        elif note and "unassigned" in note:
            kind = "unassigned"
        else:
            continue
        issues.append({"part": name, "code": part["code"], "kind": kind,
                       "text": note or f"{name} {part['code']!r}: no meaning"})
        if kind == "t1_undefined":
            # Every other part is undecodable as a consequence; report the cause only.
            break
    return issues
