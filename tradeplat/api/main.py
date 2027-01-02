"""HTTP API. Run: uvicorn tradeplat.api.main:app --host 127.0.0.1 --no-proxy-headers (after `alembic upgrade head`)."""
import argparse
import hmac
import logging
import math
import os
import re
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import Engine, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from tradeplat.ai.research import Report, ReportRejected, load_context, provider_for, research
from tradeplat.analytics.errors import AnalyticsError
from tradeplat.backtest.dataset import DatasetError
from tradeplat.backtest.web import run as run_strategy_test
from tradeplat.core.config import Settings, load_risk_config
from tradeplat.core.identity import LOCAL_OPERATOR, UNAUTHENTICATED
from tradeplat.core.logging import setup_logging
from tradeplat.core.timeframes import Timeframe
from tradeplat.db import (
    PaperJournalHeadRow,
    SystemState,
    audit,
    db_ok,
    get_state,
    make_sessionmaker,
    recent_audit,
    utcnow,
)
from tradeplat.market_data.candle_api import (
    DEFAULT_LIMIT,
    CandleApiCode,
    CandleApiError,
    CandlePage,
    parse_query,
    read_candle_page,
)
from tradeplat.market_data.clock_file import ClockFileTime
from tradeplat.market_data.health import TrustedTimeProvider, market_data_health, no_trusted_time, unchecked
from tradeplat.market_data.markets_api import MarketsPage, parse_markets_query, read_markets_page
from tradeplat.paper.cli import Refused, place_buy, place_sell
from tradeplat.paper.history import correlation_view, drawdown_view
from tradeplat.paper.journal import JournalError
from tradeplat.paper.journal_sql import SqlJournal
from tradeplat.paper.paper_config import PaperConfig, load_paper_config
from tradeplat.paper.portfolio import portfolio_view, risk_view
from tradeplat.paper.readmodel import UntrustedJournal, orders_view, reconciliation, trades_view
from tradeplat.paper.recovery import operator_allowlist

log = logging.getLogger("api")
STATIC = Path(__file__).parent / "static"  # the web pages and their one library
# The only names this localhost app answers to. Without the check, a website whose name is re-pointed at 127.0.0.1
# (DNS rebinding) could use the routes that need no token.
LOCAL_HOSTS = ["localhost", "127.0.0.1", "[::1]"]
# The pages load and call only this app, and no other site may frame them. Their scripts and styles are inline.
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                               "style-src 'self' 'unsafe-inline'; "
                               "img-src 'self' data:; object-src 'none'; base-uri 'none'; form-action 'self'; "
                               "frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

# After this many wrong operator tokens within the window, protected routes answer 429, right token or not.
MAX_WRONG_TOKENS, WRONG_TOKEN_WINDOW_S = 10, 60.0
PAID_REPORTS_PER_DAY = 20

# A plain number in text: no sign, exponent or float. Zero is refused by the buy itself.
AMOUNT = r"^[0-9]{1,12}(\.[0-9]{1,10})?$"

# The largest body any route takes is a kill-switch reason of 500 characters: under 7 KB even fully escaped.
MAX_BODY_BYTES = 16_384

# Audit identities are decided by the server, never taken from the request (D-012). Defined in core/identity.py.


def _operator_secret(request: Request) -> str:
    token = request.app.state.settings.operator_token
    return token.get_secret_value().strip() if token else ""


def _token_matches(secret: str, authorization: str) -> bool:
    scheme, _, given = authorization.partition(" ")
    return bool(secret) and scheme.lower() == "bearer" and hmac.compare_digest(given.strip().encode(), secret.encode())


def _number(raw: str | None) -> int | str | None:
    """Query values arrive as text. Plain digits become int; anything else stays text so parse_query refuses it."""
    return int(raw) if raw is not None and re.fullmatch(r"[0-9]{1,20}", raw) else raw


def _api_error(e: CandleApiError) -> JSONResponse:
    """Stable body for the read-only market-data routes: 503 if the database is unreadable or untrusted, else 400."""
    status = 503 if e.code in (CandleApiCode.DATABASE_UNAVAILABLE, CandleApiCode.READ_INVARIANT_VIOLATED) else 400
    return JSONResponse({"error": e.code.value, "detail": e.detail}, status_code=status)


