"""SQLAlchemy models. SQLite in dev/test, Postgres in Docker; same models."""
from datetime import UTC, datetime
from typing import Any

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import JSON, Boolean, DateTime, Engine, Integer, MetaData, String, create_engine, select, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from tradeplat.core.config import ROOT


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    # Fixed constraint names, identical on SQLite and Postgres, so later migrations can refer to them by name.
    metadata = MetaData(naming_convention={
        "ix": "ix_%(column_0_label)s",
        "uq": "uq_%(table_name)s_%(column_0_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
        "pk": "pk_%(table_name)s",
    })


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64), index=True)
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class RiskDecisionRecord(Base):
    __tablename__ = "risk_decisions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trade_id: Mapped[str] = mapped_column(String(64), index=True)
    approved: Mapped[bool] = mapped_column(Boolean)
    proposal: Mapped[dict[str, Any]] = mapped_column(JSON)
    decision: Mapped[dict[str, Any]] = mapped_column(JSON)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SystemState(Base):
    """Single row (id=1). Kill switch lives here so every process sees the same value."""
    __tablename__ = "system_state"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kill_switch: Mapped[bool] = mapped_column(Boolean, default=False)
    kill_switch_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


def alembic_config(url: str | None = None) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    if url:
        cfg.attributes["database_url"] = url
    return cfg


def check_schema_current(engine: Engine) -> None:
    """Refuse to run against a database whose schema is not at the latest migration (D-010: no silent migrating)."""
    head = ScriptDirectory.from_config(alembic_config()).get_current_head()
    with engine.connect() as c:
        current = MigrationContext.configure(c).get_current_revision()
    if current != head:
        raise RuntimeError(f"database schema is at revision {current}, code expects {head}: run `alembic upgrade head`")


def make_sessionmaker(url: str) -> sessionmaker[Session]:
    engine = create_engine(url, connect_args={"check_same_thread": False} if url.startswith("sqlite") else {})
    check_schema_current(engine)
    return sessionmaker(engine, expire_on_commit=False)


def get_state(s: Session) -> SystemState:
    st = s.get(SystemState, 1)
    if st is None:
        st = SystemState(id=1, kill_switch=False)
        s.add(st)
        s.flush()
    return st


def db_ok(s: Session) -> bool:
    try:
        s.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


def audit(s: Session, actor: str, action: str, **detail: Any) -> None:
    s.add(AuditLog(actor=actor, action=action, detail=detail))


def recent_audit(s: Session, limit: int = 50) -> list[AuditLog]:
    return list(s.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(limit)))
