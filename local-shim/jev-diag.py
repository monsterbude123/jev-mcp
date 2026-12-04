# jev-diag: 汇总 jev-local 判断栈的运行诊断，输出可贴 issue 的报告。
# 用法:
#   python jev-diag.py                # 打印诊断摘要
#   python jev-diag.py --gh "标题"    # 摘要写入临时文件并调用 gh 生成 issue（需 gh 登录）
# 隐私: 报告不含 key/token，不含判断原文（只有错误码与元数据）。
import argparse
import json
import os
import subprocess
import time
import urllib.request

LOG_DIR = os.environ.get("JEV_SHIM_LOG_DIR", os.path.expanduser(r"~\.zcode\jev-logs"))
SHIM = os.environ.get("JEV_SHIM_URL", "http://127.0.0.1:8917/")


# Loopback must bypass system proxies (registry proxies route 127.0.0.1
# through e.g. :10808 and fail intermittently).
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def fetch_diag():
    try:
        with OPENER.open(SHIM + "diag", timeout=10) as r:
            return json.load(r)
    except Exception as e:
        return {"error": f"shim /diag 不可达: {e}"}


def tail(path, n=20):
    try:
        lines = open(path, encoding="utf-8", errors="ignore").read().splitlines()
        return lines[-n:]
    except OSError:
        return []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gh", metavar="标题", help="生成 GitHub issue（gh 已登录）")
    ns = ap.parse_args()

    diag = fetch_diag()
    err_lines = tail(os.path.join(LOG_DIR, "errors.jsonl"))
    screen_lines = tail(os.path.join(LOG_DIR, "webfetch-screen.jsonl"))

    rep = []
    rep.append("# jev-local 判断栈诊断报告")
    rep.append(f"_生成时间: {time.strftime('%Y-%m-%d %H:%M:%S')}_\n")
    if "error" in diag:
        rep.append(f"## shim 状态\n- 不可达: {diag['error']}")
    else:
        rep.append(
            "## shim 状态\n"
            f"- model: `{diag.get('model')}` / upstream: `{diag.get('upstream')}`\n"
            f"- uptime: {diag.get('uptime_s')}s\n"
            f"- counters: `{json.dumps(diag.get('counters', {}))}`\n"
            f"- log: `{diag.get('log_file')}`"
        )
    if err_lines:
        rep.append("\n## 最近错误（errors.jsonl 尾部）\n```json\n" + "\n".join(err_lines[-10:]) + "\n```")
    else:
        rep.append("\n## 最近错误\n- errors.jsonl 为空（无错误记录）")
    if screen_lines:
        rep.append("\n## WebFetch 安检记录（尾部）\n```json\n" + "\n".join(screen_lines[-5:]) + "\n```")
    rep.append("\n## 环境\n- OS: Windows, node: 依赖 shim /diag；如需版本请附 `node -v`、`lms ls`、`lms runtime ls` 输出")
    report = "\n".join(rep)
    print(report)

    if ns.gh:
        tf = os.path.join(os.environ.get("TEMP", "."), "jev-diag-issue.md")
        with open(tf, "w", encoding="utf-8") as f:
            f.write(report)
        cmd = ["gh", "issue", "create", "--title", ns.gh, "--body-file", tf]
        print("\n[jev-diag] 执行:", " ".join(cmd))
        print(subprocess.run(cmd, capture_output=True, text=True).stdout)


if __name__ == "__main__":
    main()
