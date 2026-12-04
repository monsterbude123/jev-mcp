# jev-probe: smoke-test the jev-local MCP stack (launcher -> jev-mcp -> shim -> LM Studio).
# Usage: python jev-probe.py [--tool jev_noul] [--args-json '{...}']
import argparse
import json
import subprocess
import sys
import time

LAUNCHER = r"D:\workspace\ai-plugins\zcode\jev-mcp\local-shim\jev-local-launcher.mjs"
ENV = {
    "JEV_PROVIDER": "compatible",
    "JEV_API_BASE_URL": "http://127.0.0.1:8917/",
    "JEV_API_KEY": "local-shim",
    "JEV_MCP_MODEL": "glm-5",
    "JEV_MCP_REQUEST_TIMEOUT_MS": "300000",
    "JEV_SHIM_TOKEN_FILE": r"C:\Users\septe\.zcode\workspace\1796365026240-23752322-4688-4194-9e8c-a85a8025f77b\.agents\.env",
    "JEV_SHIM_TOKEN_VAR": "key",
    "JEV_SHIM_MODEL": "glm-5",
}

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tool", default="jev_noul")
    ap.add_argument("--args-json", default='{"propositions":["Qwen3.8-27B was released in 2026.","The Eiffel Tower is in London."]}')
    ap.add_argument("--timeout", type=float, default=300.0)
    ns = ap.parse_args()

    import os
    env = dict(os.environ)
    env.update(ENV)
    proc = subprocess.Popen(
        ["node", LAUNCHER],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", env=env,
    )

    def send(obj):
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
          "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                      "clientInfo": {"name": "jev-probe", "version": "0.0.1"}}})
    send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
          "params": {"name": ns.tool, "arguments": json.loads(ns.args_json)}})

    t0 = time.time()
    got_init = False
    while time.time() - t0 < ns.timeout:
        line = proc.stdout.readline()
        if not line:
            print("STDOUT CLOSED (server exited) after", round(time.time() - t0, 1), "s")
            break
        line = line.strip()
        if not line:
            continue
        try:
            m = json.loads(line)
        except json.JSONDecodeError:
            print("non-json:", line[:120])
            continue
        if m.get("id") == 1:
            got_init = True
            print("initialize OK:", m["result"]["serverInfo"])
        elif m.get("id") == 3:
            r = m.get("result", {})
            print(f"tools/call returned in {round(time.time()-t0,1)}s")
            if r.get("isError"):
                print("TOOL ERROR:", str(r.get("content"))[:400])
            else:
                print("=== RESULT ===")
                print(r["content"][0]["text"][:1000])
            break
    else:
        print("TIMEOUT waiting for tools/call after", ns.timeout, "s")
    try:
        proc.stdin.close()
    except Exception:
        pass
    proc.terminate()
    if not got_init:
        print("WARNING: initialize never returned")
        sys.exit(2)

if __name__ == "__main__":
    main()
