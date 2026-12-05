# jev-audit: 判断质量遥测与分析。
# 三层输出：
#   1) 结构健康：fallback 率 / 解析失败率 / knowledge-prior 占比 / 0.5 占比 / 退化分布 / 延迟
#   2) 交叉复核（--cross N）：抽样 N 条历史判断，用第二后端（默认本地 LM Studio:1234）
#      重判同一材料，报告双模型一致率——独立模型间一致才有"参考价值"
#   3) 真值标签（--labels f.jsonl）：人工纠错记录 {req_id, expected}，带标签子集算准确率
# 用法:
#   python jev-audit.py                       # 结构健康报告
#   python jev-audit.py --cross 5             # + 交叉复核最近 5 条
#   python jev-audit.py --labels f.jsonl      # + 真值准确率
# 退出码: 0 健康 / 1 WARN / 2 ALARM
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request

LOG_DIR = os.environ.get("JEV_AUDIT_DIR", os.path.expanduser(os.path.join("~", ".zcode", "jev-logs")))  # 不读 JEV_SHIM_LOG_DIR：实验残留不得改变遥测来源
AUDIT_FILE = os.path.join(LOG_DIR, "audit.jsonl")
SHIM = os.environ.get("JEV_SHIM_URL", "http://127.0.0.1:8917/")


# Loopback must bypass system proxies (registry proxies route 127.0.0.1
# through e.g. :10808 and fail intermittently).
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def read_audit():
    recs = []
    try:
        for line in open(AUDIT_FILE, encoding="utf-8", errors="ignore"):
            line = line.strip()
            if line:
                try:
                    recs.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    except OSError:
        pass
    return recs


def fetch_diag():
    try:
        with OPENER.open(SHIM + "diag", timeout=10) as r:
            return json.load(r)
    except Exception as e:
        return {"error": str(e)}


def percentile(vals, p):
    if not vals:
        return None
    s = sorted(vals)
    return s[min(len(s) - 1, int(len(s) * p))]


def structural(recs):
    n = len(recs)
    if n == 0:
        return {"n": 0}, []
    fallback = sum(1 for r in recs if (r.get("shim_meta") or {}).get("fallback_defaults"))
    parsefail = sum(1 for r in recs if (r.get("shim_meta") or {}).get("parse_failures"))
    kp = sum(1 for r in recs if r.get("mode") == "knowledge-prior")
    lats = [r.get("latency_ms", 0) for r in recs]
    flat, degenerate, answers_total = 0, 0, 0
    for r in recs:
        for aid, a in (r.get("answers") or {}).items():
            if not isinstance(a, dict):
                continue
            answers_total += 1
            if "noul" in a and a["noul"] == 0.5:
                flat += 1
            probs = a.get("probabilities")
            if isinstance(probs, dict) and len(probs) >= 2:
                vs = sorted(probs.values(), reverse=True)
                if vs[0] >= 0.999:  # 1/0/… 极化分布（可能是模板化输出信号）
                    degenerate += 1
    findings = []
    if n and parsefail / n > 0.2:
        findings.append(("ALARM", f"解析失败率 {parsefail}/{n} = {parsefail/n:.0%}（>20%）：上游输出格式崩坏"))
    if n and kp / n > 0.6:
        findings.append(("WARN", f"knowledge-prior 占比 {kp}/{n} = {kp/n:.0%}（>60%）：大量调用没有喂证据"))
    if answers_total and flat / answers_total > 0.4:
        findings.append(("WARN", f"0.5 占比 {flat}/{answers_total}（>40%）：占位值/语境不可判定比例过高"))
    return {
        "n": n,
        "fallback_rate": fallback / n,
        "parse_rate": parsefail / n,
        "kp_rate": kp / n,
        "p50_ms": percentile(lats, 0.5),
        "p95_ms": percentile(lats, 0.95),
        "answers": answers_total,
        "flat05_rate": flat / max(1, answers_total),
        "polarized_rate": degenerate / max(1, answers_total),
    }, findings


