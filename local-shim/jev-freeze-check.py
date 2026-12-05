# jev-freeze-check: jev-local 判断栈的「生产面一致性与健康」门禁。
# 生产面唯一真相源 = ZCode config.json → mcp.servers.jev-local.env。
# 核对三处是否与之一致：运行中的 shim（model / upstream）、config 内部（JEV_MCP_MODEL）、
# LM Studio 驻留模型（上游为 LM Studio 时：config 指定的模型必须已驻留）。
# 健康项（只读取数，不改任何状态；显存量法在 jev_gpuinfo.py）：
#   显存溢出  模型引擎（llama-server）放进共享内存的量 > 1024 MiB → FAIL（缓存溢出到系统内存：推理变慢，并可能拖垮桌面；
#             正常进程的共享内存只有几十 MiB）
#   显存余量  整卡已用 ≥ 95% 而没有溢出 → WARN（不影响生产验收；加载任何模型前必须先腾出余量）
#   代码新旧  进程里跑的代码 ≠ 磁盘上的代码 → FAIL。shim 在 /diag 报 code_sha256 时按哈希精确比对；
#             旧版 shim 不报，才退回"脚本修改时间晚于进程启动时间"的近似判断
#   代码版本  磁盘上的 shim ≠ 上次 --restore 批准的哈希 → FAIL（生产 shim 不在时 launcher 会直接用工作区文件把它拉起，
#             未批准的改动会在重启机器或 ZCode 后上线）；没有批准记录 → WARN
# 实验端口：8920–8929 有残留监听判 FAIL（漂移/实验未收尾）；8918–8919（jev-audit 第二后端）与多驻留只给 WARN。
# 用法:
#   python jev-freeze-check.py             # 只核对
#   python jev-freeze-check.py --restore   # 驻留对齐 config → 结束生产端口上的 shim → 按 config 原样重启 → 记下批准的哈希 → 再核对（仅 Windows）
# 退出码: 0 一致且健康（WARN 行不阻断）
#         1 FAIL（漂移 / 实验端口残留 / 显存溢出 / 代码未生效或未批准） | 2 有项无法核对，或 --restore 被拒绝 / 失败
# 隐私: 不打印 token / key。
# 可选 config 键: JEV_LMS_CONTEXT_LENGTH=<正整数 token 数> —— 驻留时用 `-c` 限制上下文。【未验证，勿用】这条「卸载后按限上下文
#   重载」的路径还没实测过：设了它之后 --restore 会拒绝执行；确认要试（会卸载并重载生产驻留模型，须用户同意）就加
#   --allow-untested-context。值不是正整数时判 FAIL，不会被静默忽略。
# 已知边界: 按模型 key 字符串比对。同名 GGUF 被替换、量化或加载配置（上下文长度 / 并行槽位 / 卸载层数）发生变化时
#   仍会一致 —— 驻留详情行（路径 / 量化 / 上下文 / 并行）打印出来供人工比对。
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from urllib.parse import urlsplit

import jev_gpuinfo

CONFIG = os.environ.get("ZCODE_CONFIG") or os.path.expanduser(os.path.join("~", ".zcode", "cli", "config.json"))
DEFAULT_PORT = 8917
LMSTUDIO_PORT = 1234
EXP_PORTS = range(8918, 8930)  # jev-audit 第二后端 8918；实验 shim 8920+
BIG_CONTEXT = 65536            # 驻留上下文达到这个数就提示（KV 缓存随上下文线性增长；是否溢出以显存行为准）
SPILL_MIB = 1024               # 模型引擎放进共享内存的量超过它 = 缓存溢出
FULL_RATIO = 0.95              # 整卡已用达到它 = 余量不足
APPROVAL = os.path.expanduser(os.path.join("~", ".zcode", "jev-logs", "approved-shim.json"))  # 上次 --restore 生效的 shim 哈希
# Loopback must bypass system proxies (registry proxies route 127.0.0.1 through e.g. :10808).
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
HINTS = {  # FAIL 行的类别 → 结论里给下一步
    "config": "config 缺项、不自洽或取值非法：改 config（先备份），改完重跑",
    "runtime": "漂移：python jev-freeze-check.py --restore（生产面变更只由用户明示触发）",
    "residency": "驻留：按 config 对齐 —— python jev-freeze-check.py --restore",
    "leftover": "实验端口残留：按 PID 结束（netstat -ano | findstr <端口> → taskkill /F /PID <pid>）",
    "memory": "显存溢出：处置需要用户决定（见该行）；不要自行卸载 / 重载生产驻留，也不要杀用户正在用的程序",
    "code": "代码：旧代码在跑，或工作区有未批准的改动 —— 先回归（jev-shim-selftest.py + 实验端口），"
            "经用户同意后 python jev-freeze-check.py --restore",
}


