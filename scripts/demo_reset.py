"""
demo_reset.py — put the workbench into a known, clean, demo-ready state.

    python scripts/demo_reset.py [--yes] [--no-embed]

  1. Refuses to do anything unless ADMIN_PASSWORD is a real password.
  2. Installs the air-gap guard (nothing below may reach the network).
  3. Moves every piece of runtime state - accounts, chats, audit log, index,
     answer cache, generated files, uploads, sandbox workspaces, runtime
     settings - into data/_reset_backups/<timestamp>/. Nothing is deleted.
  4. Rebuilds the index from data/documents. ANY file that fails to index
     is listed and makes the result NOT READY (exit 1).
  5. Seeds the admin account from ADMIN_PASSWORD, starts a fresh audit chain.
  6. Prints a READY / NOT READY summary (exit 0 / 1).

SIH_DATA_DIR is honoured, so it can be pointed at a copy for rehearsal.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Runtime state, relative to config.DATA. The corpus (documents/) and the
# golden eval set (eval/) are the only things kept.
RUNTIME = ["accounts.db", "accounts.db-wal", "accounts.db-shm",
           "accounts.db-journal", "chats.db", "chats.db-wal", "chats.db-shm",
           "chats.db-journal", "logs", "index", "generated", "uploads",
           "sandbox", "settings.json", "drawings", "drawing_uploads"]
# Documents that only index if OCR works - the multimodal part of the demo.
OCR_DOCS = ("SHL-2026-08-27", "PID-CDU2-003")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Reset MIRA to a clean demo "
                                             "state.")
    ap.add_argument("--yes", action="store_true",
                    help="do not ask for confirmation")
    ap.add_argument("--no-embed", action="store_true",
                    help="keyword-only index (no Ollama needed)")
    ap.add_argument("--no-vision", action="store_true",
                    help="OCR only: skip the vision reading of scanned "
                         "pages, images and drawings (the UI rebuild uses "
                         "it when config.INDEX_WITH_VISION is on)")
    args = ap.parse_args(argv)

    from core import netguard
    netguard.install()
    import config
    from core import preflight

    pw = preflight.check_admin_password()
    if pw["status"] == preflight.FAIL:
        print(f"Refusing to reset: {pw['detail']}", file=sys.stderr)
        return 2

    data = Path(config.DATA)
    present = [n for n in RUNTIME if (data / n).exists()]
    print(f"Data directory : {data}")
    print(f"Will move aside: {', '.join(present) or '(nothing)'}")
    if not args.yes:
        if input("Type RESET to continue: ").strip() != "RESET":
            print("Aborted. Nothing was changed.")
            return 3

    # 3. Move runtime state aside (never delete).
    backup = data / "_reset_backups" / time.strftime("%Y%m%d-%H%M%S")
    if present:
        backup.mkdir(parents=True, exist_ok=True)
        moved: list[str] = []
        try:
            for name in present:
                shutil.move(str(data / name), str(backup / name))
                moved.append(name)
        except OSError as exc:
            # Typically the app is still running and holds a database open.
            for name in reversed(moved):          # put everything back
                shutil.move(str(backup / name), str(data / name))
            shutil.rmtree(backup, ignore_errors=True)
            print(f"Could not move runtime data aside ({exc}).\nIs the app "
                  f"still running? Stop it and run the reset again. Nothing "
                  f"was changed.", file=sys.stderr)
            return 4
        print(f"Backed up to   : {backup}")
    for p in (config.UPLOADS, config.INDEX, config.GENERATED, config.LOGS,
              config.SANDBOX):
        Path(p).mkdir(parents=True, exist_ok=True)

    # 4. Rebuild the index, failing loudly.
    from core import accounts, audit, chatstore, kb, extract
    print("Rebuilding index from data/documents ...")
    paths = sorted(p for p in Path(config.DOCUMENTS).iterdir()
                   if p.suffix.lower() in extract.SUPPORTED)
    # Same reading as a rebuild from the UI (kb.rebuild): OCR plus the
    # vision pipeline for scans and drawings, unless switched off.
    vision_on = bool(config.INDEX_WITH_VISION) and not args.no_vision
    print(f"Vision reading of scans/drawings: {'on' if vision_on else 'off'}")
    rep = kb.build_index(paths, embed=not args.no_embed,
                         allow_vision=vision_on)
    for f in rep["failed"]:
        print(f"  FAILED TO INDEX: {f['filename']} - {f['reason']}",
              file=sys.stderr)

    # 5. Seed the admin, fresh chats DB; the audit chain restarted in step 3.
    accounts.init(bootstrap_admin={"username": "admin",
                                   "password": os.environ["ADMIN_PASSWORD"],
                                   "full_name": "Administrator"})
    chatstore.init()
    audit.log("demo.reset", {"backup": str(backup) if present else None,
                             "documents": rep["documents"],
                             "chunks": rep["chunks"],
                             "failed": [f["filename"] for f in rep["failed"]],
                             "embedded": rep["embedded"]}, actor="admin")

    # 6. Summary.
    results = [preflight.check_airgap(), pw, preflight.check_tesseract(),
               preflight.check_streamlit_config(), preflight.check_ollama()]
    indexed = {d["doc_id"] for d in rep["per_document"] if d["chunks"]}
    if rep["failed"]:
        results.append(preflight._r(
            "Index", preflight.FAIL,
            f"{len(rep['failed'])} of {rep['documents']} file(s) failed: "
            + ", ".join(f["filename"] for f in rep["failed"])))
    else:
        results.append(preflight._r(
            "Index", preflight.OK,
            f"{rep['documents']} files, {rep['chunks']} chunks, 0 failed"))
    if not args.no_embed:
        results.append(preflight._r(
            "Embeddings", preflight.OK if rep["embedded"] else preflight.WARN,
            "dense vectors built" if rep["embedded"] else
            f"keyword-only index ({rep['embed_error']})"))
    missing_ocr = [d for d in OCR_DOCS if d not in indexed
                   and any(p.name.startswith(d) for p in paths)]
    results.append(preflight._r(
        "Scanned / image docs", preflight.FAIL if missing_ocr else
        preflight.OK, "not indexed: " + ", ".join(missing_ocr)
        if missing_ocr else "OCR produced text for every scanned file"))
    admin_ok = accounts.authenticate("admin",
                                     os.environ["ADMIN_PASSWORD"])["ok"]
    results.append(preflight._r(
        "Admin account", preflight.OK if admin_ok else preflight.FAIL,
        "admin can sign in with ADMIN_PASSWORD" if admin_ok else
        "admin could not sign in"))
    chain = audit.verify()
    results.append(preflight._r(
        "Audit chain", preflight.OK if chain["ok"] else preflight.FAIL,
        chain["message"]))
    from core import globalfetch
    results.append(preflight._r(
        "Global mode", preflight.OK if not globalfetch.enabled()
        else preflight.WARN, "off (no egress)" if not globalfetch.enabled()
        else "ON - controlled egress"))

    ready = not preflight.any_failed(results)
    print("\n" + preflight.format_report(results))
    print("\n" + ("READY for the demo." if ready else
                  "NOT READY - fix the FAIL item(s) above."))
    return 0 if ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
