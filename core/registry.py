"""
core/registry.py — load and validate the model registry (config/models.yaml).

The registry is data, not code: adding a model is one YAML entry plus
`ollama pull`. This module turns the file into ModelSpec objects, rejects a
malformed entry with a message that says which entry and which field, and
reloads automatically when the file changes (keyed on its mtime).
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

import config

CAPABILITIES = {"chat", "reasoning", "code", "vision", "embed", "tools"}
_REQUIRED = ("tag", "capabilities", "params_b", "download_gb", "ram_gb",
             "vram_gb", "context", "license", "quality", "speed")


class RegistryError(ValueError):
    pass


@dataclass(frozen=True)
class ModelSpec:
    tag: str
    capabilities: frozenset[str]
    params_b: float
    download_gb: float
    ram_gb: float
    vram_gb: float
    context: int
    license: str
    quality: dict[str, float]
    speed: float
    aliases: tuple[str, ...] = ()

    def can(self, *caps: str) -> bool:
        return all(c in self.capabilities for c in caps)

    def names(self) -> tuple[str, ...]:
        return (self.tag, *self.aliases)

    def score_for(self, dim: str) -> float:
        return float(self.quality.get(dim, 0))


@dataclass
class Registry:
    models: list[ModelSpec]
    preferences: dict[str, list[str]] = field(default_factory=dict)
    source: str = ""

    def get(self, tag: str) -> ModelSpec | None:
        return next((m for m in self.models if tag in m.names()), None)

    def match_installed(self, installed: str) -> ModelSpec | None:
        """The registry entry an installed Ollama model name refers to.
        'qwen2.5:7b-instruct-q4_K_M' matches 'qwen2.5:7b-instruct';
        'nomic-embed-text:latest' matches the alias."""
        name = installed.strip()
        for m in self.models:
            for n in m.names():
                if name == n or name == f"{n}:latest" or \
                        (":" in n and name.startswith(n + "-")):
                    return m
        return None


def _num(entry: dict, key: str, where: str) -> float:
    v = entry.get(key)
    if not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0:
        raise RegistryError(f"{where}: '{key}' must be a non-negative "
                            f"number, got {v!r}")
    return float(v)


def parse(data: Any, source: str = "<registry>") -> Registry:
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        raise RegistryError(f"{source}: top level must have a 'models' list")
    models: list[ModelSpec] = []
    seen: set[str] = set()
    for i, e in enumerate(data["models"]):
        where = f"{source} models[{i}]"
        if not isinstance(e, dict):
            raise RegistryError(f"{where}: must be a mapping")
        where = f"{where} ({e.get('tag', '?')})"
        missing = [k for k in _REQUIRED if k not in e]
        if missing:
            raise RegistryError(f"{where}: missing {', '.join(missing)}")
        caps = e["capabilities"]
        if not isinstance(caps, list) or not caps:
            raise RegistryError(f"{where}: 'capabilities' must be a "
                                f"non-empty list")
        unknown = set(caps) - CAPABILITIES
        if unknown:
            raise RegistryError(f"{where}: unknown capabilities "
                                f"{sorted(unknown)}; allowed "
                                f"{sorted(CAPABILITIES)}")
        quality = e["quality"]
        if not isinstance(quality, dict) or \
                set(quality) - CAPABILITIES or \
                not all(isinstance(v, (int, float)) and 0 <= v <= 10
                        for v in quality.values()):
            raise RegistryError(f"{where}: 'quality' must map capabilities "
                                f"to scores 0-10")
        speed = _num(e, "speed", where)
        if speed > 10:
            raise RegistryError(f"{where}: 'speed' must be 0-10")
        names = [str(e["tag"]), *[str(a) for a in e.get("aliases") or []]]
        dup = [n for n in names if n in seen]
        if dup:
            raise RegistryError(f"{where}: name {dup[0]!r} is already used "
                                f"by another entry")
        seen.update(names)
        models.append(ModelSpec(
            tag=str(e["tag"]), capabilities=frozenset(caps),
            params_b=_num(e, "params_b", where),
            download_gb=_num(e, "download_gb", where),
            ram_gb=_num(e, "ram_gb", where),
            vram_gb=_num(e, "vram_gb", where),
            context=int(_num(e, "context", where)),
            license=str(e["license"]), quality=dict(quality), speed=speed,
            aliases=tuple(names[1:])))
    prefs = data.get("preferences") or {}
    if not isinstance(prefs, dict):
        raise RegistryError(f"{source}: 'preferences' must be a mapping")
    return Registry(models=models,
                    preferences={k: [str(t) for t in v or []]
                                 for k, v in prefs.items()},
                    source=source)


_LOCK = threading.Lock()
_CACHE: dict[str, tuple[float, Registry]] = {}


def path() -> Path:
    return Path(os.environ.get("SIH_MODEL_REGISTRY")
                or config.MODEL_REGISTRY)


def load(p: str | Path | None = None) -> Registry:
    """The registry, re-read whenever the file's mtime changes."""
    p = Path(p or path())
    try:
        mtime = p.stat().st_mtime
    except OSError as exc:
        raise RegistryError(f"Model registry not found at {p}") from exc
    with _LOCK:
        hit = _CACHE.get(str(p))
        if hit and hit[0] == mtime:
            return hit[1]
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise RegistryError(f"{p}: not valid YAML: {exc}") from exc
        reg = parse(data, source=str(p))
        _CACHE[str(p)] = (mtime, reg)
        return reg