def http_json(url, timeout=5):
    with OPENER.open(urllib.request.Request(url), timeout=timeout) as r:
        return json.load(r)


def runtime(base):
    """生产 shim 的 /diag（拿不到再退 /health）；不可达返回 None。"""
    base = base.rstrip("/")
    for path in ("/diag", "/health"):
        try:
            return http_json(base + path)
        except Exception:
            continue
    return None


def lms_exe():
    exe = shutil.which("lms")
    if not exe:
        cand = os.path.expanduser(os.path.join("~", ".lmstudio", "bin", "lms.exe"))
        exe = cand if os.path.isfile(cand) else None
    return exe


def lms_run(args, timeout=30):
    """跑一条 lms 命令，返回 (returncode, 合并输出)；lms 不可用或超时返回 (None, 原因)。"""
    exe = lms_exe()
    if not exe:
        return None, "lms CLI not found"
    try:
        r = subprocess.run([exe] + args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, encoding="utf-8", errors="replace", timeout=timeout)
        return r.returncode, r.stdout or ""
    except Exception as e:
        return None, "%s: %s" % (type(e).__name__, str(e)[:80])


def lms_ps():
    """LM Studio 驻留条目列表（lms ps --json 的原样字段）；lms 不可用返回 None。"""
    code, out = lms_run(["ps", "--json"])
    if code is None:
        return None
    try:
        return json.loads(out or "[]")
    except Exception:
        return None


def lms_identifiers():
    ps = lms_ps()
    return None if ps is None else sorted(m.get("identifier", "") for m in ps)


def resident_entry(model):
    return next((m for m in (lms_ps() or []) if m.get("identifier") == model), None)


def ctx_problem(env):
    """config 的 JEV_LMS_CONTEXT_LENGTH 设了但不是正整数时返回说明，否则 None。"""
    v = env.get("JEV_LMS_CONTEXT_LENGTH")
    s = str(v if v is not None else "").strip()
    if not s:
        return None
    return None if s.isdigit() and int(s) > 0 else "JEV_LMS_CONTEXT_LENGTH=%r 不是正整数" % v


def ctx_from(env):
    """config 里可选的 JEV_LMS_CONTEXT_LENGTH：驻留时用 `-c` 限制上下文（KV 缓存随上下文线性增长）。"""
    v = str(env.get("JEV_LMS_CONTEXT_LENGTH") or "").strip()
    return int(v) if v.isdigit() and int(v) > 0 else None


def lms_load(model, ctx=None):
    """按精确 key 驻留（-y 防交互死等；ctx 给了就加 -c 限上下文），等到它出现在驻留列表；返回 (ok, 输出尾部)。"""
    code, out = lms_run(["load", model, "-y"] + (["-c", str(int(ctx))] if ctx else []), timeout=600)
    if code != 0:
        return False, " | ".join((out or "").strip().splitlines()[-4:]) or ("lms exit %s" % code)
    return wait_until(lambda: model in (lms_identifiers() or []), 30), (out or "").strip().splitlines()[-1:]


