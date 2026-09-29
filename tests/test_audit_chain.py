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