def secondary_alive(port):
    # 3 attempts with the last exception carried out — a silent False here once
    # masked a system-proxy hiccup and made a healthy secondary look dead.
    last = ""
    for _ in range(3):
        try:
            with OPENER.open(f"http://127.0.0.1:{port}/health", timeout=3) as r:
                if r.status == 200:
                    return True, ""
                last = f"HTTP {r.status}"
        except Exception as e:
            last = f"{type(e).__name__}: {str(e)[:120]}"
        time.sleep(1)
    return False, last


_ALIVE_ERR = ""


def start_secondary(port, upstream, token_file, token_var, model, env_extra=None):
    global _ALIVE_ERR
    # Prefer an already-running secondary on this port (persistent channel);
    # spawn a throwaway instance only as fallback.
    alive, _ALIVE_ERR = secondary_alive(port)
    if alive:
        return None, f"http://127.0.0.1:{port}/"
    env = {k: v for k, v in os.environ.items() if not k.startswith("JEV_SHIM_")}  # 父环境里的 shim 变量不继承
    env.update({
        "JEV_SHIM_PORT": str(port), "JEV_SHIM_UPSTREAM": upstream,
        "JEV_SHIM_TOKEN_FILE": token_file, "JEV_SHIM_TOKEN_VAR": token_var,
        "JEV_SHIM_MODEL": model, "JEV_SHIM_LOG_DIR": os.path.join(LOG_DIR, "secondary"),
    })
    if env_extra:
        env.update(env_extra)
    here = os.path.dirname(os.path.abspath(__file__))
    stderr_path = os.path.join(LOG_DIR, "secondary-spawn-stderr.log")
    try:
        with open(stderr_path, "w", encoding="utf-8") as se:
            proc = subprocess.Popen(["node", os.path.join(here, "jev-shim.mjs")], env=env,
                                    stdout=subprocess.DEVNULL, stderr=se)
    except Exception as e:
        return None, None
    url = f"http://127.0.0.1:{port}/"
    for _ in range(40):
        try:
            with OPENER.open(url + "health", timeout=2) as r:
                if r.ok:
                    return proc, url
        except Exception:
            time.sleep(0.25)
    try:
        proc.terminate()
    except Exception:
        pass
    return None, None