def listeners(ports):
    """一次 netstat 取回这些端口上的监听 PID：{port: [pid, ...]}。"""
    out = subprocess.run(["netstat", "-ano"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, encoding="utf-8", errors="replace", timeout=30).stdout
    found = {}
    for line in (out or "").splitlines():
        p = line.split()
        if len(p) >= 5 and p[0].upper() == "TCP" and p[3].upper() == "LISTENING":
            try:
                lport = int(p[1].upper().rsplit(":", 1)[1])
            except ValueError:
                continue
            if lport in ports and p[4].isdigit() and p[4] != "0":
                found.setdefault(lport, set()).add(int(p[4]))
    return {k: sorted(v) for k, v in found.items()}


def image_name(pid):
    """监听进程的可执行文件名（小写）。tasklist 在部分环境读不到其它会话 / 已分离的进程（返回空），
    再用 CIM 兜底；两种都读不到返回 None —— 调用方按「未知程序」拒绝结束它（2026-12-05 实跑 --restore 时发现）。"""
    try:
        out = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/FO", "CSV", "/NH"], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", timeout=30).stdout
        m = re.search(r'"([^"]+\.exe)"', out or "", re.I)
        if m:
            return m.group(1).lower()
    except Exception:
        pass
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              "Get-CimInstance Win32_Process -Filter \"ProcessId=%d\" | Select-Object -ExpandProperty Name" % pid],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                             errors="replace", timeout=30).stdout
        for line in (out or "").splitlines():
            line = line.strip()
            if line.lower().endswith(".exe"):
                return line.lower()
    except Exception:
        pass
    return None


def wait_until(fn, timeout):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if fn():
            return True
        time.sleep(0.25)
    return fn()


def shim_path(srv):
    """shim 脚本 = config 的 args[0]（launcher）同目录下的 jev-shim.mjs；找不到返回空串。"""
    args = srv.get("args") or []
    p = os.path.join(os.path.dirname(args[0]), "jev-shim.mjs") if args else ""
    return p if os.path.isfile(p) else ""


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def approved_hash():
    """上次 --restore 生效时记下的 shim 哈希；没有记录返回 None。"""
    try:
        return json.load(open(APPROVAL, encoding="utf-8")).get("sha256")
    except Exception:
        return None


def record_approval(sha):
    os.makedirs(os.path.dirname(APPROVAL), exist_ok=True)
    with open(APPROVAL, "w", encoding="utf-8") as fh:
        json.dump({"sha256": sha, "approved_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "by": "jev-freeze-check --restore"}, fh)


def process_start_epoch(pid):
    """进程创建时间（Unix 秒）；读不到返回 None。仅 Windows，不需要 PowerShell。"""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.argtypes, k.OpenProcess.restype = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE
        k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        k.CloseHandle.argtypes, k.CloseHandle.restype = [wintypes.HANDLE], wintypes.BOOL
        h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            c, e, kt, ut = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
            if not k.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kt), ctypes.byref(ut)):
                return None
            return (((c.dwHighDateTime << 32) | c.dwLowDateTime) / 1e7) - 11644473600
        finally:
            k.CloseHandle(h)
    except Exception:
        return None


def memory_rows(resident):
    """显存一行，三种结论：溢出（引擎共享内存超阈值 → FAIL）、余量不足但没有溢出（整卡 ≥ 95% → WARN）、正常（OK）。
    读不到整卡读数 → ??；读不到引擎计数器时无法判断是否溢出：整卡未满 → WARN，整卡已满 → ??（不冒充 FAIL）。"""
    mem = jev_gpuinfo.nvidia_memory()
    if mem is None:
        return [(" ?? ", "memory", "显存：nvidia-smi 不可用，无法核对余量")]
    used, total = mem
    ratio = used / float(total)
    procs = jev_gpuinfo.engine_gpu_mib()
    base = "显存：整卡已用 %d / %d MiB（%.0f%%）" % (used, total, ratio * 100)
    if procs is None:
        if ratio >= FULL_RATIO:
            return [(" ?? ", "memory", base + "；%s 的专用 / 共享内存读数不可得（GPU 计数器读不到），整卡又已用 ≥ %.0f%% —— "
                     "无法判断是否溢出，按「无法核对」处理（退出 2）：换到能读到计数器的环境重跑，或人工确认" % (jev_gpuinfo.ENGINE, FULL_RATIO * 100))]
        return [("WARN", "memory", base + "；%s 的专用 / 共享内存读数不可得（GPU 计数器读不到），无法判断是否溢出；整卡未满，先按余量不足处理"
                 % jev_gpuinfo.ENGINE)]
    if procs:
        base += "；%s（PID %s）专用 %d MiB + 共享内存 %d MiB" % (
            jev_gpuinfo.ENGINE, ",".join(str(p[0]) for p in procs), sum(p[1] for p in procs), sum(p[2] for p in procs))
    else:
        base += "；没有运行中的 %s 进程" % jev_gpuinfo.ENGINE
    rows = []
    shared = sum(p[2] for p in procs)
    if shared > SPILL_MIB:
        cfg = ("驻留上下文 %s、并行槽位 %s。" % (resident.get("contextLength"), resident.get("parallel"))) if resident else ""
        rows.append(("FAIL", "memory", base + " —— 缓存溢出到系统内存（阈值：共享内存 > %d MiB）。%s处置：经用户同意后在 config 设 "
                      "JEV_LMS_CONTEXT_LENGTH 再 --restore（该重载路径未实测，须加 --allow-untested-context）" % (SPILL_MIB, cfg)))
    elif ratio >= FULL_RATIO:
        rows.append(("WARN", "memory", base + " —— 余量不足但没有溢出（可能是别的程序在占显存）：不影响生产验收；加载任何模型前先腾出余量"))
    else:
        rows.append((" OK ", "memory", base))
    return rows


