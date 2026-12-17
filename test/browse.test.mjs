// Browser-side sampling + judgment (jev_browse / jev_browse_batch) against a
// local mock of the Jev endpoint, a local mock browser channel, and a local
// page server: no live key, no browser driver, no network beyond loopback.
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import { Client } from "@modelcontextprotocol/client";
import { StdioClientTransport } from "@modelcontextprotocol/client/stdio";

const serverPath = fileURLToPath(new URL("../dist/index.js", import.meta.url));

const PAGE_HTML = [
  "<!doctype html><html><head><title>Corner Store</title></head><body>",
  "<h1>Corner Store</h1>",
  "<p>Order groceries for delivery.</p>",
  "<form action=\"/checkout\">",
  "<label for=\"q\">Search</label>",
  "<input id=\"q\" name=\"q\" type=\"text\" placeholder=\"milk\">",
  "<button type=\"submit\" style=\"color: teal\">Add to cart</button>",
  "</form>",
  "<a href=\"/cart\">Cart</a>",
  "</body></html>",
].join("\n");

// ── mock Jev endpoint ───────────────────────────────────────────────────────
// Answers every question the tool asks; the choice answers carry a full
// distribution over the requested option keys.
function choiceAnswer(keys, winner) {
  const others = keys.filter((key) => key !== winner);
  const probabilities = {};
  // The winner takes 0.9 and the rest share 0.1, so every requested option
  // key is present and the winner is the strict maximum.
  const share = others.length ? Number((0.1 / others.length).toFixed(6)) : 0;
  for (const key of others) probabilities[key] = share;
  probabilities[winner] = Number((1 - share * others.length).toFixed(6));
  return { type: "choice", choice: winner, probabilities, confidence: probabilities[winner] };
}

function pickWinner(keys, preferred) {
  if (preferred && keys.includes(preferred)) return preferred;
  return keys.find((key) => key !== "none") ?? keys[0];
}

function makeJevMock(config, requests) {
  const pageCalls = { count: 0 };
  return createServer((req, res) => {
    let raw = "";
    req.on("error", () => {});
    req.on("data", (chunk) => (raw += chunk));
    req.on("end", () => {
      const body = JSON.parse(raw);
      requests.push(body);
      const isGate = Object.hasOwn(body.questions, "safe");
      const pageIndex = pageCalls.count++;
      const answers = {};
      for (const [id, question] of Object.entries(body.questions)) {
        if (question.type === "noul") {
          let value = 0.5;
          if (id === "done") {
            value = Array.isArray(config.done) ? (config.done[pageIndex] ?? config.done[config.done.length - 1]) : config.done;
          } else if (id === "blocked") {
            value = config.blocked;
          } else if (id === "error") {
            value = config.error;
          } else if (id === "safe") {
            value = config.safe;
          } else if (id === "next_action_irreversible") {
            value = config.irreversible;
          }
          answers[id] = { type: "noul", noul: value };
        } else if (question.type === "choice") {
          const keys = Object.keys(question.criteria);
          let winner = keys[0];
          if (id === "next_element") winner = pickWinner(keys, config.element);
          else if (id === "fill_value") winner = pickWinner(keys, config.value);
          else if (id === "next_action_kind") winner = pickWinner(keys, config.next_action_kind ?? "write");
          else if (id === "kind") winner = pickWinner(keys, config.kind ?? "write");
          answers[id] = choiceAnswer(keys, winner);
        }
      }
      const send = () => {
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ answers, usage: { input_tokens: 7, output_tokens: 3 }, model: "mock-model" }));
      };
      if (config.delayMs) setTimeout(send, config.delayMs);
      else send();
    });
  });
}

// ── mock browser channel ────────────────────────────────────────────────────
// POST /facts returns page facts, POST /act records the action it was asked
// to run. The recorded list is the read-only evidence that no write ran.
function makeChannel(state) {
  state.requests = [];
  state.actions = [];
  state.facts = state.facts ?? {
    title: "Corner Store",
    headings: ["Corner Store"],
    texts: ["Order groceries for delivery."],
    controls: [
      { id: "ctl0", tag: "input", type: "text", label: "Search", name: "q", fillable: true },
      { id: "ctl1", tag: "button", type: "button", label: "Add to cart", fillable: false },
    ],
    links: [{ id: "lnk0", text: "Cart", href: "/cart" }],
    styles: { ctl1: "color: teal" },
  };
  return createServer((req, res) => {
    let raw = "";
    req.on("error", () => {});
    req.on("data", (chunk) => (raw += chunk));
    req.on("end", () => {
      const body = raw ? JSON.parse(raw) : {};
      state.requests.push({ path: req.url, body });
      if (req.url === "/act") {
        state.actions.push(body.action);
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ ok: true, facts: state.facts }));
        return;
      }
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ facts: state.facts }));
    });
  });
}

// ── local page server (the static fetch path) ──────────────────────────────
function makePageServer() {
  return createServer((req, res) => {
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    res.end(PAGE_HTML);
  });
}

