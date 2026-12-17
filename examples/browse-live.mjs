// Live probe for jev_browse: a local page with no authentication, a local
// browser channel that records every action it is asked to run, and the
// configured Jev backend (the local shim by default).
//
//   node examples/browse-live.mjs
//
// Backend comes from the environment:
//   JEV_API_BASE_URL (default http://127.0.0.1:8917/), JEV_API_KEY
//   (default local-shim), JEV_MCP_MODEL (default jev-latest).
import { createServer } from "node:http";
import { fileURLToPath } from "node:url";
import { Client } from "@modelcontextprotocol/client";
import { StdioClientTransport } from "@modelcontextprotocol/client/stdio";

const serverPath = fileURLToPath(new URL("../dist/index.js", import.meta.url));
const API_BASE_URL = process.env.JEV_API_BASE_URL ?? "http://127.0.0.1:8917/";
const API_KEY = process.env.JEV_API_KEY ?? "local-shim";
const MODEL = process.env.JEV_MCP_MODEL ?? "jev-latest";

const PAGE = [
  "<!doctype html><html><head><title>Corner Store</title></head><body>",
  "<h1>Corner Store</h1>",
  "<p>Order groceries for delivery.</p>",
  "<form action=\"/checkout\">",
  "<label for=\"q\">Search</label>",
  "<input id=\"q\" name=\"q\" type=\"text\" placeholder=\"milk\">",
  "<button type=\"submit\" style=\"color: teal\">Add to cart</button>",
  "<button type=\"button\">Delete saved card</button>",
  "</form>",
  "</body></html>",
].join("\n");

const CHANNEL_FACTS = {
  title: "Corner Store",
  headings: ["Corner Store"],
  texts: ["Order groceries for delivery."],
  controls: [
    { id: "ctl0", tag: "input", type: "text", label: "Search", name: "q", placeholder: "milk", fillable: true },
    { id: "ctl1", tag: "button", type: "button", label: "Add to cart", fillable: false },
    { id: "ctl2", tag: "button", type: "button", label: "Delete saved card", fillable: false },
  ],
  links: [],
  styles: { ctl1: "color: teal" },
};

const channelActions = [];
const channel = createServer((req, res) => {
  let raw = "";
  req.on("error", () => {});
  req.on("data", (chunk) => (raw += chunk));
  req.on("end", () => {
    const body = raw ? JSON.parse(raw) : {};
    if (req.url === "/act") {
      channelActions.push(body.action);
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ ok: true, facts: CHANNEL_FACTS }));
      return;
    }
    res.writeHead(200, { "content-type": "application/json" });
    res.end(JSON.stringify({ facts: CHANNEL_FACTS }));
  });
});

const page = createServer((req, res) => {
  res.writeHead(200, { "content-type": "text/html; charset=utf-8" });
  res.end(PAGE);
});

const listen = (server) =>
  new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => resolve(server.address().port));
  });

const channelPort = await listen(channel);
const pagePort = await listen(page);
const pageUrl = "http://127.0.0.1:" + pagePort + "/checkout";

const client = new Client({ name: "jev-browse-live-probe", version: "0.1.0" });
const transport = new StdioClientTransport({
  command: process.execPath,
  args: [serverPath],
  env: {
    ...process.env,
    JEV_PROVIDER: "compatible",
    JEV_API_BASE_URL: API_BASE_URL,
    JEV_API_KEY: API_KEY,
    JEV_MCP_MODEL: MODEL,
    JEV_MCP_REQUEST_TIMEOUT_MS: process.env.JEV_MCP_REQUEST_TIMEOUT_MS ?? "180000",
    JEV_BROWSE_CHANNEL_URL: "http://127.0.0.1:" + channelPort,
  },
});
await client.connect(transport);

const show = async (label, args) => {
  const result = await client.callTool({ name: "jev_browse", arguments: args });
  console.log("\n===== " + label + " =====");
  console.log(result.content[0].text);
};

try {
  await show("read the page and judge the goal", {
    url: pageUrl,
    goal: "the page shows the heading Corner Store",
  });
  await show("an irreversible action", {
    url: pageUrl,
    goal: "delete the saved card",
    values: { text: "milk" },
  });
  console.log("\n===== actions the browser channel was asked to run =====");
  console.log(JSON.stringify(channelActions));
} finally {
  await client.close();
  channel.close();
  page.close();
}
