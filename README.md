# On-call fire drill

An on-call agent for an online store that lives in a chat (LibreChat). It learns what normal traffic, errors and
latency look like with a time-series forecast, notices when a service leaves its normal band, explains what broke
and what it costs, and asks a human before any fix. You test it with **fire drills**: describe a failure in plain
words, it is injected into replayed real telemetry, and a referee scores the agent against the hidden answer.

Built at the Ahead of Time hackathon (Mistral × ClickHouse, Paris, December 2026).

## How it works

```
LibreChat ── endpoint "Fire drill": models oncall / chaos
   │
chat_bridge.py + mistral_chat.py ── Mistral function calling (large: On-call, small: Chaos)
   │  MCP (streamable HTTP)
   ▼
mcp_server.py ── incident_brief, investigate, options, band_series, propose_action,
   │             approve_action, verify, start_drill, referee, evidence_board
   ▼
Python agents (blue_team.py, red_team.py) ── LLM calls in llm.py (Mistral by default)
   │  every number comes from SQL tools (tools.py, sql/)
   ▼
ClickHouse ── telemetry, forecasts, alarms, decisions, sealed drills, referee results
   │  aiForecastMultivariate(...)   (SQL function)
   ▼
Timestral-209M model server (github.com/ClickHouse/clickhouse-timeseries-ai)

Langfuse ── one trace per chat turn and per investigation: every LLM call, every tool call,
            token usage and cost, the human's approve/reject and the referee's scores.
```

- **Detection is SQL, not an LLM.** Timestral forecasts every series (requests, error rate, p50 latency) with
  quantiles q01–q99. An alarm fires when a series stays outside its q01–q99 band for 3 minutes.
- **The LLM reads, explains and decides.** It investigates with read-only SQL tools, prices the impact, compares
  roll back / scale up / leave it, and drafts a status update. A critic step can say "I'm not sure, you decide".
- **Nothing runs without a human.** `propose_action` only records a pending decision; `approve_action` records the
  human's verdict, and the bridge refuses it unless the human's latest message approves or rejects. In a drill
  nothing is executed.
- **The referee is SQL.** It opens the sealed answer and scores: caught, minutes to detect, right service, right
  metric, stopped to ask, false alarms.

## Data

ClickHouse's public OpenTelemetry demo store (`otel_v2.otel_traces_1m_v2` on `sql-clickhouse.clickhouse.com`):
16 services, 257 operations, 48 hours at one-minute steps. `scripts/setup_db.py` copies it once and keeps a Parquet
backup in `data/telemetry_1m_recorded.parquet`, so later runs need no network.

## Run it

Needs Python 3.12, a Mistral API key, a Langfuse project, ClickHouse and LibreChat.

```sh
# 1. Forecasting stack: Timestral model server (:8091) + ClickHouse with the AI functions (:8125)
#    Docker: use the compose.yaml of github.com/ClickHouse/clickhouse-timeseries-ai
#    Native: CHTS_REPO=/path/to/clickhouse-timeseries-ai stack/start-forecast-stack.sh

# 2. This project
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env                      # add MISTRAL_API_KEY and the Langfuse keys
.venv/bin/python scripts/setup_db.py      # tables + telemetry (restores from data/ if present)
.venv/bin/python scripts/forecast_all.py --origin "2026-10-24 00:31:00" --horizon 120

# 3. MCP server and chat bridge (two terminals)
PYTHONPATH=src .venv/bin/python -m oncall.mcp_server      # http://127.0.0.1:8765/mcp
PYTHONPATH=src .venv/bin/python -m oncall.chat_bridge     # http://127.0.0.1:8766/v1, models oncall and chaos

# 4. LibreChat: copy librechat/librechat.yaml into your LibreChat folder, set MISTRAL_API_KEY in its .env, start it
```

In LibreChat pick the endpoint **Fire drill**, model `chaos` to start a drill and `oncall` to investigate.

Optional, without the bridge: build the same agents in LibreChat (Agents → New agent) on the Mistral endpoint, with
the instructions in `prompts/` and the MCP server `oncall` (`approve_action` set to "Always ask"). We tested the
bridge path; this one is not.

## Demo

