"""Cross-check every heading in the registry against the GTS designator tables.

Decodes each distinct ``TTAAii`` the registry can emit and reports where the
generic WMO tables cannot explain it, plus, for NCEP parm records, whether the
level that ``ii`` reads as (Table D2) agrees with the level in the record's own
``DESC`` text (e.g. ``HGT 1000 mb`` with ``ii=99``).

This is a *report only*. It never changes the registry and never changes a
resolved heading: every registry heading traces to an authoritative record, so
a finding means the generic tables are incomplete or the centre uses a
designator locally, not that the heading is wrong. Use it to find coverage gaps
and possible transcription errors in the vendored tables or the registry.

Usage::

    python -m cirrus_wmo.check_headings                # fetch registry from S3
    python -m cirrus_wmo.check_headings --db /path/to/registry.db
    python -m cirrus_wmo.check_headings --json
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Iterator

from . import gts_decode

_MB = re.compile(r"(\d+)\s*mb\b", re.I)
_HPA = re.compile(r"^\s*0*(\d+)\s*hPa\b")

# A missing table family is a gap in the vendored tables (it applies to every
# heading of that family), not a finding about any one heading. Reported
# separately so it does not bury real findings.
_GAP_KINDS = {"t1_undefined", "no_table"}


def iter_headings(db_path: Path) -> Iterator[tuple]:
    """Yield ``(source_id, kind, ttaaii, cccc, desc)`` for every emit-able heading."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        for sid, kind, data in conn.execute("SELECT source_id, kind, data FROM entry"):
            e = json.loads(data)
            if kind == "tocgrib2_parm":
                yield sid, kind, e.get("ttaaii"), e.get("cccc"), e.get("desc")
            elif kind == "nws_notice":
                yield sid, kind, e.get("code"), e.get("cccc"), e.get("description")
            elif kind == "nexrad_radar":
                # Prefix only: the final 'ii' and the CCCC are per-site.
                yield sid, kind, e.get("ttaaii_prefix"), None, e.get("nnn")
        for sid, kind, manifest in conn.execute("SELECT id, kind, manifest FROM source"):
            if kind != "nws_analysis_header":
                continue
            m = json.loads(manifest)
            t1, a2ii, cccc = m.get("t1"), m.get("a2ii"), m.get("cccc")
            for pkey, pinfo in (m.get("analysis_param_t2") or {}).items():
                for dkey, dinfo in (m.get("analysis_domain_a1") or {}).items():
                    code = f"{t1}{pinfo.get('t2')}{dinfo.get('a1')}{a2ii}"
                    yield sid, kind, code, cccc, f"{pkey} {dkey}"
    finally:
        conn.close()


def _ii_vs_desc(decoded: dict, desc: str):
    """Compare the level ``ii`` reads as with the level in a parm DESC."""
    ii = decoded["parts"].get("ii")
    if not ii or not ii.get("meaning") or not desc:
        return None
    want = _HPA.match(ii["meaning"])
    have = _MB.search(desc)
    if want and have and int(want.group(1)) != int(have.group(1)):
        return (f"ii {ii['code']!r} reads {int(want.group(1))} hPa "
                f"but the record DESC says {int(have.group(1))} mb")
    return None


def run(db_path: Path, max_examples: int = 3) -> dict:
    """Check every heading; return a summary dict (also used for --json)."""
    decode_cache: dict = {}
    seen: set = set()
    totals: Counter = Counter()          # source -> distinct headings checked
    flagged: Counter = Counter()         # source -> distinct headings with >=1 finding
    findings: dict = defaultdict(lambda: defaultdict(lambda: {"count": 0, "examples": []}))
    gaps: dict = defaultdict(lambda: defaultdict(lambda: {"headings": 0, "examples": []}))

    for sid, kind, ttaaii, cccc, desc in iter_headings(db_path):
        if not ttaaii:
            continue
        key = (sid, ttaaii)
        if key in seen:
            continue
        seen.add(key)
        totals[sid] += 1

        if ttaaii not in decode_cache:
            decode_cache[ttaaii] = gts_decode.decode_heading(ttaaii, cccc)
        decoded = decode_cache[ttaaii]
        if decoded is None:
            kinds = [("heading", "too_short", f"{ttaaii!r} has fewer than 4 characters")]
        else:
            kinds = [(i["part"], i["kind"], i["text"])
                     for i in gts_decode.structure_issues(decoded)]
            if kind == "tocgrib2_parm":
                msg = _ii_vs_desc(decoded, desc or "")
                if msg:
                    kinds.append(("ii", "ii_vs_desc", msg))

        real = [(p, k, t) for p, k, t in kinds if k not in _GAP_KINDS]
        if real:
            flagged[sid] += 1
        for part, k, text in kinds:
            if k in _GAP_KINDS:
                slot = gaps[sid][(part, k, text)]
                slot["headings"] += 1
                if len(slot["examples"]) < max_examples:
                    slot["examples"].append(ttaaii)
            else:
                slot = findings[sid][(part, k)]
                slot["count"] += 1
                if len(slot["examples"]) < max_examples:
                    slot["examples"].append({"heading": ttaaii, "detail": text})

    return {
        "tables": gts_decode.get_tables().source,
        "sources": {
            sid: {
                "headings_checked": totals[sid],
                "headings_with_findings": flagged[sid],
                "findings": [
                    {"part": p, "kind": k, **v}
                    for (p, k), v in sorted(findings[sid].items(),
                                            key=lambda kv: -kv[1]["count"])
                ],
                "table_coverage_gaps": [
                    {"part": p, "kind": k, "detail": text, **v}
                    for (p, k, text), v in sorted(gaps[sid].items(),
                                                  key=lambda kv: -kv[1]["headings"])
                ],
            }
            for sid in sorted(totals)
        },
    }


def _print_report(summary: dict) -> None:
    print(f"GTS table cross-check  (tables: {summary['tables']})")
    print("Report only: no registry record or resolved heading is changed.\n")
    for sid, s in summary["sources"].items():
        n, f = s["headings_checked"], s["headings_with_findings"]
        print(f"{sid}: {n} distinct headings checked, {f} with findings")
        for item in s["findings"]:
            ex = "; ".join(e["heading"] for e in item["examples"])
            print(f"    finding  {item['part']:4} {item['kind']:11} x{item['count']:<5} e.g. {ex}")
            print(f"             {item['examples'][0]['detail']}")
        for gap in s["table_coverage_gaps"]:
            print(f"    gap      {gap['headings']:>5} headings: {gap['detail']}")
        print()
    print("finding = a heading the tables disagree with or list as unassigned.")
    print("gap     = the vendored tables have no entry for that family; says nothing "
          "about the heading itself.")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", help="path to registry.db (default: fetch from S3, cached)")
    ap.add_argument("--examples", type=int, default=3, help="examples per finding")
    ap.add_argument("--json", action="store_true", help="emit JSON instead of text")
    args = ap.parse_args(argv)

    if args.db:
        db = Path(args.db)
    else:
        from . import registry_source
        db = registry_source.ensure_registry_db()

    summary = run(db, max_examples=args.examples)
    if args.json:
        json.dump(summary, sys.stdout, indent=2)
        print()
    else:
        _print_report(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