def code_rows(srv, port, rt):
    """代码两行：代码新旧（进程里跑的 vs 磁盘上的）与代码版本（磁盘上的 vs 上次 --restore 批准的）。"""
    shim = shim_path(srv)
    if not shim:
        return [(" ?? ", "code", "代码：找不到 shim 脚本（config 的 args[0] 同目录下）")]
    disk = sha256_file(shim)
    rows = []
    proc_hash = (rt or {}).get("code_sha256")
    if proc_hash:
        if proc_hash == disk:
            rows.append((" OK ", "code", "代码新旧：进程里跑的代码 = 磁盘上的代码（sha256 %s…）" % disk[:12]))
        else:
            rows.append(("FAIL", "code", "代码新旧：进程里跑的是旧代码（进程 %s… ≠ 磁盘 %s…）→ 经用户同意后 --restore 生效"
                         % (proc_hash[:12], disk[:12])))
    else:
        # 这台 shim 不报 code_sha256（旧版）：退回近似判断。git 操作只 touch 了文件而内容没变时也会命中，此时 --restore 无害；
        # 内容变了就必须先回归再 --restore。
        pids = listeners({port}).get(port, [])
        starts = [s for s in (process_start_epoch(p) for p in pids) if s]
        if not pids or not starts:
            rows.append((" ?? ", "code", "代码新旧：读不到端口 %d 上监听进程的启动时间，无法判断" % port))
        else:
            mtime, start = os.path.getmtime(shim), min(starts)
            fmt = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
            detail = "代码新旧（按修改时间近似，该进程不报代码哈希）：shim 脚本修改于 %s | 生产进程启动于 %s" % (fmt(mtime), fmt(start))
            if mtime > start + 1:
                rows.append(("FAIL", "code", detail + " → 生产进程里是启动时的旧代码；内容变了就先回归，再经用户同意后 --restore"))
            else:
                rows.append((" OK ", "code", detail))
    approved = approved_hash()
    if approved is None:
        rows.append(("WARN", "code", "代码版本：还没有批准记录（下一次 --restore 会记下当时生效的 shim 哈希）"))
    elif approved == disk:
        rows.append((" OK ", "code", "代码版本：工作区的 shim = 上次 --restore 批准的版本"))
    else:
        rows.append(("FAIL", "code", "代码版本：工作区的 shim（%s…）与上次批准的版本（%s…）不同 —— 生产 shim 不在时 launcher 会直接用工作区文件"
                     "把它拉起（重启机器或 ZCode 即上线）。先回归，再经用户同意 --restore；否则撤回改动" % (disk[:12], approved[:12])))
    return rows


