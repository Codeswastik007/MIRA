"""Hash-chain regressions (items 3 and 4)."""

import json

import pytest

from core import audit


def _records(path):
    return [json.loads(l) for l in path.read_text(encoding="utf-8")
            .splitlines() if l.strip()]


@pytest.mark.parametrize("size", [100, 8_100, 8_192, 8_300, 16_385, 100_000])
def test_chain_survives_large_records(audit_file, size):
    audit.log("before", {"n": 1})
    audit.log("big", {"blob": "x" * size})
    audit.log("after", {"n": 2})
    audit.log("after2", {"blob": "y" * size})
    audit.log("last", {})

    v = audit.verify()
    assert v["ok"], v["message"]
    assert v["records"] == 5
    assert [r["seq"] for r in _records(audit_file)] == [1, 2, 3, 4, 5]


def test_100kb_record_links_to_its_successor(audit_file):
    big = audit.log("tool.args", {"content_markdown": "• bullet\n" * 12_000})
    assert len(json.dumps(big)) > 100_000
    nxt = audit.log("next", {})
    assert nxt["prev_hash"] == big["hash"]
    assert nxt["seq"] == big["seq"] + 1


def test_last_record_skips_trailing_blank_lines(audit_file):
    first = audit.log("a", {})
    with audit_file.open("a", encoding="utf-8") as fh:
        fh.write("\n\n")
    assert audit._last_record()["hash"] == first["hash"]
    assert audit.log("b", {})["prev_hash"] == first["hash"]


def test_empty_log_starts_at_genesis(audit_file):
    rec = audit.log("first", {})
    assert rec["seq"] == 1 and rec["prev_hash"] == audit.GENESIS


# --- Item 3: tamper drill --------------------------------------------------
def _seed(n):
    for i in range(n):
        audit.log(f"event.{i}", {"i": i}, actor="system")


@pytest.mark.parametrize("index", [0, 3, 6])
def test_tamper_drill_detects_edit_at_exact_record(audit_file, index):
    _seed(7)
    original = audit_file.read_bytes()

    r = audit.tamper_drill(index=index)

    assert r["ok"]
    assert r["tampered"]["ok"] is False
    assert r["tampered"]["first_bad_index"] == index
    assert r["tampered"]["first_bad_seq"] == index + 1
    assert "modified after being written" in r["tampered"]["message"]
    assert r["detected_at_record"] is True
    assert r["before"] == "system" and r["after"] != "system"
    # The real log is untouched and still verifies.
    assert audit_file.read_bytes() == original
    assert r["untouched"]["ok"] is True


def test_tamper_drill_default_picks_middle_record(audit_file):
    _seed(5)
    r = audit.tamper_drill()
    assert r["index"] == 2 and r["tampered"]["first_bad_index"] == 2


def test_tamper_drill_payload_field(audit_file):
    _seed(3)
    r = audit.tamper_drill(index=1, field="payload")
    assert r["detected_at_record"]


def test_tamper_drill_empty_log(audit_file):
    assert audit.tamper_drill()["ok"] is False


def test_tamper_drill_index_out_of_range(audit_file):
    _seed(2)
    assert audit.tamper_drill(index=5)["ok"] is False


def test_verify_reports_index_of_deleted_record(audit_file):
    _seed(5)
    lines = audit_file.read_text(encoding="utf-8").splitlines()
    del lines[2]
    audit_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    v = audit.verify()
    assert v["ok"] is False and v["first_bad_index"] == 2
