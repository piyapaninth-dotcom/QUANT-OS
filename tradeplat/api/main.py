"""HTTP API. Run: uvicorn tradeplat.api.main:app"""
import hmac
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field

from tradeplat.core.config import Settings, load_risk_config
from tradeplat.core.logging import setup_logging
from tradeplat.db import audit, db_ok, get_state, make_sessionmaker, recent_audit, utcnow

log = logging.getLogger("api")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        setup_logging(settings.log_level)
        app.state.settings = settings
        app.state.risk = load_risk_config(settings.risk_config_path)
        app.state.sessions = make_sessionmaker(settings.database_url)
        log.info("started mode=%s risk_config=%s", settings.trading_mode, app.state.risk.sha256[:12])
        yield

    app = FastAPI(title="tradeplat", lifespan=lifespan)

    def session(request: Request):
        with request.app.state.sessions() as s, s.begin():
            yield s

    def operator(request: Request, authorization: str = Header(default="")):
        token = request.app.state.settings.operator_token
        if token is None:
            raise HTTPException(503, "OPERATOR_TOKEN not configured")
        given = authorization.removeprefix("Bearer ").encode()
        if not hmac.compare_digest(given, token.get_secret_value().encode()):
            raise HTTPException(401, "invalid operator token")
        return "operator"

    @app.get("/health")
    def health(request: Request, s=Depends(session)):
        ok = db_ok(s)
        st = get_state(s) if ok else None
        return {
            "status": "ok" if ok else "degraded",
            "db": ok,
            "mode": request.app.state.settings.trading_mode,
            "live_trading_enabled": request.app.state.settings.live_trading_enabled
            and request.app.state.risk.live_trading_enabled,
            "kill_switch": st.kill_switch if st else None,
            "risk_config_sha256": request.app.state.risk.sha256,
            "time": utcnow().isoformat(),
        }

    @app.get("/risk/config")
    def risk_config(request: Request):
        return request.app.state.risk.model_dump(mode="json")  # read-only; no write endpoint exists

    class Reason(BaseModel):
        reason: str = Field(min_length=3, max_length=500)
        actor: str = Field(default="unknown", max_length=64)

    @app.post("/kill-switch/engage")
    def engage(body: Reason, s=Depends(session)):
        # Unauthenticated on purpose: any component or person may stop trading.
        st = get_state(s)
        st.kill_switch, st.kill_switch_reason, st.updated_at = True, body.reason, utcnow()
        audit(s, body.actor, "kill_switch_engage", reason=body.reason)
        log.warning("KILL SWITCH ENGAGED by %s: %s", body.actor, body.reason)
        return {"kill_switch": True}

    @app.post("/kill-switch/release")
    def release(body: Reason, s=Depends(session), who=Depends(operator)):
        st = get_state(s)
        st.kill_switch, st.kill_switch_reason, st.updated_at = False, None, utcnow()
        audit(s, who, "kill_switch_release", reason=body.reason)
        log.warning("kill switch released: %s", body.reason)
        return {"kill_switch": False}

    @app.get("/audit")
    def audit_log(s=Depends(session), _=Depends(operator)):
        return [{"at": a.at, "actor": a.actor, "action": a.action, "detail": a.detail} for a in recent_audit(s)]

    return app


app = create_app()
