"""RETIRED (D-020). The manual Binance probe is disabled: it exits at once and builds no transport.

A transport that can reach the network is refused until the PostgreSQL request gate exists (D-020, S6). The
probe's code was removed rather than left unreachable; it stays in Git history and its one recorded run is in
docs/DECISIONS.md (D-016). A new probe needs an enforced gate first.
"""
import sys

MESSAGE = ("binance_probe is retired: real-network transports are disabled until the PostgreSQL request gate exists "
           "(D-020). No request was made.")


def main(argv: list[str] | None = None) -> int:
    print(MESSAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
