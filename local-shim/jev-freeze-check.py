# jev-freeze-check: jev-local 判断栈的「生产面一致性与健康」门禁。
# 生产面唯一真相源 = ZCode config.json → mcp.servers.jev-local.env。
# 核对三处是否与之一致：运行中的 shim（model / upstream）、config 内部（JEV_MCP_MODEL）、
# LM Studio 驻留模型（上游为 LM Studio 时：config 指定的模型必须已驻留）。
# 健康项（只读取数，不改任何状态；显存量法在 jev_hostops.py）：
#   显存溢出  模型引擎（llama-server）放进共享内存的量 > 1024 MiB → FAIL（缓存溢出到系统内存：推理变慢，并可能拖垮桌面；
#             正常进程的共享内存只有几十 MiB）
#   显存余量  整卡已用 ≥ 95% 而没有溢出 → WARN（不影响生产验收；加载任何模型前必须先腾出余量）
#   代码新旧  进程里跑的代码 ≠ 磁盘上的代码 → FAIL。shim 在 /diag 报 code_sha256 时按哈希精确比对；
#             旧版 shim 不报，才退回"脚本修改时间晚于进程启动时间"的近似判断
#   代码版本  磁盘上的 shim ≠ 上次 --restore 批准的哈希 → FAIL（生产 shim 不在时 launcher 会直接用工作区文件把它拉起，
#             未批准的改动会在重启机器或 ZCode 后上线）；没有批准记录 → WARN
# 实验端口：8920–8929 有残留监听判 FAIL（漂移/实验未收尾）；8918–8919（遥测第二后端）与多驻留只给 WARN。
# 用法:
#   python jev-freeze-check.py             # 只核对
#   python jev-freeze-check.py --gpu       # 只打显存读数（整卡占用 / 引擎专用与共享）
#   python jev-freeze-check.py --self-test # 零依赖回归：mock 远端 SystemOne，覆盖直连探针 / 判据 / --restore 拒绝
# 直连模式（issue #124）：JEV_API_BASE_URL 不指向本机 shim（host 非回环，或端口 ≠ JEV_SHIM_PORT；
# 或显式 JEV_DIRECT=1，config env / 进程环境均可）时自动切换口径——运行态 = /health 前置存活 +
# POST 最小 noul 探针（远端没有 /diag，不拉模型名对账）；代码新旧记 N/A（远端代码不从本机核对）；
# --restore 拒绝（直连无 shim 漂移可对齐：内核 env 每次 MCP 会话由 launcher 现拉，sidecar 仅空转占位）。
#   python jev-freeze-check.py --restore   # 驻留对齐 config → 结束生产端口上的 shim → 按 config 原样重启 → 记下批准的哈希 → 再核对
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
import urllib.error
import urllib.request
from urllib.parse import urlsplit

# 兄弟模块 jev_hostops：隔离模式（-I / -P / PYTHONSAFEPATH）下脚本目录不进 sys.path，显式补上（幂等）
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import jev_hostops

CONFIG = os.environ.get("ZCODE_CONFIG") or os.path.expanduser(os.path.join("~", ".zcode", "cli", "config.json"))
DEFAULT_PORT = 8917
LMSTUDIO_PORT = 1234
EXP_PORTS = range(8918, 8930)  # 遥测第二后端 8918；实验 shim 8920+
BIG_CONTEXT = 65536            # 驻留上下文达到这个数就提示（KV 缓存随上下文线性增长；是否溢出以显存行为准）
SPILL_MIB = 1024               # 模型引擎放进共享内存的量超过它 = 缓存溢出
FULL_RATIO = 0.95              # 整卡已用达到它 = 余量不足
APPROVAL = os.environ.get("JEV_APPROVAL_FILE") or os.path.expanduser(os.path.join("~", ".zcode", "jev-logs", "approved-shim.json"))  # 上次 --restore 生效的 shim 哈希（JEV_APPROVAL_FILE 仅供 --self-test 换路径）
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


def is_direct(base, env):
    """直连判据（issue #124）：JEV_API_BASE_URL 不指向本机 shim → True。host 非回环、或端口 ≠
    JEV_SHIM_PORT（缺省 8917）即直连；显式 JEV_DIRECT=1（config env 或进程环境）强制 True。"""
    flag = str(env.get("JEV_DIRECT") or os.environ.get("JEV_DIRECT") or "").strip().lower()
    if flag in ("1", "true", "yes"):
        return True
    u = urlsplit(base)
    host = (u.hostname or "").lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        return True
    try:
        bport = u.port
    except ValueError:
        return True
    return bport != int(env.get("JEV_SHIM_PORT") or DEFAULT_PORT)


