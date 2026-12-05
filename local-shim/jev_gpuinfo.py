# jev_gpuinfo: read-only GPU memory readings shared by jev-freeze-check.py and jev-exp-shim.py.
# nvidia-smi gives the card total/used (fast, ~0.1 s). Per-process dedicated vs shared usage comes
# from the Windows GPU counters (~2 s): "shared" is what spilled out of VRAM into system memory, and
# nvidia-smi cannot see it under WDDM. Nothing here changes GPU or driver state.
# Unknown readings come back as None — never as 0, which would read as "healthy".
import json
import os
import shutil
import subprocess

ENGINE = "llama-server"  # LM Studio's inference engine process (image name without .exe)

_PS = r'''
$p = @(Get-Process -Name '%s' -ErrorAction SilentlyContinue | ForEach-Object { $_.Id })
$out = @()
foreach ($i in $p) {
  $c = (Get-Counter -Counter "\GPU Process Memory(pid_$i*)\Dedicated Usage","\GPU Process Memory(pid_$i*)\Shared Usage" -ErrorAction SilentlyContinue).CounterSamples
  if (-not $c) { $out += [pscustomobject]@{ pid = $i; dedicated = -1; shared = -1 }; continue }
  $d = ($c | Where-Object { $_.Path -like '*dedicated usage*' } | Measure-Object -Property CookedValue -Sum).Sum
  $s = ($c | Where-Object { $_.Path -like '*shared usage*' } | Measure-Object -Property CookedValue -Sum).Sum
  $out += [pscustomobject]@{ pid = $i; dedicated = [int64]($d / 1MB); shared = [int64]($s / 1MB) }
}
if ($out.Count -eq 0) { Write-Output '[]' } else { $out | ConvertTo-Json -Compress }
'''


def nvidia_memory():
    """(used_mib, total_mib) of the first NVIDIA GPU from nvidia-smi; None when unavailable."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                             errors="replace", timeout=20).stdout
        used, total = (int(x.strip()) for x in (out or "").strip().splitlines()[0].split(",")[:2])
        return used, total
    except Exception:
        return None


def engine_gpu_mib(engine=ENGINE):
    """[(pid, dedicated_mib, shared_mib)] for the engine's processes.
    [] when none is running; None when the counters cannot be read (unknown is not zero)."""
    if os.name != "nt" or not shutil.which("powershell"):
        return None
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", _PS % engine],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                           errors="replace", timeout=40)
        data = json.loads((r.stdout or "").strip() or "[]")
    except Exception:
        return None
    if isinstance(data, dict):
        data = [data]  # Windows PowerShell unwraps a one-element array
    if not isinstance(data, list):
        return None
    rows = [(int(d["pid"]), int(d["dedicated"]), int(d["shared"])) for d in data]
    return None if any(d < 0 or s < 0 for _, d, s in rows) else rows


if __name__ == "__main__":
    used_total = nvidia_memory()
    print("nvidia-smi: %s" % ("unavailable" if used_total is None else "%d / %d MiB" % used_total))
    procs = engine_gpu_mib()
    print("%s processes: %s" % (ENGINE, "counters unreadable" if procs is None else procs or "none running"))
