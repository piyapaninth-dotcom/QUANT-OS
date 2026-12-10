"""HTTP API. Run: uvicorn tradeplat.api.main:app --host 127.0.0.1 --no-proxy-headers (after `alembic upgrade head`)."""
import hmac
import logging
import re
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from tradeplat.core.config import Settings, load_risk_config
from tradeplat.core.identity import LOCAL_OPERATOR, UNAUTHENTICATED
from tradeplat.core.logging import setup_logging
from tradeplat.db import audit, db_ok, get_state, make_sessionmaker, recent_audit, utcnow
from tradeplat.market_data.candle_api import (
    DEFAULT_LIMIT,
    CandleApiCode,
    CandleApiError,
    CandlePage,
    parse_query,
    read_candle_page,
)
from tradeplat.market_data.health import TrustedTimeProvider, market_data_health, no_trusted_time, unchecked
from tradeplat.market_data.markets_api import MarketsPage, parse_markets_query, read_markets_page

log = logging.getLogger("api")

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


def create_app(settings: Settings | None = None, trusted_time: TrustedTimeProvider = no_trusted_time) -> FastAPI:
    """`trusted_time` is the ONLY source of exchange time for /health freshness; the default supplies none (UNKNOWN)."""
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        setup_logging(settings.log_level)
        app.state.settings = settings
        app.state.risk = load_risk_config(settings.risk_config_path)
        app.state.sessions = make_sessionmaker(settings.database_url)
        log.info("started mode=%s risk_config=%s", settings.trading_mode, app.state.risk.sha256[:12])
        yield

    app = FastAPI(title="tradeplat", lifespan=lifespan)

    def session(request: Request) -> Iterator[Session]:
        with request.app.state.sessions() as s, s.begin():
            yield s

    def operator(request: Request, authorization: str = Header(default="")) -> str:
        secret = _operator_secret(request)
        # A blank `OPERATOR_TOKEN=` in .env parses as "", which would match a missing header: refuse instead.
        if not secret:
            raise HTTPException(503, "OPERATOR_TOKEN not configured")
        if not _token_matches(secret, authorization):
            raise HTTPException(401, "invalid operator token")
        return LOCAL_OPERATOR

    @app.get("/health")
    def health(request: Request, s: Session = Depends(session)) -> dict[str, Any]:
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
                after: str | None = None, s: Session = Depends(session)) -> Any:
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
    def markets(limit: str | None = None, after: str | None = None, s: Session = Depends(session)) -> Any:
        """Markets with stored candles or sync state, read-only; rules and tickers are null until they are stored."""
        try:
            query = parse_markets_query(limit=_number(limit), after=after)
            engine = s.get_bind()
            if not isinstance(engine, Engine):
                raise CandleApiError(CandleApiCode.DATABASE_UNAVAILABLE, "the database could not be read")
            return read_markets_page(engine, query)
        except CandleApiError as e:
            return _api_error(e)

    @app.get("/risk/config")
    def risk_config(request: Request) -> dict[str, Any]:
        cfg: dict[str, Any] = request.app.state.risk.model_dump(mode="json")
        return cfg  # read-only; no write endpoint exists

    class Reason(BaseModel):
        # Unknown fields (e.g. an old client's "actor") are ignored, not rejected: engaging must never fail on them.
        reason: str = Field(min_length=3, max_length=500)

    @app.post("/kill-switch/engage")
    def engage(body: Reason, request: Request, s: Session = Depends(session),
               authorization: str = Header(default="")) -> dict[str, bool]:
        # Unauthenticated on purpose: any component or person may stop trading. A wrong token still engages.
        actor = LOCAL_OPERATOR if _token_matches(_operator_secret(request), authorization) else UNAUTHENTICATED
        source = request.client.host if request.client else None
        st = get_state(s)
        st.kill_switch, st.kill_switch_reason, st.updated_at = True, body.reason, utcnow()
        audit(s, actor, "kill_switch_engage", reason=body.reason, source_ip=source)
        log.warning("KILL SWITCH ENGAGED by %s from %s: %s", actor, source, body.reason)
        return {"kill_switch": True}

    @app.post("/kill-switch/release")
    def release(body: Reason, s: Session = Depends(session), who: str = Depends(operator)) -> dict[str, bool]:
        st = get_state(s)
        st.kill_switch, st.kill_switch_reason, st.updated_at = False, None, utcnow()
        audit(s, who, "kill_switch_release", reason=body.reason)
        log.warning("kill switch released: %s", body.reason)
        return {"kill_switch": False}

    @app.get("/audit")
    def audit_log(s: Session = Depends(session), _: str = Depends(operator)) -> list[dict[str, Any]]:
        return [{"at": a.at, "actor": a.actor, "action": a.action, "detail": a.detail} for a in recent_audit(s)]

    return app


app = create_app()
