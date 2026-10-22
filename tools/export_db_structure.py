#!/usr/bin/env python3
"""Export a shareable description of the registry SQLite database structure.

The built registry (``registry/registry.db``) is ~68 MB, too large and too
noisy to send as-is. This tool produces a compact, human-readable snapshot of
*what the database looks like*: the schema DDL, the ``meta`` rows, a
source-by-source inventory (id, kind, entry count), one representative ``entry``
JSON per entry kind, and one representative ``manifest`` per source kind.

It is read-only. Output goes to a Markdown file (``docs/db_structure.md`` by
default) that can be sent directly, plus an optional tiny sample SQLite file
containing just a handful of rows so the recipient can open the real thing in
any SQLite viewer without the full 68 MB.

Usage::

    python tools/export_db_structure.py
    python tools/export_db_structure.py --db registry/registry.db \
        --out docs/db_structure.md --sample-db docs/registry_sample.db
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import textwrap
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def _conn(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def schema_ddl(conn: sqlite3.Connection) -> str:
    rows = conn.execute(
        "SELECT sql FROM sqlite_master "
        "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
        "ORDER BY type DESC, name"
    ).fetchall()
    return "\n".join(r["sql"].strip() + ";" for r in rows)


def meta_rows(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    return [(r["key"], r["value"]) for r in conn.execute(
        "SELECT key, value FROM meta ORDER BY key"
    ).fetchall()]


def source_inventory(conn: sqlite3.Connection) -> list[dict]:
    out = []
    for r in conn.execute(
        "SELECT id, kind, entry_count FROM source ORDER BY kind, id"
    ).fetchall():
        actual = conn.execute(
            "SELECT COUNT(*) AS n FROM entry WHERE source_id = ?", (r["id"],)
        ).fetchone()["n"]
        out.append({
            "id": r["id"],
            "kind": r["kind"],
            "entry_count": r["entry_count"],
            "rows_in_entry_table": actual,
        })
    return out


def sample_entry_per_kind(conn: sqlite3.Connection) -> dict[str, dict]:
    """One representative entry JSON for each distinct entry kind."""
    kinds = [r["kind"] for r in conn.execute(
        "SELECT DISTINCT kind FROM entry ORDER BY kind"
    ).fetchall()]
    out: dict[str, dict] = {}
    for kind in kinds:
        row = conn.execute(
            "SELECT source_id, data FROM entry WHERE kind = ? LIMIT 1", (kind,)
        ).fetchone()
        if row:
            out[kind] = {
                "source_id": row["source_id"],
                "data": json.loads(row["data"]),
            }
    return out


def sample_manifest_per_kind(conn: sqlite3.Connection) -> dict[str, dict]:
    """One representative manifest for each distinct source kind.

    Manifests can be large (grid specs, code tables). We keep the ``source``
    descriptor block in full and summarize the other top-level keys so the
    export stays small while still showing the real shape.
    """
    out: dict[str, dict] = {}
    seen: set[str] = set()
    for r in conn.execute(
        "SELECT id, kind, manifest FROM source ORDER BY kind, id"
    ).fetchall():
        if r["kind"] in seen:
            continue
        seen.add(r["kind"])
        m = json.loads(r["manifest"])
        summary = {"__source_id__": r["id"], "top_level_keys": sorted(m.keys())}
        if "source" in m:
            summary["source"] = m["source"]
        for k, v in m.items():
            if k == "source":
                continue
            if isinstance(v, dict):
                summary[f"{k} (dict)"] = f"{len(v)} keys"
            elif isinstance(v, list):
                summary[f"{k} (list)"] = f"{len(v)} items"
            else:
                summary[k] = v
        out[r["kind"]] = summary
    return out


def write_sample_db(src: sqlite3.Connection, sample_path: Path,
                    per_source_entries: int = 3) -> None:
    """Write a tiny SQLite file with the same schema and a few rows per source.

    Lets a recipient open the real database shape in any SQLite tool without
    shipping the full 68 MB build output.
    """
    if sample_path.exists():
        sample_path.unlink()
    dst = sqlite3.connect(sample_path)
    try:
        for sql_row in src.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
        ).fetchall():
            dst.execute(sql_row["sql"])
        for r in src.execute("SELECT key, value FROM meta").fetchall():
            dst.execute("INSERT INTO meta(key, value) VALUES (?, ?)",
                        (r["key"], r["value"]))
        for s in src.execute(
            "SELECT id, kind, entry_count, manifest FROM source"
        ).fetchall():
            dst.execute(
                "INSERT INTO source(id, kind, entry_count, manifest) "
                "VALUES (?, ?, ?, ?)",
                (s["id"], s["kind"], s["entry_count"], s["manifest"]),
            )
            for e in src.execute(
                "SELECT source_id, kind, data FROM entry "
                "WHERE source_id = ? LIMIT ?",
                (s["id"], per_source_entries),
            ).fetchall():
                dst.execute(
                    "INSERT INTO entry(source_id, kind, data) VALUES (?, ?, ?)",
                    (e["source_id"], e["kind"], e["data"]),
                )
        dst.commit()
    finally:
        dst.close()


def render_markdown(db_path: Path, conn: sqlite3.Connection,
                    sample_db: Path | None) -> str:
    inv = source_inventory(conn)
    total_entries = conn.execute("SELECT COUNT(*) AS n FROM entry").fetchone()["n"]
    size_mb = db_path.stat().st_size / (1024 * 1024)

    lines: list[str] = []
    w = lines.append

    w("# cirrus_wmo registry database — structure")
    w("")
    w(f"Snapshot of `{db_path.name}` ({size_mb:.0f} MB, "
      f"{len(inv)} sources, {total_entries:,} entries).")
    w("")
    w("The registry is a single SQLite file produced by `build_registry.py` "
      "from the pinned sources in `registry/sources.json`. It is build output "
      "(not committed). Every lookup the resolver does is an offline read "
      "against this file.")
    w("")

    w("## Schema")
    w("")
    w("Three tables. Entries are stored as JSON blobs rather than typed columns "
      "because the entry kinds (notice / parm / radar) have different fields; "
      "matching is done in Python against the full dict, so a parser gaining a "
      "field does not force a schema migration.")
    w("")
    w("```sql")
    w(schema_ddl(conn))
    w("```")
    w("")

    w("## `meta`")
    w("")
    w("| key | value |")
    w("| --- | --- |")
    for k, v in meta_rows(conn):
        w(f"| `{k}` | `{v}` |")
    w("")

    w("## `source` inventory")
    w("")
    w("One row per pinned document. `manifest` holds the non-row data for that "
      "source (code tables, grid specs, CCCC lists, composition tables). Sources "
      "whose data lives entirely in the manifest have `entry_count = 0`.")
    w("")
    w("| id | kind | entry rows |")
    w("| --- | --- | ---: |")
    for s in inv:
        w(f"| `{s['id']}` | `{s['kind']}` | {s['rows_in_entry_table']:,} |")
    w("")

    w("## `entry` — one representative row per kind")
    w("")
    w("Each `entry.data` is a JSON object. The three kinds carry different "
      "fields; the shared invariant is that `TTAAII`/`CCCC` come from the "
      "record and the timestamp (`YYGGgg`) is stamped from the data at resolve "
      "time, never stored here.")
    w("")
    for kind, sample in sample_entry_per_kind(conn).items():
        w(f"### `kind = {kind}` (e.g. source `{sample['source_id']}`)")
        w("")
        w("```json")
        w(json.dumps(sample["data"], indent=2))
        w("```")
        w("")

    w("## `source.manifest` — one representative per kind")
    w("")
    w("The `source` descriptor block is shown in full; other top-level keys are "
      "summarized by size to keep this export compact.")
    w("")
    for kind, summary in sample_manifest_per_kind(conn).items():
        w(f"### `kind = {kind}` (source `{summary.pop('__source_id__')}`)")
        w("")
        w("```json")
        w(json.dumps(summary, indent=2))
        w("```")
        w("")

    if sample_db is not None:
        w("## Sample database")
        w("")
        w(f"`{sample_db.name}` is a tiny SQLite file with the identical schema "
          f"and a few rows per source, openable in any SQLite viewer "
          f"(`sqlite3 {sample_db.name}`) to inspect the real shape without the "
          f"full build output.")
        w("")

    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=str(ROOT / "registry" / "registry.db"),
                    help="path to the built registry.db (default: registry/registry.db)")
    ap.add_argument("--out", default=str(ROOT / "docs" / "db_structure.md"),
                    help="Markdown output path (default: docs/db_structure.md)")
    ap.add_argument("--sample-db", default=str(ROOT / "docs" / "registry_sample.db"),
                    help="tiny sample SQLite output path (default: docs/registry_sample.db); "
                         "pass '' to skip")
    ap.add_argument("--sample-rows", type=int, default=3,
                    help="entry rows per source in the sample db (default: 3)")
    args = ap.parse_args(argv)

    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"error: registry db not found at {db_path}. "
              f"Build it first: python build_registry.py")
        return 1

    sample_db = Path(args.sample_db) if args.sample_db else None

    conn = _conn(db_path)
    try:
        if sample_db is not None:
            write_sample_db(conn, sample_db, args.sample_rows)
        md = render_markdown(db_path, conn, sample_db)
    finally:
        conn.close()

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(md)
    print(f"wrote {out} ({len(md):,} bytes)")
    if sample_db is not None:
        print(f"wrote {sample_db} ({sample_db.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
