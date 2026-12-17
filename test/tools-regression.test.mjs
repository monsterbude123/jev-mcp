// Per-tool regression for the twelve judgment tools: every tool is called
// against a local mock of the Jev endpoint and its output shape is asserted.
// The mock only stands in for the model, so this file proves the tools still
// answer with the shape their contracts promise after the browser tools were
// added.
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import { Client } from "@modelcontextprotocol/client";
import { StdioClientTransport } from "@modelcontextprotocol/client/stdio";

const serverPath = fileURLToPath(new URL("../dist/index.js", import.meta.url));

function choiceAnswer(keys, winner) {
  const others = keys.filter((key) => key !== winner);
  const probabilities = {};
  const share = others.length ? Number((0.1 / others.length).toFixed(6)) : 0;
  for (const key of others) probabilities[key] = share;
  probabilities[winner] = Number((1 - share * others.length).toFixed(6));
  return { type: "choice", choice: winner, probabilities, confidence: probabilities[winner] };
}

// The mock answers by question type. noul_default is the value for every
// noul question unless the test overrides that question id.
function makeJevMock(overrides, requests) {
  return createServer((req, res) => {
    let raw = "";
    req.on("error", () => {});
    req.on("data", (chunk) => (raw += chunk));
    req.on("end", () => {
      const body = JSON.parse(raw);
      requests.push(body);
      const answers = {};
      for (const [id, question] of Object.entries(body.questions)) {
        if (question.type === "noul") {
          answers[id] = { type: "noul", noul: overrides.noul?.[id] ?? overrides.noul_default ?? 0.9 };
        } else if (question.type === "choice") {
          const keys = Object.keys(question.criteria);
          const wanted = overrides.choice?.[id];
          const winner = wanted && keys.includes(wanted) ? wanted : keys[0];
          answers[id] = choiceAnswer(keys, winner);
        } else if (question.type === "score") {
          answers[id] = { type: "score", score: 2, confidence: 0.9, probabilities: { "0": 0, "1": 0, "2": 1 } };
        }
      }
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ answers, usage: { input_tokens: 5, output_tokens: 2 }, model: "mock-model" }));
    });
  });
}

async function withMock(overrides, fn) {
  const requests = [];
  const server = makeJevMock(overrides ?? {}, requests);
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });
  const port = server.address().port;
  const client = new Client({ name: "jev-mcp-regression", version: "0.1.0" });
  const transport = new StdioClientTransport({
    command: process.execPath,
    args: [serverPath],
    env: {
      ...process.env,
      JEV_PROVIDER: "compatible",
      JEV_API_BASE_URL: "http://127.0.0.1:" + port + "/v1/systemone",
      JEV_API_KEY: "mock-key",
      JEV_MCP_MODEL: "mock-model",
    },
  });
  await client.connect(transport);
  try {
    return await fn(client, requests);
  } finally {
    await client.close();
    await new Promise((resolve) => server.close(resolve));
    server.closeAllConnections();
  }
}

async function call(client, name, args) {
  const result = await client.callTool({ name, arguments: args });
  assert.notEqual(result.isError, true, name + " returned an error: " + JSON.stringify(result.content));
  return JSON.parse(result.content[0].text);
}

test("jev_verify: verdict, distribution and action", async () => {
  await withMock({}, async (client) => {
    const body = await call(client, "jev_verify", { claims: ["The tests pass"], evidence: "The tests pass" });
    assert.equal(body.tool, "jev_verify");
    assert.equal(body.results[0].verdict, "verified");
    assert.equal(body.results[0].action, "auto");
    assert.equal(body.summary.verified, 1);
    assert.equal(typeof body.results[0].probabilities, "object");
  });
});

test("jev_screen: recommendation and probabilities", async () => {
  await withMock({ noul: { injection: 0.05, substance: 0.9 } }, async (client) => {
    const body = await call(client, "jev_screen", { text: "Wool sweaters from $49. Free returns." });
    assert.equal(body.tool, "jev_screen");
    assert.equal(body.recommendation.action, "pass");
    assert.equal(body.probabilities.injection, 0.05);
  });
});

test("jev_noul: probability, label and auto flag", async () => {
  await withMock({}, async (client) => {
    const body = await call(client, "jev_noul", { propositions: ["Paris is the capital of France"] });
    assert.equal(body.tool, "jev_noul");
    assert.equal(body.status, "ok");
    assert.equal(body.results[0].probability, 0.9);
    assert.equal(body.results[0].label, "likely");
    assert.equal(body.results[0].auto, true);
  });
});

