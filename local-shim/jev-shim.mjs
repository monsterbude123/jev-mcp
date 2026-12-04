// jev-shim: translates the TypeSafe "System One" judgment contract
// ({model, state, questions} -> {answers, usage, model}) into OpenAI
// chat-completions calls against LM Studio, so jev-mcp's compatible
// transport can run on a local model.
// Contract source: @jkudish/jev-mcp/dist/provider.js + server.js validators.
import http from "node:http";
import { readFileSync } from "node:fs";

const PORT = Number(process.env.JEV_SHIM_PORT || 8917);
const UPSTREAM = process.env.JEV_SHIM_UPSTREAM || "http://127.0.0.1:1234/v1/chat/completions";
const TOKEN_FILE =
  process.env.JEV_SHIM_TOKEN_FILE || "C:\\Users\\septe\\.zcode\\bin\\jev-cloud.key";
const MODEL = process.env.JEV_SHIM_MODEL || "qwen3.8-27b@q4_k_xl";

// Key resolution per call: env var first, then the token file. Reading the
// file lazily lets the user add/rotate the key without restarting the shim.
function upstreamToken() {
  if (process.env.JEV_SHIM_TOKEN) return process.env.JEV_SHIM_TOKEN;
  try {
    const raw = readFileSync(TOKEN_FILE, "utf8");
    const t = raw.trim();
    if (!t.includes("=")) return t; // plain single-line key file
    // .env style: prefer JEV_SHIM_TOKEN_VAR, else first key/token-looking entry
    const wanted = (process.env.JEV_SHIM_TOKEN_VAR || "").toLowerCase();
    let firstMatch = "";
    for (const line of t.split(/\r?\n/)) {
      const m = line.match(/^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*(.*)\s*$/);
      if (!m) continue;
      const k = m[1].toLowerCase();
      const v = m[2].trim().replace(/^["']|["']$/g, "");
      if (!v) continue;
      if (wanted && k === wanted) return v;
      if (!firstMatch && /(api_?key|^key$|token)/i.test(k)) firstMatch = v;
    }
    return firstMatch;
  } catch {
    return "";
  }
}
const MAX_TOKENS = Number(process.env.JEV_SHIM_MAX_TOKENS || 8000);
const PROB_TOLERANCE = 0.02;

const clamp01 = (v) => Math.min(1, Math.max(0, Number(v)));
const isFiniteNum = (v) => typeof v === "number" && Number.isFinite(v);

function renderQuestion(id, q) {
  if (!q || typeof q !== "object") return null;
  if (q.type === "choice") {
    return { id, type: "choice", instructions: q.instructions ?? "", criteria: q.criteria ?? {} };
  }
  if (q.type === "noul") {
    const criteria =
      q.criteria && typeof q.criteria === "object" && Object.keys(q.criteria).length > 0
        ? q.criteria
        : { yes: "the statement is true", no: "the statement is false" };
    return { id, type: "noul", instructions: q.instructions ?? "", criteria };
  }
  if (q.type === "score") {
    return { id, type: "score", instructions: q.instructions ?? "", criteria: q.criteria ?? [] };
  }
  return null; // unknown question types are omitted -> tool-level invalid_response (fail closed)
}

function buildPrompt(state, questions) {
  const rendered = {};
  for (const [id, q] of Object.entries(questions)) {
    const r = renderQuestion(id, q);
    if (r) rendered[id] = r;
  }
  const system =
    "You are a precise judgment engine. Read the context and answer every question. " +
    (process.env.JEV_SHIM_NO_THINK === "1" ? "/no_think\n" : "") +
    "Commit to decisive values: use extreme probabilities only when the context truly supports them; " +
    "0.5 / mid scores are reserved for cases the context genuinely leaves undecidable. " +
    "Reply with ONE valid JSON object and nothing else: " +
    'no markdown fences, no commentary. Shape: {"answers": {<question-id>: <answer>}}.';
  const contract = [
    'For "choice" questions: {"choice": "<one option key>", "probabilities": {<every option key>: <0..1>}, "confidence": <0..1>}.',
    "probabilities must include exactly all option keys, be finite numbers in [0,1] summing to 1, and the chosen key must have the highest probability.",
    '  example: {"choice": "supports", "probabilities": {"supports": 0.95, "contradicts": 0.03, "says_nothing": 0.02}, "confidence": 0.9}',
    'For "noul" questions: {"noul": <probability 0..1>} that the statement is true.',
    '  examples: clearly true -> {"noul": 0.97}; clearly false -> {"noul": 0.02}; truly undecidable -> {"noul": 0.5}',
    'For "score" questions: {"score": <0..2>, "confidence": <0..1>} against the ordered rubric.',
    '  examples: fully correct -> {"score": 2, "confidence": 0.9}; incorrect -> {"score": 0, "confidence": 0.85}',
    (state && typeof state === "object" && (state.context || state.evidence || state.claims || state.documents || state.diff)
      ? "Base every judgment strictly on the provided context; never use outside knowledge for factual claims."
      : "No evidence context is provided: judge each question using your own knowledge."),
    "Every answer must be a genuine judgment of its own question. NEVER copy placeholder or mid-range values between questions; two questions that look similar still get independently judged values.",
  ].join("\n");
  const user =
    "CONTEXT (state):\n" +
    JSON.stringify(state ?? null) +
    "\n\nQUESTIONS:\n" +
    JSON.stringify(rendered, null, 1) +
    "\n\nANSWER CONTRACT:\n" +
    contract +
    '\n\nReply now with {"answers": {...}} covering every question id above.';
  return { system, user };
}

function extractJson(text) {
  if (typeof text !== "string") return null;
  let t = text.trim().replace(/^```(?:json)?\s*/i, "").replace(/```\s*$/i, "").trim();
  try {
    return JSON.parse(t);
  } catch {}
  const start = t.indexOf("{");
  if (start < 0) return null;
  let depth = 0, inStr = false, esc = false;
  for (let i = start; i < t.length; i++) {
    const c = t[i];
    if (inStr) {
      if (esc) esc = false;
      else if (c === "\\") esc = true;
      else if (c === '"') inStr = false;
      continue;
    }
    if (c === '"') inStr = true;
    else if (c === "{") depth++;
    else if (c === "}") {
      depth--;
      if (depth === 0) {
        try {
          return JSON.parse(t.slice(start, i + 1));
        } catch {
          return null;
        }
      }
    }
  }
  return null;
}

// Normalize each answer to exactly what jev-mcp's validators accept; drop anything
// unrecoverable (missing answers surface as invalid_response upstream — fail closed).
// stats.fallbackDefaults counts arbitrary default substitutions (e.g. score
// confidence -> 0.5): each one is a silent repair of a malformed model answer
// and a quality smell the caller should see (exposed via shim_meta).
function normalizeAnswers(raw, questions, stats) {
  const out = {};
  const src = raw && typeof raw === "object" && raw.answers && typeof raw.answers === "object" ? raw.answers : raw;
  if (!src || typeof src !== "object") return out;
  for (const [id, q] of Object.entries(questions)) {
    if (!q || typeof q !== "object") continue;
    const a = src[id];
    if (q.type === "choice") {
      const keys = Object.keys(q.criteria ?? {});
      if (!a || typeof a !== "object") continue;
      const probsIn = a.probabilities && typeof a.probabilities === "object" ? a.probabilities : {};
      // Fill missing keys with a small floor, then renormalize to an exact simplex.
      const rawProbs = keys.map((k) => (isFiniteNum(probsIn[k]) && probsIn[k] >= 0 ? probsIn[k] : 0.001));
      const sum = rawProbs.reduce((x, y) => x + y, 0);
      if (!(sum > 0)) continue;
      const probabilities = {};
      keys.forEach((k, i) => {
        probabilities[k] = rawProbs[i] / sum;
      });
      let choice = typeof a.choice === "string" && keys.includes(a.choice) ? a.choice : null;
      if (!choice) choice = keys.reduce((best, k) => (probabilities[k] > probabilities[best] ? k : best), keys[0]);
      // Guarantee the argmax invariant the validator enforces.
      const maxP = Math.max(...Object.values(probabilities));
      if (probabilities[choice] < maxP) {
        choice = keys.reduce((best, k) => (probabilities[k] > probabilities[best] ? k : best), keys[0]);
      }
      const confidence = isFiniteNum(a.confidence) ? clamp01(a.confidence) : probabilities[choice];
      out[id] = { choice, probabilities, confidence };
    } else if (q.type === "noul") {
      if (!isFiniteNum(a?.noul)) continue;
      out[id] = { noul: clamp01(a.noul) };
    } else if (q.type === "score") {
      if (!isFiniteNum(a?.score)) continue;
      const confDefault = !isFiniteNum(a?.confidence);
      if (confDefault && stats) stats.fallbackDefaults++;
      out[id] = {
        score: Math.min(2, Math.max(0, a.score)),
        confidence: isFiniteNum(a?.confidence) ? clamp01(a.confidence) : 0.5,
      };
    }
  }
  return out;
}

async function callUpstream(system, user) {
  const resp = await fetch(UPSTREAM, {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${upstreamToken()}` },
    signal: AbortSignal.timeout(Number(process.env.JEV_SHIM_UPSTREAM_TIMEOUT_MS || 240000)),
    body: JSON.stringify({
      model: MODEL,
      messages: [
        { role: "system", content: system },
        { role: "user", content: user },
      ],
      temperature: 0,
      max_tokens: MAX_TOKENS,
    }),
  });
  if (!resp.ok) {
    const t = await resp.text().catch(() => "");
    throw new Error(`upstream ${resp.status}: ${t.slice(0, 200)}`);
  }
  const body = await resp.json();
  const content = body.choices?.[0]?.message?.content ?? "";
  return { content, usage: body.usage ?? {} };
}

const server = http.createServer(async (req, res) => {
  if (req.method === "GET" && (req.url === "/health" || req.url === "/")) {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: true, shim: "jev-shim", model: MODEL }));
    return;
  }
  if (req.method !== "POST") {
    res.writeHead(405).end();
    return;
  }
  const chunks = [];
  let size = 0;
  for await (const c of req) {
    size += c.length;
    if (size > 2_000_000) {
      res.writeHead(413).end();
      return;
    }
    chunks.push(c);
  }
  let input;
  try {
    input = JSON.parse(Buffer.concat(chunks).toString("utf8"));
  } catch {
    res.writeHead(400).end();
    return;
  }
  const state = input.state;
  const questions = input.questions;
  if (!questions || typeof questions !== "object") {
    res.writeHead(400).end();
    return;
  }
  try {
    // Batch by type: choice/score tolerate batching well; noul degrades to
    // placeholder values when mixed, so each noul question gets its own call.
    const groups = { choice: {}, score: {}, noul: {} };
    for (const [id, q] of Object.entries(questions)) {
      const r = renderQuestion(id, q);
      if (r && groups[r.type]) groups[r.type][id] = questions[id];
    }
    const jobs = [];
    for (const type of ["choice", "score"]) {
      if (Object.keys(groups[type]).length > 0) jobs.push({ questions: groups[type] });
    }
    for (const [id, q] of Object.entries(groups.noul)) jobs.push({ questions: { [id]: q } });

    const CONCURRENCY = Number(process.env.JEV_SHIM_CONCURRENCY || 2);
    const answers = {};
    const stats = { fallbackDefaults: 0, parseFailures: 0 };
    let inTok = 0;
    let outTok = 0;
    let idx = 0;
    const worker = async () => {
      while (idx < jobs.length) {
        const job = jobs[idx++];
        const { system, user } = buildPrompt(state, job.questions);
        const { content, usage } = await callUpstream(system, user);
        inTok += isFiniteNum(usage.prompt_tokens) ? usage.prompt_tokens : 0;
        outTok += isFiniteNum(usage.completion_tokens) ? usage.completion_tokens : 0;
        const parsed = extractJson(content);
        if (!parsed) stats.parseFailures++;
        Object.assign(answers, normalizeAnswers(parsed, job.questions, stats));
      }
    };
    await Promise.all(Array.from({ length: Math.min(CONCURRENCY, jobs.length) }, worker));
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify({
        answers,
        usage: { input_tokens: inTok, output_tokens: outTok },
        model: MODEL,
        shim_meta: { fallback_defaults: stats.fallbackDefaults, parse_failures: stats.parseFailures },
      }),
    );
  } catch (err) {
    res.writeHead(502, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ error: String(err?.message || err).slice(0, 300) }));
  }
});

server.listen(PORT, "127.0.0.1", () => {
  console.log(`[jev-shim] listening on http://127.0.0.1:${PORT} -> ${UPSTREAM} (${MODEL})`);
});
