"""Summarize a run with the upstream scorer and print it next to the published results.

Usage: report.py claude|codex <results dir>. Writes <results dir>/summary.json.
"""
import json
import subprocess
import sys
from pathlib import Path

agent, out = sys.argv[1], Path(sys.argv[2]).resolve()
root = Path(__file__).resolve().parents[1]
vendor = root / "vendor" / "mcp-trace-query"

# Published numbers from the post's chart data (braintrust.dev/blog/optimizing-cost-per-task-in-our-mcp).
PUBLISHED = {
    "codex": {
        "Braintrust": dict(spend=2.34, tokens=3.97, calls=299, mb=4.54, seconds=50.5, correct=20),
        "LangSmith": dict(spend=2.67, tokens=5.10, calls=1505, mb=34.57, seconds=60.3, correct=20),
        "Langfuse": dict(spend=3.04, tokens=6.10, calls=3041, mb=73.21, seconds=62.4, correct=20),
        "Datadog": dict(spend=4.21, tokens=11.96, calls=2649, mb=396.55, seconds=88.4, correct=20),
    },
    "claude": {
        "Braintrust": dict(spend=15.57, tokens=12.13, calls=315, mb=2.53, seconds=93, correct=20),
        "LangSmith": dict(spend=48.15, tokens=54.22, calls=644, mb=4.66, seconds=249, correct=19),
        "Langfuse": dict(spend=77.78, tokens=110.61, calls=1403, mb=7.32, seconds=334, correct=18),
        "Datadog": dict(spend=125.52, tokens=221.42, calls=1615, mb=27.17, seconds=494, correct=18),
    },
}

partial = len(list(out.glob("*-laminar.json")) + list((out / "runs").glob("*-laminar.json"))) < 20
if partial:
    for f in sorted(list(out.glob("*-laminar.json")) + list((out / "runs").glob("*-laminar.json"))):
        d = json.loads(f.read_text())
        cost = d.get("cost", d.get("costUsd")) or 0
        print(f"  {d['case']:40} {'PASS' if d['passed'] else 'FAIL'}  ${cost:.4f}")
    sys.exit(0)

line = subprocess.check_output(
    [str(vendor / ".venv" / "bin" / "python"), "tau2_report.py", agent,
     str(root / "data" / "fixture-4000" / "cohort.json"), str(out), "--sources", "laminar"],
    cwd=vendor, text=True,
).strip().splitlines()[-1]
r = json.loads(line)
ours = dict(spend=r["model_spend_usd"], tokens=r["model_tokens"] / 1e6, calls=r["mcp_calls"],
            mb=r["mcp_response_bytes"] / 1e6, seconds=r["median_seconds"], correct=r["correct"])
audit = json.loads((out / "audit.json").read_text()) if (out / "audit.json").exists() else {}
(out / "summary.json").write_text(json.dumps({"laminar": ours, "upstream": r, "isolation_passed": audit.get("passed")}, indent=2) + "\n")

rows = {"Laminar (this run)": ours, **PUBLISHED[agent]}
print(f"\n{agent}: per correct answer, spend, tokens, MCP calls, data fetched, median runtime, correct")
for name, m in rows.items():
    per = m["spend"] / m["correct"] if m["correct"] else float("nan")
    print(f"  {name:20} ${per:6.3f}  ${m['spend']:7.2f}  {m['tokens']:7.2f}M  {m['calls']:5}  {m['mb']:7.2f} MB  {m['seconds']:6.1f}s  {m['correct']}/20")
print(f"  isolation audit: {'passed' if audit.get('passed') else 'NOT passed'}")
