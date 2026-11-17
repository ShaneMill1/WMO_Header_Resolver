"""Tests for the GTS table decoder and the registry cross-check."""

from __future__ import annotations

import json

import pytest

from cirrus_wmo import check_headings, gts_decode
from cirrus_wmo.registry_db import write_db
from cirrus_wmo.resolve_store import StoreResult


def test_tables_load_and_verify():
    t = gts_decode.get_tables()
    assert t.source.startswith("wis2-node-gts-tables@")
    assert "KWBY" not in t.offices  # known gap in the source list


def test_tampered_table_is_refused(tmp_path, monkeypatch):
    src = gts_decode.TABLE_DIR
    for p in src.iterdir():
        (tmp_path / p.name).write_bytes(p.read_bytes())
    victim = next(tmp_path.glob("gts-a.yml"))
    victim.write_text(victim.read_text() + "\n# tampered\n")
    monkeypatch.setattr(gts_decode, "TABLE_DIR", tmp_path)
    monkeypatch.setattr(gts_decode, "_cached", None)
    with pytest.raises(gts_decode.GtsTableError):
        gts_decode.get_tables()


def test_missing_manifest_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(gts_decode, "TABLE_DIR", tmp_path)
    monkeypatch.setattr(gts_decode, "_cached", None)
    with pytest.raises(gts_decode.GtsTableError):
        gts_decode.get_tables()


def test_decode_heading_parts():
    d = gts_decode.decode_heading("YHCA50", "KWBY")
    p = d["parts"]
    assert p["T1"]["meaning"] == "grib regional"
    assert p["T2"]["meaning"] == "Height"
    assert p["A1"]["code"] == "C"
    assert p["A2"]["meaning"] is None and "no A2 table" in p["A2"]["note"]
    assert p["ii"]["meaning"] == "500 hPa"
    assert d["originator"]["cccc"] == "KWBY"
    assert d["originator"]["office"] is None


def test_decode_heading_too_short():
    assert gts_decode.decode_heading("YH") is None


def test_norway_key_stays_string():
    tables = gts_decode.get_tables().tables
    for name, data in tables.items():
        assert False not in data and True not in data, name


def test_undefined_t1_reported_not_guessed():
    d = gts_decode.decode_heading("LAAA01", "KWBY")
    assert d["parts"]["T1"]["meaning"] is None
    issues = gts_decode.structure_issues(d)
    assert [i["kind"] for i in issues] == ["t1_undefined"]


def test_structure_issues_clean_heading():
    d = gts_decode.decode_heading("YHCA50", "KWBY")
    kinds = {i["kind"] for i in gts_decode.structure_issues(d)}
    assert "t1_undefined" not in kinds
    assert "no_table" in kinds  # A2 for Y has no table


def test_check_ii_match_and_mismatch():
    part = {"meaning": "500 hPa"}
    assert gts_decode._check_ii(part, 50000.0).startswith("matches")
    assert "not corroborated" in gts_decode._check_ii(part, 85000.0)
    assert "no vertical level" in gts_decode._check_ii(part, None)
    assert "not a pressure level" in gts_decode._check_ii({"meaning": "surface"}, 1)


def test_decode_product_factors_shared_parts():
    entries = [
        {"heading": "YHCA50 KWBY", "level": 50000.0, "forecast_hour": 0},
        {"heading": "YHCB50 KWBY", "level": 50000.0, "forecast_hour": 1},
    ]
    out = gts_decode.decode_product(entries)
    parts = out["decoded"]["parts"]
    assert parts["T2"]["code"] == "H"
    assert parts["ii"]["check"].startswith("matches")
    assert "A2" not in parts
    assert [h["A2"]["code"] for h in out["per_heading"]] == ["A", "B"]


def _db(tmp_path, entries):
    manifest = {"source": {"id": "t", "kind": "tocgrib2_parm"}}
    path = tmp_path / "r.db"
    write_db(path, [{"manifest": manifest, "entries": entries}])
    return path


def test_check_headings_run_flags_ii_mismatch(tmp_path):
    # ii=52 reads as 520 hPa; the description says 525 mb.
    db = _db(tmp_path, [
        {"ttaaii": "YHCA52", "cccc": "KWBY", "desc": "HGT 525 mb"},
        {"ttaaii": "YHCA52", "cccc": "KWBY", "desc": "HGT 525 mb"},  # duplicate
        {"ttaaii": "YHCA50", "cccc": "KWBY", "desc": "HGT 500 mb"},
    ])
    out = check_headings.run(db)
    src = out["sources"]["t"]
    assert src["headings_checked"] == 2  # distinct headings only
    assert src["headings_with_findings"] == 1
    kinds = [f["kind"] for f in src["findings"]]
    assert kinds == ["ii_vs_desc"]


def test_check_headings_gaps_are_not_findings(tmp_path):
    db = _db(tmp_path, [{"ttaaii": "LAAA01", "cccc": "KWBY", "desc": "x"}])
    src = check_headings.run(db)["sources"]["t"]
    assert src["headings_with_findings"] == 0
    assert src["table_coverage_gaps"][0]["kind"] == "t1_undefined"


def test_store_result_variables_default_empty():
    fields = StoreResult.__dataclass_fields__
    assert "variables" in fields
    assert fields["variables"].default_factory() == []
    json.dumps([])
