"""Maintenance commands for market-data issues:  python -m tradeplat.market_data --help

    issues list [--status open|resolved|all] [--limit N]
    issues show ID
    resolve ID (--keep-stored | --use-proposed N) --reason "why" [--confirm-issue-id ID]

The audit identity is always `local-operator` (D-012): there is deliberately no option to name someone else.
Like the API, this refuses to run on a database that has not been migrated (`alembic upgrade head`).
"""
import argparse
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, TextIO

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from tradeplat.core.config import Settings
from tradeplat.db import MarketDataIssue, as_utc, make_sessionmaker
from tradeplat.market_data.corrections import keep_stored, replace_with_proposed

EXIT_OK, EXIT_REFUSED, EXIT_DATABASE = 0, 2, 3


def _when(open_time_ms: int | None) -> str:
    return "-" if open_time_ms is None else datetime.fromtimestamp(open_time_ms / 1000, UTC).isoformat()


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m tradeplat.market_data", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    issues = sub.add_parser("issues", help="investigate recorded issues (read-only)").add_subparsers(
        dest="action", required=True)
    lst = issues.add_parser("list")
    lst.add_argument("--status", choices=["open", "resolved", "all"], default="open")
    lst.add_argument("--limit", type=int, default=50)
    issues.add_parser("show").add_argument("issue_id", type=int)
    res = sub.add_parser("resolve", help="close an issue; optionally replace the stored candle (audited)")
    res.add_argument("issue_id", type=int)
    choice = res.add_mutually_exclusive_group(required=True)
    choice.add_argument("--keep-stored", action="store_true", help="leave the stored candle as it is")
    choice.add_argument("--use-proposed", type=int, metavar="N", help="replace it with proposed version N (see `show`)")
    res.add_argument("--reason", required=True, help="why this decision is right (at least 3 real words)")
    res.add_argument("--confirm-issue-id", type=int, help="repeat the issue id: required when replacing a candle")
    return p


def _line(i: MarketDataIssue) -> str:
    return (f"#{i.id:<5} {i.status:<8} {i.kind:<34} {i.exchange}/{i.symbol}/{i.timeframe or '-'} "
            f"{_when(i.open_time_ms)}  x{i.occurrences}")


def _show(i: MarketDataIssue, out: TextIO) -> None:
    print(_line(i), file=out)
    print(f"  {i.detail}", file=out)
    first, last = as_utc(i.first_seen_at).isoformat(), as_utc(i.last_seen_at).isoformat()
    print(f"  first seen {first}, last seen {last}", file=out)
    stored: dict[str, Any] = i.stored_values or {}
    if stored:
        print("  STORED (original, kept permanently):", file=out)
        for key, value in stored.items():
            print(f"    {key}: {value}", file=out)
    for n, proposed in enumerate(i.proposed_values or []):
        print(f"  PROPOSED [{n}]:", file=out)
        for key, value in proposed.items():
            changed = f"   <- stored: {stored[key]}" if stored and key in stored and stored[key] != value else ""
            print(f"    {key}: {value}{changed}", file=out)
    if i.status == "RESOLVED":
        print(f"  RESOLVED as {i.resolution} by {i.resolved_by}: {i.resolution_reason}", file=out)


def main(
    argv: Sequence[str] | None = None, *, sessions: sessionmaker[Session] | None = None,
    out: TextIO | None = None, err: TextIO | None = None,
) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    args = _parser().parse_args(argv)
    try:
        sessions = sessions or make_sessionmaker(Settings().database_url)
    except RuntimeError as exc:  # the schema is not at the latest migration
        print(f"database not ready: {exc}", file=err)
        return EXIT_DATABASE
    try:
        with sessions() as s, s.begin():  # one transaction: any refusal below rolls everything back
            if args.command == "issues" and args.action == "list":
                query = select(MarketDataIssue).order_by(MarketDataIssue.id.desc()).limit(args.limit)
                if args.status != "all":
                    query = query.where(MarketDataIssue.status == args.status.upper())
                rows = list(s.scalars(query))
                print("\n".join(_line(i) for i in rows) if rows else "no issues", file=out)
            elif args.command == "issues":
                issue = s.get(MarketDataIssue, args.issue_id)
                if issue is None:
                    raise ValueError(f"issue {args.issue_id} does not exist")
                _show(issue, out)
            elif args.keep_stored:
                keep_stored(s, args.issue_id, args.reason)
                print(f"issue {args.issue_id} closed; the stored candle was kept", file=out)
            else:
                if args.confirm_issue_id != args.issue_id:
                    raise ValueError("replacing a stored candle needs --confirm-issue-id with the same issue id")
                result = replace_with_proposed(s, args.issue_id, args.use_proposed, args.reason)
                print(f"issue {args.issue_id} closed; candle replaced, now revision {result.new_revision}", file=out)
    except ValueError as exc:
        print(f"refused: {exc}", file=err)
        return EXIT_REFUSED
    return EXIT_OK