async function listen(server) {
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });
  return server.address().port;
}

async function close(server) {
  await new Promise((resolve) => server.close(resolve));
  server.closeAllConnections();
}

async function withHarness(options, fn) {
  const requests = [];
  const jev = makeJevMock(options.jev ?? {}, requests);
  const channelState = options.channel === null ? null : (options.channel ?? {});
  const channel = channelState ? makeChannel(channelState) : null;
  const page = options.page === null ? null : makePageServer();
  const jevPort = await listen(jev);
  const channelPort = channel ? await listen(channel) : null;
  const pagePort = page ? await listen(page) : null;
  const env = {
    ...process.env,
    JEV_PROVIDER: "compatible",
    JEV_API_BASE_URL: "http://127.0.0.1:" + jevPort + "/v1/systemone",
    JEV_API_KEY: "mock-key",
    JEV_MCP_MODEL: "mock-model",
  };
  if (channelPort) env.JEV_BROWSE_CHANNEL_URL = "http://127.0.0.1:" + channelPort;
  const client = new Client({ name: "jev-mcp-browse-test", version: "0.1.0" });
  const transport = new StdioClientTransport({ command: process.execPath, args: [serverPath], env });
  await client.connect(transport);
  try {
    return await fn({ client, requests, channel: channelState, pagePort, pageUrl: pagePort ? "http://127.0.0.1:" + pagePort + "/checkout" : null });
  } finally {
    await client.close();
    await close(jev);
    if (channel) await close(channel);
    if (page) await close(page);
  }
}

function payload(result) {
  return JSON.parse(result.content[0].text);
}

async function call(client, name, args) {
  const result = await client.callTool({ name, arguments: args });
  assert.notEqual(result.isError, true, "tool returned an error: " + JSON.stringify(result.content));
  return payload(result);
}

// ── the acceptance surface ─────────────────────────────────────────────────

test("jev_browse opens the page, reads facts back, and reports the goal as done", async () => {
  await withHarness({ jev: { done: 0.93 } }, async ({ client, channel, pageUrl }) => {
    const body = await call(client, "jev_browse", { url: pageUrl, goal: "the milk is in the cart" });
    assert.equal(body.tool, "jev_browse");
    assert.equal(body.status, "done");
    assert.equal(body.done_score, 0.93);
    assert.equal(body.facts.source, "channel");
    assert.equal(body.facts.title, "Corner Store");
    assert.ok(body.facts.controls.length >= 2, "controls were read back");
    assert.ok(body.actions.length >= 1);
    assert.equal(body.actions[0].action, "judge");
    assert.ok(Object.keys(body.judgments).length >= 4, "at least four questions were asked");
    assert.ok(channel.requests.some((request) => request.path === "/facts"), "the page was sampled");
  });
});

test("every question comes back with its probability distribution, not only the winner", async () => {
  await withHarness({ jev: { done: 0.93 } }, async ({ client, requests, pageUrl }) => {
    const body = await call(client, "jev_browse", { url: pageUrl, goal: "the milk is in the cart" });
    assert.ok(Object.keys(requests[0].questions).length >= 4, "the request carried at least four questions");
    assert.equal(body.judgments.done.type, "noul");
    assert.equal(body.judgments.done.probability, 0.93);
    const distribution = body.judgments.next_element.probabilities;
    assert.equal(typeof distribution, "object");
    assert.ok(Object.keys(distribution).length >= 2, "the choice answer keeps every option, not only the winner");
    assert.ok(Object.values(distribution).every((value) => typeof value === "number"));
  });
});

test("the action gate holds a destructive action and the action never runs", async () => {
  await withHarness({ jev: { done: 0.05, kind: "destructive", safe: 0.95 } }, async ({ client, channel, pageUrl }) => {
    const body = await call(client, "jev_browse", { url: pageUrl, goal: "delete every saved card" });
    assert.equal(body.status, "needs_confirmation");
    assert.equal(body.gate.kind, "destructive");
    assert.equal(body.gate.blocked, true);
    assert.ok(body.gate.safe >= 0.8, "the safety judgment itself passed");
    assert.match(body.blocked_action.reason, /destructive/);
    assert.equal(body.blocked_action.type !== undefined, true);
    // Read-only evidence that the write never ran: the channel was asked for
    // facts only, never for an action.
    assert.deepEqual(channel.actions, [], "no action reached the browser channel");
    assert.ok(!channel.requests.some((request) => request.path === "/act"), "the channel never received an act call");
    const executed = body.actions.filter((action) => action.executed === true && action.action !== "judge" && action.action !== "gate");
    assert.deepEqual(executed, [], "no write action was executed");
  });
});

