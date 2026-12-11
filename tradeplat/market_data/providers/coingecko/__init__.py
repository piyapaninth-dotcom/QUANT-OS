"""CoinGecko-style asset metadata (M2-C6): mapping, models, parser and an OFFLINE adapter. No network, no storage.

The adapter works only with scripted `httpx.MockTransport` replies from a synthetic request contract.

CoinGecko is not an exchange and not a price source: its data is informational research context only. It never feeds
risk, sizing, strategy or execution code. Real access (host, endpoints, provider gate) does not exist yet.
"""
