"""
eval_retrieval.py — score retrieval against data/eval/golden_questions.json.

    python scripts/eval_retrieval.py [--k 8] [--no-embed]

Builds a fresh index from a copy of data/documents in a throwaway data dir
(the repo's own index, logs and DBs are never touched), then for every golden
question checks whether kb.search() returned every document in 'must_cite'
and whether the 'must_contain' facts appear in the retrieved text.

No LLM is involved; this measures the retrieval layer only. Embeddings need
Ollama with the embedding model; OCR needs Tesseract (SIH_TESSERACT_CMD).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--k", type=int, default=8)
    ap.add_argument("--no-embed", action="store_true")
    args = ap.parse_args()

    data = Path(tempfile.mkdtemp(prefix="mira-eval-"))
    shutil.copytree(ROOT / "data" / "documents", data / "documents")
    os.environ["SIH_DATA_DIR"] = str(data)
    sys.path.insert(0, str(ROOT))

    from core import netguard
    netguard.install()
    from core import extract, kb

    print(f"OCR available: {extract.tesseract_available()}")
    t0 = time.time()
    rep = kb.build_index(embed=not args.no_embed)
    print(f"Index: {rep['documents']} files, {rep['chunks']} chunks, "
          f"embedded={rep['embedded']} ({rep['embed_error'] or 'ok'}), "
          f"{time.time() - t0:.1f}s")
    for f in rep["failed"]:
        print(f"  FAILED TO INDEX: {f['filename']} - {f['reason']}")

    gold = json.loads((ROOT / "data" / "eval" / "golden_questions.json")
                      .read_text(encoding="utf-8"))["questions"]
    all_docs = any_doc = facts = facts_total = 0
    lat = []
    for q in gold:
        t = time.time()
        hits = kb.search(q["q"], k=args.k)
        lat.append(time.time() - t)
        got = {h["doc_id"] for h in hits}
        need = set(q["must_cite"])
        text = " ".join(h["text"] for h in hits).lower()
        found = [s for s in q["must_contain"] if s.lower() in text]
        all_docs += need <= got
        any_doc += bool(need & got)
        facts += len(found)
        facts_total += len(q["must_contain"])
        status = "ALL " if need <= got else ("PART" if need & got else "MISS")
        print(f"{status} facts {len(found)}/{len(q['must_contain'])} "
              f"hops={q['hops']} {q['q'][:70]}"
              + (f"  missing={sorted(need - got)}" if need - got else ""))

    n = len(gold)
    lat.sort()
    print(f"\nrecall@{args.k}: all required docs {all_docs}/{n}, "
          f"at least one {any_doc}/{n}, facts in context "
          f"{facts}/{facts_total}; search latency median "
          f"{lat[n // 2]:.2f}s max {lat[-1]:.2f}s")
    shutil.rmtree(data, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
