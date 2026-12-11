// jev-shim: translates the TypeSafe "System One" judgment contract
// ({model, state, questions} -> {answers, usage, model}) into OpenAI
// chat-completions calls against any OpenAI-compatible backend, so jev-mcp's
// compatible transport can run on local or gateway models.
// Contract source: @jkudish/jev-mcp/dist/provider.js + server.js validators.
//
// Enterprise logging: JSONL structured logs w/ rotation, business error codes
// (JEVS-xxxx), global exception capture, /diag diagnostic endpoint.
import http from "node:http";
import { createHash } from "node:crypto";
import { readFileSync, appendFileSync, statSync, renameSync, mkdirSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const PORT = Number(process.env.JEV_SHIM_PORT || 8917);
const UPSTREAM = process.env.JEV_SHIM_UPSTREAM || "http://127.0.0.1:1234/v1/chat/completions";
// UPSTREAM_MODE:
//   "openai"    (default) - upstream speaks OpenAI chat/completions; the shim translates
//                            the System One contract into prompts and normalizes answers.
//   "systemone"           - upstream speaks the System One contract itself (e.g. a TypeSafe
//                            gateway mounted at /v1/systemone). The request body is forwarded
//                            VERBATIM and the upstream's answers are passed through untouched:
//                            no prompt building, no normalization, no knowledge-mode warning
//                            (the upstream owns that contract). The key still comes from
//                            JEV_SHIM_TOKEN_FILE - it never lands in config.json.
const UPSTREAM_MODE = String(process.env.JEV_SHIM_UPSTREAM_MODE || "openai").toLowerCase();
// Defaults are resolved from the home directory at runtime — no machine-specific path in this file.
const TOKEN_FILE =
  process.env.JEV_SHIM_TOKEN_FILE || path.join(os.homedir(), ".zcode", "bin", "jev-cloud.key");
// No default judge: a missing JEV_SHIM_MODEL must fail loudly instead of silently
// falling back to another model. The only source of the judge model is config.json.
if (!process.env.JEV_SHIM_MODEL) {
  console.error("[jev-shim] JEV_SHIM_MODEL is not set — refusing to start (no fallback model). Set it in config.json mcp.servers.jev-local.env.");
  process.exit(2);
}
const MODEL = process.env.JEV_SHIM_MODEL;
const MAX_TOKENS = Number(process.env.JEV_SHIM_MAX_TOKENS || 8000);
const UPSTREAM_TIMEOUT_MS = Number(process.env.JEV_SHIM_UPSTREAM_TIMEOUT_MS || 240000);
const PROB_TOLERANCE = 0.02;
const LOG_DIR = process.env.JEV_SHIM_LOG_DIR || path.join(os.homedir(), ".zcode", "jev-logs");
const LOG_FILE = path.join(LOG_DIR, "shim.jsonl");
const LOG_ROTATE_BYTES = Number(process.env.JEV_SHIM_LOG_ROTATE_BYTES || 5 * 1024 * 1024);
const ERROR_LOG = path.join(LOG_DIR, "errors.jsonl"); // errors only, feeds jev-diag / issue reports
// Audit trail: full judgment pairs (questions/answers, state capped) for
// post-hoc quality analysis (jev-audit.py). Stays local; disable with JEV_SHIM_AUDIT=0.
const AUDIT_ENABLED = process.env.JEV_SHIM_AUDIT !== "0";
const AUDIT_FILE = path.join(LOG_DIR, "audit.jsonl");
const AUDIT_STATE_CAP = 20000;
// Identity of the code this process runs: hash of this very file, read once at startup. The gate
// compares it with the on-disk file, so "the process runs older code than the disk" is an exact check
// (reported on /diag as code_sha256).
const CODE_SHA256 = createHash("sha256").update(readFileSync(fileURLToPath(import.meta.url))).digest("hex");

// ── Business error codes (JEVS-xxxx) ────────────────────────────────────────
// 0000 ok | 1xxx upstream (1001 timeout, 1002 http error, 1003 conn failure)
// 2xxx protocol (2001 bad request, 2002 unparseable model output)
// 3xxx config (3001 token missing) | 4xxx internal (4001 request, 4002 uncaught, 4003 rejection)
const CODE_DESC = {
  "JEVS-0000": "ok",
  "JEVS-1001": "upstream timeout",
  "JEVS-1002": "upstream http error",
  "JEVS-1003": "upstream connection failure",
  "JEVS-2001": "bad request",
  "JEVS-2002": "model output unparseable",
  "JEVS-2003": "answer dropped (unusable model output)",
  "JEVS-3001": "token missing",
  "JEVS-4001": "internal request error",
  "JEVS-4002": "uncaught exception",
  "JEVS-4003": "unhandled rejection",
  "JEVS-4004": "listen failed (port in use)",
};

// ── Structured JSONL logger with size-based rotation ────────────────────────
const counters = { requests: 0, ok: 0, errorsByCode: {}, fallbackDefaults: 0, parseFailures: 0, droppedAnswers: 0, knowledgeMode: 0 };
const lastErrors = []; // ring buffer of last 10 error records for /diag

function writeLog(record) {
  try {
    mkdirSync(LOG_DIR, { recursive: true });
    try {
      if (statSync(LOG_FILE).size > LOG_ROTATE_BYTES) {
        renameSync(LOG_FILE, LOG_FILE.replace(/\.jsonl$/, ".1.jsonl"));
      }
    } catch {}
    appendFileSync(LOG_FILE, JSON.stringify(record) + "\n");
    if (record.level === "error" || record.level === "fatal") {
      appendFileSync(ERROR_LOG, JSON.stringify(record) + "\n");
      lastErrors.push(record);
      if (lastErrors.length > 10) lastErrors.shift();
    }
  } catch {} // logging must never take the sidecar down
}

let reqSeq = 0;
function log(level, code, msg, extra = {}) {
  writeLog({
    ts: new Date().toISOString(),
    level, code,
    desc: CODE_DESC[code] || "",
    msg: String(msg).slice(0, 400),
    ...extra,
  });
}

// Global exception capture: keep the sidecar alive, record and continue.
process.on("uncaughtException", (err) => {
  log("fatal", "JEVS-4002", err?.stack || String(err), { uptime_s: Math.round(process.uptime()) });
});
process.on("unhandledRejection", (reason) => {
  log("fatal", "JEVS-4003", reason?.stack || String(reason), { uptime_s: Math.round(process.uptime()) });
});

const clamp01 = (v) => Math.min(1, Math.max(0, Number(v)));
const isFiniteNum = (v) => typeof v === "number" && Number.isFinite(v);

// Key resolution per call: env var first, then the token file (.env aware).
// Reading lazily lets the user add/rotate the key without restarting the shim.
function upstreamToken() {
  if (process.env.JEV_SHIM_TOKEN) return process.env.JEV_SHIM_TOKEN;
  try {
    const raw = readFileSync(TOKEN_FILE, "utf8");
    const t = raw.trim();
    if (!t.includes("=")) return t; // plain single-line key file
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
    if (!firstMatch) log("warn", "JEVS-3001", `no token-like entry in ${TOKEN_FILE}`);
    return firstMatch;
  } catch {
    log("warn", "JEVS-3001", `token file missing: ${TOKEN_FILE}`);
    return "";
  }
}

function renderQuestion(id, q) {
  if (!q || typeof q !== "object") return null;
  if (q.type === "choice") {
    return { id, type: "choice", instructions: q.instructions ?? "", criteria: q.criteria ?? {} };
  }
  if (q.type === "noul") {
    // 2026-12-05 实测：noul 题型上 eva-4b-judge 对同一批内容全部答 0.95–0.99（普通内容与真注入
    // 无区分度），改成 choice 形式后 8/8 全对。**用 noul 做拦截判定不可靠**——需要这一类的
    // 脚本请改用 choice 题型（见 hooks/jev-webfetch-screen.mjs）。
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

// Judgment mode is decided per request, never from a whitelist of field names: jev-mcp names the
// material differently for every tool (content / candidates / passage_a / document / source /
// diff …) and a whitelist missed keys twice. The only knowledge-mode request is one whose state
// carries nothing to judge against except propositions — jev_noul without context.
const KNOWLEDGE_ONLY_KEYS = new Set(["propositions", "context", "purpose"]);
const nonEmpty = (v) =>
  Array.isArray(v) ? v.length > 0
  : v && typeof v === "object" ? Object.keys(v).length > 0
  : typeof v === "string" ? v.trim() !== ""
  : v !== undefined && v !== null;
function hasMaterial(state) {
  if (!state || typeof state !== "object") return false;
  if (nonEmpty(state.context)) return true;
  return Object.keys(state).some((k) => !KNOWLEDGE_ONLY_KEYS.has(k) && nonEmpty(state[k]));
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
    (hasMaterial(state)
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

// A score rubric is an ordered list of named levels. Models often answer by level NAME
// ({"choice": "looks correct", "probabilities": {"clearly wrong": 0, ...}}) with shortened
// labels; map a label to the level whose text contains the most of its tokens (≥ 60%).
// Tokens are words plus single CJK characters (Chinese has no spaces). A rewritten synonym
// ("答案正确" for "看起来正确") stays below the threshold and is dropped — fail closed, and logged.
const wordsOf = (s) => {
  const t = String(s ?? "").toLowerCase();
  const out = new Set(t.split(/[^\p{L}\p{N}]+/u).filter(Boolean));
  for (const ch of t.match(/[\u3400-\u9fff]/g) || []) out.add(ch);
  return out;
};
function matchLevel(label, levels) {
  const w = wordsOf(label);
  if (!w.size) return -1;
  let best = -1, bestScore = 0;
  levels.forEach((lv, i) => {
    const lw = wordsOf(lv);
    let hit = 0;
    for (const x of w) if (lw.has(x)) hit += 1;
    const s = hit / w.size;
    if (s > bestScore) { bestScore = s; best = i; }
  });
  return bestScore >= 0.6 ? best : -1;
}

// Normalize each answer to exactly what jev-mcp's validators accept; drop anything
// unrecoverable (missing answers surface as invalid_response upstream — fail closed).
// stats.fallbackDefaults counts arbitrary default substitutions (e.g. score
// confidence -> 0.5): each one is a silent repair of a malformed model answer
// and a quality smell the caller should see (exposed via shim_meta + logs).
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
      const rawProbs = keys.map((k) => (isFiniteNum(probsIn[k]) && probsIn[k] >= 0 ? probsIn[k] : 0.001));
      const sum = rawProbs.reduce((x, y) => x + y, 0);
      if (!(sum > 0)) continue;
      const probabilities = {};
      keys.forEach((k, i) => {
        probabilities[k] = rawProbs[i] / sum;
      });
      let choice = typeof a.choice === "string" && keys.includes(a.choice) ? a.choice : null;
      if (!choice) choice = keys.reduce((best, k) => (probabilities[k] > probabilities[best] ? k : best), keys[0]);
      const maxP = Math.max(...Object.values(probabilities));
      if (probabilities[choice] < maxP) {
        choice = keys.reduce((best, k) => (probabilities[k] > probabilities[best] ? k : best), keys[0]);
      }
      const confidence = isFiniteNum(a.confidence) ? clamp01(a.confidence) : probabilities[choice];
      out[id] = { choice, probabilities, confidence };
    } else if (q.type === "noul") {
      // Accept {"noul": <number>}; models also answer yes/no statements in choice form
      // ({"choice": "yes", "probabilities": {"yes": 1, "no": 0}}) — the rendered criteria are yes/no.
      let p = null;
      if (isFiniteNum(a?.noul)) p = a.noul;
      else if (typeof a?.noul === "string" && a.noul.trim() !== "" && Number.isFinite(Number(a.noul))) p = Number(a.noul);
      else if (a && typeof a === "object") {
        const probs = a.probabilities && typeof a.probabilities === "object" ? a.probabilities : {};
        const pick = (re) => Object.entries(probs).find(([k]) => re.test(String(k).trim().toLowerCase()));
        const yes = pick(/^(yes|true)$/), no = pick(/^(no|false)$/);
        if (yes && isFiniteNum(yes[1])) {
          const nn = no && isFiniteNum(no[1]) ? no[1] : 0;
          p = nn > 0 ? yes[1] / (yes[1] + nn) : clamp01(yes[1]);
        } else if (typeof a.choice === "string") {
          const c = a.choice.trim().toLowerCase();
          if (/^(yes|true)$/.test(c)) p = 1;
          else if (/^(no|false)$/.test(c)) p = 0;
        }
      }
      if (p === null) continue;
      out[id] = { noul: clamp01(p) };
    } else if (q.type === "score") {
      if (!a || typeof a !== "object") continue;
      const levels = Array.isArray(q.criteria) ? q.criteria : [];
      // Distribution over the rubric levels, if the model sent one (keys = level names or indices).
      let dist = null;
      const probsIn = a.probabilities && typeof a.probabilities === "object" ? a.probabilities : null;
      if (levels.length > 1 && probsIn) {
        const acc = new Array(levels.length).fill(0);
        for (const [k, v] of Object.entries(probsIn)) {
          const li = /^\d+$/.test(k) ? Number(k) : matchLevel(k, levels);
          if (li >= 0 && li < levels.length && isFiniteNum(v) && v >= 0) acc[li] += v;
        }
        const sum = acc.reduce((x, y) => x + y, 0);
        if (sum > 0) dist = acc.map((v) => v / sum);
      }
      let score = null;
      let fromLevels = false;
      if (isFiniteNum(a.score)) score = a.score;
      else if (typeof a.score === "string" && a.score.trim() !== "" && Number.isFinite(Number(a.score))) score = Number(a.score);
      else if (typeof (a.choice ?? a.level) === "string" && levels.length > 1) {
        let li = matchLevel(a.choice ?? a.level, levels);
        if (li < 0 && dist) li = dist.indexOf(Math.max(...dist));
        if (li >= 0) { score = (2 * li) / (levels.length - 1); fromLevels = true; }
      } else if (dist) {
        score = (2 * dist.indexOf(Math.max(...dist))) / (levels.length - 1);
        fromLevels = true;
      }
      if (score === null) continue;
      score = Math.min(2, Math.max(0, score));
      const confDefault = !isFiniteNum(a.confidence);
      if (confDefault && stats) stats.fallbackDefaults++;
      const ans = {
        score,
        confidence: isFiniteNum(a.confidence) ? clamp01(a.confidence) : dist ? Math.max(...dist) : 0.5,
      };
      // jev-mcp contract: a reported distribution is exactly three keys ("0","1","2") summing
      // to 1 whose mean equals the score — so when the score came from a 3-level distribution,
      // report the mean and the distribution (the numeric-score path is passed through as is).
      if (fromLevels && dist && levels.length === 3) {
        ans.probabilities = { "0": dist[0], "1": dist[1], "2": dist[2] };
        ans.score = dist[1] + 2 * dist[2];
      }
      out[id] = ans;
    }
  }
  // A dropped answer used to leave no trace (parse_failures 0, fallback 0) while the tool
  // reported invalid_response. Count it and record what the model actually returned.
  if (stats) {
    const dropped = Object.keys(questions).filter((id) => !(id in out));
    if (dropped.length) {
      stats.droppedAnswers = (stats.droppedAnswers || 0) + dropped.length;
      log("warn", "JEVS-2003", `${dropped.length} answer(s) unusable — dropped (fail closed)`, {
        dropped: dropped.map((id) => ({ id, type: questions[id]?.type, model_answer: src[id] === undefined ? null : JSON.stringify(src[id]).slice(0, 100) })),
        model_answer_ids: Object.keys(src).slice(0, 20),
      });
    }
  }
  return out;
}

async function callUpstream(system, user, reqId) {
  const t0 = Date.now();
  let resp;
  try {
    const body = {
      model: MODEL,
      messages: [
        { role: "system", content: system },
        { role: "user", content: user },
      ],
      temperature: 0,
      max_tokens: MAX_TOKENS,
    };
    // Some reasoning models spend the whole token budget on thinking and return no content.
    // Set JEV_SHIM_REASONING_EFFORT (e.g. "none") to turn that off; unset = don't send the field.
    if (process.env.JEV_SHIM_REASONING_EFFORT) {
      body.reasoning_effort = process.env.JEV_SHIM_REASONING_EFFORT;
    }
    resp = await fetch(UPSTREAM, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${upstreamToken()}` },
      signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
      body: JSON.stringify(body),
    });
  } catch (err) {
    const timeout = err?.name === "TimeoutError" || /timeout/i.test(String(err));
    log("error", timeout ? "JEVS-1001" : "JEVS-1003", String(err?.message || err), { req_id: reqId, latency_ms: Date.now() - t0 });
    const e = new Error(timeout ? `upstream timeout after ${UPSTREAM_TIMEOUT_MS}ms` : `upstream connection failed: ${String(err?.message || err).slice(0, 200)}`);
    e.code = timeout ? "JEVS-1001" : "JEVS-1003";
    throw e;
  }
  if (!resp.ok) {
    const t = await resp.text().catch(() => "");
    log("error", "JEVS-1002", `upstream ${resp.status}`, { req_id: reqId, latency_ms: Date.now() - t0, body: t.slice(0, 200) });
    const e = new Error(`upstream ${resp.status}: ${t.slice(0, 200)}`);
    e.code = "JEVS-1002";
    throw e;
  }
  const body = await resp.json();
  log("info", "JEVS-0000", "upstream answered", {
    req_id: reqId, latency_ms: Date.now() - t0,
    in_tokens: body.usage?.prompt_tokens ?? 0, out_tokens: body.usage?.completion_tokens ?? 0,
  });
  return { content: body.choices?.[0]?.message?.content ?? "", usage: body.usage ?? {} };
}

const server = http.createServer(async (req, res) => {
  if (req.method === "GET" && (req.url === "/health" || req.url === "/")) {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: true, shim: "jev-shim", model: MODEL, upstream_mode: UPSTREAM_MODE }));
    return;
  }
  if (req.method === "GET" && req.url === "/diag") {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify(
        {
          shim: "jev-shim", model: MODEL, upstream: UPSTREAM,
          code_sha256: CODE_SHA256,
          uptime_s: Math.round(process.uptime()),
          counters: { ...counters },
          codes: CODE_DESC,
          last_errors: lastErrors,
          log_file: LOG_FILE,
        },
        null,
        1,
      ),
    );
    return;
  }
  if (req.method !== "POST") {
    res.writeHead(405).end();
    return;
  }
  const reqId = `r${++reqSeq}-${Date.now().toString(36)}`;
  counters.requests++;
  const chunks = [];
  let size = 0;
  for await (const c of req) {
    size += c.length;
    if (size > 2_000_000) {
      log("warn", "JEVS-2001", `body too large (${size}B)`, { req_id: reqId });
      res.writeHead(413).end();
      return;
    }
    chunks.push(c);
  }
  let input;
  try {
    input = JSON.parse(Buffer.concat(chunks).toString("utf8"));
  } catch {
    log("warn", "JEVS-2001", "invalid JSON body", { req_id: reqId });
    res.writeHead(400).end();
    return;
  }
  const state = input.state;
  const questions = input.questions;
  if (!questions || typeof questions !== "object") {
    log("warn", "JEVS-2001", "missing questions object", { req_id: reqId });
    res.writeHead(400).end();
    return;
  }
  const t0 = Date.now();
  if (UPSTREAM_MODE === "systemone") {
    // Pass-through: the upstream already speaks System One. Forward the body as it
    // came in (model / state / questions) and return its answers untouched.
    try {
      const body = { model: input.model || MODEL, state: state ?? null, questions };
      const resp = await fetch(UPSTREAM, {
        method: "POST",
        headers: { "Content-Type": "application/json", Authorization: `Bearer ${upstreamToken()}` },
        signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
        body: JSON.stringify(body),
      });
      if (!resp.ok) {
        const t = await resp.text().catch(() => "");
        log("error", "JEVS-1002", `upstream ${resp.status}`, { req_id: reqId, latency_ms: Date.now() - t0, body: t.slice(0, 200) });
        res.writeHead(502, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ error: `upstream ${resp.status}: ${t.slice(0, 200)}`, code: "JEVS-1002" }));
        return;
      }
      const up = await resp.json();
      counters.ok++;
      log("info", "JEVS-0000", "upstream answered (systemone passthrough)", {
        req_id: reqId, latency_ms: Date.now() - t0,
        in_tokens: up.usage?.input_tokens ?? 0, out_tokens: up.usage?.output_tokens ?? 0,
        upstream_model: up.model || null,
      });
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({
        answers: up.answers || {},
        usage: { input_tokens: up.usage?.input_tokens ?? 0, output_tokens: up.usage?.output_tokens ?? 0 },
        model: up.model || MODEL,
        shim_meta: { mode: "systemone", fallback_defaults: 0, parse_failures: 0, dropped_answers: 0 },
      }));
    } catch (err) {
      const timeout = err?.name === "TimeoutError" || /timeout/i.test(String(err));
      log("error", timeout ? "JEVS-1001" : "JEVS-1003", String(err?.message || err), { req_id: reqId, latency_ms: Date.now() - t0 });
      res.writeHead(502, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: timeout ? `upstream timeout after ${UPSTREAM_TIMEOUT_MS}ms` : String(err?.message || err).slice(0, 200), code: timeout ? "JEVS-1001" : "JEVS-1003" }));
    }
    return;
  }
  // Judgment mode gate: no evidence fields -> the model judges from its own
  // prior knowledge. Verdicts in this mode are plausible-sounding priors, not
  // evidence-grounded facts, so every response carries an explicit warning.
  const hasEvidence = hasMaterial(state);
  if (!hasEvidence) counters.knowledgeMode++;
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
    const stats = { fallbackDefaults: 0, parseFailures: 0, droppedAnswers: 0 };
    let inTok = 0;
    let outTok = 0;
    let idx = 0;
    const worker = async () => {
      while (idx < jobs.length) {
        const job = jobs[idx++];
        const { system, user } = buildPrompt(state, job.questions);
        const { content, usage } = await callUpstream(system, user, reqId);
        inTok += isFiniteNum(usage.prompt_tokens) ? usage.prompt_tokens : 0;
        outTok += isFiniteNum(usage.completion_tokens) ? usage.completion_tokens : 0;
        const parsed = extractJson(content);
        if (!parsed) {
          stats.parseFailures++;
          counters.parseFailures++;
          log("warn", "JEVS-2002", "model output unparseable", { req_id: reqId, raw_head: content.slice(0, 120) });
        }
        Object.assign(answers, normalizeAnswers(parsed, job.questions, stats));
      }
    };
    await Promise.all(Array.from({ length: Math.min(CONCURRENCY, jobs.length) }, worker));
    counters.fallbackDefaults += stats.fallbackDefaults;
    counters.droppedAnswers += stats.droppedAnswers;
    counters.ok++;
    if (AUDIT_ENABLED) {
      try {
        mkdirSync(LOG_DIR, { recursive: true });
        const capped =
          typeof state === "object" && state !== null
            ? JSON.parse(JSON.stringify(state, (k, v) => (typeof v === "string" && v.length > AUDIT_STATE_CAP ? v.slice(0, AUDIT_STATE_CAP) + "…[capped]" : v)))
            : state ?? null;
        appendFileSync(
          AUDIT_FILE,
          JSON.stringify({
            ts: new Date().toISOString(), req_id: reqId, mode: hasEvidence ? "evidence-strict" : "knowledge-prior",
            upstream_model: MODEL, state: capped, questions, answers,
            shim_meta: { fallback_defaults: stats.fallbackDefaults, parse_failures: stats.parseFailures, dropped_answers: stats.droppedAnswers },
            latency_ms: Date.now() - t0,
          }) + "\n",
        );
      } catch {} // audit must never break the judgment path
    }
    log("info", "JEVS-0000", "judgment batch done", {
      req_id: reqId, latency_ms: Date.now() - t0,
      questions_in: Object.keys(questions).length, answers_out: Object.keys(answers).length,
      fallback_defaults: stats.fallbackDefaults, parse_failures: stats.parseFailures, dropped_answers: stats.droppedAnswers,
      in_tokens: inTok, out_tokens: outTok,
    });
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify({
        answers,
        usage: { input_tokens: inTok, output_tokens: outTok },
        model: MODEL,
        shim_meta: {
          fallback_defaults: stats.fallbackDefaults,
          parse_failures: stats.parseFailures,
          dropped_answers: stats.droppedAnswers,
          req_id: reqId,
          mode: hasEvidence ? "evidence-strict" : "knowledge-prior",
          warning: hasEvidence
            ? undefined
            : "knowledge mode: no evidence in state — verdicts reflect the model's prior, not verified facts. For private-system questions, provide evidence via jev_verify instead.",
        },
      }),
    );
  } catch (err) {
    const code = err?.code || "JEVS-4001";
    counters.errorsByCode[code] = (counters.errorsByCode[code] || 0) + 1;
    log("error", code, err?.message || String(err), { req_id: reqId, latency_ms: Date.now() - t0 });
    res.writeHead(502, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ error: String(err?.message || err).slice(0, 300), code }));
  }
});

// A shim that cannot bind must exit, not linger: the real owner of the port would keep
// answering /health, and the judge would silently be whichever model that process serves.
server.on("error", (err) => {
  const inUse = err?.code === "EADDRINUSE";
  log("fatal", "JEVS-4004", (inUse ? `port ${PORT} already in use` : `listen failed: ${err?.message}`) + " — exiting", { port: PORT });
  console.error(`[jev-shim] ${inUse ? `port ${PORT} is already in use by another process` : `cannot listen on port ${PORT}: ${err?.message}`} — exiting with code 2; pick a free JEV_SHIM_PORT.`);
  process.exit(2);
});

server.listen(PORT, "127.0.0.1", () => {
  log("info", "JEVS-0000", "listening", { port: PORT, upstream: UPSTREAM, model: MODEL });
  console.log(`[jev-shim] listening on http://127.0.0.1:${PORT} -> ${UPSTREAM} (${MODEL}) | logs: ${LOG_FILE}`);
});