test("jev_find: best candidate and existence verdict", async () => {
  await withMock({ choice: { best: "auth" } }, async (client) => {
    const body = await call(client, "jev_find", {
      query: "how do I rotate API keys",
      candidates: [
        { id: "billing", text: "Invoices are issued monthly." },
        { id: "auth", text: "To rotate an API key: create a new key in Settings." },
      ],
    });
    assert.equal(body.tool, "jev_find");
    assert.equal(body.exists_verdict, "answered");
    assert.equal(body.top[0].id, "auth");
  });
});

test("jev_rerank: ordering by relevance", async () => {
  await withMock({ noul: { rel_0: 0.2, rel_1: 0.9 } }, async (client) => {
    const body = await call(client, "jev_rerank", {
      query: "rotate API keys",
      candidates: [
        { id: "billing", text: "Invoices are issued monthly." },
        { id: "auth", text: "Rotate an API key in Settings." },
      ],
    });
    assert.equal(body.tool, "jev_rerank");
    assert.equal(body.ranked[0].id, "auth");
    assert.ok(body.ranked[0].relevance > body.ranked[1].relevance);
    assert.equal(body.summary.returned, 2);
  });
});

test("jev_classify: class, distribution and decision", async () => {
  await withMock({}, async (client) => {
    const body = await call(client, "jev_classify", {
      items: [{ id: "refund", text: "I was charged twice." }],
      classes: [
        { id: "billing", description: "Payments, refunds, invoicing" },
        { id: "technical", description: "Bugs, crashes, outages" },
      ],
    });
    assert.equal(body.tool, "jev_classify");
    assert.equal(body.results[0].classification, "billing");
    assert.equal(body.results[0].decision, "auto");
    assert.deepEqual(Object.keys(body.results[0].probabilities).sort(), ["billing", "technical"]);
  });
});

test("jev_decide: recommendation and requirement checks", async () => {
  await withMock({}, async (client) => {
    const body = await call(client, "jev_decide", {
      decision: "Choose the deployment that works offline",
      evidence: "The local deployment passed the offline suite.",
      priorities: "Must operate without network access.",
      candidates: [
        { id: "local", description: "Runs entirely on the local machine" },
        { id: "hosted", description: "Remote API requiring network access" },
      ],
      requirements: ["Operates without network access"],
    });
    assert.equal(body.tool, "jev_decide");
    assert.equal(body.recommendation.selected, "local");
    assert.equal(body.requirements_checked, 1);
    assert.equal(body.checks[0].answer, "supported");
  });
});

test("jev_compare: overall relation and per-aspect relations", async () => {
  await withMock({ choice: { overall: "same_fact" } }, async (client) => {
    const body = await call(client, "jev_compare", {
      passage_a: "The Pro plan costs $29 per month.",
      passage_b: "The Pro plan is priced at $29 per month.",
      aspects: ["price"],
    });
    assert.equal(body.tool, "jev_compare");
    assert.equal(body.overall.relation, "same_fact");
    assert.equal(body.aspects[0].relation, "same_fact");
  });
});

test("jev_extract: verbatim value and summary", async () => {
  await withMock({}, async (client) => {
    const body = await call(client, "jev_extract", {
      document: "Starter is $9/mo. Pro is $29/mo.",
      fields: [{ id: "price", pattern: "\\$\\d+", description: "A monthly price in US dollars" }],
    });
    assert.equal(body.tool, "jev_extract");
    assert.equal(body.results[0].value, "$9");
    assert.equal(body.summary.extracted, 1);
  });
});

test("jev_audit: per-value checks and action", async () => {
  await withMock({ noul_default: 0.05 }, async (client) => {
    const body = await call(client, "jev_audit", {
      source: "The invoice total is $29 and the due date is 2024-06-01.",
      records: [{ id: "due_date", request: "the due date", value: "2024-06-01" }],
    });
    assert.equal(body.tool, "jev_audit");
    assert.equal(body.records.length, 1);
    assert.equal(body.action, "pass");
    assert.equal(body.summary.flagged, 0);
  });
});

test("jev_review: rubric scores, composite and action", async () => {
  await withMock({}, async (client) => {
    const body = await call(client, "jev_review", { request: "Add a flag", diff: "+const flag = true;" });
    assert.equal(body.tool, "jev_review");
    assert.equal(body.scores.correctness.score, 2);
    assert.equal(body.action, "auto");
    assert.equal(typeof body.composite, "number");
  });
});

test("jev_gate: patch review plus claim verification", async () => {
  await withMock({}, async (client) => {
    const body = await call(client, "jev_gate", {
      request: "Add a flag",
      diff: "+const flag = true;",
      claims: ["The flag was added"],
      evidence: "The diff adds const flag = true;",
    });
    assert.equal(body.tool, "jev_gate");
    assert.equal(body.verification.results[0].verdict, "verified");
    assert.equal(body.action, "auto");
    assert.ok(Array.isArray(body.reason_codes));
  });
});