def probe_direct(base, env):
    """直连运行态探针（issue #124）：/health 前置存活（可选；HTTP 错误只表示没有该端点）→
    POST 最小 noul 题（SystemOne 契约逐字 base；带 JEV_API_KEY 发 Bearer）。远端没有 /diag，
    不拉模型名对账——能按契约返回合法答案即判活。返回 (ok, detail)；detail 不含 key。"""
    base = base.rstrip("/")
    pre = ""
    try:
        http_json(base + "/health", timeout=10)
        pre = "/health 可达；"
    except urllib.error.HTTPError:
        pass  # 远端没有 /health（404/405 等）：前置检查跳过，以 POST 探针为准
    except urllib.error.URLError as e:
        return False, "运行态：远端不可达（GET /health：%s）" % getattr(e, "reason", e)
    except Exception:
        pass  # /health 响应非 JSON 等：前置检查只作参考
    payload = {"model": env.get("JEV_SHIM_MODEL") or "probe", "state": {},
               "questions": {"probe": {"type": "noul", "instructions": "The sky is blue."}}}
    headers = {"Content-Type": "application/json"}
    key = str(env.get("JEV_API_KEY") or "")
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(base + "/", data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers)
    try:
        with OPENER.open(req, timeout=120) as r:
            resp = json.load(r)
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:80]
        except Exception:
            pass
        return False, "运行态：直连探针 HTTP %s（%s）—— 核对 JEV_API_BASE_URL 路径与 JEV_API_KEY" % (e.code, body)
    except Exception as e:
        return False, "运行态：直连探针失败（%s: %s）" % (type(e).__name__, str(e)[:80])
    ans = ((resp or {}).get("answers") or {}).get("probe")
    noul = ans.get("noul") if isinstance(ans, dict) else None
    ok = isinstance(noul, (int, float)) and not isinstance(noul, bool) and 0 <= noul <= 1
    if not ok:
        return False, "运行态：直连探针返回形状不对（answers.probe 缺合法 noul）—— 核对远端契约与路径"
    model_back = (resp or {}).get("model")
    return True, "运行态：直连探针通过（%snoul=%.2f%s）" % (
        pre, float(noul), "；端点上报 model=%s" % model_back if model_back else "")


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
    """这些端口上的监听 PID：{port: [pid, ...]}（跨平台；实现在 jev_hostops）。"""
    return jev_hostops.listeners(ports)


def image_name(pid):
    """监听进程的可执行文件名（小写）；读不到返回 None（调用方按「未知程序」拒绝结束它）。"""
    return jev_hostops.image_name(pid)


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
    """进程创建时间（Unix 秒）；读不到返回 None（跨平台；实现在 jev_hostops）。"""
    return jev_hostops.process_start_epoch(pid)


def memory_rows(resident):
    """显存一行，三种结论：溢出（引擎共享内存超阈值 → FAIL）、余量不足但没有溢出（整卡 ≥ 95% → WARN）、正常（OK）。
    读不到整卡读数 → ??；读不到引擎计数器时无法判断是否溢出：整卡未满 → WARN，整卡已满 → ??（不冒充 FAIL）。"""
    mem = jev_hostops.nvidia_memory()
    if mem is None:
        return [(" ?? ", "memory", "显存：nvidia-smi 不可用，无法核对余量")]
    used, total = mem
    ratio = used / float(total)
    procs = jev_hostops.engine_gpu_mib()
    base = "显存：整卡已用 %d / %d MiB（%.0f%%）" % (used, total, ratio * 100)
    if procs is None:
        if ratio >= FULL_RATIO:
            return [(" ?? ", "memory", base + "；%s 的专用 / 共享内存读数不可得（GPU 计数器读不到），整卡又已用 ≥ %.0f%% —— "
                     "无法判断是否溢出，按「无法核对」处理（退出 2）：换到能读到计数器的环境重跑，或人工确认" % (jev_hostops.ENGINE, FULL_RATIO * 100))]
        return [("WARN", "memory", base + "；%s 的专用 / 共享内存读数不可得（GPU 计数器读不到），无法判断是否溢出；整卡未满，先按余量不足处理"
                 % jev_hostops.ENGINE)]
    if procs:
        base += "；%s（PID %s）专用 %d MiB + 共享内存 %d MiB" % (
            jev_hostops.ENGINE, ",".join(str(p[0]) for p in procs), sum(p[1] for p in procs), sum(p[2] for p in procs))
    else:
        base += "；没有运行中的 %s 进程" % jev_hostops.ENGINE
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


