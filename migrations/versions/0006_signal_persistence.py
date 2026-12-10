"""Durable research-signal history: policies, streams, signals, revisions, lifecycle events, policy changes (M4.9c).

Revision ID: 0006
Revises: 0005
Created: 2026-12-10. Written by hand, then checked against tradeplat/db.py with `alembic check` (D-010).

Six new tables, nothing existing is touched. Research signals only: no order, balance or execution column exists.

APPEND-ONLY. Triggers refuse UPDATE and DELETE on lifecycle_policies, signals, signal_revisions,
signal_lifecycle_events and signal_policy_changes (and TRUNCATE on PostgreSQL). signal_streams is the one mutable
table (sequence counter, policy pointer). A trigger lets only next_sequence (forward only), policy_id,
policy_change_count and updated_at change, refuses DELETE, and lets policy_id change only together with exactly
one matching signal_policy_changes row (change_no = policy_change_count + 1, same previous and new policy). A
privileged role (the table owner, a superuser) can still drop or disable the triggers: this is tamper EVIDENCE
for ordinary code paths, not a defence against a database administrator.

DIALECTS. Tables and CHECKs are portable. Triggers are written twice (SQLite `RAISE(ABORT)`, PostgreSQL plpgsql
functions). The PostgreSQL branch cannot be run on a developer machine without PostgreSQL: it is exercised by
the CI service container only. Hash CHECKs test length and lower case; a hex-only test has no portable
spelling and is left to the codec. SQLite enforces foreign keys only when `PRAGMA foreign_keys=ON`; PostgreSQL
always does.

REVISIONS MAY REPEAT CONTENT: a signal can return to an earlier content (A, B, A); revisions are told apart by
revision_no (primary key), not by content_fingerprint, so there is deliberately NO unique constraint on content.

Every CHECK tests IS NULL / IS NOT NULL explicitly: a CHECK that evaluates to NULL passes.

DOWNGRADE ERASES the signal history and is refused while any signal table holds a row, unless Alembic is run with
`-x confirm_erase_signal_history=yes`. STOP EVERY WRITER FIRST and never run it against an operational database.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KINDS = "'accepted', 'revised', 'invalidated', 'expired', 'suppressed_duplicate', 'suppressed_cooldown'"
TIMEFRAMES = "'1m', '5m', '15m', '30m', '1h', '4h', '1d', '1w'"
TERMINAL = "('invalidated', 'expired')"
APPEND_ONLY = ("lifecycle_policies", "signals", "signal_revisions", "signal_lifecycle_events", "signal_policy_changes")
ALL_TABLES = ("signal_policy_changes", "signal_lifecycle_events", "signal_revisions", "signals", "signal_streams",
              "lifecycle_policies")  # drop order
CONFIRM = "confirm_erase_signal_history"


def hash64(column: str) -> str:
    return f"length({column}) = 64 AND {column} = lower({column})"


def ck(table: str, name: str, expression: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(expression, name=op.f(f"ck_{table}_{name}"))


def upgrade() -> None:
    op.create_table(
        "lifecycle_policies",
        sa.Column("policy_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("cooldown_bars", sa.Integer(), nullable=False),
        sa.Column("max_active", sa.Integer(), nullable=False),
        sa.Column("canonical_text", sa.String(length=500), nullable=False),
        sa.Column("policy_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("policy_id", name=op.f("pk_lifecycle_policies")),
        sa.UniqueConstraint("version", name=op.f("uq_lifecycle_policies_version")),
        sa.UniqueConstraint("policy_hash", name=op.f("uq_lifecycle_policies_policy_hash")),
        ck("lifecycle_policies", "version_positive", "version >= 1"),
        ck("lifecycle_policies", "cooldown_nonneg", "cooldown_bars >= 0"),
        ck("lifecycle_policies", "max_active_positive", "max_active >= 1"),
        ck("lifecycle_policies", "text_set", "length(canonical_text) > 0"),
        ck("lifecycle_policies", "hash_shape", hash64("policy_hash")),
    )
    op.create_table(
        "signal_streams",
        sa.Column("stream_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("strategy_id", sa.String(length=64), nullable=False),
        sa.Column("exchange", sa.String(length=32), nullable=False),
        sa.Column("symbol", sa.String(length=32), nullable=False),
        sa.Column("timeframe", sa.String(length=8), nullable=False),
        sa.Column("next_sequence", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("policy_id", sa.Integer(), nullable=False),
        sa.Column("policy_change_count", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("stream_id", name=op.f("pk_signal_streams")),
        sa.ForeignKeyConstraint(["policy_id"], ["lifecycle_policies.policy_id"],
                                name=op.f("fk_signal_streams_policy_id_lifecycle_policies")),
        sa.UniqueConstraint("strategy_id", "exchange", "symbol", "timeframe", name=op.f("uq_signal_streams_group")),
        ck("signal_streams", "strategy_set", "length(trim(strategy_id)) > 0"),
        ck("signal_streams", "exchange_set", "length(trim(exchange)) > 0"),
        ck("signal_streams", "symbol_set", "length(trim(symbol)) > 0"),
        ck("signal_streams", "timeframe_known", f"timeframe IN ({TIMEFRAMES})"),
        ck("signal_streams", "sequence_nonneg", "next_sequence >= 0"),
        ck("signal_streams", "policy_changes_nonneg", "policy_change_count >= 0"),
    )
    op.create_table(
        "signals",
        sa.Column("signal_id", sa.String(length=64), nullable=False),
        sa.Column("stream_id", sa.Integer(), nullable=False),
        sa.Column("strategy_version", sa.String(length=32), nullable=False),
        sa.Column("config_hash", sa.String(length=64), nullable=False),
        sa.Column("logical_key", sa.String(length=200), nullable=True),
        sa.Column("direction", sa.String(length=8), nullable=False),
        sa.Column("decision_time_ms", sa.BigInteger(), nullable=False),
        sa.Column("accepted_sequence", sa.BigInteger(), nullable=False),
        sa.Column("accepted_at_ms", sa.BigInteger(), nullable=False),
        sa.Column("original_expires_at_ms", sa.BigInteger(), nullable=False),
        sa.Column("policy_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("signal_id", name=op.f("pk_signals")),
        sa.ForeignKeyConstraint(["stream_id"], ["signal_streams.stream_id"],
                                name=op.f("fk_signals_stream_id_signal_streams")),
        sa.ForeignKeyConstraint(["policy_id"], ["lifecycle_policies.policy_id"],
                                name=op.f("fk_signals_policy_id_lifecycle_policies")),
        sa.UniqueConstraint("stream_id", "accepted_sequence", name=op.f("uq_signals_acceptance")),
        ck("signals", "id_shape", hash64("signal_id")),
        ck("signals", "config_shape", hash64("config_hash")),
        ck("signals", "version_set", "length(trim(strategy_version)) > 0"),
        ck("signals", "logical_key_set", "logical_key IS NULL OR length(trim(logical_key)) > 0"),
        ck("signals", "direction_long", "direction = 'LONG'"),
        ck("signals", "sequence_nonneg", "accepted_sequence >= 0"),
        ck("signals", "times_ordered", "decision_time_ms >= 0 AND accepted_at_ms >= decision_time_ms "
                                       "AND original_expires_at_ms > accepted_at_ms"),
    )
    op.create_index("ix_signals_stream_accepted", "signals", ["stream_id", "accepted_at_ms"])
    op.create_table(
        "signal_revisions",
        sa.Column("signal_id", sa.String(length=64), nullable=False),
        sa.Column("revision_no", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("content_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("payload_schema", sa.String(length=32), nullable=False),
        sa.Column("payload_text", sa.Text(), nullable=False),
        sa.Column("payload_sha256", sa.String(length=64), nullable=False),
        sa.Column("decision_time_ms", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("signal_id", "revision_no", name=op.f("pk_signal_revisions")),
        sa.ForeignKeyConstraint(["signal_id"], ["signals.signal_id"],
                                name=op.f("fk_signal_revisions_signal_id_signals")),
        ck("signal_revisions", "revision_nonneg", "revision_no >= 0"),
        ck("signal_revisions", "fingerprint_shape", hash64("content_fingerprint")),
        ck("signal_revisions", "sha_shape", hash64("payload_sha256")),
        ck("signal_revisions", "schema_known", "payload_schema = 'signal-payload-v1'"),
        ck("signal_revisions", "payload_size", "length(payload_text) > 0 AND length(payload_text) <= 1048576"),
        ck("signal_revisions", "decision_nonneg", "decision_time_ms >= 0"),
    )
    op.create_table(
        "signal_lifecycle_events",
        sa.Column("stream_id", sa.Integer(), nullable=False),
        sa.Column("sequence", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("operation_key", sa.String(length=64), nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("signal_id", sa.String(length=64), nullable=False),
        sa.Column("known_signal_id", sa.String(length=64), nullable=True),
        sa.Column("revision_no", sa.Integer(), nullable=True),
        sa.Column("event_time_ms", sa.BigInteger(), nullable=False),
        sa.Column("content_fingerprint", sa.String(length=64), nullable=True),
        sa.Column("expires_at_ms", sa.BigInteger(), nullable=True),
        sa.Column("evidence_available_at_ms", sa.BigInteger(), nullable=True),
        sa.Column("detail", sa.String(length=500), server_default="", nullable=False),
        sa.Column("policy_id", sa.Integer(), nullable=True),
        sa.Column("terminal", sa.SmallInteger(), nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("stream_id", "sequence", name=op.f("pk_signal_lifecycle_events")),
        sa.ForeignKeyConstraint(["stream_id"], ["signal_streams.stream_id"],
                                name=op.f("fk_signal_lifecycle_events_stream_id_signal_streams")),
        sa.ForeignKeyConstraint(["known_signal_id"], ["signals.signal_id"],
                                name=op.f("fk_signal_lifecycle_events_known_signal_id_signals")),
        sa.ForeignKeyConstraint(["signal_id", "revision_no"],
                                ["signal_revisions.signal_id", "signal_revisions.revision_no"],
                                name=op.f("fk_signal_lifecycle_events_signal_id_signal_revisions")),
        sa.ForeignKeyConstraint(["policy_id"], ["lifecycle_policies.policy_id"],
                                name=op.f("fk_signal_lifecycle_events_policy_id_lifecycle_policies")),
        sa.UniqueConstraint("operation_key", name=op.f("uq_signal_lifecycle_events_operation_key")),
        sa.UniqueConstraint("signal_id", "revision_no", name=op.f("uq_signal_lifecycle_events_signal_revision")),
        sa.UniqueConstraint("signal_id", "terminal", name=op.f("uq_signal_lifecycle_events_signal_terminal")),
        ck("signal_lifecycle_events", "sequence_nonneg", "sequence >= 0"),
        ck("signal_lifecycle_events", "time_nonneg", "event_time_ms >= 0"),
        ck("signal_lifecycle_events", "operation_key_shape", hash64("operation_key")),
        ck("signal_lifecycle_events", "kind_known", f"kind IN ({KINDS})"),
        ck("signal_lifecycle_events", "signal_id_shape", hash64("signal_id")),
        ck("signal_lifecycle_events", "revision_matches_kind",
           "(kind = 'accepted' AND revision_no IS NOT NULL AND revision_no = 0) OR "
           "(kind = 'revised' AND revision_no IS NOT NULL AND revision_no >= 1) OR "
           "(kind NOT IN ('accepted', 'revised') AND revision_no IS NULL)"),
        ck("signal_lifecycle_events", "known_signal_matches_kind",
           "(kind = 'suppressed_cooldown' AND known_signal_id IS NULL) OR "
           "(kind <> 'suppressed_cooldown' AND known_signal_id IS NOT NULL AND known_signal_id = signal_id)"),
        ck("signal_lifecycle_events", "terminal_matches_kind",
           f"(kind IN {TERMINAL} AND terminal IS NOT NULL AND terminal = 1) OR "
           f"(kind NOT IN {TERMINAL} AND terminal IS NULL)"),
        ck("signal_lifecycle_events", "evidence_matches_kind",
           "(kind = 'invalidated' AND evidence_available_at_ms IS NOT NULL AND evidence_available_at_ms >= 0 "
           "AND evidence_available_at_ms <= event_time_ms) OR "
           "(kind <> 'invalidated' AND evidence_available_at_ms IS NULL)"),
        ck("signal_lifecycle_events", "fingerprint_shape",
           "(kind IN ('accepted', 'revised') AND content_fingerprint IS NOT NULL "
           "AND length(content_fingerprint) = 64) OR (kind NOT IN ('accepted', 'revised') AND "
           "(content_fingerprint IS NULL OR length(content_fingerprint) = 64))"),
        ck("signal_lifecycle_events", "expiry_matches_kind",
           "(kind IN ('accepted', 'revised') AND expires_at_ms IS NOT NULL AND expires_at_ms > event_time_ms) OR "
           "(kind NOT IN ('accepted', 'revised') AND (expires_at_ms IS NULL OR expires_at_ms > 0))"),
        ck("signal_lifecycle_events", "policy_matches_kind",
           "(kind IN ('accepted', 'suppressed_cooldown') AND policy_id IS NOT NULL) OR "
           "(kind NOT IN ('accepted', 'suppressed_cooldown') AND policy_id IS NULL)"),
        ck("signal_lifecycle_events", "detail_length", "length(detail) <= 500"),
    )
    op.create_index("ix_signal_lifecycle_events_stream_time", "signal_lifecycle_events", ["stream_id", "event_time_ms"])
    op.create_index("ix_signal_lifecycle_events_signal", "signal_lifecycle_events", ["signal_id", "sequence"])
    op.create_table(
        "signal_policy_changes",
        sa.Column("change_id", sa.String(length=64), nullable=False),
        sa.Column("stream_id", sa.Integer(), nullable=False),
        sa.Column("change_no", sa.BigInteger(), nullable=False),
        sa.Column("previous_policy_id", sa.Integer(), nullable=False),
        sa.Column("new_policy_id", sa.Integer(), nullable=False),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("change_id", name=op.f("pk_signal_policy_changes")),
        sa.ForeignKeyConstraint(["stream_id"], ["signal_streams.stream_id"],
                                name=op.f("fk_signal_policy_changes_stream_id_signal_streams")),
        sa.ForeignKeyConstraint(["previous_policy_id"], ["lifecycle_policies.policy_id"],
                                name=op.f("fk_signal_policy_changes_previous_policy_id_lifecycle_policies")),
        sa.ForeignKeyConstraint(["new_policy_id"], ["lifecycle_policies.policy_id"],
                                name=op.f("fk_signal_policy_changes_new_policy_id_lifecycle_policies")),
        sa.UniqueConstraint("stream_id", "change_no", name=op.f("uq_signal_policy_changes_number")),
        ck("signal_policy_changes", "change_id_set", "length(trim(change_id)) > 0"),
        ck("signal_policy_changes", "change_no_positive", "change_no >= 1"),
        ck("signal_policy_changes", "policies_differ", "previous_policy_id <> new_policy_id"),
        ck("signal_policy_changes", "actor_set", "length(trim(actor)) > 0"),
        ck("signal_policy_changes", "reason_set", "length(trim(reason)) > 0"),
    )
    _create_triggers(op.get_context().dialect.name)


# Messages contain no colon or percent sign: SQLAlchemy would read ":word" as a bind parameter.
def _create_triggers(dialect: str) -> None:
    if dialect == "sqlite":
        _sqlite_triggers()
    elif dialect == "postgresql":
        _postgres_triggers()
    else:
        raise RuntimeError(f"migration 0006 has no trigger definitions for {dialect}: refusing to create tables "
                           "without their append-only protection")


def _sqlite_triggers() -> None:
    for table in APPEND_ONLY:
        for action in ("UPDATE", "DELETE"):
            op.execute(f"CREATE TRIGGER trg_{table}_no_{action.lower()} BEFORE {action} ON {table} "
                       f"BEGIN SELECT RAISE(ABORT, '{table} is append-only - {action} refused'); END")
    op.execute(
        "CREATE TRIGGER trg_signal_streams_no_delete BEFORE DELETE ON signal_streams "
        "BEGIN SELECT RAISE(ABORT, 'signal_streams rows are never deleted'); END")
    op.execute(
        "CREATE TRIGGER trg_signal_streams_guard BEFORE UPDATE ON signal_streams "
        "WHEN NEW.stream_id IS NOT OLD.stream_id OR NEW.strategy_id IS NOT OLD.strategy_id "
        "OR NEW.exchange IS NOT OLD.exchange OR NEW.symbol IS NOT OLD.symbol OR NEW.timeframe IS NOT OLD.timeframe "
        "OR NEW.created_at IS NOT OLD.created_at OR NEW.next_sequence < OLD.next_sequence "
        "OR (NEW.policy_id IS NOT OLD.policy_id AND (NEW.policy_change_count IS NOT OLD.policy_change_count + 1 "
        "OR NOT EXISTS (SELECT 1 FROM signal_policy_changes c WHERE c.stream_id = OLD.stream_id "
        "AND c.change_no = NEW.policy_change_count AND c.previous_policy_id = OLD.policy_id "
        "AND c.new_policy_id = NEW.policy_id))) "
        "OR (NEW.policy_id IS OLD.policy_id AND NEW.policy_change_count IS NOT OLD.policy_change_count) "
        "BEGIN SELECT RAISE(ABORT, 'signal_streams update refused - only next_sequence forward and an audited "
        "policy change are allowed'); END")
    op.execute(
        "CREATE TRIGGER trg_signal_policy_changes_guard BEFORE INSERT ON signal_policy_changes "
        "WHEN NOT EXISTS (SELECT 1 FROM signal_streams s WHERE s.stream_id = NEW.stream_id "
        "AND s.policy_id = NEW.previous_policy_id AND s.policy_change_count + 1 = NEW.change_no) "
        "BEGIN SELECT RAISE(ABORT, 'signal_policy_changes insert refused - not the next change of the stream'); END")


def _postgres_triggers() -> None:
    op.execute(
        "CREATE FUNCTION signal_persistence_reject() RETURNS trigger LANGUAGE plpgsql AS $fn$ "
        "BEGIN RAISE EXCEPTION USING MESSAGE = TG_TABLE_NAME || ' is append-only - ' || TG_OP || ' refused', "
        "ERRCODE = 'integrity_constraint_violation'; END $fn$")
    for table in APPEND_ONLY:
        op.execute(f"CREATE TRIGGER trg_{table}_no_change BEFORE UPDATE OR DELETE ON {table} "
                   "FOR EACH ROW EXECUTE FUNCTION signal_persistence_reject()")
        op.execute(f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION signal_persistence_reject()")
    op.execute("CREATE TRIGGER trg_signal_streams_no_truncate BEFORE TRUNCATE ON signal_streams "
               "FOR EACH STATEMENT EXECUTE FUNCTION signal_persistence_reject()")
    op.execute(
        "CREATE FUNCTION signal_streams_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$ "
        "BEGIN "
        "IF TG_OP = 'DELETE' THEN RAISE EXCEPTION USING MESSAGE = 'signal_streams rows are never deleted', "
        "ERRCODE = 'integrity_constraint_violation'; END IF; "
        "IF NEW.stream_id <> OLD.stream_id OR NEW.strategy_id <> OLD.strategy_id OR NEW.exchange <> OLD.exchange "
        "OR NEW.symbol <> OLD.symbol OR NEW.timeframe <> OLD.timeframe OR NEW.created_at <> OLD.created_at "
        "OR NEW.next_sequence < OLD.next_sequence THEN "
        "RAISE EXCEPTION USING MESSAGE = 'signal_streams update refused - identity is immutable and next_sequence "
        "only moves forward', ERRCODE = 'integrity_constraint_violation'; END IF; "
        "IF NEW.policy_id <> OLD.policy_id THEN "
        "IF NEW.policy_change_count <> OLD.policy_change_count + 1 "
        "OR NOT EXISTS (SELECT 1 FROM signal_policy_changes c "
        "WHERE c.stream_id = OLD.stream_id AND c.change_no = NEW.policy_change_count "
        "AND c.previous_policy_id = OLD.policy_id AND c.new_policy_id = NEW.policy_id) THEN "
        "RAISE EXCEPTION USING MESSAGE = 'signal_streams policy change refused - no matching audit row', "
        "ERRCODE = 'integrity_constraint_violation'; END IF; "
        "ELSIF NEW.policy_change_count <> OLD.policy_change_count THEN "
        "RAISE EXCEPTION USING MESSAGE = 'signal_streams policy_change_count moves only with an audited change', "
        "ERRCODE = 'integrity_constraint_violation'; END IF; "
        "RETURN NEW; END $fn$")
    op.execute("CREATE TRIGGER trg_signal_streams_guard BEFORE UPDATE OR DELETE ON signal_streams "
               "FOR EACH ROW EXECUTE FUNCTION signal_streams_guard()")
    op.execute(
        "CREATE FUNCTION signal_policy_changes_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$ "
        "BEGIN "
        "IF NOT EXISTS (SELECT 1 FROM signal_streams s WHERE s.stream_id = NEW.stream_id "
        "AND s.policy_id = NEW.previous_policy_id AND s.policy_change_count + 1 = NEW.change_no) THEN "
        "RAISE EXCEPTION USING MESSAGE = 'signal_policy_changes insert refused - not the next change of the stream', "
        "ERRCODE = 'integrity_constraint_violation'; END IF; "
        "RETURN NEW; END $fn$")
    op.execute("CREATE TRIGGER trg_signal_policy_changes_guard BEFORE INSERT ON signal_policy_changes "
               "FOR EACH ROW EXECUTE FUNCTION signal_policy_changes_guard()")


def downgrade() -> None:
    # ERASES the whole signal history: policies, streams, signals, every revision payload, every lifecycle event and
    # every policy-change audit record. Refused while any of those tables holds a row unless alembic is run with
    # `-x confirm_erase_signal_history=yes`. STOP EVERY WRITER FIRST; never run against an operational database.
    confirmed = context.get_x_argument(as_dictionary=True).get(CONFIRM) == "yes"
    if not confirmed:
        if context.is_offline_mode():
            raise RuntimeError(f"offline downgrade of 0006 needs -x {CONFIRM}=yes: it erases the signal history")
        bind = op.get_bind()
        for table in ALL_TABLES:
            if bind.execute(sa.select(sa.func.count()).select_from(sa.table(table))).scalar_one():
                raise RuntimeError(f"refusing to downgrade 0006: {table} holds data; the downgrade erases the signal "
                                   f"history. Stop every writer, then rerun with -x {CONFIRM}=yes")
    for table in ALL_TABLES:
        op.drop_table(table)  # SQLite drops a table's triggers with it
    if op.get_context().dialect.name == "postgresql":
        for function in ("signal_policy_changes_guard", "signal_streams_guard", "signal_persistence_reject"):
            op.execute(f"DROP FUNCTION IF EXISTS {function}()")
