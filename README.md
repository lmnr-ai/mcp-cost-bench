# MCP cost-per-task benchmark: Laminar

This repo runs the open [MCP cost-per-task benchmark](https://github.com/braintrustdata/mcp-trace-query) against Laminar. Claude Code and Codex each answer 20 analytics questions about 4,000 τ²-bench customer-support traces (133,062 spans), using only Laminar's MCP. Every answer is scored against an exact answer key, and the benchmark measures what the agent spends to get there.

## Results

The runs were made on Laminar production on 2026-12-02 and were isolated from the host machine (see [Isolation](#isolation)). The other platforms' numbers are the ones published with the benchmark on 2026-11-30; they were not re-run.

**Claude Code** 2.1.332, Opus 5.5, `xhigh` effort

| Platform | Correct | Spend per correct answer | Tokens | MCP calls | Data fetched | Median time per question |
|---|---|---|---|---|---|---|
| **Laminar** | **20/20** | **$0.37** | **6.44M** | **347** | **1.13 MB** | **75 s** |
| Braintrust | 20/20 | $0.78 | 12.13M | 315 | 2.53 MB | 93 s |
| LangSmith | 19/20 | $2.53 | 54.22M | 644 | 4.66 MB | 249 s |
| Langfuse | 18/20 | $4.32 | 110.61M | 1,403 | 7.32 MB | 334 s |
| Datadog | 18/20 | $6.97 | 221.42M | 1,615 | 27.17 MB | 494 s |

**Codex** 0.169.1, GPT-6.2 Sol, `xhigh` effort, Code Mode

| Platform | Correct | Spend per correct answer | Tokens | MCP calls | Data fetched | Median time per question |
|---|---|---|---|---|---|---|
| **Laminar** | **19/20** | **$0.13** | **3.47M** | **303** | **3.01 MB** | **74 s** |
| Braintrust | 20/20 | $0.12 | 3.97M | 299 | 4.54 MB | 51 s |
| LangSmith | 20/20 | $0.13 | 5.10M | 1,505 | 34.57 MB | 60 s |
| Langfuse | 20/20 | $0.15 | 6.10M | 3,041 | 73.21 MB | 62 s |
| Datadog | 20/20 | $0.21 | 11.96M | 2,649 | 396.55 MB | 88 s |

How to read these tables:

- **Spend per correct answer** is the model spend for all 20 questions, divided by the number of correct answers. Spend is estimated from token counts at the benchmark scorer's prices.
- **Codex's one wrong answer** is `no-connection-spend`. It counted speed tests run by the customer as well as those run by the support agent.
- **Median time** is mostly the model's own time. Laminar's MCP answered each query in about a second or less.
- **Claude Code's price depends on how it logs in.** These runs use an API key, so Claude Code writes 5-minute cache entries. A subscription login writes 1-hour entries instead, at $8 rather than $5 per million tokens, so the same run costs more.

The full runs are in [`results/claude-2026-12-02`](results/claude-2026-12-02) and [`results/codex-2026-12-02`](results/codex-2026-12-02). Each folder holds:

- the scored answers, one file per question
- the agent transcripts (`transcripts/`)
- the isolation audit (`audit.json`)
- the summary above (`summary.json`)
- the ids of the run's traces in Laminar (`traces.json`)

## Run it yourself

You need:

- macOS or Linux, with git, Python 3.11+, uv, Node 22+, npm, pnpm and tmux
- an Anthropic and/or an OpenAI API key
- an empty Laminar project and its project API key, to hold the benchmark data
- optionally, a second Laminar project to record your runs as traces. It must be a different project, or the run traces would change the benchmark data.

You don't need Claude Code or Codex installed. If you have them, they aren't used: the benchmarked versions are installed into this folder.

```bash
cp .env.example .env         # add your keys
./bench setup                # pinned harness, agent CLIs and data (~600 MB download)
./bench seed                 # load the 4,000 traces into your Laminar project and verify them
./bench run claude --check   # optional: check the CLI, data and MCP connection, with no model calls
./bench run claude           # ~20 min, ~$7-8
./bench run codex            # ~20 min, ~$2-3
```

- Laminar cloud is the default. To use a self-hosted Laminar, set `LAMINAR_BASE_URL` in `.env`.
- Seeding writes 133,062 spans, so the Laminar project's plan needs room for them.
- `--cases id1,id2` runs only some questions.
- If a run is interrupted, `--resume /tmp/mcpbench.XXXXXX` continues it from its temp folder.
- On a laptop, keep the lid open while a run is going: sleep drops the MCP connection.

## How it works

1. **`./bench setup`** prepares everything inside this folder:
   - clones the benchmark harness at its published commit, and adds Laminar as a source with `src/laminar.patch`
   - installs the pinned Claude Code and Codex versions
   - builds the trace data and answer key from the public τ²-bench exports
2. **`./bench seed`** loads that data into your Laminar project, then checks with SQL that the trace and span counts, tokens and cost all match exactly.
3. **`./bench run`** asks each question in a fresh agent session that can only use Laminar's two read tools, `query_laminar_sql` and `get_sql_schema`. The harness scores each answer.
4. After the questions, the run:
   - audits the transcripts for anything from your machine
   - checks that no API key leaked into the results
   - prints a table like the ones above
   - sends the run to Laminar as traces

## Isolation

Each run uses:

- a fresh, empty home folder outside any git repo, so the agent sees none of your settings, skills, plugins, memory, `CLAUDE.md`, `AGENTS.md` or hooks
- API-key login only, so no account email or organization reaches the model
- the pinned CLIs and a cleared environment
- npm's global folder pointed into the sandbox, so a CLI self-update can't touch your machine

The audit (`audit.json`) fails the run if any transcript shows something from the host machine:

- your identity or git status
- skills beyond Codex's built-in ones
- other MCP servers or tools
- paths to your config folders
- a CLI version change mid-run

## Traces

Each question becomes one trace in Laminar, and all of a run's traces are grouped in a session named after the run. A trace holds:

- the prompt and the answer
- whether the answer was correct, and what the expected answer was
- a span for every model call, with its tokens and cost
- a span for every MCP call, with the SQL sent and the rows returned

Failed tool calls show as errored spans. Claude Code transcripts don't keep the model's thinking, so those parts show as redacted.

To send a saved run again, use `./bench traces results/<run>`.

## What's in this repo

```
bench                 the one command: setup, seed, run, traces
src/laminar.patch     adds Laminar as a source to the benchmark harness
src/laminar_seed.ts   loads the trace data into Laminar over OTLP
src/check.py          checks the seeded data; audits a run and scans it for leaked keys
src/report.py         scores a run and prints it next to the published numbers
src/traces.py         turns a run's transcripts into Laminar traces
results/              the runs shown above
```

`./bench setup` creates `vendor/`, `tools/` and `data/`. They aren't checked in.

## Credits and license

The benchmark, its questions, scorer and runners come from [braintrustdata/mcp-trace-query](https://github.com/braintrustdata/mcp-trace-query), © Braintrust Data, Inc., under CC BY-NC-SA 4.0. This adaptation uses the same license (see `LICENSE.md`), and commercial use requires separate permission from Braintrust. The τ²-bench data keeps its own license.