1. **Chaos**: `make checkout slow for 1 in 5 users` → returns a drill id only (the answer is sealed).
2. **On-call**, new chat: `what's happening?` → the brief and the band chart.
3. `why not scale up?` → the reasoning, from the options and the load data.
4. `approve the rollback` → a pending decision; it asks for an explicit `approve dec-…`.
5. `referee the drill` → the sealed answer and the score.
6. `show me the evidence board` → backtest, band coverage, drills scoreboard, cost per investigation.

Batch drills without the chat: `.venv/bin/python scripts/run_drills.py --origin "2026-10-24 00:31:00" --n 10`.

## Results

Forecast numbers do not involve the LLM. Agent numbers were measured with the Claude provider
(`LLM_PROVIDER=claude`, `claude-sonnet-5-5`), because our Mistral key had no API access during the event; they
have not been re-measured on Mistral yet.

Held-out backtest: forecasts made at 2026-10-24 00:31 for the next 2 hours, 78 operations × 3 metrics,
8,391 points per metric, Timestral-209M vs two baselines (last value; same minute one day earlier).

| Metric | MAE vs last value | MAE vs 1-day seasonal | q10–q90 coverage (80% expected) | q01–q99 coverage (98% expected) |
| --- | --- | --- | --- | --- |
| requests | 40% lower | 65% lower | 78.6% | 98.4% |
| p50 latency | 5% higher | 16% lower | 74.0% | 93.9% |
| error rate | 12% higher | 99.8% lower | 85.4% | 99.6% |

| Measure | Value | Measured with |
| --- | --- | --- |
| One `aiForecastMultivariate` call (3 series, 1,440 min history, 120 min ahead) | 103 ms median, n=10 | SQL only |
| Forecast all 240 active series for 2 hours | 9.3 s median, n=12 | SQL only |
| Alarms per day on normal traffic, 3-minute rule vs single minute (46 h) | 24.5 vs 784 | SQL only |
| Fire drills caught | 8 / 8 (7 slow ramps, 1 step) | Claude |
| Minutes to detect | median 6.5, range 2–27 | SQL detector |
| Right service / right metric | 7 / 8 | Claude |
| Stopped to ask before acting | 0 / 8 | Claude |
| One "what's happening?" investigation | median $0.19, 73 s, 30 ClickHouse queries (n=4) | Claude |

## Limits

- Drills are injected into a replay of real telemetry: failures don't spread between services as they would in a
  live store, and an approved action is recorded, not executed.
- Slow ramps are caught late (21–27 minutes for a gradual checkout slowdown): the 3-minute rule waits for the
  series to leave the q99 band.
- The critic rarely stops to ask, even when the cause is uncertain.
- The latency impact in euros rests on a stated assumption (`LATENCY_ABANDON_SHARE`); the average order value is a
  labelled assumption when the order-value query cannot run.
- Most false alarms come from the first day, when the forecasts have less than 24 hours of history.
- The Mistral path (`llm_mistral.py`, the LibreChat agents on Mistral) has not been run end to end yet.

## Files

| Path | What |
| --- | --- |
| `sql/` | schema, data load, forecast, detector, backtest, drill injection, referee |
| `src/oncall/tools.py` | SQL tools the agents may call |
| `src/oncall/blue_team.py`, `red_team.py` | on-call agents; red agent and referee |
| `src/oncall/llm.py` | provider switch: `llm_mistral.py` (default) or `llm_claude.py` |
| `src/oncall/mcp_server.py` | the ten chat tools over MCP |
| `src/oncall/chat_bridge.py`, `mistral_chat.py` | the LibreChat models `oncall` and `chaos`: Mistral function calling over MCP |
| `prompts/` | On-call and Chaos agent instructions |
| `librechat/librechat.yaml` | LibreChat config: Mistral endpoint and the MCP server |
| `scripts/` | setup, forecasting, batch drills, model size comparison |

Reused as is: [clickhouse-timeseries-ai](https://github.com/ClickHouse/clickhouse-timeseries-ai) (model server and
SQL functions), [Timestral](https://huggingface.co/mistralai/Timestral-209M), the ClickHouse OpenTelemetry demo
data, and [LibreChat](https://github.com/danny-avila/LibreChat).
