"""Send a run's transcripts to Laminar: one trace per question, with a span for every model turn
(prompt, completion, tokens, cost) and every tool call (input, output, errors), on the run's own timestamps.

Usage: traces.py <run dir> [--dry-run]
Env: TRACES_LAMINAR_BASE_URL, TRACES_LMNR_PROJECT_API_KEY (an ingest-only key is enough).
All traces of a run share a session named after the run. Trace and span ids are derived from the run and
question, so they are stable across re-publishes. Writes <run dir>/traces.json.
"""
import hashlib
import json
import os
import sys
import uuid
from datetime import datetime
from pathlib import Path

import requests

out = Path(sys.argv[1]).resolve()
dry_run = "--dry-run" in sys.argv
run = out.name
answer_key = json.loads((Path(__file__).resolve().parents[1] / "data" / "fixture-4000" / "cohort.json").read_text())["answer_key"]
config = json.loads((out / "benchmark.json").read_text())["configuration"]
agent = config["agent"]
# Same per-token prices the upstream scorer uses (USD per million tokens).
CLAUDE = {"input": 4, "read": 0.2, "write_5m": 5, "write_1h": 8, "output": 20}
CODEX = {"input": 2.0, "read": 0.1, "write": 2.5, "output": 10.0}


def ns(value):
    if isinstance(value, (int, float)):
        return str(int(value * 1_000_000))  # epoch milliseconds
    return str(int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1e9))


def span_id(*parts):
    return hashlib.sha256("/".join(map(str, parts)).encode()).hexdigest()[:16]


def attr(key, value):
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    if isinstance(value, list):
        return {"key": key, "value": {"arrayValue": {"values": [{"stringValue": str(v)} for v in value]}}}
    return {"key": key, "value": {"stringValue": value if isinstance(value, str) else json.dumps(value)}}


def text_of(content):
    if isinstance(content, str):
        return content
    return "\n".join(c.get("text", "") for c in content or [] if isinstance(c, dict))


class Trace:
    def __init__(self, case):
        self.id = uuid.uuid5(uuid.NAMESPACE_URL, f"mcp-cost-bench/{run}/{case}").hex
        self.root = span_id(self.id, "root")
        self.spans = []

    def add(self, key, name, kind, start, end, attrs, parent=None, error=None):
        sid = self.root if key == "root" else span_id(self.id, key)
        attributes = [attr("lmnr.span.type", kind), attr("lmnr.association.properties.session_id", run)]
        attributes += [attr(k, v) for k, v in attrs.items() if v is not None]
        span = {
            "traceId": self.id, "spanId": sid, "name": name, "kind": 1,
            "startTimeUnixNano": ns(start), "endTimeUnixNano": ns(end), "attributes": attributes,
        }
        if key != "root":
            span["parentSpanId"] = parent or self.root
        if error:
            # Laminar marks a span failed from an exception event; the OTel status is kept for other backends.
            span["status"] = {"code": 2, "message": error[:500]}
            span["events"] = [{"name": "exception", "timeUnixNano": ns(end), "attributes": [attr("exception.message", error[:2000])]}]
        self.spans.append(span)
        return sid

    def llm(self, key, model, start, end, prompt, completion, total_in, cache_read, cache_write, output_tokens, cost):
        self.add(key, model, "LLM", start, end, {
            "gen_ai.system": "anthropic" if agent == "claude" else "openai",
            "gen_ai.request.model": model, "gen_ai.response.model": model,
            "gen_ai.usage.input_tokens": total_in, "gen_ai.usage.output_tokens": output_tokens,
            "gen_ai.usage.cache_read_input_tokens": cache_read, "gen_ai.usage.cache_creation_input_tokens": cache_write,
            "gen_ai.usage.cost": round(cost, 8),
            "lmnr.span.input": json.dumps(prompt), "lmnr.span.output": json.dumps(completion),
        })


