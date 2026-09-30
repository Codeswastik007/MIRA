"""Model registry: loading, validation, and 'a new model is one YAML entry'."""

import os
import subprocess
import sys
import time

import pytest
import yaml

import config
from conftest import ROOT
from core import registry, router

REPO_REGISTRY = ROOT / "config" / "models.yaml"


def test_config_py_still_wins_over_config_folder():
    out = subprocess.run([sys.executable, "-c",
                          "import config; print(config.__file__)"],
                         cwd=ROOT, capture_output=True, text=True)
    assert out.stdout.strip().endswith("config.py")


def test_repo_registry_loads_and_is_valid():
    reg = registry.load(REPO_REGISTRY)
    assert len(reg.models) >= 10
    for m in reg.models:
        assert m.capabilities <= registry.CAPABILITIES
        assert set(m.quality) <= m.capabilities | {"reasoning"}
        assert m.ram_gb >= m.vram_gb > 0 and m.download_gb > 0
        assert m.context > 0 and m.license


def test_every_task_has_at_least_one_capable_model():
    reg = registry.load(REPO_REGISTRY)
    for task, spec in router.TASKS.items():
        assert any(m.can(*spec["requires"]) for m in reg.models), task


def test_old_fixed_roles_are_the_starting_config():
    reg = registry.load(REPO_REGISTRY)
    for tag in [config.CHAT_MODEL, *config.CHAT_MODEL_FALLBACKS,
                config.EMBED_MODEL, config.VISION_MODEL,
                *config.VISION_MODEL_FALLBACKS]:
        assert reg.get(tag), f"{tag} missing from the registry"
    assert reg.preferences["chat"][:3] == ["qwen2.5:7b-instruct",
                                           "llama3.1:8b",
                                           "qwen2.5:3b-instruct"]
    assert reg.preferences["vision"][0] == "moondream"


@pytest.mark.parametrize("installed,expected", [
    ("qwen2.5:7b-instruct", "qwen2.5:7b-instruct"),
    ("qwen2.5:7b", "qwen2.5:7b-instruct"),                 # alias
    ("qwen2.5:7b-instruct-q4_K_M", "qwen2.5:7b-instruct"), # quant suffix
    ("nomic-embed-text:latest", "nomic-embed-text"),
    ("moondream", "moondream"),
    ("qwen2.5:14b", None),                                  # not registered
    ("llama3.1:8b-text", "llama3.1:8b"),
])
def test_match_installed(installed, expected):
    m = registry.load(REPO_REGISTRY).match_installed(installed)
    assert (m.tag if m else None) == expected


def _entry(**over):
    e = {"tag": "x:1b", "capabilities": ["chat"], "params_b": 1,
         "download_gb": 1, "ram_gb": 2, "vram_gb": 1, "context": 4096,
         "license": "MIT", "quality": {"chat": 5}, "speed": 5}
    e.update(over)
    return e


@pytest.mark.parametrize("bad,msg", [
    ({"models": [{k: v for k, v in _entry().items() if k != "ram_gb"}]},
     "missing ram_gb"),
    ({"models": [_entry(capabilities=["chat", "telepathy"])]},
     "unknown capabilities"),
    ({"models": [_entry(quality={"chat": 11})]}, "'quality'"),
    ({"models": [_entry(speed=12)]}, "'speed'"),
    ({"models": [_entry(ram_gb=-1)]}, "non-negative"),
    ({"models": [_entry(), _entry(tag="y:1b", aliases=["x:1b"])]},
     "already used"),
    ({"models": "nope"}, "'models' list"),
])
def test_invalid_entries_are_rejected_with_location(bad, msg):
    with pytest.raises(registry.RegistryError, match=msg):
        registry.parse(bad, "test.yaml")


def test_registry_reloads_when_file_changes(tmp_path):
    p = tmp_path / "models.yaml"
    p.write_text(yaml.safe_dump({"models": [_entry()]}))
    assert [m.tag for m in registry.load(p).models] == ["x:1b"]
    time.sleep(0.05)
    p.write_text(yaml.safe_dump({"models": [_entry(), _entry(tag="z:2b")]}))
    os.utime(p, (time.time() + 5, time.time() + 5))
    assert [m.tag for m in registry.load(p).models] == ["x:1b", "z:2b"]


def test_adding_a_model_is_one_entry_and_no_code(tmp_path, monkeypatch,
                                                  fake_models):
    """The requirement, literally: append one entry to a copy of the real
    registry, 'pull' it (mocked), and the router starts using it - no code
    touched anywhere."""
    data = yaml.safe_load(REPO_REGISTRY.read_text(encoding="utf-8"))
    data["models"].append({
        "tag": "granite-code:8b", "capabilities": ["chat", "code", "tools"],
        "params_b": 8.1, "download_gb": 4.6, "ram_gb": 6.5, "vram_gb": 5.4,
        "context": 128000, "license": "Apache-2.0",
        "quality": {"chat": 5, "code": 10, "tools": 7}, "speed": 6})
    new = tmp_path / "models.yaml"
    new.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("SIH_MODEL_REGISTRY", str(new))

    fake_models(["qwen2.5-coder:7b"])                  # before the pull
    assert router.route("code", log=False).model == "qwen2.5-coder:7b"
    fake_models(["qwen2.5-coder:7b", "granite-code:8b"])   # after the pull
    d = router.route("code", log=False)
    assert d.model == "granite-code:8b"
    assert "best code score (10/10)" in d.reason
    # And it is still refused for a task it cannot do.
    assert router.route("vision", force="granite-code:8b", log=False).model \
        is None


# --- pass 5: registry VRAM is the q8_0 measurement ---------------------------
Q8_0_MEASURED = {"qwen2.5:7b-instruct": 5.15, "qwen2.5-coder:7b": 5.15,
                 "llama3.2:3b": 2.67, "granite3.2-vision:2b": 2.08}


def test_measured_vram_is_the_q8_0_figure_and_routing_is_unchanged(
        fake_models):
    """Re-measured with OLLAMA_FLASH_ATTENTION=1 / OLLAMA_KV_CACHE_TYPE=q8_0
    (2026-09-30). On the reference laptop (nvidia-smi ~5.9 GB free) a 7B
    still does not fit fully on the GPU; the 3B and the vision model do."""
    from core import registry, router
    reg = registry.load()
    for tag, gb in Q8_0_MEASURED.items():
        assert reg.get(tag).vram_gb == gb, tag
    fake_models(list(Q8_0_MEASURED) + ["nomic-embed-text:latest"],
                vram_free=5.9, ram_free=10)
    doc = router.route("doc_qa", need_tools=True, log=False)
    calc = router.route("calculation", need_tools=True, log=False)
    see = router.route("vision", log=False)
    assert (doc.model, doc.placement) == ("llama3.2:3b", "gpu")
    assert calc.model == "qwen2.5-coder:7b" and calc.placement != "gpu"
    assert (see.model, see.placement) == ("granite3.2-vision:2b", "gpu")
