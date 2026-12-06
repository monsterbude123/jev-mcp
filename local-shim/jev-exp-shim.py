# jev-exp-shim: 在实验端口（8920–8929）起 / 停一个实验 shim。env 复制自 config（含 token，不打印、不进命令行）。
# 用法:
#   python jev-exp-shim.py start --port 8920 --model "<被测模型 key>" [--label <标签>] [--upstream <URL>]
#                                [--token-file <本地文件> [--token-var <变量名>]] [--timeout-ms 60000]
#   python jev-exp-shim.py stop --port 8920
#   python jev-exp-shim.py status
# start: 端口必须在 8920–8929 且空闲 → 复制 config 的 jev-local env → 改写 JEV_SHIM_PORT / JEV_SHIM_MODEL /
#        JEV_SHIM_UPSTREAM_TIMEOUT_MS（默认 60000，生产是 240000）/ JEV_SHIM_LOG_DIR（~/.zcode/jev-logs/experiments/<端口>-<标签>）
#        → 后台拉起 → 等 /diag。模型的驻留与卸载不在这里做（加载前先确认 jev-freeze-check.py 的显存行是 OK）。
#        --upstream 换到另一个服务商（协议 / 主机 / 端口任一不同）时必须同时给 --token-file：config 里的 token 属于原上游。
#        不支持把 key 写在命令行（会进 shell 历史和会话记录）。
# stop:  只结束该端口上镜像名为 node.exe 的监听进程（仅 Windows）。生产端口 8917 永远拒绝。
import argparse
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
HERE = os.path.dirname(os.path.abspath(__file__))
PRODUCTION_PORT = 8917
EXP_PORTS = set(range(8920, 8930))
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # loopback must bypass system proxies


def listeners(port):
    out = subprocess.run(["netstat", "-ano"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, encoding="utf-8", errors="replace", timeout=30).stdout
    pids = set()
    for line in (out or "").splitlines():
        p = line.split()
        if len(p) >= 5 and p[0].upper() == "TCP" and p[3].upper() == "LISTENING" and p[1].upper().endswith(":%d" % port):
            if p[4].isdigit() and p[4] != "0":
                pids.add(int(p[4]))
    return sorted(pids)


def image_name(pid):
    out = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/FO", "CSV", "/NH"], stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", timeout=30).stdout
    m = re.search(r'"([^"]+)"', out or "")
    return m.group(1).lower() if m else None


def diag(port):
    try:
        return json.load(OPENER.open("http://127.0.0.1:%d/diag" % port, timeout=2))
    except Exception:
        return None


def stack():
    srv = json.load(open(CONFIG, encoding="utf-8"))["mcp"]["servers"]["jev-local"]
    # 父环境里的 jev 变量一律不继承（实验残留不得泄进来），只用 config 的
    env = {k: v for k, v in os.environ.items() if not k.startswith(("JEV_SHIM_", "JEV_MCP_", "JEV_API_"))}
    env.update({k: str(v) for k, v in (srv.get("env") or {}).items()})
    return srv, env


def origin(url):
    """服务商 = 协议 + 主机 + 端口；路径不同不算换服务商。"""
    u = urlsplit(url or "")
    return (u.scheme.lower(), (u.hostname or "").lower(), u.port)


