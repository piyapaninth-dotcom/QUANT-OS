"""Strategy analysis (Milestone 4). Pure and deterministic: no database, network, clock, portfolio or trading.

A strategy turns market data into a research `Signal` (descriptive, LONG only, never an instruction) or a `NoSignal`
with explicit reasons. It cannot size, approve, order or execute: the risk engine stays authoritative (D-002, D-004).
"""