def judge(secondary_url, rec):
    body = {"model": "jev-latest", "state": rec.get("state"), "questions": rec.get("questions")}
    req = urllib.request.Request(secondary_url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with OPENER.open(req, timeout=280) as r:
        return json.load(r).get("answers", {})


def agree(a, b):
    """逐答案一致性：choice 键一致；noul |Δ|<=0.15；score |Δ|<=0.5。"""
    keys = [k for k in (a or {}) if k in (b or {})]
    if not keys:
        return None
    hit = 0
    for k in keys:
        x, y = a[k], b[k]
        if "choice" in x and "choice" in y:
            hit += x["choice"] == y["choice"]
        elif "noul" in x and "noul" in y:
            hit += abs(x["noul"] - y["noul"]) <= 0.15
        elif "score" in x and "score" in y:
            hit += abs(x["score"] - y["score"]) <= 0.5
    return hit / len(keys) if keys else None


def cross_check(recs, n, sec):
    sample = [r for r in recs if r.get("mode") == "evidence-strict"][-n:]
    if not sample:
        return {"checked": 0, "note": "没有 evidence-strict 记录可复核（knowledge-prior 判定不参与交叉——按规约它们本就不该当事实用）"}
    proc, url = start_secondary(**sec)
    if url is None:
        return {"checked": 0, "note": f"第二后端不可用（alive-check: {_ALIVE_ERR or 'n/a'}；自动拉起见 secondary-spawn-stderr.log）"}
    agree_list, details = [], []
    try:
        for r in sample:
            try:
                b = judge(url, r)
                g = agree(r.get("answers"), b)
                if g is not None:
                    agree_list.append(g)
                    details.append({
                        "req_id": r.get("req_id"), "agreement": round(g, 2),
                        "secondary_answers": {k: v for k, v in (b or {}).items()},
                    })
            except Exception as e:
                details.append({"req_id": r.get("req_id"), "error": str(e)[:120]})
    finally:
        if proc:
            proc.terminate()
    out = {"checked": len(agree_list)}
    if agree_list:
        out["mean_agreement"] = round(sum(agree_list) / len(agree_list), 3)
        out["min"] = round(min(agree_list), 2)
        if len(agree_list) < 3:
            out["note"] = f"样本仅 {len(agree_list)} 条，统计意义有限——ALARM/WARN 阈值在 ≥3 条后才完全生效"
        out["details"] = details
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cross", type=int, default=0, help="交叉复核最近 N 条 evidence-strict 判断")
    ap.add_argument("--labels", metavar="FILE", help="人工纠错标签 {req_id, expected} JSONL，算真值准确率")
    ap.add_argument("--secondary-upstream", default="http://127.0.0.1:33000/v1/chat/completions")
    ap.add_argument("--secondary-token-file", default=None, help="第二后端的 key 文件（路径不落仓库；也可用环境变量 JEV_SHIM_TOKEN_FILE）")
    ap.add_argument("--secondary-token-var", default="key")
    ap.add_argument("--secondary-model", default="kimi-k2.5")
    ap.add_argument("--secondary-port", type=int, default=8918)
    ns = ap.parse_args()

    token_file = ns.secondary_token_file or os.environ.get("JEV_SHIM_TOKEN_FILE")
    if ns.cross and not token_file:
        print("[ABORT] --cross 需要 --secondary-token-file（或环境变量 JEV_SHIM_TOKEN_FILE）：第二后端的 key 文件路径不落仓库")
        sys.exit(2)
    recs = read_audit()
    health, findings = structural(recs)
    rep = ["# jev-audit 判断质量遥测", f"_audit.jsonl: {health.get('n', 0)} 条判断记录_\n"]
    rep.append("## 结构健康\n```json\n" + json.dumps(health, ensure_ascii=False, indent=1) + "\n```")
    status = "PASS"
    for lvl, msg in findings:
        rep.append(f"- **[{lvl}]** {msg}")
        if lvl == "ALARM":
            status = "ALARM"
        elif lvl == "WARN" and status != "ALARM":
            status = "WARN"
    if ns.cross:
        cc = cross_check(recs, ns.cross, {
            "port": ns.secondary_port, "upstream": ns.secondary_upstream,
            "token_file": token_file, "token_var": ns.secondary_token_var,
            "model": ns.secondary_model,
        })
        rep.append("\n## 交叉复核（第二后端重判一致率）\n```json\n" + json.dumps(cc, ensure_ascii=False, indent=1) + "\n```")
        ma = cc.get("mean_agreement")
        small = cc.get("checked", 0) < 3
        if ma is not None:
            if ma < 0.5:
                if small:
                    if status == "PASS":
                        status = "WARN"
                    rep.append(f"- **[WARN]** 双模型一致率 {ma:.0%}，但样本仅 {cc['checked']} 条（<3 统计意义有限）——观察积累，暂不升级 ALARM")
                else:
                    status = "ALARM"
                    rep.append(f"- **[ALARM]** 双模型一致率 {ma:.0%} <50%：评分参考价值存疑")
            elif ma < 0.7:
                if status == "PASS":
                    status = "WARN"
                rep.append(f"- **[WARN]** 双模型一致率 {ma:.0%} <70%：部分判断依赖材料敏感性，抽人工复核")
            else:
                rep.append(f"- 一致率 {ma:.0%} ≥70%：评分具备跨模型参考价值")
    if ns.labels:
        labeled = [json.loads(l) for l in open(ns.labels, encoding="utf-8", errors="ignore") if l.strip()]
        byid = {r.get("req_id"): r for r in recs}
        scored = []
        for lab in labeled:
            r = byid.get(lab.get("req_id"))
            if r and lab.get("expected") is not None:
                g = agree(r.get("answers"), lab["expected"])
                if g is not None:
                    scored.append(g)
        if scored:
            acc = sum(1 for g in scored if g >= 0.99) / len(scored)
            rep.append(f"\n## 真值准确率（人工标签 {len(scored)} 条）\n- 完全一致率: {acc:.0%}")
            if acc < 0.8:
                status = "ALARM"
                rep.append("- **[ALARM]** 人工标签一致率 <80%")
    rep.append(f"\n**判定: {status}**")
    out = "\n".join(rep)
    print(out)
    sys.exit({"PASS": 0, "WARN": 1, "ALARM": 2}[status])


if __name__ == "__main__":
    main()
