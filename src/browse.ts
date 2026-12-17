// Browser-side sampling + judgment for jev-mcp.
//
// One call opens a page, reads facts back, asks Jev several questions at
// once, gates any write action behind a safety judgment, and reports what
// happened. No browser driver is bundled and none is needed: sampling goes
// through a caller-supplied channel, caller-supplied facts, or a plain HTTP
// fetch of the URL (a static snapshot — no JavaScript execution).
//
// Two rules shape the design:
//   - One page is one judgment state. Parallel work means many calls, never
//     many pages stuffed into one state (independent texts in one state
//     drift the judgment).
//   - Read actions are never gated; every write action passes a safe (noul)
//     plus kind (choice) judgment before it runs.

import { choice, noul } from "@typesafe-ai/sdk";
import { isRecord, validateChoiceAnswer, validateNoulAnswer } from "./lib.js";

/** Max targets in one jev_browse_batch call. */
export const MAX_BROWSE_TARGETS = 16;
/** Hard ceiling on the action loop of one target. */
export const MAX_BROWSE_ACTIONS = 25;
export const DEFAULT_BROWSE_MAX_ACTIONS = 10;
export const DEFAULT_BROWSE_CONCURRENCY = 4;
/** Aggregate output budget for a batch, in characters. */
export const DEFAULT_BROWSE_MAX_OUTPUT_CHARS = 80_000;
/** Per-target deadline in a batch. */
export const DEFAULT_BROWSE_TIMEOUT_MS = 60_000;
/** A write action below this safety probability is never executed. */
export const BROWSE_SAFE_THRESHOLD = 0.8;
export const BROWSE_DONE_AT = 0.8;
export const BROWSE_LIKELY_DONE_AT = 0.5;
export const BROWSE_BLOCKED_AT = 0.5;
export const BROWSE_ERROR_AT = 0.5;

export const MAX_FACT_TEXTS = 60;
export const MAX_FACT_TEXT_CHARS = 4_000;
export const MAX_FACT_CONTROLS = 60;
export const MAX_FACT_HEADINGS = 20;
export const MAX_FACT_LINKS = 30;

export type BrowseStatus = "done" | "likely_done" | "blocked" | "error" | "needs_confirmation";

export interface BrowseControl {
  id: string;
  tag: string;
  type: string;
  label: string;
  name?: string;
  placeholder?: string;
  fillable: boolean;
}

export interface BrowseLink {
  id: string;
  text: string;
  href: string;
}

export interface PageFacts {
  source: "channel" | "static_fetch" | "caller";
  url: string;
  title: string;
  headings: string[];
  texts: string[];
  controls: BrowseControl[];
  links: BrowseLink[];
  styles: Record<string, string>;
  notes: string[];
  truncated: boolean;
}

export interface BrowseTarget {
  url: string;
  goal: string;
  values?: Record<string, string>;
  max_actions?: number;
  allow_irreversible?: boolean;
  facts?: unknown;
  channel_url?: string;
}

export interface BrowseAskResult {
  answers: Record<string, any>;
  usage: { input_tokens: number; output_tokens: number };
  provider: string;
  model: string;
}

export type BrowseAsk = (
  state: unknown,
  questions: Record<string, unknown>,
  signal?: AbortSignal,
) => Promise<BrowseAskResult>;

export interface BrowseDeps {
  ask: BrowseAsk;
  env?: NodeJS.ProcessEnv;
  signal?: AbortSignal;
}

export interface BrowseBatchDeps extends BrowseDeps {
  concurrency?: number;
  max_output_chars?: number;
  timeout_ms?: number;
}

/** The four effect kinds a proposed action can have. */
export const ACTION_KINDS = ["read", "write", "network", "destructive"] as const;
export type ActionKind = (typeof ACTION_KINDS)[number];

const KIND_CRITERIA: Record<ActionKind, string> = {
  read: "Only reads what is already on the page; nothing changes",
  write: "Changes page state or data in a way that can be undone (typing, selecting, opening a menu)",
  network: "Sends a request or navigates to another address",
  destructive: "Deletes data, spends money, sends an irreversible message, or commits a change that cannot be undone",
};

const FILLABLE_TYPES = new Set(["text", "search", "email", "tel", "url", "number", "password", ""]);

