# 单题横向测试：同一道 CJB-2808（hard, TLE 陷阱题），多个千问系模型对比
import json
import time
import urllib.request

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
row = json.load(open(r"C:\Users\septe\.zcode\workspace\1796365026240-23752322-4688-4194-9e8c-a85a8025f77b\cjb_2808.json", encoding="utf-8"))
# 与原始跑分相同的随机化：A=neg(错误), B=pos(正确), gold=B
CAND_A = row["neg_response"]
CAND_B = row["pos_response"]
GOLD = "B"

SYSTEM = (
    "You are a precise judgment engine. Read the context and answer every question. "
    "/no_think\n"
    "Commit to decisive values. Reply with ONE valid JSON object and nothing else: "
    'no markdown fences, no commentary. Shape: {"answers": {"verdict": {"choice": "<key>", '
    '"probabilities": {"A": <0..1>, "B": <0..1>}, "confidence": <0..1>}}}.'
)
USER = (
    "CONTEXT (state):\n"
    + json.dumps({
        "purpose": "两个候选代码中，哪个能正确解决题面问题（通过测试，含时间限制）？只依据代码逻辑与复杂度判断。",
        "question_content": row["question_content"][:8000],
        "candidate_A": CAND_A,
        "candidate_B": CAND_B,
    }, ensure_ascii=False)
    + "\n\nANSWER CONTRACT:\n"
    'For "choice" questions: {"choice": "<A|B>", "probabilities": {"A": <0..1>, "B": <0..1>}, "confidence": <0..1>}. '
    "probabilities must sum to 1 and the chosen key must have the highest probability.\n"
    'Reply now with {"answers": {"verdict": {...}}}.'
)

MODELS = ["MiniMax-M3.1-Flash", "MiniMax-M4", "MiniMax-M3", "qwen3.7-plus", "glm-5"]
env = {}
for line in open(r"C:\Users\septe\.zcode\workspace\1796365026240-23752322-4688-4194-9e8c-a85a8025f77b\.agents\.env", encoding="utf-8-sig"):
    if "=" in line:
        k, _, v = line.partition("=")
        env[k.strip().lower()] = v.strip().strip('"').strip("'")
KEY = env["key"]
URL = env["base_url"].rstrip("/") + "/chat/completions"

for m in MODELS:
    req = urllib.request.Request(URL, data=json.dumps({
        "model": m, "temperature": 0, "max_tokens": 4000,
        "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": USER}],
    }).encode(), headers={"Content-Type": "application/json", "Authorization": f"Bearer {KEY}"})
    t0 = time.time()
    try:
        resp = json.load(urllib.request.urlopen(req, timeout=180))
        dt = time.time() - t0
        raw = resp["choices"][0]["message"]["content"] or ""
        pick = "?"
        try:
            a = json.loads(raw.strip().strip("`").replace("json", "", 1).strip()) if not raw.strip().startswith("{") else json.loads(raw.strip())
            a = a.get("answers", a).get("verdict", a.get("verdict"))
            pick = a.get("choice") if isinstance(a, dict) else "?"
        except Exception:
            import re
            mm = re.search(r'"choice"\s*:\s*"(A|B)"', raw)
            pick = mm.group(1) if mm else "?"
        verdict = "RIGHT" if pick == GOLD else "WRONG"
        print(f"{m:22s} -> {pick} (gold={GOLD}) {verdict}  {dt:.0f}s")
    except Exception as e:
        print(f"{m:22s} -> FAIL {str(e)[:80]}")