def code_rows(srv, port, rt, direct=False):
    """代码两行：代码新旧（进程里跑的 vs 磁盘上的）与代码版本（磁盘上的 vs 上次 --restore 批准的）。"""
    shim = shim_path(srv)
    if not shim:
        return [(" ?? ", "code", "代码：找不到 shim 脚本（config 的 args[0] 同目录下）")]
    disk = sha256_file(shim)
    rows = []
    if direct:
        # 直连（issue #124）：远端 SystemOne 的代码不从本机核对；sidecar shim 由 launcher 用工作区
        # 文件现拉——没有「进程快照」可对，也不该冒充 ?? 让结论误报「无法核对」。
        rows.append(("N/A", "code", "代码新旧：直连模式无本机生产 shim 进程可核对（sidecar 由 launcher 现拉工作区文件）；远端代码不在本机核对范围"))
    else:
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
        if not jev_hostops.is_node(name):
            print("[ABORT] 端口 %d 的监听进程是 %s（PID %d），不是 Node —— 拒绝结束它" % (port, name or "未知程序", pid))
            return False
    for pid in pids:
        # 上面已确认是 Node。taskkill 在本机实测会被拒（"ERROR: Call cancelled"，进程仍在），由 hostops 自动改用 Stop-Process。
        ok, detail = jev_hostops.kill_pid(pid)
        if not ok:
            print("[restore] PID %d 未结束（%s）" % (pid, detail))
    if not wait_until(lambda: not listeners({port}), 15):
        print("[ABORT] 端口 %d 上的旧 shim 未退出（两种结束方式都试过）" % port)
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
        jev_hostops.spawn_detached([srv.get("command") or "node", shim], child_env, fh)
    if not wait_until(lambda: runtime(base) is not None, 20):
        print("[ABORT] shim 未在 20s 内就绪，启动输出见 %s" % out_path)
        return False
    record_approval(sha256_file(shim))
    print("[restore] 已按 config 重启生产 shim（端口 %d），并记下本次生效的代码哈希" % port)
    return True