class BodyLimit:
    """Refuse a larger body while it arrives, with or without a Content-Length, before anything parses or echoes it."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        body, more = bytearray(), True
        while more:
            message = await receive()
            if message["type"] != "http.request":  # the caller left: do not act on half a request
                return
            body += message.get("body", b"")
            more = message.get("more_body", False)
            if len(body) > MAX_BODY_BYTES:
                await JSONResponse({"detail": "request body too large"}, status_code=413)(scope, receive, send)
                return
        unread: list[Message] = [{"type": "http.request", "body": bytes(body), "more_body": False}]

        async def replay() -> Message:
            return unread.pop() if unread else await receive()

        await self.app(scope, replay, send)


def create_app(settings: Settings | None = None, trusted_time: TrustedTimeProvider = no_trusted_time) -> FastAPI:
    """`trusted_time` is the ONLY source of exchange time for /health freshness; the default supplies none (UNKNOWN)."""
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        setup_logging(settings.log_level)
        app.state.settings = settings
        app.state.risk = load_risk_config(settings.risk_config_path)
        app.state.sessions = make_sessionmaker(settings.database_url)
        try:
            app.state.paper = load_paper_config(settings.paper_config_path)
        except (OSError, ValueError) as e:  # the rest of the API still starts; money endpoints answer 503
            app.state.paper = None
            log.error("paper config unusable: %s", type(e).__name__)
        log.info("started mode=%s risk_config=%s", settings.trading_mode, app.state.risk.sha256[:12])
        yield

    # no /docs or /redoc: they run scripts from a CDN on this app's origin, where the operator password is typed
    app = FastAPI(title="tradeplat", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    app.add_middleware(BodyLimit)  # added first so it is innermost: the refusals and headers below still apply

    @app.middleware("http")
    async def same_origin_writes(request: Request, call_next: Callable[[Request], Any]) -> Response:
        # A browser names the page that sent a write; another website must not stop trading (D-048). Tools send none.
        origin = request.headers.get("origin")
        own = f"{request.url.scheme}://{request.headers.get('host')}"
        if request.method not in ("GET", "HEAD") and origin is not None and origin != own:
            return JSONResponse({"detail": "cross-origin request refused"}, status_code=403)
        response: Response = await call_next(request)
        return response

    test_host = ["testserver"] if settings.app_env == "test" else []  # the name FastAPI's test client sends
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOCAL_HOSTS + test_host, www_redirect=False)

    # added last so it is outermost: refusals by the two checks above carry the headers too
    @app.middleware("http")
    async def security_headers(request: Request, call_next: Callable[[Request], Any]) -> Response:
        response: Response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        return response

    @app.exception_handler(Exception)  # a crash is answered outside every middleware, so it sets them itself
    def crashed(_: Request, __: Exception) -> Response:
        return PlainTextResponse("Internal Server Error", status_code=500, headers=SECURITY_HEADERS)

    @app.get("/", include_in_schema=False)
    def chart_page() -> FileResponse:
        # no-cache: without it a browser can keep showing the page from before an update
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/portfolio", include_in_schema=False)
    def portfolio_page() -> FileResponse:  # holds no data itself: the page asks for it with the operator token
        return FileResponse(STATIC / "portfolio.html", headers={"Cache-Control": "no-cache"})

    @app.get("/markets", include_in_schema=False)
    def markets_page() -> FileResponse:
        return FileResponse(STATIC / "markets.html", headers={"Cache-Control": "no-cache"})

    @app.get("/research", include_in_schema=False)
    def research_page() -> FileResponse:
        return FileResponse(STATIC / "research.html", headers={"Cache-Control": "no-cache"})

    @app.get("/overview", include_in_schema=False)
    def overview_page() -> FileResponse:  # like the portfolio page: account numbers need the operator token
        return FileResponse(STATIC / "overview.html", headers={"Cache-Control": "no-cache"})

    @app.get("/settings", include_in_schema=False)
    def settings_page() -> FileResponse:
        return FileResponse(STATIC / "settings.html", headers={"Cache-Control": "no-cache"})

    @app.get("/lab", include_in_schema=False)
    def lab_page() -> FileResponse:
        return FileResponse(STATIC / "lab.html", headers={"Cache-Control": "no-cache"})

    @app.get("/risk", include_in_schema=False)
    def risk_page() -> FileResponse:  # like the portfolio page: no data in the file itself
        return FileResponse(STATIC / "risk.html", headers={"Cache-Control": "no-cache"})

    @app.exception_handler(UntrustedJournal)
    def untrusted_journal(_: Request, exc: UntrustedJournal) -> JSONResponse:
        log.error("paper journal refused: %s", exc.problems)
        return JSONResponse({"detail": {"error": str(exc), "problems": exc.problems}}, status_code=409)

    def session(request: Request) -> Iterator[Session]:
        with request.app.state.sessions() as s, s.begin():
            yield s

    # scope="function": commit BEFORE the answer is sent, or a failed save would still be reported as done
    db = Depends(session, scope="function")

    # shortcut: counted in this process only and reset by a restart; share the count if more than one process serves
    wrong_tokens: deque[float] = deque()
    wrong_tokens_lock = threading.Lock()  # routes run in threads: parallel guesses must not slip past the count

    def operator(request: Request, authorization: str = Header(default="")) -> str:
        secret = _operator_secret(request)
        # A blank `OPERATOR_TOKEN=` in .env parses as "", which would match a missing header: refuse instead.
        if not secret:
            raise HTTPException(503, "OPERATOR_TOKEN not configured")
        with wrong_tokens_lock:
            now = time.monotonic()
            while wrong_tokens and now - wrong_tokens[0] >= WRONG_TOKEN_WINDOW_S:
                wrong_tokens.popleft()
            if len(wrong_tokens) >= MAX_WRONG_TOKENS:
                wait = str(math.ceil(wrong_tokens[0] + WRONG_TOKEN_WINDOW_S - now))
                raise HTTPException(429, "too many wrong operator tokens", headers={"Retry-After": wait})
            if not _token_matches(secret, authorization):
                if authorization:  # a request that offers nothing guesses nothing
                    wrong_tokens.append(now)
                    if len(wrong_tokens) == MAX_WRONG_TOKENS:
                        log.warning("too many wrong operator tokens: protected routes paused")
                raise HTTPException(401, "invalid operator token")
        return LOCAL_OPERATOR

    @app.get("/health")
    def health(request: Request, s: Session = db) -> dict[str, Any]:
        ok = db_ok(s)
        st = get_state(s) if ok else None
        engine = s.get_bind()
        market_data = (market_data_health(engine, trusted_time) if ok and isinstance(engine, Engine)
                       else unchecked("DATABASE_UNAVAILABLE"))
        return {
            "status": "ok" if ok else "degraded",
            "db": ok,
            "mode": request.app.state.settings.trading_mode,
            "live_trading_enabled": False,  # no live execution path exists (D-002)
            "kill_switch": st.kill_switch if st else None,
            "risk_config_sha256": request.app.state.risk.sha256,
            "time": utcnow().isoformat(),
            "market_data": market_data,  # additive and read-only: it never changes "status" or the HTTP code
        }

    @app.get("/api/v1/candles", response_model=CandlePage)
    def candles(exchange: str | None = None, symbol: str | None = None, timeframe: str | None = None,
                start_ms: str | None = None, end_ms: str | None = None, limit: str | None = None,
                after: str | None = None, s: Session = db) -> Any:
        """Stored candles only, read-only; no provider is ever called. All validation is parse_query's."""
        try:
            query = parse_query(exchange=exchange, symbol=symbol, timeframe=timeframe, start_ms=_number(start_ms),
                                end_ms=_number(end_ms), limit=DEFAULT_LIMIT if limit is None else _number(limit),
                                after=_number(after))
            engine = s.get_bind()
            if not isinstance(engine, Engine):
                raise CandleApiError(CandleApiCode.DATABASE_UNAVAILABLE, "the database could not be read")
            return read_candle_page(engine, query)
        except CandleApiError as e:
            return _api_error(e)

    @app.get("/api/v1/markets", response_model=MarketsPage)
    def markets(limit: str | None = None, after: str | None = None, s: Session = db) -> Any:
        """Markets with stored candles or sync state, read-only; rules and tickers are null until they are stored."""
        try:
            query = parse_markets_query(limit=_number(limit), after=after)
            engine = s.get_bind()
            if not isinstance(engine, Engine):
                raise CandleApiError(CandleApiCode.DATABASE_UNAVAILABLE, "the database could not be read")
            return read_markets_page(engine, query)
        except CandleApiError as e:
            return _api_error(e)

    # shortcut: counted in this process only and reset by a restart; store the count if that ever matters
    paid_reports: deque[float] = deque()
    paid_reports_lock = threading.Lock()

    @app.get("/api/v1/ai/report", response_model=Report)
    def ai_report(request: Request, symbol: str | None = None, timeframe: str | None = None,
                  facts_only: bool = False, authorization: str = Header(default=""), s: Session = db) -> Any:
        """A research summary of stored candles, computed on request. Read-only: it cannot touch orders (D-004)."""
        settings = request.app.state.settings
        # facts_only is for the chart, which asks by itself on every new candle: never the paid provider
        name = "fake" if facts_only else settings.ai_provider
        paid = name == "claude"
        if paid:  # it costs money: the operator only, and no more than the daily limit
            operator(request, authorization)
        try:
            query = parse_query(exchange="binance", symbol=symbol, timeframe=timeframe, start_ms=0)
            engine = s.get_bind()
            if not isinstance(engine, Engine):
                raise CandleApiError(CandleApiCode.DATABASE_UNAVAILABLE, "the database could not be read")
            context = load_context(engine, query.symbol, query.timeframe)
            provider = provider_for(name, settings.anthropic_api_key)
            if paid:
                with paid_reports_lock:
                    now = time.monotonic()
                    while paid_reports and now - paid_reports[0] >= 86_400:
                        paid_reports.popleft()
                    if len(paid_reports) >= PAID_REPORTS_PER_DAY:
                        raise HTTPException(429, f"the limit of {PAID_REPORTS_PER_DAY} AI reports a day is reached")
                    paid_reports.append(now)  # counted before the call: a failed one may still have cost money
            return research(context, provider).model_copy(update={"provider": name})
        except CandleApiError as e:
            return _api_error(e)
        except DBAPIError:
            return _api_error(CandleApiError(CandleApiCode.DATABASE_UNAVAILABLE, "the database could not be read"))
        except (ValueError, AnalyticsError) as e:
            detail = str(e) if isinstance(e, ReportRejected) else "no report could be made"
            log.warning("no research report: %s", type(e).__name__)
            return JSONResponse({"error": "NO_REPORT", "detail": detail}, status_code=409)

    backtest_running = threading.Lock()

    @app.get("/api/v1/backtest")
    def backtest(request: Request, symbol: str | None = None, timeframe: str | None = None,
                 s: Session = db) -> Any:
        """Test trend following on stored candles, computed on request. Nothing is saved and no order is placed."""
        paper: PaperConfig | None = request.app.state.paper
        if paper is None:
            raise HTTPException(503, "paper config missing or invalid")
        # no password, like the report above; a run takes real CPU, so only one at a time
        if not backtest_running.acquire(blocking=False):
            raise HTTPException(429, "a test is already running; try again shortly")
        try:
            query = parse_query(exchange="binance", symbol=symbol, timeframe=timeframe, start_ms=0)
            engine = s.get_bind()
            if not isinstance(engine, Engine):
                raise CandleApiError(CandleApiCode.DATABASE_UNAVAILABLE, "the database could not be read")
            return run_strategy_test(engine, query.symbol, query.timeframe, request.app.state.risk, paper.policy())
        except CandleApiError as e:
            return _api_error(e)
        except DBAPIError:
            return _api_error(CandleApiError(CandleApiCode.DATABASE_UNAVAILABLE, "the database could not be read"))
        except DatasetError as e:
            return JSONResponse({"error": "NO_TEST", "detail": str(e)}, status_code=409)
        except (ValueError, AnalyticsError) as e:
            log.warning("no backtest: %s", type(e).__name__)
            return JSONResponse({"error": "NO_TEST", "detail": "the test could not be run"}, status_code=409)
        finally:
            backtest_running.release()

    @app.get("/api/v1/system/status")
    def system_status(request: Request) -> dict[str, Any]:
        """How the app is set up, read-only. Fields are picked by name: never a secret or the database address."""
        paper: PaperConfig | None = request.app.state.paper
        return {"mode": request.app.state.settings.trading_mode, "live_trading_enabled": False,
                "ai_provider": request.app.state.settings.ai_provider,
                "operator_password_set": bool(_operator_secret(request)),
                "paper": None if paper is None else paper.model_dump(mode="json")}

    @app.get("/risk/config")
    def risk_config(request: Request) -> dict[str, Any]:
        cfg: dict[str, Any] = request.app.state.risk.model_dump(mode="json")
        return cfg  # read-only; no write endpoint exists

    class Reason(BaseModel):
        # Unknown fields (e.g. an old client's "actor") are ignored, not rejected: engaging must never fail on them.
        reason: str = Field(min_length=3, max_length=500)

    @app.post("/kill-switch/engage")
    def engage(body: Reason, request: Request, s: Session = db,
               authorization: str = Header(default="")) -> dict[str, bool]:
        # Unauthenticated on purpose: any component or person may stop trading. A wrong token still engages.
        actor = LOCAL_OPERATOR if _token_matches(_operator_secret(request), authorization) else UNAUTHENTICATED
        source = request.client.host if request.client else None
        st = get_state(s)
        st.kill_switch, st.kill_switch_reason, st.updated_at = True, body.reason, utcnow()
        # how far the paper journal had got: paper.cli cancels every buy placed up to here, even after a release
        # The switch is written first (SQLite then blocks other writers) and the head row is locked (PostgreSQL), so
        # no paper command can add to the journal between this read and the save.
        s.flush()
        head = s.scalar(select(PaperJournalHeadRow.head_seq).where(
            PaperJournalHeadRow.journal_id == SqlJournal.journal_id).with_for_update())
        audit(s, actor, "kill_switch_engage", reason=body.reason, source_ip=source, journal_seq=head or 0)
        log.warning("KILL SWITCH ENGAGED by %s from %s: %s", actor, source, body.reason)
        return {"kill_switch": True}

    @app.post("/kill-switch/release")
    def release(body: Reason, s: Session = db, who: str = Depends(operator)) -> dict[str, bool]:
        st = get_state(s)
        st.kill_switch, st.kill_switch_reason, st.updated_at = False, None, utcnow()
        audit(s, who, "kill_switch_release", reason=body.reason)
        log.warning("kill switch released: %s", body.reason)
        return {"kill_switch": False}

    def paper_journal(request: Request, _: str = Depends(operator)) -> SqlJournal:
        try:
            j = SqlJournal.load(request.app.state.sessions)
        except (JournalError, ValueError, KeyError, TypeError, IndexError) as e:  # damaged rows
            log.error("paper journal cannot be loaded: %s", e)
            raise HTTPException(409, "the paper journal cannot be loaded") from None
        if j is None:
            raise HTTPException(404, "no paper journal exists yet")
        return j

    @app.get("/paper/orders")
    def paper_orders(j: SqlJournal = Depends(paper_journal)) -> list[dict[str, Any]]:
        return orders_view(j, operator_allowlist(os.environ))

    @app.get("/paper/orders/{order_id}")
    def paper_order(order_id: str, j: SqlJournal = Depends(paper_journal)) -> dict[str, Any]:
        for o in orders_view(j, operator_allowlist(os.environ)):
            if o["order_id"] == order_id:
                return o
        raise HTTPException(404, "unknown order")

    @app.get("/paper/trades")
    def paper_trades(j: SqlJournal = Depends(paper_journal)) -> list[dict[str, Any]]:
        return trades_view(j, operator_allowlist(os.environ))

    @app.get("/paper/reconciliation")
    def paper_reconciliation(j: SqlJournal = Depends(paper_journal)) -> dict[str, Any]:
        return reconciliation(j, operator_allowlist(os.environ))

    def paper_config(request: Request, _: str = Depends(operator)) -> PaperConfig:
        c: PaperConfig | None = request.app.state.paper
        if c is None:
            raise HTTPException(503, "paper config missing or invalid")
        return c

    def money_view(view: Callable[..., dict[str, Any]], request: Request, c: PaperConfig,
                   j: SqlJournal) -> dict[str, Any]:
        return view(j, request.app.state.risk, c.policy(), participation=c.participation,
                    allowed=operator_allowlist(os.environ), now=utcnow())

    class Buy(BaseModel):
        model_config = {"extra": "forbid"}
        symbol: str = Field(pattern=r"^[A-Z0-9]{5,20}$")
        stop: str = Field(pattern=AMOUNT)
        target: str = Field(pattern=AMOUNT)
        qty: str | None = Field(default=None, pattern=AMOUNT)
        request_id: str = Field(pattern=r"^[A-Za-z0-9-]{8,40}$")  # the same id is never placed twice

    class Sell(BaseModel):
        model_config = {"extra": "forbid"}
        symbol: str = Field(pattern=r"^[A-Z0-9]{5,20}$")
        request_id: str = Field(pattern=r"^[A-Za-z0-9-]{8,40}$")

    # shortcut: one paper order at a time in this process; the journal's writer fence covers other processes
    ordering = threading.Lock()

    def paper_action(run: Callable[[datetime], Any]) -> Any:
        """A change to the paper account: trusted exchange time, one at a time, refusals as 409."""
        time_now = trusted_time()
        if not isinstance(time_now, int):
            raise HTTPException(409, "no trusted exchange time (older than 10 minutes, or none): run the download "
                                     "command first")
        with ordering:
            try:
                return run(datetime.fromtimestamp(time_now / 1000, UTC))
            except Refused as e:
                raise HTTPException(409, str(e)) from None
            except (ValueError, RuntimeError, JournalError, OSError) as e:
                log.warning("web order refused: %s", type(e).__name__)
                raise HTTPException(409, f"refused: {e}") from None
            except DBAPIError as e:
                log.error("web order: database error %s", type(e).__name__)
                raise HTTPException(503, "the database could not be used") from None

    @app.post("/paper/orders")
    def paper_buy(body: Buy, request: Request, c: PaperConfig = Depends(paper_config)) -> Any:
        """A pretend market buy, by the same function and risk checks as `paper.cli buy` (D-049). Fills on a later
        candle."""
        # 10000 is the command's own starting cash, used only if no account exists yet
        order = argparse.Namespace(symbol=body.symbol, stop=Decimal(body.stop), target=Decimal(body.target),
                                   qty=None if body.qty is None else Decimal(body.qty), cash=Decimal(10_000),
                                   timeframe="1m")
        messages: list[str] = []
        code = paper_action(lambda now: place_buy(request.app.state.sessions, request.app.state.risk, c, order, now,
                                                  messages.append, body.request_id))
        return {"accepted": code == 0, "messages": messages}

    @app.post("/paper/sell")
    def paper_sell(body: Sell, request: Request, c: PaperConfig = Depends(paper_config)) -> Any:
        """Sell the whole pretend holding of a symbol, by the same function as `paper.cli sell` (D-049)."""
        messages: list[str] = []
        paper_action(lambda now: place_sell(request.app.state.sessions, request.app.state.risk, c, body.symbol, "1m",
                                            now, messages.append, body.request_id))
        return {"accepted": True, "messages": messages}

    @app.get("/paper/portfolio")
    def paper_portfolio(request: Request, c: PaperConfig = Depends(paper_config),
                        j: SqlJournal = Depends(paper_journal)) -> dict[str, Any]:
        return money_view(portfolio_view, request, c, j)

    @app.get("/paper/risk")
    def paper_risk(request: Request, c: PaperConfig = Depends(paper_config), j: SqlJournal = Depends(paper_journal),
                   s: Session = db) -> dict[str, Any]:
        out = money_view(risk_view, request, c, j)
        # System state, not journal evidence: sampled last (freshest) and stamped, outside "provenance".
        st = s.get(SystemState, 1)  # not get_state: that would create the row, and a read writes nothing
        return {**out, "kill_switch": bool(st and st.kill_switch), "kill_switch_observed_at": utcnow().isoformat()}

    @app.get("/paper/drawdown")
    def paper_drawdown(request: Request, timeframe: Literal["1h", "1d"] = "1d",
                       c: PaperConfig = Depends(paper_config), j: SqlJournal = Depends(paper_journal),
                       s: Session = db) -> dict[str, Any]:
        out = drawdown_view(j, s, request.app.state.risk, c.policy(), participation=c.participation,
                            allowed=operator_allowlist(os.environ), now=utcnow(), timeframe=Timeframe(timeframe))
        # The journal was read before the candles: a trade recorded in between would be missing from the newest point.
        head = select(PaperJournalHeadRow.head_hash).where(PaperJournalHeadRow.journal_id == j.journal_id)
        if s.scalar(head) != j.head_hash:
            raise HTTPException(409, "the paper journal changed while it was being read; try again")
        return out

    @app.get("/paper/correlation")  # market data only, so it works before any paper account exists
    def paper_correlation(s: Session = db, _: str = Depends(operator)) -> dict[str, Any]:
        return correlation_view(s, now=utcnow())

    @app.get("/audit")
    def audit_log(s: Session = db, _: str = Depends(operator)) -> list[dict[str, Any]]:
        return [{"at": a.at, "actor": a.actor, "action": a.action, "detail": a.detail} for a in recent_audit(s)]

    return app


app = create_app(trusted_time=ClockFileTime())  # the served app; tests keep the no-time default
