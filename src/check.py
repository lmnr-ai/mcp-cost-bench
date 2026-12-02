"""Integrity checks, so a result can be trusted.

  check.py seed <fixture dir>
      Laminar holds exactly the fixture: trace and span counts, tokens and cost all match.
  check.py run claude|codex <run dir>
      The run was isolated from this machine (writes audit.json), then copies the transcripts out of the
      sandbox HOME into transcripts/ and exits non-zero if any key from .env appears in the results.
"""
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

import requests

HOST_HOME = str(Path.home())
HOST_DIRS = [f"{HOST_HOME}/.claude", f"{HOST_HOME}/.codex", f"{HOST_HOME}/.agents", f"{HOST_HOME}/.config"]
SECRETS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "LMNR_PROJECT_API_KEY", "TRACES_LMNR_PROJECT_API_KEY")


def seed(fixture):
    want = {"traces": 0, "spans": 0, "input_tokens": 0, "output_tokens": 0, "cost": 0.0}
    for line in (fixture / "fixture.jsonl").open():
        trace = json.loads(line)
        want["traces"] += 1
        want["spans"] += 1 + len(trace["children"])
        for child in trace["children"]:
            if usage := child.get("usage"):
                want["input_tokens"] += usage["input"]
                want["output_tokens"] += usage["output"]
                want["cost"] += usage["cost"]
    query = (
        "SELECT uniqExact(trace_id) traces, count() spans, sum(input_tokens) input_tokens, "
        "sum(output_tokens) output_tokens, sum(total_cost) cost FROM spans"
    )
    for _ in range(40):  # ingestion is asynchronous
        response = requests.post(
            os.environ.get("LAMINAR_BASE_URL", "https://api.lmnr.ai").rstrip("/") + "/v1/sql/query",
            headers={"Authorization": "Bearer " + os.environ["LMNR_PROJECT_API_KEY"]},
            json={"query": query},
            timeout=60,
        )
        response.raise_for_status()
        got = response.json()["data"][0]
        if got["spans"] >= want["spans"]:
            break
        print(f"waiting for ingestion: {got['spans']}/{want['spans']} spans", flush=True)
        time.sleep(15)
    ok = True
    for key, value in want.items():
        match = abs(got[key] - value) < 1e-6 if key == "cost" else got[key] == value
        ok &= match
        print(f"{'ok  ' if match else 'DIFF'} {key}: laminar={got[key]} fixture={round(value, 6)}")
    if not ok:
        sys.exit("Seeded data does not match the fixture. Use an empty project.")