test("a read action is not gated", async () => {
  await withHarness(
    { jev: { done: 0.05, next_action_kind: "read", kind: "destructive", safe: 0.1 } },
    async ({ client, channel, pageUrl }) => {
      const body = await call(client, "jev_browse", { url: pageUrl, goal: "read the page" });
      assert.equal(body.actions.filter((action) => action.action === "gate").length, 0, "a read never reaches the gate");
      assert.deepEqual(channel.actions, [], "a read executes nothing");
      assert.equal(body.status, "blocked");
      assert.match(body.blocked_action.reason, /did not change/);
    },
  );
});

test("a write action that passes the gate runs through the channel", async () => {
  await withHarness({ jev: { done: [0.05, 0.95], kind: "write", safe: 0.95 } }, async ({ client, channel, pageUrl }) => {
    const body = await call(client, "jev_browse", {
      url: pageUrl,
      goal: "the milk is in the cart",
      values: { text: "milk" },
    });
    assert.equal(channel.actions.length, 1, "the write reached the channel once");
    assert.equal(channel.actions[0].type, "fill");
    assert.equal(channel.actions[0].value, "milk");
    assert.equal(body.status, "done");
    assert.equal(body.gate.blocked, false);
    const fill = body.actions.find((action) => action.action === "fill");
    assert.equal(fill.executed, true);
  });
});

test("without a browser channel the call degrades to a proposed action", async () => {
  await withHarness(
    { jev: { done: 0.05, kind: "write", safe: 0.95 }, channel: null },
    async ({ client, pageUrl }) => {
      const body = await call(client, "jev_browse", { url: pageUrl, goal: "the milk is in the cart" });
      assert.equal(body.status, "needs_confirmation");
      assert.match(body.blocked_action.reason, /no browser channel/);
      assert.equal(body.facts.source, "static_fetch", "the page was still sampled over plain HTTP");
      assert.ok(body.facts.controls.length >= 2, "the form controls were read back from the static snapshot");
      assert.equal(body.facts.texts.some((line) => line.includes("Corner Store")), true);
    },
  );
});

test("caller-supplied facts work with no sampling at all", async () => {
  await withHarness(
    { jev: { done: 0.9 }, channel: null, page: null },
    async ({ client }) => {
      const body = await call(client, "jev_browse", {
        url: "http://127.0.0.1:1/never-fetched",
        goal: "the milk is in the cart",
        facts: {
          title: "Corner Store",
          headings: ["Corner Store"],
          texts: ["Order groceries for delivery."],
          controls: [{ id: "ctl0", tag: "button", type: "button", label: "Add to cart" }],
        },
      });
      assert.equal(body.status, "done");
      assert.equal(body.facts.source, "caller");
      assert.equal(body.facts.title, "Corner Store");
    },
  );
});

test("max_actions bounds the action loop", async () => {
  await withHarness({ jev: { done: 0.05, kind: "write", safe: 0.95 } }, async ({ client, pageUrl }) => {
    const body = await call(client, "jev_browse", { url: pageUrl, goal: "never reached", max_actions: 2 });
    assert.equal(body.actions.filter((action) => action.action === "judge").length, 2);
    assert.equal(body.status, "blocked");
    assert.match(body.blocked_action.reason, /within 2 actions/);
  });
});

test("jev_browse_batch runs four targets concurrently", async () => {
  await withHarness({ jev: { done: 0.93, delayMs: 300 } }, async ({ client, pageUrl }) => {
    const targets = [0, 1, 2, 3].map((index) => ({ url: pageUrl, goal: "goal " + index }));
    const serialStart = Date.now();
    const serial = await call(client, "jev_browse_batch", { targets, concurrency: 1 });
    const serialMs = Date.now() - serialStart;
    const concurrentStart = Date.now();
    const concurrent = await call(client, "jev_browse_batch", { targets, concurrency: 4 });
    const concurrentMs = Date.now() - concurrentStart;
    console.log("batch wall clock: serial " + serialMs + " ms vs concurrent " + concurrentMs + " ms");
    assert.equal(serial.summary.targets, 4);
    assert.equal(serial.results.length, 4);
    assert.equal(concurrent.summary.targets, 4);
    assert.equal(concurrent.results.length, 4);
    assert.equal(concurrent.summary.done, 4);
    assert.ok(concurrentMs < serialMs * 0.75, "concurrent " + concurrentMs + " ms should beat serial " + serialMs + " ms");
  });
});

test("jev_browse_batch marks the aggregate output as truncated", async () => {
  await withHarness({ jev: { done: 0.93 } }, async ({ client, pageUrl }) => {
    const targets = [0, 1].map((index) => ({ url: pageUrl, goal: "goal " + index }));
    const body = await call(client, "jev_browse_batch", { targets, max_output_chars: 800 });
    assert.ok(body.truncated, "the output is marked as truncated");
    assert.equal(body.truncated.limit_chars, 800);
    assert.ok(body.truncated.original_chars > 800);
    assert.ok(body.truncated.final_chars <= 800, "the budget is respected: " + body.truncated.final_chars);
    assert.ok(body.truncated.dropped_chars > 0);
  });
});
