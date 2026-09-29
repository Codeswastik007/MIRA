"""Item 9: Plant Watch limit comparisons are numeric, row-paired and use
'at or above' exactly as SOP-CDU2-014 section 4 states."""

import pytest

from core import plantwatch as pw

HEADER = ("Month | Equipment Tag | Description | Overall Vibration (mm/s RMS) "
          "| Alert Limit (mm/s) | Trip Limit (mm/s) | Bearing Temp (degC) | "
          "Status\n------|------|------|------|------|------|------|------")


def _table(*rows):
    return HEADER + "\n" + "\n".join(rows)


def _row(month, tag, reading, alert="7.1", trip="11"):
    return f"{month} | {tag} | Pump | {reading} | {alert} | {trip} | 70 | x"


@pytest.mark.parametrize("reading,expected", [
    ("7.09", None),        # just below alert
    ("7.1", "alert"),      # exactly at alert: 'at or above' -> alert
    ("7.11", "alert"),
    ("10.99", "alert"),
    ("11", "trip"),        # exactly at trip
    ("11.0", "trip"),
    ("15.2", "trip"),
    ("0", None),
])
def test_boundary_values(reading, expected):
    [row] = pw.parse_limit_table(_table(_row("2026-08", "P-1", reading)))
    assert pw.limit_status(row["reading"], row["alert"], row["trip"]) \
        == expected


def test_comparison_is_numeric_not_lexical():
    # As strings, "10" < "7.1" and "9.6" > "11". Numbers must win.
    [a, b] = pw.parse_limit_table(_table(_row("2026-07", "P-1", "10"),
                                         _row("2026-08", "P-2", "9.6")))
    assert pw.limit_status(a["reading"], a["alert"], a["trip"]) == "alert"
    assert pw.limit_status(b["reading"], b["alert"], b["trip"]) == "alert"
    assert isinstance(a["reading"], float)


def test_limits_definition_sheet_produces_no_readings():
    limits_sheet = (
        "Worksheet 'Limits' of VIB-CDU2-2026_Vibration_Log.xlsx\n"
        "Parameter | Value | Basis\n----------|-------|------\n"
        "Normal maximum vibration (mm/s RMS) | 4.5 | ISO 10816-3, Group 1\n"
        "Alert vibration (mm/s RMS) | 7.1 | ISO 10816-3\n"
        "Trip vibration (mm/s RMS) | 11 | ISO 10816-3")
    assert pw.parse_limit_table(limits_sheet) == []


def test_non_numeric_and_prose_cells_are_ignored():
    text = _table(_row("2026-08", "P-1", "n/a"),
                  _row("2026-08", "P-2", "7.1 mm/s"),
                  "A reading at or above the alert value of 7.1 mm/s RMS")
    assert pw.parse_limit_table(text) == []


def test_continuation_chunk_uses_supplied_header():
    header = [h.strip().lower() for h in HEADER.splitlines()[0].split("|")]
    [row] = pw.parse_limit_table(_row("2026-08", "P-2104B", "9.6"), header)
    assert row["tag"] == "P-2104B" and row["reading"] == 9.6


def test_trend_sheet_takes_tag_from_column_header():
    text = ("Month | P-2104B (mm/s) | P-2104A (mm/s) | Alert Limit | "
            "Trip Limit\n------|------|------|------|------\n"
            "2026-08 | 9.6 | 3 | 7.1 | 11")
    rows = {r["tag"]: r["reading"] for r in pw.parse_limit_table(text)}
    assert rows == {"P-2104B": 9.6, "P-2104A": 3.0}


def test_only_latest_reading_per_tag_is_reported(monkeypatch):
    monkeypatch.setattr(pw, "_table_header_for", lambda hit: None)
    hit = {"text": _table(_row("2026-07", "P-2104B", "7.8"),
                          _row("2026-08", "P-2104B", "9.6"),
                          _row("2026-08", "P-2104A", "3")),
           "citation": "VIB, sheet 'Log'", "doc_id": "VIB"}
    [f] = pw._rule_limit_breach(hit, None)
    assert f.headline == ("P-2104B 9.6 mm/s is at or above its alert limit "
                          "of 7.1 mm/s")
    assert "since 2026-07" in f.detail


# --- against the real corpus -----------------------------------------------
def test_real_corpus_has_no_false_limit_alarms(repo_kb):
    scan = pw.scan()
    breaches = [f for f in scan["findings"] if f["rule"] == "limit_breach"]
    assert breaches, "the P-2104B alert exceedance must still be found"
    assert all(" is above the " not in f["headline"] for f in breaches)
    heads = sorted(f["headline"] for f in breaches)
    assert heads == ["P-2104B 9.6 mm/s is at or above its alert limit of "
                     "7.1 mm/s"]
    assert scan["errors"] == []
