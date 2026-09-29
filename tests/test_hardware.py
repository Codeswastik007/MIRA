"""Hardware detection and profile choice, with psutil / nvidia-smi mocked."""

from types import SimpleNamespace

import pytest

from core import hardware

GB = 1024 ** 3


def _run(stdout, rc=0):
    return lambda *a, **k: SimpleNamespace(returncode=rc, stdout=stdout)


def test_query_gpu_parses_nvidia_smi(monkeypatch):
    monkeypatch.setattr(hardware, "_nvidia_smi_path", lambda: "nvidia-smi")
    g = hardware.query_gpu(run=_run(
        "NVIDIA GeForce RTX 3050 6GB Laptop GPU, 6144, 110, 5893\n"))
    assert g == {"name": "NVIDIA GeForce RTX 3050 6GB Laptop GPU",
                 "vram_total_gb": 6.0, "vram_used_gb": 0.11,
                 "vram_free_gb": 5.75}


def test_query_gpu_picks_largest_of_several(monkeypatch):
    monkeypatch.setattr(hardware, "_nvidia_smi_path", lambda: "nvidia-smi")
    g = hardware.query_gpu(run=_run("A, 4096, 0, 4096\nB, 24576, 0, 24576\n"))
    assert g["name"] == "B" and g["vram_total_gb"] == 24.0


@pytest.mark.parametrize("path,run", [
    (None, None),                                   # no nvidia-smi at all
    ("nvidia-smi", _run("", rc=9)),                 # driver error
    ("nvidia-smi", _run("garbage without commas")),
])
def test_no_gpu_falls_back_cleanly(monkeypatch, path, run):
    monkeypatch.setattr(hardware, "_nvidia_smi_path", lambda: path)
    assert hardware.query_gpu(run=run or _run("")) is None


def test_nvidia_smi_that_hangs_or_is_missing(monkeypatch):
    import subprocess
    monkeypatch.setattr(hardware, "_nvidia_smi_path", lambda: "nvidia-smi")

    def boom(*a, **k):
        raise subprocess.TimeoutExpired("nvidia-smi", 10)
    assert hardware.query_gpu(run=boom) is None


@pytest.mark.parametrize("ram,vram,gpu,profile", [
    (8, 0, False, "laptop-cpu"),
    (16, 2, True, "laptop-cpu"),         # too little VRAM to matter
    (16, 6, True, "laptop-gpu"),         # this machine
    (32, 8, True, "laptop-gpu"),
    (16, 24, True, "laptop-gpu"),        # big GPU, little RAM
    (64, 24, True, "workstation"),
    (128, 48, True, "workstation"),
])
def test_profiles(ram, vram, gpu, profile):
    assert hardware.choose_profile(ram, vram, gpu) == profile
    assert profile in hardware.PROFILE_WEIGHTS


def _fake_psutil(total_gb, avail_gb, threads=16):
    return SimpleNamespace(
        virtual_memory=lambda: SimpleNamespace(total=total_gb * GB,
                                               available=avail_gb * GB),
        cpu_count=lambda logical=True: threads)


def test_detect_combines_ram_and_gpu(monkeypatch):
    hardware.detect.cache_clear()
    monkeypatch.setattr(hardware, "_psutil", lambda: _fake_psutil(15.7, 9))
    monkeypatch.setattr(hardware, "query_gpu", lambda: {
        "name": "RTX 3050", "vram_total_gb": 6.0, "vram_used_gb": 0.1,
        "vram_free_gb": 5.9})
    try:
        hw = hardware.detect()
        assert hw.profile == "laptop-gpu" and hw.gpu_name == "RTX 3050"
        assert hw.ram_total_gb == 15.7 and "6.0 GB VRAM" in hw.detail
    finally:
        hardware.detect.cache_clear()


def test_detect_without_gpu(monkeypatch):
    hardware.detect.cache_clear()
    monkeypatch.setattr(hardware, "_psutil", lambda: _fake_psutil(8, 3, 4))
    monkeypatch.setattr(hardware, "query_gpu", lambda: None)
    try:
        hw = hardware.detect()
        assert hw.profile == "laptop-cpu" and hw.gpu_name is None
        assert "no NVIDIA GPU" in hw.detail
    finally:
        hardware.detect.cache_clear()


def test_headroom_counts_memory_held_by_ollama(monkeypatch):
    monkeypatch.setattr(hardware, "_psutil", lambda: _fake_psutil(16, 6))
    monkeypatch.setattr(hardware, "query_gpu", lambda: {
        "name": "g", "vram_total_gb": 6.0, "vram_used_gb": 5.0,
        "vram_free_gb": 1.0})
    h = hardware.headroom([{"name": "qwen2.5:7b-instruct", "vram_gb": 4.0,
                            "size_gb": 5.5}])
    assert h["ram_available_gb"] == 6.0 and h["vram_free_gb"] == 1.0
    assert h["ollama_held_vram_gb"] == 4.0
    assert h["ollama_held_ram_gb"] == 1.5              # the part not on GPU
    assert h["ollama_resident"] == ["qwen2.5:7b-instruct"]


def test_real_detection_runs_on_this_machine():
    hardware.detect.cache_clear()
    hw = hardware.detect()
    assert hw.ram_total_gb > 0 and hw.cpu_threads > 0
    assert hw.profile in hardware.PROFILE_WEIGHTS