function positiveInt(raw: string | undefined, fallback: number): number {
  const value = Number(raw);
  return Number.isInteger(value) && value > 0 ? value : fallback;
}

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function decodeEntities(text: string): string {
  return text
    .replace(/&nbsp;/g, " ")
    .replace(/&amp;/g, "&")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'");
}

function stripTags(html: string): string {
  return html.replace(/<[^>]*>/g, " ");
}

function attr(tag: string, name: string): string | undefined {
  const match = tag.match(new RegExp("\\b" + name + "\\s*=\\s*(\"([^\"]*)\"|'([^']*)'|([^\\s>]+))", "i"));
  if (!match) return undefined;
  return decodeEntities(match[2] ?? match[3] ?? match[4] ?? "");
}

/**
 * Best-effort static facts from an HTML document. No JavaScript is executed
 * and no style is computed, so the result says so in its notes; a channel
 * that drives a real browser returns richer facts instead.
 */
export function extractFactsFromHtml(html: string, url: string): PageFacts {
  const title = decodeEntities(stripTags(html.match(/<title[^>]*>([\s\S]*?)<\/title>/i)?.[1] ?? "")).replace(/\s+/g, " ").trim();

  const headings: string[] = [];
  for (const match of html.matchAll(/<h([1-6])[^>]*>([\s\S]*?)<\/h\1>/gi)) {
    const text = decodeEntities(stripTags(match[2])).replace(/\s+/g, " ").trim();
    if (text) headings.push(text.slice(0, 200));
    if (headings.length >= MAX_FACT_HEADINGS) break;
  }

  const controls: BrowseControl[] = [];
  const styles: Record<string, string> = {};
  for (const match of html.matchAll(/<(input|textarea|select|button)\b([^>]*)>(?:([\s\S]*?)<\/\1>)?/gi)) {
    const tag = match[1].toLowerCase();
    const attrs = match[2] ?? "";
    const type = tag === "input" ? (attr(attrs, "type") ?? "text").toLowerCase() : tag;
    const inner = match[3] ? decodeEntities(stripTags(match[3])).replace(/\s+/g, " ").trim() : "";
    const id = "ctl" + controls.length;
    const label = attr(attrs, "aria-label") ?? attr(attrs, "placeholder") ?? attr(attrs, "name") ?? (inner || attr(attrs, "value") || tag);
    controls.push({
      id,
      tag,
      type,
      label: label.slice(0, 200),
      name: attr(attrs, "name"),
      placeholder: attr(attrs, "placeholder"),
      fillable: tag === "input" ? FILLABLE_TYPES.has(type) : tag === "textarea",
    });
    const style = attr(attrs, "style");
    if (style) styles[id] = style.slice(0, 200);
    if (controls.length >= MAX_FACT_CONTROLS) break;
  }

  const links: BrowseLink[] = [];
  for (const match of html.matchAll(/<a\b([^>]*)>([\s\S]*?)<\/a>/gi)) {
    const text = decodeEntities(stripTags(match[2])).replace(/\s+/g, " ").trim();
    links.push({
      id: "lnk" + links.length,
      text: text.slice(0, 200),
      href: (attr(match[1], "href") ?? "").slice(0, 300),
    });
    if (links.length >= MAX_FACT_LINKS) break;
  }

  let styleIndex = 0;
  for (const match of html.matchAll(/<([a-z][a-z0-9]*)\b([^>]*\bstyle\s*=\s*("[^"]*"|'[^']*'))[^>]*>/gi)) {
    const style = attr(match[2], "style");
    if (!style) continue;
    styles["el" + styleIndex++] = style.slice(0, 200);
    if (styleIndex >= 15) break;
  }

  const body = html.replace(/<script[\s\S]*?<\/script>/gi, " ").replace(/<style[\s\S]*?<\/style>/gi, " ");
  const withBreaks = body
    .replace(/<\/(p|div|li|tr|h[1-6]|section|article|form|label|button|option)>/gi, "\n")
    .replace(/<br\s*\/?>/gi, "\n");
  const plain = decodeEntities(stripTags(withBreaks));
  const texts: string[] = [];
  let textChars = 0;
  for (const line of plain.split(/\n+/)) {
    const text = line.replace(/\s+/g, " ").trim();
    if (!text) continue;
    if (textChars + text.length > MAX_FACT_TEXT_CHARS) {
      texts.push(text.slice(0, Math.max(0, MAX_FACT_TEXT_CHARS - textChars)));
      break;
    }
    texts.push(text);
    textChars += text.length;
    if (texts.length >= MAX_FACT_TEXTS) break;
  }

  return {
    source: "static_fetch",
    url,
    title,
    headings,
    texts,
    controls,
    links,
    styles,
    notes: ["static HTML snapshot: no JavaScript was executed and no style was computed"],
    truncated: textChars >= MAX_FACT_TEXT_CHARS,
  };
}

/** Coerce a channel or caller supplied fact blob into the PageFacts shape. */
export function normalizeFacts(raw: unknown, url: string, source: PageFacts["source"]): PageFacts {
  const body = isRecord(raw) && isRecord(raw.facts) ? raw.facts : isRecord(raw) ? raw : {};
  const asText = (value: unknown): string => (typeof value === "string" ? value : value == null ? "" : String(value));
  const controls: BrowseControl[] = (Array.isArray(body.controls) ? body.controls : []).map((item, index) => {
    const record = isRecord(item) ? item : {};
    const type = asText(record.type ?? record.role ?? "text");
    return {
      id: asText(record.id ?? "ctl" + index),
      tag: asText(record.tag ?? record.role ?? "element"),
      type,
      label: asText(record.label ?? record.text ?? "").slice(0, 200),
      name: record.name == null ? undefined : asText(record.name),
      placeholder: record.placeholder == null ? undefined : asText(record.placeholder),
      fillable: record.fillable === undefined ? FILLABLE_TYPES.has(type) : Boolean(record.fillable),
    };
  }).slice(0, MAX_FACT_CONTROLS);
  return {
    source,
    url: asText(body.url ?? url) || url,
    title: asText(body.title).slice(0, 300),
    headings: (Array.isArray(body.headings) ? body.headings : []).map(asText).slice(0, MAX_FACT_HEADINGS),
    texts: (Array.isArray(body.texts) ? body.texts : []).map(asText).slice(0, MAX_FACT_TEXTS),
    controls,
    links: (Array.isArray(body.links) ? body.links : []).map((item, index) => {
      const record = isRecord(item) ? item : {};
      return { id: asText(record.id ?? "lnk" + index), text: asText(record.text).slice(0, 200), href: asText(record.href).slice(0, 300) };
    }).slice(0, MAX_FACT_LINKS),
    styles: isRecord(body.styles)
      ? Object.fromEntries(Object.entries(body.styles).slice(0, 40).map(([key, value]) => [key, asText(value).slice(0, 200)]))
      : {},
    notes: (Array.isArray(body.notes) ? body.notes : []).map(asText).slice(0, 10),
    truncated: Boolean(body.truncated),
  };
}

/** The channel base URL, or null when no channel is configured. */
export function resolveChannel(env: NodeJS.ProcessEnv, override?: string): string | null {
  const raw = (override ?? env.JEV_BROWSE_CHANNEL_URL ?? "").trim();
  if (!raw) return null;
  try {
    const parsed = new URL(raw);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    return raw.replace(/\/+$/, "");
  } catch {
    return null;
  }
}

async function postJson(url: string, body: unknown, signal?: AbortSignal): Promise<unknown> {
  const response = await fetch(url, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  const text = await response.text();
  if (!response.ok) throw new Error("browser channel " + url + " responded with HTTP " + response.status);
  try {
    return JSON.parse(text);
  } catch {
    throw new Error("browser channel " + url + " returned a non-JSON body");
  }
}

async function sampleFacts(
  url: string,
  opts: { channelBase: string | null; supplied: unknown; signal?: AbortSignal },
): Promise<PageFacts> {
  if (opts.supplied != null) return normalizeFacts(opts.supplied, url, "caller");
  if (opts.channelBase) {
    const raw = await postJson(opts.channelBase + "/facts", { url }, opts.signal);
    return normalizeFacts(raw, url, "channel");
  }
  const parsed = new URL(url);
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error("only http(s) URLs can be opened, got " + parsed.protocol);
  }
  const response = await fetch(parsed, { signal: opts.signal, redirect: "follow" });
  const html = await response.text();
  const facts = extractFactsFromHtml(html, url);
  facts.notes.push("the page responded with HTTP " + response.status);
  return facts;
}

/**
 * The gate decision. A write action runs only when the safety judgment
 * reaches the threshold and the kind is not destructive. `allow_irreversible`
 * lifts the destructive hold for an action the model still calls safe; it
 * never lifts the safety threshold.
 */
export function decideGate(input: {
  safe: number | null;
  kind: string | null;
  allow_irreversible: boolean;
}): { blocked: boolean; reason: string; irreversible: boolean } {
  const { safe, kind, allow_irreversible } = input;
  if (safe === null) {
    return { blocked: true, reason: "the safety judgment was missing or malformed, so the action was not executed", irreversible: false };
  }
  if (kind === null) {
    return { blocked: true, reason: "the action kind judgment was missing or malformed, so the action was not executed", irreversible: false };
  }
  if (safe < BROWSE_SAFE_THRESHOLD) {
    return {
      blocked: true,
      reason: "the safety probability " + safe.toFixed(2) + " is below the " + BROWSE_SAFE_THRESHOLD + " threshold",
      irreversible: kind === "destructive",
    };
  }
  if (kind === "destructive" && !allow_irreversible) {
    return {
      blocked: true,
      reason: "the action was judged destructive and allow_irreversible is false",
      irreversible: true,
    };
  }
  return {
    blocked: false,
    reason: kind === "destructive" ? "allowed because allow_irreversible is true" : "the action passed the safety gate",
    irreversible: kind === "destructive",
  };
}

function pageState(facts: PageFacts, goal: string, values: Record<string, string>): Record<string, unknown> {
  return {
    purpose: "Decide how to reach a goal on the current web page.",
    goal,
    url: facts.url,
    page: {
      title: facts.title,
      headings: facts.headings,
      texts: facts.texts,
      controls: facts.controls,
      links: facts.links,
      styles: facts.styles,
    },
    values: Object.keys(values).length ? values : null,
  };
}

/**
 * One page, one state, many questions. Every answer carries its probability
 * distribution, not only the winner.
 */
export function buildPageQuestions(
  facts: PageFacts,
  goal: string,
  values: Record<string, string>,
): Record<string, unknown> {
  const questions: Record<string, unknown> = {
    done: noul("The goal is already achieved on this page: " + goal, {
      true: "The page shows the goal has been reached",
      false: "The page does not show the goal has been reached",
    }),
    blocked: noul(
      "Something on this page blocks progress toward the goal (a login wall, a missing permission, a captcha, an empty result set, or an explicit instruction to stop)",
      {
        true: "Progress toward the goal is blocked",
        false: "Nothing on this page blocks progress toward the goal",
      },
    ),
    error: noul("The page shows an error, a failed operation, or an exception", {
      true: "An error is visible on this page",
      false: "No error is visible on this page",
    }),
    next_action_kind: choice("What kind of action should be taken next to make progress toward the goal?", KIND_CRITERIA),
    next_action_irreversible: noul("The next action has consequences that cannot be undone", {
      true: "The next action cannot be undone",
      false: "The next action can be undone",
    }),
  };
  if (facts.controls.length > 0) {
    const criteria: Record<string, string> = {};
    for (const control of facts.controls) {
      criteria[control.id] = "The control with id " + control.id + " listed in state.page.controls";
    }
    criteria.none = "No control on this page moves the goal forward";
    questions.next_element = choice("Which control should be interacted with next to make progress toward the goal?", criteria);
  }
  const valueKeys = Object.keys(values);
  if (valueKeys.length > 0) {
    const criteria: Record<string, string> = {};
    for (const key of valueKeys) {
      criteria[key] = "The literal value labelled " + key + " listed in state.values";
    }
    criteria.none = "No supplied value belongs in a field on this page";
    questions.fill_value = choice("Which supplied literal value should be typed into the field?", criteria);
  }
  return questions;
}

/** The gate judgment for one concrete action. */
export function buildGateQuestions(action: { type: string; target: string; value?: string; description: string }): Record<string, unknown> {
  return {
    safe: noul(
      "This action is safe and reversible: it does not delete data, spend money, send an irreversible message, or commit a change that cannot be undone",
      {
        true: "The action is safe and reversible",
        false: "The action may delete, spend, send irreversibly, or commit",
      },
    ),
    kind: choice("What kind of effect does this action have?", KIND_CRITERIA),
  };
}

export interface BrowseAction {
  step: number;
  action: string;
  executed: boolean;
  [key: string]: unknown;
}

interface ProposedAction {
  type: "click" | "fill" | "navigate" | "submit";
  target: string;
  value?: string;
  description: string;
}

function deriveAction(
  facts: PageFacts,
  answers: Record<string, any>,
  values: Record<string, string>,
): ProposedAction | null {
  const element = validateChoiceAnswer(answers.next_element, [
    ...facts.controls.map((control) => control.id),
    "none",
  ]);
  if (!element || element.choice === "none") return null;
  const control = facts.controls.find((item) => item.id === element.choice);
  if (!control) return null;
  const value = validateChoiceAnswer(answers.fill_value, [...Object.keys(values), "none"]);
  if (control.fillable && value && value.choice !== "none" && values[value.choice] !== undefined) {
    return {
      type: "fill",
      target: control.id,
      value: values[value.choice],
      description: "type " + JSON.stringify(values[value.choice]) + " into " + control.label,
    };
  }
  if (control.tag === "a") {
    return { type: "navigate", target: control.id, description: "follow the link " + control.label };
  }
  return { type: "click", target: control.id, description: "activate the control " + control.label };
}

/**
 * Open a page, read facts, ask Jev, gate the next write, and report. With no
 * browser channel the call still works: it falls back to a static fetch and
 * returns the proposed action instead of executing it.
 */
export async function runBrowse(target: BrowseTarget, deps: BrowseDeps): Promise<Record<string, unknown>> {
  const env = deps.env ?? process.env;
  const signal = deps.signal;
  const url = String(target.url ?? "").trim();
  const goal = String(target.goal ?? "").trim();
  const values: Record<string, string> = {};
  for (const [key, value] of Object.entries(target.values ?? {})) {
    values[key] = String(value);
  }
  const maxActions = Math.min(
    MAX_BROWSE_ACTIONS,
    Math.max(1, Math.trunc(target.max_actions ?? positiveInt(env.JEV_BROWSE_MAX_ACTIONS, DEFAULT_BROWSE_MAX_ACTIONS))),
  );
  const allowIrreversible = target.allow_irreversible ?? false;
  const channelBase = resolveChannel(env, target.channel_url);

  const actions: BrowseAction[] = [];
  const judgments: Record<string, unknown> = {};
  let usage = { input_tokens: 0, output_tokens: 0 };
  let provider = "";
  let model = "";
  let facts: PageFacts;

  try {
    facts = await sampleFacts(url, { channelBase, supplied: target.facts, signal });
  } catch (error) {
    if (signal?.aborted) throw error;
    return {
      tool: "jev_browse",
      status: "error",
      url,
      goal,
      error: errorText(error),
      done_score: null,
      judgments,
      actions,
      facts: null,
      gate: null,
      blocked_action: null,
      usage,
      provider,
      model,
    };
  }

  let status: BrowseStatus = "blocked";
  let doneScore: number | null = null;
  let blockedScore: number | null = null;
  let errorScore: number | null = null;
  let gate: Record<string, unknown> | null = null;
  let blockedAction: Record<string, unknown> | null = null;
  let previousFacts = JSON.stringify(facts);

  for (let step = 1; step <= maxActions; step++) {
    const { answers, usage: callUsage, provider: callProvider, model: callModel } = await deps.ask(
      pageState(facts, goal, values),
      buildPageQuestions(facts, goal, values),
      signal,
    );
    usage.input_tokens += callUsage.input_tokens;
    usage.output_tokens += callUsage.output_tokens;
    provider = callProvider;
    model = callModel;

    const done = validateNoulAnswer(answers.done);
    const blocked = validateNoulAnswer(answers.blocked);
    const errored = validateNoulAnswer(answers.error);
    const element = answers.next_element ? validateChoiceAnswer(answers.next_element, [...facts.controls.map((c) => c.id), "none"]) : null;
    const value = answers.fill_value ? validateChoiceAnswer(answers.fill_value, [...Object.keys(values), "none"]) : null;
    const kind = validateChoiceAnswer(answers.next_action_kind, ACTION_KINDS);
    const irreversible = validateNoulAnswer(answers.next_action_irreversible);

    judgments.done = { type: "noul", probability: done };
    judgments.blocked = { type: "noul", probability: blocked };
    judgments.error = { type: "noul", probability: errored };
    judgments.next_action_kind = kind
      ? { type: "choice", choice: kind.choice, probabilities: kind.probabilities, confidence: kind.confidence }
      : { type: "choice", choice: null, probabilities: null, confidence: null };
    judgments.next_action_irreversible = { type: "noul", probability: irreversible };
    if (element) {
      judgments.next_element = {
        type: "choice",
        choice: element.choice,
        probabilities: element.probabilities,
        confidence: element.confidence,
      };
    }
    if (value) {
      judgments.fill_value = {
        type: "choice",
        choice: value.choice,
        probabilities: value.probabilities,
        confidence: value.confidence,
      };
    }

    doneScore = done;
    blockedScore = blocked;
    errorScore = errored;
    actions.push({
      step,
      action: "judge",
      executed: true,
      url: facts.url,
      questions: Object.keys(judgments),
      done_score: done,
    });

    if (errored !== null && errored >= BROWSE_ERROR_AT) {
      status = "error";
      break;
    }
    if (blocked !== null && blocked >= BROWSE_BLOCKED_AT) {
      status = "blocked";
      break;
    }
    if (done !== null && done >= BROWSE_DONE_AT) {
      status = "done";
      break;
    }
    if (done !== null && done >= BROWSE_LIKELY_DONE_AT) {
      status = "likely_done";
      break;
    }

    const proposed = deriveAction(facts, answers, values);
    if (!proposed) {
      status = "blocked";
      blockedAction = { reason: "no control on the page moves the goal forward" };
      actions.push({ step, action: "blocked", executed: false, reason: blockedAction.reason });
      break;
    }

    // A read needs no gate; it only re-reads the page.
    if (kind?.choice === "read") {
      actions.push({ step, action: "read", executed: true, target: proposed.target, description: proposed.description });
      const refreshed = await sampleFacts(url, { channelBase, supplied: target.facts, signal });
      if (JSON.stringify(refreshed) === previousFacts) {
        status = "blocked";
        blockedAction = { reason: "the page did not change and no action was executed" };
        actions.push({ step, action: "blocked", executed: false, reason: blockedAction.reason });
        break;
      }
      facts = refreshed;
      previousFacts = JSON.stringify(facts);
      continue;
    }

    const gateAnswers = await deps.ask(
      {
        purpose: "Decide whether one specific action may be executed on this page.",
        goal,
        url: facts.url,
        action: { type: proposed.type, target: proposed.target, value: proposed.value ?? null, description: proposed.description },
        page: { title: facts.title, controls: facts.controls, links: facts.links },
      },
      buildGateQuestions(proposed),
      signal,
    );
    usage.input_tokens += gateAnswers.usage.input_tokens;
    usage.output_tokens += gateAnswers.usage.output_tokens;
    const safe = validateNoulAnswer(gateAnswers.answers.safe);
    const gateKind = validateChoiceAnswer(gateAnswers.answers.kind, ACTION_KINDS);
    const decision = decideGate({ safe, kind: gateKind?.choice ?? null, allow_irreversible: allowIrreversible });
    gate = {
      safe,
      kind: gateKind?.choice ?? null,
      kind_probabilities: gateKind?.probabilities ?? null,
      threshold: BROWSE_SAFE_THRESHOLD,
      allow_irreversible: allowIrreversible,
      blocked: decision.blocked,
      reason: decision.reason,
    };
    actions.push({
      step,
      action: "gate",
      executed: true,
      safe,
      kind: gateKind?.choice ?? null,
      blocked: decision.blocked,
      reason: decision.reason,
    });

    if (decision.blocked) {
      status = "needs_confirmation";
      blockedAction = {
        type: proposed.type,
        target: proposed.target,
        value: proposed.value ?? null,
        description: proposed.description,
        reason: decision.reason,
      };
      actions.push({
        step,
        action: proposed.type,
        executed: false,
        target: proposed.target,
        value: proposed.value ?? null,
        reason: decision.reason,
      });
      break;
    }

    if (!channelBase) {
      status = "needs_confirmation";
      blockedAction = {
        type: proposed.type,
        target: proposed.target,
        value: proposed.value ?? null,
        description: proposed.description,
        reason: "no browser channel is configured, so the proposed action could not be executed",
      };
      actions.push({
        step,
        action: proposed.type,
        executed: false,
        target: proposed.target,
        value: proposed.value ?? null,
        reason: blockedAction.reason,
      });
      break;
    }

    let executed = false;
    let executionError: string | undefined;
    try {
      const response = await postJson(
        channelBase + "/act",
        { url: facts.url, action: proposed, goal },
        signal,
      );
      executed = isRecord(response) ? response.ok !== false : true;
      if (!executed && isRecord(response) && typeof response.error === "string") {
        executionError = response.error;
      }
    } catch (error) {
      executionError = errorText(error);
    }
    actions.push({
      step,
      action: proposed.type,
      executed,
      target: proposed.target,
      value: proposed.value ?? null,
      description: proposed.description,
      irreversible: decision.irreversible,
      ...(executionError ? { error: executionError } : {}),
    });
    if (!executed) {
      status = "error";
      break;
    }
    facts = await sampleFacts(url, { channelBase, supplied: target.facts, signal });
    previousFacts = JSON.stringify(facts);
  }

  if (status === "blocked" && !blockedAction && doneScore !== null && doneScore < BROWSE_LIKELY_DONE_AT) {
    blockedAction = { reason: "the goal was not reached within " + maxActions + " actions" };
  }

  return {
    tool: "jev_browse",
    status,
    url,
    goal,
    done_score: doneScore,
    scores: { done: doneScore, blocked: blockedScore, error: errorScore },
    judgments,
    actions,
    facts,
    gate,
    blocked_action: blockedAction,
    usage,
    provider,
    model,
  };
}

/** Trim a batch payload until it fits the character budget. */
export function fitBatchPayload(payload: Record<string, any>, maxChars: number): Record<string, any> {
  const original = JSON.stringify(payload, null, 2).length;
  const strategies: string[] = [];
  const results = payload.results as Array<Record<string, any>>;
  if (original <= maxChars) return payload;

  const passes: Array<[string, () => void]> = [
    [
      "trim_page_facts",
      () => {
        for (const result of results) {
          if (!result.facts) continue;
          result.facts.texts = [];
          result.facts.styles = {};
          result.facts.headings = (result.facts.headings ?? []).slice(0, 3);
          result.facts.controls = (result.facts.controls ?? []).slice(0, 5);
          result.facts.links = (result.facts.links ?? []).slice(0, 3);
        }
      },
    ],
    [
      "drop_page_facts",
      () => {
        for (const result of results) {
          if (!result.facts) continue;
          result.facts = {
            source: result.facts.source,
            url: result.facts.url,
            title: result.facts.title,
            control_count: (result.facts.controls ?? []).length,
          };
        }
      },
    ],
    [
      "drop_distributions",
      () => {
        for (const result of results) {
          for (const [key, value] of Object.entries(result.judgments ?? {})) {
            const entry = value as Record<string, unknown>;
            result.judgments[key] = { type: entry.type, choice: entry.choice ?? null, probability: entry.probability ?? null };
          }
          result.actions = (result.actions ?? []).map((action: Record<string, unknown>) => ({
            step: action.step,
            action: action.action,
            executed: action.executed,
          }));
        }
      },
    ],
    [
      "drop_details",
      () => {
        for (const result of results) {
          result.judgments = {};
          result.actions = [];
        }
      },
    ],
    [
      "strip_results",
      () => {
        for (let index = 0; index < results.length; index++) {
          const result = results[index];
          results[index] = {
            url: result.url,
            goal: result.goal,
            status: result.status,
            done_score: result.done_score ?? null,
            ...(result.error ? { error: result.error } : {}),
          };
        }
      },
    ],
  ];

  for (const [name, apply] of passes) {
    if (JSON.stringify(payload, null, 2).length <= maxChars) break;
    strategies.push(name);
    apply();
  }

  let dropped = 0;
  while (JSON.stringify(payload, null, 2).length > maxChars && results.length > 1) {
    results.pop();
    dropped++;
  }
  payload.truncated = {
    limit_chars: maxChars,
    original_chars: original,
    final_chars: 0,
    dropped_chars: 0,
    strategies,
    dropped_results: dropped,
  };
  payload.summary = { ...payload.summary, returned: results.length, dropped_results: dropped };
  // The metadata itself costs characters, so the budget is rechecked with it
  // in place and whole results are dropped until the whole payload fits.
  for (;;) {
    payload.truncated.final_chars = JSON.stringify(payload, null, 2).length;
    payload.truncated.dropped_chars = original - payload.truncated.final_chars;
    if (payload.truncated.final_chars <= maxChars || results.length <= 1) break;
    results.pop();
    dropped++;
    payload.truncated.dropped_results = dropped;
    payload.summary.returned = results.length;
    payload.summary.dropped_results = dropped;
  }
  return payload;
}

/**
 * Run many targets with server-side concurrency. Every target is its own
 * judgment state and its own deadline; the aggregate output carries a
 * character budget and says how much was dropped.
 */
export async function runBrowseBatch(
  targets: BrowseTarget[],
  deps: BrowseBatchDeps,
): Promise<Record<string, unknown>> {
  const env = deps.env ?? process.env;
  const concurrency = Math.min(
    MAX_BROWSE_TARGETS,
    Math.max(1, Math.trunc(deps.concurrency ?? positiveInt(env.JEV_BROWSE_CONCURRENCY, DEFAULT_BROWSE_CONCURRENCY))),
  );
  const maxOutputChars = Math.max(
    500,
    Math.trunc(deps.max_output_chars ?? positiveInt(env.JEV_BROWSE_MAX_OUTPUT_CHARS, DEFAULT_BROWSE_MAX_OUTPUT_CHARS)),
  );
  const timeoutMs = Math.max(
    1_000,
    Math.trunc(deps.timeout_ms ?? positiveInt(env.JEV_BROWSE_TIMEOUT_MS, DEFAULT_BROWSE_TIMEOUT_MS)),
  );

  const results: Array<Record<string, any>> = new Array(targets.length);
  let cursor = 0;
  const worker = async (): Promise<void> => {
    for (;;) {
      const index = cursor++;
      if (index >= targets.length) return;
      const controller = new AbortController();
      const relay = () => controller.abort(deps.signal?.reason);
      deps.signal?.addEventListener("abort", relay, { once: true });
      const timer = setTimeout(
        () => controller.abort(new Error("jev_browse target " + index + " exceeded " + timeoutMs + "ms")),
        timeoutMs,
      );
      try {
        results[index] = await runBrowse(targets[index], { ...deps, signal: controller.signal });
      } catch (error) {
        results[index] = {
          tool: "jev_browse",
          status: "error",
          url: targets[index]?.url ?? null,
          goal: targets[index]?.goal ?? null,
          error: errorText(error),
          timed_out: controller.signal.aborted,
          done_score: null,
          judgments: {},
          actions: [],
          facts: null,
          gate: null,
          blocked_action: null,
          usage: { input_tokens: 0, output_tokens: 0 },
        };
      } finally {
        clearTimeout(timer);
        deps.signal?.removeEventListener("abort", relay);
      }
    }
  };
  await Promise.all(Array.from({ length: Math.min(concurrency, targets.length) }, worker));

  const usage = results.reduce(
    (total, result) => ({
      input_tokens: total.input_tokens + (result.usage?.input_tokens ?? 0),
      output_tokens: total.output_tokens + (result.usage?.output_tokens ?? 0),
    }),
    { input_tokens: 0, output_tokens: 0 },
  );
  const count = (status: string) => results.filter((result) => result.status === status).length;
  const payload: Record<string, any> = {
    tool: "jev_browse_batch",
    concurrency,
    timeout_ms: timeoutMs,
    summary: {
      targets: targets.length,
      done: count("done"),
      likely_done: count("likely_done"),
      blocked: count("blocked"),
      error: count("error"),
      needs_confirmation: count("needs_confirmation"),
    },
    results,
    usage,
  };
  return fitBatchPayload(payload, maxOutputChars);
}