def restore(srv, env, port, base):
    """驻留对齐 config → 结束生产端口上的 shim → 用 config 的 env 原样拉起 → 记下批准的哈希。模型名不经人手或记忆转写。"""
    if os.name != "nt":
        print("[ABORT] --restore 仅支持 Windows")
        return False
    prob = ctx_problem(env)
    if prob:
        print("[ABORT] config 的 %s —— 改成如 32768 的正整数，或删掉这个键" % prob)
        return False
    model, upstream = env.get("JEV_SHIM_MODEL"), env.get("JEV_SHIM_UPSTREAM")
    if urlsplit(upstream or "").port == LMSTUDIO_PORT:
        loaded = lms_identifiers()
        if loaded is None:
            print("[ABORT] 上游是 LM Studio 但 lms CLI 不可用，无法对齐驻留")
            return False
        ctx = ctx_from(env)
        resident = resident_entry(model)
        if resident is not None and ctx and int(resident.get("contextLength") or 0) != ctx:
            # 已驻留但上下文与 config 不一致：只动 config 指定的这一个模型——按 key 卸掉再重载。卸载没完成就停手。
            code, out = lms_run(["unload", model], timeout=120)
            if not (code == 0 and wait_until(lambda: model not in (lms_identifiers() or []), 60)):
                state = (resident_entry(model) or {}).get("status", "不在驻留列表")
                print("[ABORT] 按限上下文重载要先卸载 %s，但卸载没有完成（lms 退出码 %s；当前状态 %s）—— 未重启 shim，驻留未再改动"
                      % (model, code, state))
                return False
            resident = None
        if resident is None:
            print("[restore] 驻留 config 指定的模型：%s%s" % (model, "（上下文 %d）" % ctx if ctx else ""))
            ok, tail = lms_load(model, ctx)
            if not ok and ctx:
                # 限上下文加载失败：退回引擎默认加载，不让生产停在「没有驻留模型」的状态
                print("[ROLLBACK] 限上下文加载失败（%s）→ 按引擎默认配置重新加载" % (" / ".join(tail) or "无输出"))
                ok, tail = lms_load(model, None)
                print("[ROLLBACK] 默认加载%s%s" % ("成功" if ok else "失败", "" if ok else "（%s）" % (" / ".join(tail) or "无输出")))
                if not ok:
                    print("[ABORT] 生产驻留模型现在不在 LM Studio 里 —— 手动恢复：lms load \"%s\" -y" % model)
                else:
                    print("[ABORT] 限上下文这条路径不可用，已中止（未重启 shim）。去掉 config 的 JEV_LMS_CONTEXT_LENGTH 后再 --restore")
                return False
            if not ok:
                print("[ABORT] lms load 失败：%s" % (" / ".join(tail) or "（无输出）"))
                return False
            got = int((resident_entry(model) or {}).get("contextLength") or 0)
            if ctx and got != ctx:
                # 止损：引擎没有接受请求的上下文。模型已按它自己的选择驻留；不重启 shim、不再重试。
                print("[ABORT] 引擎没有接受限上下文：请求 %d，驻留上报 %d —— 已中止（未重启 shim），本次不再重试；"
                      "把 config 的 JEV_LMS_CONTEXT_LENGTH 改成引擎接受的值，或删掉" % (ctx, got))
                return False
            print("[restore] 已驻留：%s%s" % (model, "（上下文 %d）" % got if got else ""))
    pids = listeners({port}).get(port, [])
    for pid in pids:
        name = image_name(pid)
        if name != "node.exe":
            print("[ABORT] 端口 %d 的监听进程是 %s（PID %d），不是 node.exe —— 拒绝结束它" % (port, name or "未知程序", pid))
            return False
    for pid in pids:
        # 上面已确认是 node.exe。taskkill 在本机实测会被拒（"ERROR: Call cancelled"，进程仍在），失败就改用 Stop-Process。
        r = subprocess.run(["taskkill", "/F", "/PID", str(pid)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, encoding="utf-8", errors="replace", timeout=30)
        if r.returncode != 0:
            first = ((r.stdout or "").strip().splitlines() or ["退出码 %d" % r.returncode])[0]
            print("[restore] taskkill 未结束 PID %d（%s）→ 改用 Stop-Process" % (pid, first))
            subprocess.run(["powershell", "-NoProfile", "-Command",
                            "Stop-Process -Id %d -Force -ErrorAction SilentlyContinue" % pid],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    if not wait_until(lambda: not listeners({port}), 15):
        print("[ABORT] 端口 %d 上的旧 shim 未退出（taskkill 与 Stop-Process 都试过）" % port)
        return False
    shim = shim_path(srv)
    if not shim:
        print("[ABORT] 找不到 shim 脚本（由 config 的 args 推导）")
        return False
    # 父环境里的 shim 变量一律不继承（实验残留不得泄进生产进程），只用 config 的。
    child_env = {k: v for k, v in os.environ.items() if not k.startswith("JEV_SHIM_")}
    child_env.update({k: str(v) for k, v in env.items()})
    child_env["JEV_SHIM_PORT"] = str(port)
    log_dir = child_env.get("JEV_SHIM_LOG_DIR") or os.path.expanduser(os.path.join("~", ".zcode", "jev-logs"))
    os.makedirs(log_dir, exist_ok=True)
    out_path = os.path.join(log_dir, "shim-%d.out.log" % port)
    with open(out_path, "ab") as fh:
        subprocess.Popen([srv.get("command") or "node", shim], env=child_env, stdin=subprocess.DEVNULL, stdout=fh, stderr=fh,
                         creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
    if not wait_until(lambda: runtime(base) is not None, 20):
        print("[ABORT] shim 未在 20s 内就绪，启动输出见 %s" % out_path)
        return False
    record_approval(sha256_file(shim))
    print("[restore] 已按 config 重启生产 shim（端口 %d），并记下本次生效的代码哈希" % port)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--restore", action="store_true", help="先对齐驻留并按 config 重启生产 shim，再核对")
    ap.add_argument("--allow-untested-context", action="store_true",
                    help="允许 --restore 走「限上下文重载」路径（该路径未经实测；会卸载并重载生产驻留模型，须用户同意）")
    ns = ap.parse_args()
    try:
        srv = json.load(open(CONFIG, encoding="utf-8"))["mcp"]["servers"]["jev-local"]
    except Exception as e:
        print("[ABORT] 读不到 config 里的 jev-local：%s（%s）" % (CONFIG, e))
        sys.exit(2)
    env = srv.get("env") or {}
    base = env.get("JEV_API_BASE_URL") or "http://127.0.0.1:%d/" % DEFAULT_PORT
    port = int(env.get("JEV_SHIM_PORT") or urlsplit(base).port or DEFAULT_PORT)
    print("=== jev 生产面一致性与健康 | 真相源：%s → mcp.servers.jev-local.env" % CONFIG)
    if ns.restore:
        ctx = ctx_from(env)
        if ctx and not ns.allow_untested_context:
            print("[ABORT] config 设了 JEV_LMS_CONTEXT_LENGTH=%d，但「限上下文重载」这条路径还没实测过；"
                  "确认要试（会卸载并重载生产驻留模型，须用户同意）就加 --allow-untested-context" % ctx)
            sys.exit(2)
        if not restore(srv, env, port, base):
            sys.exit(2)

    rows = []  # (status, category, detail)；status ∈ OK / FAIL / WARN / ??
    model, upstream = env.get("JEV_SHIM_MODEL"), env.get("JEV_SHIM_UPSTREAM")
    if not model or not upstream:
        rows.append(("FAIL", "config", "config：JEV_SHIM_MODEL / JEV_SHIM_UPSTREAM 缺失"))
    prob = ctx_problem(env)
    if prob:
        rows.append(("FAIL", "config", "config：%s —— 改成如 32768 的正整数，或删掉这个键" % prob))
    rt = runtime(base)
    if rt is None:
        rows.append(("FAIL", "runtime", "运行态：生产 shim 不可达：%s" % base))
    else:
        rows.append((" OK " if rt.get("model") == model else "FAIL", "runtime",
                     "运行态模型：期望 %s | 实际 %s" % (model, rt.get("model"))))
        if rt.get("upstream"):
            rows.append((" OK " if rt.get("upstream") == upstream else "FAIL", "runtime",
                         "运行态上游：期望 %s | 实际 %s" % (upstream, rt.get("upstream"))))
    # 代码两行不依赖运行态：shim 不可达时（launcher 会用工作区当前文件把它拉起）更要看「代码版本」
    rows.extend(code_rows(srv, port, rt))
    mcp_model = env.get("JEV_MCP_MODEL")
    if mcp_model and mcp_model != model:
        rows.append(("FAIL", "config", "config 内部：JEV_MCP_MODEL=%s ≠ JEV_SHIM_MODEL=%s（请求里标注的模型不是实际裁判）"
                     "→ 把 JEV_MCP_MODEL 改成与 JEV_SHIM_MODEL 相同" % (mcp_model, model)))
    elif mcp_model:
        rows.append((" OK ", "config", "config 内部：JEV_MCP_MODEL = JEV_SHIM_MODEL"))
    rows.append((" OK " if env.get("JEV_PROVIDER") == "compatible" else "FAIL", "protocol",
                 "协议：JEV_PROVIDER=%s" % env.get("JEV_PROVIDER")))
    if urlsplit(upstream or "").port == LMSTUDIO_PORT:
        ps = lms_ps()
        if ps is None:
            rows.append((" ?? ", "residency", "LM Studio 驻留：lms CLI 不可用，无法核对"))
        else:
            loaded = sorted(m.get("identifier", "") for m in ps)
            mine = next((m for m in ps if m.get("identifier") == model), None)
            if mine is not None:
                rows.append((" OK ", "residency", "LM Studio 驻留：%s 已驻留" % model))
                quant = mine.get("quantization")
                quant = quant.get("name") if isinstance(quant, dict) else quant
                print("[INFO] 驻留详情（config 指定的模型；人工比对用，不参与判定）：%s | 量化 %s | 上下文 %s（上限 %s）| 并行槽位 %s | 状态 %s" % (
                    mine.get("path"), quant, mine.get("contextLength"), mine.get("maxContextLength"), mine.get("parallel"),
                    mine.get("status")))
                ctx, have = ctx_from(env), int(mine.get("contextLength") or 0)
                if ctx:
                    rows.append((" OK " if have == ctx else "FAIL", "residency",
                                 "驻留上下文：期望 %d（config JEV_LMS_CONTEXT_LENGTH）| 实际 %d%s" % (
                                     ctx, have, "" if have == ctx else " → --restore 会按 key 重载（该路径未实测，须加 --allow-untested-context）")))
                elif have >= BIG_CONTEXT:
                    rows.append(("WARN", "residency", "驻留上下文 %d、并行槽位 %s：缓存随上下文线性增长，是否溢出以显存行为准" % (
                        have, mine.get("parallel"))))
                rows.extend(memory_rows(mine))
            else:
                rows.append(("FAIL", "residency", "LM Studio 驻留：期望 %s | 实际 %s → python %s --restore" % (
                    model, loaded or "（空）", os.path.basename(__file__))))
                rows.extend(memory_rows(None))
            extra = [m for m in loaded if m != model]
            if extra:
                rows.append(("WARN", "residency", "LM Studio 多驻留：config 之外还有 %s —— 若是你在 LM Studio 里自己用的可忽略；"
                             "否则是实验残留（占显存），确认不用后按 key 卸载：lms unload \"<key>\"；它们的上下文看 lms ps" % extra))
    exp = listeners(set(EXP_PORTS))
    exp.pop(port, None)  # config 指定的生产端口本身不算残留（换端口后它可能落在区间内）
    hard = {p: v for p, v in exp.items() if p >= 8920}
    soft = {p: v for p, v in exp.items() if p < 8920}
    if hard:
        rows.append(("FAIL", "leftover", "实验端口残留监听：%s —— 实验未收尾；按 PID 结束（netstat -ano | findstr <端口> → taskkill /F /PID <pid>）"
                     % ", ".join("%d→PID %s" % (p, pids) for p, pids in sorted(hard.items()))))
    if soft:
        rows.append(("WARN", "leftover", "8918–8919 有监听：%s —— 若是 jev-audit 的第二后端在跑且是有意的可忽略；否则按 PID 结束"
                     % ", ".join("%d→PID %s" % (p, pids) for p, pids in sorted(soft.items()))))

    for status, _, detail in rows:
        print("[%s] %s" % (status, detail))
    fails = [r for r in rows if r[0] == "FAIL"]
    n_warn = sum(1 for r in rows if r[0] == "WARN")
    n_unknown = sum(1 for r in rows if r[0] == " ?? ")
    if fails:
        print("结论：不通过（FAIL %d 项）" % len(fails))
        for cat in sorted({r[1] for r in fails}):
            print("  → " + HINTS.get(cat, cat))
        sys.exit(1)
    if n_unknown:
        print("结论：未发现漂移，但有 %d 项无法核对（退出 2）" % n_unknown)
        sys.exit(2)
    tail = "，另有 %d 项提示（WARN，不阻断；看一眼判断是不是你自己在用的东西）" % n_warn if n_warn else ""
    print("结论：一致且健康（%d 项）%s" % (len(rows), tail))
    sys.exit(0)


if __name__ == "__main__":
    main()