def start(ns):
    port = ns.port
    if port == PRODUCTION_PORT or port not in EXP_PORTS:
        print("[ABORT] 实验端口只能是 8920–8929（生产端口 8917 永远拒绝）")
        return 2
    if listeners(port):
        print("[ABORT] 端口 %d 已被占用（PID %s）—— 先 jev-exp-shim.py stop --port %d 或换端口" % (port, listeners(port), port))
        return 2
    if ns.token_var and not ns.token_file:
        print("[ABORT] --token-var 只能和 --token-file 一起用")
        return 2
    if ns.token_file and not os.path.isfile(ns.token_file):
        print("[ABORT] --token-file 指向的文件不存在：%s" % os.path.abspath(ns.token_file))
        return 2
    try:
        srv, env = stack()
    except Exception as e:
        print("[ABORT] 读不到 config 里的 jev-local：%s（%s）" % (CONFIG, e))
        return 2
    prod_model, prod_upstream = env.get("JEV_SHIM_MODEL"), env.get("JEV_SHIM_UPSTREAM")  # 改写前记下生产值（收尾提示要用）
    env["JEV_SHIM_PORT"] = str(port)
    env["JEV_SHIM_MODEL"] = ns.model
    env["JEV_SHIM_UPSTREAM_TIMEOUT_MS"] = str(ns.timeout_ms)
    upstream_changed = bool(ns.upstream) and ns.upstream != prod_upstream
    if upstream_changed:
        if origin(ns.upstream) != origin(prod_upstream) and not ns.token_file:
            print("[ABORT] 上游换到了另一个服务商（%s → %s）却没有给凭据：config 里的 token 属于原上游。"
                  "加 --token-file <本地文件> [--token-var <变量名>]；不要把 key 写在命令行" % (prod_upstream, ns.upstream))
            return 2
        env["JEV_SHIM_UPSTREAM"] = ns.upstream
        if ns.token_file:
            print("[NOTE] 上游改为 %s，凭据取自 --token-file" % ns.upstream)
        else:
            print("[NOTE] 上游地址改为 %s，但服务商没变（协议 / 主机 / 端口相同）：沿用 config 的 token" % ns.upstream)
    if ns.token_file:
        env.pop("JEV_SHIM_TOKEN", None)  # 环境变量里的 token 优先级最高，不清掉的话 token 文件不生效
        env["JEV_SHIM_TOKEN_FILE"] = os.path.abspath(ns.token_file)
        env["JEV_SHIM_TOKEN_VAR"] = ns.token_var or ""
    # 额外设置 shim 的环境变量（形如 JEV_SHIM_REASONING_EFFORT=none）。
    # 父进程的 JEV_SHIM_* 一律不继承（第 62 行），所以这里只能显式传；
    # 只接受 JEV_SHIM_ 前缀，避免把任意变量塞进子进程。
    for item in ns.set_env or []:
        if "=" not in item:
            print("[ABORT] --set-env 要写成 KEY=VALUE：%r" % item)
            return 2
        k, v = item.split("=", 1)
        k = k.strip()
        if not k.startswith("JEV_SHIM_"):
            print("[ABORT] --set-env 只接受 JEV_SHIM_ 前缀的键：%r" % k)
            return 2
        env[k] = v
        print("[NOTE] 设置 %s=%s" % (k, v))
    mem = jev_gpuinfo.nvidia_memory()
    if mem:
        print("[INFO] 显存已用 %d / %d MiB（%.0f%%）。本命令不加载模型；要加载被测模型，先确认 jev-freeze-check.py 的显存行是 OK"
              % (mem[0], mem[1], 100.0 * mem[0] / max(mem[1], 1)))
    log_dir = os.path.expanduser(os.path.join("~", ".zcode", "jev-logs", "experiments", "%d-%s" % (port, re.sub(r"[^A-Za-z0-9._-]+", "-", ns.label or ns.model))))
    env["JEV_SHIM_LOG_DIR"] = log_dir
    os.makedirs(log_dir, exist_ok=True)
    out_path = os.path.join(log_dir, "shim.out.log")
    with open(out_path, "ab") as fh:
        subprocess.Popen([srv.get("command") or "node", os.path.join(HERE, "jev-shim.mjs")], env=env, stdin=subprocess.DEVNULL,
                         stdout=fh, stderr=fh, creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
    t0 = time.time()
    while time.time() - t0 < 20:
        d = diag(port)
        if d:
            print("[started] 实验 shim 端口 %d | 裁判模型 %s | 上游 %s | 上游超时 %d ms | 日志 %s" % (
                port, d.get("model"), d.get("upstream"), ns.timeout_ms, log_dir))
            if ns.model == prod_model and not upstream_changed:
                tail = "被测模型就是 config 的生产模型，不要卸载"
            elif upstream_changed:
                tail = "被测模型在另一个上游上，不占 LM Studio；若这次实验在 LM Studio 里另外加载过模型，按 key 卸载"
            else:
                tail = "lms unload \"%s\"" % ns.model
            print("收尾顺序：python %s stop --port %d → %s → jev-freeze-check.py" % (os.path.basename(__file__), port, tail))
            return 0
        if listeners(port) == []:
            time.sleep(0.1)
    print("[ABORT] 实验 shim 未在 20s 内就绪，启动输出见 %s" % out_path)
    return 2


def production_alive():
    """生产端口 8917 上是否还有 shim 在应答。实验收尾必查：实验期间生产可能已经掉了。"""
    try:
        d = diag(PRODUCTION_PORT)
        return bool(d and d.get("model"))
    except Exception:
        return False


def stop(ns):
    if ns.port == PRODUCTION_PORT:
        print("[ABORT] 拒绝：8917 是生产端口（生产只能用 jev-freeze-check.py --restore）")
        return 2
    pids = listeners(ns.port)
    if not pids:
        print("[stop] 端口 %d 上没有监听" % ns.port)
        return 0
    for pid in pids:
        name = image_name(pid)
        if name != "node.exe":
            print("[ABORT] 端口 %d 的监听进程是 %s（PID %d），不是 node.exe —— 拒绝结束它" % (ns.port, name or "未知程序", pid))
            return 2
    for pid in pids:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    for _ in range(40):
        if not listeners(ns.port):
            print("[stopped] 端口 %d 已释放" % ns.port)
            # 实验收尾必查生产：生产可能在实验期间掉了（2026-12-06 实测过一次，原因未查明）。
            if production_alive():
                print("[OK] 生产端口 %d 仍有 shim 在跑" % PRODUCTION_PORT)
            else:
                print("[WARN] 生产端口 %d 上没有 shim 在跑 —— 生产可能已经掉了；"
                      "查法：python jev-freeze-check.py（只核对），恢复：--restore" % PRODUCTION_PORT)
            return 0
        time.sleep(0.25)
    print("[ABORT] 端口 %d 上的进程未退出" % ns.port)
    return 2


def status(ns):
    rows = []
    for port in sorted(EXP_PORTS):
        pids = listeners(port)
        if pids:
            d = diag(port) or {}
            rows.append("%d→PID %s model=%s" % (port, pids, d.get("model")))
    print("实验端口（8920–8929）监听：%s" % (", ".join(rows) if rows else "无"))
    exe = shutil.which("lms") or os.path.expanduser(os.path.join("~", ".lmstudio", "bin", "lms.exe"))
    if os.path.isfile(exe):
        try:
            ps = json.loads(subprocess.run([exe, "ps", "--json"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                           encoding="utf-8", errors="replace", timeout=30).stdout or "[]")
            print("LM Studio 驻留：%s" % ", ".join("%s（上下文 %s）" % (m.get("identifier"), m.get("contextLength")) for m in ps))
        except Exception:
            print("LM Studio 驻留：lms 不可用")
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start")
    s.add_argument("--port", type=int, required=True)
    s.add_argument("--model", required=True, help="被测模型的精确 key（LM Studio 里显示的那个）")
    s.add_argument("--label", default="")
    s.add_argument("--upstream", default="", help="换成别的 chat/completions URL；换服务商时必须同时给 --token-file")
    s.add_argument("--token-file", default="", help="上游用的本地 key 文件（.env 或单行 key）；不上命令行")
    s.add_argument("--token-var", default="", help="--token-file 是 .env 时取哪个变量（不给则取第一个像 key 的变量）")
    s.add_argument("--timeout-ms", type=int, default=60000)
    s.add_argument("--set-env", action="append", metavar="JEV_SHIM_KEY=VALUE",
                   help="给实验 shim 额外设置环境变量，可重复；只接受 JEV_SHIM_ 前缀")
    t = sub.add_parser("stop")
    t.add_argument("--port", type=int, required=True)
    sub.add_parser("status")
    ns = ap.parse_args()
    fn = {"start": start, "stop": stop, "status": status}[ns.cmd]
    sys.exit(fn(ns))


if __name__ == "__main__":
    main()
