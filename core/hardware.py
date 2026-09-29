"""
core/hardware.py — what this machine can run, detected, not assumed.

Static facts (total RAM, GPU name, total VRAM, CPU threads) are detected once
per process. Headroom (free RAM, free VRAM) is re-read on every routing
decision, because it changes as models load and unload.

Profiles
  laptop-cpu   no usable NVIDIA GPU: small models, speed matters most
  laptop-gpu   NVIDIA GPU with < 12 GB VRAM or < 32 GB RAM
  workstation  >= 12 GB VRAM and >= 32 GB RAM: quality matters most
"""

from __future__ import annotations

import functools
import os
import shutil
import subprocess
from dataclasses import asdict, dataclass

import config

GB = 1024 ** 3

# How much the router weighs quality against speed on each profile.
PROFILE_WEIGHTS = {
    "laptop-cpu": {"quality": 1.0, "speed": 0.8},
    "laptop-gpu": {"quality": 1.0, "speed": 0.4},
    "workstation": {"quality": 1.0, "speed": 0.15},
}


@dataclass(frozen=True)
class Hardware:
    ram_total_gb: float
    cpu_threads: int
    gpu_name: str | None
    vram_total_gb: float
    profile: str
    detail: str

    def as_dict(self) -> dict:
        return asdict(self)


def _nvidia_smi_path() -> str | None:
    found = shutil.which("nvidia-smi")
    if found:
        return found
    for guess in (r"C:\Windows\System32\nvidia-smi.exe",
                  r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe"):
        if os.path.isfile(guess):
            return guess
    return None


def query_gpu(run=subprocess.run) -> dict | None:
    """{name, vram_total_gb, vram_used_gb, vram_free_gb} for the largest
    NVIDIA GPU, or None if there is none / nvidia-smi is unavailable."""
    exe = _nvidia_smi_path()
    if not exe:
        return None
    try:
        out = run([exe, "--query-gpu=name,memory.total,memory.used,"
                        "memory.free", "--format=csv,noheader,nounits"],
                  capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if getattr(out, "returncode", 1) != 0:
        return None
    gpus = []
    for line in (out.stdout or "").strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) != 4:
            continue
        try:
            total, used, free = (float(x) / 1024 for x in parts[1:])
        except ValueError:
            continue
        gpus.append({"name": parts[0], "vram_total_gb": round(total, 2),
                     "vram_used_gb": round(used, 2),
                     "vram_free_gb": round(free, 2)})
    return max(gpus, key=lambda g: g["vram_total_gb"]) if gpus else None


def choose_profile(ram_total_gb: float, vram_total_gb: float,
                   has_gpu: bool) -> str:
    if not has_gpu or vram_total_gb < 3.5:
        return "laptop-cpu"
    if vram_total_gb >= 12 and ram_total_gb >= 32:
        return "workstation"
    return "laptop-gpu"


def _psutil():
    import psutil
    return psutil


@functools.lru_cache(maxsize=1)
def detect() -> Hardware:
    ps = _psutil()
    ram = ps.virtual_memory().total / GB
    threads = ps.cpu_count(logical=True) or os.cpu_count() or 1
    gpu = query_gpu()
    vram = gpu["vram_total_gb"] if gpu else 0.0
    profile = choose_profile(ram, vram, gpu is not None)
    detail = (f"{ram:.1f} GB RAM, {threads} CPU threads, "
              + (f"{gpu['name']} ({vram:.1f} GB VRAM)" if gpu
                 else "no NVIDIA GPU detected"))
    return Hardware(ram_total_gb=round(ram, 1), cpu_threads=threads,
                    gpu_name=gpu["name"] if gpu else None,
                    vram_total_gb=round(vram, 2), profile=profile,
                    detail=detail)


def headroom(resident: list[dict] | None = None) -> dict:
    """Free memory right now, and what Ollama already holds.

    resident: /api/ps models as returned by llm.health()["resident"]
              ({name, vram_gb, size_gb}). With sequential loading on, the
              router may count their memory as reclaimable, because
              llm.use_model() unloads other models before loading one.
    """
    ps = _psutil()
    vm = ps.virtual_memory()
    gpu = query_gpu()
    resident = resident or []
    held_ram = sum(max(0.0, (m.get("size_gb") or 0) - (m.get("vram_gb") or 0))
                   for m in resident)
    held_vram = sum(m.get("vram_gb") or 0 for m in resident)
    return {
        "ram_available_gb": round(vm.available / GB, 2),
        "ram_total_gb": round(vm.total / GB, 2),
        "vram_free_gb": gpu["vram_free_gb"] if gpu else 0.0,
        "vram_total_gb": gpu["vram_total_gb"] if gpu else 0.0,
        "ollama_resident": [m.get("name") for m in resident],
        "ollama_held_ram_gb": round(held_ram, 2),
        "ollama_held_vram_gb": round(held_vram, 2),
        "reserve_ram_gb": config.ROUTER_RESERVE_RAM_GB,
        "reserve_vram_gb": config.ROUTER_RESERVE_VRAM_GB,
        "sequential_loading": bool(config.SEQUENTIAL_MODEL_LOADING),
    }
