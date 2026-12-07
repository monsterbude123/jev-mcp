// jev-local launcher: ensures the jev-shim sidecar is running, then execs
// jev-mcp (stdio MCP) in-process. Wired as ZCode's jev-local MCP command so a
// single server entry brings up both pieces.
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { fileURLToPath } from "node:url";
import path from "node:path";

const SHIM_PORT = Number(process.env.JEV_SHIM_PORT || 8917);
const SHIM_URL = `http://127.0.0.1:${SHIM_PORT}/health`;
const SHIM_SCRIPT = path.join(path.dirname(fileURLToPath(import.meta.url)), "jev-shim.mjs");
// jev-mcp entry is resolved at runtime from the running node binary (npm -g installs under it),
// so nothing machine-specific lives in this file. Override with JEV_MCP_ENTRY.
const JEVMCP_ENTRY =
  process.env.JEV_MCP_ENTRY ||
  path.join(path.dirname(process.execPath), "node_modules", "@jkudish", "jev-mcp", "dist", "index.js");

async function shimHealthy() {
  try {
    const r = await fetch(SHIM_URL, { signal: AbortSignal.timeout(400) });
    return r.ok;
  } catch {
    return false;
  }
}

async function main() {
  // --print-entry: 权威判装口。本栈跑的就是这里解析出的那个文件，所以"装没装"以这条输出为准——
  // 别用别处 shell 的 npm list / which 去猜（不同环境的全局目录不同，结论经常是错的）。
  if (process.argv.includes("--print-entry")) {
    console.log(`entry=${JEVMCP_ENTRY}`);
    console.log(`exists=${existsSync(JEVMCP_ENTRY)}`);
    console.log(`shim=${(await shimHealthy()) ? "running" : "not-running"}`);
    process.exit(0);
  }
  if (!(await shimHealthy())) {
    const child = spawn(process.execPath, [SHIM_SCRIPT], {
      env: process.env,
      stdio: "ignore",
      detached: true,
    });
    child.unref();
    const t0 = Date.now();
    while (!(await shimHealthy())) {
      if (Date.now() - t0 > 10_000) {
        console.error("[jev-local-launcher] shim failed to start on port", SHIM_PORT);
        process.exit(1);
      }
      await new Promise((r) => setTimeout(r, 250));
    }
    console.error("[jev-local-launcher] shim started on port", SHIM_PORT);
  } else {
    console.error("[jev-local-launcher] shim already running on port", SHIM_PORT);
  }
  if (!existsSync(JEVMCP_ENTRY)) {
    console.error("[jev-local-launcher] jev-mcp entry not found:", JEVMCP_ENTRY,
      "— install it (npm i -g @jkudish/jev-mcp) or point JEV_MCP_ENTRY at dist/index.js");
  }
  const mcp = spawn(process.execPath, [JEVMCP_ENTRY], {
    env: process.env,
    stdio: ["inherit", "inherit", "inherit"],
  });
  mcp.on("exit", (code) => process.exit(code ?? 0));
  mcp.on("error", (err) => {
    console.error("[jev-local-launcher] jev-mcp failed:", err);
    process.exit(1);
  });
}

main();
