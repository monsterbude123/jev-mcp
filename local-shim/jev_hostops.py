# jev_hostops: 宿主相关的操作（端口监听、进程名、结束进程、显存读数）——Windows / macOS / Linux 一套入口。
# 这里是这些事实的**唯一出处**：别在别的脚本里再写一份 netstat / tasklist / nvidia-smi 逻辑。
# 边界：只读 + 「结束自己拉起的进程」。不读 token、不改系统设置、不动用户正在用的程序。
# 读不到就是 None（不是 0）——「未知」和「健康」必须分得开。
import json
import os
import re
import shutil
import subprocess
import time

ENGINE = "llama-server"  # LM Studio 的推理引擎进程名（Windows 上带 .exe）

IS_WIN = os.name == "nt"
NODE_NAMES = ("node.exe", "node")  # 只认这两种，其余程序一律拒绝结束


def _run(argv, timeout=30):
    """跑一条命令，返回 stdout 文本；失败返回空串（不抛）。"""
    try:
        r = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, encoding="utf-8", errors="replace", timeout=timeout)
        return r.stdout or ""
    except Exception:
        return ""


def _listen_pids_win():
    """Windows：netstat -ano → {port: [pid]}。"""
    found = {}
    for line in _run(["netstat", "-ano"]).splitlines():
        p = line.split()
        if len(p) >= 5 and p[0].upper() == "TCP" and p[3].upper() == "LISTENING" and p[4].isdigit() and p[4] != "0":
            try:
                lport = int(p[1].upper().rsplit(":", 1)[1])
            except ValueError:
                continue
            found.setdefault(lport, set()).add(int(p[4]))
    return found


def _listen_pids_posix():
    """POSIX：ss -ltnpH（无 ss 则退回 lsof）→ {port: [pid]}。"""
    out = _run(["ss", "-ltnpH"])
    if out.strip():
        found = {}
        for line in out.splitlines():
            p = line.split()
            if len(p) < 4:
                continue
            m = re.search(r"pid=(\d+)", line)
            if not m:
                continue
            try:
                lport = int(p[3].rsplit(":", 1)[1])
            except ValueError:
                continue
            found.setdefault(lport, set()).add(int(m.group(1)))
        if found:
            return found
    found = {}
    for line in _run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"]).splitlines()[1:]:
        p = line.split()
        if len(p) < 2 or not p[1].isdigit():
            continue
        m = re.search(r"TCP\s+\S*:(\d+)\s+\(LISTEN\)", line)
        if m:
            found.setdefault(int(m.group(1)), set()).add(int(p[1]))
    return found


def listeners(ports):
    """这些端口上正在监听的 PID：{port: [pid, ...]}；读不到就是空 dict。"""
    want = set(ports)
    raw = _listen_pids_win() if IS_WIN else _listen_pids_posix()
    return {p: sorted(v) for p, v in raw.items() if p in want}


def image_name(pid):
    """进程的可执行文件名（小写、含扩展名）；读不到返回 None。"""
    if IS_WIN:
        # tasklist 在部分环境读不到其它会话 / 已分离的进程（返回空），再用 CIM 兜底。
        m = re.search(r'"([^"]+\.exe)"', _run(["tasklist", "/FI", "PID eq %d" % pid, "/FO", "CSV", "/NH"]), re.I)
        if m:
            return m.group(1).lower()
        for line in _run(["powershell", "-NoProfile", "-Command",
                          "Get-CimInstance Win32_Process -Filter \"ProcessId=%d\" | Select-Object -ExpandProperty Name" % pid
                          ]).splitlines():
            line = line.strip()
            if line.lower().endswith(".exe"):
                return line.lower()
        return None
    name = _run(["ps", "-p", str(pid), "-o", "comm="]).strip().splitlines()
    return os.path.basename(name[0]).lower() if name and name[0].strip() else None


def is_node(name):
    """这个进程名是不是 Node（只有 Node 才允许被本栈结束）。"""
    return bool(name) and os.path.basename(str(name)).lower() in NODE_NAMES


def kill_pid(pid):
    """结束一个 PID；(ok, 说明)。Windows 走 taskkill → Stop-Process，POSIX 走 TERM → KILL。"""
    if IS_WIN:
        r = subprocess.run(["taskkill", "/F", "/PID", str(pid)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, encoding="utf-8", errors="replace", timeout=30)
        if r.returncode == 0:
            return True, "taskkill"
        first = ((r.stdout or "").strip().splitlines() or ["退出码 %d" % r.returncode])[0]
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        "Stop-Process -Id %d -Force -ErrorAction SilentlyContinue" % pid],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        return False, "taskkill 未结束（%s）→ 已改用 Stop-Process" % first
    subprocess.run(["kill", "-TERM", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    for _ in range(20):
        if not image_name(pid):
            return True, "kill -TERM"
        time.sleep(0.25)
    subprocess.run(["kill", "-KILL", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    return False, "kill -TERM 未结束 → 已改用 kill -KILL"


def spawn_detached(argv, env, out_path):
    """后台起一个进程并脱离当前终端；返回 Popen。"""
    kwargs = {"env": env, "stdin": subprocess.DEVNULL, "stdout": out_path, "stderr": out_path}
    if IS_WIN:
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(argv, **kwargs)


def process_start_epoch(pid):
    """进程创建时间（Unix 秒）；读不到返回 None。"""
    if IS_WIN:
        try:
            import ctypes
            from ctypes import wintypes
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.OpenProcess.argtypes, k.OpenProcess.restype = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE
            k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
            h = k.OpenProcess(0x1000, False, int(pid))
            if not h:
                return None
            c, e, kc, ke = (wintypes.FILETIME() for _ in range(4))
            k.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kc), ctypes.byref(ke))
            k.CloseHandle(h)
            return (c.dwHighDateTime << 32 | c.dwLowDateTime) / 1e7 - 11644473600
        except Exception:
            return None
    # POSIX：ps 的 etime 是「已运行时长」，减掉就是启动时刻
    out = _run(["ps", "-p", str(pid), "-o", "etime="]).strip()
    m = re.match(r"(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)$", out) if out else None
    if not m:
        return None
    days, hours, minutes, seconds = (int(x) if x else 0 for x in m.groups())
    return time.time() - (days * 86400 + hours * 3600 + minutes * 60 + seconds)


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
    """(used_mib, total_mib)：第一块 NVIDIA 卡的占用与容量；没有 nvidia-smi 时返回 None。"""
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
    """[(pid, dedicated_mib, shared_mib)]：引擎各进程的专用 / 共享显存。
    [] = 没在跑；None = 读不到（未知不是零）。共享内存 = 从显存溢到系统内存的量，WDDM 下 nvidia-smi 看不到它；
    每进程计数器是 Windows 专有，其它平台返回 None（该平台无法核对溢出）。"""
    if not IS_WIN or not shutil.which("powershell"):
        return None
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", _PS % engine],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                           errors="replace", timeout=40)
        data = json.loads((r.stdout or "").strip() or "[]")
    except Exception:
        return None
    if isinstance(data, dict):
        data = [data]  # Windows PowerShell 会把单元素数组拆开
    if not isinstance(data, list):
        return None
    rows = [(int(d["pid"]), int(d["dedicated"]), int(d["shared"])) for d in data]
    return None if any(d < 0 or s < 0 for _, d, s in rows) else rows
