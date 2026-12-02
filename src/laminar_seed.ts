// Seeds the prepared fixture into a Laminar project over OTLP/HTTP+JSON, then writes laminar.json.
// Usage: tsx laminar_seed.ts <fixture-dir>   (needs LMNR_PROJECT_API_KEY; LAMINAR_BASE_URL defaults to Laminar cloud)
import { createReadStream } from "node:fs";
import { readFile, writeFile } from "node:fs/promises";
import { createInterface } from "node:readline";
import { join } from "node:path";
import type { ExternalSpan, ExternalTrace } from "./lib/external-source-data.js";
import { requiredEnv, serviceUrl } from "./lib/platform.js";

const [directory] = process.argv.slice(2);
if (!directory) throw new Error("Usage: tsx laminar_seed.ts <fixture-dir>");
const base = serviceUrl("LAMINAR_BASE_URL", "https://api.lmnr.ai");
const key = requiredEnv("LMNR_PROJECT_API_KEY");

type Attr = { key: string; value: Record<string, unknown> };
const str = (key: string, v: string): Attr => ({ key, value: { stringValue: v } });
const int = (key: string, v: number): Attr => ({ key, value: { intValue: String(v) } });
const dbl = (key: string, v: number): Attr => ({ key, value: { doubleValue: v } });
const plain = (key: string, v: unknown): Attr =>
  typeof v === "number"
    ? Number.isInteger(v) ? int(key, v) : dbl(key, v)
    : typeof v === "boolean"
      ? { key, value: { boolValue: v } }
      : str(key, typeof v === "string" ? v : JSON.stringify(v));
const nanos = (ms: number) => (BigInt(Math.round(ms)) * 1_000_000n).toString();
const SPAN_TYPE = { llm: "LLM", tool: "TOOL", task: "DEFAULT" } as const;

function rootSpan(trace: ExternalTrace, created: number) {
  return {
    traceId: trace.traceId,
    spanId: trace.traceId.slice(0, 16),
    name: trace.name ?? "support-conversation",
    kind: 1,
    startTimeUnixNano: nanos(created),
    endTimeUnixNano: nanos(created + (trace.durationMs ?? 800)),
    ...(trace.error ? { status: { code: 2, message: trace.error } } : {}),
    attributes: [
      str("lmnr.span.type", "DEFAULT"),
      str("lmnr.span.input", JSON.stringify(trace.input)),
      str("lmnr.span.output", JSON.stringify(trace.output)),
      ...Object.entries(trace.metadata).map(([k, v]) =>
        plain(`lmnr.association.properties.metadata.${k}`, v),
      ),
    ],
  };
}

function childSpan(trace: ExternalTrace, created: number, child: ExternalSpan) {
  const start = created + child.offsetMs;
  const { model, ...metadata } = child.metadata;
  return {
    traceId: trace.traceId,
    spanId: child.spanId,
    parentSpanId: trace.traceId.slice(0, 16),
    name: child.name,
    kind: 1,
    startTimeUnixNano: nanos(start),
    endTimeUnixNano: nanos(start + child.durationMs),
    ...(child.error ? { status: { code: 2, message: child.error } } : {}),
    attributes: [
      str("lmnr.span.type", SPAN_TYPE[child.type]),
      str("lmnr.span.input", JSON.stringify(child.input)),
      str("lmnr.span.output", JSON.stringify(child.output)),
      ...Object.entries(metadata).map(([k, v]) => plain(k, v)),
      ...(typeof model === "string"
        ? [str("gen_ai.request.model", model), str("gen_ai.response.model", model)]
        : []),
      ...(child.usage
        ? [
            int("gen_ai.usage.input_tokens", child.usage.input),
            int("gen_ai.usage.output_tokens", child.usage.output),
            dbl("gen_ai.usage.cost", child.usage.cost),
          ]
        : []),
    ],
  };
}

async function post(spans: unknown[]) {
  const body = JSON.stringify({
    resourceSpans: [
      {
        resource: { attributes: [str("service.name", "tau2-benchmark")] },
        scopeSpans: [{ scope: { name: "tau2-benchmark" }, spans }],
      },
    ],
  });
  for (let attempt = 1; ; attempt++) {
    const response = await fetch(`${base}/v1/traces`, {
      method: "POST",
      redirect: "error",
      headers: { Authorization: `Bearer ${key}`, "Content-Type": "application/json" },
      body,
    });
    if (response.ok) return;
    if (attempt >= 5) throw new Error(`Laminar ingest ${response.status}: ${await response.text()}`);
    await new Promise((r) => setTimeout(r, 1000 * attempt));
  }
}

const info = await readFile(join(directory, "fixture-info.json"), "utf8");
const lines = createInterface({ input: createReadStream(join(directory, "fixture.jsonl")) });
let batch: unknown[] = [];
let traces = 0;
let spans = 0;
for await (const line of lines) {
  if (!line) continue;
  const trace = JSON.parse(line) as ExternalTrace & { created: string };
  const created = new Date(trace.created).getTime();
  batch.push(rootSpan(trace, created), ...(trace.children ?? []).map((c) => childSpan(trace, created, c)));
  traces++;
  spans += 1 + (trace.children?.length ?? 0);
  if (batch.length >= 300) {
    await post(batch);
    batch = [];
    if (traces % 500 < 10) console.log(`${traces} traces, ${spans} spans sent`);
  }
}
if (batch.length) await post(batch);
console.log(`done: ${traces} traces, ${spans} spans sent`);
await writeFile(join(directory, "laminar.json"), info, { mode: 0o600 });
