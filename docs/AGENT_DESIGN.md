# Agent design (runtime agents, Phase 4)

> **Partly superseded (2026-12-07, docs/DECISIONS.md D-004).** In QUANT OS the AI layer is a research copilot: deterministic strategies produce signals, the risk engine approves or rejects, AI only explains and summarizes. An AI "orchestrator" producing trade proposals is no longer the plan. The prompt-injection policy below still applies.

Runtime agents are scheduled Python tasks in the worker process. Claude Code development subagents have nothing to do with them.

## Common contract

Every agent implements:

```python
class Agent(Protocol):
    name: str
    timeout_s: float
    async def run(self, ctx: AgentContext) -> AgentReport: ...
```

`AgentReport` (see `tradeplat/core/schemas.py`) carries: agent name, version, generated_at, data_timestamps, conclusion (`bullish|bearish|neutral|abstain`), confidence 0–1, evidence list with `source` + `url`, errors. The runner enforces timeout, logs duration, stores the report, and turns exceptions into an `abstain` report. A missing or stale report counts as **abstain**, never as agreement.

LLM output is parsed into the schema; a parse failure is an abstain plus an error, never a retry loop that "fixes" content.

## Agents

| # | Agent | Trigger | Inputs | LLM? |
|---|---|---|---|---|
| 1 | Orchestrator | new candle close per strategy timeframe | all reports | yes (summary), weighting is deterministic |
| 2 | News | every 5 min | news providers | yes (extraction/classification) |
| 3 | Technical | candle close | candles | no: indicators are code; LLM optional for narrative |
| 4 | Volume/order flow | candle close | candles, aggTrades, depth | no |
| 5 | Derivatives/sentiment | 15 min | funding, OI, long/short | no + optional LLM |
| 6 | Macro | hourly + calendar | official calendars | yes (extraction) |
| 7 | Strategy research | on demand | backtest results | yes (proposals only) |
| 8 | Skeptic | every proposal | proposal + raw data | yes, separate prompt, no access to strategy agent's reasoning text |
| 9 | Risk manager | every proposal | proposal, portfolio | narrative only; enforcement is `trading/risk.py` |
| 10 | Trade monitor | 1 min + WS events | positions | no (protective exits are exchange-side orders) |
| 11 | Self-improvement | trade close | journal | yes, output = proposals stored for human review |

## Decision weighting

- Weight = calibrated historical accuracy × freshness factor × independence factor.
- Independence: evidence items share a `source_id`; two agents citing the same article count once.
- No majority vote. A proposal needs: a strategy signal (deterministic) + no unresolved skeptic `reject` + risk engine approval.

## Prompt-injection policy

External text (news, web) goes into the prompt inside a delimited data block with an instruction that it is data. Agents have **no tools** that act (no shell, no HTTP to arbitrary URLs, no exchange). Worst case of a successful injection is a wrong report, which still has to pass the skeptic and the deterministic risk engine.
