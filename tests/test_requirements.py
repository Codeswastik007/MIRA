"""Item 7: every third-party import is declared (and pinned) in requirements."""

import ast
import re
import sys
from importlib.metadata import packages_distributions

from conftest import ROOT

SOURCES = ["app.py", "agent.py", "config.py", "core", "services", "ui",
           "scripts"]
LOCAL = {"config", "agent", "app", "core", "services", "ui", "corpus_spec",
         "build_pdfs", "build_office", "build_scanned", "make_corpus"}


def _requirements() -> dict[str, str]:
    out = {}
    for line in (ROOT / "requirements.txt").read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            name, _, ver = line.partition("==")
            out[name.strip().lower()] = ver.strip()
    return out


def _third_party_imports() -> set[str]:
    mods = set()
    files = []
    for s in SOURCES:
        p = ROOT / s
        files += [p] if p.is_file() else sorted(p.rglob("*.py"))
    for f in files:
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                mods |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module \
                    and not node.level:
                mods.add(node.module.split(".")[0])
    return {m for m in mods
            if m not in sys.stdlib_module_names and m not in LOCAL}


def test_every_requirement_is_pinned():
    reqs = _requirements()
    assert reqs
    for name, ver in reqs.items():
        assert re.fullmatch(r"\d+(\.\d+)*", ver), f"{name} is not pinned"


def test_every_third_party_import_is_a_requirement():
    reqs = _requirements()
    dists = packages_distributions()
    missing = []
    for mod in sorted(_third_party_imports()):
        names = {d.lower() for d in dists.get(mod, [])}
        if not names & set(reqs):
            missing.append(f"{mod} (distribution {sorted(names) or '?'})")
    assert not missing, "imported but not in requirements.txt: " + \
        ", ".join(missing)
