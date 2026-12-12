"""Network authorization schema: deployment identity, policy snapshots, authorization epochs, revocations (M2-C8d-1).

Revision ID: 0007
Revises: 0006
Created: 2026-12-12. Written by hand, then checked against tradeplat/db.py with `alembic check` (D-010).

STORAGE ONLY. Nothing reads or writes these tables yet and nothing in this migration grants any permission: it inserts
NO deployment identity, NO policy snapshot and NO authorization. A fresh database therefore refuses every real-network
capability until an operator provisions an identity (a later slice). Real-network access stays disabled.

Four new tables, all append-only: network_deployment (identity generations; a rotation is a new generation),
network_policy_snapshot (the exact canonical policy bytes, content-addressed by their SHA-256), network_authorization
(immutable epochs) and network_authorization_event (revocations). The existing provider_state row `binance_spot` and
provider_state_audit are not touched. Two provider_state rows are added, in the existing safe default state:
`coingecko_rest_metadata` and `binance_ws_notify`.

APPEND-ONLY, as in 0006: triggers refuse UPDATE and DELETE (and TRUNCATE on PostgreSQL). A privileged role (the table
owner, a superuser) can drop or disable them: this is tamper EVIDENCE for ordinary code paths, not a defence against a
database administrator.

POSTGRESQL-ONLY RULES (run by the CI service container only, never on a developer machine): on INSERT into
network_authorization the referenced snapshot must exist and belong to the same capability, lifetime_s must not exceed
the snapshot's max_lifetime_s, expires_at must equal not_before + lifetime_s seconds exactly, and the epoch must be
greater than the capability's current maximum (a regression guard, NOT a lock: the future repository serializes on the
capability's provider_state row, and epochs need not be gapless). The snapshot's hash must be the SHA-256 of its stored
bytes (built-in sha256(), no extension) and lowercase hex. SQLite gets the same snapshot, capability, lifetime ceiling
and epoch rules as a trigger, but NOT the exact expires_at arithmetic or the hex and SHA-256 checks, and it proves
nothing about concurrency. The future repository must repeat every one of these checks in application code.

The migration never runs automatically against an operational database.

DOWNGRADE ERASES the authorization history. It is refused while any of the four tables holds a row unless Alembic is run
with `-x confirm_erase_network_authorization=yes` (offline mode always needs the flag). The flag never authorizes
removing provider restrictions: the two added provider_state rows are removed only while still pristine, an online
downgrade REFUSES if either holds a restriction, strike, block or marker, and `binance_spot` is never touched.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CAPABILITIES = "'binance_rest_public', 'coingecko_rest_metadata', 'binance_ws_notify'"
NEW_PROVIDER_ROWS = ("coingecko_rest_metadata", "binance_ws_notify")
APPEND_ONLY = ("network_deployment", "network_policy_snapshot", "network_authorization",
               "network_authorization_event")
DROP_ORDER = ("network_authorization_event", "network_authorization", "network_policy_snapshot", "network_deployment")
CONFIRM = "confirm_erase_network_authorization"


def ck(table: str, name: str, expression: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(expression, name=op.f(f"ck_{table}_{name}"))


def upgrade() -> None:
    dialect = op.get_context().dialect.name
    if dialect not in ("sqlite", "postgresql"):  # before any table exists: no table is ever left without its triggers
        raise RuntimeError(f"migration 0007 has no trigger definitions for {dialect}: refusing to create tables "
                           "without their append-only protection")
    op.create_table(
        "network_deployment",
        sa.Column("generation", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("deployment_id", sa.String(length=36), nullable=False),
        sa.Column("provisioned_by", sa.String(length=64), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("generation", name=op.f("pk_network_deployment")),
        sa.UniqueConstraint("deployment_id", name=op.f("uq_network_deployment_deployment_id")),
        ck("network_deployment", "generation_positive", "generation >= 1"),
        ck("network_deployment", "deployment_id_shape",
           "length(deployment_id) = 36 AND deployment_id = lower(deployment_id)"),
        ck("network_deployment", "provisioned_by_set", "length(trim(provisioned_by)) > 0"),
        ck("network_deployment", "reason_set", "length(trim(reason)) > 0"),
    )
    op.create_table(
        "network_policy_snapshot",
        sa.Column("policy_hash", sa.String(length=64), nullable=False),
        sa.Column("capability", sa.String(length=32), nullable=False),
        sa.Column("canonical_policy", sa.LargeBinary(), nullable=False),
        sa.Column("max_lifetime_s", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("policy_hash", name=op.f("pk_network_policy_snapshot")),
        ck("network_policy_snapshot", "hash_shape", "length(policy_hash) = 64 AND policy_hash = lower(policy_hash)"),
        ck("network_policy_snapshot", "capability_known", f"capability IN ({CAPABILITIES})"),
        ck("network_policy_snapshot", "policy_size",
           "length(canonical_policy) >= 1 AND length(canonical_policy) <= 4096"),
        ck("network_policy_snapshot", "lifetime_positive", "max_lifetime_s >= 1"),
    )
    op.create_table(
        "network_authorization",
        sa.Column("capability", sa.String(length=32), nullable=False),
        sa.Column("epoch", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("policy_hash", sa.String(length=64), nullable=False),
        sa.Column("deployment_id", sa.String(length=36), nullable=False),
        sa.Column("not_before", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lifetime_s", sa.Integer(), nullable=False),
        sa.Column("operator", sa.String(length=64), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("capability", "epoch", name=op.f("pk_network_authorization")),
        sa.ForeignKeyConstraint(["policy_hash"], ["network_policy_snapshot.policy_hash"],
                                name=op.f("fk_network_authorization_policy_hash_network_policy_snapshot")),
        sa.ForeignKeyConstraint(["deployment_id"], ["network_deployment.deployment_id"],
                                name=op.f("fk_network_authorization_deployment_id_network_deployment")),
        ck("network_authorization", "capability_known", f"capability IN ({CAPABILITIES})"),
        ck("network_authorization", "epoch_positive", "epoch >= 1"),
        ck("network_authorization", "lifetime_positive", "lifetime_s >= 1"),
        ck("network_authorization", "window_ordered", "expires_at > not_before"),
        ck("network_authorization", "operator_set", "length(trim(operator)) > 0"),
        ck("network_authorization", "reason_set", "length(trim(reason)) > 0"),
    )
    op.create_table(
        "network_authorization_event",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), autoincrement=True, nullable=False),
        sa.Column("capability", sa.String(length=32), nullable=False),
        sa.Column("epoch", sa.BigInteger(), nullable=False),
        sa.Column("action", sa.String(length=16), nullable=False),
        sa.Column("operator", sa.String(length=64), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_network_authorization_event")),
        sa.ForeignKeyConstraint(["capability", "epoch"], ["network_authorization.capability",
                                                          "network_authorization.epoch"],
                                name=op.f("fk_network_authorization_event_capability_network_authorization")),
        sa.UniqueConstraint("capability", "epoch", "action", name=op.f("uq_network_authorization_event_once")),
        ck("network_authorization_event", "action_known", "action = 'REVOKE'"),
        ck("network_authorization_event", "operator_set", "length(trim(operator)) > 0"),
        ck("network_authorization_event", "reason_set", "length(trim(reason)) > 0"),
    )
    _create_triggers(dialect)
    seed = sa.table("provider_state", sa.column("provider", sa.String()), sa.column("updated_at", sa.DateTime()))
    for provider in NEW_PROVIDER_ROWS:  # the existing safe default state, exactly as 0004 inserted binance_spot
        op.execute(sa.insert(seed).values(provider=provider, updated_at=sa.func.current_timestamp()))


# Messages contain no colon or percent sign: SQLAlchemy would read ":word" as a bind parameter.
def _create_triggers(dialect: str) -> None:
    if dialect == "sqlite":
        _sqlite_triggers()
    elif dialect == "postgresql":
        _postgres_triggers()
    else:
        raise RuntimeError(f"migration 0007 has no trigger definitions for {dialect}: refusing to create tables "
                           "without their append-only protection")


def _sqlite_triggers() -> None:
    for table in APPEND_ONLY:
        for action in ("UPDATE", "DELETE"):
            op.execute(f"CREATE TRIGGER trg_{table}_no_{action.lower()} BEFORE {action} ON {table} "
                       f"BEGIN SELECT RAISE(ABORT, '{table} is append-only - {action} refused'); END")
    op.execute(
        "CREATE TRIGGER trg_network_authorization_guard BEFORE INSERT ON network_authorization "
        "WHEN NOT EXISTS (SELECT 1 FROM network_policy_snapshot s WHERE s.policy_hash = NEW.policy_hash "
        "AND s.capability = NEW.capability AND NEW.lifetime_s <= s.max_lifetime_s) "
        "OR NEW.epoch <= COALESCE((SELECT max(a.epoch) FROM network_authorization a "
        "WHERE a.capability = NEW.capability), 0) "
        "BEGIN SELECT RAISE(ABORT, 'network_authorization insert refused - snapshot, lifetime or epoch rule'); END")


def _postgres_triggers() -> None:
    op.execute(
        "CREATE FUNCTION network_authorization_reject() RETURNS trigger LANGUAGE plpgsql AS $fn$ "
        "BEGIN RAISE EXCEPTION USING MESSAGE = TG_TABLE_NAME || ' is append-only - ' || TG_OP || ' refused', "
        "ERRCODE = 'integrity_constraint_violation'; END $fn$")
    for table in APPEND_ONLY:
        op.execute(f"CREATE TRIGGER trg_{table}_no_change BEFORE UPDATE OR DELETE ON {table} "
                   "FOR EACH ROW EXECUTE FUNCTION network_authorization_reject()")
        op.execute(f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION network_authorization_reject()")
    op.execute(
        "CREATE FUNCTION network_authorization_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$ "
        "DECLARE snap_capability text; snap_max integer; current_max bigint; "
        "BEGIN "
        "SELECT capability, max_lifetime_s INTO snap_capability, snap_max FROM network_policy_snapshot "
        "WHERE policy_hash = NEW.policy_hash; "
        "IF NOT FOUND OR snap_capability <> NEW.capability THEN "
        "RAISE EXCEPTION USING MESSAGE = 'network_authorization insert refused - policy snapshot missing or for "
        "another capability', ERRCODE = 'integrity_constraint_violation'; END IF; "
        "IF NEW.lifetime_s > snap_max THEN "
        "RAISE EXCEPTION USING MESSAGE = 'network_authorization insert refused - lifetime above the snapshot "
        "maximum', ERRCODE = 'integrity_constraint_violation'; END IF; "
        "IF NEW.expires_at <> NEW.not_before + NEW.lifetime_s * interval '1 second' THEN "
        "RAISE EXCEPTION USING MESSAGE = 'network_authorization insert refused - expires_at is not not_before plus "
        "lifetime_s', ERRCODE = 'integrity_constraint_violation'; END IF; "
        "SELECT max(epoch) INTO current_max FROM network_authorization WHERE capability = NEW.capability; "
        "IF current_max IS NOT NULL AND NEW.epoch <= current_max THEN "
        "RAISE EXCEPTION USING MESSAGE = 'network_authorization insert refused - epoch must exceed the current "
        "maximum', ERRCODE = 'integrity_constraint_violation'; END IF; "
        "RETURN NEW; END $fn$")
    op.execute("CREATE TRIGGER trg_network_authorization_guard BEFORE INSERT ON network_authorization "
               "FOR EACH ROW EXECUTE FUNCTION network_authorization_guard()")
    op.create_check_constraint(op.f("ck_network_policy_snapshot_hash_hex"), "network_policy_snapshot",
                               "policy_hash ~ '^[0-9a-f]{64}$'")
    op.create_check_constraint(op.f("ck_network_policy_snapshot_hash_matches_bytes"), "network_policy_snapshot",
                               "policy_hash = encode(sha256(canonical_policy), 'hex')")
    op.create_check_constraint(op.f("ck_network_deployment_deployment_id_uuid"), "network_deployment",
                               "deployment_id ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'")


def downgrade() -> None:
    # ERASES the whole authorization history: deployment identities, policy snapshots, every authorization epoch and
    # every revocation. Refused while any of those tables holds a row unless alembic runs with
    # `-x confirm_erase_network_authorization=yes`. STOP EVERY WRITER FIRST; never run against an operational database.
    # The flag does NOT cover provider restrictions: an online downgrade refuses while either added provider_state row
    # holds one, and `binance_spot` is never touched.
    confirmed = context.get_x_argument(as_dictionary=True).get(CONFIRM) == "yes"
    provider_state = sa.table(
        "provider_state", sa.column("provider", sa.String()), sa.column("manual_block", sa.Boolean()),
        sa.column("ban_until", sa.DateTime()), sa.column("cooldown_until", sa.DateTime()),
        sa.column("strikes", sa.Integer()), sa.column("last_restriction_kind", sa.String()),
        sa.column("last_http_status", sa.Integer()), sa.column("last_restriction_at", sa.DateTime()),
        sa.column("requested_wait_s", sa.Integer()), sa.column("in_flight_holder", sa.String()),
        sa.column("in_flight_epoch", sa.BigInteger()), sa.column("in_flight_until", sa.DateTime()))
    untouched = sa.and_(
        provider_state.c.manual_block.is_(False), provider_state.c.ban_until.is_(None),
        provider_state.c.cooldown_until.is_(None), provider_state.c.strikes == 0,
        provider_state.c.last_restriction_kind.is_(None), provider_state.c.last_http_status.is_(None),
        provider_state.c.last_restriction_at.is_(None), provider_state.c.requested_wait_s.is_(None),
        provider_state.c.in_flight_holder.is_(None), provider_state.c.in_flight_epoch == 0,
        provider_state.c.in_flight_until.is_(None))
    ours = provider_state.c.provider.in_(NEW_PROVIDER_ROWS)
    if not confirmed and context.is_offline_mode():
        raise RuntimeError(f"offline downgrade of 0007 needs -x {CONFIRM}=yes: it erases the authorization history")
    if not context.is_offline_mode():
        bind = op.get_bind()
        held = bind.execute(sa.select(sa.func.count()).select_from(provider_state).where(ours, sa.not_(untouched)))
        if held.scalar_one():
            raise RuntimeError("refusing to downgrade 0007: an added provider_state row holds a restriction, strike, "
                               "block or marker, and the downgrade would erase it. Resolve it first; the "
                               "confirmation flag does not cover provider restrictions")
        if not confirmed:
            for table in DROP_ORDER:
                if bind.execute(sa.select(sa.func.count()).select_from(sa.table(table))).scalar_one():
                    raise RuntimeError(f"refusing to downgrade 0007: {table} holds data; the downgrade erases the "
                                       f"authorization history. Stop every writer, then rerun with -x {CONFIRM}=yes")
    for table in DROP_ORDER:
        op.drop_table(table)  # SQLite drops a table's triggers with it
    op.execute(sa.delete(provider_state).where(ours, untouched))  # only pristine rows; offline this skips any other
    if op.get_context().dialect.name == "postgresql":
        for function in ("network_authorization_guard", "network_authorization_reject"):
            op.execute(f"DROP FUNCTION IF EXISTS {function}()")
