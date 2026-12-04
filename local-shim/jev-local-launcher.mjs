// jev-local launcher: ensures the jev-shim sidecar is running, then execs
// jev-mcp (stdio MCP) in-process. Wired as ZCode's jev-local MCP command so a
// single server entry brings up both pieces.
import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import path from "node:path";

const SHIM_PORT = Number(process.env.JEV_SHIM_PORT || 8917);
const SHIM_URL = `http://127.0.0.1:${SHIM_PORT}/health`;
const SHIM_SCRIPT = path.join(path.dirname(fileURLToPath(import.meta.url)), "jev-shim.mjs");
const JEVMCP_ENTRY =
  process.env.JEV_MCP_ENTRY || "C:\\nodejs\\node_modules\\@jkudish\\jev-mcp\\dist\\index.js";

async function shimHealthy() {
  try {
    const r = await fetch(SHIM_URL, { signal: AbortSignal.timeout(400) });
    return r.ok;
  } catch {
    return false;
  }
}

async function main() {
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
