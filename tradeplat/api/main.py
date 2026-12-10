"""HTTP API. Run: uvicorn tradeplat.api.main:app --host 127.0.0.1 --no-proxy-headers (after `alembic upgrade head`)."""
import hmac
import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from tradeplat.core.config import Settings, load_risk_config
from tradeplat.core.identity import LOCAL_OPERATOR, UNAUTHENTICATED
from tradeplat.core.logging import setup_logging
from tradeplat.db import audit, db_ok, get_state, make_sessionmaker, recent_audit, utcnow
from tradeplat.market_data.health import TrustedTimeProvider, market_data_health, no_trusted_time, unchecked

log = logging.getLogger("api")

# Audit identities are decided by the server, never taken from the request (D-012). Defined in core/identity.py.


def _operator_secret(request: Request) -> str:
    token = request.app.state.settings.operator_token
    return token.get_secret_value().strip() if token else ""


def _token_matches(secret: str, authorization: str) -> bool:
    scheme, _, given = authorization.partition(" ")
    return bool(secret) and scheme.lower() == "bearer" and hmac.compare_digest(given.strip().encode(), secret.encode())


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