def claude_trace(result):
    """Claude Code session transcript: user/assistant events; one API response can span several events."""
    events = [json.loads(l) for l in next((out / "transcripts" / "claude").glob(f"{result['session']}.jsonl")).open()]
    events = [e for e in events if e.get("type") in ("user", "assistant") and e.get("timestamp")]
    trace = Trace(result["case"])
    pending, boundary, turns, tool_starts = [], events[0]["timestamp"], {}, {}
    for e in events:
        message = e["message"]
        if e["type"] == "user":
            content = message.get("content")
            if isinstance(content, str):
                pending.append({"role": "user", "content": content})
            for block in content if isinstance(content, list) else []:
                if block.get("type") == "tool_result":
                    pending.append({"role": "tool", "tool_call_id": block["tool_use_id"], "content": text_of(block.get("content"))})
                    use = tool_starts.pop(block["tool_use_id"], None)
                    if use:
                        trace.add(f"tool/{use['id']}", use["name"].removeprefix("mcp__observability__"), "TOOL", use["ts"], e["timestamp"],
                                  {"lmnr.span.input": json.dumps(use["input"]), "lmnr.span.output": text_of(block.get("content"))},
                                  error=text_of(block.get("content")) if block.get("is_error") else None)
                elif block.get("type") == "text":
                    pending.append({"role": "user", "content": block["text"]})
            boundary = e["timestamp"]
            continue
        if message.get("model") in (None, "<synthetic>"):
            continue
        turn = turns.setdefault(message["id"], {"start": boundary, "prompt": pending, "blocks": [], "usage": message.get("usage", {}), "model": message["model"]})
        pending = [] if turn["prompt"] is pending else pending
        turn["end"] = e["timestamp"]
        turn["usage"] = message.get("usage") or turn["usage"]
        for block in message.get("content") or []:
            turn["blocks"].append(block)
            if block.get("type") == "tool_use":
                tool_starts[block["id"]] = {**block, "ts": e["timestamp"]}
    for mid, t in turns.items():
        u = t["usage"]
        one_hour = (u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens", 0)
        write = u.get("cache_creation_input_tokens", 0)
        read = u.get("cache_read_input_tokens", 0)
        cost = (CLAUDE["input"] * u.get("input_tokens", 0) + CLAUDE["read"] * read + CLAUDE["write_5m"] * (write - one_hour)
                + CLAUDE["write_1h"] * one_hour + CLAUDE["output"] * u.get("output_tokens", 0)) / 1e6
        completion = [{"role": "assistant", "content": [
            {"type": "text", "text": b["text"]} if b["type"] == "text"
            else {"type": "tool_call", "name": b["name"], "arguments": b["input"]} if b["type"] == "tool_use"
            else {"type": "text", "text": "[thinking: redacted in Claude Code transcripts]"}
            for b in t["blocks"]]}]
        trace.llm(f"llm/{mid}", t["model"], t["start"], t["end"], t["prompt"], completion,
                  u.get("input_tokens", 0) + read + write, read, write, u.get("output_tokens", 0), cost)
    prompt = next(e["message"]["content"] for e in events if e["type"] == "user" and isinstance(e["message"].get("content"), str))
    return trace, prompt, events[0]["timestamp"], events[-1]["timestamp"], result["cost"], result["mcp_calls"]


def codex_trace(result):
    """Codex rollout: response items, one token_usage_record per model response, and MCP calls made
    from inside Code Mode blocks (nested under the block that ran them)."""
    events = [json.loads(l) for l in next((out / "transcripts" / "codex").glob(f"rollout-*{result['codexSessionId']}.jsonl")).open()]
    trace = Trace(result["case"])
    boundary, prompt, outputs = None, "", {}
    for e in events:
        p = e.get("payload", {})
        item = p.get("item", {}) if p.get("type") == "item_completed" else {}
        if item.get("type") == "UserMessage":
            prompt, boundary = text_of(item["content"]), e["timestamp"]
        if e["type"] == "response_item" and p.get("type") == "custom_tool_call_output":
            outputs[p["call_id"]] = (e["timestamp"], text_of(p.get("output")))
    start_ts = boundary or events[0]["timestamp"]
    exec_spans, inputs, completion = [], [], []
    for e in events:
        p = e.get("payload", {})
        if e["type"] == "response_item":
            if p.get("type") == "message" and p.get("role") == "user":
                inputs.append({"role": "user", "content": text_of(p.get("content"))})
            elif p.get("type") == "custom_tool_call_output":
                inputs.append({"role": "tool", "tool_call_id": p["call_id"], "content": text_of(p.get("output"))})
            elif p.get("type") == "message" and p.get("role") == "assistant":
                completion.append({"type": "text", "text": text_of(p.get("content"))})
            elif p.get("type") == "custom_tool_call":
                completion.append({"type": "tool_call", "name": p["name"], "arguments": p.get("input")})
                end_ts, output = outputs.get(p["call_id"], (e["timestamp"], ""))
                sid = trace.add(f"exec/{p['call_id']}", f"code mode: {p['name']}", "TOOL", e["timestamp"], end_ts,
                                {"lmnr.span.input": p.get("input"), "lmnr.span.output": output},
                                error=output if output.startswith(("Script failed", "Error")) else None)
                exec_spans.append((ns(e["timestamp"]), ns(end_ts), sid))
        if e["type"] == "token_usage_record":
            u = p["usage"]
            i, c, w, o = (u.get(k, 0) for k in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens"))
            cost = ((i - c - w) * CODEX["input"] + c * CODEX["read"] + w * CODEX["write"] + o * CODEX["output"]) / 1e6
            trace.llm(f"llm/{p['response_id']}", config["model"], boundary or start_ts, e["timestamp"],
                      inputs, [{"role": "assistant", "content": completion}], i, c, w, o, cost)
            inputs, completion, boundary = [], [], e["timestamp"]
        item = p.get("item", {}) if p.get("type") == "item_completed" else {}
        if item.get("type") == "McpToolCall":
            started = item.get("started_at_ms") or p.get("started_at_ms")
            ended = item.get("completed_at_ms") or p.get("completed_at_ms")
            start, end = (started, ended) if started and ended else (e["timestamp"], e["timestamp"])
            parent = next((sid for s, f, sid in exec_spans if int(s) <= int(ns(start)) <= int(f)), None)
            result_text = text_of((item.get("result") or {}).get("content")) if isinstance(item.get("result"), dict) else json.dumps(item.get("error") or "")
            failed = item.get("status") != "completed" or (item.get("result") or {}).get("isError")
            trace.add(f"mcp/{item['id']}", item["tool"], "TOOL", start, end,
                      {"lmnr.span.input": json.dumps(item.get("arguments")), "lmnr.span.output": result_text},
                      parent=parent, error=result_text if failed else None)
    return trace, prompt, start_ts, events[-1]["timestamp"], result["costUsd"], result["requestedCalls"]


rows = []
for result in [json.loads(f.read_text()) for f in sorted((out / "runs" if agent == "codex" else out).glob("*-laminar.json"))]:
    case = result["case"]
    trace, prompt, start, end, cost, calls = (codex_trace if agent == "codex" else claude_trace)(result)
    answer = result.get("answer")
    trace.add("root", case, "DEFAULT", start, end, {
        "lmnr.span.input": prompt, "lmnr.span.output": json.dumps(answer) if answer is not None else result.get("final", ""),
        "lmnr.association.properties.tags": [agent, "correct" if result["passed"] else "incorrect"],
        **{f"lmnr.association.properties.metadata.{k}": v for k, v in {
            "run": run, "agent": agent, "model": config["model"], "cli_version": config["cli_version"],
            "question_id": case, "correct": result["passed"], "expected_answer": json.dumps(answer_key[case]),
            "model_spend_usd": round(cost or 0, 6), "mcp_calls": calls, "benchmark": "mcp-trace-query@a59902b",
        }.items()},
    })
    rows.append((case, result["passed"], trace))

if not dry_run:
    key = os.environ["TRACES_LMNR_PROJECT_API_KEY"]
    if key == os.environ.get("LMNR_PROJECT_API_KEY"):
        sys.exit("TRACES_LMNR_PROJECT_API_KEY is the benchmark data project: run traces there would change the answers. Use another project.")
    base = os.environ.get("TRACES_LAMINAR_BASE_URL", "https://api.lmnr.ai").rstrip("/")
    for _, _, trace in rows:
        body = {"resourceSpans": [{"resource": {"attributes": [attr("service.name", "mcp-cost-bench")]},
                                   "scopeSpans": [{"scope": {"name": "mcp-cost-bench"}, "spans": trace.spans}]}]}
        response = requests.post(f"{base}/v1/traces", json=body, timeout=120, headers={"Authorization": "Bearer " + key})
        response.raise_for_status()

index = {case: {"trace_id": str(uuid.UUID(trace.id)), "correct": passed, "spans": len(trace.spans)} for case, passed, trace in rows}
(out / "traces.json").write_text(json.dumps(index, indent=2) + "\n")
print(f"{'dry run: ' if dry_run else ''}{len(rows)} traces, {sum(v['spans'] for v in index.values())} spans -> {out.name}/traces.json")
for case, v in index.items():
    print(f"  {'ok ' if v['correct'] else 'BAD'} {case:42} {v['trace_id']}  ({v['spans']} spans)")