def audit(agent, out):
    """Scan every agent transcript for anything from the host machine. Returns {check: (ok, detail)}."""
    home = out / "home"
    checks = {}
    if agent == "claude":
        pinned = json.loads((out / "benchmark.json").read_text())["configuration"]["cli_version"].split()[0]
        allowed_tools = {"mcp__observability__query_laminar_sql", "mcp__observability__get_sql_schema", "ToolSearch"}
        sessions = [json.loads(f.read_text())["session"] for f in [*out.glob("*-laminar.json"), *(out / "warmups").glob("*.json")]]
        tools, servers, identity, versions = set(), set(), [], set()
        host_refs = skill_refs = claude_md = 0
        for session in sessions:
            text = next((home / ".claude" / "projects").glob(f"*/{session}.jsonl")).read_text()
            host_refs += sum(text.count(d) for d in HOST_DIRS)
            skill_refs += len(re.findall(r"skills are available|\"name\":\s*\"Skill\"", text))
            claude_md += len(re.findall(r"Contents of [^\"]*CLAUDE\.md", text))
            for line in text.splitlines():
                event = json.loads(line)
                if event.get("version"):
                    versions.add(event["version"])
                attachment = event.get("attachment") or {}
                if attachment.get("type") == "credential_org":
                    identity.append("credential_org")
                if attachment.get("type") == "session_context":
                    identity += [k for k, v in (attachment.get("context") or {}).items() if v]
                if attachment.get("type") == "mcp_instructions_delta":
                    servers.update(attachment.get("addedNames", []))
                if event.get("type") == "assistant":
                    tools.update(b["name"] for b in event["message"].get("content") or [] if b.get("type") == "tool_use")
        memory = list((home / ".claude" / "projects").glob("*/memory/*"))
        checks["sessions found"] = (sessions, f"{len(sessions)} sessions")
        checks["pinned CLI version throughout"] = (versions == {pinned}, sorted(versions))
        checks["only benchmark tools used"] = (tools <= allowed_tools, sorted(tools))
        checks["only the Laminar MCP server connected"] = (servers <= {"observability"}, sorted(servers))
        checks["no host context (email, org, git status)"] = (not identity, sorted(set(identity)))
        checks["no skills listed or loaded"] = (skill_refs == 0, skill_refs)
        checks["no CLAUDE.md loaded"] = (claude_md == 0, claude_md)
        checks["no memory files"] = (not memory, [str(p) for p in memory])
        checks["no host config paths referenced"] = (host_refs == 0, host_refs)
    else:
        rollouts = list((home / ".codex" / "sessions").rglob("rollout-*.jsonl"))
        text = "\n".join(p.read_text() for p in rollouts)
        runs = [json.loads(f.read_text()) for f in (out / "runs").glob("*-laminar.json")]
        auth = json.loads((home / ".codex" / "auth.json").read_text())
        # Codex installs its own bundled skills into a fresh CODEX_HOME (skills/.system); anything else came from the host.
        bundled = {p.name for p in (home / ".codex" / "skills" / ".system").iterdir() if p.is_dir()}
        listed = set(re.findall(r"- ([\w:-]+): [^\n]*?\(file: [^)]*SKILL\.md\)", text.replace("\\n", "\n")))
        out_of_scope = [r["case"] for r in runs if r["outOfScope"]]
        checks["sessions found"] = (rollouts, f"{len(rollouts)} rollouts, {len(runs)} questions")
        checks["API-key auth, no ChatGPT account"] = (auth.get("auth_mode") == "apikey" and not auth.get("tokens"), auth.get("auth_mode"))
        checks["only Codex's bundled skills listed"] = (listed <= bundled, sorted(listed - bundled) or sorted(listed))
        checks["no AGENTS.md instructions"] = ("AGENTS.md instructions" not in text, "")
        checks["only benchmark tools used"] = (not out_of_scope, out_of_scope)
        checks["no host config paths referenced"] = (not any(d in text for d in HOST_DIRS), sum(text.count(d) for d in HOST_DIRS))
    return {name: (bool(ok), detail) for name, (ok, detail) in checks.items()}


def collect(out):
    """Copy transcripts out of the sandbox HOME, then scan everything publishable for secrets."""
    for pattern, sub in [(".claude/projects/*/*.jsonl", "claude"), (".codex/sessions/**/rollout-*.jsonl", "codex")]:
        for f in (out / "home").glob(pattern):
            (out / "transcripts" / sub).mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, out / "transcripts" / sub / f.name)
    secrets = {name: os.environ[name] for name in SECRETS if os.environ.get(name)}
    leaks, host_paths = [], 0
    for f in out.rglob("*"):
        rel = f.relative_to(out)
        if not f.is_file() or rel.parts[0] in ("home", "agent-workdir"):  # never published (see .gitignore)
            continue
        text = f.read_text(errors="ignore")
        leaks += [f"{name} in {rel}" for name, value in secrets.items() if value in text]
        host_paths += text.count(HOST_HOME)
    print(f"transcripts: {len(list((out / 'transcripts').rglob('*.jsonl')))} files, host home path mentions: {host_paths}")
    if leaks:
        sys.exit("SECRETS FOUND:\n  " + "\n  ".join(leaks))
    print("secret scan: clean")


if __name__ == "__main__":
    if sys.argv[1:2] == ["seed"]:
        seed(Path(sys.argv[2]))
    else:
        agent, out = sys.argv[2], Path(sys.argv[3])
        checks = audit(agent, out)
        passed = all(ok for ok, _ in checks.values())
        (out / "audit.json").write_text(json.dumps(
            {"passed": passed, "checks": {k: {"ok": ok, "detail": d} for k, (ok, d) in checks.items()}},
            indent=2, default=str) + "\n")
        for name, (ok, detail) in checks.items():
            print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail if not ok or name == 'sessions found' else ''}")
        print("ISOLATION", "PASSED" if passed else "FAILED")
        collect(out)
