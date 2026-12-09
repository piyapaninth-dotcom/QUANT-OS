"""Operator command: clear the manual block of a provider (D-020 S7). Audited. PostgreSQL only. No HTTP requests.

    python -m scripts.clear_provider_block --provider binance_spot --operator alice --reason "..." \
        --confirm "CLEAR binance_spot"

The database URL comes from the application settings (DATABASE_URL). There is no force option and no interactive
shortcut; a ban or cooldown that is still active keeps blocking after the block is cleared.
"""
import argparse
import sys

from sqlalchemy import create_engine

from tradeplat.core.config import Settings
from tradeplat.market_data.provider_clearance import (
    ClearanceOutcomeUnknown,
    ClearanceRefused,
    clear_manual_block_audited,
)
from tradeplat.market_data.providers.base import ProviderGateUnavailable


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for flag in ("provider", "operator", "reason", "confirm"):
        p.add_argument(f"--{flag}", required=True)
    a = p.parse_args(argv)
    try:
        engine = create_engine(Settings().database_url)
    except Exception as exc:  # noqa: BLE001  (the message of a bad URL can contain the password: print the type only)
        print(f"failed: could not create the database engine ({type(exc).__name__})", file=sys.stderr)
        return 4
    try:
        audit_id = clear_manual_block_audited(engine, a.provider, a.operator, a.reason, a.confirm)
    except ClearanceRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    except ClearanceOutcomeUnknown as exc:
        print(f"UNKNOWN: {exc}", file=sys.stderr)
        return 3
    except ProviderGateUnavailable as exc:
        print(f"failed: {exc}", file=sys.stderr)
        return 4
    finally:
        engine.dispose()
    print(f"manual block cleared (audit id {audit_id}); any active ban or cooldown still blocks requests")
    return 0


if __name__ == "__main__":
    sys.exit(main())