def self_test():
    """零依赖回归（issue #124）：mock 远端 SystemOne HTTP（/health + POST 契约），覆盖 is_direct 判据、
    直连探针三态（通过 / 形状不对 / 不可达）、全链路 exit 0（含代码新旧 N/A、无 --restore 指引）、
    --restore 直连拒绝。零 GPU、不碰真实 config / 批准文件（ZCODE_CONFIG + JEV_APPROVAL_FILE 都指临时目录）。"""
    import tempfile
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    cases = []

    def expect(name, got, want):
        cases.append((name, got == want, got if got != want else ""))

    expect("is_direct 显式 JEV_DIRECT=1", is_direct("http://127.0.0.1:8917/", {"JEV_DIRECT": "1"}), True)
    expect("is_direct 回环+shim端口→shim模式", is_direct("http://127.0.0.1:8917/v1/jev", {}), False)
    expect("is_direct 回环+他端口→直连", is_direct("http://127.0.0.1:9999/", {}), True)
    expect("is_direct 非回环→直连", is_direct("http://10.0.0.8:8000/v1/systemone", {}), True)

    class Handler(BaseHTTPRequestHandler):
        mode = "ok"

        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/health":
                data = b"{}"
                self.send_response(200)
            else:
                data = b""
                self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if Handler.mode == "ok":
                out = {"answers": {qid: {"noul": 0.9} for qid in (body.get("questions") or {})}}
            else:
                out = {"answers": {"probe": {"noul": "not-a-number"}}}
            data = json.dumps(out).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d/v1/systemone" % srv.server_address[1]
    penv = {"JEV_API_KEY": "dummy-selftest-token", "JEV_SHIM_MODEL": "jev-latest"}
    try:
        ok, detail = probe_direct(base, penv)
        expect("探针通过（mock ok）", ok, True)
        expect("探针通过 detail 含 noul 读数", "noul=" in detail, True)
        Handler.mode = "shape"
        ok, _ = probe_direct(base, penv)
        expect("探针形状不对判否", ok, False)
        ok, detail = probe_direct("http://127.0.0.1:1/v1/systemone", penv)
        expect("探针远端不可达判否", ok, False)
        expect("不可达 detail 归因 /health", "远端不可达" in detail, True)
        Handler.mode = "ok"  # 复位：后面的全链路子进程要打到 mock 的正常分支

        with tempfile.TemporaryDirectory() as td:
            shim_file = os.path.join(td, "jev-shim.mjs")
            with open(shim_file, "w", encoding="utf-8") as fh:
                fh.write("// selftest stub\n")
            cfg = {"mcp": {"servers": {"jev-local": {
                "command": "node", "args": [shim_file],
                "env": {"JEV_API_BASE_URL": base, "JEV_API_KEY": "dummy-selftest-token",
                        "JEV_SHIM_MODEL": "jev-latest", "JEV_SHIM_UPSTREAM": "http://127.0.0.1:9999",
                        "JEV_MCP_MODEL": "jev-latest", "JEV_PROVIDER": "compatible",
                        "JEV_SHIM_PORT": str(DEFAULT_PORT)}}}}}
            cfg_path = os.path.join(td, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh, ensure_ascii=False)
            with open(os.path.join(td, "approval.json"), "w", encoding="utf-8") as fh:
                json.dump({"sha256": sha256_file(shim_file)}, fh)
            run_env = dict(os.environ, ZCODE_CONFIG=cfg_path, JEV_APPROVAL_FILE=os.path.join(td, "approval.json"),
                           PYTHONIOENCODING="utf-8")

            def run(args):
                return subprocess.run([sys.executable, os.path.abspath(__file__)] + args, env=run_env,
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                      encoding="utf-8", errors="replace", timeout=180)

            # 宿主残留感知：main 路径的实验端口残留检查扫的是真实机器端口表（hard = p≥8920 → FAIL → exit 1），
            # mock 隔离不了它——宿主有残留时退出码被污染，改验 stdout 标记（探针/N/A 行不受影响）
            hard_leftover = {p: v for p, v in (listeners(set(EXP_PORTS)) or {}).items() if p >= 8920}
            if hard_leftover:
                print("  [SKIP] 退出码断言：宿主 %s 有实验残留监听，残留 FAIL 会污染子进程退出码——改验 stdout 标记" % sorted(hard_leftover))

            r = run([])
            if hard_leftover:
                expect("直连全链路 探针通过（残留机器改验 stdout）", "直连探针通过" in r.stdout, True)
                expect("直连全链路 代码新旧 N/A（残留机器改验 stdout）", "N/A" in r.stdout, True)
            else:
                expect("直连全链路 exit 0", r.returncode, 0)
                expect("直连全链路 探针通过", "直连探针通过" in r.stdout, True)
                expect("直连全链路 代码新旧 N/A", "N/A" in r.stdout, True)
                expect("直连全链路 无漂移 restore 指引", "漂移：python jev-freeze-check.py --restore" not in r.stdout, True)
            r = run(["--restore"])
            expect("直连 --restore 拒绝 exit 2", r.returncode, 2)
            expect("直连 --restore 拒绝文案", "没有可 --restore" in r.stdout, True)

            # ③ 运行态 FAIL 时：直连 hint 接管，不给出「--restore 对齐」的有害指引（issue #124 的最有害一条）
            cfg_bad = json.loads(json.dumps(cfg))
            cfg_bad["mcp"]["servers"]["jev-local"]["env"]["JEV_API_BASE_URL"] = "http://127.0.0.1:1/v1/systemone"
            cfg_bad_path = os.path.join(td, "config-bad.json")
            with open(cfg_bad_path, "w", encoding="utf-8") as fh:
                json.dump(cfg_bad, fh, ensure_ascii=False)
            r = subprocess.run([sys.executable, os.path.abspath(__file__)],
                               env=dict(run_env, ZCODE_CONFIG=cfg_bad_path),
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                               encoding="utf-8", errors="replace", timeout=180)
            expect("不可达全链路 exit 1", r.returncode, 1)
            expect("不可达全链路 给直连 hint", "无 shim 漂移，--restore 不适用" in r.stdout, True)
            expect("不可达全链路 无漂移 restore 指引", "漂移：python jev-freeze-check.py --restore" not in r.stdout, True)
    finally:
        srv.shutdown()
        srv.server_close()
    bad = [c for c in cases if not c[1]]
    for name, good, got in cases:
        print(("  ✓ " if good else "  ✗ ") + name + ("" if good else "  got=%r" % (got,)))
    print("self-test: %d/%d 通过" % (len(cases) - len(bad), len(cases)))
    sys.exit(1 if bad else 0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--restore", action="store_true", help="先对齐驻留并按 config 重启生产 shim，再核对")
    ap.add_argument("--self-test", action="store_true", help="零依赖回归：mock 远端 SystemOne，覆盖直连探针/判据/--restore 拒绝")
    ap.add_argument("--gpu", action="store_true", help="只打显存读数（整卡占用；引擎的专用 / 共享内存）后退出")
    ap.add_argument("--allow-untested-context", action="store_true",
                    help="允许 --restore 走「限上下文重载」路径（该路径未经实测；会卸载并重载生产驻留模型，须用户同意）")
    ns = ap.parse_args()
    if ns.self_test:
        self_test()
    if ns.gpu:
        mem = jev_hostops.nvidia_memory()
        print("nvidia-smi: %s" % ("不可用" if mem is None else "%d / %d MiB" % mem))
        procs = jev_hostops.engine_gpu_mib()
        print("%s 进程: %s" % (jev_hostops.ENGINE, "计数器读不到（该平台无法核对溢出）" if procs is None else (procs or "没在跑")))
        return
    try:
        srv = json.load(open(CONFIG, encoding="utf-8"))["mcp"]["servers"]["jev-local"]
    except Exception as e:
        print("[ABORT] 读不到 config 里的 jev-local：%s（%s）" % (CONFIG, e))
        sys.exit(2)
    env = srv.get("env") or {}
    base = env.get("JEV_API_BASE_URL") or "http://127.0.0.1:%d/" % DEFAULT_PORT
    port = int(env.get("JEV_SHIM_PORT") or urlsplit(base).port or DEFAULT_PORT)
    direct = is_direct(base, env)
    print("=== jev 生产面一致性与健康 | 真相源：%s → mcp.servers.jev-local.env" % CONFIG)
    if direct:
        print("[INFO] 直连模式：JEV_API_BASE_URL=%s 不指向本机 shim —— 运行态走远端最小探针；sidecar shim（端口 %d）由 launcher 现拉，仅空转占位"
              % (urlsplit(base).netloc, port))
    if ns.restore:
        if direct:
            print("[ABORT] 直连模式没有可 --restore 的本地生产 shim：运行态每次请求现打远端，内核 env 每次 MCP 会话由 launcher 现拉，不存在"
                  "「进程里跑的 ≠ config」的漂移；sidecar shim 只是占位，别对它做生产面操作")
            sys.exit(2)
        ctx = ctx_from(env)
        if ctx and not ns.allow_untested_context:
            print("[ABORT] config 设了 JEV_LMS_CONTEXT_LENGTH=%d，但「限上下文重载」这条路径还没实测过；"
                  "确认要试（会卸载并重载生产驻留模型，须用户同意）就加 --allow-untested-context" % ctx)
            sys.exit(2)
        if not restore(srv, env, port, base):
            sys.exit(2)

    rows = []  # (status, category, detail)；status ∈ OK / FAIL / WARN / ?? / N/A（直连下不可核对，不计入结论）
    model, upstream = env.get("JEV_SHIM_MODEL"), env.get("JEV_SHIM_UPSTREAM")
    if not model or not upstream:
        rows.append(("FAIL", "config", "config：JEV_SHIM_MODEL / JEV_SHIM_UPSTREAM 缺失"))
    prob = ctx_problem(env)
    if prob:
        rows.append(("FAIL", "config", "config：%s —— 改成如 32768 的正整数，或删掉这个键" % prob))
    rt = None
    if direct:
        ok, detail = probe_direct(base, env)
        rows.append((" OK " if ok else "FAIL", "runtime", detail))
    else:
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
    rows.extend(code_rows(srv, port, rt, direct))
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
        rows.append(("WARN", "leftover", "8918–8919 有监听：%s —— 若是遥测的第二后端在跑且是有意的可忽略；否则按 PID 结束"
                     % ", ".join("%d→PID %s" % (p, pids) for p, pids in sorted(soft.items()))))

    for status, _, detail in rows:
        print("[%s] %s" % (status, detail))
    fails = [r for r in rows if r[0] == "FAIL"]
    n_warn = sum(1 for r in rows if r[0] == "WARN")
    n_unknown = sum(1 for r in rows if r[0] == " ?? ")
    if fails:
        print("结论：不通过（FAIL %d 项）" % len(fails))
        for cat in sorted({r[1] for r in fails}):
            if direct and cat == "runtime":
                print("  → 直连：核对 JEV_API_BASE_URL / JEV_API_KEY 与远端服务状态（无 shim 漂移，--restore 不适用）")
            else:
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
