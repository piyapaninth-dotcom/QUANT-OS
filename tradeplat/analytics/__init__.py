"""Quantitative analytics (Milestone 3). Pure and deterministic: no database, network, exchange, trading or clock.

Candle data enters through `series.build_series`, which needs an explicit `as_of_ms` (the trusted exchange time) and
refuses anything that is not a clean, closed, gap-free series. Indicators return one value per candle, `None` during
warm-up, together with the time each value became knowable. Floats are used here for analysis only, never for money.
"""
